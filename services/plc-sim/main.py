"""plc-sim: programmable logic controllers on each tank line.

Real-world stand-in: the line PLCs whose tags (speed, cycle time, fault
codes, e-stops, zone temperatures) a historian would scrape. Values are
exposed as OpenMetrics on 9100 and as JSON on 8080.

Under S5 the cycle time drifts upward and fault codes appear, which makes a
good anomaly or forecast monitor demo. Lines that correlation-db-api reports
as stopped show a line speed of 0.
"""
import json
import logging
import random
import threading
import time
import urllib.request

from fastapi import HTTPException
from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

from comfuel_common.chaos import chaos
from comfuel_common.config import ALL_LINES, ALL_PLANTS, env_float, env_int, env_str
from comfuel_common.errors import PlcFault
from comfuel_common.logs import log_event
from comfuel_common.web import make_app, run

log = logging.getLogger("plc-sim")

CORRELATION_URL = env_str("CORRELATION_URL", "http://correlation-db-api:8080")
TICK = env_float("PLC_TICK_SECONDS", 5.0)
METRICS_PORT = env_int("METRICS_PORT", 9100)
BASE_CYCLE = 60.0 / env_float("TANKS_PER_MINUTE", 1.5)
FAULT_CODES = (217, 304, 512)
ZONES = {"weld": 182.0, "paint_cure": 74.0, "leak_test": 23.0}

REG = CollectorRegistry()
LBL = ("plant", "line")
G_SPEED = Gauge("comfuel_plc_line_speed_tanks_per_min", "Line speed", LBL, registry=REG)
G_FAULT = Gauge("comfuel_plc_fault_code", "Active fault code, 0 when healthy", LBL, registry=REG)
G_CYCLE = Gauge("comfuel_plc_cycle_time_seconds", "Last cycle time", LBL, registry=REG)
C_ESTOP = Counter("comfuel_plc_estop", "Emergency stops since process start", LBL, registry=REG)
G_TEMP = Gauge("comfuel_plc_temperature_c", "Zone temperature", LBL + ("zone",), registry=REG)

_lock = threading.Lock()
LINES = {(p, ln): {"plant": p, "line": ln, "drift": 1.0, "fault_code": 0, "cycle_time_seconds": BASE_CYCLE,
                   "line_speed_tanks_per_min": 60.0 / BASE_CYCLE, "running": True, "estops": 0,
                   "temperature_c": dict(ZONES)}
         for p in ALL_PLANTS for ln in ALL_LINES}


def _running_lines() -> dict:
    """Ask correlation-db-api which lines are stopped (untraced urllib poll)."""
    try:
        with urllib.request.urlopen(f"{CORRELATION_URL}/lines", timeout=3) as resp:
            return {(r["plant"], r["line"]): r["state"] == "running" for r in json.load(resp)}
    except Exception:  # noqa: BLE001 - keep last known state
        return {}


def _raise_fault(st: dict, code: int) -> None:
    raise PlcFault(f"PLC fault {code} on {st['plant']}/{st['line']}: cycle {st['cycle_time_seconds']:.1f}s")


def _tick_line(st: dict, s5: bool, running) -> None:
    st["drift"] = min(1.8, st["drift"] + random.uniform(0.002, 0.006)) if s5 else max(1.0, 1 + (st["drift"] - 1) * 0.7)
    st["cycle_time_seconds"] = round(BASE_CYCLE * st["drift"] * random.uniform(0.97, 1.03), 2)
    if running is not None:
        st["running"] = running
    st["line_speed_tanks_per_min"] = round(60.0 / st["cycle_time_seconds"], 3) if st["running"] else 0.0
    previous = st["fault_code"]
    st["fault_code"] = random.choice(FAULT_CODES) if s5 and random.random() < 0.05 else 0
    if st["fault_code"] and not previous:
        try:
            _raise_fault(st, st["fault_code"])
        except PlcFault as exc:
            log_event(log, logging.WARNING, "plc_fault", exc=exc, plant=st["plant"], line=st["line"],
                      fault_code=st["fault_code"])
    if random.random() < (0.003 if s5 else 0.0002):
        st["estops"] += 1
        C_ESTOP.labels(plant=st["plant"], line=st["line"]).inc()
        log_event(log, logging.WARNING, "plc_estop", plant=st["plant"], line=st["line"])
    for zone, base in ZONES.items():
        heat = (st["drift"] - 1) * (25 if zone == "weld" else 4)
        st["temperature_c"][zone] = round(base + heat + random.uniform(-1.5, 1.5), 1)


def _export(st: dict) -> None:
    lb = {"plant": st["plant"], "line": st["line"]}
    G_SPEED.labels(**lb).set(st["line_speed_tanks_per_min"])
    G_FAULT.labels(**lb).set(st["fault_code"])
    G_CYCLE.labels(**lb).set(st["cycle_time_seconds"])
    C_ESTOP.labels(**lb).inc(0)
    for zone, value in st["temperature_c"].items():
        G_TEMP.labels(zone=zone, **lb).set(value)


def _ticker() -> None:
    while True:
        s5 = chaos.enabled("S5")
        running = _running_lines()
        with _lock:
            for key, st in LINES.items():
                _tick_line(st, s5, running.get(key))
                _export(st)
        time.sleep(TICK)


async def _startup(app):
    chaos.start()
    for st in LINES.values():
        _export(st)
    start_http_server(METRICS_PORT, registry=REG)
    threading.Thread(target=_ticker, name="plc-ticker", daemon=True).start()


app = make_app("plc-sim", startup=_startup)


def _public(st: dict) -> dict:
    return {k: v for k, v in st.items() if k != "drift"}


@app.get("/lines")
def lines():
    with _lock:
        return {"lines": [_public(st) for st in LINES.values()]}


@app.get("/lines/{plant}/{line}")
def get_line(plant: str, line: str):
    with _lock:
        if (plant, line) not in LINES:
            raise HTTPException(status_code=404, detail=f"unknown line {plant}/{line}")
        return _public(LINES[(plant, line)])


if __name__ == "__main__":
    run(app)
