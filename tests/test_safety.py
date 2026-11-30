import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import config
from dashboard import parse_instagram_comment_events, valid_meta_signature
from database import Database
from instagram_api import InstagramAPI, InstagramError


class FakeResponse:
    def __init__(self, payload, status=400, headers=None):
        self.payload = payload
        self.status_code = status
        self.ok = status < 400
        self.headers = headers or {}

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


class SafetyTests(unittest.TestCase):
    def test_scheduled_worker_uses_webhook_queue_and_manual_reconcile_scans_media(self):
        import os
        import run_worker_once

        settings = {"comment_cutoff_date": config.comment_cutoff_date}
        with patch.object(run_worker_once.config, "database_url", "postgresql://test/db"), \
             patch.object(run_worker_once.db, "get_settings", return_value=settings), \
             patch.object(run_worker_once.db, "save_settings"), \
             patch.object(run_worker_once.config, "global_pause", False), \
             patch.object(run_worker_once.config, "emergency_stop", False), \
             patch.object(run_worker_once.db, "meta_gate", return_value=(True, None)):
            for operation, expected_discovery, expected_reels in (
                ("scheduled", False, True), ("catchup", True, False), ("reconcile", True, False)
            ):
                with self.subTest(operation=operation), patch.dict(os.environ, {"WORKER_OPERATION": operation}), \
                     patch.object(run_worker_once.worker, "cycle", return_value={"found": 0, "processed": 0}) as cycle:
                    run_worker_once.main()
                    cycle.assert_called_once_with(discover=expected_discovery, reconcile_reels=expected_reels)

    def test_worker_api_requires_shared_secret_and_runs_only_one_cycle(self):
        from fastapi.testclient import TestClient
        import dashboard

        with patch.object(config, "worker_shared_secret", "w" * 40), \
             patch.object(config, "dashboard_api_key", "d" * 40), \
             patch.object(dashboard.db, "meta_gate", return_value=(True, None)), \
             patch.object(dashboard.worker, "cycle", return_value={"found": 0, "processed": 0}) as cycle:
            client = TestClient(dashboard.app)
            self.assertEqual(client.post("/api/internal/worker/cycle").status_code, 401)
            response = client.post("/api/internal/worker/cycle", headers={"Authorization": "Bearer " + "w" * 40})
            self.assertEqual(response.status_code, 200)
            cycle.assert_called_once_with(discover=False)
            self.assertEqual(client.get("/api/status").status_code, 401)

    def test_postgres_shared_lock_semantics_simulated_with_two_sqlite_clients(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locks.sqlite"
            first, second = Database(path), Database(path)
            with first.worker_lock() as acquired_first:
                self.assertTrue(acquired_first)
                with second.worker_lock() as acquired_second:
                    self.assertFalse(acquired_second)
            with second.worker_lock() as acquired_after_release:
                self.assertTrue(acquired_after_release)

    def test_interrupted_publish_is_held_for_duplicate_check_and_old_items_are_excluded(self):
        from datetime import datetime, timedelta, timezone
        with tempfile.TemporaryDirectory() as tmp:
            database = Database(Path(tmp) / "recovery.sqlite")
            database.save_media({"id": "m1"})
            fresh = datetime.now(timezone.utc).isoformat()
            stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            database.save_comment({"id": "fresh", "text": "new", "timestamp": fresh}, "m1")
            database.save_comment({"id": "old", "text": "old", "timestamp": stale}, "m1")
            database.update_comment("fresh", "publishing", reply="uncertain reply")
            database.update_comment("old", "publishing", reply="old reply")
            cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            with database.connect() as conn:
                conn.execute("UPDATE comments SET updated_at=? WHERE id IN ('fresh','old')", (cutoff,))
            database.recover_interrupted_work(stale_seconds=60)
            self.assertEqual(database.get_comment("fresh")["status"], "uncertain")
            self.assertEqual(database.get_comment("old")["status"], "uncertain")
            with patch.object(config, "comment_cutoff_date", datetime.now(timezone.utc).date().isoformat()):
                self.assertEqual([item["id"] for item in database.uncertain()], ["fresh"])

    def test_permission_error_persists_full_safe_meta_diagnostics_and_opens_circuit(self):
        secret = "sensitive-ig-token"
        response = FakeResponse({"error": {
            "message": f"Permission denied; access_token={secret}",
            "type": "OAuthException", "code": 200, "error_subcode": 1815001,
            "fbtrace_id": "A1B2C3TRACE",
        }})
        session = FakeSession(response)
        with tempfile.TemporaryDirectory() as tmp:
            database = Database(Path(tmp) / "meta.sqlite")
            api = InstagramAPI(session, database)
            with patch("instagram_api.config.instagram_token", secret):
                with self.assertRaises(InstagramError) as caught:
                    api._request("GET", "17800000000000000/media")
                self.assertEqual(caught.exception.category, "security")
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(database.meta_gate(), (False, "meta_circuit_open"))
                with self.assertRaises(InstagramError):
                    api._request("GET", "17800000000000000/media")
                self.assertEqual(len(session.calls), 1)
                rows = database.dashboard_data()["errors"]
                self.assertTrue(any("1815001" in row["error"] and "A1B2C3TRACE" in row["error"] for row in rows))
                self.assertTrue(all(secret not in row["error"] for row in rows))

    def test_rate_limit_with_missing_reset_stays_open_for_manual_review(self):
        response = FakeResponse({"error": {"message": "Page limit reached", "code": 80001, "fbtrace_id": "TRACE"}}, 400)
        session = FakeSession(response)
        with tempfile.TemporaryDirectory() as tmp:
            database = Database(Path(tmp) / "rate-open.sqlite")
            api = InstagramAPI(session, database)
            with patch("instagram_api.config.instagram_token", "fake-token"):
                with self.assertRaises(InstagramError) as caught:
                    api._request("GET", "17800000000000000/media")
            self.assertEqual(caught.exception.category, "rate_limit")
            self.assertEqual(database.meta_gate(), (False, "meta_circuit_open"))
            self.assertEqual(len(session.calls), 1)

    def test_meta_webhook_signature_and_payload_validation_are_deterministic(self):
        secret = "test-app-secret"
        payload = {
            "object": "instagram",
            "entry": [{"id": "ig-user-1", "time": 1790000000, "changes": [
                {"field": "comments", "value": {
                    "id": "comment-1", "text": "hello", "media": {"id": "media-1"},
                    "parent_id": "parent-1",
                }},
                {"field": "story_insights", "value": {"media_id": "ignore"}},
            ]}],
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        self.assertTrue(valid_meta_signature(raw, signature, secret))
        self.assertFalse(valid_meta_signature(raw, "sha256=bad", secret))
        self.assertFalse(valid_meta_signature(raw, signature, "wrong-secret"))
        events = parse_instagram_comment_events(payload, "ig-user-1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["comment_id"], "comment-1")
        self.assertEqual(events[0]["parent_comment_id"], "parent-1")
        self.assertEqual(parse_instagram_comment_events(payload, "other-user"), [])

    def test_duplicate_webhook_comment_id_is_idempotent(self):
        event = {"comment_id": "c1", "media_id": "m1", "text": "hello"}
        with tempfile.TemporaryDirectory() as tmp:
            database = Database(Path(tmp) / "webhooks.sqlite")
            self.assertEqual(database.enqueue_webhook_events([event]), 1)
            self.assertEqual(database.enqueue_webhook_events([event]), 0)
            self.assertEqual([x["comment_id"] for x in database.webhook_pending()], ["c1"])


if __name__ == "__main__":
    unittest.main()
