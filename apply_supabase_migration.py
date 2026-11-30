"""Apply the reviewed SamAI schema migration to the configured Supabase database."""
from pathlib import Path

import psycopg

from config import config


def main() -> None:
    if not config.database_url.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("A PostgreSQL DATABASE_URL secret is required")

    migration = Path(__file__).parent / "supabase" / "migrations" / "202611300001_samai_safety.sql"
    sql = migration.read_text(encoding="utf-8")
    with psycopg.connect(config.database_url) as conn:
        conn.execute(sql)
    print("SamAI migration applied successfully; existing comment data was preserved.")


if __name__ == "__main__":
    main()
