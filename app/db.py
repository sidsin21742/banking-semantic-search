"""Database access.

Every request runs inside one transaction that first tells PostgreSQL who is asking:

    SET LOCAL app.user_id = '<id>';  SET LOCAL app.user_role = 'customer' | 'admin';

The RLS policies in db/schema.sql read those settings, so a customer can only ever see
their own rows, whatever SQL the application runs. SET LOCAL ends with the transaction,
so a pooled connection never leaks one user's identity to the next request.
"""
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=10, open=False,
                      kwargs={"row_factory": dict_row})


def open_pool():
    pool.open(wait=True, timeout=15)


def close_pool():
    pool.close()


@contextmanager
def session(user: dict | None = None):
    """Yield a connection in a transaction scoped to `user` ({'id', 'role'}) or anonymous."""
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.user_id', %s, true), set_config('app.user_role', %s, true)",
                (str(user["id"]) if user else "", user["role"] if user else ""))
            yield conn
