"""Run exactly one Supabase-state-backed comment batch on a GitHub runner."""
import os
from datetime import datetime, timedelta, timezone

from config import config
from credentials import apply_saved_credentials
from database import db
from worker import worker


def safe_failure_label(value):
    value = value or ""
    lowered = value.lower()
    if "quota" in lowered or "resourceexhausted" in lowered or "429" in lowered:
        return "provider_quota_or_rate_limit"
    if lowered.startswith("reply_check_failed_http_"):
        return value[:50]
    if lowered in {"meta_rate_limit", "meta_security_or_permission_error", "uncertain_publication"}:
        return lowered
    if value.isascii() and value.replace("_", "").isalnum() and len(value) <= 40:
        return value
    return "redacted_provider_error"


def print_stats(settings):
    since = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
    with db.connect() as conn:
        recent = conn.execute(
            "SELECT status,COUNT(*) AS count FROM comments WHERE updated_at>=? GROUP BY status", (since,)
        ).fetchall()
        queue = conn.execute(
            "SELECT status,COUNT(*) AS count,MIN(source_timestamp) AS oldest "
            "FROM comments WHERE status IN ('pending','retry','drafted','processing','uncertain') "
            "AND source_timestamp>=? GROUP BY status", (config.comment_cutoff_utc,)
        ).fetchall()
        failures = conn.execute(
            "SELECT status,COALESCE(error,'') AS error,COUNT(*) AS count FROM comments "
            "WHERE updated_at>=? AND status IN ('retry','error') GROUP BY status,error ORDER BY count DESC LIMIT 10",
            (since,),
        ).fetchall()
        nested = conn.execute(
            "SELECT status,COUNT(*) AS count,MIN(source_timestamp) AS oldest FROM comments "
            "WHERE parent_comment_id IS NOT NULL AND source_timestamp>=? GROUP BY status ORDER BY status",
            (config.comment_cutoff_utc,),
        ).fetchall()
    print("Recent statuses: " + ", ".join(f"{r['status']}={r['count']}" for r in recent))
    print("Open queue: " + (", ".join(f"{r['status']}={r['count']}" for r in queue) or "empty"))
    print("Recent failure types: " + (", ".join(
        f"{r['status']}:{safe_failure_label(r['error'])}={r['count']}"
        for r in failures
    ) or "none"))
    print("Nested replies by status: " + (", ".join(
        f"{r['status']}={r['count']} (oldest {r['oldest']})" for r in nested
    ) or "none found in the configured date window"))
    usage = db.usage_today()
    print(f"Gemini usage: {usage['requests']} requests, {usage['tokens']} tokens")
    print(f"Published today: {usage['publications']}")


def main():
    if not config.database_url.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("A PostgreSQL DATABASE_URL secret is required")
    apply_saved_credentials()

    settings = db.get_settings()
    if "comment_cutoff_date" not in settings:
        settings["comment_cutoff_date"] = config.comment_cutoff_date
        db.save_settings({"comment_cutoff_date": config.comment_cutoff_date})
    config.update(settings)

    operation = os.getenv("WORKER_OPERATION", "scheduled").strip().lower()
    if operation == "set-reel-limit":
        # The dashboard setting is the worker's source of truth and overrides
        # GitHub environment defaults. Sync the operator's configured limit to it.
        requested_limit = int(os.getenv("MAX_RECENT_REELS", str(config.max_recent_reels)))
        if not 0 <= requested_limit <= 50:
            raise ValueError("MAX_RECENT_REELS must be between 0 and 50")
        db.save_settings({"max_recent_reels": requested_limit})
        print(f"Saved max_recent_reels={requested_limit} to the shared worker settings.")
        return
    if operation == "stats":
        print_stats(settings)
        return
    if operation == "retry-value-errors":
        with db.connect() as conn:
            count = conn.execute(
                "UPDATE comments SET status='retry', attempts=0, error=NULL, updated_at=? "
                "WHERE status='error' AND error IN ('ValueError','JSONDecodeError') AND source_timestamp>=?",
                (datetime.now(timezone.utc).isoformat(), config.comment_cutoff_utc),
            ).rowcount
        print(f"Requeued {count} comments with invalid model output for safe retry.")
        return
    if operation not in {"scheduled", "test-one", "catchup", "reconcile"}:
        raise RuntimeError("Unsupported worker operation")
    if operation == "test-one":
        # Exercise the normal live reply path while limiting publication to one
        # comment for an operator-requested end-to-end test.
        config.max_replies_cycle = 1
        config.max_worker_items_per_cycle = 1
    if config.global_pause or config.emergency_stop or settings.get("meta_circuit_open"):
        print("Operator pause or Meta circuit is active; queue left untouched.")
        return

    # The routine schedule consumes only webhook-enqueued work. Full media
    # discovery is reserved for one-off backlog recovery and manual repair.
    # The one-comment test targets work already in the database queue. Avoid a
    # full media reconciliation here so the live test stays bounded and fast.
    discover = operation in {"catchup", "reconcile"}
    reconcile_reels = operation == "scheduled"
    result = worker.cycle(discover=discover, reconcile_reels=reconcile_reels)
    mode = "full reconciliation" if discover else "webhook queue + recent Reels" if reconcile_reels else "webhook queue"
    print(f"Cycle complete ({mode}): discovered {result['found']} media; processed {result['processed']} comments.")


if __name__ == "__main__":
    main()
