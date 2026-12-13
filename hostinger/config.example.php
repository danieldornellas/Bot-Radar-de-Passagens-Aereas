<?php
declare(strict_types=1);

/**
 * Modelo de configuração para a hospedagem Hostinger (Premium Web Hosting).
 * Copie este arquivo para `config.php` e preencha os segredos.
 * O arquivo `.htaccess` bloqueia o acesso HTTP direto a `config.php` e ao banco SQLite.
 */

return [
    // Token do bot obtido no @BotFather
    'telegram_bot_token' => 'SEU_TELEGRAM_BOT_TOKEN',

    // Seu Chat ID de administrador (quem aprova novos usuários)
    'admin_chat_id' => 'SEU_TELEGRAM_CHAT_ID',

    // Segredo aleatório usado no setWebhook (validado via header X-Telegram-Bot-Api-Secret-Token)
    'telegram_webhook_secret' => 'GERE_UM_SEGREDO_ALEATORIO_AQUI',

    // Segredo Bearer usado pelo GitHub Actions para consultar `api.php?action=monitores`
    'api_secret' => 'GERE_UM_TOKEN_API_ALEATORIO_AQUI',

    // Regras do bot
    'max_rotas_por_usuario' => 2,
    'relatorio_periodico_dias' => 3,
    'relatorio_manual_cooldown_min' => 15,

    // Disparo sob demanda (/relatorio) via GitHub Actions workflow_dispatch
    'github_repo' => 'SEU_USUARIO/SEU_REPOSITORIO',
    'github_workflow' => 'monitor.yml',
    'github_dispatch_token' => 'SEU_GITHUB_TOKEN_COM_PERMISSAO_ACTIONS',

    // Caminho do banco SQLite local na Hostinger
    'db_file' => __DIR__ . '/bot_state.sqlite',

    // Rota padrão inicial semeada para o administrador na primeira execução
    'rota_padrao_admin' => [
        'origem' => 'GRU',
        'destino' => 'LIS',
        'data_ida_inicio' => '2027-08-01',
        'data_ida_fim' => '2027-10-31',
        'duracao_dias' => 15,
        'intervalo_dias' => 7,
        'moeda' => 'BRL',
        'pais' => 'BR',
        'idioma' => 'pt-BR',
        'adultos' => 1,
        'classe' => 'economy',
        'preco_alvo' => 3500.00,
    ],
];
