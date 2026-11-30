"""Deprecated polling daemon entrypoint retained to fail closed on old hosts."""

raise SystemExit(
    "The legacy polling daemon is retired. Supabase Cron is the only worker scheduler."
)
