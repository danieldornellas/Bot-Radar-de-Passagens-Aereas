"""Módulo de notificações (Telegram Bot API e E-mail SMTP) para alertas de preço."""

from __future__ import annotations

from dataclasses import dataclass
from email.message import EmailMessage
from html import escape
import logging
from pathlib import Path
import smtplib
import ssl

import httpx

from config import APP_VERSION, ConfigNotificacao, ConfigRota
from database import EstatisticasRota, RegistroVoo

logger = logging.getLogger("monitor_passagens.notifier")


@dataclass(frozen=True)
class AvaliacaoAlerta:
    """Resultado da avaliação dos critérios de notificação."""

    deve_notificar: bool
    motivos: tuple[str, ...]
    preco_atual: float
    preco_alvo: float
    preco_anterior: float | None
    variacao_absoluta: float | None
    variacao_percentual: float | None


@dataclass(frozen=True)
class ResultadoJanelaAlerta:
    """Resumo de uma janela de datas disparada durante varredura de período."""

    registro: RegistroVoo
    avaliacao: AvaliacaoAlerta
    menor_historico: RegistroVoo | None = None


def avaliar_criterio_alerta(
    preco_atual: float,
    preco_alvo: float,
    ultima_consulta: RegistroVoo | None,
    margem_aproximacao_pct: float = 20.0,
    modo_alerta: str = "alvo",
) -> AvaliacaoAlerta:
    """Avalia se uma notificação deve ser enviada conforme as regras da rota.

    Regras de disparo:
      a) Menor preço encontrado <= PRECO_ALVO (sempre avisa), OU
      b) Margem de aproximação ativa (> 0%) e preço dentro de `preco_alvo * (1 + margem/100)`
         ao entrar na faixa ou cair dentro dela, OU
      c) Modo `diario`: qualquer queda de preço em relação à última consulta no banco.
    """
    motivos: list[str] = []
    preco_anterior = ultima_consulta.preco if ultima_consulta else None
    variacao_abs: float | None = None
    variacao_pct: float | None = None

    if preco_anterior is not None:
        variacao_abs = round(preco_atual - preco_anterior, 2)
        if preco_anterior > 0:
            variacao_pct = round((variacao_abs / preco_anterior) * 100.0, 2)

    if preco_atual <= preco_alvo:
        motivos.append(
            f"🎯 Preço atingiu ou ficou abaixo do alvo ({preco_atual:.2f} <= {preco_alvo:.2f})"
        )
    elif margem_aproximacao_pct > 0:
        teto_margem = round(preco_alvo * (1.0 + margem_aproximacao_pct / 100.0), 2)
        if preco_atual <= teto_margem:
            entrou_ou_caiu = (
                preco_anterior is None
                or preco_anterior > teto_margem
                or preco_atual < preco_anterior
            )
            if entrou_ou_caiu:
                dif_pct = round(((preco_atual - preco_alvo) / preco_alvo) * 100.0, 1)
                motivos.append(
                    f"🔥 Próximo do alvo (+{dif_pct:.1f}%, dentro da margem de {margem_aproximacao_pct:.0f}% até {teto_margem:.2f})"
                )

    if modo_alerta == "diario" and preco_anterior is not None and preco_atual < preco_anterior:
        queda = preco_anterior - preco_atual
        pct_txt = f" ({abs(variacao_pct):.1f}%)" if variacao_pct is not None else ""
        motivos.append(
            f"🟢📉 Queda de {queda:.2f}{pct_txt} em relação à última consulta ({preco_anterior:.2f})"
        )

    return AvaliacaoAlerta(
        deve_notificar=bool(motivos),
        motivos=tuple(motivos),
        preco_atual=preco_atual,
        preco_alvo=preco_alvo,
        preco_anterior=preco_anterior,
        variacao_absoluta=variacao_abs,
        variacao_percentual=variacao_pct,
    )


class Notificador:
    """Envia alertas formatados por Telegram e/ou E-mail SMTP sem quebrar a execução."""

    def __init__(self, config: ConfigNotificacao, timeout_segundos: int = 15) -> None:
        self.config = config
        self.timeout_segundos = timeout_segundos

    def notificar_se_necessario(
        self,
        rota: ConfigRota,
        melhor_voo: RegistroVoo,
        avaliacao: AvaliacaoAlerta,
        menor_historico: RegistroVoo | None = None,
        telegram_chat_id: str | None = None,
    ) -> bool:
        """Dispara alerta individual quando `avaliacao.deve_notificar` for True."""
        if not avaliacao.deve_notificar:
            logger.info("Critérios de alerta não atingidos. Nenhuma notificação enviada.")
            return False

        if self.config.canal == "none":
            logger.info(
                "Alerta disparado (%s), mas NOTIFICACAO_CANAL está como 'none'.",
                "; ".join(avaliacao.motivos),
            )
            return False

        assunto = (
            f"[Alerta Voo] {rota.origem}->{rota.destino}: "
            f"{melhor_voo.preco:.2f} {rota.moeda} ({melhor_voo.companhia})"
        )
        texto = self._montar_texto_plano(rota, melhor_voo, avaliacao, menor_historico)
        html = self._montar_html(rota, melhor_voo, avaliacao, menor_historico)
        return self._despachar(
            assunto=assunto,
            texto_plano=texto,
            html=html,
            telegram_chat_id=telegram_chat_id,
        )

    def notificar_varredura_consolidada(
        self,
        rota: ConfigRota,
        alertas: list[ResultadoJanelaAlerta],
        melhor_geral: RegistroVoo,
        total_janelas_consultadas: int,
        telegram_chat_id: str | None = None,
    ) -> bool:
        """Envia um único alerta consolidado com todas as janelas disparadas na varredura."""
        if not alertas:
            logger.info(
                "Nenhuma janela da varredura atingiu os critérios de alerta. Nenhuma notificação enviada."
            )
            return False

        if self.config.canal == "none":
            logger.info(
                "%d janela(s) dispararam alerta na varredura, mas NOTIFICACAO_CANAL está como 'none'.",
                len(alertas),
            )
            return False

        alertas_ordenados = sorted(alertas, key=lambda item: item.registro.preco)
        top = alertas_ordenados[0].registro
        assunto = (
            f"[Alerta Varredura] {rota.origem}->{rota.destino}: "
            f"a partir de {top.preco:.2f} {rota.moeda} ({len(alertas_ordenados)} oferta(s))"
        )
        texto = self._montar_texto_varredura(
            rota, alertas_ordenados, melhor_geral, total_janelas_consultadas
        )
        html = self._montar_html_varredura(
            rota, alertas_ordenados, melhor_geral, total_janelas_consultadas
        )
        return self._despachar(
            assunto=assunto,
            texto_plano=texto,
            html=html,
            telegram_chat_id=telegram_chat_id,
        )

    def enviar_relatorio_periodico(
        self,
        rota: ConfigRota,
        resultados_atuais: list[ResultadoJanelaAlerta],
        estatisticas: EstatisticasRota | None,
        total_janelas_consultadas: int,
        telegram_chat_id: str | None = None,
    ) -> bool:
        """Envia o relatório periódico de acompanhamento de preços (ex: a cada 3 dias)."""
        if not resultados_atuais:
            return False

        if self.config.canal == "none":
            logger.info(
                "Relatório periódico pronto, mas NOTIFICACAO_CANAL está como 'none'."
            )
            return False

        ordenados = sorted(resultados_atuais, key=lambda item: item.registro.preco)
        melhor = ordenados[0].registro
        assunto = (
            f"[Relatório {self.config.relatorio_periodico_dias}d] {rota.origem}->{rota.destino}: "
            f"menor hoje {melhor.preco:.2f} {rota.moeda}"
        )
        texto = self._montar_texto_relatorio_periodico(
            rota, ordenados, estatisticas, total_janelas_consultadas
        )
        html = self._montar_html_relatorio_periodico(
            rota, ordenados, estatisticas, total_janelas_consultadas
        )
        return self._despachar(
            assunto=assunto,
            texto_plano=texto,
            html=html,
            telegram_chat_id=telegram_chat_id,
        )

    def _despachar(
        self,
        assunto: str,
        texto_plano: str,
        html: str,
        telegram_chat_id: str | None = None,
    ) -> bool:
        enviado = False
        if self.config.canal in {"telegram", "both"}:
            enviado = self._enviar_telegram_html(html, chat_id_override=telegram_chat_id) or enviado

        # E-mail permanece apenas para o destinatário padrão (admin)
        if self.config.canal in {"email", "both"} and (
            telegram_chat_id is None or telegram_chat_id == self.config.admin_chat_id
        ):
            enviado = self._enviar_email_conteudo(assunto, texto_plano, html) or enviado

        return enviado

    @staticmethod
    def _extrair_url(link_ou_detalhes: str) -> str | None:
        for parte in link_ou_detalhes.split("|"):
            texto = parte.strip()
            if texto.startswith("https://") or texto.startswith("http://"):
                return texto
        return None

    @staticmethod
    def _extrair_tempo_voo(link_ou_detalhes: str) -> str | None:
        """Extrai o tempo total de voo (ex: 'Total 13h20m') do campo link_ou_detalhes."""
        for parte in link_ou_detalhes.split("|"):
            texto = parte.strip()
            if texto.startswith("Total "):
                return texto.replace("Total ", "", 1).strip()
        return None

    @staticmethod
    def _montar_texto_plano(
        rota: ConfigRota,
        melhor_voo: RegistroVoo,
        avaliacao: AvaliacaoAlerta,
        menor_historico: RegistroVoo | None,
    ) -> str:
        datas = f"{rota.data_ida} -> {rota.data_volta}" if rota.data_volta else f"{rota.data_ida} (só ida)"
        linhas = [
            f"ALERTA DE PASSAGEM AÉREA: {rota.origem} -> {rota.destino}",
            "",
            "Motivo(s):",
            *[f"  - {m}" for m in avaliacao.motivos],
            "",
            f"Menor preço atual: {melhor_voo.preco:.2f} {rota.moeda}",
            f"Preço-alvo: {rota.preco_alvo:.2f} {rota.moeda}",
        ]
        if avaliacao.preco_anterior is not None and avaliacao.variacao_absoluta is not None:
            sinal = "+" if avaliacao.variacao_absoluta > 0 else ""
            pct = f" ({sinal}{avaliacao.variacao_percentual:.1f}%)" if avaliacao.variacao_percentual is not None else ""
            linhas.append(
                f"Última consulta: {avaliacao.preco_anterior:.2f} {rota.moeda} "
                f"(variação: {sinal}{avaliacao.variacao_absoluta:.2f} {rota.moeda}{pct})"
            )
        if menor_historico is not None:
            linhas.append(
                f"Menor preço histórico: {menor_historico.preco:.2f} {rota.moeda} "
                f"em {menor_historico.data_hora_consulta}"
            )

        linhas.extend(
            [
                "",
                f"Datas: {datas}",
                f"Passageiros: {rota.adultos} adulto(s) | Classe: {rota.classe}",
                f"Mercado/Moeda: {rota.pais} / {rota.moeda}",
                f"Companhia: {melhor_voo.companhia}",
                f"Escalas: {melhor_voo.escalas}",
                f"Detalhes/Link: {melhor_voo.link_ou_detalhes}",
                f"Consultado em: {melhor_voo.data_hora_consulta}",
            ]
        )
        return "\n".join(linhas)

    @staticmethod
    def _montar_html(
        rota: ConfigRota,
        melhor_voo: RegistroVoo,
        avaliacao: AvaliacaoAlerta,
        menor_historico: RegistroVoo | None,
    ) -> str:
        datas = f"{rota.data_ida} → {rota.data_volta}" if rota.data_volta else f"{rota.data_ida} (só ida)"
        motivos_html = "\n".join(f"• {escape(m)}" for m in avaliacao.motivos)
        partes = [
            f"<b>✈️ Alerta de Passagem: {escape(rota.origem)} → {escape(rota.destino)}</b>",
            "",
            f"<b>Motivo(s):</b>\n{motivos_html}",
            "",
            f"<b>Preço atual:</b> {melhor_voo.preco:.2f} {escape(rota.moeda)}",
            f"<b>Preço-alvo:</b> {rota.preco_alvo:.2f} {escape(rota.moeda)}",
        ]
        if avaliacao.preco_anterior is not None and avaliacao.variacao_absoluta is not None:
            sinal = "+" if avaliacao.variacao_absoluta > 0 else ""
            pct = f" ({sinal}{avaliacao.variacao_percentual:.1f}%)" if avaliacao.variacao_percentual is not None else ""
            partes.append(
                f"<b>Última consulta:</b> {avaliacao.preco_anterior:.2f} {escape(rota.moeda)} "
                f"({sinal}{avaliacao.variacao_absoluta:.2f}{pct})"
            )
        if menor_historico is not None:
            partes.append(
                f"<b>Menor histórico:</b> {menor_historico.preco:.2f} {escape(rota.moeda)}"
            )

        url = Notificador._extrair_url(melhor_voo.link_ou_detalhes)
        resumo_sem_url = melhor_voo.link_ou_detalhes.replace(url, "").rstrip(" |") if url else melhor_voo.link_ou_detalhes
        partes.extend(
            [
                "",
                f"<b>Datas:</b> {escape(datas)}",
                f"<b>Companhia:</b> {escape(melhor_voo.companhia)}",
                f"<b>Escalas:</b> {escape(melhor_voo.escalas)}",
                f"<b>Mercado:</b> {escape(rota.pais)} | <b>Adultos:</b> {rota.adultos}",
            ]
        )
        if resumo_sem_url:
            partes.append(f"<b>Horário/Info:</b> {escape(resumo_sem_url)}")
        if url:
            partes.append(f'<a href="{escape(url)}">Abrir no Google Flights</a>')
        return "\n".join(partes)

    @staticmethod
    def _montar_texto_varredura(
        rota: ConfigRota,
        alertas: list[ResultadoJanelaAlerta],
        melhor_geral: RegistroVoo,
        total_janelas: int,
    ) -> str:
        periodo = f"{rota.data_ida_inicio} a {rota.data_ida_fim}"
        linhas = [
            f"ALERTA DE VARREDURA: {rota.origem} -> {rota.destino} ({periodo})",
            f"Janelas consultadas: {total_janelas} | Alertas disparados: {len(alertas)}",
            f"Preço-alvo: {rota.preco_alvo:.2f} {rota.moeda} | Adultos: {rota.adultos} | Mercado: {rota.pais}",
            f"Menor preço da varredura: {melhor_geral.preco:.2f} {rota.moeda} "
            f"({melhor_geral.data_ida} -> {melhor_geral.data_volta or 'só ida'} | {melhor_geral.companhia})",
            "",
            "TOP DATAS COM ALERTA:",
        ]
        for idx, item in enumerate(alertas[:8], start=1):
            reg = item.registro
            datas = f"{reg.data_ida} -> {reg.data_volta}" if reg.data_volta else f"{reg.data_ida} (só ida)"
            motivos = "; ".join(item.avaliacao.motivos)
            linhas.append(
                f"  {idx}. {datas} | {reg.preco:.2f} {rota.moeda} | {reg.companhia} ({reg.escalas})"
            )
            linhas.append(f"     Motivo: {motivos}")
            url = Notificador._extrair_url(reg.link_ou_detalhes)
            if url:
                linhas.append(f"     Link: {url}")
        return "\n".join(linhas)

    @staticmethod
    def _emoji_posicao(idx: int) -> str:
        mapa = {1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣", 5: "5️⃣", 6: "6️⃣"}
        return mapa.get(idx, f"{idx}.")

    @staticmethod
    def _montar_html_varredura(
        rota: ConfigRota,
        alertas: list[ResultadoJanelaAlerta],
        melhor_geral: RegistroVoo,
        total_janelas: int,
    ) -> str:
        periodo = f"{rota.data_ida_inicio} a {rota.data_ida_fim}"
        datas_top = (
            f"{melhor_geral.data_ida} → {melhor_geral.data_volta}"
            if melhor_geral.data_volta
            else f"{melhor_geral.data_ida} (só ida)"
        )
        margem_txt = (
            f" (+{rota.margem_aproximacao_pct:.0f}% margem)"
            if rota.margem_aproximacao_pct > 0
            else ""
        )
        partes = [
            f"<b>✈️ Radar de Passagens: {escape(rota.origem)} → {escape(rota.destino)}</b>",
            f"<b>Período:</b> {escape(periodo)} ({total_janelas} janelas)",
            f"<b>Alvo:</b> {rota.preco_alvo:.2f} {escape(rota.moeda)}{escape(margem_txt)} | "
            f"<b>Adultos:</b> {rota.adultos} | <b>Mercado:</b> {escape(rota.pais)}",
            "",
            f"<b>🏆 Melhor oferta:</b> {melhor_geral.preco:.2f} {escape(rota.moeda)} "
            f"({escape(datas_top)} | {escape(melhor_geral.companhia)})",
            "",
            f"<b>Destaques com alerta ({len(alertas)}):</b>",
        ]
        blocos: list[str] = []
        for idx, item in enumerate(alertas[:6], start=1):
            reg = item.registro
            datas = f"{reg.data_ida} → {reg.data_volta}" if reg.data_volta else f"{reg.data_ida} (só ida)"
            motivos = " | ".join(item.avaliacao.motivos)
            var_txt = Notificador._formatar_variacao_curta(item.avaliacao)
            tempo_voo = Notificador._extrair_tempo_voo(reg.link_ou_detalhes)
            tempo_txt = f"⏱ {escape(tempo_voo)} | " if tempo_voo else ""
            url = Notificador._extrair_url(reg.link_ou_detalhes)
            link_linha = f'\n    🔗 <a href="{escape(url)}">Ver voo no Google Flights</a>' if url else ""
            blocos.append(
                f"{Notificador._emoji_posicao(idx)} <b>{reg.preco:.2f} {escape(rota.moeda)}</b> ({escape(var_txt)})\n"
                f"    📅 {escape(datas)} | {escape(reg.companhia)}\n"
                f"    {tempo_txt}🛫 {escape(reg.escalas)}\n"
                f"    <i>{escape(motivos)}</i>{link_linha}"
            )
        partes.append("\n\n".join(blocos))
        if len(alertas) > 6:
            partes.append(f"\n<i>... e mais {len(alertas) - 6} data(s) salvas no histórico.</i>")
        partes.append(f"\n<i>Radar de Passagens v{APP_VERSION}</i>")
        return "\n".join(partes)

    @staticmethod
    def _formatar_variacao_curta(avaliacao: AvaliacaoAlerta) -> str:
        if avaliacao.variacao_absoluta is None:
            return "🆕 1ª medição"
        if avaliacao.variacao_absoluta < 0:
            pct = f" ({avaliacao.variacao_percentual:.1f}%)" if avaliacao.variacao_percentual is not None else ""
            return f"🟢📉 {avaliacao.variacao_absoluta:.0f}{pct}"
        if avaliacao.variacao_absoluta > 0:
            pct = f" (+{avaliacao.variacao_percentual:.1f}%)" if avaliacao.variacao_percentual is not None else ""
            return f"🔴📈 +{avaliacao.variacao_absoluta:.0f}{pct}"
        return "➖ estável"

    def _montar_texto_relatorio_periodico(
        self,
        rota: ConfigRota,
        ordenados: list[ResultadoJanelaAlerta],
        estatisticas: EstatisticasRota | None,
        total_janelas: int,
    ) -> str:
        melhor = ordenados[0].registro
        pior = ordenados[-1].registro
        media_hoje = sum(item.registro.preco for item in ordenados) / len(ordenados)
        distancia_alvo = melhor.preco - rota.preco_alvo
        periodo = (
            f"{rota.data_ida_inicio} a {rota.data_ida_fim}"
            if rota.modo_varredura
            else f"{rota.data_ida} -> {rota.data_volta or 'só ida'}"
        )
        linhas = [
            f"RELATÓRIO PERIÓDICO ({self.config.relatorio_periodico_dias} DIAS): {rota.origem} -> {rota.destino}",
            f"Período: {periodo} | Janelas consultadas: {len(ordenados)}/{total_janelas}",
            f"Preço-alvo: {rota.preco_alvo:.2f} {rota.moeda} | Adultos: {rota.adultos} | Mercado: {rota.pais}",
            "",
            f"Panorama hoje: menor {melhor.preco:.2f} | média {media_hoje:.2f} | maior {pior.preco:.2f} {rota.moeda}",
            (
                f"Alvo atingido! ({abs(distancia_alvo):.2f} {rota.moeda} abaixo do alvo)"
                if distancia_alvo <= 0
                else f"Distância até o alvo: +{distancia_alvo:.2f} {rota.moeda}"
            ),
        ]
        if estatisticas is not None:
            linhas.append(
                f"Histórico ({estatisticas.total_registros} medições): "
                f"mínimo {estatisticas.menor_preco:.2f} | média {estatisticas.preco_medio:.2f} | "
                f"máximo {estatisticas.maior_preco:.2f} {rota.moeda}"
            )
        linhas.extend(["", "TOP 5 DATAS MAIS BARATAS HOJE:"])
        for idx, item in enumerate(ordenados[:5], start=1):
            reg = item.registro
            datas = f"{reg.data_ida} -> {reg.data_volta}" if reg.data_volta else f"{reg.data_ida} (só ida)"
            var_txt = self._formatar_variacao_curta(item.avaliacao)
            linhas.append(
                f"  {idx}. {reg.preco:.2f} {rota.moeda} ({var_txt}) | {datas} | {reg.companhia} ({reg.escalas})"
            )
        return "\n".join(linhas)

    def _montar_html_relatorio_periodico(
        self,
        rota: ConfigRota,
        ordenados: list[ResultadoJanelaAlerta],
        estatisticas: EstatisticasRota | None,
        total_janelas: int,
    ) -> str:
        melhor = ordenados[0].registro
        pior = ordenados[-1].registro
        media_hoje = sum(item.registro.preco for item in ordenados) / len(ordenados)
        distancia_alvo = melhor.preco - rota.preco_alvo
        periodo = (
            f"{rota.data_ida_inicio} a {rota.data_ida_fim}"
            if rota.modo_varredura
            else f"{rota.data_ida} → {rota.data_volta or 'só ida'}"
        )
        duracao_txt = (
            f"{rota.duracao_dias} dias (ida/volta)"
            if rota.modo_varredura and rota.duracao_dias
            else ("Somente ida" if not melhor.data_volta else "Ida e volta")
        )
        status_alvo = (
            f"🎯 <b>Dentro do alvo!</b> ({abs(distancia_alvo):.2f} {escape(rota.moeda)} abaixo)"
            if distancia_alvo <= 0
            else f"🎯 <b>Alvo:</b> {rota.preco_alvo:.2f} {escape(rota.moeda)} (faltam {distancia_alvo:.2f} {escape(rota.moeda)})"
        )

        partes = [
            f"<b>📊 Relatório de Preços ({self.config.relatorio_periodico_dias}d): {escape(rota.origem)} → {escape(rota.destino)}</b>",
            f"<b>Período:</b> {escape(periodo)} | {escape(duracao_txt)}",
            f"<b>Janelas:</b> {len(ordenados)}/{total_janelas} | <b>Adultos:</b> {rota.adultos} | <b>Mercado:</b> {escape(rota.pais)}",
            "",
            f"<b>💰 Hoje:</b> menor <b>{melhor.preco:.2f}</b> | média {media_hoje:.2f} | maior {pior.preco:.2f} {escape(rota.moeda)}",
            status_alvo,
        ]

        if estatisticas is not None:
            hist_melhor = estatisticas.melhor_registro_historico
            extra_hist = ""
            if hist_melhor is not None:
                d_hist = (
                    f"{hist_melhor.data_ida}→{hist_melhor.data_volta}"
                    if hist_melhor.data_volta
                    else hist_melhor.data_ida
                )
                extra_hist = f" ({escape(d_hist)})"
            partes.append(
                f"<b>📈 Histórico ({estatisticas.total_registros} registros):</b> "
                f"mín <b>{estatisticas.menor_preco:.2f}</b>{extra_hist} | "
                f"méd {estatisticas.preco_medio:.2f} | máx {estatisticas.maior_preco:.2f} {escape(rota.moeda)}"
            )

        partes.extend(["", "<b>🏆 Top 5 datas mais baratas hoje:</b>", ""])
        blocos: list[str] = []
        for idx, item in enumerate(ordenados[:5], start=1):
            reg = item.registro
            datas = f"{reg.data_ida} → {reg.data_volta}" if reg.data_volta else f"{reg.data_ida} (só ida)"
            var_txt = self._formatar_variacao_curta(item.avaliacao)
            tempo_voo = self._extrair_tempo_voo(reg.link_ou_detalhes)
            tempo_txt = f"⏱ {escape(tempo_voo)} | " if tempo_voo else ""
            url = self._extrair_url(reg.link_ou_detalhes)
            link_linha = f'\n    🔗 <a href="{escape(url)}">Ver voo no Google Flights</a>' if url else ""
            blocos.append(
                f"{self._emoji_posicao(idx)} <b>{reg.preco:.2f} {escape(rota.moeda)}</b> ({escape(var_txt)})\n"
                f"    📅 {escape(datas)} | {escape(reg.companhia)}\n"
                f"    {tempo_txt}🛫 {escape(reg.escalas)}{link_linha}"
            )
        partes.append("\n\n".join(blocos))

        modo_txt = "acompanhamento diário" if rota.modo_alerta == "diario" else (
            f"alvo + margem de {rota.margem_aproximacao_pct:.0f}%"
            if rota.margem_aproximacao_pct > 0
            else "apenas preço-alvo exato"
        )
        partes.append(
            f"\n<i>Alertas: {escape(modo_txt)} | Próximo relatório automático em "
            f"{self.config.relatorio_periodico_dias} dias | Radar v{APP_VERSION}</i>"
        )
        return "\n".join(partes)

    def enviar_grafico_telegram(
        self,
        caminho_png: Path,
        legenda_html: str,
        telegram_chat_id: str | None = None,
    ) -> bool:
        """Envia uma imagem PNG de gráfico de evolução de preços via Telegram sendPhoto."""
        token = self.config.telegram_bot_token
        chat_id = telegram_chat_id or self.config.telegram_chat_id
        if not token or not chat_id or not caminho_png.exists():
            logger.error("Não foi possível enviar gráfico (credenciais ou arquivo ausente).")
            return False

        url = f"https://api.telegram.org/bot{token}/sendPhoto"
        try:
            with caminho_png.open("rb") as fh:
                files = {"photo": (caminho_png.name, fh, "image/png")}
                data = {
                    "chat_id": str(chat_id),
                    "caption": legenda_html[:1000],
                    "parse_mode": "HTML",
                }
                with httpx.Client(timeout=30) as client:
                    resp = client.post(url, data=data, files=files)
                    resp.raise_for_status()
            logger.info("Gráfico PNG enviado com sucesso via Telegram (chat_id=%s).", chat_id)
            return True
        except (httpx.HTTPError, OSError) as exc:
            logger.error("Falha ao enviar gráfico via Telegram: %s", exc)
            return False

    def enviar_aviso_telegram(
        self,
        texto_html: str,
        telegram_chat_id: str | None = None,
    ) -> bool:
        """Envia uma mensagem informativa direta no Telegram (ex: aviso de dias insuficientes para gráfico)."""
        return self._enviar_telegram_html(texto_html, chat_id_override=telegram_chat_id)

    def _enviar_telegram_html(
        self,
        mensagem_html: str,
        chat_id_override: str | None = None,
    ) -> bool:
        token = self.config.telegram_bot_token
        chat_id = chat_id_override or self.config.telegram_chat_id
        if not token or not chat_id:
            logger.error(
                "Credenciais do Telegram ausentes (TELEGRAM_BOT_TOKEN e/ou TELEGRAM_CHAT_ID)."
            )
            return False

        # Telegram limita mensagens a 4096 caracteres
        texto_final = mensagem_html[:4000]
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": texto_final,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        try:
            with httpx.Client(timeout=self.timeout_segundos) as client:
                resposta = client.post(url, json=payload)
                resposta.raise_for_status()
            logger.info("Notificação enviada com sucesso via Telegram (chat_id=%s).", chat_id)
            return True
        except httpx.HTTPError as exc:
            logger.error("Falha ao enviar notificação via Telegram: %s", exc)
            return False

    def _enviar_email_conteudo(self, assunto: str, texto_plano: str, html: str) -> bool:
        cfg = self.config
        if not all([cfg.smtp_host, cfg.smtp_user, cfg.smtp_password, cfg.email_destinatario]):
            logger.error(
                "Credenciais SMTP incompletas (SMTP_HOST, SMTP_USER, SMTP_PASSWORD, EMAIL_DESTINATARIO)."
            )
            return False

        assert cfg.smtp_host is not None
        assert cfg.smtp_user is not None
        assert cfg.smtp_password is not None
        assert cfg.email_destinatario is not None

        remetente = cfg.email_remetente or cfg.smtp_user

        mensagem = EmailMessage()
        mensagem["Subject"] = assunto
        mensagem["From"] = remetente
        mensagem["To"] = cfg.email_destinatario
        mensagem.set_content(texto_plano)
        html_body = html.replace("\n", "<br>")
        mensagem.add_alternative(f"<html><body><p>{html_body}</p></body></html>", subtype="html")

        try:
            contexto_ssl = ssl.create_default_context()
            if cfg.smtp_port == 465 and not cfg.smtp_use_tls:
                with smtplib.SMTP_SSL(
                    cfg.smtp_host,
                    cfg.smtp_port,
                    timeout=self.timeout_segundos,
                    context=contexto_ssl,
                ) as server:
                    server.login(cfg.smtp_user, cfg.smtp_password)
                    server.send_message(mensagem)
            else:
                with smtplib.SMTP(
                    cfg.smtp_host, cfg.smtp_port, timeout=self.timeout_segundos
                ) as server:
                    server.ehlo()
                    if cfg.smtp_use_tls:
                        server.starttls(context=contexto_ssl)
                        server.ehlo()
                    server.login(cfg.smtp_user, cfg.smtp_password)
                    server.send_message(mensagem)
            logger.info("Notificação enviada com sucesso via E-mail para %s.", cfg.email_destinatario)
            return True
        except (smtplib.SMTPException, OSError) as exc:
            logger.error("Falha ao enviar notificação via E-mail SMTP: %s", exc)
            return False
