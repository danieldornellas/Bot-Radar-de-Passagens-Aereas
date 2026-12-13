"""Geração de gráficos de evolução histórica de preços em PNG para o Telegram."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import logging
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # Backend headless para execução em servidor/GitHub Actions
import matplotlib.dates as mdates
import matplotlib.pyplot as plt

from config import ConfigRota
from database import HistoricoVoosDB

logger = logging.getLogger("monitor_passagens.charts")

MINIMO_DIAS_GRAFICO = 7


@dataclass(frozen=True)
class ResultadoGrafico:
    """Resultado da tentativa de geração do gráfico de histórico."""

    gerado: bool
    caminho_png: Path | None
    dias_disponiveis: int
    dias_necessarios: int
    menor_preco: float | None = None
    maior_preco: float | None = None
    ultimo_preco: float | None = None
    variacao_periodo: float | None = None
    motivo_indisponivel: str | None = None


def gerar_grafico_evolucao_precos(
    db: HistoricoVoosDB,
    rota: ConfigRota,
    saida_dir: Path,
    minimo_dias: int = MINIMO_DIAS_GRAFICO,
    prefixo_arquivo: str = "grafico",
) -> ResultadoGrafico:
    """Gera um gráfico PNG com a evolução diária dos menores preços de uma rota.

    Exige ao menos `minimo_dias` (padrão: 7) dias distintos com dados no banco.
    """
    serie = db.obter_serie_diaria_rota(
        origem=rota.origem,
        destino=rota.destino,
        data_ida_inicio=rota.data_ida_inicio,
        data_ida_fim=rota.data_ida_fim,
        ultimos_dias=60,
    )

    dias_disponiveis = len(serie)
    if dias_disponiveis < minimo_dias:
        faltam = minimo_dias - dias_disponiveis
        return ResultadoGrafico(
            gerado=False,
            caminho_png=None,
            dias_disponiveis=dias_disponiveis,
            dias_necessarios=minimo_dias,
            motivo_indisponivel=(
                f"Ainda temos dados de {dias_disponiveis} dia(s) para {rota.origem} -> {rota.destino}. "
                f"São necessários pelo menos {minimo_dias} dias de histórico (faltam {faltam} dia(s))."
            ),
        )

    datas = [date.fromisoformat(ponto["dia"]) for ponto in serie]
    minimos = [float(ponto["menor_preco"]) for ponto in serie]
    medias = [float(ponto["preco_medio"]) for ponto in serie]
    maximos = [float(ponto["maior_preco"]) for ponto in serie]

    menor_global = min(minimos)
    maior_global = max(maximos)
    ultimo_preco = minimos[-1]
    primeiro_preco = minimos[0]
    variacao = round(ultimo_preco - primeiro_preco, 2)

    saida_dir.mkdir(parents=True, exist_ok=True)
    caminho_png = saida_dir / f"{prefixo_arquivo}_{rota.origem}_{rota.destino}.png"

    plt.rcParams.update(
        {
            "figure.facecolor": "#0f172a",
            "axes.facecolor": "#1e293b",
            "axes.edgecolor": "#334155",
            "axes.labelcolor": "#e2e8f0",
            "xtick.color": "#cbd5e1",
            "ytick.color": "#cbd5e1",
            "text.color": "#f8fafc",
            "grid.color": "#334155",
        }
    )

    fig, ax = plt.subplots(figsize=(10, 5.6), dpi=150)

    # Faixa entre menor e maior preço encontrado em cada dia
    if any(mx > mn for mx, mn in zip(maximos, minimos)):
        ax.fill_between(
            datas,
            minimos,
            maximos,
            color="#38bdf8",
            alpha=0.14,
            label="Faixa diária (mín – máx)",
        )

    # Linha da média diária (sutil)
    if any(abs(md - mn) > 1.0 for md, mn in zip(medias, minimos)):
        ax.plot(
            datas,
            medias,
            color="#94a3b8",
            linewidth=1.5,
            linestyle=":",
            label="Média diária",
        )

    # Linha principal: menor preço por dia
    ax.plot(
        datas,
        minimos,
        color="#38bdf8",
        linewidth=2.8,
        marker="o",
        markersize=5.5,
        markerfacecolor="#0ea5e9",
        markeredgecolor="#f8fafc",
        markeredgewidth=0.9,
        label=f"Menor preço do dia ({rota.moeda})",
        zorder=4,
    )

    # Linha de referência do preço-alvo
    ax.axhline(
        y=rota.preco_alvo,
        color="#22c55e",
        linewidth=2.0,
        linestyle="--",
        label=f"Preço-alvo ({rota.preco_alvo:,.0f} {rota.moeda})".replace(",", "."),
        zorder=3,
    )

    # Destaque do menor preço histórico no período e do último ponto
    idx_min = minimos.index(menor_global)
    ax.scatter(
        [datas[idx_min]],
        [minimos[idx_min]],
        color="#22c55e",
        s=90,
        zorder=5,
        edgecolors="#f8fafc",
        linewidths=1.2,
    )
    ax.annotate(
        f"Mín: {menor_global:,.0f}".replace(",", "."),
        xy=(datas[idx_min], minimos[idx_min]),
        xytext=(0, -18),
        textcoords="offset points",
        ha="center",
        fontsize=9,
        fontweight="bold",
        color="#4ade80",
    )

    ax.annotate(
        f"Atual: {ultimo_preco:,.0f}".replace(",", "."),
        xy=(datas[-1], minimos[-1]),
        xytext=(-6, 12),
        textcoords="offset points",
        ha="right",
        fontsize=9,
        fontweight="bold",
        color="#7dd3fc",
    )

    periodo_txt = (
        f"{rota.data_ida_inicio} a {rota.data_ida_fim}"
        if rota.modo_varredura
        else f"{rota.data_ida}" + (f" → {rota.data_volta}" if rota.data_volta else " (só ida)")
    )
    sinal = "+" if variacao > 0 else ""
    ax.set_title(
        f"Evolução de Preços: {rota.origem} → {rota.destino} ({periodo_txt})\n"
        f"{dias_disponiveis} dias monitorados | Mín: {menor_global:,.0f} | Atual: {ultimo_preco:,.0f} "
        f"({sinal}{variacao:,.0f} {rota.moeda})".replace(",", "."),
        fontsize=12,
        fontweight="bold",
        pad=14,
    )
    ax.set_ylabel(f"Preço ({rota.moeda})", fontsize=10.5, fontweight="bold")
    ax.set_xlabel("Data da consulta", fontsize=10)

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=5, maxticks=10))
    fig.autofmt_xdate(rotation=25)

    y_min = min(menor_global, rota.preco_alvo) * 0.90
    y_max = max(maior_global, rota.preco_alvo) * 1.08
    ax.set_ylim(y_min, y_max)

    ax.grid(True, linestyle="--", alpha=0.45)
    ax.legend(loc="upper right", frameon=True, facecolor="#0f172a", edgecolor="#334155", fontsize=9)

    fig.tight_layout()
    fig.savefig(caminho_png, dpi=150)
    plt.close(fig)

    logger.info(
        "Gráfico gerado com sucesso em %s (%d dias de dados).",
        caminho_png,
        dias_disponiveis,
    )
    return ResultadoGrafico(
        gerado=True,
        caminho_png=caminho_png,
        dias_disponiveis=dias_disponiveis,
        dias_necessarios=minimo_dias,
        menor_preco=menor_global,
        maior_preco=maior_global,
        ultimo_preco=ultimo_preco,
        variacao_periodo=variacao,
    )
