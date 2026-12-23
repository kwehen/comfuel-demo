"""Schema and a minimal psycopg connection pool.

The pool uses plain psycopg.connect so ddtrace's psycopg integration traces
every query. correlation-db-api, retention-job and seed-history share the DDL.
"""
import logging
import queue
import time
from contextlib import contextmanager

import psycopg

from .config import db_conninfo

log = logging.getLogger("comfuel.db")

# serial_number and created_at are intentionally NOT indexed so the
# by-serial lookup, the daily report and the retention scan are slow
# queries that Database Monitoring can surface.
SCHEMA = """
CREATE TABLE IF NOT EXISTS tank_correlation (
    tank_id          text PRIMARY KEY,
    serial_number    text NOT NULL,
    barcode_serial   text,
    plant            text NOT NULL,
    line             text NOT NULL,
    oem              text,
    part_number      text,
    status           text NOT NULL DEFAULT 'COMPLETE',
    vision_result    jsonb,
    image_uris       text[],
    log_ref          text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    retention_until  timestamptz,
    archived_at      timestamptz
);
CREATE TABLE IF NOT EXISTS plant_stats (
    plant       text PRIMARY KEY,
    records     bigint NOT NULL DEFAULT 0,
    updated_at  timestamptz
);
CREATE TABLE IF NOT EXISTS line_state (
    plant             text NOT NULL,
    line              text NOT NULL,
    state             text NOT NULL DEFAULT 'running',
    cause             text,
    since             timestamptz NOT NULL DEFAULT now(),
    manual_down       boolean NOT NULL DEFAULT false,
    manual_cause      text,
    first_hold_at     timestamptz,
    last_hold_cause   text,
    last_complete_at  timestamptz,
    PRIMARY KEY (plant, line)
);
CREATE TABLE IF NOT EXISTS tank_state (
    tank_id        text PRIMARY KEY,
    serial_number  text,
    plant          text NOT NULL,
    line           text NOT NULL,
    oem            text,
    part_number    text,
    state          text NOT NULL,
    failed_step    text,
    reason         text,
    step_results   jsonb,
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS seed_runs (
    name          text PRIMARY KEY,
    records       integer NOT NULL,
    completed_at  timestamptz NOT NULL DEFAULT now()
);
"""


def connect(**overrides) -> psycopg.Connection:
    info = db_conninfo()
    info.update(overrides)
    return psycopg.connect(**info)


def ensure_schema(retries: int = 30, delay: float = 2.0) -> None:
    """Create tables, retrying while Postgres starts. Serialised with an advisory lock."""
    for attempt in range(1, retries + 1):
        try:
            with connect(autocommit=True) as conn:
                conn.execute("SELECT pg_advisory_lock(424242)")
                try:
                    conn.execute(SCHEMA)
                finally:
                    conn.execute("SELECT pg_advisory_unlock(424242)")
            return
        except psycopg.OperationalError as exc:
            log.warning("postgres not ready (attempt %s): %s", attempt, exc)
            time.sleep(delay)
    raise RuntimeError("postgres did not become ready")


class Pool:
    """Tiny fixed-size pool. options are applied once per new connection."""

    def __init__(self, size: int, options: tuple = ()):
        self.size = size
        self.options = options
        self._idle = queue.LifoQueue()
        self._slots = queue.Queue()
        for _ in range(size):
            self._slots.put(None)

    def _new(self) -> psycopg.Connection:
        conn = connect()
        for stmt in self.options:
            conn.execute(stmt)
        conn.commit()
        return conn

    @contextmanager
    def connection(self, timeout: float = 10.0):
        self._slots.get(timeout=timeout)
        conn = None
        try:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                conn = self._new()
            yield conn
            conn.commit()
        except Exception:
            if conn is not None and not conn.closed:
                conn.rollback()
            raise
        finally:
            if conn is not None and not conn.closed and not conn.broken:
                self._idle.put(conn)
            self._slots.put(None)
