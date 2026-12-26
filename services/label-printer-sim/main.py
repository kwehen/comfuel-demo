"""label-printer-sim: the shipping label printers on each line.

Real-world stand-in: thermal label printers polled over SNMP. Twelve printers
(4 per plant, 2 per line) expose SNMP-like status over HTTP on 8080 and
OpenMetrics gauges on 9100 for the Agent's openmetrics check.

Ribbon and label stock drain slowly and are swapped on a schedule. Under S4
printer toledo-line1-p2 drains fast, its queue grows, then it jams: that
raises PrinterJam, logs printer_jam and marks toledo line-1 down through the
orchestrator control endpoint. POST /printers/{id}/fix or /spooler-restart
clears it, and also clears the S4 fault for the rest of that S4 run (so the
printer stays fixed after a Datadog Workflow restarts its spooler); the fault
returns the next time S4 is switched on.
"""
import logging
import random
import threading
import time

import httpx
from ddtrace.trace import tracer
from fastapi import HTTPException
from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

from comfuel_common.chaos import chaos
from comfuel_common.config import ALL_PLANTS, env_float, env_int, env_str
from comfuel_common.errors import PrinterJam, record_exception
from comfuel_common.logs import log_event
from comfuel_common.web import make_app, run

log = logging.getLogger("label-printer-sim")

ORCHESTRATOR_URL = env_str("ORCHESTRATOR_URL", "http://quality-orchestrator:8080")
TICK = env_float("PRINTER_TICK_SECONDS", 5.0)
METRICS_PORT = env_int("METRICS_PORT", 9100)
S4_PRINTER = "toledo-line1-p2"
SWAP_AT = 5.0

REG = CollectorRegistry()
LABELS = ("printer_id", "plant", "line")
G_RIBBON = Gauge("comfuel_printer_ribbon_pct", "Ribbon remaining percent", LABELS, registry=REG)
G_STOCK = Gauge("comfuel_printer_label_stock_pct", "Label stock remaining percent", LABELS, registry=REG)
G_QUEUE = Gauge("comfuel_printer_queue_depth", "Jobs waiting in the print queue", LABELS, registry=REG)
C_JAM = Counter("comfuel_printer_jam", "Printer jams since process start", LABELS, registry=REG)
G_UP = Gauge("comfuel_printer_up", "1 when the printer is reachable and not jammed", LABELS, registry=REG)

_lock = threading.Lock()
_s4 = {"active": False, "serviced": False}  # serviced: S4 printer restarted/fixed during this S4 run
PRINTERS = {}
for _plant in ALL_PLANTS:
    for _ln in (1, 2):
        for _p in (1, 2):
            pid = f"{_plant}-line{_ln}-p{_p}"
            PRINTERS[pid] = {"printer_id": pid, "plant": _plant, "line": f"line-{_ln}", "state": "ready",
                             "ribbon_pct": round(random.uniform(40, 100), 1),
                             "label_stock_pct": round(random.uniform(40, 100), 1), "queue_depth": 0,
                             "jam_count_24h": 0, "temperature_c": round(random.uniform(36, 42), 1)}


def _labels(p: dict) -> dict:
    return {"printer_id": p["printer_id"], "plant": p["plant"], "line": p["line"]}


def _export(p: dict) -> None:
    lb = _labels(p)
    G_RIBBON.labels(**lb).set(p["ribbon_pct"])
    G_STOCK.labels(**lb).set(p["label_stock_pct"])
    G_QUEUE.labels(**lb).set(p["queue_depth"])
    G_UP.labels(**lb).set(0 if p["state"] in ("jam", "offline") else 1)
    C_JAM.labels(**lb).inc(0)


def _notify_line(p: dict, down: bool) -> None:
    url = f"{ORCHESTRATOR_URL}/lines/{p['plant']}/{p['line']}/state"
    try:
        httpx.post(url, json={"down": down, "cause": "printer_jam", "source": p["printer_id"]},
                   timeout=10).raise_for_status()
    except httpx.HTTPError as exc:
        log_event(log, logging.WARNING, "line_state_notify_failed", exc=exc, printer_id=p["printer_id"],
                  plant=p["plant"], line=p["line"])


def _feed_blocked(p: dict) -> bool:
    return p["ribbon_pct"] < 12 or p["queue_depth"] >= 30


def _advance_feed(p: dict) -> None:
    if _feed_blocked(p):
        raise PrinterJam(f"printer {p['printer_id']} jammed: ribbon {p['ribbon_pct']:.0f}% queue {p['queue_depth']}")


def _jam(p: dict) -> None:
    """Record the jam on a span and in logs, then mark the paired line down."""
    with tracer.trace("printer.jam", service="label-printer-sim", resource=p["printer_id"]) as span:
        span.set_tags(_labels(p))
        try:
            _advance_feed(p)
        except PrinterJam as exc:
            record_exception(span, exc)
            log_event(log, logging.ERROR, "printer_jam", exc=exc, **_labels(p), queue_depth=p["queue_depth"],
                      ribbon_pct=p["ribbon_pct"])
        _notify_line(p, down=True)


def _tick_printer(p: dict, s4: bool) -> bool:
    """Advance one printer by one tick. Returns True when it just jammed."""
    if p["state"] in ("jam", "offline"):
        p["queue_depth"] += random.randint(0, 2)
        return False
    fast = s4 and p["printer_id"] == S4_PRINTER and not _s4["serviced"]
    p["ribbon_pct"] = max(0.0, p["ribbon_pct"] - (random.uniform(2.0, 3.0) if fast else random.uniform(0.02, 0.06)))
    p["label_stock_pct"] = max(0.0, p["label_stock_pct"] - random.uniform(0.03, 0.08))
    p["queue_depth"] = p["queue_depth"] + random.randint(1, 3) if fast else random.randint(0, 4)
    p["temperature_c"] = round(min(70.0, max(30.0, p["temperature_c"] + random.uniform(-0.4, 0.4) + (0.6 if fast else 0))), 1)
    if fast and _feed_blocked(p):
        p["state"] = "jam"
        p["jam_count_24h"] += 1
        C_JAM.labels(**_labels(p)).inc()
        return True
    if not fast and p["ribbon_pct"] < SWAP_AT:
        p["ribbon_pct"] = 100.0
        log_event(log, logging.INFO, "ribbon_swapped", **_labels(p))
    if p["label_stock_pct"] < SWAP_AT:
        p["label_stock_pct"] = 100.0
        log_event(log, logging.INFO, "label_stock_swapped", **_labels(p))
    if p["ribbon_pct"] < 10:
        p["state"] = "low_ribbon"
    elif p["label_stock_pct"] < 10:
        p["state"] = "low_stock"
    else:
        p["state"] = "printing" if p["queue_depth"] else "ready"
    return False


def _ticker() -> None:
    while True:
        s4 = chaos.enabled("S4")
        jammed = []
        with _lock:
            if s4 != _s4["active"]:  # a new S4 run starts with the fault in place
                _s4.update(active=s4, serviced=False)
            for p in PRINTERS.values():
                if _tick_printer(p, s4):
                    jammed.append(dict(p))
                p["ribbon_pct"] = round(p["ribbon_pct"], 2)
                p["label_stock_pct"] = round(p["label_stock_pct"], 2)
                _export(p)
        for p in jammed:  # HTTP calls happen outside the lock
            _jam(p)
        time.sleep(TICK)


async def _startup(app):
    chaos.start()
    for p in PRINTERS.values():
        _export(p)
    start_http_server(METRICS_PORT, registry=REG)
    threading.Thread(target=_ticker, name="printer-ticker", daemon=True).start()


app = make_app("label-printer-sim", startup=_startup)


def _get(printer_id: str) -> dict:
    if printer_id not in PRINTERS:
        raise HTTPException(status_code=404, detail=f"unknown printer {printer_id}")
    return PRINTERS[printer_id]


@app.get("/printers")
def list_printers():
    with _lock:
        return {"printers": [dict(p) for p in PRINTERS.values()]}


@app.get("/printers/{printer_id}")
def get_printer(printer_id: str):
    with _lock:
        return dict(_get(printer_id))


def _restore(printer_id: str, action: str, refill: bool) -> dict:
    with _lock:
        p = _get(printer_id)
        was_jammed = p["state"] == "jam"
        if refill:
            p["ribbon_pct"], p["label_stock_pct"] = 100.0, 100.0
        else:
            # A spooler restart clears the queue; the operator also re-seats the ribbon.
            p["ribbon_pct"] = max(p["ribbon_pct"], 60.0)
        p["queue_depth"], p["state"] = 0, "ready"
        if printer_id == S4_PRINTER and _s4["active"]:
            _s4["serviced"] = True
        _export(p)
        snapshot = dict(p)
    log_event(log, logging.INFO, f"printer_{action}", **_labels(snapshot), was_jammed=was_jammed)
    if was_jammed:
        _notify_line(snapshot, down=False)
    return snapshot


@app.post("/printers/{printer_id}/fix")
def fix(printer_id: str):
    return _restore(printer_id, "fixed", refill=True)


@app.post("/printers/{printer_id}/spooler-restart")
def spooler_restart(printer_id: str):
    return _restore(printer_id, "spooler_restarted", refill=False)


if __name__ == "__main__":
    run(app)
