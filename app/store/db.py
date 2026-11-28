"""Postgres connection pool and schema.

All tables are created idempotently at startup, so `docker compose up` on an
empty volume just works and two replicas starting together do not race
(CREATE ... IF NOT EXISTS under an advisory lock).
"""
from __future__ import annotations

import os
import time

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = """
-- Immutable rule-set versions. A version is never edited after insert.
CREATE TABLE IF NOT EXISTS rule_sets (
    version     INT PRIMARY KEY,
    rules       JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Exactly one row: which version is live. Publishing = one UPDATE of this row.
CREATE TABLE IF NOT EXISTS active_rule_set (
    singleton    BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    version      INT NOT NULL REFERENCES rule_sets(version),
    published_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every quote stores the version and inputs it was priced with, for replay.
CREATE TABLE IF NOT EXISTS quotes (
    quote_id    TEXT PRIMARY KEY,
    version     INT NOT NULL REFERENCES rule_sets(version),
    cart        JSONB NOT NULL,
    context     JSONB NOT NULL,
    result      JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One order per requested quote (source_quote_id UNIQUE makes ordering idempotent).
-- quote_id is the quote actually charged: it differs from source_quote_id when a
-- once-per-N-days offer was lost to another branch and the cart was repriced.
CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT PRIMARY KEY,
    source_quote_id TEXT NOT NULL UNIQUE REFERENCES quotes(quote_id),
    quote_id        TEXT NOT NULL REFERENCES quotes(quote_id),
    customer_id  TEXT,
    status       TEXT NOT NULL CHECK (status IN ('placed', 'confirmed', 'cancelled')),
    total        BIGINT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS orders_customer_confirmed
    ON orders (customer_id, confirmed_at) WHERE status = 'confirmed';

-- Once-per-N-days claims. One row per (customer, rule): the primary key is
-- what makes two branches racing for the same customer serialize on one row
-- instead of taking a global lock.
CREATE TABLE IF NOT EXISTS customer_claims (
    customer_id  TEXT NOT NULL,
    rule_id      TEXT NOT NULL,
    order_id     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('reserved', 'confirmed', 'released')),
    window_days  INT NOT NULL,
    claimed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    hold_until   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (customer_id, rule_id)
);
"""

_pool: ConnectionPool | None = None


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/pricing")


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(database_url(), min_size=2, max_size=int(os.environ.get("DB_POOL", "10")),
                               kwargs={"row_factory": dict_row}, open=True)
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def init_schema(retries: int = 30) -> None:
    """Create tables, waiting for Postgres to come up (compose start order)."""
    last = None
    for _ in range(retries):
        try:
            with get_pool().connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(42)")  # replicas start together
                conn.execute(SCHEMA)
            return
        except Exception as e:  # noqa: BLE001 - retry any startup error
            last = e
            time.sleep(1)
    raise RuntimeError(f"database not reachable: {last}")