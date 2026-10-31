from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        # check: managed Postgres hosts and poolers drop idle connections; test one before handing it out
        _pool = ConnectionPool(
            settings.database_url, min_size=1, max_size=10, kwargs={"row_factory": dict_row}, open=True,
            check=ConnectionPool.check_connection,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None
