"""Apply migrations/*.sql in filename order, once each. Run: python -m app.db.migrate"""
from pathlib import Path

from app.db.pool import close_pool, get_pool

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
LOCK_ID = 727001  # advisory lock so two booting instances don't migrate at once


def migrate() -> list[str]:
    applied: list[str] = []
    with get_pool().connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            conn.execute(f.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
    return applied


if __name__ == "__main__":
    print("applied:", migrate())
    close_pool()
