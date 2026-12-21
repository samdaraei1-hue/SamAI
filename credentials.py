"""Encrypted storage for provider credentials shared through Supabase."""
from __future__ import annotations

import base64
import os
from typing import Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import config
from database import db

_PREFIX = "encrypted_credential:"
_FIELDS = {
    "instagram_access_token": "instagram_token",
    "instagram_user_id": "instagram_user_id",
    "facebook_page_id": "facebook_page_id",
    "facebook_page_access_token": "facebook_page_access_token",
    "meta_app_secret": "meta_app_secret",
    "meta_webhook_verify_token": "meta_webhook_verify_token",
    "gemini_api_key": "gemini_api_key",
    "gemini_api_key_backup": "gemini_api_key_backup",
}


def _cipher() -> AESGCM:
    encoded = os.getenv("SAMAI_CREDENTIALS_MASTER_KEY", "").strip()
    if not encoded:
        raise RuntimeError("SAMAI_CREDENTIALS_MASTER_KEY is not configured")
    try:
        key = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        key = b""
    if len(key) != 32:
        raise RuntimeError("SAMAI_CREDENTIALS_MASTER_KEY must be a URL-safe base64 encoded 32-byte key")
    return AESGCM(key)


def encryption_key_ready() -> bool:
    try:
        _cipher()
        return True
    except RuntimeError:
        return False


def _encrypt(name: str, value: str) -> str:
    import secrets
    nonce = secrets.token_bytes(12)
    ciphertext = _cipher().encrypt(nonce, value.encode("utf-8"), name.encode("utf-8"))
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def _decrypt(name: str, value: str) -> str:
    raw = base64.urlsafe_b64decode(value.encode("ascii"))
    return _cipher().decrypt(raw[:12], raw[12:], name.encode("utf-8")).decode("utf-8")


def _stored() -> dict[str, str]:
    settings = db.get_settings()
    result = {}
    for field in _FIELDS:
        encrypted = settings.get(_PREFIX + field)
        if encrypted:
            result[field] = _decrypt(field, encrypted)
    return result


def apply_saved_credentials() -> None:
    """Apply decrypted shared credentials to the runtime config, if configured."""
    settings = db.get_settings()
    if not any(settings.get(_PREFIX + field) for field in _FIELDS):
        return
    values = _stored()
    for field, attr in _FIELDS.items():
        if field in values:
            setattr(config, attr, values[field])


def credential_status() -> dict[str, bool]:
    settings = db.get_settings()
    return {
        field: bool(settings.get(_PREFIX + field) or getattr(config, attr, ""))
        for field, attr in _FIELDS.items()
    }


def save_credentials(values: Mapping[str, str], clear: list[str] | None = None) -> dict[str, bool]:
    unknown = set(values) - set(_FIELDS)
    clear_set = set(clear or [])
    if unknown or clear_set - set(_FIELDS):
        raise ValueError("Unknown credential field")
    if not encryption_key_ready():
        raise RuntimeError("Credential encryption is not configured")
    changes = {}
    for field, value in values.items():
        if not isinstance(value, str) or len(value) > 10000:
            raise ValueError(f"Invalid value for {field}")
        value = value.strip()
        if value:
            changes[_PREFIX + field] = _encrypt(field, value)
    for field in clear_set:
        changes[_PREFIX + field] = ""
    if changes:
        db.save_settings(changes)

    # Environment variables remain a fallback until the corresponding field is
    # entered in the dashboard. Clearing a dashboard value returns to that fallback.
    applied = _stored()
    for field, attr in _FIELDS.items():
        if field in applied:
            setattr(config, attr, applied[field])
        elif field in clear_set:
            env_names = {
                "instagram_access_token": "INSTAGRAM_ACCESS_TOKEN",
                "instagram_user_id": "INSTAGRAM_USER_ID",
                "facebook_page_id": "FACEBOOK_PAGE_ID",
                "facebook_page_access_token": "FACEBOOK_PAGE_ACCESS_TOKEN",
                "meta_app_secret": "META_APP_SECRET",
                "meta_webhook_verify_token": "META_WEBHOOK_VERIFY_TOKEN",
                "gemini_api_key": "GEMINI_API_KEY",
                "gemini_api_key_backup": "GEMINI_API_KEY_BACKUP",
            }
            setattr(config, attr, os.getenv(env_names[field], "").strip())
    return credential_status()
