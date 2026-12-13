<?php
declare(strict_types=1);

/**
 * Webhook HTTPS do Telegram Bot para Hostinger Premium Web Hosting.
 * Recursos:
 *  - Aprovação de acesso e gestão de usuários (com revogação) pelo administrador
 *  - Cota de rotas por usuário (padrão 2) + pedido de +2 rotas extras ao administrador
 *  - Busca inteligente de aeroportos por sigla IATA ou nome de cidade (desambiguação por estado/país e múltiplos aeroportos)
 *  - Edição de rotas existentes (preço, período e duração) preservando histórico
 *  - Relatório inicial automático, relatório sob demanda (/relatorio) e gráfico sob demanda (/grafico)
 */

const APP_VERSION = '2.3.0';

$configFile = __DIR__ . '/config.php';
if (!is_file($configFile)) {
    http_response_code(500);
    exit('config.php ausente');
}

$config = require $configFile;
require_once __DIR__ . '/db.php';

// 1. Validação do cabeçalho secreto oficial do Telegram Webhook
$expectedSecret = (string)($config['telegram_webhook_secret'] ?? '');
$receivedSecret = (string)($_SERVER['HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN'] ?? '');
if ($expectedSecret !== '' && !hash_equals($expectedSecret, $receivedSecret)) {
    http_response_code(403);
    exit('Forbidden');
}

if (($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'POST') {
    header('Content-Type: application/json; charset=utf-8');
    echo json_encode(['ok' => true, 'service' => 'radar-passagens-webhook', 'version' => APP_VERSION]);
    exit;
}

$rawBody = file_get_contents('php://input');
$update = $rawBody ? json_decode($rawBody, true) : null;
if (!is_array($update)) {
    http_response_code(200);
    echo 'OK';
    exit;
}

// ============================================================================
// Helpers HTTP Telegram & GitHub Actions Dispatch
// ============================================================================

function tgApi(string $token, string $method, array $payload): array
{
    $url = "https://api.telegram.org/bot{$token}/{$method}";
    $ch = curl_init($url);
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_HTTPHEADER => ['Content-Type: application/json'],
        CURLOPT_POSTFIELDS => json_encode($payload, JSON_UNESCAPED_UNICODE),
        CURLOPT_TIMEOUT => 12,
    ]);
    $response = curl_exec($ch);
    curl_close($ch);
    $decoded = is_string($response) ? json_decode($response, true) : null;
    return is_array($decoded) ? $decoded : ['ok' => false];
}

function tgSend(string $token, string $chatId, string $html, ?array $replyMarkup = null): void
{
    $payload = [
        'chat_id' => $chatId,
        'text' => mb_substr($html, 0, 4000, 'UTF-8'),
        'parse_mode' => 'HTML',
        'disable_web_page_preview' => true,
    ];
    if ($replyMarkup !== null) {
        $payload['reply_markup'] = $replyMarkup;
    }
    tgApi($token, 'sendMessage', $payload);
}

function tgEdit(string $token, string $chatId, int $messageId, string $html, ?array $replyMarkup = null): void
{
    $payload = [
        'chat_id' => $chatId,
        'message_id' => $messageId,
        'text' => mb_substr($html, 0, 4000, 'UTF-8'),
        'parse_mode' => 'HTML',
        'disable_web_page_preview' => true,
    ];
    if ($replyMarkup !== null) {
        $payload['reply_markup'] = $replyMarkup;
    }
    tgApi($token, 'editMessageText', $payload);
}

function tgAnswerCallback(string $token, string $callbackId, string $text = ''): void
{
    $payload = ['callback_query_id' => $callbackId];
    if ($text !== '') {
        $payload['text'] = mb_substr($text, 0, 180, 'UTF-8');
    }
    tgApi($token, 'answerCallbackQuery', $payload);
}

function h(string $text): string
{
    return htmlspecialchars($text, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function dispararWorkflowGitHub(array $config, array $inputs): array
{
    $repo = trim((string)($config['github_repo'] ?? ''));
    $workflow = trim((string)($config['github_workflow'] ?? 'monitor.yml'));
    $ghToken = trim((string)($config['github_dispatch_token'] ?? ''));

    if ($repo === '' || $ghToken === '') {
        return [false, 'Integração GitHub não configurada no servidor.'];
    }

    $url = "https://api.github.com/repos/{$repo}/actions/workflows/{$workflow}/dispatches";
    $payload = [
        'ref' => 'main',
        'inputs' => $inputs,
    ];

    $ch = curl_init($url);
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_HTTPHEADER => [
            'Accept: application/vnd.github+json',
            'Authorization: Bearer ' . $ghToken,
            'User-Agent: radar-passagens-bot',
            'X-GitHub-Api-Version: 2022-11-28',
            'Content-Type: application/json',
        ],
        CURLOPT_POSTFIELDS => json_encode($payload, JSON_UNESCAPED_UNICODE),
        CURLOPT_TIMEOUT => 15,
    ]);
    $body = curl_exec($ch);
    $httpCode = (int)curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);

    if ($httpCode === 204 || ($httpCode >= 200 && $httpCode < 300)) {
        return [true, ''];
    }
    $detalhe = is_string($body) ? mb_substr($body, 0, 120, 'UTF-8') : '';
    return [false, "HTTP {$httpCode} {$detalhe}"];
}

function dispararRelatorioGitHub(array $config, string $chatId, ?int $monitorId = null): array
{
    $inputs = [
        'dry_run' => 'false',
        'enviar_relatorio' => 'true',
        'chat_id' => $chatId,
    ];
    if ($monitorId !== null && $monitorId > 0) {
        $inputs['monitor_id'] = (string)$monitorId;
    }
    return dispararWorkflowGitHub($config, $inputs);
}

function dispararGraficoGitHub(array $config, string $chatId): array
{
    return dispararWorkflowGitHub($config, [
        'dry_run' => 'false',
        'enviar_relatorio' => 'false',
        'enviar_grafico' => 'true',
        'apenas_grafico' => 'true',
        'chat_id' => $chatId,
    ]);
}

// ============================================================================
// Base de Aeroportos e Parsers amigáveis em Português
// ============================================================================

function normalizarTexto(string $texto): string
{
    $mapa = [
        'á'=>'a','à'=>'a','ã'=>'a','â'=>'a','ä'=>'a',
        'é'=>'e','è'=>'e','ê'=>'e','ë'=>'e',
        'í'=>'i','ì'=>'i','î'=>'i','ï'=>'i',
        'ó'=>'o','ò'=>'o','õ'=>'o','ô'=>'o','ö'=>'o',
        'ú'=>'u','ù'=>'u','û'=>'u','ü'=>'u',
        'ç'=>'c','ñ'=>'n',
    ];
    return strtr(mb_strtolower(trim($texto), 'UTF-8'), $mapa);
}

function carregarAeroportos(): array
{
    static $cache = null;
    if ($cache !== null) {
        return $cache;
    }
    $arquivo = __DIR__ . '/airports.json';
    if (!is_file($arquivo)) {
        $cache = [];
        return $cache;
    }
    $decoded = json_decode((string)file_get_contents($arquivo), true);
    $cache = is_array($decoded) ? $decoded : [];
    return $cache;
}

function buscarAeroportoPorIata(string $iata): ?array
{
    $cod = strtoupper(trim($iata));
    foreach (carregarAeroportos() as $ap) {
        if (strtoupper((string)$ap['iata']) === $cod) {
            return $ap;
        }
    }
    return null;
}

/**
 * Busca aeroportos por código IATA, nome de cidade, "Cidade, País", país ou apelido.
 * Prioriza correspondência exata e grandes hubs (rank=1).
 */
function buscarAeroportosPorConsulta(string $consulta): array
{
    $norm = normalizarTexto($consulta);
    if ($norm === '') {
        return [];
    }
    $todos = carregarAeroportos();

    // 1. Código IATA exato de 3 letras
    if (preg_match('/^[a-z]{3}$/', $norm)) {
        $iataUpper = strtoupper($norm);
        foreach ($todos as $ap) {
            if (strtoupper((string)$ap['iata']) === $iataUpper) {
                return [$ap];
            }
        }
        // Permite qualquer IATA de 3 letras mesmo fora da base local
        return [[
            'iata' => $iataUpper,
            'name' => "Aeroporto {$iataUpper}",
            'city' => $iataUpper,
            'state' => '',
            'country' => '',
            'rank' => 1,
            'aliases' => [],
        ]];
    }

    // 2. Formato "Cidade, País/Estado" (ex: "Santiago, Chile" ou "Porto, Portugal")
    if (str_contains($consulta, ',')) {
        $partes = array_map('trim', explode(',', $consulta, 2));
        if ($partes[0] !== '' && ($partes[1] ?? '') !== '') {
            $baseMatches = buscarAeroportosPorConsulta($partes[0]);
            $filtroNorm = normalizarTexto($partes[1]);
            $filtrados = array_values(array_filter($baseMatches, static function ($ap) use ($filtroNorm) {
                $paisN = normalizarTexto((string)($ap['country'] ?? ''));
                $estN = normalizarTexto((string)($ap['state'] ?? ''));
                return ($paisN !== '' && ($paisN === $filtroNorm || str_contains($paisN, $filtroNorm)))
                    || ($estN !== '' && ($estN === $filtroNorm || str_contains($estN, $filtroNorm)));
            }));
            if (count($filtrados) > 0) {
                return $filtrados;
            }
        }
    }

    $exatos = [];
    $porPais = [];
    $parciais = [];

    foreach ($todos as $ap) {
        $cidadeNorm = normalizarTexto((string)($ap['city'] ?? ''));
        $paisNorm = normalizarTexto((string)($ap['country'] ?? ''));
        $nomeNorm = normalizarTexto((string)($ap['name'] ?? ''));
        $aliasesNorm = array_map(static fn($a) => normalizarTexto((string)$a), $ap['aliases'] ?? []);

        $ehExato = ($cidadeNorm === $norm) || in_array($norm, $aliasesNorm, true);
        if ($ehExato) {
            $exatos[] = $ap;
            continue;
        }

        if ($paisNorm !== '' && $paisNorm === $norm) {
            $porPais[] = $ap;
            continue;
        }

        $ehParcial = (strlen($norm) >= 3) && (
            str_contains($cidadeNorm, $norm)
            || str_contains($nomeNorm, $norm)
            || count(array_filter($aliasesNorm, static fn($a) => str_contains($a, $norm))) > 0
        );
        if ($ehParcial) {
            $parciais[] = $ap;
        }
    }

    $escolhidos = count($exatos) > 0 ? $exatos : (count($porPais) > 0 ? $porPais : $parciais);
    usort($escolhidos, static function ($a, $b) {
        $ra = (int)($a['rank'] ?? 2);
        $rb = (int)($b['rank'] ?? 2);
        if ($ra !== $rb) {
            return $ra <=> $rb;
        }
        return strcmp((string)($a['city'] ?? ''), (string)($b['city'] ?? ''));
    });
    return $escolhidos;
}

/**
 * Agrupa uma lista de aeroportos por cidade/estado/país (mantendo grandes hubs primeiro).
 */
function agruparPorCidade(array $aeroportos): array
{
    $grupos = [];
    foreach ($aeroportos as $ap) {
        $chave = normalizarTexto(($ap['city'] ?? '') . '|' . ($ap['state'] ?? '') . '|' . ($ap['country'] ?? ''));
        if (!isset($grupos[$chave])) {
            $grupos[$chave] = [
                'city' => (string)($ap['city'] ?? ''),
                'state' => (string)($ap['state'] ?? ''),
                'country' => (string)($ap['country'] ?? ''),
                'rank' => (int)($ap['rank'] ?? 2),
                'airports' => [],
            ];
        } else {
            $grupos[$chave]['rank'] = min($grupos[$chave]['rank'], (int)($ap['rank'] ?? 2));
        }
        $grupos[$chave]['airports'][] = $ap;
    }
    $lista = array_values($grupos);
    usort($lista, static function ($a, $b) {
        if ($a['rank'] !== $b['rank']) {
            return $a['rank'] <=> $b['rank'];
        }
        return count($b['airports']) <=> count($a['airports']);
    });
    return $lista;
}

function rotuloCidade(array $grupo): string
{
    $partes = array_filter([$grupo['city'] ?? '', $grupo['state'] ?? ''], static fn($v) => $v !== '');
    $base = implode(', ', $partes);
    $pais = (string)($grupo['country'] ?? '');
    return $pais !== '' ? "{$base} — {$pais}" : $base;
}

function parsearParIataDireto(string $texto): ?array
{
    $originalTokens = array_values(array_filter(
        preg_split('/[\s,;\/\-→>]+/u', trim($texto)) ?: [],
        static fn($t) => $t !== ''
    ));
    if (
        count($originalTokens) === 2
        && strlen($originalTokens[0]) === 3 && ctype_alpha($originalTokens[0])
        && strlen($originalTokens[1]) === 3 && ctype_alpha($originalTokens[1])
    ) {
        $orig = strtoupper($originalTokens[0]);
        $dest = strtoupper($originalTokens[1]);
        if ($orig !== $dest) {
            return [$orig, $dest];
        }
    }
    return null;
}

function separarOrigemDestinoTexto(string $texto): ?array
{
    $bruto = trim($texto);
    // 1. Separadores explícitos de trajeto: ->, →, para, p/, /, " - ", ;
    if (preg_match('/^(.+?)\s*(?:->|→|\bpara\b|\bp\/\b|\/|;|\s-\s)\s*(.+)$/iu', $bruto, $m)) {
        $p1 = trim($m[1]);
        $p2 = trim($m[2]);
        if ($p1 !== '' && $p2 !== '') {
            return [$p1, $p2];
        }
    }

    // 2. Vírgula: separa origem e destino (ex: "Porto, Shenzhen" ou "Porto, China"),
    //    EXCETO quando a 2ª parte for o país/estado da 1ª cidade (ex: "Santiago, Chile").
    if (substr_count($bruto, ',') === 1) {
        [$p1, $p2] = array_map('trim', explode(',', $bruto, 2));
        if ($p1 !== '' && $p2 !== '') {
            $candidatosP1 = buscarAeroportosPorConsulta($p1);
            $p2Norm = normalizarTexto($p2);
            $p2EhPaisOuEstadoDeP1 = false;
            foreach ($candidatosP1 as $ap) {
                $paisN = normalizarTexto((string)($ap['country'] ?? ''));
                $estN = normalizarTexto((string)($ap['state'] ?? ''));
                if (($paisN !== '' && ($paisN === $p2Norm || str_contains($paisN, $p2Norm)))
                    || ($estN !== '' && ($estN === $p2Norm || str_contains($estN, $p2Norm)))) {
                    $p2EhPaisOuEstadoDeP1 = true;
                    break;
                }
            }
            if (!$p2EhPaisOuEstadoDeP1) {
                return [$p1, $p2];
            }
        }
    }

    return null;
}

function parsearDataUnica(string $token): ?DateTimeImmutable
{
    $token = trim($token);
    if (preg_match('/^(\d{4})-(\d{2})-(\d{2})$/', $token, $m)) {
        if (checkdate((int)$m[2], (int)$m[3], (int)$m[1])) {
            return new DateTimeImmutable(sprintf('%04d-%02d-%02d', $m[1], $m[2], $m[3]));
        }
        return null;
    }
    if (preg_match('/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/', $token, $m)) {
        if (checkdate((int)$m[2], (int)$m[1], (int)$m[3])) {
            return new DateTimeImmutable(sprintf('%04d-%02d-%02d', $m[3], $m[2], $m[1]));
        }
        return null;
    }
    return null;
}

function parsearPeriodo(string $texto): ?array
{
    $hoje = new DateTimeImmutable('today');
    if (preg_match_all('/\d{4}-\d{2}-\d{2}|\d{1,2}\/\d{1,2}\/\d{4}/', $texto, $matches)) {
        $datas = $matches[0];
        if (count($datas) >= 2) {
            $d1 = parsearDataUnica($datas[0]);
            $d2 = parsearDataUnica($datas[1]);
            if ($d1 && $d2 && $d2 >= $d1 && $d1 >= $hoje) {
                return [$d1->format('Y-m-d'), $d2->format('Y-m-d')];
            }
            return null;
        }
        if (count($datas) === 1) {
            $d1 = parsearDataUnica($datas[0]);
            if ($d1 && $d1 >= $hoje) {
                return [$d1->format('Y-m-d'), $d1->format('Y-m-d')];
            }
            return null;
        }
    }

    $mesesMapa = [
        'jan' => 1, 'janeiro' => 1, 'fev' => 2, 'fevereiro' => 2, 'mar' => 3, 'marco' => 3,
        'abr' => 4, 'abril' => 4, 'mai' => 5, 'maio' => 5, 'jun' => 6, 'junho' => 6,
        'jul' => 7, 'julho' => 7, 'ago' => 8, 'agosto' => 8, 'set' => 9, 'setembro' => 9,
        'out' => 10, 'outubro' => 10, 'nov' => 11, 'novembro' => 11, 'dez' => 12, 'dezembro' => 12,
    ];

    $norm = normalizarTexto($texto);
    preg_match_all('/\b(20\d{2})\b/', $norm, $anosMatch);
    $anos = array_map('intval', $anosMatch[1] ?? []);
    preg_match_all('/[a-z]+/', $norm, $palavrasMatch);
    $meses = [];
    foreach ($palavrasMatch[0] ?? [] as $p) {
        if (isset($mesesMapa[$p])) {
            $meses[] = $mesesMapa[$p];
        }
    }
    if (count($meses) === 0) {
        return null;
    }

    $mesIni = $meses[0];
    $mesFim = $meses[1] ?? $meses[0];
    $anoAtual = (int)$hoje->format('Y');
    $mesAtual = (int)$hoje->format('n');

    if (count($anos) >= 2) {
        $anoIni = $anos[0];
        $anoFim = $anos[1];
    } elseif (count($anos) === 1) {
        $anoIni = $anos[0];
        $anoFim = $mesFim < $mesIni ? $anoIni + 1 : $anoIni;
    } else {
        $anoIni = $mesIni < $mesAtual ? $anoAtual + 1 : $anoAtual;
        $anoFim = $mesFim < $mesIni ? $anoIni + 1 : $anoIni;
    }

    $inicio = new DateTimeImmutable(sprintf('%04d-%02d-01', $anoIni, $mesIni));
    if ($inicio < $hoje) {
        $inicio = $hoje;
    }
    $ultimoDia = (int)date('t', mktime(0, 0, 0, $mesFim, 1, $anoFim));
    $fim = new DateTimeImmutable(sprintf('%04d-%02d-%02d', $anoFim, $mesFim, $ultimoDia));
    if ($fim < $inicio) {
        return null;
    }
    return [$inicio->format('Y-m-d'), $fim->format('Y-m-d')];
}

function periodoDentroDoLimiteCompanhias(string $inicioIso): array
{
    $limite = (new DateTimeImmutable('today'))->modify('+330 days');
    $inicio = new DateTimeImmutable($inicioIso);
    return [$inicio <= $limite, $limite->format('d/m/Y')];
}

function calcularIntervaloDiasIdeal(string $inicioIso, string $fimIso): int
{
    $d1 = new DateTimeImmutable($inicioIso);
    $d2 = new DateTimeImmutable($fimIso);
    $dias = max(0, (int)$d1->diff($d2)->days);
    if ($dias > 180) {
        return 14;
    }
    return 7;
}

function parsearDuracao(string $texto): ?int
{
    $norm = normalizarTexto($texto);
    foreach (['so ida', 'somente ida', 'apenas ida', 'one way', 'one-way'] as $chave) {
        if (str_contains($norm, $chave)) {
            return 0;
        }
    }
    if (preg_match('/\b(\d{1,3})\b/', $norm, $m)) {
        $dias = (int)$m[1];
        if ($dias >= 0 && $dias <= 180) {
            return $dias;
        }
    }
    return null;
}

function parsearMoeda(string $texto): ?string
{
    $norm = normalizarTexto($texto);
    $upper = strtoupper($texto);

    if (str_contains($texto, '€')) {
        return 'EUR';
    }
    if (str_contains($texto, '£')) {
        return 'GBP';
    }
    if (str_contains($upper, 'US$') || str_contains($norm, 'dolar americano') || str_contains($norm, 'dolares americanos')) {
        return 'USD';
    }
    if (str_contains($norm, 'dolar canadense') || str_contains($norm, 'dolares canadenses')) {
        return 'CAD';
    }
    if (str_contains($upper, 'R$')) {
        return 'BRL';
    }

    $mapaPalavras = [
        'brl' => 'BRL', 'real' => 'BRL', 'reais' => 'BRL',
        'eur' => 'EUR', 'euro' => 'EUR', 'euros' => 'EUR',
        'usd' => 'USD', 'dolar' => 'USD', 'dolares' => 'USD', 'dollar' => 'USD', 'dollars' => 'USD',
        'gbp' => 'GBP', 'libra' => 'GBP', 'libras' => 'GBP', 'pound' => 'GBP', 'pounds' => 'GBP',
        'cad' => 'CAD', 'chf' => 'CHF', 'franco' => 'CHF', 'francos' => 'CHF',
        'ars' => 'ARS', 'peso' => 'ARS', 'pesos' => 'ARS',
        'jpy' => 'JPY', 'iene' => 'JPY', 'ienes' => 'JPY', 'yen' => 'JPY',
    ];
    preg_match_all('/[a-z]+/', $norm, $matches);
    foreach ($matches[0] ?? [] as $palavra) {
        if (isset($mapaPalavras[$palavra])) {
            return $mapaPalavras[$palavra];
        }
    }
    return null;
}

/**
 * Extrai preço e moeda opcional. Se a moeda não for informada, retorna [$valor, null].
 */
function parsearPrecoEMoeda(string $texto): ?array
{
    $moeda = parsearMoeda($texto);

    if (!preg_match('/(\d[\d.,]*)/', $texto, $m)) {
        return null;
    }
    $num = $m[1];

    if (str_contains($num, ',') && str_contains($num, '.')) {
        if (strrpos($num, ',') > strrpos($num, '.')) {
            $num = str_replace(['.', ','], ['', '.'], $num);
        } else {
            $num = str_replace(',', '', $num);
        }
    } elseif (str_contains($num, ',')) {
        $partes = explode(',', $num);
        $num = strlen(end($partes)) === 2 ? str_replace(',', '.', $num) : str_replace(',', '', $num);
    } elseif (str_contains($num, '.')) {
        $partes = explode('.', $num);
        if (strlen(end($partes)) === 3) {
            $num = str_replace('.', '', $num);
        }
    }

    if (!is_numeric($num)) {
        return null;
    }
    $valor = round((float)$num, 2);
    if ($valor <= 0 || $valor > 500000) {
        return null;
    }
    return [$valor, $moeda];
}

function parsearMargemPct(string $texto): ?float
{
    $norm = normalizarTexto($texto);
    if (in_array($norm, ['0', '0%', 'sem', 'retirar', 'remover', 'desativar', 'nao', 'nenhuma'], true)) {
        return 0.0;
    }
    if (preg_match('/(\d+(?:[.,]\d+)?)/', $norm, $m)) {
        $val = (float)str_replace(',', '.', $m[1]);
        if ($val >= 0 && $val <= 100) {
            return round($val, 1);
        }
    }
    return null;
}

function mercadoPorMoeda(string $moeda): array
{
    $mercados = [
        'BRL' => ['BR', 'pt-BR'],
        'EUR' => ['PT', 'pt-PT'],
        'USD' => ['US', 'en-US'],
        'GBP' => ['GB', 'en-GB'],
        'CAD' => ['CA', 'en-CA'],
        'CHF' => ['CH', 'de-CH'],
        'ARS' => ['AR', 'es-AR'],
        'JPY' => ['JP', 'ja-JP'],
    ];
    return $mercados[$moeda] ?? ['BR', 'pt-BR'];
}

function nomeMoedaAmigavel(string $moeda): string
{
    $nomes = [
        'BRL' => 'Real (BRL)',
        'EUR' => 'Euro (EUR)',
        'USD' => 'Dólar (USD)',
        'GBP' => 'Libra (GBP)',
        'CAD' => 'Dólar Canadense (CAD)',
        'CHF' => 'Franco Suíço (CHF)',
        'ARS' => 'Peso Argentino (ARS)',
        'JPY' => 'Iene (JPY)',
    ];
    return $nomes[$moeda] ?? $moeda;
}

// ============================================================================
// Inicialização
// ============================================================================

$token = (string)$config['telegram_bot_token'];
$adminChatId = (string)($config['admin_chat_id'] ?? '');
$maxRotasDefault = max(1, (int)($config['max_rotas_por_usuario'] ?? 2));
$relatorioDias = (int)($config['relatorio_periodico_dias'] ?? 3);

$db = new BotStateDB((string)$config['db_file']);
$db->garantirAdminERotaPadrao($adminChatId, $config['rota_padrao_admin'] ?? null);

function limiteUsuario(array $usuario, int $default): int
{
    return max(1, (int)($usuario['max_rotas'] ?? $default));
}

// ============================================================================
// Telas, Menus e Fluxos de Negócio
// ============================================================================

function enviarMenuPrincipal(BotStateDB $db, string $token, array $usuario, int $maxRotasDefault, int $relDias): void
{
    $ativas = $db->listarMonitoresUsuario($usuario['chat_id'], true);
    $limite = limiteUsuario($usuario, $maxRotasDefault);

    $tecladoLinhas = [
        [
            ['text' => '📊 Relatório agora', 'callback_data' => 'usr:relatorio'],
            ['text' => '📈 Gráfico de preços', 'callback_data' => 'usr:grafico'],
        ],
        [['text' => '➕ Cadastrar nova rota', 'callback_data' => 'usr:nova']],
        [['text' => '📋 Minhas rotas (' . count($ativas) . "/{$limite})", 'callback_data' => 'usr:minhas']],
    ];
    if ($usuario['is_admin']) {
        $tecladoLinhas[] = [['text' => '👥 Gerenciar usuários (Admin)', 'callback_data' => 'adm:listar']];
    }

    $extraAdmin = $usuario['is_admin'] ? "\n• /usuarios — listar e revogar autorizações (admin)" : '';
    tgSend(
        $token,
        $usuario['chat_id'],
        '✈️ <b>Radar de Passagens Aéreas</b> <code>v' . APP_VERSION . "</code>\n\n"
        . 'Olá, <b>' . h($usuario['nome']) . '</b>! Você tem <b>' . count($ativas) . "/{$limite}</b> rota(s) ativa(s).\n\n"
        . "As buscas rodam às <b>08:00 e 20:00 (BRT)</b>, com relatório automático a cada <b>{$relDias} dias</b> e gráfico a cada <b>15 dias</b>.\n\n"
        . "Comandos:\n"
        . "• /relatorio — relatório atualizado agora\n"
        . "• /grafico — gráfico de variação (mín. 7 dias de dados)\n"
        . "• /nova — cadastrar nova rota (por sigla ou cidade)\n"
        . "• /minhas — editar, pausar, retomar ou remover rotas\n"
        . "• /versao — versão atual do bot\n"
        . "• /cancelar — cancelar ação atual{$extraAdmin}",
        ['inline_keyboard' => $tecladoLinhas]
    );
}

function enviarListaUsuariosAdmin(BotStateDB $db, string $token, string $adminChatId): void
{
    $usuarios = $db->listarUsuarios();
    $linhas = ['<b>👥 Usuários do Radar de Passagens:</b>', ''];
    $botoes = [];

    foreach ($usuarios as $u) {
        $tag = $u['is_admin'] ? '👑' : (['aprovado' => '✅', 'pendente' => '⏳', 'recusado' => '❌', 'bloqueado' => '🚫'][$u['status']] ?? '•');
        $arroba = !empty($u['username']) ? ' (@' . h((string)$u['username']) . ')' : '';
        $qtd = count($db->listarMonitoresUsuario($u['chat_id'], true));
        $lim = (int)($u['max_rotas'] ?? 2);
        $linhas[] = "{$tag} <b>" . h($u['nome']) . "</b>{$arroba}\n"
            . "    ID: <code>" . h($u['chat_id']) . "</code> | {$u['status']} | Rotas: <b>{$qtd}/{$lim}</b>";

        if (!$u['is_admin']) {
            $nomeCurto = mb_substr($u['nome'], 0, 18, 'UTF-8');
            if ($u['status'] === 'aprovado') {
                $botoes[] = [
                    ['text' => "➕ +2 rotas ({$nomeCurto})", 'callback_data' => "adm:maisrotas_ok:{$u['chat_id']}"],
                    ['text' => "🚫 Revogar ({$nomeCurto})", 'callback_data' => "adm:revogar:{$u['chat_id']}"],
                ];
            } else {
                $botoes[] = [
                    ['text' => "✅ Aprovar ({$nomeCurto})", 'callback_data' => "adm:aprovar:{$u['chat_id']}"],
                ];
            }
        }
    }

    $linhas[] = '';
    $linhas[] = '<i>Use os botões abaixo ou /aprovar ID | /revogar ID</i>';
    $markup = count($botoes) > 0 ? ['inline_keyboard' => $botoes] : null;
    tgSend($token, $adminChatId, implode("\n", $linhas), $markup);
}

function enviarListaRotas(BotStateDB $db, string $token, array $usuario, int $maxRotasDefault): void
{
    $rotas = $db->listarMonitoresUsuario($usuario['chat_id']);
    $limite = limiteUsuario($usuario, $maxRotasDefault);

    if (count($rotas) === 0) {
        tgSend(
            $token,
            $usuario['chat_id'],
            '📋 Você ainda não tem nenhuma rota cadastrada.',
            ['inline_keyboard' => [[['text' => '➕ Cadastrar primeira rota', 'callback_data' => 'usr:nova']]]]
        );
        return;
    }

    $linhas = ["<b>📋 Suas rotas monitoradas ({$limite} máx.):</b>", ''];
    $botoes = [];
    $ativas = 0;
    $numeroUsuario = 0;

    foreach ($rotas as $m) {
        $numeroUsuario++;
        if ($m['ativo']) {
            $ativas++;
        }
        $status = $m['ativo'] ? '🟢 Ativa' : '⏸ Pausada';
        $periodo = $m['data_ida_inicio'] !== $m['data_ida_fim']
            ? "{$m['data_ida_inicio']} a {$m['data_ida_fim']}"
            : $m['data_ida_inicio'];
        $dur = $m['duracao_dias'] > 0 ? "{$m['duracao_dias']}d" : 'só ida';
        $precoFmt = number_format((float)$m['preco_alvo'], 2, '.', '');
        $margem = (float)($m['margem_aproximacao_pct'] ?? 20.0);
        $margemTxt = $margem > 0 ? ' (+' . rtrim(rtrim(number_format($margem, 1, '.', ''), '0'), '.') . '% margem)' : '';
        $modoTxt = (($m['modo_alerta'] ?? 'alvo') === 'diario') ? '🔔 diário' : '🎯 só alvo/margem';
        $linhas[] = "<b>Rota {$numeroUsuario}</b> — " . h($m['origem']) . '→' . h($m['destino']) . " ({$status})\n"
            . '    ' . h($periodo) . " | {$dur}\n"
            . "    Alvo: <b>{$precoFmt} " . h($m['moeda']) . "</b>{$margemTxt} | {$modoTxt}\n";

        $toggleLabel = $m['ativo'] ? "⏸ Pausar {$numeroUsuario}" : "▶️ Retomar {$numeroUsuario}";
        $toggleCb = $m['ativo'] ? "mon:pausar:{$m['id']}" : "mon:retomar:{$m['id']}";
        $botoes[] = [
            ['text' => "✏️ Editar {$numeroUsuario}", 'callback_data' => "mon:editar:{$m['id']}"],
            ['text' => $toggleLabel, 'callback_data' => $toggleCb],
            ['text' => "🗑️ {$numeroUsuario}", 'callback_data' => "mon:remover:{$m['id']}"],
        ];
    }

    if ($ativas > 0) {
        $botoes[] = [
            ['text' => '📊 Relatório agora', 'callback_data' => 'usr:relatorio'],
            ['text' => '📈 Gráfico de preços', 'callback_data' => 'usr:grafico'],
        ];
    }

    if ($ativas < $limite) {
        $botoes[] = [['text' => '➕ Cadastrar nova rota', 'callback_data' => 'usr:nova']];
    } elseif (!$usuario['is_admin']) {
        $botoes[] = [['text' => '🔓 Solicitar +2 rotas ao admin', 'callback_data' => 'usr:pedir_rotas']];
    } else {
        $botoes[] = [['text' => '➕ Liberar +2 rotas na minha conta', 'callback_data' => "adm:maisrotas_ok:{$usuario['chat_id']}"]];
    }

    tgSend($token, $usuario['chat_id'], implode("\n", $linhas), ['inline_keyboard' => $botoes]);
}

function enviarMenuEdicaoRota(BotStateDB $db, string $token, array $usuario, int $monitorId): void
{
    $m = $db->obterMonitorDoUsuario($monitorId, $usuario['chat_id']);
    if ($m === null) {
        tgSend($token, $usuario['chat_id'], '⚠️ Rota não encontrada.');
        return;
    }

    $periodo = $m['data_ida_inicio'] !== $m['data_ida_fim']
        ? "{$m['data_ida_inicio']} a {$m['data_ida_fim']}"
        : $m['data_ida_inicio'];
    $dur = $m['duracao_dias'] > 0 ? "Ida e volta ({$m['duracao_dias']} dias)" : 'Somente ida';
    $precoFmt = number_format((float)$m['preco_alvo'], 2, '.', '');
    $margem = (float)($m['margem_aproximacao_pct'] ?? 20.0);
    $tetoMargem = number_format((float)$m['preco_alvo'] * (1 + $margem / 100.0), 2, '.', '');
    $margemInfo = $margem > 0
        ? rtrim(rtrim(number_format($margem, 1, '.', ''), '0'), '.') . "% (avisa até {$tetoMargem} " . h($m['moeda']) . ')'
        : 'Desativada (0%)';
    $modoInfo = (($m['modo_alerta'] ?? 'alvo') === 'diario')
        ? '🔔 Acompanhamento diário (toda queda + alvo)'
        : '🎯 Apenas quando atingir ou ficar próximo do alvo';

    $teclado = [
        'inline_keyboard' => [
            [['text' => '💰 Alterar preço-alvo / moeda', 'callback_data' => "mon:ed_preco:{$monitorId}"]],
            [['text' => '📅 Alterar período (datas)', 'callback_data' => "mon:ed_periodo:{$monitorId}"]],
            [['text' => '🗓️ Alterar duração (dias / só ida)', 'callback_data' => "mon:ed_duracao:{$monitorId}"]],
            [['text' => '🔥 Alterar margem de aproximação', 'callback_data' => "mon:ed_margem:{$monitorId}"]],
            [['text' => '🔔 Alterar frequência de alertas', 'callback_data' => "mon:ed_modo:{$monitorId}"]],
            [['text' => '⬅️ Voltar às minhas rotas', 'callback_data' => 'usr:minhas']],
        ],
    ];

    tgSend(
        $token,
        $usuario['chat_id'],
        '✏️ <b>Editar rota ' . h($m['origem']) . ' → ' . h($m['destino']) . "</b>\n\n"
        . '<b>Período atual:</b> ' . h($periodo) . "\n"
        . "<b>Tipo atual:</b> {$dur}\n"
        . "<b>Preço-alvo atual:</b> {$precoFmt} " . h($m['moeda']) . "\n"
        . "<b>Margem de aproximação:</b> {$margemInfo}\n"
        . "<b>Alertas:</b> {$modoInfo}\n\n"
        . '<i>Todo o histórico coletado para esta rota será mantido!</i>',
        $teclado
    );
}

function iniciarCadastro(BotStateDB $db, string $token, array $usuario, int $maxRotasDefault): void
{
    $ativas = $db->listarMonitoresUsuario($usuario['chat_id'], true);
    $limite = limiteUsuario($usuario, $maxRotasDefault);

    if (count($ativas) >= $limite) {
        $botoes = [[['text' => '📋 Gerenciar minhas rotas', 'callback_data' => 'usr:minhas']]];
        if ($usuario['is_admin']) {
            $botoes[] = [['text' => '➕ Liberar +2 rotas na minha conta', 'callback_data' => "adm:maisrotas_ok:{$usuario['chat_id']}"]];
        } else {
            $botoes[] = [['text' => '🔓 Solicitar +2 rotas ao admin', 'callback_data' => 'usr:pedir_rotas']];
        }
        tgSend(
            $token,
            $usuario['chat_id'],
            "⚠️ Você já atingiu seu limite atual de <b>{$limite} rota(s) ativa(s)</b>.\n\n"
            . 'Você pode editar/pausar uma rota existente em /minhas ou solicitar <b>+2 rotas extras</b> ao administrador.',
            ['inline_keyboard' => $botoes]
        );
        return;
    }

    $db->atualizarEtapaCadastro($usuario['chat_id'], 'aguardando_origem', []);
    tgSend(
        $token,
        $usuario['chat_id'],
        "✈️ <b>Passo 1 de 5 — Origem (ou trajeto completo)</b>\n\n"
        . "Digite a <b>cidade ou sigla do aeroporto de saída</b>:\n"
        . "• Por cidade: <code>Rio de Janeiro</code>, <code>São Paulo</code>, <code>Santiago</code>\n"
        . "• Ou o trajeto direto: <code>GIG OPO</code> ou <code>Rio de Janeiro para Porto</code>\n\n"
        . '<i>(Envie /cancelar para sair.)</i>'
    );
}

function pedirDestino(BotStateDB $db, string $token, string $chatId, array $rascunho): void
{
    $origemRotulo = (string)($rascunho['origem_rotulo'] ?? $rascunho['origem'] ?? '');
    $db->atualizarEtapaCadastro($chatId, 'aguardando_destino', $rascunho);
    tgSend(
        $token,
        $chatId,
        '✅ Origem definida: <b>' . h($origemRotulo) . "</b>\n\n"
        . "🛬 <b>Agora informe a cidade ou sigla de destino:</b>\n"
        . 'Exemplos: <code>Porto</code>, <code>Lisboa</code>, <code>Londres</code>, <code>OPO</code>'
    );
}

function avancarParaPeriodo(BotStateDB $db, string $token, string $chatId, array $rascunho): void
{
    $db->atualizarEtapaCadastro($chatId, 'aguardando_periodo', $rascunho);
    $origTxt = (string)($rascunho['origem_rotulo'] ?? $rascunho['origem']);
    $destTxt = (string)($rascunho['destino_rotulo'] ?? $rascunho['destino']);
    tgSend(
        $token,
        $chatId,
        '✅ Trajeto: <b>' . h($origTxt) . ' → ' . h($destTxt) . "</b>\n\n"
        . "📅 <b>Passo 2 de 5 — Período da viagem</b>\n\n"
        . "Digite o período desejado ou uma data fixa:\n"
        . "• Por meses: <code>agosto a outubro 2027</code> ou <code>setembro 2027</code>\n"
        . '• Por datas: <code>01/08/2027 a 31/10/2027</code> ou data fixa <code>15/09/2027</code>'
    );
}

/**
 * Resolve consulta de cidade/aeroporto para origem ('orig') ou destino ('dest').
 * - Se encontrar várias cidades/países: envia botões de desambiguação (Cidade, Estado — País).
 * - Se encontrar vários aeroportos na mesma cidade: envia botões dos aeroportos.
 * - Se encontrar 1 aeroporto único: seleciona automaticamente e avança o fluxo.
 */
function resolverEscolhaAeroporto(
    BotStateDB $db,
    string $token,
    string $chatId,
    string $lado,
    string $textoConsulta,
    array $rascunho
): void {
    $encontrados = buscarAeroportosPorConsulta($textoConsulta);
    if (count($encontrados) === 0) {
        tgSend(
            $token,
            $chatId,
            '❌ Não encontrei nenhuma cidade ou aeroporto para <b>' . h($textoConsulta) . "</b>.\n"
            . 'Tente digitar o nome da cidade (ex: <code>Rio de Janeiro</code>, <code>Porto</code>, <code>Madri</code>) '
            . 'ou a sigla IATA de 3 letras (ex: <code>GIG</code>, <code>OPO</code>).'
        );
        return;
    }

    $grupos = agruparPorCidade($encontrados);

    // Caso 1: Mais de uma cidade/país diferente (ex: Santiago CL/ES/DO, China -> várias cidades)
    if (count($grupos) > 1) {
        $gruposLimitados = array_slice($grupos, 0, 10);
        $rascunho["candidatos_cidades_{$lado}"] = $gruposLimitados;
        $etapa = $lado === 'orig' ? 'escolhendo_origem' : 'escolhendo_destino';
        $db->atualizarEtapaCadastro($chatId, $etapa, $rascunho);

        $botoes = [];
        foreach ($gruposLimitados as $idx => $g) {
            $qtdAps = count($g['airports']);
            $extra = $qtdAps > 1 ? " ({$qtdAps} aeroportos)" : " ({$g['airports'][0]['iata']})";
            $botoes[] = [[
                'text' => '📍 ' . rotuloCidade($g) . $extra,
                'callback_data' => "wiz:city:{$lado}:{$idx}",
            ]];
        }
        $tituloLado = $lado === 'orig' ? 'origem' : 'destino';
        $maisTxt = count($grupos) > 10
            ? "\n\n<i>Mostrando os 10 principais aeroportos. Se a cidade não aparecer, digite o nome dela diretamente (ex: <code>Shenzhen</code> ou <code>SZX</code>).</i>"
            : '';
        tgSend(
            $token,
            $chatId,
            "🌎 Encontrei várias opções para <b>{$tituloLado}</b> (" . h($textoConsulta) . "). Escolha abaixo:{$maisTxt}",
            ['inline_keyboard' => $botoes]
        );
        return;
    }

    // Caso 2: 1 cidade, mas com múltiplos aeroportos (ex: Rio -> GIG/SDU, São Paulo -> GRU/CGH/VCP, Londres -> LHR/LGW/...)
    $unicoGrupo = $grupos[0];
    if (count($unicoGrupo['airports']) > 1) {
        mostrarBotoesAeroportos($db, $token, $chatId, $lado, $unicoGrupo, $rascunho);
        return;
    }

    // Caso 3: 1 cidade e 1 aeroporto único -> seleciona direto!
    $ap = $unicoGrupo['airports'][0];
    confirmarAeroportoSelecionado($db, $token, $chatId, $lado, $ap, $rascunho);
}

function mostrarBotoesAeroportos(
    BotStateDB $db,
    string $token,
    string $chatId,
    string $lado,
    array $grupoCidade,
    array $rascunho
): void {
    $etapa = $lado === 'orig' ? 'escolhendo_origem' : 'escolhendo_destino';
    $db->atualizarEtapaCadastro($chatId, $etapa, $rascunho);

    $botoes = [];
    foreach ($grupoCidade['airports'] as $ap) {
        $botoes[] = [[
            'text' => "✈️ {$ap['iata']} — {$ap['name']}",
            'callback_data' => "wiz:iata:{$lado}:{$ap['iata']}",
        ]];
    }
    $tituloLado = $lado === 'orig' ? 'saída (origem)' : 'chegada (destino)';
    tgSend(
        $token,
        $chatId,
        '🛫 <b>' . h(rotuloCidade($grupoCidade)) . "</b> tem mais de um aeroporto.\n"
        . "Escolha o aeroporto de <b>{$tituloLado}</b>:",
        ['inline_keyboard' => $botoes]
    );
}

function confirmarAeroportoSelecionado(
    BotStateDB $db,
    string $token,
    string $chatId,
    string $lado,
    array $ap,
    array $rascunho
): void {
    $iata = strtoupper((string)$ap['iata']);
    $cidade = (string)($ap['city'] ?? $iata);
    $rotulo = ($cidade !== '' && $cidade !== $iata) ? "{$cidade} ({$iata})" : $iata;

    unset($rascunho["candidatos_cidades_{$lado}"]);

    if ($lado === 'orig') {
        $rascunho['origem'] = $iata;
        $rascunho['origem_rotulo'] = $rotulo;
        $destinoPendente = (string)($rascunho['destino_texto_pendente'] ?? '');
        unset($rascunho['destino_texto_pendente']);
        if ($destinoPendente !== '') {
            resolverEscolhaAeroporto($db, $token, $chatId, 'dest', $destinoPendente, $rascunho);
        } else {
            pedirDestino($db, $token, $chatId, $rascunho);
        }
        return;
    }

    if (isset($rascunho['origem']) && strtoupper((string)$rascunho['origem']) === $iata) {
        tgSend($token, $chatId, '❌ O destino não pode ser igual à origem. Informe outro destino:');
        return;
    }
    $rascunho['destino'] = $iata;
    $rascunho['destino_rotulo'] = $rotulo;
    avancarParaPeriodo($db, $token, $chatId, $rascunho);
}

function avancarParaPreco(BotStateDB $db, string $token, string $chatId, array $rascunho, int $duracao): void
{
    $rascunho['duracao_dias'] = $duracao;
    $db->atualizarEtapaCadastro($chatId, 'aguardando_preco', $rascunho);
    $durTxt = $duracao > 0 ? "Ida e volta ({$duracao} dias)" : 'Somente ida';
    tgSend(
        $token,
        $chatId,
        "✅ Tipo: <b>{$durTxt}</b>\n\n"
        . "💰 <b>Passo 4 de 5 — Preço-alvo e moeda</b>\n\n"
        . "Qual preço máximo você quer monitorar (para 1 adulto)?\n"
        . "• Com nome ou sigla da moeda: <code>3500 reais</code>, <code>650 euros</code>, <code>800 dólares</code> ou <code>600 EUR</code>\n"
        . '• Se digitar só o número (ex: <code>3500</code>), eu pergunto a moeda em seguida!'
    );
}

function pedirMoedaParaValor(
    BotStateDB $db,
    string $token,
    string $chatId,
    string $etapaDestino,
    array $rascunho,
    float $valor
): void {
    $rascunho['preco_alvo'] = $valor;
    $db->atualizarEtapaCadastro($chatId, $etapaDestino, $rascunho);
    $valorFmt = number_format($valor, 2, '.', '');
    tgSend(
        $token,
        $chatId,
        "💱 Qual moeda você deseja para o valor <b>{$valorFmt}</b>?\n\n"
        . 'Toque em uma opção abaixo ou digite o nome/sigla (ex: <code>reais</code>, <code>euros</code>, <code>dólares</code>, <code>libras</code>):',
        [
            'inline_keyboard' => [
                [
                    ['text' => '🇧🇷 Real (BRL)', 'callback_data' => 'wiz:curr:BRL'],
                    ['text' => '🇪🇺 Euro (EUR)', 'callback_data' => 'wiz:curr:EUR'],
                ],
                [
                    ['text' => '🇺🇸 Dólar (USD)', 'callback_data' => 'wiz:curr:USD'],
                    ['text' => '🇬🇧 Libra (GBP)', 'callback_data' => 'wiz:curr:GBP'],
                ],
            ],
        ]
    );
}

function avancarParaModoAlerta(
    BotStateDB $db,
    string $token,
    string $chatId,
    array $rascunho,
    float $precoAlvo,
    string $moeda,
    int $relatorioDias
): void {
    $rascunho['preco_alvo'] = $precoAlvo;
    $rascunho['moeda'] = $moeda;
    $db->atualizarEtapaCadastro($chatId, 'aguardando_modo_alerta', $rascunho);
    $precoFmt = number_format($precoAlvo, 2, '.', '');
    tgSend(
        $token,
        $chatId,
        "✅ Preço-alvo: <b>{$precoFmt} " . h(nomeMoedaAmigavel($moeda)) . "</b>\n\n"
        . "🔔 <b>Passo 5 de 5 — Como deseja receber os avisos?</b>\n\n"
        . "• <b>Apenas alvo / próximo do alvo:</b> só te avisa quando o preço atingir ou chegar perto do seu valor-alvo (evita mensagens todo dia).\n"
        . "• <b>Acompanhamento diário:</b> avisa toda vez que houver queda de preço em qualquer data.\n\n"
        . "<i>Nos dois modos você mantém o relatório automático a cada {$relatorioDias} dias e o gráfico a cada 15 dias.</i>",
        [
            'inline_keyboard' => [
                [['text' => '🎯 Apenas quando chegar perto/no alvo (Recomendado)', 'callback_data' => 'wiz:modo:alvo']],
                [['text' => '🔔 Acompanhamento diário (toda queda)', 'callback_data' => 'wiz:modo:diario']],
            ],
        ]
    );
}

function finalizarCriacaoRota(
    BotStateDB $db,
    array $config,
    string $token,
    array $usuario,
    array $rascunho,
    string $modoAlerta,
    int $maxRotasDefault,
    int $relatorioDias
): void {
    $chatId = $usuario['chat_id'];
    $precoAlvo = (float)($rascunho['preco_alvo'] ?? 3500.0);
    $moeda = strtoupper((string)($rascunho['moeda'] ?? 'BRL'));
    [$pais, $idioma] = mercadoPorMoeda($moeda);
    $margemPadrao = 20.0;

    $ativas = $db->listarMonitoresUsuario($chatId, true);
    $limite = limiteUsuario($usuario, $maxRotasDefault);
    if (count($ativas) >= $limite) {
        $db->atualizarEtapaCadastro($chatId, null, null);
        tgSend($token, $chatId, "⚠️ Limite de {$limite} rotas ativas atingido. Gerencie em /minhas ou solicite +2 rotas ao admin.");
        return;
    }

    $mid = $db->criarMonitor([
        'chat_id' => $chatId,
        'origem' => $rascunho['origem'],
        'destino' => $rascunho['destino'],
        'data_ida_inicio' => $rascunho['data_ida_inicio'],
        'data_ida_fim' => $rascunho['data_ida_fim'],
        'duracao_dias' => (int)($rascunho['duracao_dias'] ?? 15),
        'intervalo_dias' => calcularIntervaloDiasIdeal($rascunho['data_ida_inicio'], $rascunho['data_ida_fim']),
        'moeda' => $moeda,
        'pais' => $pais,
        'idioma' => $idioma,
        'adultos' => 1,
        'classe' => 'economy',
        'preco_alvo' => $precoAlvo,
        'margem_aproximacao_pct' => $margemPadrao,
        'modo_alerta' => $modoAlerta,
    ]);
    $db->atualizarEtapaCadastro($chatId, null, null);

    $dur = (int)($rascunho['duracao_dias'] ?? 15);
    $durTxt = $dur > 0 ? "Ida e volta ({$dur} dias)" : 'Somente ida';
    $periodoTxt = $rascunho['data_ida_inicio'] !== $rascunho['data_ida_fim']
        ? "{$rascunho['data_ida_inicio']} a {$rascunho['data_ida_fim']}"
        : $rascunho['data_ida_inicio'];
    $precoFmt = number_format($precoAlvo, 2, '.', '');
    $tetoFmt = number_format($precoAlvo * (1 + $margemPadrao / 100.0), 2, '.', '');
    $modoTxt = $modoAlerta === 'diario' ? '🔔 Acompanhamento diário (toda queda + alvo)' : '🎯 Apenas alvo / margem de aproximação';
    $numeroRotaUsuario = count($db->listarMonitoresUsuario($chatId));

    [$relatorioDisparado] = dispararRelatorioGitHub($config, $chatId, $mid);
    $msgRelatorioInicial = $relatorioDisparado
        ? "⏳ <b>Estou buscando os preços atuais dessa rota agora!</b> Em cerca de <b>1 minuto</b> você já recebe o primeiro relatório aqui no Telegram.\n\n"
        : '';

    tgSend(
        $token,
        $chatId,
        "🎉 <b>Rota {$numeroRotaUsuario} cadastrada com sucesso!</b>\n\n"
        . '<b>Trajeto:</b> ' . h($rascunho['origem']) . ' → ' . h($rascunho['destino']) . "\n"
        . '<b>Período:</b> ' . h($periodoTxt) . "\n"
        . "<b>Tipo:</b> {$durTxt}\n"
        . "<b>Preço-alvo:</b> {$precoFmt} {$moeda} (mercado {$pais})\n"
        . "<b>Alertas:</b> {$modoTxt}\n"
        . "<b>🔥 Margem de aproximação padrão:</b> <b>20%</b> (avisa se chegar até <b>{$tetoFmt} {$moeda}</b>)\n\n"
        . $msgRelatorioInicial
        . "Você também receberá relatório automático a cada <b>{$relatorioDias} dias</b> e gráfico a cada <b>15 dias</b>.\n"
        . 'Se quiser alterar ou retirar a margem de 20%, basta tocar em um botão abaixo:',
        [
            'inline_keyboard' => [
                [
                    ['text' => '➖ Diminuir (10%)', 'callback_data' => "mon:set_margem:{$mid}:10"],
                    ['text' => '➕ Aumentar (30%)', 'callback_data' => "mon:set_margem:{$mid}:30"],
                ],
                [
                    ['text' => '🚫 Retirar margem (0%)', 'callback_data' => "mon:set_margem:{$mid}:0"],
                    ['text' => '✏️ Outro %', 'callback_data' => "mon:ed_margem:{$mid}"],
                ],
            ],
        ]
    );
}

function enviarMenuMargem(string $token, string $chatId, int $mid, array $monitor): void
{
    $atual = (float)($monitor['margem_aproximacao_pct'] ?? 20.0);
    $teto = number_format((float)$monitor['preco_alvo'] * (1 + $atual / 100.0), 2, '.', '');
    $atualStr = rtrim(rtrim(number_format($atual, 1, '.', ''), '0'), '.');
    tgSend(
        $token,
        $chatId,
        "🔥 <b>Margem de aproximação — {$monitor['origem']} → {$monitor['destino']}</b>\n\n"
        . "Atual: <b>{$atualStr}%</b>" . ($atual > 0 ? " (avisa até {$teto} {$monitor['moeda']})" : ' (desativada)') . "\n\n"
        . 'Escolha um valor abaixo ou digite qualquer percentual de <code>0</code> a <code>100</code> (ex: <code>15</code> ou <code>0</code> para retirar):',
        [
            'inline_keyboard' => [
                [
                    ['text' => '5%', 'callback_data' => "mon:set_margem:{$mid}:5"],
                    ['text' => '10%', 'callback_data' => "mon:set_margem:{$mid}:10"],
                    ['text' => '20% (padrão)', 'callback_data' => "mon:set_margem:{$mid}:20"],
                    ['text' => '30%', 'callback_data' => "mon:set_margem:{$mid}:30"],
                ],
                [
                    ['text' => '🚫 Retirar margem (0%)', 'callback_data' => "mon:set_margem:{$mid}:0"],
                    ['text' => '⬅️ Voltar', 'callback_data' => "mon:editar:{$mid}"],
                ],
            ],
        ]
    );
}

function executarDecisaoAdmin(BotStateDB $db, string $token, string $alvoId, string $acao, int $maxRotasDefault): string
{
    $alvo = $db->obterUsuario($alvoId);
    if ($alvo === null) {
        return '⚠️ Usuário <code>' . h($alvoId) . '</code> não encontrado.';
    }
    if ($alvo['is_admin'] && in_array($acao, ['recusar', 'revogar'], true)) {
        return '⚠️ Não é possível revogar o próprio administrador.';
    }
    if ($acao === 'aprovar') {
        $db->atualizarStatusUsuario($alvoId, 'aprovado');
        $atualizado = $db->obterUsuario($alvoId);
        tgSend(
            $token,
            $alvoId,
            "🎉 <b>Seu acesso foi aprovado!</b>\n\nVamos configurar sua primeira busca de passagens agora."
        );
        if ($atualizado !== null) {
            iniciarCadastro($db, $token, $atualizado, $maxRotasDefault);
        }
        return '✅ Usuário <b>' . h($alvo['nome']) . '</b> (<code>' . h($alvoId) . '</code>) aprovado e notificado!';
    }

    $novoStatus = $acao === 'recusar' ? 'recusado' : 'bloqueado';
    $db->atualizarStatusUsuario($alvoId, $novoStatus);
    tgSend($token, $alvoId, '🚫 Seu acesso ao Radar de Passagens foi revogado ou não autorizado pelo administrador.');
    $verbo = $acao === 'recusar' ? 'recusado' : 'revogado';
    return '❌ Acesso de <b>' . h($alvo['nome']) . '</b> (<code>' . h($alvoId) . "</code>) {$verbo}.";
}

function processarPedidoMaisRotas(BotStateDB $db, string $token, string $adminChatId, array $usuario): void
{
    $chatId = $usuario['chat_id'];
    if ($usuario['pedido_mais_rotas_pendente']) {
        tgSend(
            $token,
            $chatId,
            '⏳ Você já tem uma solicitação de +2 rotas aguardando aprovação do administrador. Assim que ele responder, eu te aviso!'
        );
        return;
    }

    $db->marcarPedidoMaisRotas($chatId, true);
    tgSend(
        $token,
        $chatId,
        "📨 <b>Solicitação enviada ao administrador!</b>\n\n"
        . 'Assim que ele autorizar <b>+2 rotas extras</b> na sua conta, eu te aviso aqui no Telegram.'
    );

    if ($adminChatId !== '') {
        $arroba = !empty($usuario['username']) ? ' (@' . h((string)$usuario['username']) . ')' : '';
        $atual = (int)$usuario['max_rotas'];
        $novo = $atual + 2;
        tgSend(
            $token,
            $adminChatId,
            "📈 <b>Pedido de +2 rotas extras</b>\n\n"
            . '<b>Usuário:</b> ' . h($usuario['nome']) . "{$arroba}\n"
            . '<b>Chat ID:</b> <code>' . h($chatId) . "</code>\n"
            . "<b>Limite atual:</b> {$atual} → <b>Novo limite:</b> {$novo} rotas\n\n"
            . 'Deseja autorizar mais 2 rotas para esta pessoa?',
            [
                'inline_keyboard' => [[
                    ['text' => '✅ Autorizar +2 rotas', 'callback_data' => "adm:maisrotas_ok:{$chatId}"],
                    ['text' => '❌ Recusar pedido', 'callback_data' => "adm:maisrotas_no:{$chatId}"],
                ]],
            ]
        );
    }
}

function processarPedidoRelatorio(BotStateDB $db, array $config, string $token, array $usuario): void
{
    $chatId = $usuario['chat_id'];
    $ativas = $db->listarMonitoresUsuario($chatId, true);
    if (count($ativas) === 0) {
        tgSend(
            $token,
            $chatId,
            '📋 Você ainda não tem nenhuma rota ativa para gerar relatório. Use /nova para cadastrar primeiro!',
            ['inline_keyboard' => [[['text' => '➕ Cadastrar rota', 'callback_data' => 'usr:nova']]]]
        );
        return;
    }

    $cooldownPadrao = (int)($config['relatorio_manual_cooldown_min'] ?? 15);
    $cooldown = $usuario['is_admin'] ? min(2, $cooldownPadrao) : $cooldownPadrao;
    [$permitido, $restantes] = $db->podePedirRelatorioManual($chatId, $cooldown);
    if (!$permitido) {
        tgSend(
            $token,
            $chatId,
            "⏳ Você pediu um relatório há pouco tempo. Aguarde mais <b>{$restantes} minuto(s)</b> para gerar outro."
        );
        return;
    }

    [$ok] = dispararRelatorioGitHub($config, $chatId);
    if (!$ok) {
        tgSend($token, $chatId, '⚠️ Não foi possível iniciar a busca agora. Tente novamente em alguns instantes.');
        return;
    }

    $db->registrarPedidoRelatorioManual($chatId);
    $qtd = count($ativas);
    tgSend(
        $token,
        $chatId,
        "⏳ <b>Gerando seu relatório atualizado agora!</b>\n\n"
        . "Estou consultando as tarifas ao vivo da(s) sua(s) <b>{$qtd} rota(s) ativa(s)</b>. "
        . 'Em cerca de <b>1 minuto</b> o relatório completo chega aqui no Telegram!'
    );
}

function processarPedidoGrafico(BotStateDB $db, array $config, string $token, array $usuario): void
{
    $chatId = $usuario['chat_id'];
    $ativas = $db->listarMonitoresUsuario($chatId, true);
    if (count($ativas) === 0) {
        tgSend(
            $token,
            $chatId,
            '📋 Você ainda não tem nenhuma rota ativa para gerar gráfico. Use /nova para cadastrar primeiro!',
            ['inline_keyboard' => [[['text' => '➕ Cadastrar rota', 'callback_data' => 'usr:nova']]]]
        );
        return;
    }

    $cooldownPadrao = (int)($config['relatorio_manual_cooldown_min'] ?? 15);
    $cooldown = $usuario['is_admin'] ? min(2, $cooldownPadrao) : $cooldownPadrao;
    [$permitido, $restantes] = $db->podePedirGraficoManual($chatId, $cooldown);
    if (!$permitido) {
        tgSend(
            $token,
            $chatId,
            "⏳ Você pediu um gráfico há pouco tempo. Aguarde mais <b>{$restantes} minuto(s)</b> para pedir novamente."
        );
        return;
    }

    [$ok] = dispararGraficoGitHub($config, $chatId);
    if (!$ok) {
        tgSend($token, $chatId, '⚠️ Não foi possível gerar o gráfico agora. Tente novamente em alguns instantes.');
        return;
    }

    $db->registrarPedidoGraficoManual($chatId);
    tgSend(
        $token,
        $chatId,
        "📈 <b>Gerando gráfico de evolução de preços!</b>\n\n"
        . 'Em cerca de <b>30 segundos</b> envio o gráfico aqui (lembrando que cada rota precisa de pelo menos <b>7 dias de histórico</b>).'
    );
}

// ============================================================================
// Processamento do Update (callback_query ou message)
// ============================================================================

if (isset($update['callback_query'])) {
    $cb = $update['callback_query'];
    $cbId = (string)($cb['id'] ?? '');
    $data = (string)($cb['data'] ?? '');
    $chatId = (string)($cb['from']['id'] ?? '');
    $msgId = isset($cb['message']['message_id']) ? (int)$cb['message']['message_id'] : null;

    $usuario = $db->obterUsuario($chatId);
    if ($usuario === null) {
        tgAnswerCallback($token, $cbId, 'Envie /start primeiro.');
        exit('OK');
    }

    // Ações do administrador
    if (str_starts_with($data, 'adm:')) {
        if (!$usuario['is_admin']) {
            tgAnswerCallback($token, $cbId, 'Apenas o administrador pode fazer isso.');
            exit('OK');
        }
        if ($data === 'adm:listar') {
            tgAnswerCallback($token, $cbId);
            enviarListaUsuariosAdmin($db, $token, $chatId);
            exit('OK');
        }
        $partes = explode(':', $data, 3);
        $acao = $partes[1] ?? '';
        $alvoId = $partes[2] ?? '';

        if ($acao === 'maisrotas_ok') {
            $alvo = $db->obterUsuario($alvoId);
            if ($alvo === null) {
                tgAnswerCallback($token, $cbId, 'Usuário não encontrado.');
                exit('OK');
            }
            $novoLimite = $db->incrementarMaxRotas($alvoId, 2);
            tgAnswerCallback($token, $cbId, "+2 rotas liberadas!");
            $res = '✅ <b>+2 rotas autorizadas</b> para <b>' . h($alvo['nome']) . "</b> (novo limite: <b>{$novoLimite} rotas</b>).";
            if ($msgId !== null && $alvoId !== $chatId) {
                tgEdit($token, $chatId, $msgId, $res);
            } else {
                tgSend($token, $chatId, $res);
            }
            tgSend(
                $token,
                $alvoId,
                "🎉 <b>O administrador autorizou +2 rotas extras para você!</b>\n\n"
                . "Seu novo limite é de <b>{$novoLimite} rotas ativas</b>.",
                ['inline_keyboard' => [[['text' => '➕ Cadastrar nova rota', 'callback_data' => 'usr:nova']]]]
            );
            exit('OK');
        }

        if ($acao === 'maisrotas_no') {
            $alvo = $db->obterUsuario($alvoId);
            if ($alvo !== null) {
                $db->marcarPedidoMaisRotas($alvoId, false);
                tgSend($token, $alvoId, 'ℹ️ Seu pedido de rotas extras não foi autorizado no momento. Você continua com suas rotas atuais normalmente.');
                $res = '❌ Pedido de +2 rotas de <b>' . h($alvo['nome']) . '</b> recusado.';
                if ($msgId !== null) {
                    tgEdit($token, $chatId, $msgId, $res);
                }
            }
            tgAnswerCallback($token, $cbId, 'Recusado.');
            exit('OK');
        }

        $res = executarDecisaoAdmin($db, $token, $alvoId, $acao, $maxRotasDefault);
        tgAnswerCallback($token, $cbId, 'Ação aplicada!');
        if ($msgId !== null) {
            tgEdit($token, $chatId, $msgId, $res);
        }
        exit('OK');
    }

    if ($usuario['status'] !== 'aprovado') {
        tgAnswerCallback($token, $cbId, 'Aguardando aprovação do administrador.');
        exit('OK');
    }

    if ($data === 'usr:nova') {
        tgAnswerCallback($token, $cbId);
        iniciarCadastro($db, $token, $usuario, $maxRotasDefault);
    } elseif ($data === 'usr:minhas') {
        tgAnswerCallback($token, $cbId);
        $db->atualizarEtapaCadastro($chatId, null, null);
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
    } elseif ($data === 'usr:relatorio') {
        tgAnswerCallback($token, $cbId, 'Iniciando busca...');
        processarPedidoRelatorio($db, $config, $token, $usuario);
    } elseif ($data === 'usr:grafico') {
        tgAnswerCallback($token, $cbId, 'Gerando gráfico...');
        processarPedidoGrafico($db, $config, $token, $usuario);
    } elseif ($data === 'usr:pedir_rotas') {
        tgAnswerCallback($token, $cbId, 'Enviando pedido...');
        processarPedidoMaisRotas($db, $token, $adminChatId, $usuario);
    } elseif (str_starts_with($data, 'wiz:city:')) {
        [, , $lado, $idxStr] = explode(':', $data, 4);
        $idx = (int)$idxStr;
        $rascunho = $usuario['rascunho'];
        $candidatos = $rascunho["candidatos_cidades_{$lado}"] ?? [];
        if (!isset($candidatos[$idx])) {
            tgAnswerCallback($token, $cbId, 'Opção expirada. Digite a cidade novamente.');
            exit('OK');
        }
        $grupo = $candidatos[$idx];
        tgAnswerCallback($token, $cbId, 'Cidade selecionada!');
        if (count($grupo['airports']) > 1) {
            mostrarBotoesAeroportos($db, $token, $chatId, $lado, $grupo, $rascunho);
        } else {
            confirmarAeroportoSelecionado($db, $token, $chatId, $lado, $grupo['airports'][0], $rascunho);
        }
    } elseif (str_starts_with($data, 'wiz:iata:')) {
        [, , $lado, $iata] = explode(':', $data, 4);
        $ap = buscarAeroportoPorIata($iata) ?? ['iata' => strtoupper($iata), 'city' => strtoupper($iata)];
        tgAnswerCallback($token, $cbId, "{$iata} selecionado!");
        confirmarAeroportoSelecionado($db, $token, $chatId, $lado, $ap, $usuario['rascunho']);
    } elseif (str_starts_with($data, 'wiz:dur:')) {
        $dur = (int)explode(':', $data)[2];
        if ($usuario['etapa_cadastro'] === 'editando_duracao') {
            $mid = (int)($usuario['rascunho']['edit_monitor_id'] ?? 0);
            $db->atualizarMonitor($mid, $chatId, ['duracao_dias' => $dur]);
            $db->atualizarEtapaCadastro($chatId, null, null);
            tgAnswerCallback($token, $cbId, 'Duração atualizada!');
            $durTxt = $dur > 0 ? "Ida e volta ({$dur} dias)" : 'Somente ida';
            tgSend($token, $chatId, "✅ Duração atualizada para <b>{$durTxt}</b> (histórico mantido)!");
            enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
            exit('OK');
        }
        if ($usuario['etapa_cadastro'] !== 'aguardando_duracao') {
            tgAnswerCallback($token, $cbId, 'Etapa já concluída.');
            exit('OK');
        }
        tgAnswerCallback($token, $cbId, 'Selecionado!');
        avancarParaPreco($db, $token, $chatId, $usuario['rascunho'], $dur);
    } elseif (str_starts_with($data, 'wiz:curr:')) {
        $moeda = strtoupper(explode(':', $data)[2]);
        $rascunho = $usuario['rascunho'];
        if ($usuario['etapa_cadastro'] === 'editando_moeda') {
            $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
            $precoAlvo = (float)($rascunho['preco_alvo'] ?? 0);
            if ($mid > 0 && $precoAlvo > 0) {
                [$pais, $idioma] = mercadoPorMoeda($moeda);
                $db->atualizarMonitor($mid, $chatId, [
                    'preco_alvo' => $precoAlvo,
                    'moeda' => $moeda,
                    'pais' => $pais,
                    'idioma' => $idioma,
                ]);
                $db->atualizarEtapaCadastro($chatId, null, null);
                tgAnswerCallback($token, $cbId, "{$moeda} selecionado!");
                $precoFmt = number_format($precoAlvo, 2, '.', '');
                tgSend($token, $chatId, "✅ Preço-alvo atualizado para <b>{$precoFmt} {$moeda}</b> (histórico da rota preservado)!");
                enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
            }
            exit('OK');
        }
        if ($usuario['etapa_cadastro'] !== 'aguardando_moeda') {
            tgAnswerCallback($token, $cbId, 'Etapa já concluída.');
            exit('OK');
        }
        tgAnswerCallback($token, $cbId, "{$moeda} selecionado!");
        avancarParaModoAlerta($db, $token, $chatId, $rascunho, (float)$rascunho['preco_alvo'], $moeda, $relatorioDias);
    } elseif (str_starts_with($data, 'wiz:modo:')) {
        $modo = explode(':', $data)[2];
        if ($usuario['etapa_cadastro'] !== 'aguardando_modo_alerta') {
            tgAnswerCallback($token, $cbId, 'Etapa já concluída.');
            exit('OK');
        }
        tgAnswerCallback($token, $cbId, 'Preferência salva!');
        finalizarCriacaoRota($db, $config, $token, $usuario, $usuario['rascunho'], $modo, $maxRotasDefault, $relatorioDias);
    } elseif (str_starts_with($data, 'mon:')) {
        $partesMon = explode(':', $data);
        $acao = $partesMon[1] ?? '';
        $mid = (int)($partesMon[2] ?? 0);
        if ($acao === 'editar') {
            tgAnswerCallback($token, $cbId);
            enviarMenuEdicaoRota($db, $token, $usuario, $mid);
        } elseif ($acao === 'ed_preco') {
            tgAnswerCallback($token, $cbId);
            $db->atualizarEtapaCadastro($chatId, 'editando_preco', ['edit_monitor_id' => $mid]);
            tgSend(
                $token,
                $chatId,
                "💰 Digite o <b>novo preço-alvo</b> para esta rota:\n"
                . "• Com moeda (nome ou sigla): <code>3200 reais</code>, <code>600 euros</code>, <code>700 dólares</code>\n"
                . "• Ou digite só o número (ex: <code>3200</code>) para escolher a moeda em seguida.\n"
                . '<i>(Envie /cancelar para voltar.)</i>'
            );
        } elseif ($acao === 'ed_periodo') {
            tgAnswerCallback($token, $cbId);
            $db->atualizarEtapaCadastro($chatId, 'editando_periodo', ['edit_monitor_id' => $mid]);
            tgSend(
                $token,
                $chatId,
                "📅 Digite o <b>novo período</b> para esta rota:\n"
                . "• Por meses: <code>agosto a outubro 2027</code> ou <code>setembro 2027</code>\n"
                . "• Por datas: <code>01/08/2027 a 31/10/2027</code> ou data fixa <code>15/09/2027</code>\n"
                . '<i>(Envie /cancelar para voltar.)</i>'
            );
        } elseif ($acao === 'ed_duracao') {
            tgAnswerCallback($token, $cbId);
            $db->atualizarEtapaCadastro($chatId, 'editando_duracao', ['edit_monitor_id' => $mid]);
            tgSend(
                $token,
                $chatId,
                '🗓️ Escolha a <b>nova duração</b> da viagem ou digite o número de dias:',
                [
                    'inline_keyboard' => [
                        [
                            ['text' => '7 dias', 'callback_data' => 'wiz:dur:7'],
                            ['text' => '10 dias', 'callback_data' => 'wiz:dur:10'],
                            ['text' => '15 dias', 'callback_data' => 'wiz:dur:15'],
                        ],
                        [
                            ['text' => '20 dias', 'callback_data' => 'wiz:dur:20'],
                            ['text' => 'Somente ida', 'callback_data' => 'wiz:dur:0'],
                        ],
                    ],
                ]
            );
        } elseif ($acao === 'ed_margem') {
            $m = $db->obterMonitorDoUsuario($mid, $chatId);
            tgAnswerCallback($token, $cbId);
            if ($m !== null) {
                $db->atualizarEtapaCadastro($chatId, 'editando_margem', ['edit_monitor_id' => $mid]);
                enviarMenuMargem($token, $chatId, $mid, $m);
            }
        } elseif ($acao === 'set_margem') {
            $novaMargem = max(0.0, min(100.0, (float)($partesMon[3] ?? 20.0)));
            $m = $db->obterMonitorDoUsuario($mid, $chatId);
            if ($m !== null) {
                $db->atualizarMonitor($mid, $chatId, ['margem_aproximacao_pct' => $novaMargem]);
                $db->atualizarEtapaCadastro($chatId, null, null);
                $mStr = rtrim(rtrim(number_format($novaMargem, 1, '.', ''), '0'), '.');
                $teto = number_format((float)$m['preco_alvo'] * (1 + $novaMargem / 100.0), 2, '.', '');
                tgAnswerCallback($token, $cbId, $novaMargem > 0 ? "Margem: {$mStr}%" : 'Margem retirada!');
                $msgMargem = $novaMargem > 0
                    ? "✅ Margem de aproximação da rota <b>{$m['origem']} → {$m['destino']}</b> ajustada para <b>{$mStr}%</b> (avisa até <b>{$teto} {$m['moeda']}</b>)."
                    : "✅ Margem de aproximação da rota <b>{$m['origem']} → {$m['destino']}</b> <b>retirada (0%)</b> — você só será avisado quando atingir exatamente <b>" . number_format((float)$m['preco_alvo'], 2, '.', '') . " {$m['moeda']}</b> ou menos.";
                tgSend($token, $chatId, $msgMargem);
            } else {
                tgAnswerCallback($token, $cbId, 'Rota não encontrada.');
            }
        } elseif ($acao === 'ed_modo') {
            tgAnswerCallback($token, $cbId);
            tgSend(
                $token,
                $chatId,
                "🔔 Escolha a <b>frequência de alertas</b> para esta rota:\n\n"
                . "• <b>Apenas alvo / margem:</b> avisa só quando atingir ou chegar perto do preço-alvo.\n"
                . "• <b>Acompanhamento diário:</b> avisa toda vez que houver queda de preço.\n\n"
                . "<i>Nos dois modos o relatório automático a cada {$relatorioDias} dias continua ativo.</i>",
                [
                    'inline_keyboard' => [
                        [['text' => '🎯 Apenas alvo / próximo do alvo', 'callback_data' => "mon:set_modo:{$mid}:alvo"]],
                        [['text' => '🔔 Acompanhamento diário (toda queda)', 'callback_data' => "mon:set_modo:{$mid}:diario"]],
                        [['text' => '⬅️ Voltar', 'callback_data' => "mon:editar:{$mid}"]],
                    ],
                ]
            );
        } elseif ($acao === 'set_modo') {
            $novoModo = ($partesMon[3] ?? 'alvo') === 'diario' ? 'diario' : 'alvo';
            $db->atualizarMonitor($mid, $chatId, ['modo_alerta' => $novoModo]);
            $label = $novoModo === 'diario' ? '🔔 Acompanhamento diário' : '🎯 Apenas alvo / próximo do alvo';
            tgAnswerCallback($token, $cbId, 'Frequência atualizada!');
            tgSend($token, $chatId, "✅ Frequência de alertas atualizada para: <b>{$label}</b>.");
            enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        } elseif ($acao === 'pausar') {
            $db->alternarMonitorAtivo($mid, $chatId, false);
            tgAnswerCallback($token, $cbId, 'Rota pausada.');
            enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        } elseif ($acao === 'retomar') {
            $ativas = $db->listarMonitoresUsuario($chatId, true);
            $limite = limiteUsuario($usuario, $maxRotasDefault);
            if (count($ativas) >= $limite) {
                tgAnswerCallback($token, $cbId, "Limite de {$limite} rotas ativas atingido.");
                exit('OK');
            }
            $db->alternarMonitorAtivo($mid, $chatId, true);
            tgAnswerCallback($token, $cbId, 'Rota retomada.');
            enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        } elseif ($acao === 'remover') {
            $db->removerMonitor($mid, $chatId);
            tgAnswerCallback($token, $cbId, 'Rota removida.');
            enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        }
    }
    exit('OK');
}

if (isset($update['message'])) {
    $msg = $update['message'];
    if (($msg['chat']['type'] ?? '') !== 'private') {
        exit('OK');
    }
    $chatId = (string)($msg['chat']['id'] ?? '');
    $texto = trim((string)($msg['text'] ?? ''));
    if ($chatId === '' || $texto === '') {
        exit('OK');
    }

    $nome = trim(($msg['from']['first_name'] ?? '') . ' ' . ($msg['from']['last_name'] ?? ''));
    if ($nome === '') {
        $nome = 'Usuário';
    }
    $username = isset($msg['from']['username']) ? (string)$msg['from']['username'] : null;
    $ehAdmin = ($adminChatId !== '' && $chatId === $adminChatId);

    $usuario = $db->obterUsuario($chatId);
    if ($usuario === null) {
        $statusInicial = $ehAdmin ? 'aprovado' : 'pendente';
        $usuario = $db->criarOuAtualizarUsuario($chatId, $nome, $username, $statusInicial, $ehAdmin, $maxRotasDefault);
        if (!$ehAdmin) {
            tgSend(
                $token,
                $chatId,
                "👋 Olá! Para evitar uso não autorizado, enviei uma solicitação de acesso ao administrador.\n\n"
                . 'Assim que ele aprovar, eu te aviso aqui para configurar sua rota de passagens!'
            );
            if ($adminChatId !== '') {
                $arroba = $username ? ' (@' . h($username) . ')' : '';
                tgSend(
                    $token,
                    $adminChatId,
                    "🔐 <b>Novo pedido de acesso ao Radar de Passagens</b>\n\n"
                    . '<b>Nome:</b> ' . h($nome) . "{$arroba}\n"
                    . '<b>Chat ID:</b> <code>' . h($chatId) . "</code>\n\n"
                    . 'Deseja autorizar esta pessoa a monitorar passagens?',
                    [
                        'inline_keyboard' => [[
                            ['text' => '✅ Aprovar', 'callback_data' => "adm:aprovar:{$chatId}"],
                            ['text' => '❌ Recusar', 'callback_data' => "adm:recusar:{$chatId}"],
                        ]],
                    ]
                );
            }
            exit('OK');
        }
    } else {
        $usuario = $db->criarOuAtualizarUsuario($chatId, $nome, $username, $usuario['status'], $ehAdmin, $maxRotasDefault);
    }

    if ($usuario['status'] === 'pendente') {
        tgSend($token, $chatId, '⏳ Seu pedido de acesso ainda está <b>aguardando aprovação</b> do administrador. Assim que for liberado, eu te aviso por aqui!');
        exit('OK');
    }
    if (in_array($usuario['status'], ['recusado', 'bloqueado'], true)) {
        tgSend($token, $chatId, '🚫 Seu acesso a este bot não está autorizado no momento.');
        exit('OK');
    }

    $partes = preg_split('/\s+/', $texto) ?: [];
    $cmd = strtolower($partes[0] ?? '');

    // Comandos administrativos
    if ($usuario['is_admin']) {
        if ($cmd === '/usuarios') {
            enviarListaUsuariosAdmin($db, $token, $chatId);
            exit('OK');
        }
        if (in_array($cmd, ['/aprovar', '/recusar', '/revogar'], true)) {
            if (count($partes) < 2) {
                tgSend($token, $chatId, "Uso: <code>{$cmd} CHAT_ID</code>");
                exit('OK');
            }
            $acao = ltrim($cmd, '/');
            $res = executarDecisaoAdmin($db, $token, trim($partes[1]), $acao, $maxRotasDefault);
            tgSend($token, $chatId, $res);
            exit('OK');
        }
    }

    if (in_array($cmd, ['/cancelar', 'cancelar'], true)) {
        $db->atualizarEtapaCadastro($chatId, null, null);
        tgSend($token, $chatId, '✅ Ação cancelada. Use /nova, /minhas, /relatorio ou /grafico.');
        exit('OK');
    }
    if (in_array($cmd, ['/start', '/ajuda', '/help'], true)) {
        $db->atualizarEtapaCadastro($chatId, null, null);
        enviarMenuPrincipal($db, $token, $usuario, $maxRotasDefault, $relatorioDias);
        exit('OK');
    }
    if (in_array($cmd, ['/nova', '/novo'], true)) {
        iniciarCadastro($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }
    if (in_array($cmd, ['/minhas', '/rotas', '/status'], true)) {
        $db->atualizarEtapaCadastro($chatId, null, null);
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }
    if (in_array($cmd, ['/relatorio', '/relatório'], true)) {
        processarPedidoRelatorio($db, $config, $token, $usuario);
        exit('OK');
    }
    if (in_array($cmd, ['/grafico', '/gráfico'], true)) {
        processarPedidoGrafico($db, $config, $token, $usuario);
        exit('OK');
    }
    if (in_array($cmd, ['/versao', '/versão', '/version'], true)) {
        tgSend(
            $token,
            $chatId,
            'ℹ️ <b>Radar de Passagens Aéreas</b> — versão atual: <code>v' . APP_VERSION . "</code>\n"
            . 'Recursos ativos: busca por cidade/país (3.266 aeroportos), escolha de moeda por nome, '
            . 'margem de aproximação ajustável (padrão 20%), frequência de alertas (diário ou só alvo), '
            . 'relatórios a cada 3 dias e gráficos a cada 15 dias.'
        );
        exit('OK');
    }

    // Etapas de edição de rota existente (mantém mesma rota e histórico)
    $etapa = $usuario['etapa_cadastro'];
    $rascunho = $usuario['rascunho'];

    if ($etapa === 'editando_preco') {
        $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
        $parsed = parsearPrecoEMoeda($texto);
        if ($parsed === null) {
            tgSend($token, $chatId, '❌ Informe um valor válido, ex: <code>3200 reais</code>, <code>600 euros</code> ou apenas <code>3200</code>.');
            exit('OK');
        }
        [$precoAlvo, $moeda] = $parsed;
        if ($moeda === null) {
            pedirMoedaParaValor($db, $token, $chatId, 'editando_moeda', $rascunho, $precoAlvo);
            exit('OK');
        }
        [$pais, $idioma] = mercadoPorMoeda($moeda);
        $db->atualizarMonitor($mid, $chatId, [
            'preco_alvo' => $precoAlvo,
            'moeda' => $moeda,
            'pais' => $pais,
            'idioma' => $idioma,
        ]);
        $db->atualizarEtapaCadastro($chatId, null, null);
        $precoFmt = number_format($precoAlvo, 2, '.', '');
        tgSend($token, $chatId, "✅ Preço-alvo atualizado para <b>{$precoFmt} {$moeda}</b> (histórico da rota preservado)!");
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }

    if ($etapa === 'editando_moeda') {
        $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
        $precoAlvo = (float)($rascunho['preco_alvo'] ?? 0);
        $moeda = parsearMoeda($texto);
        if ($moeda === null) {
            tgSend($token, $chatId, '❌ Não reconheci a moeda. Digite por exemplo: <code>reais</code>, <code>euros</code>, <code>dólares</code> ou <code>libras</code> (ou toque em um botão acima).');
            exit('OK');
        }
        [$pais, $idioma] = mercadoPorMoeda($moeda);
        $db->atualizarMonitor($mid, $chatId, [
            'preco_alvo' => $precoAlvo,
            'moeda' => $moeda,
            'pais' => $pais,
            'idioma' => $idioma,
        ]);
        $db->atualizarEtapaCadastro($chatId, null, null);
        $precoFmt = number_format($precoAlvo, 2, '.', '');
        tgSend($token, $chatId, "✅ Preço-alvo atualizado para <b>{$precoFmt} {$moeda}</b> (histórico da rota preservado)!");
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }

    if ($etapa === 'editando_margem') {
        $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
        $novaMargem = parsearMargemPct($texto);
        if ($novaMargem === null) {
            tgSend($token, $chatId, '❌ Informe um percentual entre <code>0</code> e <code>100</code> (ex: <code>15</code>, <code>25</code> ou <code>0</code> para retirar).');
            exit('OK');
        }
        $m = $db->obterMonitorDoUsuario($mid, $chatId);
        $db->atualizarMonitor($mid, $chatId, ['margem_aproximacao_pct' => $novaMargem]);
        $db->atualizarEtapaCadastro($chatId, null, null);
        $mStr = rtrim(rtrim(number_format($novaMargem, 1, '.', ''), '0'), '.');
        if ($m !== null && $novaMargem > 0) {
            $teto = number_format((float)$m['preco_alvo'] * (1 + $novaMargem / 100.0), 2, '.', '');
            tgSend($token, $chatId, "✅ Margem de aproximação atualizada para <b>{$mStr}%</b> (avisa até <b>{$teto} {$m['moeda']}</b>).");
        } else {
            tgSend($token, $chatId, '✅ Margem de aproximação <b>retirada (0%)</b>.');
        }
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }

    if ($etapa === 'editando_periodo') {
        $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
        $periodo = parsearPeriodo($texto);
        if ($periodo === null) {
            tgSend($token, $chatId, '❌ Período inválido ou no passado. Tente ex: <code>agosto a outubro 2027</code> ou <code>01/08/2027 a 31/10/2027</code>.');
            exit('OK');
        }
        [$dentroLimite, $dataMaxBr] = periodoDentroDoLimiteCompanhias($periodo[0]);
        if (!$dentroLimite) {
            tgSend(
                $token,
                $chatId,
                "❌ As companhias aéreas só liberam passagens com até ~11 meses de antecedência (atualmente até <b>{$dataMaxBr}</b>).\n"
                . 'Informe um período dentro desse prazo:'
            );
            exit('OK');
        }
        $db->atualizarMonitor($mid, $chatId, [
            'data_ida_inicio' => $periodo[0],
            'data_ida_fim' => $periodo[1],
        ]);
        $db->atualizarEtapaCadastro($chatId, null, null);
        tgSend($token, $chatId, "✅ Período atualizado para <b>{$periodo[0]} a {$periodo[1]}</b> (histórico da rota preservado)!");
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }

    if ($etapa === 'editando_duracao') {
        $mid = (int)($rascunho['edit_monitor_id'] ?? 0);
        $dur = parsearDuracao($texto);
        if ($dur === null) {
            tgSend($token, $chatId, '❌ Informe um número de dias entre 1 e 180 ou digite <code>somente ida</code>.');
            exit('OK');
        }
        $db->atualizarMonitor($mid, $chatId, ['duracao_dias' => $dur]);
        $db->atualizarEtapaCadastro($chatId, null, null);
        $durTxt = $dur > 0 ? "Ida e volta ({$dur} dias)" : 'Somente ida';
        tgSend($token, $chatId, "✅ Duração atualizada para <b>{$durTxt}</b> (histórico da rota preservado)!");
        enviarListaRotas($db, $token, $usuario, $maxRotasDefault);
        exit('OK');
    }

    // Etapas do cadastro guiado de nova rota
    if (in_array($etapa, ['aguardando_trajeto', 'aguardando_origem', 'escolhendo_origem'], true)) {
        // Caminho rápido: duas siglas IATA diretas (ex: GIG OPO)
        $parIata = parsearParIataDireto($texto);
        if ($parIata !== null) {
            $apOrig = buscarAeroportoPorIata($parIata[0]);
            $apDest = buscarAeroportoPorIata($parIata[1]);
            $rascunho['origem'] = $parIata[0];
            $rascunho['origem_rotulo'] = $apOrig ? "{$apOrig['city']} ({$parIata[0]})" : $parIata[0];
            $rascunho['destino'] = $parIata[1];
            $rascunho['destino_rotulo'] = $apDest ? "{$apDest['city']} ({$parIata[1]})" : $parIata[1];
            avancarParaPeriodo($db, $token, $chatId, $rascunho);
            exit('OK');
        }

        // Caminho por cidades juntas (ex: "Rio de Janeiro para Porto" ou "São Paulo -> Lisboa")
        $parTexto = separarOrigemDestinoTexto($texto);
        if ($parTexto !== null) {
            $rascunho['destino_texto_pendente'] = $parTexto[1];
            resolverEscolhaAeroporto($db, $token, $chatId, 'orig', $parTexto[0], $rascunho);
            exit('OK');
        }

        // Busca apenas origem (cidade ou sigla única)
        resolverEscolhaAeroporto($db, $token, $chatId, 'orig', $texto, $rascunho);
        exit('OK');
    }

    if (in_array($etapa, ['aguardando_destino', 'escolhendo_destino'], true)) {
        resolverEscolhaAeroporto($db, $token, $chatId, 'dest', $texto, $rascunho);
        exit('OK');
    }

    if ($etapa === 'aguardando_periodo') {
        $periodo = parsearPeriodo($texto);
        if ($periodo === null) {
            tgSend($token, $chatId, '❌ Não entendi o período (ou a data já passou). Tente ex: <code>agosto a outubro 2027</code> ou <code>01/08/2027 a 31/10/2027</code>.');
            exit('OK');
        }
        [$dentroLimite, $dataMaxBr] = periodoDentroDoLimiteCompanhias($periodo[0]);
        if (!$dentroLimite) {
            tgSend(
                $token,
                $chatId,
                "❌ As companhias aéreas só liberam passagens com até ~11 meses de antecedência (atualmente até <b>{$dataMaxBr}</b>).\n"
                . 'Informe um período dentro desse prazo:'
            );
            exit('OK');
        }
        $rascunho['data_ida_inicio'] = $periodo[0];
        $rascunho['data_ida_fim'] = $periodo[1];
        $db->atualizarEtapaCadastro($chatId, 'aguardando_duracao', $rascunho);
        tgSend(
            $token,
            $chatId,
            "✅ Período: <b>{$periodo[0]} a {$periodo[1]}</b>\n\n"
            . "🗓️ <b>Passo 3 de 5 — Ida e volta ou somente ida?</b>\n"
            . 'Toque em uma opção abaixo ou digite o número de dias da viagem (ou <code>somente ida</code>):',
            [
                'inline_keyboard' => [
                    [
                        ['text' => '7 dias', 'callback_data' => 'wiz:dur:7'],
                        ['text' => '10 dias', 'callback_data' => 'wiz:dur:10'],
                        ['text' => '15 dias', 'callback_data' => 'wiz:dur:15'],
                    ],
                    [
                        ['text' => '20 dias', 'callback_data' => 'wiz:dur:20'],
                        ['text' => 'Somente ida', 'callback_data' => 'wiz:dur:0'],
                    ],
                ],
            ]
        );
        exit('OK');
    }

    if ($etapa === 'aguardando_duracao') {
        $dur = parsearDuracao($texto);
        if ($dur === null) {
            tgSend($token, $chatId, '❌ Informe um número de dias entre 1 e 180 (ex: <code>15</code>) ou digite <code>somente ida</code>.');
            exit('OK');
        }
        avancarParaPreco($db, $token, $chatId, $rascunho, $dur);
        exit('OK');
    }

    if ($etapa === 'aguardando_preco') {
        $parsed = parsearPrecoEMoeda($texto);
        if ($parsed === null) {
            tgSend($token, $chatId, '❌ Informe um valor numérico válido, ex: <code>3500 reais</code>, <code>650 euros</code> ou apenas <code>3500</code>.');
            exit('OK');
        }
        [$precoAlvo, $moeda] = $parsed;
        if ($moeda === null) {
            pedirMoedaParaValor($db, $token, $chatId, 'aguardando_moeda', $rascunho, $precoAlvo);
            exit('OK');
        }
        avancarParaModoAlerta($db, $token, $chatId, $rascunho, $precoAlvo, $moeda, $relatorioDias);
        exit('OK');
    }

    if ($etapa === 'aguardando_moeda') {
        $moeda = parsearMoeda($texto);
        if ($moeda === null) {
            tgSend($token, $chatId, '❌ Não reconheci a moeda. Digite por exemplo: <code>reais</code>, <code>euros</code>, <code>dólares</code> ou <code>libras</code> (ou toque em um botão acima).');
            exit('OK');
        }
        avancarParaModoAlerta($db, $token, $chatId, $rascunho, (float)$rascunho['preco_alvo'], $moeda, $relatorioDias);
        exit('OK');
    }

    if ($etapa === 'aguardando_modo_alerta') {
        $norm = normalizarTexto($texto);
        $modo = (str_contains($norm, 'diar') || str_contains($norm, 'todo') || str_contains($norm, 'queda')) ? 'diario' : 'alvo';
        finalizarCriacaoRota($db, $config, $token, $usuario, $rascunho, $modo, $maxRotasDefault, $relatorioDias);
        exit('OK');
    }

    $rotas = $db->listarMonitoresUsuario($chatId);
    if (count($rotas) === 0) {
        iniciarCadastro($db, $token, $usuario, $maxRotasDefault);
    } else {
        enviarMenuPrincipal($db, $token, $usuario, $maxRotasDefault, $relatorioDias);
    }
}

echo 'OK';
