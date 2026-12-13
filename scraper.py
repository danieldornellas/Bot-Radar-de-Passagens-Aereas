"""Módulo de busca de preços de passagens aéreas (fast-flights + SerpAPI opcional).

Garante moeda (curr) e mercado/país (gl) fixos em todas as requisições para evitar
variações artificiais causadas por geolocalização ou idioma dinâmico.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlencode

from fast_flights import (
    FlightQuery,
    FlightsNotFound,
    Passengers,
    Query,
    create_query,
    get_flights,
)
from fast_flights.integrations.base import FetchIntegration
from fast_flights.model import Flights as FastFlightItem
from fast_flights.parser import ResultList
import httpx
from primp import Client as PrimpClient
from selectolax.lexbor import LexborHTMLParser

from config import ConfigRota, ConfigScraper

logger = logging.getLogger("monitor_passagens.scraper")

GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
GOOGLE_FLIGHTS_SEARCH_URL = "https://www.google.com/travel/flights/search"
SERPAPI_ENDPOINT = "https://serpapi.com/search.json"
MAX_ANTECEDENCIA_DIAS = 330


def _carregar_mapa_cidades_aeroportos() -> dict[str, str]:
    """Carrega mapa IATA -> cidade a partir de `hostinger/airports.json` para rotular escalas."""
    caminho = Path(__file__).resolve().parent / "hostinger" / "airports.json"
    if not caminho.exists():
        return {}
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
        return {
            str(item["iata"]).upper(): str(item["city"])
            for item in dados
            if isinstance(item, dict) and item.get("iata") and item.get("city")
        }
    except Exception:  # noqa: BLE001
        return {}


MAPA_CIDADES_IATA: dict[str, str] = _carregar_mapa_cidades_aeroportos()


def _rotulo_aeroporto(codigo: str, nome_fallback: str | None = None) -> str:
    cod = (codigo or "").strip().upper()
    cidade = MAPA_CIDADES_IATA.get(cod)
    if cidade:
        return f"{cod} ({cidade})"
    if nome_fallback and nome_fallback.strip():
        curto = nome_fallback.strip().split(" - ")[0].split(" Airport")[0].strip()
        if curto and curto.upper() != cod:
            return f"{cod} ({curto[:22]})"
    return cod or "n/d"


class ScraperError(RuntimeError):
    """Erro controlado durante a coleta de preços."""


@dataclass(frozen=True)
class VooEncontrado:
    """Representa uma opção de voo padronizada independente do provedor."""

    companhia: str
    escalas: str
    preco: float
    moeda: str
    link_ou_detalhes: str
    duracao_minutos: int | None = None
    horario_saida: str | None = None
    horario_chegada: str | None = None


def _formatar_escalas(num_escalas: int) -> str:
    if num_escalas <= 0:
        return "Direto"
    if num_escalas == 1:
        return "1 escala"
    return f"{num_escalas} escalas"


def _formatar_duracao(minutos: int | None) -> str:
    if not minutos or minutos <= 0:
        return ""
    horas, resto = divmod(minutos, 60)
    if horas and resto:
        return f"{horas}h{resto:02d}m"
    if horas:
        return f"{horas}h"
    return f"{resto}m"


def _formatar_hora(hora: tuple[int, int]) -> str:
    return f"{hora[0]:02d}:{hora[1]:02d}"


class LocalizedGoogleFlightsFetch(FetchIntegration):
    """Integração customizada para o fast-flights que fixa `gl` (país), `hl` e `curr`."""

    def __init__(self, pais: str, idioma: str, timeout_segundos: int) -> None:
        self.pais = pais.upper()
        self.idioma = idioma
        self.timeout_segundos = timeout_segundos

    def fetch_html(self, q: Query | str, /) -> str:
        params = q.params() if isinstance(q, Query) else {"q": q}
        # Fixa o país/mercado (gl) e garante moeda/idioma estáveis
        params["gl"] = self.pais
        if self.idioma and not params.get("hl"):
            params["hl"] = self.idioma

        headers = {
            "Accept-Language": f"{self.idioma},{self.idioma.split('-')[0]};q=0.9,en;q=0.8",
        }

        client = PrimpClient(
            impersonate="chrome_145",
            impersonate_os="macos",
            referer=True,
            cookie_store=True,
            timeout=self.timeout_segundos,
            headers=headers,
        )

        # Cookie SOCS padrão de aceitação mínima para evitar tela de consentimento na UE
        cookies = {"SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg"}
        response = client.get(GOOGLE_FLIGHTS_URL, params=params, cookies=cookies)

        status_code = getattr(response, "status_code", 200)
        if status_code == 429:
            raise ScraperError("Google Flights retornou HTTP 429 (rate limit / bloqueio temporário).")
        if status_code >= 400:
            raise ScraperError(f"Google Flights retornou HTTP {status_code}.")

        html = response.text or ""
        if not html.strip():
            raise ScraperError("Resposta HTML vazia recebida do Google Flights.")

        # Verifica primeiro se o payload de voos (script.ds:1) está presente;
        # páginas normais do Google podem conter referências a "recaptcha" em scripts genéricos.
        tem_payload_voos = LexborHTMLParser(html).css_first(r"script.ds\:1") is not None
        if not tem_payload_voos:
            html_lower = html.lower()
            if "consent.google.com" in html_lower:
                raise ScraperError(
                    "Página bloqueada pela tela de consentimento do Google (consent.google.com)."
                )
            if "unusual traffic" in html_lower or "sorry/index" in html_lower:
                raise ScraperError("Google Flights solicitou verificação anti-bot (tráfego incomum).")
            raise ScraperError("Payload de voos (script.ds:1) não encontrado no HTML retornado.")

        return html


class FlightScraper:
    """Orquestrador de buscas com retry, backoff exponencial e suporte a múltiplos provedores."""

    def __init__(self, config_scraper: ConfigScraper) -> None:
        self.config = config_scraper

    def buscar_voos(self, rota: ConfigRota, dry_run: bool = False) -> list[VooEncontrado]:
        """Executa a busca de preços tratando timeouts, bloqueios e respostas vazias.

        Retorna uma lista ordenada pelo menor preço. Nunca lança exceções não tratadas
        para o chamador: em caso de falha persistente, registra no log e retorna lista vazia.
        """
        if dry_run:
            logger.info("Modo --dry-run ativo: gerando resultados simulados para validação.")
            return self._gerar_voos_simulados(rota)

        # Companhias aéreas e Google Flights só publicam tarifas até ~330 dias à frente
        limite_futuro = date.today() + timedelta(days=MAX_ANTECEDENCIA_DIAS)
        data_check = date.fromisoformat(rota.data_volta or rota.data_ida)
        if data_check > limite_futuro:
            logger.info(
                "Ignorando janela %s -> %s: data além do limite de %d dias das companhias aéreas (até %s).",
                rota.data_ida,
                rota.data_volta or "só ida",
                MAX_ANTECEDENCIA_DIAS,
                limite_futuro.isoformat(),
            )
            return []

        logger.info(
            "Iniciando consulta [%s] | Rota: %s->%s | Ida: %s | Volta: %s | Moeda: %s | País: %s | Adultos: %d",
            self.config.provedor,
            rota.origem,
            rota.destino,
            rota.data_ida,
            rota.data_volta or "Somente ida",
            rota.moeda,
            rota.pais,
            rota.adultos,
        )

        ultimo_erro: Exception | None = None
        for tentativa in range(1, self.config.max_tentativas + 1):
            try:
                if self.config.provedor == "fast_flights":
                    voos = self._buscar_com_fast_flights(rota)
                elif self.config.provedor == "serpapi":
                    voos = self._buscar_com_serpapi(rota)
                else:
                    raise ScraperError(f"Provedor desconhecido: {self.config.provedor}")

                voos_validos = [v for v in voos if v.preco > 0]
                voos_validos.sort(key=lambda item: item.preco)

                if not voos_validos:
                    logger.warning(
                        "Tentativa %d/%d retornou 0 voos válidos.",
                        tentativa,
                        self.config.max_tentativas,
                    )
                    if tentativa < self.config.max_tentativas:
                        self._aguardar_backoff(tentativa)
                    continue

                logger.info(
                    "Consulta concluída com sucesso: %d opção(ões) encontrada(s). Menor preço: %.2f %s.",
                    len(voos_validos),
                    voos_validos[0].preco,
                    rota.moeda,
                )
                return voos_validos

            except FlightsNotFound as exc:
                # Google Flights retornou explicitamente que não existem voos para esta data;
                # não há ganho em repetir várias tentativas com backoff.
                logger.info(
                    "Sem voos disponíveis para %s->%s (%s -> %s): %s",
                    rota.origem,
                    rota.destino,
                    rota.data_ida,
                    rota.data_volta or "só ida",
                    exc,
                )
                return []

            except (
                ScraperError,
                httpx.TimeoutException,
                httpx.HTTPError,
                TimeoutError,
                AttributeError,
                KeyError,
                IndexError,
                ValueError,
                OSError,
            ) as exc:
                ultimo_erro = exc
                logger.warning(
                    "Erro na tentativa %d/%d (%s): %s",
                    tentativa,
                    self.config.max_tentativas,
                    type(exc).__name__,
                    exc,
                )
                if tentativa < self.config.max_tentativas:
                    self._aguardar_backoff(tentativa)
            except Exception as exc:  # noqa: BLE001 - evita quebrar execução agendada
                ultimo_erro = exc
                logger.exception(
                    "Erro inesperado na tentativa %d/%d: %s",
                    tentativa,
                    self.config.max_tentativas,
                    exc,
                )
                if tentativa < self.config.max_tentativas:
                    self._aguardar_backoff(tentativa)

        logger.error(
            "Falha ao obter voos após %d tentativa(s). Último erro: %s",
            self.config.max_tentativas,
            ultimo_erro,
        )
        return []

    @staticmethod
    def _aguardar_backoff(tentativa: int) -> None:
        espera = min(20, 2**tentativa)
        logger.info("Aguardando %ds antes da próxima tentativa...", espera)
        time.sleep(espera)

    def _buscar_com_fast_flights(self, rota: ConfigRota) -> list[VooEncontrado]:
        pernas = [
            FlightQuery(
                date=rota.data_ida,
                from_airport=rota.origem,
                to_airport=rota.destino,
            )
        ]
        if rota.data_volta:
            pernas.append(
                FlightQuery(
                    date=rota.data_volta,
                    from_airport=rota.destino,
                    to_airport=rota.origem,
                )
            )

        query = create_query(
            flights=pernas,
            seat=rota.classe,
            trip=rota.tipo_viagem,
            passengers=Passengers(adults=rota.adultos),
            language=rota.idioma,
            currency=rota.moeda,
        )

        integracao = LocalizedGoogleFlightsFetch(
            pais=rota.pais,
            idioma=rota.idioma,
            timeout_segundos=self.config.timeout_segundos,
        )
        resultados: ResultList = get_flights(query, integration=integracao)

        mapa_companhias: dict[str, str] = {}
        metadata = getattr(resultados, "metadata", None)
        if metadata and getattr(metadata, "airlines", None):
            for airline in metadata.airlines:
                mapa_companhias[airline.code] = airline.name

        url_pesquisa = f"{query.url()}&gl={rota.pais}"
        voos_convertidos: list[VooEncontrado] = []

        for item in resultados:
            voo = self._converter_fast_flight(item, rota.moeda, mapa_companhias, url_pesquisa)
            if voo is not None:
                voos_convertidos.append(voo)

        return voos_convertidos

    @staticmethod
    def _converter_fast_flight(
        item: FastFlightItem,
        moeda: str,
        mapa_companhias: dict[str, str],
        url_pesquisa: str,
    ) -> VooEncontrado | None:
        preco = float(item.price or 0)
        if preco <= 0:
            return None

        nomes_companhias: list[str] = []
        for codigo in item.airlines:
            nome = mapa_companhias.get(codigo, codigo)
            if nome not in nomes_companhias:
                nomes_companhias.append(nome)
        companhia = ", ".join(nomes_companhias) if nomes_companhias else "Não informada"

        segmentos = item.flights or []
        num_escalas = max(0, len(segmentos) - 1)

        # Calcula duração exata de cada escala (mesmo aeroporto -> mesmo fuso horário!)
        detalhes_escalas: list[str] = []
        total_espera_min = 0
        for idx_seg in range(len(segmentos) - 1):
            seg_atual = segmentos[idx_seg]
            seg_prox = segmentos[idx_seg + 1]
            local_escala = _rotulo_aeroporto(
                seg_atual.to_airport.code,
                getattr(seg_atual.to_airport, "name", None),
            )
            espera_min: int | None = None
            try:
                if (
                    len(seg_atual.arrival.date) == 3
                    and len(seg_prox.departure.date) == 3
                ):
                    dt_cheg = datetime(
                        seg_atual.arrival.date[0],
                        seg_atual.arrival.date[1],
                        seg_atual.arrival.date[2],
                        seg_atual.arrival.time[0],
                        seg_atual.arrival.time[1],
                    )
                    dt_part = datetime(
                        seg_prox.departure.date[0],
                        seg_prox.departure.date[1],
                        seg_prox.departure.date[2],
                        seg_prox.departure.time[0],
                        seg_prox.departure.time[1],
                    )
                    diff = int((dt_part - dt_cheg).total_seconds() // 60)
                    if 0 <= diff <= 72 * 60:
                        espera_min = diff
                        total_espera_min += diff
            except (TypeError, ValueError):
                espera_min = None

            if espera_min is not None:
                detalhes_escalas.append(f"{_formatar_duracao(espera_min)} em {local_escala}")
            else:
                detalhes_escalas.append(f"em {local_escala}")

        if num_escalas <= 0:
            escalas = "Direto"
        else:
            prefixo_esc = _formatar_escalas(num_escalas)
            escalas = (
                f"{prefixo_esc} ({', '.join(detalhes_escalas)})"
                if detalhes_escalas
                else prefixo_esc
            )

        duracao_voos = sum(seg.duration for seg in segmentos if seg.duration)
        duracao_total = (duracao_voos + total_espera_min) or None
        horario_saida = _formatar_hora(segmentos[0].departure.time) if segmentos else None
        horario_chegada = _formatar_hora(segmentos[-1].arrival.time) if segmentos else None

        detalhes_partes: list[str] = []
        duracao_str = _formatar_duracao(duracao_total)
        if duracao_str:
            detalhes_partes.append(f"Total {duracao_str}")
        if horario_saida and horario_chegada:
            detalhes_partes.append(f"{horario_saida}-{horario_chegada}")
        if detalhes_escalas:
            detalhes_partes.append(f"Escala: {', '.join(detalhes_escalas)}")

        resumo = " | ".join(detalhes_partes)
        link_ou_detalhes = f"{resumo} | {url_pesquisa}" if resumo else url_pesquisa

        return VooEncontrado(
            companhia=companhia,
            escalas=escalas,
            preco=preco,
            moeda=moeda,
            link_ou_detalhes=link_ou_detalhes,
            duracao_minutos=duracao_total,
            horario_saida=horario_saida,
            horario_chegada=horario_chegada,
        )

    def _buscar_com_serpapi(self, rota: ConfigRota) -> list[VooEncontrado]:
        if not self.config.serpapi_api_key:
            raise ScraperError("SERPAPI_API_KEY não configurada.")

        mapa_classe = {
            "economy": "1",
            "premium-economy": "2",
            "business": "3",
            "first": "4",
        }
        params: dict[str, str] = {
            "engine": "google_flights",
            "api_key": self.config.serpapi_api_key,
            "departure_id": rota.origem,
            "arrival_id": rota.destino,
            "outbound_date": rota.data_ida,
            "type": "1" if rota.data_volta else "2",
            "adults": str(rota.adultos),
            "travel_class": mapa_classe.get(rota.classe, "1"),
            "currency": rota.moeda,
            "gl": rota.pais.lower(),
            "hl": rota.idioma.split("-")[0].lower(),
        }
        if rota.data_volta:
            params["return_date"] = rota.data_volta

        with httpx.Client(timeout=self.config.timeout_segundos) as client:
            resposta = client.get(SERPAPI_ENDPOINT, params=params)
            if resposta.status_code == 429:
                raise ScraperError("SerpAPI retornou HTTP 429 (limite de requisições excedido).")
            resposta.raise_for_status()
            dados: dict[str, Any] = resposta.json()

        if "error" in dados:
            raise ScraperError(f"Erro retornado pela SerpAPI: {dados['error']}")

        url_google = (
            dados.get("search_metadata", {}).get("google_flights_url")
            or f"{GOOGLE_FLIGHTS_SEARCH_URL}?{urlencode({'hl': rota.idioma, 'curr': rota.moeda, 'gl': rota.pais})}"
        )

        itens_brutos: list[dict[str, Any]] = [
            *dados.get("best_flights", []),
            *dados.get("other_flights", []),
        ]

        voos: list[VooEncontrado] = []
        for item in itens_brutos:
            preco_raw = item.get("price")
            if preco_raw is None:
                continue
            try:
                preco = float(preco_raw)
            except (TypeError, ValueError):
                continue

            pernas = item.get("flights", [])
            companhias_unicas: list[str] = []
            for p in pernas:
                nome = str(p.get("airline") or "").strip()
                if nome and nome not in companhias_unicas:
                    companhias_unicas.append(nome)
            companhia = ", ".join(companhias_unicas) or "Não informada"

            num_escalas = max(0, len(pernas) - 1)
            duracao = item.get("total_duration")
            horario_saida = (
                str(pernas[0].get("departure_airport", {}).get("time", ""))[-5:]
                if pernas
                else None
            )
            horario_chegada = (
                str(pernas[-1].get("arrival_airport", {}).get("time", ""))[-5:]
                if pernas
                else None
            )

            detalhes_partes = []
            if horario_saida and horario_chegada:
                detalhes_partes.append(f"{horario_saida}-{horario_chegada}")
            if isinstance(duracao, int) and duracao > 0:
                detalhes_partes.append(_formatar_duracao(duracao))
            resumo = " | ".join(detalhes_partes)
            link_ou_detalhes = f"{resumo} | {url_google}" if resumo else str(url_google)

            voos.append(
                VooEncontrado(
                    companhia=companhia,
                    escalas=_formatar_escalas(num_escalas),
                    preco=preco,
                    moeda=rota.moeda,
                    link_ou_detalhes=link_ou_detalhes,
                    duracao_minutos=int(duracao) if isinstance(duracao, int) else None,
                    horario_saida=horario_saida,
                    horario_chegada=horario_chegada,
                )
            )

        return voos

    @staticmethod
    def _gerar_voos_simulados(rota: ConfigRota) -> list[VooEncontrado]:
        """Gera resultados determinísticos apenas quando `--dry-run` é informado explicitamente."""
        preco_base = round(rota.preco_alvo * 0.92, 2)
        return [
            VooEncontrado(
                companhia="TAP Air Portugal (Simulado)",
                escalas="Direto",
                preco=preco_base,
                moeda=rota.moeda,
                link_ou_detalhes=(
                    f"DRY-RUN | 08:20-11:55 | 2h35m | "
                    f"https://www.google.com/travel/flights?hl={rota.idioma}&curr={rota.moeda}&gl={rota.pais}"
                ),
                duracao_minutos=155,
                horario_saida="08:20",
                horario_chegada="11:55",
            ),
            VooEncontrado(
                companhia="Air France (Simulado)",
                escalas="1 escala",
                preco=round(rota.preco_alvo * 1.08, 2),
                moeda=rota.moeda,
                link_ou_detalhes=(
                    f"DRY-RUN | 13:10-18:40 | 4h30m | "
                    f"https://www.google.com/travel/flights?hl={rota.idioma}&curr={rota.moeda}&gl={rota.pais}"
                ),
                duracao_minutos=270,
                horario_saida="13:10",
                horario_chegada="18:40",
            ),
        ]
