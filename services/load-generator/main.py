"""load-generator: drives continuous tank production.

Real-world stand-in: the line conveyors delivering finished tanks to the
quality gate. One async loop per plant/line fires POST /tanks/complete on a
fixed schedule (TANKS_PER_MINUTE per line) with bounded concurrency per
plant. It never waits for slow tanks, so S1 delays do not stall production;
when the in-flight bound is reached the tank is dropped and counted.
It also exercises reporting-service so the rehydration path has traffic.
"""
import asyncio
import logging
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from ddtrace.trace import tracer

from comfuel_common.config import (LINES, OEMS, PART_NUMBERS, PLANT_CODES, PLANTS, env_float, env_int, env_str,
                                   shift_for)
from comfuel_common.logs import log_event
from comfuel_common.metrics import metrics
from comfuel_common.web import make_app, run

log = logging.getLogger("load-generator")

ORCHESTRATOR_URL = env_str("ORCHESTRATOR_URL", "http://quality-orchestrator:8080")
REPORTING_URL = env_str("REPORTING_URL", "http://reporting-service:8080")
TANKS_PER_MINUTE = env_float("TANKS_PER_MINUTE", 1.5)
MAX_IN_FLIGHT = env_int("MAX_IN_FLIGHT_PER_PLANT", 20)
TANK_TIMEOUT = env_float("TANK_TIMEOUT_SECONDS", 120.0)
REPORT_EVERY = env_int("REPORT_EVERY_N_TANKS", 10)
DAILY_REPORT_SECONDS = env_float("DAILY_REPORT_SECONDS", 120.0)
SHIFT_CLOCK_SPEED = env_float("SHIFT_CLOCK_SPEED", 1.0)  # >1 fast-forwards shifts
GENUINE_MISMATCH_RATE = env_float("GENUINE_MISMATCH_RATE", 0.0002)

_started = time.time()
_counter = 0
_completed_serials = []


def _demo_clock() -> datetime:
    elapsed = (time.time() - _started) * SHIFT_CLOCK_SPEED
    return datetime.fromtimestamp(_started, timezone.utc) + timedelta(seconds=elapsed)


def make_tank(plant: str, line: str) -> dict:
    global _counter
    _counter += 1
    now = _demo_clock()
    serial = f"CF-{PLANT_CODES.get(plant, 'XXX')}{line[-1]}-{now:%y%m%d}-{now:%H%M%S}{_counter % 100:02d}"
    barcode = serial
    if random.random() < GENUINE_MISMATCH_RATE:
        barcode = serial[:-1] + str((int(serial[-1]) + 1) % 10)
    oem = random.choice(OEMS)
    return {"tank_id": f"TK-{uuid.uuid4().hex[:12]}", "serial_number": serial, "barcode_serial": barcode,
            "plant": plant, "line": line, "oem": oem, "part_number": random.choice(PART_NUMBERS[oem]),
            "shift": shift_for(now)}


async def produce(client: httpx.AsyncClient, tank: dict, sem: asyncio.Semaphore) -> None:
    async with sem:
        with tracer.trace("loadgen.tank", resource="produce_tank") as span:
            span.set_tags({k: tank[k] for k in ("tank_id", "serial_number", "plant", "line", "oem", "part_number")})
            try:
                resp = await client.post(f"{ORCHESTRATOR_URL}/tanks/complete", json=tank, timeout=TANK_TIMEOUT)
                status_class = f"{resp.status_code // 100}xx"
                body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            except httpx.HTTPError as exc:
                status_class, body = "error", {}
                log_event(log, logging.WARNING, "tank_request_failed", exc=exc, tank_id=tank["tank_id"],
                          plant=tank["plant"], line=tank["line"])
            span.set_tag("tank.state", body.get("state", "unknown"))
        metrics.increment("comfuel.loadgen.response", plant=tank["plant"], status_class=status_class)
        log_event(log, logging.INFO, "tank_submitted", tank_id=tank["tank_id"], serial_number=tank["serial_number"],
                  plant=tank["plant"], line=tank["line"], state=body.get("state"), status_class=status_class)
    if body.get("state") == "COMPLETE":
        _completed_serials.append(tank["serial_number"])
        del _completed_serials[:-200]
        if random.randrange(REPORT_EVERY) == 0:
            await request_report(client, random.choice(_completed_serials))


async def request_report(client: httpx.AsyncClient, serial: str) -> None:
    try:
        await client.get(f"{REPORTING_URL}/report/tank/{serial}", timeout=30)
    except httpx.HTTPError as exc:
        log_event(log, logging.WARNING, "report_request_failed", exc=exc, serial_number=serial)


async def line_loop(client: httpx.AsyncClient, plant: str, line: str, sem: asyncio.Semaphore) -> None:
    interval = 60.0 / TANKS_PER_MINUTE
    next_at = time.monotonic() + random.uniform(0, interval)
    tasks = set()
    while True:
        await asyncio.sleep(max(0.0, next_at - time.monotonic()))
        next_at += interval * random.uniform(0.85, 1.15)
        if sem.locked():
            metrics.increment("comfuel.loadgen.dropped", plant=plant, line=line)
            log_event(log, logging.WARNING, "loadgen_saturated", plant=plant, line=line, in_flight=MAX_IN_FLIGHT)
            continue
        task = asyncio.create_task(produce(client, make_tank(plant, line), sem))
        tasks.add(task)
        task.add_done_callback(tasks.discard)


async def report_loop(client: httpx.AsyncClient) -> None:
    while True:
        await asyncio.sleep(DAILY_REPORT_SECONDS * random.uniform(0.8, 1.2))
        try:
            await client.get(f"{REPORTING_URL}/report/daily", timeout=60)
            await client.get(f"{REPORTING_URL}/report/search", params={"q": PLANT_CODES[PLANTS[0]]}, timeout=60)
        except httpx.HTTPError as exc:
            log_event(log, logging.WARNING, "daily_report_failed", exc=exc)


async def _startup(app):
    app.state.client = httpx.AsyncClient(limits=httpx.Limits(max_connections=200))
    sems = {plant: asyncio.Semaphore(MAX_IN_FLIGHT) for plant in PLANTS}
    app.state.tasks = [asyncio.create_task(line_loop(app.state.client, p, ln, sems[p])) for p in PLANTS for ln in LINES]
    app.state.tasks.append(asyncio.create_task(report_loop(app.state.client)))
    log_event(log, logging.INFO, "load_started", plants=PLANTS, lines=LINES, tanks_per_minute=TANKS_PER_MINUTE)


async def _shutdown(app):
    for task in app.state.tasks:
        task.cancel()
    await app.state.client.aclose()


app = make_app("load-generator", startup=_startup, shutdown=_shutdown)

if __name__ == "__main__":
    run(app)
