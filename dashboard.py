from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from config import ROOT, config
from database import db
from worker import worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = FastAPI(title="SamAI", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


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
            timestamp = datetime.fromtimestamp(event_time, timezone.utc).isoformat()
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


@app.get("/", response_class=HTMLResponse)
def home():
    return (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


@app.get("/api/status")
def status():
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
            "ready": bool(config.instagram_token and config.instagram_user_id and config.gemini_api_key)}


@app.get("/webhooks/instagram")
def verify_instagram_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
):
    if not config.meta_webhook_verify_token:
        raise HTTPException(503, "Meta webhook verification is not configured")
    if mode == "subscribe" and verify_token and hmac.compare_digest(verify_token, config.meta_webhook_verify_token):
        return Response(content=challenge or "", media_type="text/plain")
    raise HTTPException(403, "Webhook verification failed")


@app.post("/webhooks/instagram")
async def receive_instagram_webhook(request: Request):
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
    inserted = db.enqueue_webhook_events(events)
    return {"received": inserted}


@app.post("/api/internal/worker/cycle")
def internal_worker_cycle():
    allowed, reason = db.meta_gate()
    if not allowed:
        raise HTTPException(423, f"Worker held by {reason}")
    try:
        return worker.cycle(discover=False)
    except Exception as exc:
        logging.getLogger("samai.worker").error("Scheduled cycle failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Worker cycle failed; see redacted server diagnostics") from None


@app.get("/api/history")
def history(status: str | None = None, q: str = Query(default="", max_length=200),
            limit: int = Query(default=400, ge=1, le=400)):
    return db.dashboard_data(status, q, limit)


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
