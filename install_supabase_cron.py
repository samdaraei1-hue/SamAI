"""Install Supabase as the sole 90-minute dispatcher for the GitHub worker."""
from __future__ import annotations

import psycopg

from config import config


REPOSITORY = "samdaraei1-hue/SamAI"
WORKFLOW = "samai-worker.yml"
TOKEN_SECRET = "samai_github_dispatch_token"
WORKER_JOBS = {
    "samai-worker-90m-a": "0 0,3,6,9,12,15,18,21 * * *",
    "samai-worker-90m-b": "30 1,4,7,10,13,16,19,22 * * *",
}
CLEANUP_JOB = "samai-cron-history-cleanup"


def main() -> None:
    if not config.database_url.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("A Supabase PostgreSQL DATABASE_URL is required")

    dispatch_sql = f"""
        SELECT net.http_post(
            url := 'https://api.github.com/repos/{REPOSITORY}/actions/workflows/{WORKFLOW}/dispatches',
            headers := jsonb_build_object(
                'Accept', 'application/vnd.github+json',
                'Authorization', 'Bearer ' || (
                    SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = '{TOKEN_SECRET}'
                ),
                'X-GitHub-Api-Version', '2022-11-28',
                'Content-Type', 'application/json'
            ),
            body := jsonb_build_object(
                'ref', 'main',
                'inputs', jsonb_build_object('operation', 'scheduled')
            ),
            timeout_milliseconds := 10000
        );
    """

    with psycopg.connect(config.database_url) as conn:
        secret_exists = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM vault.decrypted_secrets WHERE name=%s)",
            (TOKEN_SECRET,),
        ).fetchone()[0]
        if not secret_exists:
            raise RuntimeError("Supabase Vault is missing samai_github_dispatch_token")

        # Remove the failed 20-minute legacy dispatcher and any Vercel-worker job.
        for old_name in ("samai-github-worker", "samai-single-worker", *WORKER_JOBS, CLEANUP_JOB):
            for row in conn.execute("SELECT jobid FROM cron.job WHERE jobname=%s", (old_name,)).fetchall():
                conn.execute("SELECT cron.unschedule(%s)", (row[0],))

        for name, schedule in WORKER_JOBS.items():
            conn.execute("SELECT cron.schedule(%s,%s,%s)", (name, schedule, dispatch_sql))

        # One bounded backlog pass at installation time; recurring jobs remain
        # on the requested 90-minute cadence. The same queue and safety gates apply.
        catchup_sql = dispatch_sql.replace("'scheduled'", "'catchup'")
        conn.execute(catchup_sql)

        conn.execute(
            "SELECT cron.schedule(%s,%s,%s)",
            (CLEANUP_JOB, "15 3 * * *",
             "DELETE FROM cron.job_run_details WHERE end_time < now() - interval '7 days'"),
        )

    print("Installed the Supabase 90-minute dispatcher, queued one catch-up run, and enabled 7-day Cron-history cleanup.")


if __name__ == "__main__":
    main()
