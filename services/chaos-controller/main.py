"""chaos-controller: the demo's failure switchboard.

Real-world stand-in: nothing in a plant; this is the presenter's remote
control. Scenario state is held in memory, so a pod restart returns every
scenario to baseline. Services poll GET /scenarios every 5 seconds.
It also proxies printer fix/spooler-restart calls to label-printer-sim
(the "site lead fixes the printer" and Datadog Workflow actions), and runs
the autopilot (autopilot.py) that starts and ends failures on its own.
"""
import logging
import threading
from datetime import datetime, timezone

import httpx
from ddtrace.trace import tracer
from fastapi import HTTPException, Query

from autopilot import Autopilot, Config, Conflict
from comfuel_common.config import env_str
from comfuel_common.logs import log_event
from comfuel_common.metrics import metrics
from comfuel_common.web import make_app, run

log = logging.getLogger("chaos-controller")
PRINTER_URL = env_str("PRINTER_URL", "http://label-printer-sim:8080")
S4_PRINTER = "toledo-line1-p2"

SCENARIOS = {
    "S1": ("FTP/image upload degradation", "image-store adds 8-25 s delays and 30% timeouts"),
    "S2": ("DB lock contention", "competing writer locks tank_correlation; txn waits and deadlocks"),
    "S3": ("Bad release", "routes toledo line-2 to the vision-gateway 2.4.1 canary "
                                 "(make release-bad rolls out 2.4.1 everywhere)"),
    "S4": ("Label printer failure", "toledo-line1-p2 ribbon drains, queue grows, then jams"),
    "S5": ("PLC drift", "cycle time drifts upward and fault codes appear"),
    "S6": ("Retention gap", "retention-job silently skips fort-wayne"),
    "S7": ("Memory leak", "reporting-service leaks memory until OOMKilled"),
    "S8": ("Host green, app broken", "orchestrator returns 500 for 10% of requests"),
}

_lock = threading.Lock()
_state = {sid: {"enabled": False, "changed_at": None} for sid in SCENARIOS}


def _view(sid: str) -> dict:
    name, effect = SCENARIOS[sid]
    return {"id": sid, "name": name, "effect": effect, **_state[sid]}


def _set(sid: str, enabled: bool, source: str = "api") -> dict:
    sid = sid.upper()
    if sid not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"unknown scenario {sid}")
    with _lock:
        changed = _state[sid]["enabled"] != enabled
        _state[sid] = {"enabled": enabled, "changed_at": datetime.now(timezone.utc).isoformat()}
    if changed:
        log_event(log, logging.WARNING if enabled else logging.INFO,
                  "scenario_enabled" if enabled else "scenario_disabled",
                  scenario=sid, scenario_name=SCENARIOS[sid][0], source=source)
    return _view(sid)


def _enabled_ids() -> set:
    with _lock:
        return {sid for sid, st in _state.items() if st["enabled"]}


def _printer_call(printer_id: str, action: str) -> dict:
    with httpx.Client(base_url=PRINTER_URL, timeout=10) as client:
        resp = client.post(f"/printers/{printer_id}/{action}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


def _fix_s4_printer():
    try:
        return _printer_call(S4_PRINTER, "fix")
    except Exception as exc:  # noqa: BLE001
        log_event(log, logging.WARNING, "printer_fix_failed", exc=exc, printer_id=S4_PRINTER)
        return None


_incident_spans = {}


def _autopilot_telemetry(event: str, entry: dict) -> None:
    """Log every autopilot change; incidents also get a span and a Datadog event."""
    started = event.endswith("_started")
    sid, kind = entry["scenario"], entry["kind"]
    log_event(log, logging.WARNING if started else logging.INFO, event, scenario=sid,
              scenario_name=SCENARIOS[sid][0], kind=kind, duration_seconds=entry["duration_seconds"],
              trigger=entry["trigger"], end_reason=entry.get("end_reason"),
              actual_seconds=entry.get("actual_seconds"))
    if kind != "incident":
        return
    if started:
        span = tracer.start_span("autopilot.incident", service="chaos-controller", resource=sid, activate=False)
        span.set_tags({"scenario": sid, "kind": kind, "trigger": entry["trigger"],
                       "duration_seconds": entry["duration_seconds"]})
        _incident_spans[entry["id"]] = span
    elif (span := _incident_spans.pop(entry["id"], None)) is not None:
        span.set_tags({"end_reason": entry["end_reason"], "actual_seconds": entry["actual_seconds"]})
        span.finish()
    phase = "started" if started else "ended"
    detail = (f"planned {entry['duration_seconds']:.0f} s" if started
              else f"ran {entry['actual_seconds']:.0f} s, {entry['end_reason']}")
    try:
        metrics.client.event(
            f"ComFuel chaos: {sid} {phase} (autopilot)", f"{SCENARIOS[sid][0]}: {detail}",
            alert_type="warning" if started else "success", aggregation_key=f"comfuel-autopilot-{entry['id']}",
            tags=["demo:comfuel", "env:demo", "source:comfuel-chaos", f"scenario:{sid.lower()}", f"kind:{kind}"])
    except Exception as exc:  # noqa: BLE001 - telemetry must not stop the autopilot
        log_event(log, logging.WARNING, "autopilot_event_failed", exc=exc)


autopilot = Autopilot(Config.from_env(), lambda sid, on: _set(sid, on, source="autopilot"), _enabled_ids,
                      _fix_s4_printer, _autopilot_telemetry)


async def _startup(app):
    autopilot.start()
    log_event(log, logging.INFO, "autopilot_configured", **autopilot.status()["settings"],
              enabled=autopilot.enabled, blips_enabled=autopilot.cfg.blips_enabled)


app = make_app("chaos-controller", startup=_startup)


@app.get("/scenarios")
def list_scenarios():
    with _lock:
        return {"scenarios": [_view(sid) for sid in SCENARIOS]}


@app.get("/scenarios/{sid}")
def get_scenario(sid: str):
    if sid.upper() not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"unknown scenario {sid}")
    return _view(sid.upper())


@app.post("/scenarios/{sid}/enable")
def enable(sid: str):
    view = _set(sid, True)
    autopilot.release(view["id"], "manual_enable")  # a hand-enabled scenario belongs to the presenter
    return view


@app.post("/scenarios/{sid}/disable")
def disable(sid: str):
    view = _set(sid, False)
    autopilot.release(view["id"], "manual_disable")
    return view


@app.post("/scenarios/clear")
def clear():
    autopilot.abort("scenarios_cleared")  # ends any autopilot incident or blip; autopilot stays on or off
    was_s4 = _state["S4"]["enabled"]
    for sid in SCENARIOS:
        _set(sid, False)
    fixed = None
    if was_s4:
        # Baseline means a working line, so the jammed printer is fixed as well.
        fixed = _fix_s4_printer()
    log_event(log, logging.INFO, "scenarios_cleared")
    return {"cleared": True, "printer_fixed": fixed is not None}


@app.post("/printers/{printer_id}/fix")
def fix_printer(printer_id: str):
    log_event(log, logging.INFO, "printer_fix_requested", printer_id=printer_id)
    return _printer_call(printer_id, "fix")


@app.post("/printers/{printer_id}/spooler-restart")
def spooler_restart(printer_id: str):
    log_event(log, logging.INFO, "printer_spooler_restart_requested", printer_id=printer_id)
    return _printer_call(printer_id, "spooler-restart")



@app.get("/autopilot")
def autopilot_status():
    return autopilot.status()


@app.post("/autopilot/enable")
def autopilot_enable():
    log_event(log, logging.INFO, "autopilot_enabled")
    return autopilot.enable()


@app.post("/autopilot/disable")
def autopilot_disable():
    log_event(log, logging.INFO, "autopilot_disabled")
    return autopilot.disable()


@app.post("/autopilot/trigger")
def autopilot_trigger(scenario: str | None = None,
                      duration_seconds: float | None = Query(default=None, gt=0, le=7200)):
    try:
        return autopilot.trigger(scenario, duration_seconds)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


if __name__ == "__main__":
    run(app)
