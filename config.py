"""Configurações centralizadas e setup de logging do Monitor de Passagens Aéreas."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

CanalNotificacao = Literal["telegram", "email", "both", "none"]
ProvedorScraper = Literal["fast_flights", "serpapi"]
ClasseCabine = Literal["economy", "premium-economy", "business", "first"]
ModoAlerta = Literal["alvo", "diario"]

APP_VERSION = "2.3.0"
BASE_DIR = Path(__file__).resolve().parent


def _parse_bool(valor: str | None, padrao: bool = False) -> bool:
    """Converte uma variável de ambiente textual em booleano."""
    if valor is None:
        return padrao
    return valor.strip().lower() in {"1", "true", "sim", "yes", "on"}


def _parse_date(valor: str | None, nome_var: str, obrigatorio: bool = True) -> str | None:
    """Valida e normaliza uma data no formato YYYY-MM-DD."""
    if not valor or not valor.strip():
        if obrigatorio:
            raise ValueError(f"A variável de ambiente '{nome_var}' é obrigatória.")
        return None
    texto = valor.strip()
    try:
        date.fromisoformat(texto)
    except ValueError as exc:
        raise ValueError(
            f"A variável '{nome_var}' deve estar no formato YYYY-MM-DD (valor recebido: '{texto}')."
        ) from exc
    return texto


def _parse_iata(valor: str | None, nome_var: str) -> str:
    """Valida e normaliza um código IATA de 3 letras."""
    if not valor or not valor.strip():
        raise ValueError(f"A variável de ambiente '{nome_var}' é obrigatória.")
    codigo = valor.strip().upper()
    if len(codigo) != 3 or not codigo.isalpha():
        raise ValueError(
            f"A variável '{nome_var}' deve ser um código IATA de 3 letras (ex: GIG, OPO). Valor recebido: '{codigo}'."
        )
    return codigo


@dataclass(frozen=True)
class JanelaDatas:
    """Par (data_ida, data_volta) para uma consulta individual."""

    data_ida: str
    data_volta: str | None


@dataclass(frozen=True)
class ConfigRota:
    """Parâmetros da rota aérea e localização fixa das consultas."""

    origem: str
    destino: str
    data_ida: str
    data_volta: str | None
    moeda: str
    pais: str
    idioma: str
    adultos: int
    classe: ClasseCabine
    preco_alvo: float
    # Parâmetros opcionais para varredura de intervalo de datas (ex: agosto a outubro)
    data_ida_inicio: str | None = None
    data_ida_fim: str | None = None
    duracao_dias: int | None = None
    intervalo_dias: int = 7
    margem_aproximacao_pct: float = 20.0
    modo_alerta: ModoAlerta = "alvo"

    @property
    def tipo_viagem(self) -> Literal["round-trip", "one-way"]:
        """Retorna o tipo de viagem com base na existência de data de volta."""
        return "round-trip" if self.data_volta else "one-way"

    @property
    def modo_varredura(self) -> bool:
        """Indica se o monitor está configurado para varrer um intervalo de datas."""
        return bool(self.data_ida_inicio and self.data_ida_fim)

    def gerar_janelas_consulta(self) -> list[JanelaDatas]:
        """Gera todas as combinações (ida, volta) a consultar nesta execução."""
        if not self.modo_varredura:
            return [JanelaDatas(data_ida=self.data_ida, data_volta=self.data_volta)]

        assert self.data_ida_inicio is not None
        assert self.data_ida_fim is not None

        inicio = date.fromisoformat(self.data_ida_inicio)
        fim = date.fromisoformat(self.data_ida_fim)
        passo = max(1, self.intervalo_dias)
        duracao = self.duracao_dias or 0

        janelas: list[JanelaDatas] = []
        atual = inicio
        while atual <= fim:
            if duracao > 0:
                volta = atual + timedelta(days=duracao)
                if volta <= fim:
                    janelas.append(
                        JanelaDatas(
                            data_ida=atual.isoformat(),
                            data_volta=volta.isoformat(),
                        )
                    )
            else:
                janelas.append(JanelaDatas(data_ida=atual.isoformat(), data_volta=None))
            atual += timedelta(days=passo)

        # Se a duração couber apenas a partir do início (ex: intervalo curto), garante ao menos 1 janela
        if not janelas:
            volta_str = (inicio + timedelta(days=duracao)).isoformat() if duracao > 0 else None
            janelas.append(JanelaDatas(data_ida=inicio.isoformat(), data_volta=volta_str))

        return janelas

    def para_janela(self, janela: JanelaDatas) -> ConfigRota:
        """Retorna uma cópia da ConfigRota apontando para uma janela específica."""
        return ConfigRota(
            origem=self.origem,
            destino=self.destino,
            data_ida=janela.data_ida,
            data_volta=janela.data_volta,
            moeda=self.moeda,
            pais=self.pais,
            idioma=self.idioma,
            adultos=self.adultos,
            classe=self.classe,
            preco_alvo=self.preco_alvo,
            data_ida_inicio=self.data_ida_inicio,
            data_ida_fim=self.data_ida_fim,
            duracao_dias=self.duracao_dias,
            intervalo_dias=self.intervalo_dias,
            margem_aproximacao_pct=self.margem_aproximacao_pct,
            modo_alerta=self.modo_alerta,
        )


@dataclass(frozen=True)
class ConfigScraper:
    """Parâmetros operacionais do coletor de preços."""

    provedor: ProvedorScraper
    serpapi_api_key: str | None
    timeout_segundos: int
    max_tentativas: int
    max_voos_exibir: int
    pausa_entre_consultas: float = 1.5


@dataclass(frozen=True)
class ConfigNotificacao:
    """Credenciais e canal ativo para alertas de preço."""

    canal: CanalNotificacao
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    smtp_host: str | None
    smtp_port: int
    smtp_user: str | None
    smtp_password: str | None
    smtp_use_tls: bool
    email_remetente: str | None
    email_destinatario: str | None
    relatorio_periodico_dias: int = 3
    grafico_periodico_dias: int = 15
    grafico_minimo_dias: int = 7
    admin_chat_id: str | None = None
    max_rotas_por_usuario: int = 2
    hostinger_api_url: str | None = None
    hostinger_api_secret: str | None = None


@dataclass(frozen=True)
class AppConfig:
    """Configuração completa da aplicação."""

    rota: ConfigRota
    scraper: ConfigScraper
    notificacao: ConfigNotificacao
    db_path: Path
    log_path: Path
    log_level: str


def carregar_configuracoes(env_path: Path | str | None = None) -> AppConfig:
    """Carrega e valida todas as configurações a partir do arquivo .env e ambiente."""
    caminho_env = Path(env_path) if env_path else BASE_DIR / ".env"
    if caminho_env.exists():
        load_dotenv(dotenv_path=caminho_env, override=False)
    else:
        load_dotenv(override=False)

    origem = _parse_iata(os.getenv("ORIGEM", "GIG"), "ORIGEM")
    destino = _parse_iata(os.getenv("DESTINO", "OPO"), "DESTINO")

    data_ida_inicio = _parse_date(os.getenv("DATA_IDA_INICIO"), "DATA_IDA_INICIO", obrigatorio=False)
    data_ida_fim = _parse_date(os.getenv("DATA_IDA_FIM"), "DATA_IDA_FIM", obrigatorio=False)

    if bool(data_ida_inicio) != bool(data_ida_fim):
        raise ValueError(
            "Para varredura por período, informe tanto DATA_IDA_INICIO quanto DATA_IDA_FIM."
        )

    duracao_raw = (os.getenv("DURACAO_DIAS") or "").strip()
    duracao_dias: int | None = None
    if duracao_raw:
        try:
            duracao_dias = int(duracao_raw)
        except ValueError as exc:
            raise ValueError("DURACAO_DIAS deve ser um número inteiro (0 para somente ida).") from exc
        if duracao_dias < 0:
            raise ValueError("DURACAO_DIAS não pode ser negativo.")

    intervalo_raw = (os.getenv("INTERVALO_DIAS") or "7").strip()
    try:
        intervalo_dias = int(intervalo_raw)
    except ValueError as exc:
        raise ValueError("INTERVALO_DIAS deve ser um número inteiro positivo.") from exc
    if intervalo_dias < 1:
        raise ValueError("INTERVALO_DIAS deve ser maior ou igual a 1.")

    if data_ida_inicio and data_ida_fim:
        if date.fromisoformat(data_ida_fim) < date.fromisoformat(data_ida_inicio):
            raise ValueError(
                f"DATA_IDA_FIM ({data_ida_fim}) não pode ser anterior a DATA_IDA_INICIO ({data_ida_inicio})."
            )
        data_ida = data_ida_inicio
        data_volta = (
            (date.fromisoformat(data_ida_inicio) + timedelta(days=duracao_dias)).isoformat()
            if duracao_dias and duracao_dias > 0
            else None
        )
    else:
        data_ida_opt = _parse_date(os.getenv("DATA_IDA"), "DATA_IDA", obrigatorio=True)
        assert data_ida_opt is not None
        data_ida = data_ida_opt
        data_volta = _parse_date(os.getenv("DATA_VOLTA"), "DATA_VOLTA", obrigatorio=False)
        if data_volta and date.fromisoformat(data_volta) < date.fromisoformat(data_ida):
            raise ValueError(
                f"DATA_VOLTA ({data_volta}) não pode ser anterior a DATA_IDA ({data_ida})."
            )

    moeda = os.getenv("MOEDA", "BRL").strip().upper()
    if len(moeda) != 3 or not moeda.isalpha():
        raise ValueError(
            f"MOEDA deve ser um código ISO de 3 letras (ex: BRL, EUR, USD). Recebido: '{moeda}'."
        )

    pais = os.getenv("PAIS", "BR").strip().upper()
    if len(pais) != 2 or not pais.isalpha():
        raise ValueError(
            f"PAIS deve ser um código ISO de 2 letras (ex: BR, PT, US). Recebido: '{pais}'."
        )

    idioma = os.getenv("IDIOMA", "pt-BR").strip() or "pt-BR"

    try:
        adultos = int(os.getenv("ADULTOS", "1"))
    except ValueError as exc:
        raise ValueError("ADULTOS deve ser um número inteiro positivo.") from exc
    if adultos < 1 or adultos > 9:
        raise ValueError("ADULTOS deve estar entre 1 e 9.")

    classe_raw = os.getenv("CLASSE", "economy").strip().lower()
    if classe_raw not in {"economy", "premium-economy", "business", "first"}:
        raise ValueError(
            "CLASSE deve ser uma das opções: economy, premium-economy, business, first."
        )
    classe: ClasseCabine = classe_raw  # type: ignore[assignment]

    try:
        preco_alvo = float(os.getenv("PRECO_ALVO", "3500.0").replace(",", "."))
    except ValueError as exc:
        raise ValueError("PRECO_ALVO deve ser um número decimal válido.") from exc
    if preco_alvo <= 0:
        raise ValueError("PRECO_ALVO deve ser maior que zero.")

    provedor_raw = os.getenv("SCRAPER_PROVIDER", "fast_flights").strip().lower()
    if provedor_raw not in {"fast_flights", "serpapi"}:
        raise ValueError("SCRAPER_PROVIDER deve ser 'fast_flights' ou 'serpapi'.")
    provedor: ProvedorScraper = provedor_raw  # type: ignore[assignment]

    serpapi_api_key = (os.getenv("SERPAPI_API_KEY") or "").strip() or None
    if provedor == "serpapi" and not serpapi_api_key:
        raise ValueError("SERPAPI_API_KEY é obrigatória quando SCRAPER_PROVIDER=serpapi.")

    timeout_segundos = max(5, int(os.getenv("REQUEST_TIMEOUT", "30")))
    max_tentativas = max(1, int(os.getenv("MAX_RETRIES", "3")))
    max_voos_exibir = max(1, int(os.getenv("MAX_VOOS_EXIBIR", "5")))
    pausa_entre_consultas = max(
        0.0, float(os.getenv("PAUSA_ENTRE_CONSULTAS", "1.5").replace(",", "."))
    )

    canal_raw = os.getenv("NOTIFICACAO_CANAL", "none").strip().lower()
    if canal_raw not in {"telegram", "email", "both", "none"}:
        raise ValueError("NOTIFICACAO_CANAL deve ser: telegram, email, both ou none.")
    canal: CanalNotificacao = canal_raw  # type: ignore[assignment]

    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_use_tls = _parse_bool(os.getenv("SMTP_USE_TLS"), padrao=True)

    relatorio_dias_raw = (os.getenv("RELATORIO_PERIODICO_DIAS") or "3").strip()
    try:
        relatorio_periodico_dias = int(relatorio_dias_raw)
    except ValueError as exc:
        raise ValueError(
            "RELATORIO_PERIODICO_DIAS deve ser um número inteiro (0 para desativar)."
        ) from exc
    if relatorio_periodico_dias < 0:
        raise ValueError("RELATORIO_PERIODICO_DIAS não pode ser negativo.")

    grafico_dias_raw = (os.getenv("GRAFICO_PERIODICO_DIAS") or "15").strip()
    try:
        grafico_periodico_dias = int(grafico_dias_raw)
    except ValueError as exc:
        raise ValueError("GRAFICO_PERIODICO_DIAS deve ser um número inteiro (0 para desativar).") from exc
    if grafico_periodico_dias < 0:
        raise ValueError("GRAFICO_PERIODICO_DIAS não pode ser negativo.")

    grafico_min_raw = (os.getenv("GRAFICO_MINIMO_DIAS") or "7").strip()
    try:
        grafico_minimo_dias = max(1, int(grafico_min_raw))
    except ValueError as exc:
        raise ValueError("GRAFICO_MINIMO_DIAS deve ser um número inteiro positivo.") from exc

    telegram_chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip() or None
    admin_chat_id = (os.getenv("ADMIN_CHAT_ID") or "").strip() or telegram_chat_id

    max_rotas_raw = (os.getenv("MAX_ROTAS_POR_USUARIO") or "2").strip()
    try:
        max_rotas_por_usuario = int(max_rotas_raw)
    except ValueError as exc:
        raise ValueError("MAX_ROTAS_POR_USUARIO deve ser um número inteiro positivo.") from exc
    if max_rotas_por_usuario < 1:
        raise ValueError("MAX_ROTAS_POR_USUARIO deve ser maior ou igual a 1.")

    db_path_raw = os.getenv("DB_PATH", "historico_voos.db").strip()
    db_path = Path(db_path_raw)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    log_path_raw = os.getenv("LOG_PATH", "logs/monitor.log").strip()
    log_path = Path(log_path_raw)
    if not log_path.is_absolute():
        log_path = BASE_DIR / log_path

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()

    return AppConfig(
        rota=ConfigRota(
            origem=origem,
            destino=destino,
            data_ida=data_ida,
            data_volta=data_volta,
            moeda=moeda,
            pais=pais,
            idioma=idioma,
            adultos=adultos,
            classe=classe,
            preco_alvo=preco_alvo,
            data_ida_inicio=data_ida_inicio,
            data_ida_fim=data_ida_fim,
            duracao_dias=duracao_dias,
            intervalo_dias=intervalo_dias,
        ),
        scraper=ConfigScraper(
            provedor=provedor,
            serpapi_api_key=serpapi_api_key,
            timeout_segundos=timeout_segundos,
            max_tentativas=max_tentativas,
            max_voos_exibir=max_voos_exibir,
            pausa_entre_consultas=pausa_entre_consultas,
        ),
        notificacao=ConfigNotificacao(
            canal=canal,
            telegram_bot_token=(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip() or None,
            telegram_chat_id=telegram_chat_id,
            smtp_host=(os.getenv("SMTP_HOST") or "").strip() or None,
            smtp_port=smtp_port,
            smtp_user=(os.getenv("SMTP_USER") or "").strip() or None,
            smtp_password=(os.getenv("SMTP_PASSWORD") or "").strip() or None,
            smtp_use_tls=smtp_use_tls,
            email_remetente=(os.getenv("EMAIL_REMETENTE") or "").strip() or None,
            email_destinatario=(os.getenv("EMAIL_DESTINATARIO") or "").strip() or None,
            relatorio_periodico_dias=relatorio_periodico_dias,
            grafico_periodico_dias=grafico_periodico_dias,
            grafico_minimo_dias=grafico_minimo_dias,
            admin_chat_id=admin_chat_id,
            max_rotas_por_usuario=max_rotas_por_usuario,
            hostinger_api_url=(os.getenv("HOSTINGER_API_URL") or "").strip() or None,
            hostinger_api_secret=(os.getenv("HOSTINGER_API_SECRET") or "").strip() or None,
        ),
        db_path=db_path,
        log_path=log_path,
        log_level=log_level,
    )


def configurar_logging(log_path: Path, nivel: str = "INFO") -> logging.Logger:
    """Configura logging estruturado para console e arquivo rotativo (logs/monitor.log)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)

    nivel_numerico = getattr(logging, nivel.upper(), logging.INFO)
    logger_raiz = logging.getLogger("monitor_passagens")
    logger_raiz.setLevel(nivel_numerico)

    # Evita duplicação de handlers se chamado mais de uma vez
    if logger_raiz.handlers:
        logger_raiz.handlers.clear()

    formato = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    arquivo_handler = RotatingFileHandler(
        filename=log_path,
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=5,
        encoding="utf-8",
    )
    arquivo_handler.setLevel(nivel_numerico)
    arquivo_handler.setFormatter(formato)

    console_handler = logging.StreamHandler()
    console_handler.setLevel(nivel_numerico)
    console_handler.setFormatter(formato)

    logger_raiz.addHandler(arquivo_handler)
    logger_raiz.addHandler(console_handler)
    logger_raiz.propagate = False

    return logger_raiz
