"""chaos-controller: the demo's failure switchboard.

Real-world stand-in: nothing in a plant; this is the presenter's remote
control. Scenario state is held in memory, so a pod restart returns every
scenario to baseline. Services poll GET /scenarios every 5 seconds.
It also proxies printer fix/spooler-restart calls to label-printer-sim
(the "site lead fixes the printer" and Datadog Workflow actions).
"""
import logging
import threading
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException

from comfuel_common.config import env_str
from comfuel_common.logs import log_event
from comfuel_common.web import make_app, run

log = logging.getLogger("chaos-controller")
PRINTER_URL = env_str("PRINTER_URL", "http://label-printer-sim:8080")
S4_PRINTER = "toledo-line1-p2"

SCENARIOS = {
    "S1": ("FTP/image upload degradation", "image-store adds 8-25 s delays and 30% timeouts"),
    "S2": ("DB lock contention", "competing writer locks tank_correlation; txn waits and deadlocks"),
    "S3": ("Bad release", "informational: roll vision-gateway to 2.4.1 with make release-bad"),
    "S4": ("Label printer failure", "toledo-line1-p2 ribbon drains, queue grows, then jams"),
    "S5": ("PLC drift", "cycle time drifts upward and fault codes appear"),
    "S6": ("Retention gap", "retention-job silently skips fort-wayne"),
    "S7": ("Memory leak", "reporting-service leaks memory until OOMKilled"),
    "S8": ("Host green, app broken", "orchestrator returns 500 for 10% of requests"),
}

_lock = threading.Lock()
_state = {sid: {"enabled": False, "changed_at": None} for sid in SCENARIOS}

app = make_app("chaos-controller")


def _view(sid: str) -> dict:
    name, effect = SCENARIOS[sid]
    return {"id": sid, "name": name, "effect": effect, **_state[sid]}


def _set(sid: str, enabled: bool) -> dict:
    sid = sid.upper()
    if sid not in SCENARIOS:
        raise HTTPException(status_code=404, detail=f"unknown scenario {sid}")
    with _lock:
        changed = _state[sid]["enabled"] != enabled
        _state[sid] = {"enabled": enabled, "changed_at": datetime.now(timezone.utc).isoformat()}
    if changed:
        log_event(log, logging.WARNING if enabled else logging.INFO,
                  "scenario_enabled" if enabled else "scenario_disabled",
                  scenario=sid, scenario_name=SCENARIOS[sid][0])
    return _view(sid)


def _printer_call(printer_id: str, action: str) -> dict:
    with httpx.Client(base_url=PRINTER_URL, timeout=10) as client:
        resp = client.post(f"/printers/{printer_id}/{action}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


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
    return _set(sid, True)


@app.post("/scenarios/{sid}/disable")
def disable(sid: str):
    return _set(sid, False)


@app.post("/scenarios/clear")
def clear():
    was_s4 = _state["S4"]["enabled"]
    for sid in SCENARIOS:
        _set(sid, False)
    fixed = None
    if was_s4:
        # Baseline means a working line, so the jammed printer is fixed as well.
        try:
            fixed = _printer_call(S4_PRINTER, "fix")
        except Exception as exc:  # noqa: BLE001
            log_event(log, logging.WARNING, "printer_fix_failed", exc=exc, printer_id=S4_PRINTER)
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


if __name__ == "__main__":
    run(app)
