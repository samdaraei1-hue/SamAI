"""Run exactly one Supabase-state-backed comment batch on a GitHub runner."""
import os
from datetime import datetime, timedelta, timezone

from config import config
from database import db
from worker import worker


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
    print("Recent statuses: " + ", ".join(f"{r['status']}={r['count']}" for r in recent))
    print("Open queue: " + (", ".join(f"{r['status']}={r['count']}" for r in queue) or "empty"))
    usage = db.usage_today()
    print(f"Gemini usage: {usage['requests']} requests, {usage['tokens']} tokens")
    print(f"Published today: {usage['publications']}")


def main():
    if not config.database_url.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("A PostgreSQL DATABASE_URL secret is required")

    settings = db.get_settings()
    if "comment_cutoff_date" not in settings:
        settings["comment_cutoff_date"] = config.comment_cutoff_date
        db.save_settings({"comment_cutoff_date": config.comment_cutoff_date})
    config.update(settings)

    operation = os.getenv("WORKER_OPERATION", "scheduled").strip().lower()
    if operation == "stats":
        print_stats(settings)
        return
    if operation not in {"scheduled", "catchup", "reconcile"}:
        raise RuntimeError("Unsupported worker operation")
    if config.global_pause or config.emergency_stop or settings.get("meta_circuit_open"):
        print("Operator pause or Meta circuit is active; queue left untouched.")
        return

    # The routine schedule consumes only webhook-enqueued work. Full media
    # discovery is reserved for one-off backlog recovery and manual repair.
    discover = operation in {"catchup", "reconcile"}
    reconcile_reels = operation == "scheduled"
    result = worker.cycle(discover=discover, reconcile_reels=reconcile_reels)
    mode = "full reconciliation" if discover else "webhook queue + recent Reels" if reconcile_reels else "webhook queue"
    print(f"Cycle complete ({mode}): discovered {result['found']} media; processed {result['processed']} comments.")


if __name__ == "__main__":
    main()
