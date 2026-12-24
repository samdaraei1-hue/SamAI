"""Send one clearly labeled test message to the connected Instagram broadcast channel."""
from __future__ import annotations

import re

import requests

from config import config
from credentials import apply_saved_credentials


TEST_MESSAGE = "پیام آزمایشی سام: اتصال ارسال خودکار به کانال بررسی شد."


def _request(method: str, url: str, *, params=None, data=None):
    response = requests.request(method, url, params=params, data=data, timeout=30)
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not response.ok or (isinstance(payload, dict) and payload.get("error")):
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        message = str(error.get("message") or "Meta request failed")
        for secret in (config.instagram_token, config.meta_app_secret):
            if secret:
                message = message.replace(secret, "[REDACTED]")
        message = re.sub(r"(?i)(access_token|authorization)\s*[=:]\s*[^&\s,;]+", r"\1=[REDACTED]", message)
        raise RuntimeError(
            f"Meta API failed (HTTP {response.status_code}, code {error.get('code')}, "
            f"subcode {error.get('error_subcode')}): {message[:300]}"
        )
    return payload


def main():
    apply_saved_credentials()
    if not config.instagram_token or not config.instagram_user_id:
        raise RuntimeError("Instagram account credentials are not configured")

    channels = _request(
        "GET",
        f"{config.graph_base}/{config.instagram_user_id}/broadcast_channels",
        params={"fields": "id,name", "limit": 100},
    ).get("data", [])
    if not channels:
        raise RuntimeError("Meta returned no broadcast channels for the connected Instagram account")
    if len(channels) != 1:
        labels = [f"{item.get('name') or '(unnamed)'} ({item.get('id')})" for item in channels]
        raise RuntimeError("Found multiple broadcast channels; refusing to send to an ambiguous target: " + ", ".join(labels))

    channel = channels[0]
    result = _request(
        "POST",
        f"{config.graph_base}/{channel['id']}/messages",
        data={"message": TEST_MESSAGE},
    )
    print(f"Broadcast test message accepted. channel={channel.get('name') or '(unnamed)'} message_id={result.get('id', 'unknown')}")


if __name__ == "__main__":
    main()
