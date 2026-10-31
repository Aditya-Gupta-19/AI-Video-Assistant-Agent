import pytest

from app.api import limits
from app.config import settings
from app.db.migrate import migrate
from app.db.pool import close_pool, get_pool


@pytest.fixture(scope="session", autouse=True)
def _db():
    migrate()
    yield
    close_pool()


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "work_dir", tmp_path / "work")
    limits.reset()
    with get_pool().connection() as conn:
        conn.execute("TRUNCATE jobs CASCADE")
    yield


def expire_lease(job_id: str) -> None:
    with get_pool().connection() as conn:
        conn.execute("UPDATE jobs SET locked_until = now() - interval '1 second' WHERE id=%s", (job_id,))
