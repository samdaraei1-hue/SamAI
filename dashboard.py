from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone

import requests

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from config import ROOT, config
from credentials import apply_saved_credentials, credential_status, encryption_key_ready, save_credentials
from database import db, normalize_timestamp
from worker import worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = FastAPI(title="SamAI", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def _trusted_instagram_media_url(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host.endswith((".cdninstagram.com", ".fbcdn.net", ".fbsbx.com"))


def _sniff_audio_mime(data):
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"#!AMR"):
        return "audio/amr"
    if len(data) >= 2 and data[0] == 0xFF and data[1] in (0xF1, 0xF9):
        return "audio/aac"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    return None


def _download_instagram_audio(url):
    current_url = url
    response = None
    for _ in range(6):
        if not _trusted_instagram_media_url(current_url):
            raise HTTPException(422, "Instagram audio URL redirected to an untrusted host")
        response = requests.get(current_url, timeout=(5, 15), stream=True, allow_redirects=False)
        if response.status_code not in {301, 302, 303, 307, 308}:
            break
        location = response.headers.get("location")
        response.close()
        if not location:
            raise requests.RequestException("Instagram attachment redirect has no target")
        current_url = urljoin(current_url, location)
    else:
        raise requests.RequestException("Too many redirects for Instagram attachment")

    try:
        response.raise_for_status()
        chunks, size = [], 0
        for chunk in response.iter_content(64 * 1024):
            if not chunk:
                continue
            size += len(chunk)
            if size > 20 * 1024 * 1024:
                raise HTTPException(413, "Audio attachment exceeds the 20 MB draft limit")
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data:
            raise requests.RequestException("Instagram returned an empty audio attachment")
        declared_mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        mime = declared_mime if declared_mime.startswith("audio/") else _sniff_audio_mime(data)
        if not mime:
            raise HTTPException(422, "Instagram attachment is not a recognized audio format")
        return data, mime
    finally:
        response.close()


@app.middleware("http")
async def protect_api(request: Request, call_next):
    path = request.url.path
    if path == "/webhooks/instagram":
        return await call_next(request)
    if path.startswith("/api/"):
        if path == "/api/internal/worker/cycle":
            expected = config.worker_shared_secret
        else:
            expected = config.dashboard_api_key
        if not expected:
            return JSONResponse({"detail": "API authentication is not configured"}, status_code=503)
        provided = request.headers.get("authorization", "")
        if not provided.startswith("Bearer ") or not hmac.compare_digest(provided[7:], expected):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)

saved = db.get_settings()
if saved:
    try: config.update(saved)
    except ValueError: pass
apply_saved_credentials()
if saved.get("comment_cutoff_date"):
    config.comment_cutoff_date = saved["comment_cutoff_date"]
else:
    db.save_settings({"comment_cutoff_date": config.comment_cutoff_date})


def valid_meta_signature(raw: bytes, supplied: str, app_secret: str) -> bool:
    if not supplied.startswith("sha256=") or not app_secret:
        return False
    expected = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(supplied, expected)


def parse_instagram_comment_events(payload: dict, expected_user_id: str):
    if not isinstance(payload, dict) or payload.get("object") != "instagram":
        return []
    events = []
    for entry in payload.get("entry", []):
        owner_id = str(entry.get("id") or "")
        if expected_user_id and owner_id != expected_user_id:
            continue
        event_time = entry.get("time")
        timestamp = None
        if isinstance(event_time, (int, float)):
            from datetime import datetime, timezone
            # Instagram message webhooks can express entry.time in milliseconds,
            # while other Instagram events use Unix seconds.
            if abs(event_time) >= 100_000_000_000:
                event_time /= 1000
            try:
                timestamp = datetime.fromtimestamp(event_time, timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                timestamp = None
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value") or {}
            comment_id = value.get("id")
            media = value.get("media") or {}
            media_id = media.get("id") or value.get("media_id")
            if not comment_id or not media_id:
                continue
            events.append({
                "comment_id": str(comment_id), "media_id": str(media_id),
                "parent_comment_id": str(value["parent_id"]) if value.get("parent_id") else None,
                "text": str(value.get("text") or ""), "event_timestamp": timestamp,
            })
    return events


def parse_instagram_message_events(payload: dict, expected_user_id: str):
    """Extract inbound Instagram DMs; ignore echoes and messages sent by the owner."""
    if not isinstance(payload, dict) or payload.get("object") != "instagram":
        return []
    events = []
    for entry in payload.get("entry", []):
        owner_id = str(entry.get("id") or "")
        if expected_user_id and owner_id != expected_user_id:
            continue
        for event in entry.get("messaging", []):
            if event.get("reaction") or event.get("message_reaction"):
                continue
            message = event.get("message") or {}
            if message.get("reaction") or message.get("is_deleted"):
                continue
            sender = str((event.get("sender") or {}).get("id") or "")
            recipient = str((event.get("recipient") or {}).get("id") or owner_id)
            if not message.get("mid") or not sender or message.get("is_echo") or sender == expected_user_id:
                continue
            text = str(message.get("text") or "")[:10000]
            if _reaction_only(text):
                continue
            attachments = []
            for item in message.get("attachments", []) or []:
                payload_data = item.get("payload") or {}
                attachments.append({
                    "type": str(item.get("type") or "file")[:30],
                    "url": str(payload_data.get("url") or "")[:2000],
                    "mime_type": str(payload_data.get("mime_type") or "")[:100],
                })
            reply_to_story = (message.get("reply_to") or {}).get("story")
            if reply_to_story:
                if not text:
                    continue
                attachments.append({
                    "type": "story_context",
                    "url": str(reply_to_story.get("url") or "")[:2000],
                    "mime_type": "",
                })
            event_time = event.get("timestamp")
            timestamp = None
            if isinstance(event_time, (int, float)):
                from datetime import datetime, timezone
                timestamp = datetime.fromtimestamp(event_time / 1000, timezone.utc).isoformat()
            events.append({
                "id": str(message["mid"]), "sender_id": sender, "recipient_id": recipient,
                "text": text,
                "attachments": attachments, "event_timestamp": timestamp,
            })
    return events


def _reaction_only(text):
    if not text or not text.strip():
        return False
    without_emoji = re.sub(
        r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0E\uFE0F\u200D\u20E3\U000E0020-\U000E007F\s]",
        "", text,
    )
    return not without_emoji


def _dm_opt_out_requested(text):
    value = (text or "").lower().strip()
    if not value:
        return False
    persian = bool(re.search(r"(?:هوش\s*مصنوعی|ربات|چت\s*بات|\bai\b)", value))
    persian_request = bool(re.search(
        r"(?:جواب\s*نده|پاسخ\s*نده|با\s*خودت\s*(?:حرف|صحبت)\s*(?:بزنم|کنم)|"
        r"خودت\s*(?:جواب|پاسخ)\s*بده|نمی\s*خوام.*(?:ربات|هوش|ai)|"
        r"دیگه.*(?:ربات|هوش|ai).*(?:جواب|پاسخ)|با\s*خودم\s*صحبت)", value,
    ))
    if persian and persian_request:
        return True
    plain = re.sub(r"[^a-z0-9äöüß]+", " ", value)
    plain = plain.replace("don't", "do not")
    if re.search(r"\b(?:stop|do not|no longer|no|without|not)\b.{0,45}\b(?:ai|bot|assistant)\b", plain):
        return True
    if re.search(r"\b(?:ai|bot|assistant)\b.{0,45}\b(?:stop|do not|no longer|no|without|not)\b", plain):
        return True
    if re.search(r"\b(?:i want|i would like|let me)\b.{0,50}\b(?:talk|speak)\b.{0,30}\b(?:human|person|you yourself|you directly)\b", plain):
        return True
    if re.search(r"\b(?:keine?|ohne)\b.{0,30}\b(?:ki|künstliche intelligenz|ai|bot)\b", plain):
        return True
    if re.search(r"\b(?:ich möchte|ich will)\b.{0,40}\b(?:mit dir selbst|ohne ki|ohne ai)\b.{0,30}\b(?:reden|sprechen)\b", plain):
        return True
    tokens = set(plain.split())
    has_ai = bool(tokens & {"ai", "bot", "robot"})
    finglish_request = bool(re.search(
        r"(?:javab\s*nade|pasokh\s*nade|nemikham|dige\s*(?:javab|pasokh)|"
        r"ba\s*khodet.*(?:harf|sohbat).*bezanam|khodet\s*(?:javab|pasokh)\s*bede)", plain,
    ))
    return has_ai and finglish_request


@app.get("/", response_class=HTMLResponse)
def home():
    return (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


@app.get("/comments", response_class=HTMLResponse)
def comments_page():
    return (ROOT / "templates" / "comments.html").read_text(encoding="utf-8")


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy():
    return (ROOT / "templates" / "privacy.html").read_text(encoding="utf-8")


@app.get("/api/status")
def status():
    apply_saved_credentials()
    worker_status = worker.status()
    saved_settings = db.get_settings()
    return {"worker": worker_status, "settings": config.public(), "usage_today": db.usage_today(),
            "instagram_api_requests_today": db.instagram_api_requests_today(),
            "meta_circuit": {"open": bool(saved_settings.get("meta_circuit_open")),
                             "reason": saved_settings.get("meta_circuit_reason"),
                             "opened_at": saved_settings.get("meta_circuit_opened_at")},
            "webhooks_ready": bool(config.meta_app_secret and config.meta_webhook_verify_token),
            "worker_auth_ready": bool(config.worker_shared_secret),
            "dashboard_auth_ready": bool(config.dashboard_api_key),
            "credentials": credential_status(),
            "credentials_encryption_ready": encryption_key_ready(),
            "dm_audio_send_ready": bool(config.facebook_page_id and config.facebook_page_access_token),
            "ready": bool(config.instagram_token and config.instagram_user_id and config.gemini_api_key)}


@app.get("/webhooks/instagram")
def verify_instagram_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
):
    apply_saved_credentials()
    if not config.meta_webhook_verify_token:
        raise HTTPException(503, "Meta webhook verification is not configured")
    if mode == "subscribe" and verify_token and hmac.compare_digest(verify_token, config.meta_webhook_verify_token):
        return Response(content=challenge or "", media_type="text/plain")
    raise HTTPException(403, "Webhook verification failed")


@app.post("/webhooks/instagram")
async def receive_instagram_webhook(request: Request, background_tasks: BackgroundTasks):
    apply_saved_credentials()
    if not config.meta_app_secret:
        raise HTTPException(503, "Meta webhook signature verification is not configured")
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 1_000_000:
        raise HTTPException(413, "Webhook payload too large")
    raw = await request.body()
    if len(raw) > 1_000_000:
        raise HTTPException(413, "Webhook payload too large")
    supplied = request.headers.get("x-hub-signature-256", "")
    if not valid_meta_signature(raw, supplied, config.meta_app_secret):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        raise HTTPException(400, "Invalid JSON payload") from None
    events = parse_instagram_comment_events(payload, config.instagram_user_id)
    messages = parse_instagram_message_events(payload, config.instagram_user_id)
    inserted = db.enqueue_webhook_events(events)
    new_message_ids = db.enqueue_direct_messages(messages)
    for message_id in new_message_ids:
        background_tasks.add_task(_prepare_dm_in_background, message_id)
    return {"received": inserted, "messages_received": len(messages), "drafts_queued": len(new_message_ids)}


def _prepare_dm_in_background(message_id: str):
    """Debounce rapid bubbles and serialize generation for each sender."""
    time.sleep(4)
    trigger = db.get_direct_message(message_id)
    if not trigger or trigger.get("status") != "received":
        return
    sender_id = trigger["sender_id"]
    with db.direct_message_sender_lock(sender_id, wait_seconds=120, lease_seconds=300) as acquired:
        if acquired:
            _prepare_dm_burst_locked(message_id)


def _prepare_dm_burst_locked(message_id: str):
    from think_tank import think_tank

    trigger = db.get_direct_message(message_id)
    if not trigger or trigger.get("status") != "received":
        return
    sender_id = trigger["sender_id"]
    pending = db.pending_direct_message_batch(message_id, quiet_seconds=5, window_seconds=30, limit=10)
    if not pending:
        return
    pending_ids = [str(item["id"]) for item in pending]
    sender_mode = db.get_dm_sender_mode(sender_id)
    if sender_mode == "ignore":
        db.ignore_direct_message_batch(sender_id, pending_ids)
        return
    if any(_dm_opt_out_requested(item.get("text") or "") for item in pending):
        db.set_dm_sender_mode(sender_id, "ignore")
        db.ignore_direct_message_batch(sender_id, pending_ids)
        logging.getLogger("samai.dm").info("AI auto-replies disabled by an explicit request in this chat")
        return
    batch = db.claim_direct_message_batch(sender_id, [item["id"] for item in pending])
    if not batch:
        return
    batch_ids = [str(item["id"]) for item in batch]
    primary = batch[-1]
    primary["batch_message_ids"] = batch_ids
    batch_messages = [{
        "text": item.get("text") or "",
        "attachments": item.get("attachments") or [],
    } for item in batch]
    visible_lines = []
    audio_parts = []
    try:
        # Fetch a display name only when close-friend wording needs automatic
        # gender detection. The sender profile is cached for one day.
        if sender_mode == "close_friends" and db.get_dm_sender_gender(sender_id) == "auto":
            _dm_sender_profile(sender_id)
        for index, item in enumerate(batch_messages, 1):
            text = (item.get("text") or "").strip()
            audio_files = [file for file in item["attachments"] if str(file.get("type", "")).lower() == "audio"]
            other_files = [file for file in item["attachments"] if str(file.get("type", "")).lower() != "audio"]
            if text:
                visible_lines.append(f"{index}. {text}")
            elif audio_files:
                visible_lines.append(f"{index}. [Audio attachment]")
            elif other_files:
                visible_lines.append(f"{index}. [Media attachment]")
            for audio in audio_files:
                url = audio.get("url") or ""
                if not _trusted_instagram_media_url(url):
                    raise HTTPException(422, "Instagram audio attachment URL is unavailable or not trusted")
                audio_data, audio_mime = _download_instagram_audio(url)
                audio_parts.append({"data": audio_data, "mime_type": audio_mime})

        combined_text = "\n".join(visible_lines) or "[Media attachment]"
        primary["batch_messages"] = batch_messages
        primary["text"] = combined_text
        if db.has_newer_pending_direct_messages(sender_id, batch_ids):
            db.release_direct_message_batch(batch_ids)
            return
        reply = think_tank.draft_direct_message(primary, audio_data=audio_parts or None)
        # If another bubble arrived while Gemini was working, release this burst
        # so the next quiet-window pass can answer everything together.
        if db.has_newer_pending_direct_messages(sender_id, batch_ids):
            db.release_direct_message_batch(batch_ids)
            return
        db.save_direct_message_batch(batch_ids, primary["id"], combined_text, reply)
        if db.get_dm_sender_mode(sender_id) == "ignore":
            db.update_direct_message(primary["id"], status="ignored_by_chat")
        elif db.get_dm_sender_mode(sender_id) in {"auto", "close_friends"}:
            _send_direct_message_text(primary["id"])
    except HTTPException as exc:
        logging.getLogger("samai.dm").warning("DM burst task did not complete (HTTP %s)", exc.status_code)
        db.release_direct_message_batch(batch_ids)
        failed_status = "unsupported" if exc.status_code == 422 else "error"
        for item_id in batch_ids:
            db.update_direct_message(item_id, status=failed_status)
    except Exception as exc:
        logging.getLogger("samai.dm").warning("DM burst processing could not complete (%s)", type(exc).__name__)
        db.release_direct_message_batch(batch_ids)
        for item_id in batch_ids:
            db.update_direct_message(item_id, status="error")


def _send_direct_message_text(message_id: str):
    if not config.facebook_page_id or not config.facebook_page_access_token:
        db.update_direct_message(message_id, status="text_send_error")
        return {"sent": False}
    message = db.get_direct_message(message_id)
    if not message or not message.get("reply"):
        raise HTTPException(409, "A drafted reply is required before sending text")
    if db.get_dm_sender_mode(message["sender_id"]) not in {"auto", "close_friends"}:
        return {"sent": False, "status": "per_chat_mode"}
    if message.get("status") in {"text_sent", "audio_sending", "audio_sent"}:
        return {"sent": True, "already_sent": True}
    if not db.claim_direct_message_text_send(message_id):
        latest = db.get_direct_message(message_id) or {}
        if latest.get("status") in {"text_sent", "audio_sending", "audio_sent"}:
            return {"sent": True, "already_sent": True}
        return {"sent": False, "status": latest.get("status")}
    received_at = normalize_timestamp(message.get("event_timestamp") or message.get("created_at"))
    if not received_at or (datetime.now(timezone.utc) - datetime.fromisoformat(received_at)).total_seconds() > 24 * 60 * 60:
        db.update_direct_message(message_id, status="text_send_error")
        return {"sent": False, "error": "messaging_window_expired"}
    payload = {
        "recipient": {"id": str(message["sender_id"])},
        "messaging_type": "RESPONSE",
        "message": {"text": str(message["reply"])[:1000]},
    }
    try:
        response = requests.post(
            f"{config.graph_base}/{config.facebook_page_id}/messages",
            params={"access_token": config.facebook_page_access_token},
            json=payload,
            timeout=(10, 30),
        )
        data = response.json()
        if not response.ok or not data.get("message_id"):
            db.update_direct_message(message_id, status="text_send_error")
            error = data.get("error") if isinstance(data, dict) else None
            logger = logging.getLogger("samai.dm")
            if isinstance(error, dict):
                message_text = str(error.get("message") or "")[:400]
                if config.facebook_page_access_token:
                    message_text = message_text.replace(config.facebook_page_access_token, "[redacted]")
                logger.warning(
                    "Meta rejected DM text reply (HTTP %s, code %s, subcode %s, type %s, fbtrace %s): %s",
                    response.status_code, error.get("code"), error.get("error_subcode"),
                    error.get("type"), error.get("fbtrace_id"), message_text,
                )
            else:
                logger.warning("Meta rejected DM text reply (HTTP %s, non-JSON error)", response.status_code)
            return {"sent": False}
    except (requests.RequestException, ValueError):
        # A timeout can mean Meta accepted the reply, so do not retry blindly.
        db.update_direct_message(message_id, status="text_send_uncertain")
        return {"sent": False, "uncertain": True}
    db.update_direct_message(message_id, status="text_sent")
    return {"sent": True, "message_id": data["message_id"]}


@app.get("/api/direct-messages")
def direct_messages(
    limit: int = Query(default=25, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    status: str | None = Query(default=None, max_length=40),
    q: str = Query(default="", max_length=200),
    category: str | None = Query(default=None, pattern="^(general|requests)$"),
):
    total = db.direct_messages_count(status=status, query=q, category=category)
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    messages = db.direct_messages(limit, (page - 1) * limit, status=status, query=q, category=category)
    settings = db.get_settings()
    for message in messages:
        sender_id = message["sender_id"]
        mode = settings.get(f"dm_sender_mode:{sender_id}", "auto")
        gender = settings.get(f"dm_sender_gender:{sender_id}", "auto")
        message["sender_mode"] = mode if mode in {"auto", "close_friends", "ignore"} else "auto"
        message["sender_gender"] = gender if gender in {"auto", "male", "female", "neutral"} else "auto"
    return {
        "messages": messages,
        "total": total, "page": page, "pages": pages, "limit": limit,
    }


def _dm_sender_profile(sender_id: str):
    cached = db.get_dm_sender_profile(sender_id)
    now_ts = int(time.time())
    if cached and int(cached.get("checked_at", 0) or 0) > now_ts - 86400:
        return cached.get("profile") or {}
    token = config.facebook_page_access_token
    if not token:
        return (cached or {}).get("profile") or {}
    try:
        response = requests.get(
            f"{config.graph_base}/{sender_id}",
            params={"fields": "name,username", "access_token": token},
            timeout=(3, 7),
        )
        payload = response.json()
        profile = {}
        if response.ok and isinstance(payload, dict) and not payload.get("error"):
            profile = {key: payload[key] for key in ("name", "username") if payload.get(key)}
        db.set_dm_sender_profile(sender_id, {"profile": profile, "checked_at": now_ts})
        return profile
    except (requests.RequestException, ValueError):
        db.set_dm_sender_profile(sender_id, {"profile": (cached or {}).get("profile") or {}, "checked_at": now_ts})
        return (cached or {}).get("profile") or {}


@app.get("/api/direct-chats")
def direct_chats(
    limit: int = Query(default=30, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    q: str = Query(default="", max_length=200),
):
    total = db.direct_message_chat_count(query=q)
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    chats = db.direct_message_chats(limit, (page - 1) * limit, query=q)
    settings = db.get_settings()
    for chat in chats:
        sender_id = chat["sender_id"]
        mode = settings.get(f"dm_sender_mode:{sender_id}", "auto")
        gender = settings.get(f"dm_sender_gender:{sender_id}", "auto")
        cached_profile = settings.get(f"dm_sender_profile:{sender_id}") or {}
        chat["sender_mode"] = mode if mode in {"auto", "close_friends", "ignore"} else "auto"
        chat["sender_gender"] = gender if gender in {"auto", "male", "female", "neutral"} else "auto"
        chat["sender_profile"] = cached_profile.get("profile") or {}
    return {"chats": chats, "total": total, "page": page, "pages": pages, "limit": limit}


@app.get("/api/direct-chats/{sender_id}")
def direct_chat_history(sender_id: str, background_tasks: BackgroundTasks, limit: int = Query(default=100, ge=1, le=300)):
    messages = db.direct_messages_for_sender(sender_id, limit)
    mode = db.get_dm_sender_mode(sender_id)
    gender = db.get_dm_sender_gender(sender_id)
    for message in messages:
        message["sender_mode"] = mode
        message["sender_gender"] = gender
    cached = db.get_dm_sender_profile(sender_id) or {}
    if not cached or int(cached.get("checked_at", 0) or 0) <= int(time.time()) - 86400:
        background_tasks.add_task(_dm_sender_profile, sender_id)
    return {"sender_id": sender_id, "sender_profile": cached.get("profile") or {}, "messages": messages}


@app.put("/api/direct-messages/senders/{sender_id}/settings")
async def update_dm_sender_settings(
    sender_id: str, request: Request, background_tasks: BackgroundTasks
):
    try:
        body = await request.json()
    except (ValueError, TypeError):
        raise HTTPException(400, "Invalid settings payload") from None
    mode = body.get("mode") if isinstance(body, dict) else None
    gender = body.get("gender") if isinstance(body, dict) else None
    if mode not in {"auto", "close_friends", "ignore"}:
        raise HTTPException(400, "Mode must be auto, close_friends, or ignore")
    if gender is not None and gender not in {"auto", "neutral", "male", "female"}:
        raise HTTPException(400, "Gender must be auto, neutral, male, or female")
    db.set_dm_sender_mode(sender_id, mode)
    if gender is not None:
        db.set_dm_sender_gender(sender_id, gender)
    message_ids = db.recover_unprocessed_dms_for_sender(sender_id, mode)
    for message_id in message_ids:
        background_tasks.add_task(_prepare_dm_in_background, message_id)
    return {"sender_id": sender_id, "mode": mode, "gender": db.get_dm_sender_gender(sender_id), "queued": len(message_ids)}


@app.post("/api/direct-messages/{message_id}/retry")
async def retry_direct_message(message_id: str, background_tasks: BackgroundTasks):
    message = db.get_direct_message(message_id)
    if not message:
        raise HTTPException(404, "Direct message not found")
    if message.get("reply"):
        raise HTTPException(409, "This direct message already has a reply")
    if db.get_dm_sender_mode(message["sender_id"]) == "ignore":
        db.update_direct_message(message_id, status="ignored_by_chat")
        return {"queued": False, "status": "ignored_by_chat"}
    db.update_direct_message(message_id, status="received")
    background_tasks.add_task(_prepare_dm_in_background, message_id)
    return {"queued": True}


@app.post("/api/direct-messages/{message_id}/send-audio")
async def send_direct_message_audio(message_id: str, request: Request):
    """Send the local WAV through Meta's official Instagram messaging API."""
    if not config.facebook_page_id or not config.facebook_page_access_token:
        raise HTTPException(503, "Instagram audio sending is not configured in SamAI")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "audio/wav":
        raise HTTPException(415, "Expected an audio/wav file")
    audio = await request.body()
    # Keep below Vercel's default function request-body ceiling.
    if not audio or len(audio) > 4_300_000:
        raise HTTPException(413, "Audio is empty or exceeds the 4.3 MB transfer limit")
    if not audio.startswith(b"RIFF") or audio[8:12] != b"WAVE":
        raise HTTPException(415, "The uploaded audio is not a valid WAV file")

    message = db.get_direct_message(message_id)
    if not message or not message.get("sender_id"):
        raise HTTPException(404, "Direct message not found")
    if db.get_dm_sender_mode(message["sender_id"]) not in {"auto", "close_friends"}:
        raise HTTPException(409, "Automatic audio is disabled for this chat")
    if message.get("status") == "audio_sent":
        return {"sent": True, "already_sent": True}
    if message.get("status") == "audio_sending":
        raise HTTPException(409, "Audio send is already in progress or needs reconciliation")
    if not message.get("reply") or message.get("status") not in {"drafted", "text_sent", "audio_send_error"}:
        raise HTTPException(409, "The text reply must be sent before sending audio")
    if message.get("status") == "drafted":
        text_result = _send_direct_message_text(message_id)
        message = db.get_direct_message(message_id) or message
        if not text_result.get("sent") and message.get("status") != "text_sent":
            raise HTTPException(409, "Text reply has not been confirmed yet")

    received_at = normalize_timestamp(message.get("event_timestamp") or message.get("created_at"))
    if not received_at:
        raise HTTPException(409, "Could not verify when this DM was received")
    received_time = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
    if (datetime.now(timezone.utc) - received_time).total_seconds() > 24 * 60 * 60:
        raise HTTPException(403, "The Instagram 24-hour messaging window has expired")
    if not db.claim_direct_message_audio_send(message_id):
        latest = db.get_direct_message(message_id) or {}
        if latest.get("status") == "audio_sent":
            return {"sent": True, "already_sent": True}
        raise HTTPException(409, "Another audio send is already in progress")

    base = config.graph_base.rstrip("/")
    upload_url = f"{base}/{config.facebook_page_id}/message_attachments"
    send_url = f"{base}/{config.facebook_page_id}/messages"
    upload_message = {"attachment": {"type": "audio", "payload": {"is_reusable": True}}}

    def meta_error(response):
        try:
            data = response.json()
        except ValueError:
            return f"HTTP {response.status_code}"
        error = data.get("error") if isinstance(data, dict) else None
        if not isinstance(error, dict):
            return f"HTTP {response.status_code}"
        message = str(error.get("message") or "request rejected")[:240]
        code = error.get("code")
        subcode = error.get("error_subcode")
        reference = f" (code {code}" if code is not None else ""
        if subcode is not None:
            reference += f", subcode {subcode}"
        if reference:
            reference += ")"
        return message + reference

    try:
        uploaded = requests.post(
            upload_url,
            data={"access_token": config.facebook_page_access_token,
                  "platform": "instagram",
                  "message": json.dumps(upload_message)},
            files={"filedata": (f"reply-{message_id}.wav", audio, "audio/wav")},
            timeout=(10, 60),
        )
        upload_data = uploaded.json()
        if not uploaded.ok or not upload_data.get("attachment_id"):
            db.update_direct_message(message_id, status="audio_send_error")
            raise HTTPException(502, f"Meta could not upload the reply audio: {meta_error(uploaded)}")

        payload = {
            "recipient": {"id": str(message["sender_id"])},
            "messaging_type": "RESPONSE",
            "message": {"attachment": {"type": "audio", "payload": {
                "attachment_id": upload_data["attachment_id"]}}},
        }
        sent = requests.post(
            send_url,
            data={"access_token": config.facebook_page_access_token,
                  **{key: json.dumps(value) if isinstance(value, (dict, list)) else value
                     for key, value in payload.items()}},
            timeout=(10, 60),
        )
        sent_data = sent.json()
        if not sent.ok or not sent_data.get("message_id"):
            db.update_direct_message(message_id, status="audio_send_error")
            raise HTTPException(502, f"Meta did not accept the Instagram audio reply: {meta_error(sent)}")
    except HTTPException:
        raise
    except requests.RequestException:
        # Leave audio_sending on network timeouts: Meta may have accepted it,
        # so an automatic retry could send a duplicate voice message.
        raise HTTPException(502, "Could not confirm the result of the Meta audio send") from None

    db.update_direct_message(message_id, status="audio_sent")
    return {"sent": True, "message_id": sent_data["message_id"]}


@app.post("/api/direct-messages/{message_id}/draft")
def draft_direct_message(message_id: str):
    from think_tank import think_tank
    message = db.get_direct_message(message_id)
    if not message:
        raise HTTPException(404, "Direct message not found")
    if message.get("reply"):
        return {"id": message_id, "reply": message["reply"], "status": message["status"]}
    audio = next((item for item in message.get("attachments", []) if item.get("type", "").lower() == "audio"), None)
    audio_data, audio_mime = None, "audio/mp4"
    if not message.get("text") and audio:
        url = audio.get("url") or ""
        if not _trusted_instagram_media_url(url):
            db.update_direct_message(message_id, status="unsupported")
            raise HTTPException(422, "Audio attachment URL is unavailable or not trusted")
        try:
            audio_data, audio_mime = _download_instagram_audio(url)
        except HTTPException as exc:
            if exc.status_code == 422:
                db.update_direct_message(message_id, status="unsupported")
            elif exc.status_code == 413:
                db.update_direct_message(message_id, status="unsupported")
            raise
        except requests.RequestException:
            db.update_direct_message(message_id, status="error")
            raise HTTPException(503, "Could not retrieve the Instagram audio attachment") from None
    elif not message.get("text"):
        db.update_direct_message(message_id, status="unsupported")
        raise HTTPException(422, "This message has no text or supported audio attachment")
    if not db.claim_direct_message_draft(message_id):
        latest = db.get_direct_message(message_id) or message
        return {"id": message_id, "reply": latest.get("reply"), "status": latest.get("status")}
    try:
        reply = think_tank.draft_direct_message(message, audio_data=audio_data, audio_mime=audio_mime)
    except Exception as exc:
        logging.getLogger("samai.dm").error("DM draft failed (%s)", type(exc).__name__)
        db.update_direct_message(message_id, status="error")
        raise HTTPException(503, "Could not prepare a reply; try again later") from None
    db.update_direct_message(message_id, status="drafted", reply=reply)
    return {"id": message_id, "reply": reply, "status": "drafted"}


@app.post("/api/internal/worker/cycle")
def internal_worker_cycle():
    apply_saved_credentials()
    allowed, reason = db.meta_gate()
    if not allowed:
        raise HTTPException(423, f"Worker held by {reason}")
    try:
        return worker.cycle(discover=False)
    except Exception as exc:
        logging.getLogger("samai.worker").error("Scheduled cycle failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Worker cycle failed; see redacted server diagnostics") from None


@app.get("/api/history")
def history(
    status: str | None = Query(default=None, max_length=40),
    q: str = Query(default="", max_length=200),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
):
    result = db.dashboard_data(status, q, limit, (page - 1) * limit)
    pages = max(1, (result["comments_total"] + limit - 1) // limit)
    return result | {
        "page": page, "pages": pages, "limit": limit,
    }


@app.get("/api/comment-senders")
def comment_senders(
    status: str | None = Query(default=None, max_length=40),
    q: str = Query(default="", max_length=200),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=25, ge=1, le=100),
):
    total = db.comment_sender_count(status=status, query=q)
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    return {"senders": db.comment_senders(status, q, limit, (page - 1) * limit),
            "total": total, "page": page, "pages": pages, "limit": limit}


@app.get("/api/comment-senders/{sender_id}")
def comment_sender_history(sender_id: str, limit: int = Query(default=100, ge=1, le=300)):
    return {"sender_id": sender_id, "comments": db.comments_for_sender(sender_id, limit)}


@app.post("/api/worker/start")
def start():
    raise HTTPException(410, "Background workers were retired; Supabase Cron is the only scheduler")


@app.post("/api/worker/stop")
def stop():
    db.save_settings({"worker_enabled": False, "global_pause": True, "emergency_stop": True})
    worker.stop()
    return {"stopped": True, "emergency_stop": True}


@app.post("/api/worker/cycle")
def cycle():
    raise HTTPException(410, "Manual worker cycles were retired; Supabase Cron is the only scheduler")


@app.post("/api/admin/meta-circuit/reset")
def reset_meta_circuit():
    db.save_settings({
        "meta_circuit_open": False, "meta_circuit_opened_at": None,
        "meta_circuit_reason": None, "meta_circuit_code": None,
        "meta_circuit_subcode": None, "meta_circuit_fbtrace_id": None,
        "meta_cooldown_until": None,
    })
    # Keep global_pause set. The operator must separately choose to resume.
    return {"reset": True, "global_pause_remains_set": bool(db.get_settings().get("global_pause"))}


@app.put("/api/settings")
def settings(values: dict):
    try: config.update(values)
    except ValueError as exc: raise HTTPException(400, str(exc)) from None
    public = config.public(); db.save_settings(public)
    return public


@app.get("/api/credentials")
def get_credentials():
    return {"configured": credential_status(), "encryption_ready": encryption_key_ready()}


@app.put("/api/credentials")
def put_credentials(data: dict):
    values = data.get("values", {})
    clear = data.get("clear", [])
    if not isinstance(values, dict) or not isinstance(clear, list):
        raise HTTPException(400, "Invalid credentials payload")
    try:
        configured = save_credentials(values, clear)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None
    from think_tank import think_tank
    think_tank.client = None
    think_tank._backup_client = None
    return {"configured": configured, "saved": True}


@app.put("/api/personality")
def personality(data: dict):
    value = data.get("text")
    if not isinstance(value, str) or not value.strip() or len(value) > 10000: raise HTTPException(400, "متن شخصیت نامعتبر است")
    (ROOT / "prompts" / "personality.txt").write_text(value, encoding="utf-8")
    return {"saved": True}


@app.put("/api/think-tank-prompt")
def prompt(data: dict):
    value = data.get("text")
    if not isinstance(value, str) or not value.strip() or len(value) > 10000: raise HTTPException(400, "متن دستورالعمل نامعتبر است")
    (ROOT / "prompts" / "think_tank.txt").write_text(value, encoding="utf-8")
    return {"saved": True}


@app.get("/api/prompts")
def prompts():
    return {"personality": (ROOT / "prompts" / "personality.txt").read_text(encoding="utf-8"), "think_tank": (ROOT / "prompts" / "think_tank.txt").read_text(encoding="utf-8")}


@app.post("/api/corrections")
def correction(data: dict):
    comment_id, text = data.get("comment_id"), data.get("correction")
    if not isinstance(comment_id, str) or not isinstance(text, str) or not text.strip(): raise HTTPException(400, "دادهٔ اصلاح نامعتبر است")
    if not db.get_comment(comment_id): raise HTTPException(404, "کامنت پیدا نشد")
    db.add_correction(comment_id, text)
    return {"saved": True}


@app.get("/api/export.csv")
def export_csv():
    data = db.dashboard_data(limit=10000)["comments"]
    stream = io.StringIO(); writer = csv.DictWriter(stream, fieldnames=["id", "media_id", "text", "status", "reply", "published_reply_id", "decision", "quality_flags", "created_at", "updated_at"], extrasaction="ignore")
    writer.writeheader()
    for row in data: writer.writerow(row)
    return Response(stream.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=samai-history.csv"})
