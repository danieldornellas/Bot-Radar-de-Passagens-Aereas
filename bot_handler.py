"""Atendimento interativo do bot Telegram com aprovação do administrador e cadastro de rotas.

Suporta dois modos de execução:
  - `--once`: processa todas as mensagens/botões pendentes no Telegram e encerra
    (ideal para rodar periodicamente no GitHub Actions sem servidor 24/7).
  - `--polling`: escuta em tempo real (ideal para rodar localmente ou em servidor 24/7).
"""

from __future__ import annotations

import argparse
import calendar
from datetime import date
from html import escape
import logging
import re
import sys
import time
import unicodedata
from typing import Any, Sequence

import httpx

from config import AppConfig, carregar_configuracoes, configurar_logging
from database import HistoricoVoosDB, MonitorRota, UsuarioBot

logger = logging.getLogger("monitor_passagens.bot")

MESES_PT: dict[str, int] = {
    "jan": 1,
    "janeiro": 1,
    "fev": 2,
    "fevereiro": 2,
    "mar": 3,
    "marco": 3,
    "abr": 4,
    "abril": 4,
    "mai": 5,
    "maio": 5,
    "jun": 6,
    "junho": 6,
    "jul": 7,
    "julho": 7,
    "ago": 8,
    "agosto": 8,
    "set": 9,
    "setembro": 9,
    "out": 10,
    "outubro": 10,
    "nov": 11,
    "novembro": 11,
    "dez": 12,
    "dezembro": 12,
}

MERCADO_POR_MOEDA: dict[str, tuple[str, str]] = {
    "BRL": ("BR", "pt-BR"),
    "EUR": ("PT", "pt-PT"),
    "USD": ("US", "en-US"),
    "GBP": ("GB", "en-GB"),
}


def _normalizar_texto(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFD", texto)
    sem_acento = "".join(ch for ch in sem_acento if unicodedata.category(ch) != "Mn")
    return sem_acento.strip().lower()


def parsear_trajeto(texto: str) -> tuple[str, str] | None:
    """Extrai origem e destino (códigos IATA de 3 letras) de textos como 'GIG OPO' ou 'GIG -> OPO'."""
    limpo = re.sub(r"[^A-Za-z]+", " ", texto.upper()).strip()
    tokens = [t for t in limpo.split() if len(t) == 3 and t.isalpha()]
    if len(tokens) == 2 and tokens[0] != tokens[1]:
        return tokens[0], tokens[1]
    return None


def _parsear_data_unica(token: str) -> date | None:
    token = token.strip()
    m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", token)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None
    m_br = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", token)
    if m_br:
        try:
            return date(int(m_br.group(3)), int(m_br.group(2)), int(m_br.group(1)))
        except ValueError:
            return None
    return None


def _ultimo_dia_mes(ano: int, mes: int) -> date:
    return date(ano, mes, calendar.monthrange(ano, mes)[1])


def parsear_periodo(texto: str, hoje: date | None = None) -> tuple[str, str] | None:
    """Interpreta datas fixas ou intervalos flexíveis em português/ISO/BR.

    Exemplos aceitos:
      - `01/08/2027 a 31/10/2027`
      - `2027-08-01 a 2027-10-31`
      - `agosto a outubro 2027` ou `agosto a outubro`
      - `setembro 2027`
      - `15/08/2027`
    """
    ref = hoje or date.today()
    bruto = texto.strip()

    # 1. Datas explícitas (DD/MM/AAAA ou YYYY-MM-DD)
    datas_encontradas = re.findall(r"\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}", bruto)
    if len(datas_encontradas) >= 2:
        d1 = _parsear_data_unica(datas_encontradas[0])
        d2 = _parsear_data_unica(datas_encontradas[1])
        if d1 and d2 and d2 >= d1 and d1 >= ref:
            return d1.isoformat(), d2.isoformat()
        return None
    if len(datas_encontradas) == 1:
        d1 = _parsear_data_unica(datas_encontradas[0])
        if d1 and d1 >= ref:
            return d1.isoformat(), d1.isoformat()
        return None

    # 2. Meses por extenso/abreviados em português
    norm = _normalizar_texto(bruto)
    anos = [int(a) for a in re.findall(r"\b(20\d{2})\b", norm)]
    palavras = re.findall(r"[a-z]+", norm)
    meses = [MESES_PT[p] for p in palavras if p in MESES_PT]

    if not meses:
        return None

    mes_ini = meses[0]
    mes_fim = meses[1] if len(meses) >= 2 else meses[0]

    if len(anos) >= 2:
        ano_ini, ano_fim = anos[0], anos[1]
    elif len(anos) == 1:
        ano_ini = anos[0]
        ano_fim = ano_ini + 1 if mes_fim < mes_ini else ano_ini
    else:
        ano_ini = ref.year
        if date(ano_ini, mes_ini, 1) < date(ref.year, ref.month, 1):
            ano_ini += 1
        ano_fim = ano_ini + 1 if mes_fim < mes_ini else ano_ini

    inicio = date(ano_ini, mes_ini, 1)
    if inicio < ref:
        inicio = ref
    fim = _ultimo_dia_mes(ano_fim, mes_fim)
    if fim < inicio:
        return None
    return inicio.isoformat(), fim.isoformat()


def parsear_duracao(texto: str) -> int | None:
    """Interpreta duração da viagem em dias (`0` para somente ida)."""
    norm = _normalizar_texto(texto)
    if any(chave in norm for chave in ("so ida", "somente ida", "apenas ida", "one way", "one-way")):
        return 0
    m = re.search(r"\b(\d{1,3})\b", norm)
    if not m:
        return None
    dias = int(m.group(1))
    if 0 <= dias <= 180:
        return dias
    return None


def parsear_preco_e_moeda(texto: str) -> tuple[float, str] | None:
    """Interpreta preço-alvo e moeda opcional (ex: '3500', 'R$ 3.500,00', '650 EUR')."""
    upper = texto.upper()
    moeda = "BRL"
    for codigo in ("BRL", "EUR", "USD", "GBP"):
        if codigo in upper:
            moeda = codigo
            break
    if "€" in texto:
        moeda = "EUR"
    elif "£" in texto:
        moeda = "GBP"
    elif "US$" in upper:
        moeda = "USD"

    m = re.search(r"(\d[\d.,]*)", texto)
    if not m:
        return None
    num_str = m.group(1)

    # Normaliza separadores BR/US (ex: 3.500,00 -> 3500.00 | 3.500 -> 3500 | 3500.50 -> 3500.50)
    if "," in num_str and "." in num_str:
        if num_str.rfind(",") > num_str.rfind("."):
            num_str = num_str.replace(".", "").replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "," in num_str:
        partes = num_str.split(",")
        if len(partes[-1]) == 2:
            num_str = num_str.replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "." in num_str:
        partes = num_str.split(".")
        if len(partes[-1]) == 3 and all(p.isdigit() for p in partes):
            num_str = "".join(partes)

    try:
        valor = float(num_str)
    except ValueError:
        return None
    if valor <= 0 or valor > 500_000:
        return None
    return round(valor, 2), moeda


class TelegramBotClient:
    """Cliente leve para a API HTTP do Telegram Bot."""

    def __init__(self, token: str, timeout_segundos: int = 35) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.timeout_segundos = timeout_segundos

    def get_updates(self, offset: int | None = None, timeout: int = 0) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None and offset > 0:
            params["offset"] = offset
        with httpx.Client(timeout=max(self.timeout_segundos, timeout + 10)) as client:
            resp = client.get(f"{self.base_url}/getUpdates", params=params)
            resp.raise_for_status()
            dados = resp.json()
        if not dados.get("ok"):
            raise RuntimeError(f"Telegram getUpdates falhou: {dados}")
        return list(dados.get("result", []))

    def send_message(
        self,
        chat_id: str,
        texto_html: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": texto_html[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=15) as client:
                resp = client.post(f"{self.base_url}/sendMessage", json=payload)
                resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.error("Erro ao enviar mensagem Telegram para %s: %s", chat_id, exc)
            return False

    def edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        texto_html: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": message_id,
            "text": texto_html[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=15) as client:
                resp = client.post(f"{self.base_url}/editMessageText", json=payload)
                resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.debug("Não foi possível editar mensagem %s: %s", message_id, exc)
            return False

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:180]
        try:
            with httpx.Client(timeout=10) as client:
                client.post(f"{self.base_url}/answerCallbackQuery", json=payload)
        except httpx.HTTPError:
            pass


class RadarBotController:
    """Controlador de autorização, comandos e cadastro guiado de rotas no Telegram."""

    def __init__(
        self,
        db: HistoricoVoosDB,
        bot: TelegramBotClient,
        admin_chat_id: str | None,
        max_rotas_por_usuario: int = 2,
        relatorio_dias: int = 3,
    ) -> None:
        self.db = db
        self.bot = bot
        self.admin_chat_id = str(admin_chat_id) if admin_chat_id else None
        self.max_rotas = max(1, max_rotas_por_usuario)
        self.relatorio_dias = relatorio_dias

    def processar_update(self, update: dict[str, Any]) -> None:
        """Processa um único update do Telegram (mensagem ou clique em botão inline)."""
        if "callback_query" in update:
            self._tratar_callback(update["callback_query"])
        elif "message" in update:
            self._tratar_mensagem(update["message"])

    # ------------------------------------------------------------------
    # Mensagens de texto
    # ------------------------------------------------------------------

    def _tratar_mensagem(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return

        chat_id = str(chat.get("id") or "").strip()
        if not chat_id:
            return

        texto = str(msg.get("text") or "").strip()
        if not texto:
            return

        remetente = msg.get("from") or {}
        nome = " ".join(
            p for p in [remetente.get("first_name"), remetente.get("last_name")] if p
        ).strip() or "Usuário"
        username = remetente.get("username")

        eh_admin = bool(self.admin_chat_id and chat_id == self.admin_chat_id)
        usuario = self.db.obter_usuario(chat_id)

        if usuario is None:
            status_inicial = "aprovado" if eh_admin else "pendente"
            usuario = self.db.criar_ou_atualizar_usuario(
                chat_id=chat_id,
                nome=nome,
                username=username,
                status=status_inicial,
                is_admin=eh_admin,
            )
            if not eh_admin:
                self._notificar_pedido_acesso(usuario)
                return
        else:
            usuario = self.db.criar_ou_atualizar_usuario(
                chat_id=chat_id,
                nome=nome,
                username=username,
                status=usuario.status,
                is_admin=eh_admin,
            )

        if usuario.status == "pendente":
            self.bot.send_message(
                chat_id,
                "⏳ Seu pedido de acesso ainda está <b>aguardando aprovação</b> do administrador. "
                "Assim que for liberado, eu te aviso por aqui!",
            )
            return

        if usuario.status in {"recusado", "bloqueado"}:
            self.bot.send_message(
                chat_id,
                "🚫 Seu acesso a este bot não está autorizado no momento.",
            )
            return

        # Usuário aprovado (ou admin): trata comandos globais primeiro
        cmd_lower = texto.split()[0].lower()
        if usuario.is_admin and self._tratar_comando_admin(usuario, texto):
            return

        if cmd_lower in {"/cancelar", "cancelar"}:
            self.db.atualizar_etapa_cadastro(chat_id, None, None)
            self.bot.send_message(
                chat_id,
                "✅ Cadastro cancelado. Use /nova para cadastrar uma rota ou /minhas para ver suas rotas.",
            )
            return

        if cmd_lower in {"/start", "/ajuda", "/help"}:
            self.db.atualizar_etapa_cadastro(chat_id, None, None)
            self._enviar_menu_principal(usuario)
            return

        if cmd_lower in {"/nova", "/novo"}:
            self._iniciar_cadastro_rota(usuario)
            return

        if cmd_lower in {"/minhas", "/rotas", "/status"}:
            self._enviar_lista_rotas(usuario)
            return

        # Se estiver no meio do cadastro guiado, processa a etapa atual
        if usuario.etapa_cadastro:
            self._processar_etapa_cadastro(usuario, texto)
            return

        # Mensagem livre de usuário aprovado: se não tem rotas ainda, inicia cadastro; senão mostra menu
        rotas = self.db.listar_monitores_usuario(chat_id)
        if not rotas:
            self._iniciar_cadastro_rota(usuario)
        else:
            self._enviar_menu_principal(usuario)

    # ------------------------------------------------------------------
    # Fluxo de autorização do administrador
    # ------------------------------------------------------------------

    def _notificar_pedido_acesso(self, usuario: UsuarioBot) -> None:
        self.bot.send_message(
            usuario.chat_id,
            "👋 Olá! Para evitar uso não autorizado, enviei uma solicitação de acesso ao administrador.\n\n"
            "Assim que ele aprovar, eu te aviso aqui para configurar sua rota de passagens!",
        )

        if not self.admin_chat_id:
            logger.warning("ADMIN_CHAT_ID não configurado; pedido de %s ficou pendente.", usuario.chat_id)
            return

        arroba = f" (@{escape(usuario.username)})" if usuario.username else ""
        teclado = {
            "inline_keyboard": [
                [
                    {"text": "✅ Aprovar", "callback_data": f"adm:aprovar:{usuario.chat_id}"},
                    {"text": "❌ Recusar", "callback_data": f"adm:recusar:{usuario.chat_id}"},
                ]
            ]
        }
        self.bot.send_message(
            self.admin_chat_id,
            f"🔐 <b>Novo pedido de acesso ao Radar de Passagens</b>\n\n"
            f"<b>Nome:</b> {escape(usuario.nome)}{arroba}\n"
            f"<b>Chat ID:</b> <code>{escape(usuario.chat_id)}</code>\n\n"
            f"Deseja autorizar esta pessoa a monitorar passagens?",
            reply_markup=teclado,
        )

    def _tratar_comando_admin(self, admin: UsuarioBot, texto: str) -> bool:
        partes = texto.split()
        cmd = partes[0].lower()

        if cmd == "/usuarios":
            usuarios = self.db.listar_usuarios()
            linhas = ["<b>👥 Usuários cadastrados:</b>", ""]
            for u in usuarios:
                tag = "👑" if u.is_admin else {"aprovado": "✅", "pendente": "⏳", "recusado": "❌", "bloqueado": "🚫"}.get(u.status, "•")
                arroba = f" (@{escape(u.username)})" if u.username else ""
                qtd_rotas = len(self.db.listar_monitores_usuario(u.chat_id, apenas_ativos=True))
                linhas.append(
                    f"{tag} <b>{escape(u.nome)}</b>{arroba} — <code>{escape(u.chat_id)}</code> "
                    f"[{u.status} | {qtd_rotas} rota(s)]"
                )
            linhas.extend(
                [
                    "",
                    "<i>Comandos admin: /aprovar ID | /recusar ID | /revogar ID</i>",
                ]
            )
            self.bot.send_message(admin.chat_id, "\n".join(linhas))
            return True

        if cmd in {"/aprovar", "/recusar", "/revogar"}:
            if len(partes) < 2:
                self.bot.send_message(admin.chat_id, f"Uso: <code>{cmd} CHAT_ID</code>")
                return True
            alvo_id = partes[1].strip()
            acao = "aprovar" if cmd == "/aprovar" else ("recusar" if cmd == "/recusar" else "revogar")
            msg_res = self._executar_decisao_admin(alvo_id, acao)
            self.bot.send_message(admin.chat_id, msg_res)
            return True

        return False

    def _executar_decisao_admin(self, alvo_id: str, acao: str) -> str:
        alvo = self.db.obter_usuario(alvo_id)
        if alvo is None:
            return f"⚠️ Usuário <code>{escape(alvo_id)}</code> não encontrado."
        if alvo.is_admin and acao != "aprovar":
            return "⚠️ Não é possível revogar o próprio administrador."

        if acao == "aprovar":
            self.db.atualizar_status_usuario(alvo_id, "aprovado")
            alvo_atualizado = self.db.obter_usuario(alvo_id)
            assert alvo_atualizado is not None
            self.bot.send_message(
                alvo_id,
                "🎉 <b>Seu acesso foi aprovado!</b>\n\n"
                "Vamos configurar sua primeira busca de passagens agora.",
            )
            self._iniciar_cadastro_rota(alvo_atualizado)
            return f"✅ Usuário <b>{escape(alvo.nome)}</b> (<code>{escape(alvo_id)}</code>) aprovado e notificado!"

        novo_status = "recusado" if acao == "recusar" else "bloqueado"
        self.db.atualizar_status_usuario(alvo_id, novo_status)
        self.bot.send_message(
            alvo_id,
            "🚫 Seu acesso ao Radar de Passagens não foi autorizado pelo administrador.",
        )
        verbo = "recusado" if acao == "recusar" else "revogado"
        return f"❌ Acesso de <b>{escape(alvo.nome)}</b> (<code>{escape(alvo_id)}</code>) {verbo}."

    # ------------------------------------------------------------------
    # Menus e cadastro guiado (wizard)
    # ------------------------------------------------------------------

    def _enviar_menu_principal(self, usuario: UsuarioBot) -> None:
        rotas_ativas = self.db.listar_monitores_usuario(usuario.chat_id, apenas_ativos=True)
        teclado = {
            "inline_keyboard": [
                [{"text": "➕ Cadastrar nova rota", "callback_data": "usr:nova"}],
                [{"text": f"📋 Minhas rotas ({len(rotas_ativas)}/{self.max_rotas})", "callback_data": "usr:minhas"}],
            ]
        }
        extra_admin = "\n• /usuarios — gerenciar autorizações (admin)" if usuario.is_admin else ""
        self.bot.send_message(
            usuario.chat_id,
            f"✈️ <b>Radar de Passagens Aéreas</b>\n\n"
            f"Olá, <b>{escape(usuario.nome)}</b>! Você tem <b>{len(rotas_ativas)}/{self.max_rotas}</b> rota(s) ativa(s).\n\n"
            f"As buscas rodam automaticamente às <b>08:00 e 20:00 (BRT)</b>, com alertas imediatos em quedas/alvo "
            f"e relatório resumido a cada <b>{self.relatorio_dias} dias</b>.\n\n"
            f"Comandos rápidos:\n"
            f"• /nova — cadastrar nova rota\n"
            f"• /minhas — pausar, retomar ou remover rotas\n"
            f"• /cancelar — cancelar cadastro atual{extra_admin}",
            reply_markup=teclado,
        )

    def _iniciar_cadastro_rota(self, usuario: UsuarioBot) -> None:
        ativas = self.db.listar_monitores_usuario(usuario.chat_id, apenas_ativos=True)
        if len(ativas) >= self.max_rotas:
            self.bot.send_message(
                usuario.chat_id,
                f"⚠️ Você já atingiu o limite de <b>{self.max_rotas} rotas ativas</b>.\n"
                f"Use /minhas para pausar ou remover uma rota antes de cadastrar outra.",
            )
            self._enviar_lista_rotas(usuario)
            return

        self.db.atualizar_etapa_cadastro(usuario.chat_id, "aguardando_trajeto", {})
        self.bot.send_message(
            usuario.chat_id,
            "✈️ <b>Passo 1 de 4 — Trajeto</b>\n\n"
            "Qual é a <b>origem e o destino</b> (códigos IATA de 3 letras)?\n"
            "Exemplos: <code>GIG OPO</code>, <code>GRU LIS</code>, <code>LIS CDG</code>\n\n"
            "<i>(Envie /cancelar a qualquer momento para sair.)</i>",
        )

    def _processar_etapa_cadastro(self, usuario: UsuarioBot, texto: str) -> None:
        etapa = usuario.etapa_cadastro
        rascunho = dict(usuario.rascunho)

        if etapa == "aguardando_trajeto":
            trajeto = parsear_trajeto(texto)
            if not trajeto:
                self.bot.send_message(
                    usuario.chat_id,
                    "❌ Não consegui identificar dois códigos de aeroporto válidos.\n"
                    "Envie dois códigos IATA de 3 letras separados por espaço, ex: <code>GIG OPO</code> ou <code>GRU MAD</code>.",
                )
                return
            rascunho["origem"], rascunho["destino"] = trajeto
            self.db.atualizar_etapa_cadastro(usuario.chat_id, "aguardando_periodo", rascunho)
            self.bot.send_message(
                usuario.chat_id,
                f"✅ Trajeto: <b>{trajeto[0]} → {trajeto[1]}</b>\n\n"
                f"📅 <b>Passo 2 de 4 — Período da viagem</b>\n"
                f"Informe o intervalo desejado ou uma data fixa:\n"
                f"• Ex: <code>agosto a outubro 2027</code>\n"
                f"• Ex: <code>01/08/2027 a 31/10/2027</code>\n"
                f"• Ex (data fixa): <code>15/09/2027</code>",
            )
            return

        if etapa == "aguardando_periodo":
            periodo = parsear_periodo(texto)
            if not periodo:
                self.bot.send_message(
                    usuario.chat_id,
                    "❌ Não entendi o período (ou a data já passou).\n"
                    "Tente algo como <code>agosto a outubro 2027</code> ou <code>01/08/2027 a 31/10/2027</code>.",
                )
                return
            rascunho["data_ida_inicio"], rascunho["data_ida_fim"] = periodo
            self.db.atualizar_etapa_cadastro(usuario.chat_id, "aguardando_duracao", rascunho)
            teclado = {
                "inline_keyboard": [
                    [
                        {"text": "7 dias", "callback_data": "wiz:dur:7"},
                        {"text": "10 dias", "callback_data": "wiz:dur:10"},
                        {"text": "15 dias", "callback_data": "wiz:dur:15"},
                    ],
                    [
                        {"text": "20 dias", "callback_data": "wiz:dur:20"},
                        {"text": "Somente ida", "callback_data": "wiz:dur:0"},
                    ],
                ]
            }
            self.bot.send_message(
                usuario.chat_id,
                f"✅ Período: <b>{periodo[0]} a {periodo[1]}</b>\n\n"
                f"🗓️ <b>Passo 3 de 4 — Ida e volta ou somente ida?</b>\n"
                f"Toque em uma opção abaixo ou digite o número de dias da viagem (ou <code>somente ida</code>):",
                reply_markup=teclado,
            )
            return

        if etapa == "aguardando_duracao":
            duracao = parsear_duracao(texto)
            if duracao is None:
                self.bot.send_message(
                    usuario.chat_id,
                    "❌ Informe um número de dias entre 1 e 180 (ex: <code>15</code>) ou digite <code>somente ida</code>.",
                )
                return
            self._avancar_para_preco(usuario.chat_id, rascunho, duracao)
            return

        if etapa == "aguardando_preco":
            parsed = parsear_preco_e_moeda(texto)
            if not parsed:
                self.bot.send_message(
                    usuario.chat_id,
                    "❌ Informe um valor numérico válido para o preço-alvo.\n"
                    "Exemplos: <code>3500</code>, <code>3500 BRL</code> ou <code>600 EUR</code>.",
                )
                return
            preco_alvo, moeda = parsed
            self._concluir_cadastro_rota(usuario, rascunho, preco_alvo, moeda)

    def _avancar_para_preco(self, chat_id: str, rascunho: dict[str, Any], duracao: int) -> None:
        rascunho["duracao_dias"] = duracao
        self.db.atualizar_etapa_cadastro(chat_id, "aguardando_preco", rascunho)
        dur_txt = f"Ida e volta ({duracao} dias)" if duracao > 0 else "Somente ida"
        self.bot.send_message(
            chat_id,
            f"✅ Tipo: <b>{dur_txt}</b>\n\n"
            f"💰 <b>Passo 4 de 4 — Preço-alvo</b>\n"
            f"Qual preço máximo você quer monitorar (para 1 adulto)?\n"
            f"Exemplos: <code>3500</code> (em BRL) ou <code>650 EUR</code>",
        )

    def _concluir_cadastro_rota(
        self,
        usuario: UsuarioBot,
        rascunho: dict[str, Any],
        preco_alvo: float,
        moeda: str,
    ) -> None:
        origem = str(rascunho["origem"])
        destino = str(rascunho["destino"])
        inicio = str(rascunho["data_ida_inicio"])
        fim = str(rascunho["data_ida_fim"])
        duracao = int(rascunho.get("duracao_dias", 15))
        pais, idioma = MERCADO_POR_MOEDA.get(moeda, ("BR", "pt-BR"))

        ativas = self.db.listar_monitores_usuario(usuario.chat_id, apenas_ativos=True)
        if len(ativas) >= self.max_rotas:
            self.db.atualizar_etapa_cadastro(usuario.chat_id, None, None)
            self.bot.send_message(
                usuario.chat_id,
                f"⚠️ Limite de {self.max_rotas} rotas ativas atingido. Remova ou pause uma rota em /minhas.",
            )
            return

        monitor_id = self.db.criar_monitor(
            chat_id=usuario.chat_id,
            origem=origem,
            destino=destino,
            data_ida_inicio=inicio,
            data_ida_fim=fim,
            duracao_dias=duracao,
            intervalo_dias=7,
            moeda=moeda,
            pais=pais,
            idioma=idioma,
            adultos=1,
            classe="economy",
            preco_alvo=preco_alvo,
        )
        self.db.atualizar_etapa_cadastro(usuario.chat_id, None, None)

        dur_txt = f"Ida e volta ({duracao} dias)" if duracao > 0 else "Somente ida"
        periodo_txt = f"{inicio} a {fim}" if inicio != fim else inicio
        numero_rota = len(self.db.listar_monitores_usuario(usuario.chat_id))
        self.bot.send_message(
            usuario.chat_id,
            f"🎉 <b>Rota {numero_rota} cadastrada com sucesso!</b>\n\n"
            f"<b>Trajeto:</b> {escape(origem)} → {escape(destino)}\n"
            f"<b>Período:</b> {escape(periodo_txt)}\n"
            f"<b>Tipo:</b> {escape(dur_txt)}\n"
            f"<b>Preço-alvo:</b> {preco_alvo:.2f} {escape(moeda)} (1 adulto | mercado {escape(pais)})\n\n"
            f"Você receberá alertas imediatos às 08:00/20:00 (BRT) quando o preço cair ou atingir seu alvo, "
            f"além de um relatório resumido a cada <b>{self.relatorio_dias} dias</b>.\n"
            f"Use /minhas para gerenciar suas rotas.",
        )

    def _enviar_lista_rotas(self, usuario: UsuarioBot) -> None:
        rotas = self.db.listar_monitores_usuario(usuario.chat_id)
        if not rotas:
            teclado = {"inline_keyboard": [[{"text": "➕ Cadastrar primeira rota", "callback_data": "usr:nova"}]]}
            self.bot.send_message(
                usuario.chat_id,
                "📋 Você ainda não tem nenhuma rota cadastrada.",
                reply_markup=teclado,
            )
            return

        linhas = ["<b>📋 Suas rotas monitoradas:</b>", ""]
        botoes: list[list[dict[str, str]]] = []
        for idx_usuario, m in enumerate(rotas, start=1):
            status_ico = "🟢 Ativa" if m.ativo else "⏸ Pausada"
            periodo = f"{m.data_ida_inicio} a {m.data_ida_fim}" if m.data_ida_inicio != m.data_ida_fim else m.data_ida_inicio
            dur = f"{m.duracao_dias}d" if m.duracao_dias > 0 else "só ida"
            linhas.append(
                f"<b>Rota {idx_usuario}</b> — {escape(m.origem)}→{escape(m.destino)} ({status_ico})\n"
                f"    {escape(periodo)} | {dur} | Alvo: <b>{m.preco_alvo:.2f} {escape(m.moeda)}</b>"
            )
            acao_toggle = ("⏸ Pausar", f"mon:pausar:{m.id}") if m.ativo else ("▶️ Retomar", f"mon:retomar:{m.id}")
            botoes.append(
                [
                    {"text": f"{acao_toggle[0]} Rota {idx_usuario}", "callback_data": acao_toggle[1]},
                    {"text": f"🗑️ Remover Rota {idx_usuario}", "callback_data": f"mon:remover:{m.id}"},
                ]
            )

        ativas = sum(1 for m in rotas if m.ativo)
        if ativas < self.max_rotas:
            botoes.append([{"text": "➕ Cadastrar nova rota", "callback_data": "usr:nova"}])

        self.bot.send_message(
            usuario.chat_id,
            "\n".join(linhas),
            reply_markup={"inline_keyboard": botoes},
        )

    # ------------------------------------------------------------------
    # Cliques em botões inline (callback_query)
    # ------------------------------------------------------------------

    def _tratar_callback(self, callback: dict[str, Any]) -> None:
        callback_id = str(callback.get("id") or "")
        data = str(callback.get("data") or "")
        remetente = callback.get("from") or {}
        chat_id = str(remetente.get("id") or "")
        msg = callback.get("message") or {}
        msg_id = msg.get("message_id")

        usuario = self.db.obter_usuario(chat_id)
        if usuario is None:
            self.bot.answer_callback_query(callback_id, "Envie /start primeiro.")
            return

        # Ações do administrador (aprovar/recusar)
        if data.startswith("adm:"):
            if not usuario.is_admin:
                self.bot.answer_callback_query(callback_id, "Apenas o administrador pode fazer isso.")
                return
            _, acao, alvo_id = data.split(":", 2)
            res = self._executar_decisao_admin(alvo_id, acao)
            self.bot.answer_callback_query(callback_id, "Ação aplicada!")
            if isinstance(msg_id, int):
                self.bot.edit_message_text(chat_id, msg_id, res)
            return

        if usuario.status != "aprovado":
            self.bot.answer_callback_query(callback_id, "Aguardando aprovação do administrador.")
            return

        if data == "usr:nova":
            self.bot.answer_callback_query(callback_id)
            self._iniciar_cadastro_rota(usuario)
            return

        if data == "usr:minhas":
            self.bot.answer_callback_query(callback_id)
            self._enviar_lista_rotas(usuario)
            return

        if data.startswith("wiz:dur:"):
            if usuario.etapa_cadastro != "aguardando_duracao":
                self.bot.answer_callback_query(callback_id, "Etapa já concluída.")
                return
            duracao = int(data.split(":")[2])
            self.bot.answer_callback_query(callback_id, "Selecionado!")
            self._avancar_para_preco(usuario.chat_id, dict(usuario.rascunho), duracao)
            return

        if data.startswith("mon:"):
            _, acao, mid_str = data.split(":", 2)
            monitor_id = int(mid_str)
            if acao == "pausar":
                self.db.alternar_monitor_ativo(monitor_id, usuario.chat_id, False)
                self.bot.answer_callback_query(callback_id, "Rota pausada.")
            elif acao == "retomar":
                ativas = self.db.listar_monitores_usuario(usuario.chat_id, apenas_ativos=True)
                if len(ativas) >= self.max_rotas:
                    self.bot.answer_callback_query(
                        callback_id, f"Limite de {self.max_rotas} rotas ativas atingido."
                    )
                    return
                self.db.alternar_monitor_ativo(monitor_id, usuario.chat_id, True)
                self.bot.answer_callback_query(callback_id, "Rota retomada.")
            elif acao == "remover":
                self.db.remover_monitor(monitor_id, usuario.chat_id)
                self.bot.answer_callback_query(callback_id, "Rota removida.")
            self._enviar_lista_rotas(usuario)


def processar_atualizacoes_pendentes(
    db: HistoricoVoosDB,
    config: AppConfig,
    timeout_long_polling: int = 0,
) -> int:
    """Busca e processa todas as atualizações pendentes do Telegram Bot.

    Quando `HOSTINGER_API_URL` está configurado (modo Webhook ativo na Hostinger),
    pula o `getUpdates` para evitar conflito com o Webhook do Telegram.
    """
    if config.notificacao.hostinger_api_url:
        logger.info(
            "HOSTINGER_API_URL configurado (modo Webhook ativo). Pulando getUpdates."
        )
        return 0

    token = config.notificacao.telegram_bot_token
    if not token:
        logger.debug("TELEGRAM_BOT_TOKEN ausente; pulando sincronização de mensagens do bot.")
        return 0

    db.garantir_admin_e_rota_padrao(config.notificacao.admin_chat_id, config.rota)
    bot = TelegramBotClient(token)
    controller = RadarBotController(
        db=db,
        bot=bot,
        admin_chat_id=config.notificacao.admin_chat_id,
        max_rotas_por_usuario=config.notificacao.max_rotas_por_usuario,
        relatorio_dias=config.notificacao.relatorio_periodico_dias,
    )

    ultimo_offset = db.obter_telegram_offset()
    offset_consulta = ultimo_offset + 1 if ultimo_offset > 0 else None

    try:
        updates = bot.get_updates(offset=offset_consulta, timeout=timeout_long_polling)
    except Exception as exc:  # noqa: BLE001
        logger.error("Falha ao consultar getUpdates do Telegram: %s", exc)
        return 0

    processados = 0
    maior_id = ultimo_offset
    for update in updates:
        update_id = int(update.get("update_id", 0))
        try:
            controller.processar_update(update)
            processados += 1
        except Exception as exc:  # noqa: BLE001
            logger.exception("Erro ao processar update_id=%d: %s", update_id, exc)
        if update_id > maior_id:
            maior_id = update_id

    if maior_id > ultimo_offset:
        db.salvar_telegram_offset(maior_id)

    if processados > 0:
        logger.info("Processados %d update(s) do Telegram (offset=%d).", processados, maior_id)
    return processados


def _construir_parser_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Processador de mensagens e autorizações do bot Telegram."
    )
    parser.add_argument(
        "--env",
        type=str,
        default=None,
        help="Caminho alternativo para o arquivo .env.",
    )
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument(
        "--once",
        action="store_true",
        help="Processa todas as mensagens pendentes uma única vez e encerra (padrão).",
    )
    grupo.add_argument(
        "--polling",
        action="store_true",
        help="Mantém escuta contínua em tempo real (pressione Ctrl+C para encerrar).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    args = _construir_parser_cli().parse_args(argv)
    config = carregar_configuracoes(env_path=args.env)
    configurar_logging(config.log_path, config.log_level)
    db = HistoricoVoosDB(config.db_path)

    if args.polling:
        logger.info("Bot iniciado em modo --polling (tempo real). Ctrl+C para parar.")
        try:
            while True:
                processar_atualizacoes_pendentes(db, config, timeout_long_polling=25)
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("Bot encerrado pelo usuário.")
        return 0

    total = processar_atualizacoes_pendentes(db, config, timeout_long_polling=0)
    print(f"Bot sincronizado com sucesso ({total} atualização(ões) processada(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
