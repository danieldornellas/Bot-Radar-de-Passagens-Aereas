"""Camada de persistência em SQLite para histórico de voos, usuários e monitores."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Iterator, Literal

from config import ClasseCabine, ConfigRota, ModoAlerta

logger = logging.getLogger("monitor_passagens.database")

CHAVE_ULTIMO_RELATORIO = "ultimo_relatorio_periodico"
CHAVE_TELEGRAM_OFFSET = "telegram_last_update_id"

StatusUsuario = Literal["aprovado", "pendente", "recusado", "bloqueado"]


@dataclass(frozen=True)
class EstatisticasRota:
    """Resumo estatístico acumulado no SQLite para uma rota/período."""

    total_registros: int
    menor_preco: float
    maior_preco: float
    preco_medio: float
    melhor_registro_historico: RegistroVoo | None
    primeira_consulta: str | None


@dataclass(frozen=True)
class RegistroVoo:
    """Representa um registro salvo na tabela de histórico de voos."""

    data_hora_consulta: str
    origem: str
    destino: str
    data_ida: str
    data_volta: str | None
    companhia: str
    escalas: str
    preco: float
    link_ou_detalhes: str
    id: int | None = None

    @staticmethod
    def agora_iso() -> str:
        """Retorna a data/hora atual em formato ISO-8601 com offset local."""
        return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class UsuarioBot:
    """Usuário autorizado ou pendente de autorização no bot do Telegram."""

    chat_id: str
    nome: str
    username: str | None
    status: StatusUsuario
    is_admin: bool
    etapa_cadastro: str | None
    rascunho: dict[str, Any]
    criado_em: str
    atualizado_em: str


@dataclass(frozen=True)
class MonitorRota:
    """Configuração de rota monitorada pertencente a um usuário."""

    id: int
    chat_id: str
    origem: str
    destino: str
    data_ida_inicio: str
    data_ida_fim: str
    duracao_dias: int
    intervalo_dias: int
    moeda: str
    pais: str
    idioma: str
    adultos: int
    classe: ClasseCabine
    preco_alvo: float
    ativo: bool
    ultimo_relatorio_em: str | None
    criado_em: str
    ultimo_grafico_em: str | None = None
    margem_aproximacao_pct: float = 20.0
    modo_alerta: ModoAlerta = "alvo"

    def para_config_rota(self) -> ConfigRota:
        """Converte este monitor salvo no SQLite para `ConfigRota` compatível com o scraper."""
        eh_periodo = self.data_ida_inicio != self.data_ida_fim
        if eh_periodo:
            data_volta_base = (
                (datetime.fromisoformat(self.data_ida_inicio).date() + timedelta(days=self.duracao_dias)).isoformat()
                if self.duracao_dias > 0
                else None
            )
            return ConfigRota(
                origem=self.origem,
                destino=self.destino,
                data_ida=self.data_ida_inicio,
                data_volta=data_volta_base,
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

        data_volta = (
            (datetime.fromisoformat(self.data_ida_inicio).date() + timedelta(days=self.duracao_dias)).isoformat()
            if self.duracao_dias > 0
            else None
        )
        return ConfigRota(
            origem=self.origem,
            destino=self.destino,
            data_ida=self.data_ida_inicio,
            data_volta=data_volta,
            moeda=self.moeda,
            pais=self.pais,
            idioma=self.idioma,
            adultos=self.adultos,
            classe=self.classe,
            preco_alvo=self.preco_alvo,
            data_ida_inicio=None,
            data_ida_fim=None,
            duracao_dias=self.duracao_dias,
            intervalo_dias=self.intervalo_dias,
            margem_aproximacao_pct=self.margem_aproximacao_pct,
            modo_alerta=self.modo_alerta,
        )


class HistoricoVoosDB:
    """Gerenciador do banco SQLite `historico_voos.db`."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._inicializar_tabelas()

    @contextmanager
    def _conectar(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _inicializar_tabelas(self) -> None:
        """Cria todas as tabelas e índices necessários caso ainda não existam."""
        sql_historico = """
        CREATE TABLE IF NOT EXISTS historico_voos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data_hora_consulta TEXT NOT NULL,
            origem TEXT NOT NULL,
            destino TEXT NOT NULL,
            data_ida TEXT NOT NULL,
            data_volta TEXT,
            companhia TEXT NOT NULL,
            escalas TEXT NOT NULL,
            preco REAL NOT NULL,
            link_ou_detalhes TEXT NOT NULL
        );
        """
        sql_indice = """
        CREATE INDEX IF NOT EXISTS idx_historico_rota_data
        ON historico_voos (origem, destino, data_ida, data_volta, id DESC);
        """
        sql_estado = """
        CREATE TABLE IF NOT EXISTS monitor_estado (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL
        );
        """
        sql_usuarios = """
        CREATE TABLE IF NOT EXISTS usuarios (
            chat_id TEXT PRIMARY KEY,
            nome TEXT NOT NULL,
            username TEXT,
            status TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            etapa_cadastro TEXT,
            rascunho_json TEXT,
            criado_em TEXT NOT NULL,
            atualizado_em TEXT NOT NULL
        );
        """
        sql_monitores = """
        CREATE TABLE IF NOT EXISTS monitores (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            origem TEXT NOT NULL,
            destino TEXT NOT NULL,
            data_ida_inicio TEXT NOT NULL,
            data_ida_fim TEXT NOT NULL,
            duracao_dias INTEGER NOT NULL DEFAULT 0,
            intervalo_dias INTEGER NOT NULL DEFAULT 7,
            moeda TEXT NOT NULL DEFAULT 'BRL',
            pais TEXT NOT NULL DEFAULT 'BR',
            idioma TEXT NOT NULL DEFAULT 'pt-BR',
            adultos INTEGER NOT NULL DEFAULT 1,
            classe TEXT NOT NULL DEFAULT 'economy',
            preco_alvo REAL NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1,
            ultimo_relatorio_em TEXT,
            ultimo_grafico_em TEXT,
            criado_em TEXT NOT NULL,
            FOREIGN KEY (chat_id) REFERENCES usuarios(chat_id)
        );
        """
        sql_indice_monitores = """
        CREATE INDEX IF NOT EXISTS idx_monitores_chat_ativo
        ON monitores (chat_id, ativo);
        """
        with self._conectar() as conn:
            conn.execute(sql_historico)
            conn.execute(sql_indice)
            conn.execute(sql_estado)
            conn.execute(sql_usuarios)
            conn.execute(sql_monitores)
            conn.execute(sql_indice_monitores)
            # Migração segura para bancos já existentes
            cols_mon = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(monitores);").fetchall()
            }
            if "ultimo_grafico_em" not in cols_mon:
                conn.execute("ALTER TABLE monitores ADD COLUMN ultimo_grafico_em TEXT;")
            if "margem_aproximacao_pct" not in cols_mon:
                conn.execute(
                    "ALTER TABLE monitores ADD COLUMN margem_aproximacao_pct REAL NOT NULL DEFAULT 20.0;"
                )
            if "modo_alerta" not in cols_mon:
                conn.execute(
                    "ALTER TABLE monitores ADD COLUMN modo_alerta TEXT NOT NULL DEFAULT 'alvo';"
                )
            cols_usr = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(usuarios);").fetchall()
            }
            if "max_rotas" not in cols_usr:
                conn.execute("ALTER TABLE usuarios ADD COLUMN max_rotas INTEGER NOT NULL DEFAULT 2;")
        logger.debug("Banco de dados inicializado em: %s", self.db_path)

    # ------------------------------------------------------------------
    # Histórico de voos
    # ------------------------------------------------------------------

    @staticmethod
    def _row_para_registro(row: sqlite3.Row) -> RegistroVoo:
        return RegistroVoo(
            id=int(row["id"]),
            data_hora_consulta=str(row["data_hora_consulta"]),
            origem=str(row["origem"]),
            destino=str(row["destino"]),
            data_ida=str(row["data_ida"]),
            data_volta=str(row["data_volta"]) if row["data_volta"] is not None else None,
            companhia=str(row["companhia"]),
            escalas=str(row["escalas"]),
            preco=float(row["preco"]),
            link_ou_detalhes=str(row["link_ou_detalhes"]),
        )

    def salvar_consulta(self, registro: RegistroVoo) -> int:
        """Insere uma consulta de voo no banco e retorna o ID gerado."""
        sql = """
        INSERT INTO historico_voos (
            data_hora_consulta,
            origem,
            destino,
            data_ida,
            data_volta,
            companhia,
            escalas,
            preco,
            link_ou_detalhes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        with self._conectar() as conn:
            cursor = conn.execute(
                sql,
                (
                    registro.data_hora_consulta,
                    registro.origem,
                    registro.destino,
                    registro.data_ida,
                    registro.data_volta,
                    registro.companhia,
                    registro.escalas,
                    registro.preco,
                    registro.link_ou_detalhes,
                ),
            )
            novo_id = int(cursor.lastrowid or 0)
        logger.info(
            "Registro salvo no SQLite (id=%d | %s->%s | %.2f | %s).",
            novo_id,
            registro.origem,
            registro.destino,
            registro.preco,
            registro.companhia,
        )
        return novo_id

    def salvar_consultas(self, registros: Iterable[RegistroVoo]) -> list[int]:
        """Salva múltiplos registros em uma única transação."""
        ids: list[int] = []
        sql = """
        INSERT INTO historico_voos (
            data_hora_consulta,
            origem,
            destino,
            data_ida,
            data_volta,
            companhia,
            escalas,
            preco,
            link_ou_detalhes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        with self._conectar() as conn:
            for registro in registros:
                cursor = conn.execute(
                    sql,
                    (
                        registro.data_hora_consulta,
                        registro.origem,
                        registro.destino,
                        registro.data_ida,
                        registro.data_volta,
                        registro.companhia,
                        registro.escalas,
                        registro.preco,
                        registro.link_ou_detalhes,
                    ),
                )
                ids.append(int(cursor.lastrowid or 0))
        logger.info("%d registros salvos no SQLite.", len(ids))
        return ids

    def obter_ultima_consulta(
        self,
        origem: str,
        destino: str,
        data_ida: str,
        data_volta: str | None,
    ) -> RegistroVoo | None:
        """Retorna o registro mais recente salvo para a mesma rota e datas."""
        if data_volta is None:
            sql = """
            SELECT * FROM historico_voos
            WHERE origem = ? AND destino = ? AND data_ida = ? AND data_volta IS NULL
            ORDER BY id DESC
            LIMIT 1;
            """
            params: tuple[object, ...] = (origem, destino, data_ida)
        else:
            sql = """
            SELECT * FROM historico_voos
            WHERE origem = ? AND destino = ? AND data_ida = ? AND data_volta = ?
            ORDER BY id DESC
            LIMIT 1;
            """
            params = (origem, destino, data_ida, data_volta)

        with self._conectar() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._row_para_registro(row) if row else None

    def obter_menor_preco_historico(
        self,
        origem: str,
        destino: str,
        data_ida: str,
        data_volta: str | None,
    ) -> RegistroVoo | None:
        """Retorna o registro com menor preço já observado para a rota/datas."""
        if data_volta is None:
            sql = """
            SELECT * FROM historico_voos
            WHERE origem = ? AND destino = ? AND data_ida = ? AND data_volta IS NULL
            ORDER BY preco ASC, id DESC
            LIMIT 1;
            """
            params: tuple[object, ...] = (origem, destino, data_ida)
        else:
            sql = """
            SELECT * FROM historico_voos
            WHERE origem = ? AND destino = ? AND data_ida = ? AND data_volta = ?
            ORDER BY preco ASC, id DESC
            LIMIT 1;
            """
            params = (origem, destino, data_ida, data_volta)

        with self._conectar() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._row_para_registro(row) if row else None

    def listar_ultimos_registros(self, limite: int = 10) -> list[RegistroVoo]:
        """Lista os últimos registros inseridos no banco para auditoria."""
        sql = "SELECT * FROM historico_voos ORDER BY id DESC LIMIT ?;"
        with self._conectar() as conn:
            rows = conn.execute(sql, (limite,)).fetchall()
        return [self._row_para_registro(row) for row in rows]

    def contar_registros(self) -> int:
        """Retorna o total de registros persistidos."""
        with self._conectar() as conn:
            row = conn.execute("SELECT COUNT(*) AS total FROM historico_voos;").fetchone()
        return int(row["total"]) if row else 0

    def obter_estatisticas_rota(
        self,
        origem: str,
        destino: str,
        data_ida_inicio: str | None = None,
        data_ida_fim: str | None = None,
    ) -> EstatisticasRota | None:
        """Calcula estatísticas históricas acumuladas para a rota (e período, se informado)."""
        filtros = ["origem = ?", "destino = ?"]
        params: list[object] = [origem, destino]
        if data_ida_inicio and data_ida_fim:
            filtros.append("data_ida >= ?")
            filtros.append("data_ida <= ?")
            params.extend([data_ida_inicio, data_ida_fim])

        where_sql = " AND ".join(filtros)
        sql_stats = f"""
        SELECT
            COUNT(*) AS total,
            MIN(preco) AS menor,
            MAX(preco) AS maior,
            AVG(preco) AS media,
            MIN(data_hora_consulta) AS primeira
        FROM historico_voos
        WHERE {where_sql};
        """
        sql_melhor = f"""
        SELECT * FROM historico_voos
        WHERE {where_sql}
        ORDER BY preco ASC, id DESC
        LIMIT 1;
        """

        with self._conectar() as conn:
            stats_row = conn.execute(sql_stats, params).fetchone()
            if not stats_row or int(stats_row["total"] or 0) == 0:
                return None
            melhor_row = conn.execute(sql_melhor, params).fetchone()

        return EstatisticasRota(
            total_registros=int(stats_row["total"]),
            menor_preco=float(stats_row["menor"]),
            maior_preco=float(stats_row["maior"]),
            preco_medio=float(stats_row["media"]),
            melhor_registro_historico=self._row_para_registro(melhor_row) if melhor_row else None,
            primeira_consulta=str(stats_row["primeira"]) if stats_row["primeira"] else None,
        )

    def obter_serie_diaria_rota(
        self,
        origem: str,
        destino: str,
        data_ida_inicio: str | None = None,
        data_ida_fim: str | None = None,
        ultimos_dias: int = 60,
    ) -> list[dict[str, object]]:
        """Retorna série diária (menor, média e maior preço por dia de consulta) para gráficos."""
        filtros = ["origem = ?", "destino = ?"]
        params: list[object] = [origem.upper(), destino.upper()]
        if data_ida_inicio and data_ida_fim:
            filtros.append("data_ida >= ?")
            filtros.append("data_ida <= ?")
            params.extend([data_ida_inicio, data_ida_fim])

        where_sql = " AND ".join(filtros)
        sql = f"""
        SELECT
            substr(data_hora_consulta, 1, 10) AS dia,
            MIN(preco) AS menor_preco,
            AVG(preco) AS preco_medio,
            MAX(preco) AS maior_preco,
            COUNT(*) AS qtd
        FROM historico_voos
        WHERE {where_sql}
        GROUP BY substr(data_hora_consulta, 1, 10)
        ORDER BY dia DESC
        LIMIT ?;
        """
        params.append(max(1, ultimos_dias))
        with self._conectar() as conn:
            rows = conn.execute(sql, params).fetchall()
        serie = [
            {
                "dia": str(r["dia"]),
                "menor_preco": float(r["menor_preco"]),
                "preco_medio": float(r["preco_medio"]),
                "maior_preco": float(r["maior_preco"]),
                "qtd": int(r["qtd"]),
            }
            for r in rows
        ]
        serie.reverse()
        return serie

    # ------------------------------------------------------------------
    # Estado global (offset Telegram / relatório legado)
    # ------------------------------------------------------------------

    def obter_estado(self, chave: str) -> str | None:
        """Lê um valor de metadado persistido em `monitor_estado`."""
        with self._conectar() as conn:
            row = conn.execute(
                "SELECT valor FROM monitor_estado WHERE chave = ?;",
                (chave,),
            ).fetchone()
        return str(row["valor"]) if row else None

    def definir_estado(self, chave: str, valor: str) -> None:
        """Grava ou atualiza um metadado em `monitor_estado`."""
        with self._conectar() as conn:
            conn.execute(
                """
                INSERT INTO monitor_estado (chave, valor)
                VALUES (?, ?)
                ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor;
                """,
                (chave, valor),
            )

    @staticmethod
    def _intervalo_atingido(ultimo_str: str | None, intervalo_dias: int) -> bool:
        """Verifica se já decorreu `intervalo_dias` (com tolerância de 1h para jitter de cron)."""
        if intervalo_dias <= 0:
            return False
        if not ultimo_str:
            return True
        try:
            ultimo_dt = datetime.fromisoformat(ultimo_str)
        except ValueError:
            return True
        agora = datetime.now().astimezone()
        if ultimo_dt.tzinfo is None:
            ultimo_dt = ultimo_dt.replace(tzinfo=agora.tzinfo)
        limite = timedelta(days=intervalo_dias) - timedelta(hours=1)
        return (agora - ultimo_dt) >= limite

    def deve_enviar_relatorio_periodico(self, intervalo_dias: int) -> bool:
        """Verifica ciclo de relatório no estado global (modo legado sem tabela monitores)."""
        return self._intervalo_atingido(self.obter_estado(CHAVE_ULTIMO_RELATORIO), intervalo_dias)

    def registrar_envio_relatorio_periodico(self, timestamp_iso: str | None = None) -> None:
        """Registra o instante de envio do último relatório no estado global."""
        valor = timestamp_iso or RegistroVoo.agora_iso()
        self.definir_estado(CHAVE_ULTIMO_RELATORIO, valor)

    def obter_telegram_offset(self) -> int:
        """Retorna o último `update_id` já processado pelo bot."""
        raw = self.obter_estado(CHAVE_TELEGRAM_OFFSET)
        try:
            return int(raw) if raw is not None else 0
        except ValueError:
            return 0

    def salvar_telegram_offset(self, update_id: int) -> None:
        """Persiste o maior `update_id` processado para evitar reprocessamento."""
        self.definir_estado(CHAVE_TELEGRAM_OFFSET, str(update_id))

    # ------------------------------------------------------------------
    # Usuários do Bot e Autorização
    # ------------------------------------------------------------------

    @staticmethod
    def _row_para_usuario(row: sqlite3.Row) -> UsuarioBot:
        rascunho_raw = row["rascunho_json"]
        try:
            rascunho = json.loads(rascunho_raw) if rascunho_raw else {}
            if not isinstance(rascunho, dict):
                rascunho = {}
        except json.JSONDecodeError:
            rascunho = {}

        return UsuarioBot(
            chat_id=str(row["chat_id"]),
            nome=str(row["nome"]),
            username=str(row["username"]) if row["username"] is not None else None,
            status=str(row["status"]),  # type: ignore[arg-type]
            is_admin=bool(row["is_admin"]),
            etapa_cadastro=str(row["etapa_cadastro"]) if row["etapa_cadastro"] is not None else None,
            rascunho=rascunho,
            criado_em=str(row["criado_em"]),
            atualizado_em=str(row["atualizado_em"]),
        )

    def obter_usuario(self, chat_id: str) -> UsuarioBot | None:
        """Busca um usuário pelo `chat_id` do Telegram."""
        with self._conectar() as conn:
            row = conn.execute(
                "SELECT * FROM usuarios WHERE chat_id = ?;",
                (str(chat_id),),
            ).fetchone()
        return self._row_para_usuario(row) if row else None

    def listar_usuarios(self) -> list[UsuarioBot]:
        """Lista todos os usuários cadastrados (admin primeiro, depois mais recentes)."""
        with self._conectar() as conn:
            rows = conn.execute(
                "SELECT * FROM usuarios ORDER BY is_admin DESC, atualizado_em DESC;"
            ).fetchall()
        return [self._row_para_usuario(row) for row in rows]

    def criar_ou_atualizar_usuario(
        self,
        chat_id: str,
        nome: str,
        username: str | None = None,
        status: StatusUsuario = "pendente",
        is_admin: bool = False,
    ) -> UsuarioBot:
        """Cria um usuário caso não exista ou atualiza nome/username preservando status."""
        agora = RegistroVoo.agora_iso()
        chat_id_str = str(chat_id)
        existente = self.obter_usuario(chat_id_str)
        if existente is None:
            with self._conectar() as conn:
                conn.execute(
                    """
                    INSERT INTO usuarios (
                        chat_id, nome, username, status, is_admin,
                        etapa_cadastro, rascunho_json, criado_em, atualizado_em
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?);
                    """,
                    (
                        chat_id_str,
                        nome.strip() or "Usuário",
                        username,
                        status,
                        1 if is_admin else 0,
                        agora,
                        agora,
                    ),
                )
        else:
            novo_admin = 1 if (existente.is_admin or is_admin) else 0
            novo_status = "aprovado" if novo_admin else existente.status
            with self._conectar() as conn:
                conn.execute(
                    """
                    UPDATE usuarios
                    SET nome = ?, username = ?, status = ?, is_admin = ?, atualizado_em = ?
                    WHERE chat_id = ?;
                    """,
                    (
                        nome.strip() or existente.nome,
                        username if username is not None else existente.username,
                        novo_status,
                        novo_admin,
                        agora,
                        chat_id_str,
                    ),
                )
        usuario = self.obter_usuario(chat_id_str)
        assert usuario is not None
        return usuario

    def atualizar_status_usuario(self, chat_id: str, status: StatusUsuario) -> bool:
        """Atualiza o status de autorização de um usuário (ex: aprovado/recusado/bloqueado)."""
        agora = RegistroVoo.agora_iso()
        with self._conectar() as conn:
            cursor = conn.execute(
                """
                UPDATE usuarios
                SET status = ?, etapa_cadastro = NULL, rascunho_json = NULL, atualizado_em = ?
                WHERE chat_id = ?;
                """,
                (status, agora, str(chat_id)),
            )
            if status in {"recusado", "bloqueado"}:
                conn.execute(
                    "UPDATE monitores SET ativo = 0 WHERE chat_id = ?;",
                    (str(chat_id),),
                )
        return cursor.rowcount > 0

    def atualizar_etapa_cadastro(
        self,
        chat_id: str,
        etapa: str | None,
        rascunho: dict[str, Any] | None = None,
    ) -> None:
        """Salva a etapa atual e os dados parciais do assistente de cadastro."""
        agora = RegistroVoo.agora_iso()
        rascunho_json = json.dumps(rascunho, ensure_ascii=False) if rascunho is not None else None
        with self._conectar() as conn:
            conn.execute(
                """
                UPDATE usuarios
                SET etapa_cadastro = ?, rascunho_json = ?, atualizado_em = ?
                WHERE chat_id = ?;
                """,
                (etapa, rascunho_json, agora, str(chat_id)),
            )

    def garantir_admin_e_rota_padrao(
        self,
        admin_chat_id: str | None,
        rota_padrao: ConfigRota,
    ) -> None:
        """Garante que o administrador existe aprovado e semeia sua rota padrão do .env uma única vez."""
        if not admin_chat_id:
            return
        self.criar_ou_atualizar_usuario(
            chat_id=admin_chat_id,
            nome="Admin",
            status="aprovado",
            is_admin=True,
        )
        if self.contar_monitores_total() == 0:
            inicio = rota_padrao.data_ida_inicio or rota_padrao.data_ida
            fim = rota_padrao.data_ida_fim or rota_padrao.data_ida
            duracao = rota_padrao.duracao_dias or 0
            if not rota_padrao.modo_varredura and rota_padrao.data_volta:
                duracao = max(
                    0,
                    (
                        datetime.fromisoformat(rota_padrao.data_volta).date()
                        - datetime.fromisoformat(rota_padrao.data_ida).date()
                    ).days,
                )
            ultimo_rel_legado = self.obter_estado(CHAVE_ULTIMO_RELATORIO)
            self.criar_monitor(
                chat_id=admin_chat_id,
                origem=rota_padrao.origem,
                destino=rota_padrao.destino,
                data_ida_inicio=inicio,
                data_ida_fim=fim,
                duracao_dias=duracao,
                intervalo_dias=rota_padrao.intervalo_dias,
                moeda=rota_padrao.moeda,
                pais=rota_padrao.pais,
                idioma=rota_padrao.idioma,
                adultos=rota_padrao.adultos,
                classe=rota_padrao.classe,
                preco_alvo=rota_padrao.preco_alvo,
                ultimo_relatorio_em=ultimo_rel_legado,
            )
            logger.info(
                "Rota padrão %s->%s semeada na tabela 'monitores' para o admin (%s).",
                rota_padrao.origem,
                rota_padrao.destino,
                admin_chat_id,
            )

    # ------------------------------------------------------------------
    # Monitores multiusuário
    # ------------------------------------------------------------------

    @staticmethod
    def _row_para_monitor(row: sqlite3.Row) -> MonitorRota:
        return MonitorRota(
            id=int(row["id"]),
            chat_id=str(row["chat_id"]),
            origem=str(row["origem"]),
            destino=str(row["destino"]),
            data_ida_inicio=str(row["data_ida_inicio"]),
            data_ida_fim=str(row["data_ida_fim"]),
            duracao_dias=int(row["duracao_dias"]),
            intervalo_dias=int(row["intervalo_dias"]),
            moeda=str(row["moeda"]),
            pais=str(row["pais"]),
            idioma=str(row["idioma"]),
            adultos=int(row["adultos"]),
            classe=str(row["classe"]),  # type: ignore[arg-type]
            preco_alvo=float(row["preco_alvo"]),
            ativo=bool(row["ativo"]),
            ultimo_relatorio_em=(
                str(row["ultimo_relatorio_em"]) if row["ultimo_relatorio_em"] is not None else None
            ),
            ultimo_grafico_em=(
                str(row["ultimo_grafico_em"])
                if "ultimo_grafico_em" in row.keys() and row["ultimo_grafico_em"] is not None
                else None
            ),
            margem_aproximacao_pct=(
                float(row["margem_aproximacao_pct"])
                if "margem_aproximacao_pct" in row.keys() and row["margem_aproximacao_pct"] is not None
                else 20.0
            ),
            modo_alerta=(
                str(row["modo_alerta"])
                if "modo_alerta" in row.keys() and row["modo_alerta"] in {"alvo", "diario"}
                else "alvo"
            ),  # type: ignore[arg-type]
            criado_em=str(row["criado_em"]),
        )

    def contar_monitores_total(self) -> int:
        with self._conectar() as conn:
            row = conn.execute("SELECT COUNT(*) AS total FROM monitores;").fetchone()
        return int(row["total"]) if row else 0

    def criar_monitor(
        self,
        *,
        chat_id: str,
        origem: str,
        destino: str,
        data_ida_inicio: str,
        data_ida_fim: str,
        duracao_dias: int,
        intervalo_dias: int = 7,
        moeda: str = "BRL",
        pais: str = "BR",
        idioma: str = "pt-BR",
        adultos: int = 1,
        classe: ClasseCabine = "economy",
        preco_alvo: float,
        ultimo_relatorio_em: str | None = None,
    ) -> int:
        """Cria um novo monitor de rota vinculado a um usuário aprovado."""
        agora = RegistroVoo.agora_iso()
        with self._conectar() as conn:
            cursor = conn.execute(
                """
                INSERT INTO monitores (
                    chat_id, origem, destino, data_ida_inicio, data_ida_fim,
                    duracao_dias, intervalo_dias, moeda, pais, idioma,
                    adultos, classe, preco_alvo, ativo, ultimo_relatorio_em, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?);
                """,
                (
                    str(chat_id),
                    origem.upper(),
                    destino.upper(),
                    data_ida_inicio,
                    data_ida_fim,
                    int(duracao_dias),
                    max(1, int(intervalo_dias)),
                    moeda.upper(),
                    pais.upper(),
                    idioma,
                    max(1, int(adultos)),
                    classe,
                    float(preco_alvo),
                    ultimo_relatorio_em,
                    agora,
                ),
            )
            return int(cursor.lastrowid or 0)

    def listar_monitores_usuario(self, chat_id: str, apenas_ativos: bool = False) -> list[MonitorRota]:
        """Lista os monitores de um usuário específico."""
        if apenas_ativos:
            sql = "SELECT * FROM monitores WHERE chat_id = ? AND ativo = 1 ORDER BY id ASC;"
        else:
            sql = "SELECT * FROM monitores WHERE chat_id = ? ORDER BY ativo DESC, id ASC;"
        with self._conectar() as conn:
            rows = conn.execute(sql, (str(chat_id),)).fetchall()
        return [self._row_para_monitor(row) for row in rows]

    def listar_monitores_ativos(self) -> list[MonitorRota]:
        """Lista todos os monitores ativos de usuários aprovados."""
        sql = """
        SELECT m.*
        FROM monitores m
        INNER JOIN usuarios u ON u.chat_id = m.chat_id
        WHERE m.ativo = 1 AND u.status = 'aprovado'
        ORDER BY m.id ASC;
        """
        with self._conectar() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_para_monitor(row) for row in rows]

    def obter_monitor(self, monitor_id: int) -> MonitorRota | None:
        with self._conectar() as conn:
            row = conn.execute("SELECT * FROM monitores WHERE id = ?;", (monitor_id,)).fetchone()
        return self._row_para_monitor(row) if row else None

    def alternar_monitor_ativo(self, monitor_id: int, chat_id: str, ativo: bool) -> bool:
        """Pausa ou retoma um monitor pertencente ao usuário."""
        with self._conectar() as conn:
            cursor = conn.execute(
                "UPDATE monitores SET ativo = ? WHERE id = ? AND chat_id = ?;",
                (1 if ativo else 0, monitor_id, str(chat_id)),
            )
        return cursor.rowcount > 0

    def remover_monitor(self, monitor_id: int, chat_id: str) -> bool:
        """Remove definitivamente um monitor pertencente ao usuário."""
        with self._conectar() as conn:
            cursor = conn.execute(
                "DELETE FROM monitores WHERE id = ? AND chat_id = ?;",
                (monitor_id, str(chat_id)),
            )
        return cursor.rowcount > 0

    def deve_enviar_relatorio_monitor(self, monitor: MonitorRota, intervalo_dias: int) -> bool:
        """Verifica se o monitor específico atingiu o ciclo de envio do relatório periódico."""
        return self._intervalo_atingido(monitor.ultimo_relatorio_em, intervalo_dias)

    def registrar_envio_relatorio_monitor(
        self, monitor_id: int, timestamp_iso: str | None = None
    ) -> None:
        """Atualiza o timestamp do último relatório periódico enviado para o monitor."""
        valor = timestamp_iso or RegistroVoo.agora_iso()
        with self._conectar() as conn:
            conn.execute(
                "UPDATE monitores SET ultimo_relatorio_em = ? WHERE id = ?;",
                (valor, monitor_id),
            )

    def deve_enviar_grafico_monitor(self, monitor: MonitorRota, intervalo_dias: int = 15) -> bool:
        """Verifica se o monitor atingiu o ciclo de envio do gráfico (ex: a cada 15 dias)."""
        return self._intervalo_atingido(monitor.ultimo_grafico_em, intervalo_dias)

    def registrar_envio_grafico_monitor(
        self, monitor_id: int, timestamp_iso: str | None = None
    ) -> None:
        """Atualiza o timestamp do último gráfico enviado para o monitor."""
        valor = timestamp_iso or RegistroVoo.agora_iso()
        with self._conectar() as conn:
            conn.execute(
                "UPDATE monitores SET ultimo_grafico_em = ? WHERE id = ?;",
                (valor, monitor_id),
            )

    def sincronizar_estado_remoto(
        self,
        usuarios_remotos: list[dict[str, Any]],
        monitores_remotos: list[dict[str, Any]],
    ) -> int:
        """Sincroniza usuários e monitores vindos da Hostinger preservando timestamps de relatório e gráfico."""
        agora = RegistroVoo.agora_iso()
        with self._conectar() as conn:
            antigos = conn.execute(
                """
                SELECT id, chat_id, origem, destino, data_ida_inicio, data_ida_fim,
                       duracao_dias, ultimo_relatorio_em, ultimo_grafico_em
                FROM monitores;
                """
            ).fetchall()
            mapa_por_id: dict[int, tuple[str | None, str | None]] = {}
            mapa_por_rota: dict[tuple[str, str, str], tuple[str | None, str | None]] = {}
            for r in antigos:
                par = (
                    str(r["ultimo_relatorio_em"]) if r["ultimo_relatorio_em"] else None,
                    str(r["ultimo_grafico_em"]) if r["ultimo_grafico_em"] else None,
                )
                mapa_por_id[int(r["id"])] = par
                # Fallback por (chat_id, origem, destino) para preservar histórico mesmo após editar datas/preço
                chave_base = (str(r["chat_id"]), str(r["origem"]), str(r["destino"]))
                if chave_base not in mapa_por_rota or par[0] is not None:
                    mapa_por_rota[chave_base] = par

            for u in usuarios_remotos:
                chat_id = str(u.get("chat_id") or "").strip()
                if not chat_id:
                    continue
                conn.execute(
                    """
                    INSERT INTO usuarios (
                        chat_id, nome, username, status, is_admin,
                        etapa_cadastro, rascunho_json, max_rotas, criado_em, atualizado_em
                    ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        nome = excluded.nome,
                        username = excluded.username,
                        status = excluded.status,
                        is_admin = excluded.is_admin,
                        max_rotas = excluded.max_rotas,
                        atualizado_em = excluded.atualizado_em;
                    """,
                    (
                        chat_id,
                        str(u.get("nome") or "Usuário"),
                        u.get("username"),
                        str(u.get("status") or "pendente"),
                        1 if u.get("is_admin") else 0,
                        max(1, int(u.get("max_rotas") or 2)),
                        str(u.get("criado_em") or agora),
                        agora,
                    ),
                )

            conn.execute("DELETE FROM monitores;")
            inseridos = 0
            for m in monitores_remotos:
                chat_id = str(m.get("chat_id") or "").strip()
                origem = str(m.get("origem") or "").upper()
                destino = str(m.get("destino") or "").upper()
                inicio = str(m.get("data_ida_inicio") or "")
                fim = str(m.get("data_ida_fim") or "")
                duracao = int(m.get("duracao_dias") or 0)
                if not (chat_id and origem and destino and inicio and fim):
                    continue
                remote_id = m.get("id")
                chave_base = (chat_id, origem, destino)
                if remote_id is not None and int(remote_id) in mapa_por_id:
                    ultimo_rel, ultimo_graf = mapa_por_id[int(remote_id)]
                else:
                    ultimo_rel, ultimo_graf = mapa_por_rota.get(chave_base, (None, None))

                margem_pct = max(0.0, float(m.get("margem_aproximacao_pct", 20.0)))
                modo_alerta = str(m.get("modo_alerta") or "alvo").strip().lower()
                if modo_alerta not in {"alvo", "diario"}:
                    modo_alerta = "alvo"

                if remote_id is not None:
                    conn.execute(
                        """
                        INSERT INTO monitores (
                            id, chat_id, origem, destino, data_ida_inicio, data_ida_fim,
                            duracao_dias, intervalo_dias, moeda, pais, idioma,
                            adultos, classe, preco_alvo, margem_aproximacao_pct, modo_alerta,
                            ativo, ultimo_relatorio_em, ultimo_grafico_em, criado_em
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?);
                        """,
                        (
                            int(remote_id),
                            chat_id,
                            origem,
                            destino,
                            inicio,
                            fim,
                            duracao,
                            max(1, int(m.get("intervalo_dias") or 7)),
                            str(m.get("moeda") or "BRL").upper(),
                            str(m.get("pais") or "BR").upper(),
                            str(m.get("idioma") or "pt-BR"),
                            max(1, int(m.get("adultos") or 1)),
                            str(m.get("classe") or "economy"),
                            float(m.get("preco_alvo") or 3500.0),
                            margem_pct,
                            modo_alerta,
                            ultimo_rel,
                            ultimo_graf,
                            str(m.get("criado_em") or agora),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO monitores (
                            chat_id, origem, destino, data_ida_inicio, data_ida_fim,
                            duracao_dias, intervalo_dias, moeda, pais, idioma,
                            adultos, classe, preco_alvo, margem_aproximacao_pct, modo_alerta,
                            ativo, ultimo_relatorio_em, ultimo_grafico_em, criado_em
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?);
                        """,
                        (
                            chat_id,
                            origem,
                            destino,
                            inicio,
                            fim,
                            duracao,
                            max(1, int(m.get("intervalo_dias") or 7)),
                            str(m.get("moeda") or "BRL").upper(),
                            str(m.get("pais") or "BR").upper(),
                            str(m.get("idioma") or "pt-BR"),
                            max(1, int(m.get("adultos") or 1)),
                            str(m.get("classe") or "economy"),
                            float(m.get("preco_alvo") or 3500.0),
                            margem_pct,
                            modo_alerta,
                            ultimo_rel,
                            ultimo_graf,
                            str(m.get("criado_em") or agora),
                        ),
                    )
                inseridos += 1

        logger.info("Sincronizados %d monitor(es) ativo(s) a partir da Hostinger.", inseridos)
        return inseridos
