<?php
declare(strict_types=1);

/**
 * Endpoint HTTP protegido por Bearer Token para o GitHub Actions sincronizar
 * os monitores ativos cadastrados no bot da Hostinger.
 */

header('Content-Type: application/json; charset=utf-8');

$configFile = __DIR__ . '/config.php';
if (!is_file($configFile)) {
    http_response_code(500);
    echo json_encode(['ok' => false, 'error' => 'config.php não encontrado.']);
    exit;
}

$config = require $configFile;
require_once __DIR__ . '/db.php';

// Lê header Authorization (compatível com Apache/LiteSpeed da Hostinger)
$authHeader = $_SERVER['HTTP_AUTHORIZATION']
    ?? $_SERVER['REDIRECT_HTTP_AUTHORIZATION']
    ?? '';
if ($authHeader === '' && function_exists('getallheaders')) {
    $headers = getallheaders();
    foreach ($headers as $k => $v) {
        if (strtolower((string)$k) === 'authorization') {
            $authHeader = (string)$v;
            break;
        }
    }
}

$expectedToken = (string)($config['api_secret'] ?? '');
$providedToken = '';
if (preg_match('/^Bearer\s+(.+)$/i', trim($authHeader), $m)) {
    $providedToken = trim($m[1]);
} elseif (isset($_SERVER['HTTP_X_API_KEY'])) {
    $providedToken = trim((string)$_SERVER['HTTP_X_API_KEY']);
}

if ($expectedToken === '' || $providedToken === '' || !hash_equals($expectedToken, $providedToken)) {
    http_response_code(401);
    echo json_encode(['ok' => false, 'error' => 'Não autorizado.']);
    exit;
}

$db = new BotStateDB((string)$config['db_file']);
$db->garantirAdminERotaPadrao(
    (string)($config['admin_chat_id'] ?? ''),
    $config['rota_padrao_admin'] ?? null
);

$action = (string)($_GET['action'] ?? 'monitores');

if ($action === 'health') {
    $usuarios = $db->listarUsuarios();
    $monitores = $db->listarMonitoresAtivos();
    echo json_encode([
        'ok' => true,
        'version' => '2.3.0',
        'usuarios' => count($usuarios),
        'monitores_ativos' => count($monitores),
        'timestamp' => BotStateDB::agoraIso(),
    ], JSON_UNESCAPED_UNICODE);
    exit;
}

if ($action === 'monitores') {
    echo json_encode([
        'ok' => true,
        'monitores' => $db->listarMonitoresAtivos(),
        'usuarios' => $db->listarUsuarios(),
        'timestamp' => BotStateDB::agoraIso(),
    ], JSON_UNESCAPED_UNICODE);
    exit;
}

http_response_code(400);
echo json_encode(['ok' => false, 'error' => 'Ação inválida. Use action=health ou action=monitores.']);
