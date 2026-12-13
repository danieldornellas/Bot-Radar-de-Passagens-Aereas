# ✈️ Radar de Passagens Aéreas (`v2.3.0`)

![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
![PHP](https://img.shields.io/badge/PHP-8.1%2B-777BB4?logo=php&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-3-003B57?logo=sqlite&logoColor=white)
![Telegram Bot API](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?logo=telegram&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-CI%2FCD-2088FF?logo=githubactions&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

Sistema completo e **multiusuário** para monitoramento automático de preços de passagens aéreas com **bot interativo no Telegram**, **aprovação pelo administrador**, **varredura automática 2x ao dia na nuvem (GitHub Actions)**, **relatórios periódicos**, **alertas com margem de aproximação** e **gráficos de evolução histórica de preços**.

> **Zero dados sensíveis no código:** este repositório foi estruturado para qualquer pessoa clonar, preencher suas próprias credenciais (bot do Telegram, hospedagem PHP opcional e GitHub Secrets) e ter seu próprio radar funcionando gratuitamente.

---

## ✨ Funcionalidades Principais

- **🤖 Bot Multiusuário com Controle de Acesso (Admin Gatekeeper):**
  - Novos usuários que chamam o bot entram em fila de aprovação e o **administrador recebe notificação com botões `✅ Aprovar` e `❌ Recusar`**.
  - Painel `/usuarios` para listar usuários, ver cotas e revogar acesso a qualquer momento.
  - Limite inicial configurável (padrão: **2 rotas por usuário**) com botão para o usuário solicitar **`+2 rotas extras`** diretamente ao administrador.
- **🌍 Busca Inteligente de Aeroportos (3.266 aeroportos mundiais):**
  - Aceita siglas IATA (`GRU LIS`, `GIG, OPO`), nomes de cidades (`Rio de Janeiro para Porto`), nomes de países (`China`, `Portugal`) ou busca passo a passo.
  - Desambiguação automática para **cidades com múltiplos aeroportos** (ex: São Paulo → `GRU`/`CGH`/`VCP`, Rio → `GIG`/`SDU`, Londres → `LHR`/`LGW`/`STN`/`LTN`/`LCY`) e **nomes repetidos em países/estados diferentes** (ex: `Santiago` — Chile, Espanha ou Rep. Dominicana).
- **✏️ Edição sem Perda de Histórico:**
  - Alteração de preço-alvo, moeda, datas, duração, margem de aproximação e frequência de alertas sem apagar a rota e preservando todo o histórico coletado.
- **💱 Moeda e Localização Fixas:**
  - Suporta moeda por nome ou sigla (`reais`, `euros`, `dólares`, `libras`, `BRL`, `EUR`, `USD`, `GBP`, etc.), perguntando ao usuário quando omitida.
  - Fixa `curr`, `gl` e `hl` em todas as consultas ao Google Flights para evitar distorções artificiais por geolocalização.
- **🔥 Margem de Aproximação + Frequência Personalizável:**
  - **Margem padrão de 20%** (ajustável ou removível para `0%`): avisa mesmo se o preço chegar próximo do valor-alvo, sem repetir spam quando o valor permanece estável.
  - Escolha entre **apenas alvo/margem** (evita ruído diário) ou **acompanhamento diário** (qualquer queda de preço).
- **📊 Relatórios Ricos + Gráficos PNG (`matplotlib`):**
  - **Relatório automático a cada 3 dias** (e sob demanda via `/relatorio`) com emojis visuais de tendência (`🟢📉` queda, `🔴📈` alta, `➖` estável), **tempo total de voo**, **tempo e local exato de cada escala** (ex: `⏱ 16h45m | 🛫 1 escala (2h35m em FRA (Frankfurt))`) e links diretos.
  - **Gráfico de evolução de preços a cada 15 dias** (e sob demanda via `/grafico`, exigindo mínimo de 7 dias de histórico).
- **⚡ Arquitetura Híbrida de Custo Zero:**
  - **Webhook PHP em hospedagem compartilhada** (Hostinger, cPanel, etc.) para resposta em **< 1 segundo** no Telegram.
  - **GitHub Actions** 2x/dia (08:00 e 20:00) para rodar o motor Python (`fast-flights` + `matplotlib`), com cache de janelas repetidas entre usuários e persistência automática do histórico SQLite.
  - *Sem hospedagem PHP?* Também funciona **100% no GitHub Actions** via polling periódico (`bot_mensagens.yml`) ou em tempo real localmente (`python bot_handler.py --polling`).

---

## 🏗️ Arquitetura

```mermaid
flowchart LR
    U["Usuários / Admin (Telegram)"] <-->|"Webhook HTTPS (< 1s)"| H["Hospedagem PHP (hostinger/)"]
    H --- SDB[("bot_state.sqlite\nUsuários e Rotas")]
    H -->|"workflow_dispatch\n(/relatorio, /grafico, nova rota)"| GHA["GitHub Actions (Python)"]
    GHA -->|"GET api.php (Bearer Token)"| H
    GHA -->|"fast-flights (curr/gl/hl fixos)"| GF["Google Flights"]
    GHA --- HDB[("historico_voos.db\nSérie Histórica")]
    GHA -->|"Alertas, Relatórios 3d e Gráficos 15d"| U
```

### Estrutura do Projeto

```text
├── config.py                     # Configurações centralizadas (.env), versão e logging rotativo
├── scraper.py                    # Coleta Google Flights (fast-flights) + SerpAPI opcional + escalas/tempos
├── database.py                   # Persistência SQLite (histórico, usuários, monitores e sincronização remota)
├── notifier.py                   # Regras de alerta (alvo, margem 20%, modo diário) + Telegram/SMTP + sendPhoto
├── charts.py                     # Geração de gráficos PNG de evolução histórica (matplotlib)
├── bot_handler.py                # Bot Telegram em Python (--once para Actions ou --polling em tempo real)
├── main.py                       # Orquestrador CLI multiusuário com cache de consultas e filtros
├── run_monitor.bat               # Wrapper pronto para Windows Task Scheduler
├── requirements.txt              # Dependências Python
├── .env.example                  # Modelo de variáveis de ambiente
├── hostinger/                    # Pacote leve em PHP 8+ (zero dependências externas) para Webhook < 1s
│   ├── .htaccess                 # Bloqueia acesso HTTP direto a config.php, db.php, airports.json e .sqlite
│   ├── config.example.php        # Modelo de configuração do servidor PHP
│   ├── db.php                    # Camada PDO SQLite com auto-migração
│   ├── webhook.php               # Webhook HTTPS do Telegram com validação de secret token
│   ├── api.php                   # API REST protegida por Bearer Token para o GitHub Actions
│   └── airports.json             # Base offline com 3.266 aeroportos comerciais do mundo
├── scripts/
│   └── setup_webhook.py          # Script para validar api.php e registrar o Webhook no Telegram
└── .github/workflows/
    ├── monitor.yml               # Varredura automática 2x/dia (08:00 e 20:00 BRT) + sob demanda
    └── bot_mensagens.yml         # Polling opcional (para quem rodar 100% no GitHub sem hospedagem PHP)
```

---

## 🚀 Passo a Passo: Como Criar Seu Próprio Bot

### 1. Criar o Bot no Telegram e Descobrir Seu `CHAT_ID`

1. No Telegram, abra conversa com **[@BotFather](https://t.me/BotFather)**, envie `/newbot`, escolha um nome e um `@username` e copie o **`TELEGRAM_BOT_TOKEN`** gerado.
2. Abra o seu novo bot no Telegram e envie `/start` ou `oi`.
3. Acesse no navegador `https://api.telegram.org/bot<SEU_TOKEN>/getUpdates` (substituindo `<SEU_TOKEN>`) e copie o número em `"chat": {"id": ...}` — esse é o seu **`TELEGRAM_CHAT_ID`** (que também será o seu `ADMIN_CHAT_ID`).

---

### 2. Clonar o Projeto e Testar Localmente

```bash
git clone https://github.com/SEU_USUARIO/SEU_REPOSITORIO.git
cd SEU_REPOSITORIO

python -m venv venv
# Windows (PowerShell):
.\venv\Scripts\Activate.ps1
# Linux / macOS:
source venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Edite o `.env` com seu `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` e rota desejada, e valide com:

```bash
# Simulação sem internet (valida SQLite, logs e regras)
python main.py --dry-run

# Consulta real ao vivo
python main.py

# Testar o bot interativo em tempo real no seu terminal
python bot_handler.py --polling
```

---

### 3. Configurar o GitHub Actions (Varredura Automática 2x/dia)

1. Crie um repositório **privado** na sua conta do GitHub (recomendado para manter seu histórico `historico_voos.db` privado) e suba este projeto.
2. Vá em **Settings → Actions → General → Workflow permissions**, marque **Read and write permissions** e salve (necessário para o workflow atualizar `historico_voos.db`).
3. Vá em **Settings → Secrets and variables → Actions → Secrets** e cadastre:

| Secret | Obrigatório | Descrição |
| :--- | :---: | :--- |
| `TELEGRAM_BOT_TOKEN` | Sim | Token gerado pelo `@BotFather` |
| `TELEGRAM_CHAT_ID` | Sim | Seu Chat ID de administrador |
| `HOSTINGER_API_URL` | Se usar Webhook PHP | Ex: `https://seudominio.com/radar/api.php` |
| `HOSTINGER_API_SECRET` | Se usar Webhook PHP | Mesmo `api_secret` colocado no `hostinger/config.php` |
| `SERPAPI_API_KEY` | Opcional | Apenas se optar por `SCRAPER_PROVIDER=serpapi` |

4. Em **Settings → Secrets and variables → Actions → Variables**, crie `ATIVAR_MONITOR` com valor `true` para habilitar o agendamento automático das 08:00 e 20:00 (essa trava evita que forks ou repositórios de portfólio disparem buscas acidentais antes da configuração). Se optar por rodar sem hospedagem PHP, crie também `ATIVAR_BOT_POLLING` = `true`. Você também pode personalizar `ORIGEM`, `DESTINO`, `PRECO_ALVO`, `RELATORIO_PERIODICO_DIAS`, `GRAFICO_PERIODICO_DIAS`, `MAX_ROTAS_POR_USUARIO`, etc.
5. O horário padrão em `.github/workflows/monitor.yml` é `cron: "0 11,23 * * *"` (**08:00 e 20:00 no horário de Brasília, UTC-3**). Ajuste para o seu fuso se necessário (ex: `"0 8,20 * * *"` para UTC/Lisboa no inverno).

---

### 4. Hospedar o Webhook PHP (Resposta em < 1 segundo — Opcional)

Se você possui qualquer hospedagem web com **PHP 8.1+, PDO SQLite, cURL e HTTPS** (Hostinger, cPanel, etc.):

1. Copie `hostinger/config.example.php` para `hostinger/config.php` *(este arquivo é ignorado pelo `.gitignore` — nunca faça commit dele!)*.
2. Gere dois segredos aleatórios seguros:
   ```bash
   python -c "import secrets; print('WEBHOOK_SECRET:', secrets.token_urlsafe(32)); print('API_SECRET:', secrets.token_urlsafe(32))"
   ```
3. *(Para `/relatorio`, `/grafico` e relatório inicial funcionarem na hora)* Crie no GitHub um **Fine-Grained Personal Access Token** em **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens** com acesso **somente ao seu repositório** e permissão **`Actions: Read and write`**, e cole em `github_dispatch_token` no `hostinger/config.php`.
4. Preencha `hostinger/config.php` com:
   - `telegram_bot_token`
   - `admin_chat_id`
   - `telegram_webhook_secret`
   - `api_secret`
   - `github_repo` (ex: `SEU_USUARIO/SEU_REPOSITORIO`) e `github_dispatch_token`
5. Crie uma pasta no servidor (ex: `public_html/radar/`) e envie os 6 arquivos:
   - `.htaccess` *(bloqueia acesso público a `config.php`, `db.php`, `airports.json` e `.sqlite`)*
   - `config.php`
   - `db.php`
   - `api.php`
   - `webhook.php`
   - `airports.json`
6. Ative o Webhook no Telegram e valide a API com um único comando:
   ```bash
   python scripts/setup_webhook.py \
     --token "SEU_TELEGRAM_BOT_TOKEN" \
     --base-url "https://seudominio.com/radar" \
     --webhook-secret "SEU_WEBHOOK_SECRET" \
     --api-secret "SEU_API_SECRET"
   ```
7. Cadastre `HOSTINGER_API_URL` (`https://seudominio.com/radar/api.php`) e `HOSTINGER_API_SECRET` nos Secrets do GitHub Actions e desative o workflow `bot_mensagens.yml` (na aba **Actions**), pois o Webhook substitui o polling.

> **Não tem hospedagem PHP?** Sem problemas! Basta deixar `HOSTINGER_API_URL` vazio nos Secrets do GitHub — o workflow `.github/workflows/bot_mensagens.yml` processará as mensagens do Telegram automaticamente a cada 30 minutos dentro da cota gratuita do GitHub Actions (ou rode `python bot_handler.py --polling` no seu PC/VPS para resposta instantânea).

---

### 5. Agendamento Local Alternativo (Windows ou Linux/macOS)

- **Windows Task Scheduler:** Use o script `run_monitor.bat` incluído no projeto:
  ```powershell
  $script = "$PWD\run_monitor.bat"
  $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$script`"" -WorkingDirectory "$PWD"
  $t1 = New-ScheduledTaskTrigger -Daily -At "08:00"
  $t2 = New-ScheduledTaskTrigger -Daily -At "20:00"
  Register-ScheduledTask -TaskName "RadarPassagensAereas" -Action $action -Trigger @($t1, $t2) -Force
  ```
- **Linux / macOS (`cron`):**
  ```cron
  0 8,20 * * * cd /caminho/para/projeto && /caminho/para/projeto/venv/bin/python main.py >> logs/cron.log 2>&1
  ```

---

## 💬 Comandos do Bot no Telegram

| Comando | Quem pode usar | Descrição |
| :--- | :--- | :--- |
| `/start` | Todos (aprovados) | Abre o menu principal e exibe a versão atual |
| `/nova` | Aprovados | Inicia o cadastro guiado de rota (sigla, cidade ou país) |
| `/minhas` | Aprovados | Lista, edita, pausa, retoma ou remove suas rotas |
| `/relatorio` | Aprovados | Dispara relatório ao vivo sob demanda |
| `/grafico` | Aprovados | Gera gráfico PNG de evolução (mín. 7 dias de histórico) |
| `/versao` | Aprovados | Exibe a versão atual e resumo dos recursos |
| `/cancelar` | Aprovados | Cancela qualquer cadastro/edição em andamento |
| `/usuarios` | Apenas Admin | Lista usuários, cotas e botões para aprovar, liberar +2 rotas ou revogar |

---

## 🔒 Boas Práticas de Segurança Adotadas

- Credenciais isoladas via `.env`, GitHub Secrets e `hostinger/config.php` (todos bloqueados no `.gitignore`).
- Proteção `.htaccess` negando HTTP `403` para arquivos de configuração, banco SQLite e base interna de aeroportos.
- Validação criptográfica (`hash_equals`) do header `X-Telegram-Bot-Api-Secret-Token` no Webhook e de `Authorization: Bearer` na API de sincronização.
- Controle de acesso por aprovação explícita do administrador + rate limit (cooldown) em pedidos sob demanda de relatórios e gráficos.

---

## 📄 Licença

Distribuído sob a licença **MIT**. Consulte o arquivo [`LICENSE`](./LICENSE) para mais detalhes.
