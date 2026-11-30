from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import time
from pathlib import Path

from config import config
from database import db, normalize_timestamp
from instagram_api import InstagramAPI, InstagramError
from think_tank import QuotaReached, think_tank

log = logging.getLogger("samai")
CREATOR_MENTION = re.compile(r"(?<![\w.])@samienergy\b", re.IGNORECASE)


def thread_reply_addresses_creator(reply, parent_is_own=False):
    return bool(parent_is_own or CREATOR_MENTION.search(reply or ""))


def filter_queued_thread_replies(items, api, database):
    """Recheck persisted thread replies before AI processing/publishing."""
    parent_cache = {}
    eligible = []
    for item in items:
        parent_id = item.get("parent_comment_id")
        if not parent_id or CREATOR_MENTION.search(item.get("text") or ""):
            eligible.append(item)
            continue
        try:
            parent_id = str(parent_id)
            if parent_id not in parent_cache:
                parent_cache[parent_id] = api.comment(parent_id)
            parent_is_own = api.is_own(parent_cache[parent_id])
        except InstagramError as exc:
            database.update_comment(item["id"], "retry", error=f"thread_parent_check_failed_http_{exc.status or 'network'}")
            if exc.category in {"security", "rate_limit", "meta_circuit_open", "meta_rate_limit_cooldown"}:
                return eligible, True
            continue
        except Exception as exc:
            database.update_comment(item["id"], "retry", error=f"thread_parent_check_failed_{type(exc).__name__}")
            continue
        if parent_is_own:
            eligible.append(item)
        else:
            database.update_comment(
                item["id"], "skipped",
                decision="Thread reply addressed another commenter, not SamAI.",
                quality_flags=["thread_reply_not_addressed_to_creator"],
            )
    return eligible, False
try:
    HISTORICAL_TEST_IDS = {str(x) for x in json.loads((Path(__file__).parent / "historical_test_ids.json").read_text(encoding="utf-8"))}
except (OSError, ValueError, KeyError, TypeError):
    HISTORICAL_TEST_IDS = set()


class Worker:
    def __init__(self, api=None, tank=None, database=None):
        self.api, self.tank, self.db = api or InstagramAPI(), tank or think_tank, database or db
        self.thread = None
        self.stop_event = threading.Event()
        self.cycle_lock = threading.Lock()
        self.last_cycle = None
        self.last_error = None
        self.enabled = False

    def start(self):
        if self.thread and self.thread.is_alive():
            return False
        self.stop_event.clear(); self.enabled = True
        self.thread = threading.Thread(target=self.run, name="samai-worker", daemon=True)
        self.thread.start()
        return True

    def stop(self):
        self.enabled = False; self.stop_event.set()
        return True

    def run(self):
        while not self.stop_event.is_set():
            try:
                if not config.emergency_stop and not config.global_pause:
                    self.cycle()
            except Exception as exc:
                # Never persist/log credentials, request URLs, or raw provider errors.
                self.last_error = type(exc).__name__
                log.error("Worker cycle failed (%s)", type(exc).__name__)
            self.last_cycle = time.time()
            self.stop_event.wait(config.poll_seconds)

    def cycle(self, discover=True, reconcile_reels=False):
        settings = self._refresh_persistent_controls()
        meta_allowed, _ = self.db.meta_gate()
        if config.emergency_stop or config.global_pause or settings.get("meta_circuit_open") or not meta_allowed:
            return {"found": 0, "processed": 0}
        if not self.cycle_lock.acquire(blocking=False):
            return {"found": 0, "processed": 0}
        lock_context = self.db.worker_lock()
        lock_entered = False
        try:
            acquired = lock_context.__enter__()
            lock_entered = True
            if not acquired:
                return {"found": 0, "processed": 0, "busy": True}
            self.db.recover_interrupted_work(config.stale_worker_item_seconds)
            self._recover_uncertain(limit=config.max_worker_items_per_cycle)
            meta_allowed, _ = self.db.meta_gate()
            if not meta_allowed:
                return {"found": 0, "processed": 0, "paused": True}
            found = 0
            if not self._process_webhook_events(limit=config.max_worker_items_per_cycle):
                return {"found": 0, "processed": 0, "paused": True}
            meta_allowed, _ = self.db.meta_gate()
            if not meta_allowed:
                return {"found": 0, "processed": 0, "paused": True}
            media_items = (self.api.media() if discover else self.api.recent_reels() if reconcile_reels else ())
            for media in media_items:
                settings = self._refresh_persistent_controls()
                if config.emergency_stop or config.global_pause or self._background_stopping():
                    break
                self.db.save_media(media); found += 1
                print(f"Scanning media item {found}...", flush=True)
                comments_seen = 0
                recent_comments = []
                for comment in self.api.comments(str(media["id"])):
                    comments_seen += 1
                    # Refresh the remote stop/pause control periodically,
                    # rather than opening a new database connection for
                    # every comment during discovery.
                    if comments_seen == 1 or comments_seen % 25 == 0:
                        settings = self._refresh_persistent_controls()
                    if config.emergency_stop or config.global_pause or self._background_stopping():
                        break
                    # Creator posts are never replied to; own comments are excluded.
                    if self.api.is_own(comment) or comment.get("hidden"):
                        continue
                    source_timestamp = normalize_timestamp(comment.get("timestamp"))
                    if not source_timestamp or source_timestamp < config.comment_cutoff_utc:
                        # Do not backfill old or undated comments into the generation queue.
                        existing = self.db.get_comment(str(comment["id"]))
                        if existing and existing["status"] in {"pending", "retry", "drafted", "processing"}:
                            self.db.save_comment(comment, media["id"])
                            self.db.update_comment(comment["id"], "skipped", decision="Comment is older than the configured start date or has no timestamp.", quality_flags=["before_cutoff_or_undated"])
                        continue
                    recent_comments.append(comment)
                self.db.save_comments(recent_comments, media["id"])
                for comment in recent_comments:
                    if (comment.get("parent_id") and not thread_reply_addresses_creator(
                            comment.get("text"), comment.get("parent_is_own", False))):
                        existing = self.db.get_comment(str(comment["id"]))
                        if not existing or existing.get("status") not in {
                            "published", "replied_elsewhere", "publishing", "uncertain"
                        }:
                            self.db.update_comment(
                                comment["id"], "skipped",
                                decision="Thread reply addressed another commenter, not SamAI.",
                                quality_flags=["thread_reply_not_addressed_to_creator"],
                            )
                        continue
                    if str(comment["id"]) in HISTORICAL_TEST_IDS:
                        self.db.update_comment(comment["id"], "skipped", decision="Historical regression comment; excluded from automatic publishing.", quality_flags=["historical_test_data"])
                        continue
                    # Replies to a comment are separate work items. Instagram
                    # publishes the response in their top-level thread.
                    if not comment.get("parent_id"):
                        try:
                            creator_replies = self.api.creator_replies(comment["id"], existing=comment.get("replies"))
                        except InstagramError as exc:
                            status = "retry" if exc.transient else "error"
                            self.db.update_comment(comment["id"], status, error=f"reply_check_failed_http_{exc.status or 'network'}")
                            if exc.category in {"security", "rate_limit", "meta_circuit_open", "meta_rate_limit_cooldown"}:
                                return {"found": found, "processed": 0, "paused": True}
                            continue
                        if creator_replies:
                            reply = creator_replies[0]
                            self.db.update_comment(comment["id"], "replied_elsewhere", reply=reply.get("text") or "", published_reply_id=reply.get("id"), decision="An existing creator reply was found.")
            cycle_remaining = min(config.max_replies_cycle, config.max_worker_items_per_cycle)
            publication_slots = (max(0, config.max_publications_day - self.db.usage_today()["publications"])
                                 if config.max_publications_day else cycle_remaining)
            # Previously reviewed replies can be published directly without
            # spending another model call; _publish still checks for duplicates.
            drafts = self.db.drafted(min(cycle_remaining, publication_slots))
            for item in drafts:
                settings = self._refresh_persistent_controls()
                if config.emergency_stop or config.global_pause or self._background_stopping():
                    break
                self._publish(item, item["reply"], item.get("decision") or "Previously reviewed reply.", json.loads(item.get("quality_flags") or "[]"))
            cycle_remaining = max(0, cycle_remaining - len(drafts))
            publication_slots = (max(0, config.max_publications_day - self.db.usage_today()["publications"])
                                 if config.max_publications_day else cycle_remaining)
            pending = self.db.pending(min(cycle_remaining, publication_slots))
            pending = [x for x in pending if x["attempts"] <= config.max_retries]
            pending, thread_check_paused = filter_queued_thread_replies(pending, self.api, self.db)
            if thread_check_paused:
                return {"found": found, "processed": 0, "paused": True}
            batch_total = 0
            for batch in self._chunks(pending):
                settings = self._refresh_persistent_controls()
                if config.emergency_stop or config.global_pause or self._background_stopping():
                    break
                batch_total += len(batch)
                for item in batch:
                    self.db.update_comment(item["id"], "processing", attempts=item["attempts"] + 1, error=None)
                try:
                    results = self.tank.process(batch)
                except QuotaReached:
                    # Quota exhaustion is a wait condition, not a failed content attempt.
                    for item in batch: self.db.update_comment(item["id"], "retry", attempts=item["attempts"], error="Daily Gemini quota reached")
                    break
                except Exception as exc:
                    for item in batch:
                        status = "retry" if item["attempts"] < config.max_retries else "error"
                        self.db.update_comment(item["id"], status, error=type(exc).__name__)
                    continue
                by_id = {str(r["id"]): r for r in results}
                for item in batch:
                    settings = self._refresh_persistent_controls()
                    result = by_id[str(item["id"])]
                    decision = (result.get("summary") or "")[:500]
                    flags = result.get("flags") or []
                    reply = (result.get("reply") or "").strip()
                    action = result.get("action")
                    if action == "skip" or not reply:
                        self.db.update_comment(item["id"], "skipped", reply=reply, decision=decision, quality_flags=flags)
                    elif action == "retry":
                        self.db.update_comment(item["id"], "retry" if item["attempts"] < config.max_retries else "skipped", reply=reply, decision=decision, quality_flags=flags)
                    elif action == "publish":
                        self.db.update_comment(item["id"], "drafted", reply=reply, decision=decision, quality_flags=flags)
                        if config.auto_publish and not config.dry_run and not config.global_pause and not config.emergency_stop and not self._background_stopping():
                            self._publish(item, reply, decision, flags)
            self.db.cleanup()
            return {"found": found, "processed": batch_total}
        finally:
            try:
                if lock_entered:
                    lock_context.__exit__(None, None, None)
            finally:
                self.cycle_lock.release()

    def _process_webhook_events(self, limit=5):
        for event in self.db.webhook_pending(limit):
            attempts = int(event.get("attempts") or 0) + 1
            try:
                comment = self.api.comment(event["comment_id"])
                if not isinstance(comment, dict) or not comment.get("id"):
                    self.db.update_webhook(event["comment_id"], "ignored", error="comment_not_available", attempts=attempts)
                    continue
                media_id = str(event["media_id"])
                media = self.db.get_media(media_id)
                if not media or not media.get("caption"):
                    media = self.api.media_details(media_id)
                    self.db.save_media(media)
                comment["parent_id"] = comment.get("parent_id") or event.get("parent_comment_id")
                source_timestamp = normalize_timestamp(comment.get("timestamp"))
                if not source_timestamp or source_timestamp < config.comment_cutoff_utc:
                    self.db.update_webhook(event["comment_id"], "ignored", error="before_cutoff_or_undated", attempts=attempts)
                    continue
                if self.api.is_own(comment) or comment.get("hidden"):
                    self.db.update_webhook(event["comment_id"], "ignored", error="own_or_hidden_comment", attempts=attempts)
                    continue
                if comment.get("parent_id"):
                    parent = self.api.comment(str(comment["parent_id"]))
                    parent_is_own = self.api.is_own(parent)
                    if not thread_reply_addresses_creator(comment.get("text"), parent_is_own):
                        self.db.update_webhook(
                            event["comment_id"], "ignored",
                            error="thread_reply_not_addressed_to_creator", attempts=attempts,
                        )
                        continue
                    comment["parent_is_own"] = parent_is_own
                    comment["thread_context"] = f"Ù†Ø¸Ø± Ø§ØµÙ„ÛŒ: {(parent.get('text') or '')[:700]}"
                self.db.save_comment(comment, media_id)
                self.db.update_webhook(event["comment_id"], "queued", attempts=attempts)
            except InstagramError as exc:
                state = "error" if attempts >= config.max_retries and exc.category not in {"security", "rate_limit"} else "retry"
                self.db.update_webhook(event["comment_id"], state, error=exc.category or "meta_api_error", attempts=attempts)
                if exc.category in {"security", "rate_limit", "meta_circuit_open", "meta_rate_limit_cooldown"}:
                    return False
            except Exception as exc:
                state = "error" if attempts >= config.max_retries else "retry"
                self.db.update_webhook(event["comment_id"], state, error=type(exc).__name__, attempts=attempts)
        return True

    @staticmethod
    def _chunks(items):
        """Cap both comment count and estimated prompt size before tokenization."""
        chunks, current, chars = [], [], 0
        for item in items:
            size = min(1000, len(item.get("text") or "")) + min(700, len(item.get("caption") or "")) + min(1600, len(item.get("thread_context") or "")) + 160
            if current and (len(current) >= config.batch_size or chars + size > config.max_batch_chars):
                chunks.append(current); current, chars = [], 0
            current.append(item); chars += size
        if current: chunks.append(current)
        return chunks

    def _background_stopping(self):
        return threading.current_thread() is self.thread and self.stop_event.is_set()

    def _refresh_persistent_controls(self):
        values = self.db.get_settings()
        config.update(values)
        return values

    def _recover_uncertain(self, limit=5):
        if not config.auto_publish or config.dry_run:
            return
        for item in self.db.uncertain(limit=limit):
            try:
                # The GET is the required idempotency check after a lost POST result.
                target_id = str(item.get("parent_comment_id") or item["id"])
                existing = self.api.creator_replies(target_id)
                matched = next((reply for reply in existing if (reply.get("text") or "").strip() == (item.get("reply") or "").strip()), None)
                if matched:
                    self.db.update_comment(item["id"], "published", reply=matched.get("text") or item.get("reply") or "", published_reply_id=matched.get("id"), decision="The reply was found while recovering an uncertain publication.")
                elif existing and not item.get("parent_comment_id"):
                    self.db.update_comment(item["id"], "replied_elsewhere", reply=existing[0].get("text") or "", published_reply_id=existing[0].get("id"), decision="A creator reply was found while recovering uncertain publication.")
                elif item.get("reply"):
                    self.db.update_comment(item["id"], "drafted", decision="Instagram confirmed no creator reply; publication can safely be attempted again.")
                    self._publish(item, item["reply"], item.get("decision") or "", json.loads(item.get("quality_flags") or "[]"))
            except InstagramError as exc:
                # Keep uncertain for the next cycle; never publish without a successful GET.
                if exc.category in {"security", "rate_limit", "meta_circuit_open", "meta_rate_limit_cooldown"}:
                    break
                continue

    def _publish(self, item, reply, decision, flags):
        if self._background_stopping() or config.global_pause or config.emergency_stop:
            self.db.update_comment(item["id"], "drafted", reply=reply, decision="Publication paused by operator control.", quality_flags=flags)
            return
        usage = self.db.usage_today()
        if config.max_publications_day and usage["publications"] >= config.max_publications_day:
            self.db.update_comment(item["id"], "drafted", decision="Daily publication budget reached; held as draft.", quality_flags=flags)
            return
        try:
            target_id = str(item.get("parent_comment_id") or item["id"])
            existing = self.api.creator_replies(target_id)
        except InstagramError as exc:
            # A bad or inaccessible comment must not abort the rest of the queue.
            # Never post unless the duplicate check succeeded.
            status = "retry" if exc.transient else "error"
            self.db.update_comment(item["id"], status, error=f"reply_check_failed_http_{exc.status or 'network'}")
            return
        matching_reply = next((entry for entry in existing if (entry.get("text") or "").strip() == reply.strip()), None)
        if matching_reply:
            self.db.update_comment(item["id"], "published", reply=matching_reply.get("text") or reply, published_reply_id=matching_reply.get("id"), decision="The same creator reply already exists; duplicate publication prevented.", quality_flags=flags)
            return
        if existing and not item.get("parent_comment_id"):
            self.db.update_comment(item["id"], "replied_elsewhere", reply=existing[0].get("text") or reply, published_reply_id=existing[0].get("id"), decision="A creator reply already exists; duplicate publication prevented.", quality_flags=flags)
            return
        # Persist intent before the irreversible call; restart recovery checks Instagram first.
        self.db.update_comment(item["id"], "publishing", reply=reply, decision=decision, quality_flags=flags)
        try:
            response = self.api.publish_reply(target_id, reply)
            self.db.update_comment(item["id"], "published", published_reply_id=str(response.get("id", "")), reply=reply, decision=decision, quality_flags=flags, error=None)
        except InstagramError as exc:
            if exc.category == "rate_limit":
                self.db.update_comment(item["id"], "retry", reply=reply, decision=decision, quality_flags=flags, error="meta_rate_limit")
                return
            if exc.category == "security":
                self.db.update_comment(item["id"], "error", reply=reply, decision=decision, quality_flags=flags, error="meta_security_or_permission_error")
                return
            if exc.status is None or exc.transient:
                try:
                    if self.api.already_replied(target_id, reply):
                        self.db.update_comment(item["id"], "published", published_reply_id="verified_after_uncertain_result", reply=reply, decision=decision, quality_flags=flags)
                        return
                except InstagramError:
                    self.db.update_comment(item["id"], "uncertain", reply=reply, decision="Could not verify an uncertain publication result; automatic retry disabled.", quality_flags=flags, error="uncertain_publication")
                    return
            self.db.update_comment(item["id"], "retry" if exc.transient else "error", reply=reply, decision=decision, quality_flags=flags, error=str(exc))

    def status(self):
        return {"running": bool(self.thread and self.thread.is_alive() and self.enabled), "last_cycle": self.last_cycle, "last_error": self.last_error}


worker = Worker()
