from __future__ import annotations

import json
import ipaddress
import hashlib
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from config import config

_DNS_CACHE = {}
_DNS_LOCK = threading.Lock()


def _resolve_ipv4_doh(host):
    """Resolve a public DB hostname over HTTPS for Vercel's isolated Python runtime.

    Only the hostname is sent to Cloudflare's public DNS endpoint. Database
    credentials remain in the PostgreSQL TLS connection and are never sent to DNS.
    """
    now_ts = time.monotonic()
    with _DNS_LOCK:
        cached = _DNS_CACHE.get(host)
        if cached and cached[0] > now_ts:
            return cached[1]
    import requests
    addresses = []
    ttl = 60
    names, queried = [host], set()
    while names and len(queried) < 5 and not addresses:
        name = names.pop(0).rstrip(".")
        if name in queried:
            continue
        queried.add(name)
        resolvers = (
            ("https://cloudflare-dns.com/dns-query", {"accept": "application/dns-json"}),
            ("https://dns.google/resolve", {"accept": "application/dns-json"}),
        )
        for endpoint, headers in resolvers:
            try:
                response = requests.get(endpoint, params={"name": name, "type": "A"}, headers=headers, timeout=5)
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError):
                continue
            for answer in payload.get("Answer", []):
                try:
                    answer_type = int(answer.get("type", 0))
                except (TypeError, ValueError):
                    continue
                ttl = min(ttl, int(answer.get("TTL", ttl)))
                if answer_type == 1:
                    try:
                        address = str(ipaddress.IPv4Address(answer.get("data", "")))
                    except ipaddress.AddressValueError:
                        continue
                    if address not in addresses:
                        addresses.append(address)
                elif answer_type == 5:
                    target = str(answer.get("data", "")).rstrip(".")
                    if target and target not in queried:
                        names.append(target)
            if addresses:
                break
    if not addresses:
        raise RuntimeError("Could not resolve the database host")
    with _DNS_LOCK:
        _DNS_CACHE[host] = (time.monotonic() + max(10, min(ttl, 60)), addresses)
    return addresses


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_timestamp(value):
    if not value: return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


class Database:
    def __init__(self, path=None):
        self.path = str(path or config.database_url or config.db_path)
        self.is_postgres = self.path.startswith(("postgres://", "postgresql://"))
        self.lock = threading.RLock()
        self.init()

    class PostgresConnection:
        def __init__(self, url):
            import psycopg
            from psycopg.rows import dict_row
            from psycopg.conninfo import conninfo_to_dict
            options = conninfo_to_dict(url)
            if os.getenv("VERCEL") and options.get("host"):
                last_error = None
                options.setdefault("sslmode", "require")
                for address in _resolve_ipv4_doh(options["host"]):
                    try:
                        self.raw = psycopg.connect(**{**options, "hostaddr": address}, row_factory=dict_row, connect_timeout=15, prepare_threshold=None)
                        break
                    except psycopg.OperationalError as exc:
                        last_error = exc
                else:
                    raise last_error or RuntimeError("Could not connect to the database")
            else:
                # Supabase's transaction pooler may reuse server connections;
                # disabling named prepared statements avoids name collisions.
                self.raw = psycopg.connect(url, row_factory=dict_row, connect_timeout=15, prepare_threshold=None)
        @staticmethod
        def _sql(query): return query.replace("?", "%s")
        def execute(self, query, params=()): return self.raw.execute(self._sql(query), params)
        def executemany(self, query, params): return self.raw.cursor().executemany(self._sql(query), params)
        def executescript(self, script):
            for statement in script.split(";"):
                if statement.strip(): self.raw.execute(statement)
        def commit(self): self.raw.commit()
        def rollback(self): self.raw.rollback()
        def close(self): self.raw.close()

    @contextmanager
    def connect(self):
        if self.is_postgres:
            db = self.PostgresConnection(self.path)
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            return
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def init(self):
        # PostgreSQL schema changes are deployed through Supabase migrations.
        # Running CREATE/ALTER TABLE on every Vercel cold start creates noisy
        # statement logs and can deadlock when multiple instances start together.
        if self.is_postgres:
            return
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            schema = """
            CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY, caption TEXT NOT NULL DEFAULT '', media_type TEXT, timestamp TEXT, discovered_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS comments(id TEXT PRIMARY KEY, media_id TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', reply TEXT, published_reply_id TEXT, decision TEXT, quality_flags TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT, attempts INTEGER NOT NULL DEFAULT 0, parent_comment_id TEXT, thread_context TEXT NOT NULL DEFAULT '', commenter_id TEXT, commenter_username TEXT, FOREIGN KEY(media_id) REFERENCES media(id));
            CREATE INDEX IF NOT EXISTS comments_status_idx ON comments(status, updated_at);
            CREATE TABLE IF NOT EXISTS usage(id {identity}, stage TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 1, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, error TEXT);
            CREATE TABLE IF NOT EXISTS corrections(id {identity}, comment_id TEXT NOT NULL, correction TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meta_api_events(id {identity}, method TEXT NOT NULL, endpoint TEXT NOT NULL, http_status INTEGER, error_type TEXT, error_code INTEGER, error_subcode INTEGER, error_message TEXT, fbtrace_id TEXT, usage_headers TEXT NOT NULL DEFAULT '{{}}', created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS meta_api_events_created_idx ON meta_api_events(created_at);
            CREATE TABLE IF NOT EXISTS webhook_events(comment_id TEXT PRIMARY KEY, media_id TEXT NOT NULL, parent_comment_id TEXT, text TEXT NOT NULL DEFAULT '', event_timestamp TEXT, state TEXT NOT NULL DEFAULT 'received', attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT);
            CREATE INDEX IF NOT EXISTS webhook_events_state_idx ON webhook_events(state, created_at);
            CREATE TABLE IF NOT EXISTS direct_messages(id TEXT PRIMARY KEY, sender_id TEXT NOT NULL, recipient_id TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', attachments TEXT NOT NULL DEFAULT '[]', event_timestamp TEXT, status TEXT NOT NULL DEFAULT 'received', reply TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, inbox_category TEXT);
            CREATE INDEX IF NOT EXISTS direct_messages_created_idx ON direct_messages(created_at DESC);
            CREATE TABLE IF NOT EXISTS worker_locks(name TEXT PRIMARY KEY, owner TEXT NOT NULL, lease_until TEXT NOT NULL);
            """.format(identity="BIGSERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY")
            db.executescript(schema)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(comments)")}
            if "source_timestamp" not in columns:
                db.execute("ALTER TABLE comments ADD COLUMN source_timestamp TEXT")
            if "parent_comment_id" not in columns:
                db.execute("ALTER TABLE comments ADD COLUMN parent_comment_id TEXT")
            if "thread_context" not in columns:
                db.execute("ALTER TABLE comments ADD COLUMN thread_context TEXT NOT NULL DEFAULT ''")
            if "commenter_id" not in columns:
                db.execute("ALTER TABLE comments ADD COLUMN commenter_id TEXT")
            if "commenter_username" not in columns:
                db.execute("ALTER TABLE comments ADD COLUMN commenter_username TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS comments_commenter_id_idx ON comments(commenter_id, source_timestamp DESC)")
            dm_columns = {r["name"] for r in db.execute("PRAGMA table_info(direct_messages)")}
            if "inbox_category" not in dm_columns:
                db.execute("ALTER TABLE direct_messages ADD COLUMN inbox_category TEXT")
            # Recover interrupted work conservatively: drafts can be regenerated; an
            # in-flight publish must be checked on Instagram before any retry.
            db.execute("UPDATE comments SET status='retry',error='recovered_after_restart' WHERE status='processing'")
            db.execute("UPDATE comments SET status='uncertain',error='recovered_after_restart' WHERE status='publishing'")

    def save_media(self, item):
        with self.connect() as db:
            db.execute("INSERT INTO media VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET caption=excluded.caption,media_type=excluded.media_type,timestamp=excluded.timestamp", (str(item["id"]), item.get("caption") or "", item.get("media_type"), item.get("timestamp"), now()))

    def save_comment(self, item, media_id):
        # Persist only the Instagram-scoped author id and username needed to group the inbox.
        self.save_comments([item], media_id)

    def save_comments(self, items, media_id):
        # Keep one PostgreSQL connection/transaction per media batch rather
        # than opening a new connection for every Instagram comment.
        if not items:
            return
        created = now()
        with self.connect() as db:
            db.executemany(
                "INSERT INTO comments(id,media_id,text,status,created_at,updated_at,source_timestamp,parent_comment_id,thread_context,commenter_id,commenter_username) VALUES(?,?,?,'pending',?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET source_timestamp=COALESCE(excluded.source_timestamp,comments.source_timestamp),parent_comment_id=COALESCE(excluded.parent_comment_id,comments.parent_comment_id),thread_context=CASE WHEN excluded.thread_context<>'' THEN excluded.thread_context ELSE comments.thread_context END,commenter_id=COALESCE(excluded.commenter_id,comments.commenter_id),commenter_username=COALESCE(excluded.commenter_username,comments.commenter_username),status=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN 'pending' ELSE comments.status END,decision=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN NULL ELSE comments.decision END,quality_flags=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN '[]' ELSE comments.quality_flags END,reply=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN NULL ELSE comments.reply END,error=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN NULL ELSE comments.error END,updated_at=CASE WHEN comments.status='skipped' AND comments.quality_flags LIKE '%%nested_comment%%' AND excluded.parent_comment_id IS NOT NULL THEN excluded.updated_at ELSE comments.updated_at END",
                [(str(item["id"]), str(media_id), item.get("text") or "", created, created, normalize_timestamp(item.get("timestamp")), str(item.get("parent_id")) if item.get("parent_id") else None, (item.get("thread_context") or "")[:4000], str((item.get("from") or {}).get("id") or item.get("user_id") or "") or None, str(item.get("username") or (item.get("from") or {}).get("username") or "") or None) for item in items],
            )

    def get_comment(self, comment_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM comments WHERE id=?", (str(comment_id),)).fetchone()
            return dict(row) if row else None

    def get_media(self, media_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM media WHERE id=?", (str(media_id),)).fetchone()
            return dict(row) if row else None

    def pending(self, limit=100):
        with self.connect() as db:
            from config import config
            return [dict(r) for r in db.execute("SELECT c.*,m.caption FROM comments c JOIN media m ON m.id=c.media_id WHERE c.status IN ('pending','retry') AND c.source_timestamp>=? ORDER BY CASE c.status WHEN 'pending' THEN 0 ELSE 1 END,c.source_timestamp,c.created_at LIMIT ?", (config.comment_cutoff_utc, limit))]

    def drafted(self, limit=100):
        with self.connect() as db:
            from config import config
            return [dict(r) for r in db.execute("SELECT c.*,m.caption FROM comments c JOIN media m ON m.id=c.media_id WHERE c.status='drafted' AND c.reply IS NOT NULL AND c.source_timestamp>=? ORDER BY c.source_timestamp,c.created_at LIMIT ?", (config.comment_cutoff_utc, limit))]

    def uncertain(self, limit=50):
        with self.connect() as db:
            from config import config
            return [dict(r) for r in db.execute("SELECT c.*,m.caption FROM comments c JOIN media m ON m.id=c.media_id WHERE c.status='uncertain' AND c.source_timestamp>=? ORDER BY c.updated_at LIMIT ?", (config.comment_cutoff_utc, limit))]

    def recover_interrupted_work(self, stale_seconds=900):
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)).isoformat()
        with self.connect() as db:
            db.execute(
                "UPDATE comments SET status='uncertain',error='recovered_after_interruption',updated_at=? WHERE status='publishing' AND updated_at<?",
                (now(), cutoff),
            )
            db.execute(
                "UPDATE comments SET status='retry',error='recovered_after_interruption',updated_at=? WHERE status='processing' AND updated_at<?",
                (now(), cutoff),
            )

    def update_comment(self, comment_id, status, **fields):
        allowed = {"reply", "published_reply_id", "decision", "quality_flags", "error", "attempts"}
        fields = {k: (json.dumps(v, ensure_ascii=False) if k == "quality_flags" and not isinstance(v, str) else v) for k, v in fields.items() if k in allowed}
        fields.update(status=status, updated_at=now())
        sql = ",".join(f"{k}=?" for k in fields)
        with self.connect() as db:
            db.execute(f"UPDATE comments SET {sql} WHERE id=?", (*fields.values(), str(comment_id)))

    def log_usage(self, stage, input_tokens=0, output_tokens=0, error=None, requests=1):
        with self.connect() as db:
            db.execute("INSERT INTO usage(stage,requests,input_tokens,output_tokens,created_at,error) VALUES(?,?,?,?,?,?)", (stage, requests, input_tokens or 0, output_tokens or 0, now(), str(error)[:500] if error else None))

    def usage_today(self):
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with self.connect() as db:
            row = db.execute("SELECT COALESCE(SUM(requests),0) requests,COALESCE(SUM(input_tokens+output_tokens),0) tokens FROM usage WHERE created_at>=?", (start,)).fetchone()
            pubs = db.execute("SELECT COUNT(*) n FROM comments WHERE status='published' AND updated_at>=?", (start,)).fetchone()["n"]
        return {"requests": row["requests"], "tokens": row["tokens"], "publications": pubs}

    def dashboard_data(self, status=None, query="", limit=25, offset=0):
        from config import config
        where, params = ["c.source_timestamp>=?"], [config.comment_cutoff_utc]
        if status:
            where.append("c.status=?"); params.append(status)
        if query:
            where.append("(c.text LIKE ? OR c.reply LIKE ? OR m.caption LIKE ?)"); params.extend([f"%{query}%"] * 3)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.connect() as db:
            comments_total = db.execute(f"SELECT COUNT(*) n FROM comments c JOIN media m ON m.id=c.media_id{clause}", params).fetchone()["n"]
            comments = [dict(r) for r in db.execute(f"SELECT c.*,m.caption FROM comments c JOIN media m ON m.id=c.media_id{clause} ORDER BY c.updated_at DESC LIMIT ? OFFSET ?", (*params, limit, offset))]
            media = [dict(r) for r in db.execute("SELECT * FROM media ORDER BY discovered_at DESC LIMIT 50")]
            errors = [dict(r) for r in db.execute("SELECT * FROM usage WHERE error IS NOT NULL ORDER BY created_at DESC LIMIT 50")]
            meta_errors = [dict(r) for r in db.execute(
                "SELECT method,endpoint,http_status,error_type,error_code,error_subcode,error_message,fbtrace_id,created_at FROM meta_api_events WHERE error_code IS NOT NULL OR http_status>=400 OR error_type IS NOT NULL ORDER BY created_at DESC LIMIT 50"
            )]
            usage = db.execute("SELECT COALESCE(SUM(requests),0) requests,COALESCE(SUM(input_tokens),0) input_tokens,COALESCE(SUM(output_tokens),0) output_tokens FROM usage").fetchone()
            api_requests = db.execute("SELECT COUNT(*) n FROM meta_api_events").fetchone()["n"]
        visible_errors = [dict(x, stage=x["stage"], error="Request failed; details redacted") for x in errors]
        visible_errors.extend({
            "stage": f"Meta {x['method']} {x['endpoint']} (HTTP {x['http_status']})",
            "error": f"code={x['error_code']}; subcode={x['error_subcode']}; {x['error_message']}; FBTrace ID={x['fbtrace_id']}",
            "created_at": x["created_at"],
        } for x in meta_errors)
        visible_errors.sort(key=lambda x: x.get("created_at") or "", reverse=True)
        return {"comments": comments, "comments_total": comments_total, "media": media, "errors": visible_errors[:50], "usage": dict(usage), "instagram_api_requests": api_requests}

    def comment_senders(self, status=None, query="", limit=25, offset=0):
        from config import config
        params = [config.comment_cutoff_utc]
        where = ["c.source_timestamp>=?"]
        if status:
            where.append("c.status=?")
            params.append(status)
        if query:
            where.append("(c.text LIKE ? OR c.reply LIKE ? OR m.caption LIKE ? OR c.commenter_username LIKE ?)")
            params.extend([f"%{query}%"] * 4)
        partition = "COALESCE(NULLIF(c.commenter_id,''),'legacy:'||c.id)"
        with self.connect() as db:
            rows = db.execute(
                "WITH ranked AS (SELECT c.id,c.media_id,c.text,c.status,c.reply,c.created_at,c.updated_at,"
                "c.source_timestamp,c.commenter_id,c.commenter_username,m.caption,"
                f"{partition} AS sender_key,COUNT(*) OVER(PARTITION BY {partition}) AS message_count,"
                f"ROW_NUMBER() OVER(PARTITION BY {partition} ORDER BY c.updated_at DESC,c.id DESC) AS rn "
                f"FROM comments c JOIN media m ON m.id=c.media_id WHERE {' AND '.join(where)}) "
                "SELECT * FROM ranked WHERE rn=1 ORDER BY updated_at DESC,sender_key LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            return [dict(row) for row in rows]

    def comment_sender_count(self, status=None, query=""):
        from config import config
        params = [config.comment_cutoff_utc]
        where = ["c.source_timestamp>=?"]
        if status:
            where.append("c.status=?")
            params.append(status)
        if query:
            where.append("(c.text LIKE ? OR c.reply LIKE ? OR m.caption LIKE ? OR c.commenter_username LIKE ?)")
            params.extend([f"%{query}%"] * 4)
        with self.connect() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS n FROM (SELECT COALESCE(NULLIF(c.commenter_id,''),'legacy:'||c.id) AS sender_key FROM comments c JOIN media m ON m.id=c.media_id WHERE {' AND '.join(where)} GROUP BY sender_key)",
                tuple(params),
            ).fetchone()
            return int(row["n"] if row else 0)

    def comments_for_sender(self, sender_key, limit=100):
        from config import config
        if str(sender_key).startswith("legacy:"):
            where, params = "c.id=?", (str(sender_key)[7:],)
        else:
            where, params = "c.commenter_id=?", (str(sender_key),)
        with self.connect() as db:
            rows = db.execute(
                "SELECT c.*,m.caption FROM comments c JOIN media m ON m.id=c.media_id "
                f"WHERE {where} AND c.source_timestamp>=? ORDER BY c.source_timestamp DESC,c.created_at DESC LIMIT ?",
                (*params, config.comment_cutoff_utc, limit),
            )
            return [dict(row) for row in rows]

    def add_correction(self, comment_id, correction):
        with self.connect() as db:
            db.execute("INSERT INTO corrections(comment_id,correction,created_at) VALUES(?,?,?)", (comment_id, correction[:2000], now()))

    def examples(self, limit=5):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT c.text,c.reply,x.correction FROM comments c JOIN corrections x ON x.comment_id=c.id ORDER BY x.created_at DESC LIMIT ?", (limit,))]

    def get_settings(self):
        with self.connect() as db:
            return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key,value FROM settings")}

    def save_settings(self, values):
        with self.connect() as db:
            db.executemany("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", [(k, json.dumps(v)) for k, v in values.items()])

    def cleanup(self, days=None):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days or config.retention_days)).isoformat()
        log_cutoff = (datetime.now(timezone.utc) - timedelta(days=days or config.log_retention_days)).isoformat()
        with self.connect() as db:
            db.execute("DELETE FROM usage WHERE created_at<?", (log_cutoff,))
            # Keep conversation, media, and creator-correction history intact.
            # These records support idempotency, thread context, and the reply voice.
            # Prune only operational telemetry and terminal webhook receipts.
            db.execute("DELETE FROM meta_api_events WHERE created_at<?", (log_cutoff,))
            # Retain live/retryable webhook work; remove only terminal queue rows.
            db.execute("DELETE FROM webhook_events WHERE updated_at<? AND state IN ('queued','ignored','error','done','published')", (log_cutoff,))

    @contextmanager
    def worker_lock(self, lease_seconds=3600):
        """Hold a cross-process lock for one cycle; PostgreSQL uses a transaction lock."""
        owner = uuid.uuid4().hex
        if self.is_postgres:
            connection = self.PostgresConnection(self.path)
            lock_key = 1396788569
            try:
                row = connection.execute("SELECT pg_try_advisory_xact_lock(%s::bigint) AS acquired", (lock_key,)).fetchone()
                acquired = bool(row["acquired"])
                try:
                    yield acquired
                finally:
                    connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
            return

        expires = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO worker_locks(name,owner,lease_until) VALUES('worker',?,?) "
                "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,lease_until=excluded.lease_until "
                "WHERE worker_locks.lease_until<?",
                (owner, expires, now()),
            )
            row = connection.execute("SELECT owner FROM worker_locks WHERE name='worker'").fetchone()
            acquired = bool(row and row["owner"] == owner)
        try:
            yield acquired
        finally:
            if acquired:
                with self.connect() as connection:
                    connection.execute("DELETE FROM worker_locks WHERE name='worker' AND owner=?", (owner,))

    def meta_gate(self):
        settings = self.get_settings()
        if settings.get("meta_circuit_open"):
            return False, "meta_circuit_open"
        if settings.get("emergency_stop") or settings.get("global_pause"):
            return False, "operator_pause"
        cooldown = settings.get("meta_cooldown_until")
        if cooldown and str(cooldown) > now():
            return False, "meta_rate_limit_cooldown"
        return True, None

    def open_meta_circuit(self, reason, *, code=None, subcode=None, fbtrace_id=None):
        self.save_settings({
            "meta_circuit_open": True,
            "meta_circuit_opened_at": now(),
            "meta_circuit_reason": str(reason)[:100],
            "meta_circuit_code": code,
            "meta_circuit_subcode": subcode,
            "meta_circuit_fbtrace_id": str(fbtrace_id or "")[:100],
            "global_pause": True,
        })

    def set_meta_cooldown(self, until):
        self.save_settings({"meta_cooldown_until": until})

    def record_meta_api_event(self, *, method, endpoint, http_status=None, error_type=None,
                              error_code=None, error_subcode=None, error_message=None,
                              fbtrace_id=None, usage_headers=None):
        with self.connect() as db:
            db.execute(
                "INSERT INTO meta_api_events(method,endpoint,http_status,error_type,error_code,error_subcode,error_message,fbtrace_id,usage_headers,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (method, endpoint, http_status, error_type, error_code, error_subcode,
                 (error_message or "")[:1000], (fbtrace_id or "")[:100],
                 json.dumps(usage_headers or {}, separators=(",", ":")), now()),
            )

    def instagram_api_requests_today(self):
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*) n FROM meta_api_events WHERE created_at>=?", (start,)).fetchone()
        return int(row["n"])

    def enqueue_webhook_events(self, events):
        if not events:
            return 0
        stamp = now()
        inserted = 0
        with self.connect() as db:
            for event in events:
                result = db.execute(
                    "INSERT INTO webhook_events(comment_id,media_id,parent_comment_id,text,event_timestamp,state,created_at,updated_at) VALUES(?,?,?,?,?,'received',?,?) ON CONFLICT(comment_id) DO NOTHING",
                    (event["comment_id"], event["media_id"], event.get("parent_comment_id"),
                     event.get("text", "")[:5000], event.get("event_timestamp"), stamp, stamp),
                )
                inserted += max(0, result.rowcount)
        return inserted

    def webhook_pending(self, limit=20):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM webhook_events WHERE state IN ('received','retry') ORDER BY created_at LIMIT ?", (limit,)
            )]

    def update_webhook(self, comment_id, state, *, error=None, attempts=None):
        fields = {"state": state, "updated_at": now(), "error": (error or "")[:100] or None}
        if attempts is not None:
            fields["attempts"] = attempts
        with self.connect() as db:
            db.execute(
                "UPDATE webhook_events SET state=?,updated_at=?,error=?,attempts=COALESCE(?,attempts) WHERE comment_id=?",
                (fields["state"], fields["updated_at"], fields["error"], attempts, str(comment_id)),
            )

    def enqueue_direct_messages(self, events):
        if not events:
            return []
        created = now()
        inserted = []
        with self.connect() as db:
            for item in events:
                cur = db.execute(
                "INSERT INTO direct_messages(id,sender_id,recipient_id,text,attachments,event_timestamp,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'received',?,?) ON CONFLICT(id) DO NOTHING",
                    (str(item["id"]), str(item["sender_id"]), str(item["recipient_id"]),
                     str(item.get("text") or "")[:10000],
                     json.dumps(item.get("attachments") or [], ensure_ascii=False)[:10000],
                     normalize_timestamp(item.get("event_timestamp")), created, created),
                )
                if cur.rowcount:
                    inserted.append(str(item["id"]))
        return inserted

    def direct_messages(self, limit=25, offset=0, status=None, query="", category=None):
        where, params = [], []
        if status:
            where.append("status=?"); params.append(status)
        if query:
            where.append("(text LIKE ? OR reply LIKE ? OR sender_id LIKE ?)")
            params.extend([f"%{query}%"] * 3)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id,sender_id,recipient_id,text,attachments,event_timestamp,status,reply,created_at,updated_at FROM direct_messages{clause} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["attachments"] = json.loads(item.get("attachments") or "[]")
                except (TypeError, ValueError):
                    item["attachments"] = []
                result.append(item)
            return result

    def direct_messages_count(self, status=None, query="", category=None):
        where, params = [], []
        if status:
            where.append("status=?"); params.append(status)
        if query:
            where.append("(text LIKE ? OR reply LIKE ? OR sender_id LIKE ?)")
            params.extend([f"%{query}%"] * 3)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self.connect() as db:
            return db.execute(f"SELECT COUNT(*) n FROM direct_messages{clause}", params).fetchone()["n"]

    def direct_message_chats(self, limit=25, offset=0, query=""):
        """Return one newest message per sender, with a matching-message count."""
        params = []
        sender_filter = ""
        if query:
            sender_filter = "WHERE EXISTS (SELECT 1 FROM direct_messages match_dm " \
                "WHERE match_dm.sender_id=d.sender_id AND " \
                "(match_dm.text LIKE ? OR match_dm.reply LIKE ? OR match_dm.sender_id LIKE ?))"
            params.extend([f"%{query}%"] * 3)
        with self.connect() as db:
            rows = db.execute(
                "WITH ranked AS (SELECT d.id,d.sender_id,d.recipient_id,d.text,d.attachments,"
                "d.event_timestamp,d.status,d.reply,d.created_at,d.updated_at,"
                "COUNT(*) OVER (PARTITION BY d.sender_id) AS message_count,"
                "ROW_NUMBER() OVER (PARTITION BY d.sender_id ORDER BY d.created_at DESC,d.id DESC) AS rn "
                f"FROM direct_messages d {sender_filter}) "
                "SELECT * FROM ranked WHERE rn=1 ORDER BY created_at DESC,sender_id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            )
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["attachments"] = json.loads(item.get("attachments") or "[]")
                except (TypeError, ValueError):
                    item["attachments"] = []
                result.append(item)
            return result

    def direct_message_chat_count(self, query=""):
        params = []
        sender_filter = ""
        if query:
            sender_filter = "WHERE EXISTS (SELECT 1 FROM direct_messages match_dm " \
                "WHERE match_dm.sender_id=d.sender_id AND " \
                "(match_dm.text LIKE ? OR match_dm.reply LIKE ? OR match_dm.sender_id LIKE ?))"
            params.extend([f"%{query}%"] * 3)
        with self.connect() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS n FROM (SELECT d.sender_id FROM direct_messages d {sender_filter} GROUP BY d.sender_id)",
                tuple(params),
            ).fetchone()
            return int(row["n"] if row else 0)

    def direct_messages_for_sender(self, sender_id, limit=100):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,sender_id,recipient_id,text,attachments,event_timestamp,status,reply,created_at,updated_at "
                "FROM direct_messages WHERE sender_id=? "
                "ORDER BY COALESCE(event_timestamp,created_at) DESC,created_at DESC,id DESC LIMIT ?",
                (str(sender_id), limit),
            )
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["attachments"] = json.loads(item.get("attachments") or "[]")
                except (TypeError, ValueError):
                    item["attachments"] = []
                result.append(item)
            # Display a chat in conversation order; the UI scrolls to the newest item.
            return list(reversed(result))

    def get_direct_message(self, message_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM direct_messages WHERE id=?", (str(message_id),)).fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["attachments"] = json.loads(item.get("attachments") or "[]")
            except (TypeError, ValueError):
                item["attachments"] = []
            return item

    @contextmanager
    def direct_message_sender_lock(self, sender_id, *, wait_seconds=120, lease_seconds=300):
        """Serialize reply generation per sender across concurrent webhook requests."""
        name = "dm:" + hashlib.sha256(str(sender_id).encode("utf-8")).hexdigest()
        owner = uuid.uuid4().hex
        deadline = time.monotonic() + max(0, wait_seconds)
        acquired = False
        while True:
            expires = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)).isoformat()
            with self.connect() as db:
                db.execute(
                    "INSERT INTO worker_locks(name,owner,lease_until) VALUES(?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,lease_until=excluded.lease_until "
                    "WHERE worker_locks.lease_until<?",
                    (name, owner, expires, now()),
                )
                row = db.execute("SELECT owner FROM worker_locks WHERE name=?", (name,)).fetchone()
                acquired = bool(row and row["owner"] == owner)
            if acquired or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        try:
            yield acquired
        finally:
            if acquired:
                with self.connect() as db:
                    db.execute("DELETE FROM worker_locks WHERE name=? AND owner=?", (name, owner))

    def pending_direct_message_batch(self, trigger_id, *, quiet_seconds=4, window_seconds=30, limit=10):
        """Collect a sender's recent inbound burst only after the sender goes quiet."""
        trigger = self.get_direct_message(trigger_id)
        if not trigger or trigger.get("status") != "received":
            return []
        created = normalize_timestamp(trigger.get("created_at"))
        if not created:
            return [trigger]
        current = datetime.now(timezone.utc)
        quiet_before = (current - timedelta(seconds=quiet_seconds)).isoformat()
        window_start = (current - timedelta(seconds=window_seconds)).isoformat()
        # Old manually retried items should still make progress, but must not
        # accidentally absorb unrelated messages from a recent conversation.
        if created < window_start:
            window_start = created
            quiet_before = created
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM direct_messages WHERE sender_id=? AND status='received' "
                "AND created_at>=? AND created_at<=? "
                "ORDER BY COALESCE(event_timestamp,created_at),created_at LIMIT ?",
                (str(trigger["sender_id"]), window_start, quiet_before, max(1, min(int(limit), 20))),
            ).fetchall()
        batch = []
        for row in rows:
            item = dict(row)
            try:
                item["attachments"] = json.loads(item.get("attachments") or "[]")
            except (TypeError, ValueError):
                item["attachments"] = []
            batch.append(item)
        return batch

    def claim_direct_message_batch(self, sender_id, message_ids):
        """Atomically reserve all currently pending rows in a sender burst."""
        ids = list(dict.fromkeys(str(item) for item in message_ids))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as db:
            updated = db.execute(
                f"UPDATE direct_messages SET status='drafting',updated_at=? "
                f"WHERE sender_id=? AND status='received' AND id IN ({placeholders})",
                (now(), str(sender_id), *ids),
            )
            if not updated.rowcount:
                return []
            rows = db.execute(
                f"SELECT * FROM direct_messages WHERE sender_id=? AND status='drafting' "
                f"AND id IN ({placeholders}) ORDER BY COALESCE(event_timestamp,created_at),created_at",
                (str(sender_id), *ids),
            ).fetchall()
        batch = []
        for row in rows:
            item = dict(row)
            try:
                item["attachments"] = json.loads(item.get("attachments") or "[]")
            except (TypeError, ValueError):
                item["attachments"] = []
            batch.append(item)
        return batch

    def has_newer_pending_direct_messages(self, sender_id, message_ids):
        ids = list(dict.fromkeys(str(item) for item in message_ids))
        if not ids:
            return False
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as db:
            row = db.execute(
                f"SELECT MAX(created_at) AS latest FROM direct_messages WHERE id IN ({placeholders})",
                ids,
            ).fetchone()
            latest = row["latest"] if row else None
            if not latest:
                return False
            pending = db.execute(
                "SELECT 1 FROM direct_messages WHERE sender_id=? AND status='received' AND created_at>? LIMIT 1",
                (str(sender_id), latest),
            ).fetchone()
        return bool(pending)

    def release_direct_message_batch(self, message_ids):
        ids = list(dict.fromkeys(str(item) for item in message_ids))
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as db:
            db.execute(
                f"UPDATE direct_messages SET status='received',updated_at=? "
                f"WHERE status='drafting' AND id IN ({placeholders})",
                (now(), *ids),
            )

    def save_direct_message_batch(self, message_ids, reply_id, combined_text, reply):
        ids = list(dict.fromkeys(str(item) for item in message_ids))
        if not ids or str(reply_id) not in ids:
            raise ValueError("Invalid direct-message batch")
        placeholders = ",".join("?" for _ in ids)
        stamp = now()
        with self.connect() as db:
            db.execute(
                f"UPDATE direct_messages SET status='bundled',reply=NULL,updated_at=? "
                f"WHERE status='drafting' AND id IN ({placeholders})",
                (stamp, *ids),
            )
            db.execute(
                "UPDATE direct_messages SET text=?,status='drafted',reply=?,updated_at=? "
                "WHERE id=? AND status='bundled'",
                (combined_text[:10000], reply[:5000], stamp, str(reply_id)),
            )

    def direct_message_history(self, sender_id, *, exclude_id=None, exclude_ids=None, limit=12):
        """Return this sender's recent inbound DM records in chronological order."""
        clauses = ["sender_id=?", "(TRIM(text)<>'' OR attachments<>'[]')"]
        params = [str(sender_id)]
        if exclude_id is not None:
            clauses.append("id<>?")
            params.append(str(exclude_id))
        excluded = list(dict.fromkeys(str(item) for item in (exclude_ids or []) if item is not None))
        if excluded:
            clauses.append(f"id NOT IN ({','.join('?' for _ in excluded)})")
            params.extend(excluded)
        params.append(max(1, min(int(limit), 20)))
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,text,attachments,event_timestamp,status,reply,created_at "
                "FROM direct_messages WHERE status<>'bundled' AND " + " AND ".join(clauses) +
                " ORDER BY COALESCE(event_timestamp,created_at) DESC,created_at DESC LIMIT ?",
                params,
            ).fetchall()
        history = []
        for row in reversed(rows):
            item = dict(row)
            try:
                item["attachments"] = json.loads(item.get("attachments") or "[]")
            except (TypeError, ValueError):
                item["attachments"] = []
            history.append(item)
        return history

    def update_direct_message(self, message_id, *, status=None, reply=None):
        with self.connect() as db:
            db.execute(
                "UPDATE direct_messages SET status=COALESCE(?,status),reply=COALESCE(?,reply),updated_at=? WHERE id=?",
                (status, reply, now(), str(message_id)),
            )

    def sender_has_replied_dm(self, sender_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM direct_messages WHERE sender_id=? AND status IN ('text_sent','audio_sent','audio_sending','text_sending') LIMIT 1",
                (str(sender_id),),
            ).fetchone()
            return bool(row)

    def get_dm_sender_mode(self, sender_id):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (f"dm_sender_mode:{sender_id}",)).fetchone()
        if not row:
            return "auto"
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            return "auto"
        # Legacy per-chat draft settings now use the default automatic mode.
        return value if value in {"auto", "close_friends", "ignore"} else "auto"

    def set_dm_sender_mode(self, sender_id, mode):
        if mode not in {"auto", "close_friends", "ignore"}:
            raise ValueError("Invalid direct message mode")
        self.save_settings({f"dm_sender_mode:{sender_id}": mode})

    def get_dm_sender_gender(self, sender_id):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (f"dm_sender_gender:{sender_id}",)).fetchone()
        if not row:
            return "auto"
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            return "auto"
        return value if value in {"auto", "neutral", "male", "female"} else "auto"

    def set_dm_sender_gender(self, sender_id, gender):
        if gender not in {"auto", "neutral", "male", "female"}:
            raise ValueError("Invalid direct message friend gender")
        self.save_settings({f"dm_sender_gender:{sender_id}": gender})

    def get_dm_sender_profile(self, sender_id):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (f"dm_sender_profile:{sender_id}",)).fetchone()
        if not row:
            return None
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def set_dm_sender_profile(self, sender_id, profile):
        self.save_settings({f"dm_sender_profile:{sender_id}": profile})

    def ignore_direct_message_batch(self, sender_id, message_ids):
        ids = list(dict.fromkeys(str(item) for item in message_ids))
        if not ids:
            return
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as db:
            db.execute(
                f"UPDATE direct_messages SET status='ignored_by_chat',updated_at=? "
                f"WHERE sender_id=? AND status IN ('received','drafting') AND id IN ({placeholders})",
                (now(), str(sender_id), *ids),
            )

    def recover_unprocessed_dms_for_sender(self, sender_id, mode):
        """Apply a changed per-chat mode to DMs held by the removed classifier."""
        if mode not in {"auto", "close_friends", "ignore"}:
            raise ValueError("Invalid direct message mode")
        legacy_pending = (
            "received", "error", "unsupported",
            "classification_error", "classification_permission_error",
            "classification_api_error", "classification_profile_unavailable",
            "ignored_primary",
        )
        with self.connect() as db:
            if mode == "ignore":
                db.execute(
                    "UPDATE direct_messages SET status='ignored_by_chat',updated_at=? "
                    "WHERE sender_id=? AND reply IS NULL AND status IN "
                    "('received','error','unsupported','classification_error',"
                    "'classification_permission_error','classification_api_error',"
                    "'classification_profile_unavailable','ignored_primary')",
                    (now(), str(sender_id)),
                )
                return []
            placeholders = ",".join("?" for _ in legacy_pending)
            db.execute(
                f"UPDATE direct_messages SET status='received',updated_at=? "
                f"WHERE sender_id=? AND reply IS NULL AND status IN ({placeholders})",
                (now(), str(sender_id), *legacy_pending),
            )
            rows = db.execute(
                "SELECT id FROM direct_messages WHERE sender_id=? AND reply IS NULL AND status='received'",
                (str(sender_id),),
            ).fetchall()
            return [str(row["id"]) for row in rows]

    def claim_direct_message_text_send(self, message_id):
        with self.connect() as db:
            cur = db.execute(
                "UPDATE direct_messages SET status='text_sending',updated_at=? WHERE id=? AND reply IS NOT NULL AND status='drafted'",
                (now(), str(message_id)),
            )
            return cur.rowcount == 1

    def claim_direct_message_audio_send(self, message_id):
        """Claim a drafted DM before sending; prevents duplicate audio replies."""
        with self.connect() as db:
            cur = db.execute(
                "UPDATE direct_messages SET status='audio_sending',updated_at=? "
                "WHERE id=? AND reply IS NOT NULL AND status IN ('text_sent','audio_send_error')",
                (now(), str(message_id)),
            )
            return cur.rowcount == 1

    def claim_direct_message_draft(self, message_id):
        stale_before = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        with self.connect() as db:
            cur = db.execute(
                "UPDATE direct_messages SET status='drafting',updated_at=? WHERE id=? AND reply IS NULL AND (status IN ('received','error','unsupported','classification_error','classification_permission_error','classification_api_error','classification_profile_unavailable','ignored_primary') OR (status='drafting' AND updated_at<?))",
                (now(), str(message_id), stale_before),
            )
            return bool(cur.rowcount)


db = Database()
