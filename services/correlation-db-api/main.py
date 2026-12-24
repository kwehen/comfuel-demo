"""correlation-db-api: the system of record tying each tank's evidence together.

Real-world stand-in: the quality database that links vision results, the
barcode, image URIs and the audit log reference for every tank.

It also owns line state (the orchestrator runs 2 replicas, this runs 1):
tank outcomes land in tank_state, and a loop evaluates every line every
5 seconds. A line is down when a printer jam is reported or when it has only
produced HOLD outcomes for LINE_HOLD_DOWN_SECONDS. Line/tank state use their
own connection pool and tables, so S2 lock contention does not block them.
Under S2 a background writer locks tank_correlation to cause lock waits and
deadlocks. Some queries are intentionally unindexed for Database Monitoring.
"""
import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from comfuel_common.chaos import chaos
from comfuel_common.config import LINES, PLANTS, env_float, env_int
from comfuel_common.db import Pool, connect, ensure_schema
from comfuel_common.errors import CorrelationTxnFailed
from comfuel_common.logs import log_event
from comfuel_common.metrics import metrics
from comfuel_common.web import make_app, run

log = logging.getLogger("correlation-db-api")

HOLD_DOWN_SECONDS = env_int("LINE_HOLD_DOWN_SECONDS", 60)
EVAL_SECONDS = env_float("LINE_EVAL_SECONDS", 5.0)
DB_FAIL_RATE = env_float("DB_FAIL_RATE", 0.0003)
RETENTION_YEARS = env_int("RETENTION_YEARS", 7)

# Main pool: lock_timeout turns long S2 lock waits into errors.
LOCK_TIMEOUT_MS = env_int("DB_LOCK_TIMEOUT_MS", 3000)
# S2 locker holds its table lock longer than LOCK_TIMEOUT_MS most of the time, so roughly 40% of
# correlation writes fail with lock timeouts (enough holds to stop a line, cause correlation.txn).
S2_HOLD = (env_float("S2_LOCK_HOLD_MIN_SECONDS", 4.0), env_float("S2_LOCK_HOLD_MAX_SECONDS", 10.0))
main_pool = Pool(env_int("DB_POOL_SIZE", 12),
                 options=(f"SET lock_timeout = '{LOCK_TIMEOUT_MS}ms'", "SET statement_timeout = '15s'"))
state_pool = Pool(4, options=("SET statement_timeout = '5s'",))


async def _startup(app):
    import asyncio
    await asyncio.to_thread(ensure_schema)
    await asyncio.to_thread(_seed_rows)
    chaos.start()
    threading.Thread(target=_line_loop, name="line-evaluator", daemon=True).start()
    threading.Thread(target=_s2_locker, name="s2-locker", daemon=True).start()


def _ready() -> None:
    with state_pool.connection() as conn:
        conn.execute("SELECT 1")


app = make_app("correlation-db-api", ready_check=_ready, startup=_startup)


class Correlation(BaseModel):
    tank_id: str
    serial_number: str
    barcode_serial: str = ""
    plant: str
    line: str
    oem: str = ""
    part_number: str = ""
    status: str = "COMPLETE"
    vision_result: dict | None = None
    image_uris: list[str] = []
    log_ref: str | None = None


class TankOutcome(BaseModel):
    tank_id: str
    serial_number: str = ""
    plant: str
    line: str
    oem: str = ""
    part_number: str = ""
    state: str
    failed_step: str | None = None
    reason: str | None = None
    step_results: dict = {}


class ManualState(BaseModel):
    down: bool
    cause: str = "printer_jam"
    source: str = "unknown"


def _seed_rows() -> None:
    with state_pool.connection() as conn:
        for plant in PLANTS:
            conn.execute("INSERT INTO plant_stats (plant) VALUES (%s) ON CONFLICT DO NOTHING", (plant,))
            for line in LINES:
                conn.execute("INSERT INTO line_state (plant, line) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (plant, line))


def _insert(conn: psycopg.Connection, rec: Correlation) -> None:
    now = datetime.now(timezone.utc)
    # Stats row first, then the insert: S2's locker takes these in the opposite order.
    conn.execute("UPDATE plant_stats SET records = records + 1, updated_at = now() WHERE plant = %s", (rec.plant,))
    conn.execute(
        "INSERT INTO tank_correlation (tank_id, serial_number, barcode_serial, plant, line, oem, part_number,"
        " status, vision_result, image_uris, log_ref, created_at, retention_until)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (tank_id) DO UPDATE SET status = EXCLUDED.status, log_ref = EXCLUDED.log_ref",
        (rec.tank_id, rec.serial_number, rec.barcode_serial, rec.plant, rec.line, rec.oem, rec.part_number,
         rec.status, Jsonb(rec.vision_result or {}), rec.image_uris, rec.log_ref, now,
         now + timedelta(days=365 * RETENTION_YEARS)),
    )
    if random.random() < DB_FAIL_RATE:
        raise CorrelationTxnFailed("serialization failure while committing correlation record")


@app.post("/correlations", status_code=201)
def create_correlation(rec: Correlation):
    try:
        with main_pool.connection() as conn:
            _insert(conn, rec)
    except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected, psycopg.errors.QueryCanceled) as exc:
        err = CorrelationTxnFailed(f"{type(exc).__name__}: {str(exc).strip().splitlines()[0]}")
        err.__cause__ = exc
        log_event(log, logging.ERROR, "correlation_txn_failed", exc=err, tank_id=rec.tank_id,
                  serial_number=rec.serial_number, plant=rec.plant, line=rec.line, step="correlation.txn")
        raise err from exc
    except CorrelationTxnFailed as exc:
        log_event(log, logging.ERROR, "correlation_txn_failed", exc=exc, tank_id=rec.tank_id,
                  serial_number=rec.serial_number, plant=rec.plant, line=rec.line, step="correlation.txn")
        raise
    return {"tank_id": rec.tank_id, "stored": True}


def _query(sql: str, params: tuple = ()) -> list:
    with main_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


@app.get("/correlations/by-serial/{serial}")
def by_serial(serial: str):
    # Slow query: sequential scan, serial_number has no index.
    rows = _query("SELECT * FROM tank_correlation WHERE serial_number = %s", (serial,))
    if not rows:
        raise HTTPException(status_code=404, detail=f"serial {serial} not found")
    return rows[0]


@app.get("/correlations/search")
def search(q: str, limit: int = 50):
    # Slow query: leading-wildcard LIKE cannot use an index.
    return _query("SELECT tank_id, serial_number, plant, line, status, created_at FROM tank_correlation"
                  " WHERE serial_number LIKE %s OR barcode_serial LIKE %s ORDER BY created_at DESC LIMIT %s",
                  (f"%{q}%", f"%{q}%", min(limit, 500)))


@app.get("/correlations/{tank_id}")
def get_correlation(tank_id: str):
    rows = _query("SELECT * FROM tank_correlation WHERE tank_id = %s", (tank_id,))
    if not rows:
        raise HTTPException(status_code=404, detail=f"tank {tank_id} not found")
    return rows[0]


@app.get("/reports/daily")
def daily_report(days: int = 1):
    # Slow query: aggregate over unindexed created_at plus a jsonb scan.
    return _query(
        "SELECT plant, line, oem, date_trunc('hour', created_at) AS hour, count(*) AS tanks,"
        " count(*) FILTER (WHERE status = 'HOLD') AS held,"
        " avg(jsonb_array_length(coalesce(vision_result->'checks', '[]'::jsonb))) AS avg_checks,"
        " sum(coalesce(array_length(image_uris, 1), 0)) AS images"
        " FROM tank_correlation WHERE created_at > now() - make_interval(days => %s)"
        " GROUP BY 1, 2, 3, 4 ORDER BY hour DESC, plant, line", (min(days, 3650),))


@app.post("/tank-state")
def record_outcome(o: TankOutcome):
    with state_pool.connection() as conn:
        conn.execute(
            "INSERT INTO tank_state (tank_id, serial_number, plant, line, oem, part_number, state, failed_step,"
            " reason, step_results) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (tank_id) DO UPDATE SET state = EXCLUDED.state, failed_step = EXCLUDED.failed_step,"
            " reason = EXCLUDED.reason, step_results = EXCLUDED.step_results, updated_at = now()",
            (o.tank_id, o.serial_number, o.plant, o.line, o.oem, o.part_number, o.state, o.failed_step,
             o.reason, Jsonb(o.step_results)))
        if o.state == "HOLD":
            conn.execute("UPDATE line_state SET first_hold_at = coalesce(first_hold_at, now()),"
                         " last_hold_cause = %s WHERE plant = %s AND line = %s", (o.failed_step, o.plant, o.line))
        else:
            conn.execute("UPDATE line_state SET first_hold_at = NULL, last_complete_at = now()"
                         " WHERE plant = %s AND line = %s", (o.plant, o.line))
    return {"tank_id": o.tank_id, "state": o.state}


@app.get("/tank-state/{tank_id}")
def get_tank_state(tank_id: str):
    with state_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute("SELECT * FROM tank_state WHERE tank_id = %s", (tank_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"tank {tank_id} not found")
    return row


@app.get("/lines")
def lines():
    with state_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT plant, line, state, cause, since, manual_down FROM line_state"
                           " ORDER BY plant, line").fetchall()


@app.post("/lines/{plant}/{line}/manual")
def manual_state(plant: str, line: str, req: ManualState):
    with state_pool.connection() as conn:
        cur = conn.execute("UPDATE line_state SET manual_down = %s, manual_cause = %s WHERE plant = %s AND line = %s",
                           (req.down, req.cause if req.down else None, plant, line))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"unknown line {plant}/{line}")
    log_event(log, logging.WARNING if req.down else logging.INFO, "manual_line_state", plant=plant, line=line,
              down=req.down, cause=req.cause, source=req.source)
    _evaluate_lines()
    return {"plant": plant, "line": line, "manual_down": req.down}


_eval_lock = threading.Lock()


def _evaluate_lines() -> None:
    """Decide running/stopped per line, emit line metrics and line_down/line_up events."""
    with _eval_lock, state_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("SELECT *, extract(epoch FROM now() - first_hold_at) AS held_for FROM line_state").fetchall()
        for row in rows:
            held = row["held_for"] is not None and row["held_for"] > HOLD_DOWN_SECONDS
            down = row["manual_down"] or held
            cause = (row["manual_cause"] or "printer_jam") if row["manual_down"] else (row["last_hold_cause"] or "unknown")
            new_state = "stopped" if down else "running"
            if new_state != row["state"]:
                cur.execute("UPDATE line_state SET state = %s, cause = %s, since = now() WHERE plant = %s AND line = %s",
                            (new_state, cause if down else None, row["plant"], row["line"]))
                log_event(log, logging.ERROR if down else logging.INFO, "line_down" if down else "line_up",
                          plant=row["plant"], line=row["line"], cause=cause if down else row["cause"],
                          held_for_seconds=row["held_for"])
            metrics.gauge("comfuel.line.state", 0 if down else 1, plant=row["plant"], line=row["line"])
            if down:
                metrics.count("comfuel.line.downtime_seconds", EVAL_SECONDS, plant=row["plant"], line=row["line"],
                              cause=cause)


def _line_loop() -> None:
    while True:
        try:
            _evaluate_lines()
        except Exception as exc:  # noqa: BLE001 - keep evaluating
            log_event(log, logging.WARNING, "line_evaluation_failed", exc=exc)
        time.sleep(EVAL_SECONDS)


def _s2_locker() -> None:
    """S2: a competing batch writer that holds a table lock then touches stats rows."""
    conn = None
    while True:
        if not chaos.enabled("S2"):
            time.sleep(1)
            continue
        try:
            conn = conn if conn and not conn.closed else connect(application_name="comfuel-batch-reconciler")
            with conn.transaction():
                conn.execute("LOCK TABLE tank_correlation IN EXCLUSIVE MODE")
                time.sleep(random.uniform(*S2_HOLD))
                conn.execute("UPDATE plant_stats SET updated_at = now()")
                time.sleep(random.uniform(0.2, 1.0))
        except psycopg.Error as exc:
            log_event(log, logging.WARNING, "batch_reconciler_aborted", exc=exc)
        time.sleep(random.uniform(0.3, 1.2))


if __name__ == "__main__":
    run(app)
