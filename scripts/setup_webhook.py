"""Ativa e valida o Webhook do Telegram apontando para a hospedagem Hostinger."""

from __future__ import annotations

import argparse
import sys

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Registra o Telegram Webhook na Hostinger e testa a API de sincronização."
    )
    parser.add_argument("--token", required=True, help="TELEGRAM_BOT_TOKEN")
    parser.add_argument("--base-url", required=True, help="URL base na Hostinger (ex: https://seudominio.com/radar)")
    parser.add_argument("--webhook-secret", required=True, help="TELEGRAM_WEBHOOK_SECRET")
    parser.add_argument("--api-secret", required=True, help="API_SECRET da api.php")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    webhook_url = f"{base}/webhook.php"
    api_url = f"{base}/api.php"

    with httpx.Client(timeout=20) as client:
        # 1. Testa api.php?action=health na Hostinger
        print(f"[1/3] Testando {api_url}?action=health ...")
        r_health = client.get(
            api_url,
            params={"action": "health"},
            headers={"Authorization": f"Bearer {args.api_secret}", "X-API-Key": args.api_secret},
        )
        r_health.raise_for_status()
        print("      OK:", r_health.json())

        # 2. Registra setWebhook no Telegram
        print(f"[2/3] Registrando Webhook no Telegram -> {webhook_url} ...")
        r_set = client.post(
            f"https://api.telegram.org/bot{args.token}/setWebhook",
            json={
                "url": webhook_url,
                "secret_token": args.webhook_secret,
                "allowed_updates": ["message", "callback_query"],
                "drop_pending_updates": False,
            },
        )
        r_set.raise_for_status()
        print("      OK:", r_set.json())

        # 3. Confirma getWebhookInfo
        print("[3/3] Verificando getWebhookInfo ...")
        r_info = client.get(f"https://api.telegram.org/bot{args.token}/getWebhookInfo")
        r_info.raise_for_status()
        info = r_info.json().get("result", {})
        print("      URL ativa:", info.get("url"))
        print("      Erros pendentes:", info.get("last_error_message") or "Nenhum")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
