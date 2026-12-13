<?php
declare(strict_types=1);

/**
 * Camada SQLite (PDO) do Radar de Passagens na Hostinger.
 * Gerencia usuários, cotas de rotas, autorizações do administrador e rotas monitoradas.
 */

final class BotStateDB
{
    private PDO $pdo;

    public function __construct(string $dbFile)
    {
        $dir = dirname($dbFile);
        if (!is_dir($dir)) {
            mkdir($dir, 0755, true);
        }
        $this->pdo = new PDO('sqlite:' . $dbFile, null, null, [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        ]);
        $this->pdo->exec('PRAGMA busy_timeout = 10000;');
        $this->pdo->exec('PRAGMA foreign_keys = ON;');
        $this->inicializarTabelas();
    }

    public static function agoraIso(): string
    {
        return (new DateTimeImmutable('now'))->format(DateTimeInterface::ATOM);
    }

    private function inicializarTabelas(): void
    {
        $this->pdo->exec(
            'CREATE TABLE IF NOT EXISTS usuarios (
                chat_id TEXT PRIMARY KEY,
                nome TEXT NOT NULL,
                username TEXT,
                status TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                etapa_cadastro TEXT,
                rascunho_json TEXT,
                max_rotas INTEGER NOT NULL DEFAULT 2,
                pedido_mais_rotas_pendente INTEGER NOT NULL DEFAULT 0,
                ultimo_relatorio_manual_em TEXT,
                ultimo_grafico_manual_em TEXT,
                criado_em TEXT NOT NULL,
                atualizado_em TEXT NOT NULL
            );'
        );

        // Migração segura caso bot_state.sqlite já exista na Hostinger
        $colunas = $this->pdo->query('PRAGMA table_info(usuarios)')->fetchAll();
        $nomesColunas = array_column($colunas, 'name');
        $migracoesUsuarios = [
            'max_rotas' => 'ALTER TABLE usuarios ADD COLUMN max_rotas INTEGER NOT NULL DEFAULT 2;',
            'pedido_mais_rotas_pendente' => 'ALTER TABLE usuarios ADD COLUMN pedido_mais_rotas_pendente INTEGER NOT NULL DEFAULT 0;',
            'ultimo_relatorio_manual_em' => 'ALTER TABLE usuarios ADD COLUMN ultimo_relatorio_manual_em TEXT;',
            'ultimo_grafico_manual_em' => 'ALTER TABLE usuarios ADD COLUMN ultimo_grafico_manual_em TEXT;',
        ];
        foreach ($migracoesUsuarios as $col => $sql) {
            if (!in_array($col, $nomesColunas, true)) {
                $this->pdo->exec($sql);
            }
        }

        $this->pdo->exec(
            'CREATE TABLE IF NOT EXISTS monitores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                origem TEXT NOT NULL,
                destino TEXT NOT NULL,
                data_ida_inicio TEXT NOT NULL,
                data_ida_fim TEXT NOT NULL,
                duracao_dias INTEGER NOT NULL DEFAULT 0,
                intervalo_dias INTEGER NOT NULL DEFAULT 7,
                moeda TEXT NOT NULL DEFAULT "BRL",
                pais TEXT NOT NULL DEFAULT "BR",
                idioma TEXT NOT NULL DEFAULT "pt-BR",
                adultos INTEGER NOT NULL DEFAULT 1,
                classe TEXT NOT NULL DEFAULT "economy",
                preco_alvo REAL NOT NULL,
                margem_aproximacao_pct REAL NOT NULL DEFAULT 20.0,
                modo_alerta TEXT NOT NULL DEFAULT "alvo",
                ativo INTEGER NOT NULL DEFAULT 1,
                criado_em TEXT NOT NULL,
                FOREIGN KEY (chat_id) REFERENCES usuarios(chat_id)
            );'
        );

        // Migração segura para tabela monitores já existente na Hostinger
        $colsMon = $this->pdo->query('PRAGMA table_info(monitores)')->fetchAll();
        $nomesColsMon = array_column($colsMon, 'name');
        $migracoesMonitores = [
            'margem_aproximacao_pct' => 'ALTER TABLE monitores ADD COLUMN margem_aproximacao_pct REAL NOT NULL DEFAULT 20.0;',
            'modo_alerta' => 'ALTER TABLE monitores ADD COLUMN modo_alerta TEXT NOT NULL DEFAULT "alvo";',
        ];
        foreach ($migracoesMonitores as $col => $sql) {
            if (!in_array($col, $nomesColsMon, true)) {
                $this->pdo->exec($sql);
            }
        }

        $this->pdo->exec(
            'CREATE INDEX IF NOT EXISTS idx_monitores_chat_ativo ON monitores (chat_id, ativo);'
        );
    }

    public function garantirAdminERotaPadrao(string $adminChatId, ?array $rotaPadrao): void
    {
        if ($adminChatId === '') {
            return;
        }
        $this->criarOuAtualizarUsuario($adminChatId, 'Admin', null, 'aprovado', true);

        $total = (int)$this->pdo->query('SELECT COUNT(*) FROM monitores')->fetchColumn();
        if ($total === 0 && is_array($rotaPadrao)) {
            $this->criarMonitor([
                'chat_id' => $adminChatId,
                'origem' => $rotaPadrao['origem'] ?? 'GIG',
                'destino' => $rotaPadrao['destino'] ?? 'OPO',
                'data_ida_inicio' => $rotaPadrao['data_ida_inicio'] ?? '2027-08-01',
                'data_ida_fim' => $rotaPadrao['data_ida_fim'] ?? '2027-10-31',
                'duracao_dias' => (int)($rotaPadrao['duracao_dias'] ?? 15),
                'intervalo_dias' => (int)($rotaPadrao['intervalo_dias'] ?? 7),
                'moeda' => $rotaPadrao['moeda'] ?? 'BRL',
                'pais' => $rotaPadrao['pais'] ?? 'BR',
                'idioma' => $rotaPadrao['idioma'] ?? 'pt-BR',
                'adultos' => (int)($rotaPadrao['adultos'] ?? 1),
                'classe' => $rotaPadrao['classe'] ?? 'economy',
                'preco_alvo' => (float)($rotaPadrao['preco_alvo'] ?? 3500.0),
            ]);
        }
    }

    public function obterUsuario(string $chatId): ?array
    {
        $stmt = $this->pdo->prepare('SELECT * FROM usuarios WHERE chat_id = :id');
        $stmt->execute([':id' => $chatId]);
        $row = $stmt->fetch();
        if (!$row) {
            return null;
        }
        $row['is_admin'] = (bool)$row['is_admin'];
        $row['max_rotas'] = max(1, (int)($row['max_rotas'] ?? 2));
        $row['pedido_mais_rotas_pendente'] = (bool)($row['pedido_mais_rotas_pendente'] ?? 0);
        $rascunho = $row['rascunho_json'] ? json_decode((string)$row['rascunho_json'], true) : [];
        $row['rascunho'] = is_array($rascunho) ? $rascunho : [];
        return $row;
    }

    public function listarUsuarios(): array
    {
        $rows = $this->pdo->query(
            'SELECT * FROM usuarios ORDER BY is_admin DESC, atualizado_em DESC'
        )->fetchAll();
        foreach ($rows as &$row) {
            $row['is_admin'] = (bool)$row['is_admin'];
            $row['max_rotas'] = max(1, (int)($row['max_rotas'] ?? 2));
            $row['pedido_mais_rotas_pendente'] = (bool)($row['pedido_mais_rotas_pendente'] ?? 0);
        }
        return $rows;
    }

    public function criarOuAtualizarUsuario(
        string $chatId,
        string $nome,
        ?string $username,
        string $status = 'pendente',
        bool $isAdmin = false,
        int $maxRotasPadrao = 2
    ): array {
        $agora = self::agoraIso();
        $existente = $this->obterUsuario($chatId);
        $nomeLimpo = trim($nome) !== '' ? trim($nome) : 'Usuário';

        if ($existente === null) {
            $stmt = $this->pdo->prepare(
                'INSERT INTO usuarios (
                    chat_id, nome, username, status, is_admin, etapa_cadastro, rascunho_json,
                    max_rotas, pedido_mais_rotas_pendente, criado_em, atualizado_em
                 ) VALUES (
                    :id, :nome, :user, :status, :admin, NULL, NULL,
                    :max_rotas, 0, :agora, :agora
                 )'
            );
            $stmt->execute([
                ':id' => $chatId,
                ':nome' => $nomeLimpo,
                ':user' => $username,
                ':status' => $status,
                ':admin' => $isAdmin ? 1 : 0,
                ':max_rotas' => max(1, $maxRotasPadrao),
                ':agora' => $agora,
            ]);
        } else {
            $novoAdmin = ($existente['is_admin'] || $isAdmin) ? 1 : 0;
            $novoStatus = $novoAdmin ? 'aprovado' : $existente['status'];
            $stmt = $this->pdo->prepare(
                'UPDATE usuarios
                 SET nome = :nome, username = :user, status = :status, is_admin = :admin, atualizado_em = :agora
                 WHERE chat_id = :id'
            );
            $stmt->execute([
                ':nome' => $nomeLimpo,
                ':user' => $username ?? $existente['username'],
                ':status' => $novoStatus,
                ':admin' => $novoAdmin,
                ':agora' => $agora,
                ':id' => $chatId,
            ]);
        }

        return $this->obterUsuario($chatId) ?? [];
    }

    public function atualizarStatusUsuario(string $chatId, string $status): bool
    {
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios
             SET status = :status, etapa_cadastro = NULL, rascunho_json = NULL,
                 pedido_mais_rotas_pendente = 0, atualizado_em = :agora
             WHERE chat_id = :id'
        );
        $stmt->execute([
            ':status' => $status,
            ':agora' => self::agoraIso(),
            ':id' => $chatId,
        ]);
        if (in_array($status, ['recusado', 'bloqueado'], true)) {
            $des = $this->pdo->prepare('UPDATE monitores SET ativo = 0 WHERE chat_id = :id');
            $des->execute([':id' => $chatId]);
        }
        return $stmt->rowCount() > 0;
    }

    public function marcarPedidoMaisRotas(string $chatId, bool $pendente): void
    {
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios SET pedido_mais_rotas_pendente = :p, atualizado_em = :agora WHERE chat_id = :id'
        );
        $stmt->execute([
            ':p' => $pendente ? 1 : 0,
            ':agora' => self::agoraIso(),
            ':id' => $chatId,
        ]);
    }

    public function incrementarMaxRotas(string $chatId, int $acrescimo = 2): int
    {
        $usuario = $this->obterUsuario($chatId);
        $atual = $usuario ? $usuario['max_rotas'] : 2;
        $novo = $atual + max(1, $acrescimo);
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios
             SET max_rotas = :novo, pedido_mais_rotas_pendente = 0, atualizado_em = :agora
             WHERE chat_id = :id'
        );
        $stmt->execute([
            ':novo' => $novo,
            ':agora' => self::agoraIso(),
            ':id' => $chatId,
        ]);
        return $novo;
    }

    public function atualizarEtapaCadastro(string $chatId, ?string $etapa, ?array $rascunho = null): void
    {
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios
             SET etapa_cadastro = :etapa, rascunho_json = :rascunho, atualizado_em = :agora
             WHERE chat_id = :id'
        );
        $stmt->execute([
            ':etapa' => $etapa,
            ':rascunho' => $rascunho !== null ? json_encode($rascunho, JSON_UNESCAPED_UNICODE) : null,
            ':agora' => self::agoraIso(),
            ':id' => $chatId,
        ]);
    }

    public function criarMonitor(array $dados): int
    {
        $modo = strtolower((string)($dados['modo_alerta'] ?? 'alvo'));
        if (!in_array($modo, ['alvo', 'diario'], true)) {
            $modo = 'alvo';
        }
        $margem = max(0.0, min(100.0, (float)($dados['margem_aproximacao_pct'] ?? 20.0)));

        $stmt = $this->pdo->prepare(
            'INSERT INTO monitores (
                chat_id, origem, destino, data_ida_inicio, data_ida_fim,
                duracao_dias, intervalo_dias, moeda, pais, idioma,
                adultos, classe, preco_alvo, margem_aproximacao_pct, modo_alerta, ativo, criado_em
             ) VALUES (
                :chat_id, :origem, :destino, :inicio, :fim,
                :duracao, :intervalo, :moeda, :pais, :idioma,
                :adultos, :classe, :preco, :margem, :modo, 1, :agora
             )'
        );
        $stmt->execute([
            ':chat_id' => (string)$dados['chat_id'],
            ':origem' => strtoupper((string)$dados['origem']),
            ':destino' => strtoupper((string)$dados['destino']),
            ':inicio' => (string)$dados['data_ida_inicio'],
            ':fim' => (string)$dados['data_ida_fim'],
            ':duracao' => (int)$dados['duracao_dias'],
            ':intervalo' => max(1, (int)($dados['intervalo_dias'] ?? 7)),
            ':moeda' => strtoupper((string)($dados['moeda'] ?? 'BRL')),
            ':pais' => strtoupper((string)($dados['pais'] ?? 'BR')),
            ':idioma' => (string)($dados['idioma'] ?? 'pt-BR'),
            ':adultos' => max(1, (int)($dados['adultos'] ?? 1)),
            ':classe' => (string)($dados['classe'] ?? 'economy'),
            ':preco' => (float)$dados['preco_alvo'],
            ':margem' => $margem,
            ':modo' => $modo,
            ':agora' => self::agoraIso(),
        ]);
        return (int)$this->pdo->lastInsertId();
    }

    private static function normalizarRowMonitor(array $r): array
    {
        $r['id'] = (int)$r['id'];
        $r['duracao_dias'] = (int)$r['duracao_dias'];
        $r['intervalo_dias'] = (int)$r['intervalo_dias'];
        $r['adultos'] = (int)$r['adultos'];
        $r['preco_alvo'] = (float)$r['preco_alvo'];
        $r['margem_aproximacao_pct'] = isset($r['margem_aproximacao_pct'])
            ? (float)$r['margem_aproximacao_pct']
            : 20.0;
        $r['modo_alerta'] = in_array((string)($r['modo_alerta'] ?? 'alvo'), ['alvo', 'diario'], true)
            ? (string)$r['modo_alerta']
            : 'alvo';
        $r['ativo'] = (bool)$r['ativo'];
        return $r;
    }

    public function obterMonitorDoUsuario(int $monitorId, string $chatId): ?array
    {
        $stmt = $this->pdo->prepare('SELECT * FROM monitores WHERE id = :mid AND chat_id = :cid');
        $stmt->execute([':mid' => $monitorId, ':cid' => $chatId]);
        $r = $stmt->fetch();
        return $r ? self::normalizarRowMonitor($r) : null;
    }

    public function atualizarMonitor(int $monitorId, string $chatId, array $campos): bool
    {
        $permitidos = [
            'data_ida_inicio',
            'data_ida_fim',
            'duracao_dias',
            'preco_alvo',
            'moeda',
            'pais',
            'idioma',
            'margem_aproximacao_pct',
            'modo_alerta',
        ];
        $sets = [];
        $params = [':mid' => $monitorId, ':cid' => $chatId];
        foreach ($campos as $k => $v) {
            if (in_array($k, $permitidos, true)) {
                $sets[] = "{$k} = :{$k}";
                $params[":{$k}"] = $v;
            }
        }
        if (count($sets) === 0) {
            return false;
        }
        $sql = 'UPDATE monitores SET ' . implode(', ', $sets) . ' WHERE id = :mid AND chat_id = :cid';
        $stmt = $this->pdo->prepare($sql);
        $stmt->execute($params);
        return $stmt->rowCount() > 0;
    }

    public function listarMonitoresUsuario(string $chatId, bool $apenasAtivos = false): array
    {
        $sql = $apenasAtivos
            ? 'SELECT * FROM monitores WHERE chat_id = :id AND ativo = 1 ORDER BY id ASC'
            : 'SELECT * FROM monitores WHERE chat_id = :id ORDER BY ativo DESC, id ASC';
        $stmt = $this->pdo->prepare($sql);
        $stmt->execute([':id' => $chatId]);
        $rows = $stmt->fetchAll();
        return array_map([self::class, 'normalizarRowMonitor'], $rows);
    }

    public function listarMonitoresAtivos(): array
    {
        $rows = $this->pdo->query(
            'SELECT m.*, u.nome AS usuario_nome, u.username AS usuario_username
             FROM monitores m
             INNER JOIN usuarios u ON u.chat_id = m.chat_id
             WHERE m.ativo = 1 AND u.status = "aprovado"
             ORDER BY m.id ASC'
        )->fetchAll();
        return array_map([self::class, 'normalizarRowMonitor'], $rows);
    }

    public function alternarMonitorAtivo(int $monitorId, string $chatId, bool $ativo): bool
    {
        $stmt = $this->pdo->prepare(
            'UPDATE monitores SET ativo = :ativo WHERE id = :mid AND chat_id = :cid'
        );
        $stmt->execute([
            ':ativo' => $ativo ? 1 : 0,
            ':mid' => $monitorId,
            ':cid' => $chatId,
        ]);
        return $stmt->rowCount() > 0;
    }

    public function removerMonitor(int $monitorId, string $chatId): bool
    {
        $stmt = $this->pdo->prepare('DELETE FROM monitores WHERE id = :mid AND chat_id = :cid');
        $stmt->execute([':mid' => $monitorId, ':cid' => $chatId]);
        return $stmt->rowCount() > 0;
    }

    private function verificarCooldownCampo(string $chatId, string $campo, int $cooldownMinutos): array
    {
        if ($cooldownMinutos <= 0) {
            return [true, 0];
        }
        $usuario = $this->obterUsuario($chatId);
        if ($usuario === null || empty($usuario[$campo])) {
            return [true, 0];
        }
        try {
            $ultimo = new DateTimeImmutable((string)$usuario[$campo]);
            $agora = new DateTimeImmutable('now');
            $segundosPassados = $agora->getTimestamp() - $ultimo->getTimestamp();
            $cooldownSegundos = $cooldownMinutos * 60;
            if ($segundosPassados >= $cooldownSegundos) {
                return [true, 0];
            }
            $restantes = (int)ceil(($cooldownSegundos - $segundosPassados) / 60);
            return [false, max(1, $restantes)];
        } catch (Throwable) {
            return [true, 0];
        }
    }

    public function podePedirRelatorioManual(string $chatId, int $cooldownMinutos = 15): array
    {
        return $this->verificarCooldownCampo($chatId, 'ultimo_relatorio_manual_em', $cooldownMinutos);
    }

    public function registrarPedidoRelatorioManual(string $chatId): void
    {
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios SET ultimo_relatorio_manual_em = :agora, atualizado_em = :agora WHERE chat_id = :id'
        );
        $stmt->execute([':agora' => self::agoraIso(), ':id' => $chatId]);
    }

    public function podePedirGraficoManual(string $chatId, int $cooldownMinutos = 15): array
    {
        return $this->verificarCooldownCampo($chatId, 'ultimo_grafico_manual_em', $cooldownMinutos);
    }

    public function registrarPedidoGraficoManual(string $chatId): void
    {
        $stmt = $this->pdo->prepare(
            'UPDATE usuarios SET ultimo_grafico_manual_em = :agora, atualizado_em = :agora WHERE chat_id = :id'
        );
        $stmt->execute([':agora' => self::agoraIso(), ':id' => $chatId]);
    }
}
