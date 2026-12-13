"""Orquestrador principal do Monitor de Passagens Aéreas (multiusuário, data fixa ou período)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import logging
import sys
import time
from typing import Sequence

from bot_handler import processar_atualizacoes_pendentes
from charts import gerar_grafico_evolucao_precos
from config import APP_VERSION, AppConfig, ConfigRota, carregar_configuracoes, configurar_logging
from database import HistoricoVoosDB, MonitorRota, RegistroVoo
from datetime import date, timedelta
from html import escape
import httpx
from notifier import (
    AvaliacaoAlerta,
    Notificador,
    ResultadoJanelaAlerta,
    avaliar_criterio_alerta,
)
from scraper import FlightScraper, MAX_ANTECEDENCIA_DIAS, VooEncontrado

ChaveCacheVoo = tuple[str, str, str, str | None, str, str, int, str]


@dataclass(frozen=True)
class ResultadoConsultaJanela:
    """Resultado completo obtido para uma janela (data_ida, data_volta)."""

    voos: list[VooEncontrado]
    registro: RegistroVoo
    ultima_consulta: RegistroVoo | None
    menor_historico: RegistroVoo | None
    avaliacao: AvaliacaoAlerta


def _configurar_stdout_utf8() -> None:
    """Garante saída UTF-8 segura no terminal do Windows."""
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass


def _construir_parser_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Monitor automático de preços de passagens aéreas (multiusuário).",
    )
    parser.add_argument(
        "--env",
        type=str,
        default=None,
        help="Caminho alternativo para o arquivo .env (padrão: ./.env).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Executa com dados simulados para validar banco de dados, logs e alertas.",
    )
    parser.add_argument(
        "--sem-notificacao",
        action="store_true",
        help="Desativa o envio de notificações nesta execução.",
    )
    parser.add_argument(
        "--enviar-relatorio",
        action="store_true",
        help="Força o envio imediato do relatório periódico de preços.",
    )
    parser.add_argument(
        "--chat-id",
        type=str,
        default=None,
        help="Restringe a execução apenas às rotas ativas de um chat_id específico.",
    )
    parser.add_argument(
        "--monitor-id",
        type=int,
        default=None,
        help="Restringe a execução apenas a um monitor_id específico.",
    )
    parser.add_argument(
        "--enviar-grafico",
        action="store_true",
        help="Força geração e envio do gráfico de evolução de preços (exige >= 7 dias de dados).",
    )
    parser.add_argument(
        "--apenas-grafico",
        action="store_true",
        help="Gera e envia apenas os gráficos a partir do histórico SQLite sem executar novas buscas.",
    )
    return parser


def _imprimir_resumo_unico(
    config: AppConfig,
    rota: ConfigRota,
    resultado: ResultadoConsultaJanela,
    notificacao_enviada: bool,
    relatorio_enviado: bool,
    dry_run: bool,
    destinatario_label: str,
) -> None:
    """Exibe resumo detalhado para consulta de data única."""
    melhor_registro = resultado.registro
    ultima_consulta = resultado.ultima_consulta
    menor_historico = resultado.menor_historico
    avaliacao = resultado.avaliacao
    voos = resultado.voos

    datas = f"{rota.data_ida} -> {rota.data_volta}" if rota.data_volta else f"{rota.data_ida} (só ida)"
    modo_txt = " [DRY-RUN]" if dry_run else ""

    largura = 74
    linha = "=" * largura
    sublinha = "-" * largura

    print()
    print(linha)
    print(f" MONITOR DE PASSAGENS AÉREAS{modo_txt} ({destinatario_label})")
    print(linha)
    print(f" Rota          : {rota.origem} -> {rota.destino} ({datas})")
    print(
        f" Configuração  : {rota.adultos} adulto(s) | Classe: {rota.classe} | "
        f"Mercado: {rota.pais} | Moeda: {rota.moeda}"
    )
    print(f" Provedor      : {config.scraper.provedor} | Consultado em: {melhor_registro.data_hora_consulta}")
    print(sublinha)
    print(
        f" MELHOR OFERTA : {melhor_registro.preco:.2f} {rota.moeda} | "
        f"{melhor_registro.companhia} | {melhor_registro.escalas}"
    )
    print(f" Preço-alvo    : {rota.preco_alvo:.2f} {rota.moeda}")

    if ultima_consulta is not None and avaliacao.variacao_absoluta is not None:
        sinal = "+" if avaliacao.variacao_absoluta > 0 else ""
        pct = (
            f" ({sinal}{avaliacao.variacao_percentual:.1f}%)"
            if avaliacao.variacao_percentual is not None
            else ""
        )
        print(
            f" Última busca  : {ultima_consulta.preco:.2f} {rota.moeda} "
            f"(variação: {sinal}{avaliacao.variacao_absoluta:.2f} {rota.moeda}{pct})"
        )
    else:
        print(" Última busca  : Primeira consulta registrada para esta rota/datas.")

    if menor_historico is not None:
        print(
            f" Mínimo hist.  : {menor_historico.preco:.2f} {rota.moeda} "
            f"({menor_historico.companhia} em {menor_historico.data_hora_consulta})"
        )

    print(sublinha)
    limite = config.scraper.max_voos_exibir
    print(f" TOP {min(limite, len(voos))} OPÇÕES ENCONTRADAS:")
    for idx, voo in enumerate(voos[:limite], start=1):
        horario = (
            f"{voo.horario_saida}-{voo.horario_chegada}"
            if voo.horario_saida and voo.horario_chegada
            else "Horário n/d"
        )
        print(
            f"   {idx}. {voo.preco:8.2f} {voo.moeda} | {voo.companhia:<28.28} | "
            f"{voo.escalas:<10} | {horario}"
        )

    print(sublinha)
    if avaliacao.deve_notificar:
        status_alerta = "ENVIADO" if notificacao_enviada else f"DISPARADO (canal={config.notificacao.canal})"
        print(f" ALERTA        : {status_alerta}")
        for motivo in avaliacao.motivos:
            print(f"   * {motivo}")
    else:
        print(" ALERTA        : Não acionado (acima do preço-alvo e sem queda de preço).")

    if config.notificacao.relatorio_periodico_dias > 0:
        status_rel = (
            "ENVIADO"
            if relatorio_enviado
            else f"Aguardando ciclo de {config.notificacao.relatorio_periodico_dias} dias"
        )
        print(f" RELATÓRIO {config.notificacao.relatorio_periodico_dias}d  : {status_rel}")

    print(f" Banco SQLite  : {config.db_path} (registro id={melhor_registro.id})")
    print(f" Log           : {config.log_path}")
    print(linha)
    print()


def _imprimir_resumo_varredura(
    config: AppConfig,
    rota: ConfigRota,
    resultados: list[ResultadoConsultaJanela],
    total_janelas: int,
    alertas: list[ResultadoJanelaAlerta],
    notificacao_enviada: bool,
    relatorio_enviado: bool,
    dry_run: bool,
    destinatario_label: str,
) -> None:
    """Exibe tabela consolidada das janelas consultadas em modo varredura."""
    ordenados = sorted(resultados, key=lambda item: item.registro.preco)
    melhor = ordenados[0].registro
    modo_txt = " [DRY-RUN]" if dry_run else ""

    largura = 86
    linha = "=" * largura
    sublinha = "-" * largura

    print()
    print(linha)
    print(f" MONITOR DE PASSAGENS AÉREAS - VARREDURA{modo_txt} ({destinatario_label})")
    print(linha)
    print(
        f" Rota          : {rota.origem} -> {rota.destino} | "
        f"Período: {rota.data_ida_inicio} a {rota.data_ida_fim}"
    )
    dur_txt = f"{rota.duracao_dias} dias (ida/volta)" if rota.duracao_dias else "Somente ida"
    print(
        f" Varredura     : {len(resultados)}/{total_janelas} janelas com preço | "
        f"Duração: {dur_txt} | Passo: {rota.intervalo_dias} dia(s)"
    )
    print(
        f" Configuração  : {rota.adultos} adulto(s) | Classe: {rota.classe} | "
        f"Mercado: {rota.pais} | Moeda: {rota.moeda} | Alvo: {rota.preco_alvo:.2f} {rota.moeda}"
    )
    print(sublinha)
    datas_melhor = f"{melhor.data_ida} -> {melhor.data_volta}" if melhor.data_volta else melhor.data_ida
    print(
        f" MELHOR OFERTA : {melhor.preco:.2f} {rota.moeda} | {datas_melhor} | "
        f"{melhor.companhia} ({melhor.escalas})"
    )
    print(sublinha)
    print(" RANKING DAS JANELAS (MENOR PREÇO PRIMEIRO):")
    for idx, item in enumerate(ordenados, start=1):
        reg = item.registro
        datas = f"{reg.data_ida}->{reg.data_volta}" if reg.data_volta else f"{reg.data_ida} (só ida)"
        var_txt = ""
        if item.avaliacao.variacao_absoluta is not None:
            sinal = "+" if item.avaliacao.variacao_absoluta > 0 else ""
            var_txt = f" [{sinal}{item.avaliacao.variacao_absoluta:.0f}]"
        flag = " *ALERTA*" if item.avaliacao.deve_notificar else ""
        print(
            f"  {idx:2d}. {reg.preco:9.2f} {rota.moeda}{var_txt:<8} | {datas:<22} | "
            f"{reg.companhia:<24.24} | {reg.escalas:<10}{flag}"
        )

    print(sublinha)
    if alertas:
        status_alerta = "ENVIADO" if notificacao_enviada else f"DISPARADO (canal={config.notificacao.canal})"
        print(f" ALERTA        : {status_alerta} ({len(alertas)} janela(s) atingiram o critério)")
    else:
        print(" ALERTA        : Não acionado (nenhuma janela atingiu o alvo nem teve queda).")

    if config.notificacao.relatorio_periodico_dias > 0:
        status_rel = (
            "ENVIADO"
            if relatorio_enviado
            else f"Aguardando ciclo de {config.notificacao.relatorio_periodico_dias} dias"
        )
        print(f" RELATÓRIO {config.notificacao.relatorio_periodico_dias}d  : {status_rel}")

    print(f" Banco SQLite  : {config.db_path} ({len(resultados)} novos registros salvos)")
    print(f" Log           : {config.log_path}")
    print(linha)
    print()


def _processar_grafico_monitor(
    *,
    config: AppConfig,
    db: HistoricoVoosDB,
    notificador: Notificador,
    rota: ConfigRota,
    monitor: MonitorRota | None,
    destinatario_chat_id: str | None,
    forcar_grafico: bool,
    avisar_se_insuficiente: bool,
    logger: logging.Logger,
) -> bool:
    """Gera e envia o gráfico PNG de 15 dias ou sob demanda quando houver >= 7 dias de dados."""
    deve_por_ciclo = (
        db.deve_enviar_grafico_monitor(monitor, config.notificacao.grafico_periodico_dias)
        if monitor is not None
        else False
    )
    if not (forcar_grafico or deve_por_ciclo):
        return False

    saida_dir = config.log_path.parent / "charts"
    prefixo = f"mon{monitor.id}" if monitor is not None else "rota"
    res = gerar_grafico_evolucao_precos(
        db=db,
        rota=rota,
        saida_dir=saida_dir,
        minimo_dias=config.notificacao.grafico_minimo_dias,
        prefixo_arquivo=prefixo,
    )

    if not res.gerado or res.caminho_png is None:
        logger.info(
            "Gráfico não gerado para %s->%s: %s",
            rota.origem,
            rota.destino,
            res.motivo_indisponivel,
        )
        if avisar_se_insuficiente and res.motivo_indisponivel:
            notificador.enviar_aviso_telegram(
                f"📊 <b>Gráfico {escape(rota.origem)} → {escape(rota.destino)}</b>\n\n"
                f"⏳ {escape(res.motivo_indisponivel)}",
                telegram_chat_id=destinatario_chat_id,
            )
        return False

    var = res.variacao_periodo or 0.0
    if var < 0:
        tendencia = f"🟢📉 Queda de {abs(var):.0f} {rota.moeda} no período"
    elif var > 0:
        tendencia = f"🔴📈 Alta de +{var:.0f} {rota.moeda} no período"
    else:
        tendencia = "➖ Preço estável no período"

    legenda = (
        f"<b>📈 Gráfico de Preços: {escape(rota.origem)} → {escape(rota.destino)}</b>\n"
        f"<b>Histórico:</b> {res.dias_disponiveis} dias analisados\n"
        f"<b>Mínimo:</b> {res.menor_preco:.2f} {escape(rota.moeda)} | "
        f"<b>Atual:</b> {res.ultimo_preco:.2f} {escape(rota.moeda)}\n"
        f"<b>Tendência:</b> {escape(tendencia)}"
    )
    enviado = notificador.enviar_grafico_telegram(
        caminho_png=res.caminho_png,
        legenda_html=legenda,
        telegram_chat_id=destinatario_chat_id,
    )
    if enviado and deve_por_ciclo and monitor is not None:
        db.registrar_envio_grafico_monitor(monitor.id)
    return enviado


def _executar_rota_individual(
    *,
    config: AppConfig,
    db: HistoricoVoosDB,
    scraper: FlightScraper,
    rota: ConfigRota,
    monitor: MonitorRota | None,
    cache_voos: dict[ChaveCacheVoo, tuple[list[VooEncontrado], RegistroVoo | None]],
    dry_run: bool,
    sem_notificacao: bool,
    forcar_relatorio: bool,
    forcar_grafico: bool,
    logger: logging.Logger,
) -> bool:
    """Executa a varredura de uma rota (de um monitor multiusuário ou da config .env)."""
    janelas = rota.gerar_janelas_consulta()
    destinatario_chat_id = monitor.chat_id if monitor else config.notificacao.telegram_chat_id
    destinatario_label = (
        f"monitor #{monitor.id} | chat {monitor.chat_id}"
        if monitor
        else "config .env"
    )
    logger.info(
        "--- Monitorando [%s] %s->%s | %d janela(s) | %s/%s | alvo=%.2f ---",
        destinatario_label,
        rota.origem,
        rota.destino,
        len(janelas),
        rota.moeda,
        rota.pais,
        rota.preco_alvo,
    )

    resultados: list[ResultadoConsultaJanela] = []
    alertas_disparados: list[ResultadoJanelaAlerta] = []

    for indice, janela in enumerate(janelas, start=1):
        rota_janela = rota.para_janela(janela)
        if len(janelas) > 1:
            logger.info(
                "[%d/%d] Consultando janela %s -> %s",
                indice,
                len(janelas),
                janela.data_ida,
                janela.data_volta or "só ida",
            )

        chave_cache: ChaveCacheVoo = (
            rota_janela.origem,
            rota_janela.destino,
            rota_janela.data_ida,
            rota_janela.data_volta,
            rota_janela.moeda,
            rota_janela.pais,
            rota_janela.adultos,
            rota_janela.classe,
        )

        ultima_consulta = db.obter_ultima_consulta(
            origem=rota_janela.origem,
            destino=rota_janela.destino,
            data_ida=rota_janela.data_ida,
            data_volta=rota_janela.data_volta,
        )

        usou_cache = chave_cache in cache_voos
        if usou_cache:
            voos, registro_cache = cache_voos[chave_cache]
            logger.debug("Reaproveitando resultado em cache da execução para %s.", chave_cache)
        else:
            voos = scraper.buscar_voos(rota_janela, dry_run=dry_run)
            registro_cache = None

        if voos:
            if registro_cache is not None:
                melhor_registro = registro_cache
            else:
                melhor_voo = voos[0]
                registro_novo = RegistroVoo(
                    data_hora_consulta=RegistroVoo.agora_iso(),
                    origem=rota_janela.origem,
                    destino=rota_janela.destino,
                    data_ida=rota_janela.data_ida,
                    data_volta=rota_janela.data_volta,
                    companhia=melhor_voo.companhia,
                    escalas=melhor_voo.escalas,
                    preco=melhor_voo.preco,
                    link_ou_detalhes=melhor_voo.link_ou_detalhes,
                )
                registro_id = db.salvar_consulta(registro_novo)
                melhor_registro = RegistroVoo(
                    id=registro_id,
                    data_hora_consulta=registro_novo.data_hora_consulta,
                    origem=registro_novo.origem,
                    destino=registro_novo.destino,
                    data_ida=registro_novo.data_ida,
                    data_volta=registro_novo.data_volta,
                    companhia=registro_novo.companhia,
                    escalas=registro_novo.escalas,
                    preco=registro_novo.preco,
                    link_ou_detalhes=registro_novo.link_ou_detalhes,
                )
                cache_voos[chave_cache] = (voos, melhor_registro)

            menor_historico = db.obter_menor_preco_historico(
                origem=rota_janela.origem,
                destino=rota_janela.destino,
                data_ida=rota_janela.data_ida,
                data_volta=rota_janela.data_volta,
            )

            avaliacao = avaliar_criterio_alerta(
                preco_atual=melhor_registro.preco,
                preco_alvo=rota_janela.preco_alvo,
                ultima_consulta=ultima_consulta,
                margem_aproximacao_pct=rota_janela.margem_aproximacao_pct,
                modo_alerta=rota_janela.modo_alerta,
            )

            resultados.append(
                ResultadoConsultaJanela(
                    voos=voos,
                    registro=melhor_registro,
                    ultima_consulta=ultima_consulta,
                    menor_historico=menor_historico,
                    avaliacao=avaliacao,
                )
            )
            if avaliacao.deve_notificar:
                alertas_disparados.append(
                    ResultadoJanelaAlerta(
                        registro=melhor_registro,
                        avaliacao=avaliacao,
                        menor_historico=menor_historico,
                    )
                )
        elif not usou_cache:
            cache_voos[chave_cache] = ([], None)

        if (
            not usou_cache
            and indice < len(janelas)
            and not dry_run
            and config.scraper.pausa_entre_consultas > 0
        ):
            time.sleep(config.scraper.pausa_entre_consultas)

    if not resultados:
        logger.warning(
            "Nenhum voo obtido para [%s] %s->%s.",
            destinatario_label,
            rota.origem,
            rota.destino,
        )
        if forcar_relatorio and not sem_notificacao:
            limite_dt = date.today() + timedelta(days=MAX_ANTECEDENCIA_DIAS)
            data_ref_str = rota.data_ida_inicio or rota.data_ida
            alem_limite = date.fromisoformat(data_ref_str) > limite_dt
            if alem_limite:
                motivo = (
                    f"As companhias aéreas só liberam voos com até ~11 meses ({MAX_ANTECEDENCIA_DIAS} dias) "
                    f"de antecedência (atualmente até <b>{limite_dt.strftime('%d/%m/%Y')}</b>).\n\n"
                    f"Use /minhas → <b>✏️ Editar</b> para escolher datas dentro desse prazo."
                )
            else:
                motivo = (
                    "Não encontramos voos disponíveis para essas datas no momento "
                    "(algumas rotas sazonais ou muito distantes ainda podem estar sem tarifa publicada)."
                )
            Notificador(config.notificacao).enviar_aviso_telegram(
                f"⚠️ <b>Sem voos encontrados para {escape(rota.origem)} → {escape(rota.destino)}</b>\n\n{motivo}",
                telegram_chat_id=destinatario_chat_id,
            )
        return False

    notificacao_enviada = False
    relatorio_enviado = False
    if sem_notificacao:
        logger.info("Envio de notificações suprimido via flag --sem-notificacao.")
    else:
        notificador = Notificador(config.notificacao)
        if len(janelas) == 1:
            unico = resultados[0]
            notificacao_enviada = notificador.notificar_se_necessario(
                rota=rota,
                melhor_voo=unico.registro,
                avaliacao=unico.avaliacao,
                menor_historico=unico.menor_historico,
                telegram_chat_id=destinatario_chat_id,
            )
        else:
            melhor_geral = min(resultados, key=lambda r: r.registro.preco).registro
            notificacao_enviada = notificador.notificar_varredura_consolidada(
                rota=rota,
                alertas=alertas_disparados,
                melhor_geral=melhor_geral,
                total_janelas_consultadas=len(janelas),
                telegram_chat_id=destinatario_chat_id,
            )

        deve_por_ciclo = (
            db.deve_enviar_relatorio_monitor(monitor, config.notificacao.relatorio_periodico_dias)
            if monitor is not None
            else db.deve_enviar_relatorio_periodico(config.notificacao.relatorio_periodico_dias)
        )
        deve_enviar_relatorio = forcar_relatorio or deve_por_ciclo
        if deve_enviar_relatorio:
            itens_relatorio = [
                ResultadoJanelaAlerta(
                    registro=item.registro,
                    avaliacao=item.avaliacao,
                    menor_historico=item.menor_historico,
                )
                for item in resultados
            ]
            estatisticas = db.obter_estatisticas_rota(
                origem=rota.origem,
                destino=rota.destino,
                data_ida_inicio=rota.data_ida_inicio,
                data_ida_fim=rota.data_ida_fim,
            )
            relatorio_enviado = notificador.enviar_relatorio_periodico(
                rota=rota,
                resultados_atuais=itens_relatorio,
                estatisticas=estatisticas,
                total_janelas_consultadas=len(janelas),
                telegram_chat_id=destinatario_chat_id,
            )
            # Só atualiza o contador de 3 dias quando enviado pelo ciclo automático
            if relatorio_enviado and deve_por_ciclo:
                if monitor is not None:
                    db.registrar_envio_relatorio_monitor(monitor.id)
                else:
                    db.registrar_envio_relatorio_periodico()

        _processar_grafico_monitor(
            config=config,
            db=db,
            notificador=notificador,
            rota=rota,
            monitor=monitor,
            destinatario_chat_id=destinatario_chat_id,
            forcar_grafico=forcar_grafico,
            avisar_se_insuficiente=forcar_grafico,
            logger=logger,
        )

    if len(janelas) == 1:
        _imprimir_resumo_unico(
            config=config,
            rota=rota,
            resultado=resultados[0],
            notificacao_enviada=notificacao_enviada,
            relatorio_enviado=relatorio_enviado,
            dry_run=dry_run,
            destinatario_label=destinatario_label,
        )
    else:
        _imprimir_resumo_varredura(
            config=config,
            rota=rota,
            resultados=resultados,
            total_janelas=len(janelas),
            alertas=alertas_disparados,
            notificacao_enviada=notificacao_enviada,
            relatorio_enviado=relatorio_enviado,
            dry_run=dry_run,
            destinatario_label=destinatario_label,
        )

    return True


def _sincronizar_com_hostinger(
    db: HistoricoVoosDB,
    config: AppConfig,
    logger: logging.Logger,
) -> bool:
    """Busca a lista atualizada de usuários/monitores ativos na API da Hostinger."""
    api_url = config.notificacao.hostinger_api_url
    api_secret = config.notificacao.hostinger_api_secret
    if not api_url or not api_secret:
        return False

    headers = {
        "Authorization": f"Bearer {api_secret}",
        "X-API-Key": api_secret,
    }
    try:
        with httpx.Client(timeout=20) as client:
            resp = client.get(api_url, params={"action": "monitores"}, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        if not payload.get("ok"):
            logger.error("API da Hostinger retornou erro: %s", payload)
            return False
        db.sincronizar_estado_remoto(
            usuarios_remotos=list(payload.get("usuarios", [])),
            monitores_remotos=list(payload.get("monitores", [])),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Falha ao sincronizar monitores com a Hostinger (%s). Usando estado local do SQLite.",
            exc,
        )
        return False


def executar_monitor(argv: Sequence[str] | None = None) -> int:
    """Executa um ciclo completo de monitoramento (todos os monitores ativos ou .env)."""
    _configurar_stdout_utf8()
    args = _construir_parser_cli().parse_args(argv)

    try:
        config = carregar_configuracoes(env_path=args.env)
    except ValueError as exc:
        print(f"[ERRO DE CONFIGURAÇÃO] {exc}", file=sys.stderr)
        return 2

    logger = configurar_logging(config.log_path, config.log_level)
    logger.info("=== Iniciando ciclo do Monitor de Passagens Aéreas v%s ===", APP_VERSION)

    db = HistoricoVoosDB(config.db_path)

    # Modo Hostinger Webhook: sincroniza rotas remotas; caso contrário, processa getUpdates
    if not args.dry_run and config.notificacao.hostinger_api_url:
        _sincronizar_com_hostinger(db, config, logger)
    elif not args.dry_run and not args.sem_notificacao and config.notificacao.telegram_bot_token:
        processar_atualizacoes_pendentes(db, config, timeout_long_polling=0)

    db.garantir_admin_e_rota_padrao(config.notificacao.admin_chat_id, config.rota)
    monitores_ativos = db.listar_monitores_ativos()
    if args.chat_id:
        filtro_chat = args.chat_id.strip()
        monitores_ativos = [m for m in monitores_ativos if m.chat_id == filtro_chat]
        logger.info(
            "Filtro --chat-id=%s ativo: %d monitor(es) encontrado(s).",
            filtro_chat,
            len(monitores_ativos),
        )
        if not monitores_ativos:
            logger.warning("Nenhum monitor ativo encontrado para chat_id=%s.", filtro_chat)
            return 0

    if args.monitor_id is not None:
        monitores_ativos = [m for m in monitores_ativos if m.id == args.monitor_id]
        logger.info(
            "Filtro --monitor-id=%d ativo: %d monitor(es) encontrado(s).",
            args.monitor_id,
            len(monitores_ativos),
        )
        if not monitores_ativos:
            logger.warning("Nenhum monitor ativo encontrado para monitor_id=%d.", args.monitor_id)
            return 0

    if args.apenas_grafico:
        logger.info("=== Modo --apenas-grafico ativo (sem novas consultas de voo) ===")
        notificador = Notificador(config.notificacao)
        if monitores_ativos:
            for monitor in monitores_ativos:
                _processar_grafico_monitor(
                    config=config,
                    db=db,
                    notificador=notificador,
                    rota=monitor.para_config_rota(),
                    monitor=monitor,
                    destinatario_chat_id=monitor.chat_id,
                    forcar_grafico=True,
                    avisar_se_insuficiente=True,
                    logger=logger,
                )
        else:
            _processar_grafico_monitor(
                config=config,
                db=db,
                notificador=notificador,
                rota=config.rota,
                monitor=None,
                destinatario_chat_id=config.notificacao.telegram_chat_id,
                forcar_grafico=True,
                avisar_se_insuficiente=True,
                logger=logger,
            )
        return 0

    scraper = FlightScraper(config.scraper)
    cache_voos: dict[ChaveCacheVoo, tuple[list[VooEncontrado], RegistroVoo | None]] = {}

    sucessos = 0
    if monitores_ativos:
        logger.info("Total de monitores ativos (usuários aprovados): %d", len(monitores_ativos))
        for monitor in monitores_ativos:
            rota_monitor = monitor.para_config_rota()
            ok = _executar_rota_individual(
                config=config,
                db=db,
                scraper=scraper,
                rota=rota_monitor,
                monitor=monitor,
                cache_voos=cache_voos,
                dry_run=args.dry_run,
                sem_notificacao=args.sem_notificacao,
                forcar_relatorio=args.enviar_relatorio,
                forcar_grafico=args.enviar_grafico,
                logger=logger,
            )
            if ok:
                sucessos += 1
    else:
        # Fallback caso não exista ADMIN_CHAT_ID/usuário configurado (uso puramente local via .env)
        ok = _executar_rota_individual(
            config=config,
            db=db,
            scraper=scraper,
            rota=config.rota,
            monitor=None,
            cache_voos=cache_voos,
            dry_run=args.dry_run,
            sem_notificacao=args.sem_notificacao,
            forcar_relatorio=args.enviar_relatorio,
            forcar_grafico=args.enviar_grafico,
            logger=logger,
        )
        if ok:
            sucessos += 1

    if sucessos == 0:
        logger.warning(
            "Nenhum monitor retornou voos disponíveis nesta execução (ex: datas além de 330 dias ou sem tarifa publicada)."
        )
        print(
            f"[AVISO] Nenhum voo disponível encontrado nesta execução. "
            f"Consulte {config.log_path} para detalhes."
        )
        return 0

    logger.info("=== Ciclo concluído com sucesso (%d monitor(es) processado(s)) ===", sucessos)
    return 0


if __name__ == "__main__":
    raise SystemExit(executar_monitor())
