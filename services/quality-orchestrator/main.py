"""quality-orchestrator: the tank completion workflow.

Real-world stand-in: the MES quality gate that decides whether a finished
fuel tank can ship. A tank completes only when all five steps succeed:
vision.checks, serial.barcode.match, image.upload, log.write, correlation.txn.
Every step always runs (so a held tank still has full evidence) and each one
is a child span of tank.complete. Any failure puts the tank on HOLD.

Line state is owned by correlation-db-api (this service runs 2 replicas).

S3 canary: while chaos S3 is enabled, tanks on CANARY_PLANT/CANARY_LINE send
both vision calls to the vision-gateway 2.4.1 canary instead of the stable
Service. Every other line keeps using the stable release.
"""
import logging
import random
import time
from datetime import datetime, timedelta, timezone

import httpx
from ddtrace.trace import tracer
from fastapi import HTTPException
from pydantic import BaseModel

from comfuel_common.chaos import chaos
from comfuel_common.config import OEMS, PART_NUMBERS, SHIFTS, bounded, env_float, env_int, env_str
from comfuel_common.errors import (ComFuelError, CorrelationTxnFailed, ImageUploadTimeout, LogWriteError,
                                   SerialBarcodeMismatch, VisionCheckFailed, WorkflowStateCorrupted,
                                   record_exception)
from comfuel_common.logs import AuditWriter, log_event
from comfuel_common.metrics import metrics
from comfuel_common.web import make_app, run

log = logging.getLogger("quality-orchestrator")

VISION_URL = env_str("VISION_URL", "http://vision-gateway:8080")
VISION_CANARY_URL = env_str("VISION_CANARY_URL", "http://vision-gateway-canary:8080")
CANARY_PLANT = env_str("CANARY_PLANT", "toledo")
CANARY_LINE = env_str("CANARY_LINE", "line-2")
IMAGE_STORE_URL = env_str("IMAGE_STORE_URL", "http://image-store:8080")
CORRELATION_URL = env_str("CORRELATION_URL", "http://correlation-db-api:8080")
UPLOAD_TIMEOUT = env_float("UPLOAD_TIMEOUT_SECONDS", 12.0)
UPLOAD_RETRIES = env_int("UPLOAD_RETRIES", 2)
IMAGES_PER_TANK = env_int("IMAGES_PER_TANK", 6)
LOG_WRITE_FAIL_RATE = env_float("LOG_WRITE_FAIL_RATE", 0.0002)
SHIPMENT_LATE_ON_HOLD = env_float("SHIPMENT_LATE_ON_HOLD", 0.35)
RETENTION_YEARS = env_int("RETENTION_YEARS", 7)
STEPS = ("vision.checks", "serial.barcode.match", "image.upload", "log.write", "correlation.txn")

audit = AuditWriter()
http = httpx.Client(timeout=httpx.Timeout(10.0, connect=3.0))


async def _startup(app):
    chaos.start()


app = make_app("quality-orchestrator", startup=_startup)


class TankRequest(BaseModel):
    tank_id: str
    serial_number: str
    barcode_serial: str
    plant: str
    line: str
    oem: str
    part_number: str
    shift: str = "shift-1"


class LineStateRequest(BaseModel):
    down: bool
    cause: str = "printer_jam"
    source: str = "label-printer-sim"


def _post(url: str, payload: dict, timeout: float = None) -> httpx.Response:
    return http.post(url, json=payload, timeout=timeout or http.timeout)


def _json(resp: httpx.Response) -> dict:
    """Response body as a dict; {} when a dependency answers with non-JSON (e.g. a plain-text 500)."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def vision_route(plant: str, line: str, s3_enabled: bool) -> str:
    """canary only while S3 is on and the tank is on the canary line; stable otherwise."""
    return "canary" if s3_enabled and (plant, line) == (CANARY_PLANT, CANARY_LINE) else "stable"


def _vision_url(tank: TankRequest) -> str:
    route = vision_route(tank.plant, tank.line, chaos.enabled("S3"))
    tracer.current_span().set_tag("vision.route", route)
    return VISION_CANARY_URL if route == "canary" else VISION_URL


def vision_checks(tank: TankRequest, ctx: dict) -> dict:
    try:
        resp = _post(f"{_vision_url(tank)}/checks", tank.model_dump())
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise VisionCheckFailed(f"vision-gateway unavailable: {exc}") from exc
    body = resp.json()
    ctx["vision_result"] = body
    if not body["passed"]:
        raise VisionCheckFailed(f"camera check {body['failed_check']} below confidence threshold")
    return body


def barcode_match(tank: TankRequest, ctx: dict) -> dict:
    try:
        resp = _post(f"{_vision_url(tank)}/barcode/match", tank.model_dump())
    except httpx.HTTPError as exc:
        raise SerialBarcodeMismatch(f"barcode service unavailable: {exc}") from exc
    body = _json(resp)
    if resp.status_code == 409:
        raise SerialBarcodeMismatch(body.get("message", "serial/barcode mismatch"))
    resp.raise_for_status()
    return body


def _upload_once(tank: TankRequest) -> dict:
    payload = {"tank_id": tank.tank_id, "plant": tank.plant, "line": tank.line, "count": IMAGES_PER_TANK}
    try:
        resp = _post(f"{IMAGE_STORE_URL}/uploads", payload, timeout=UPLOAD_TIMEOUT)
    except httpx.TimeoutException as exc:
        raise ImageUploadTimeout(f"image upload exceeded {UPLOAD_TIMEOUT:.0f}s client timeout") from exc
    except httpx.HTTPError as exc:
        raise ImageUploadTimeout(f"image-store unreachable: {exc}") from exc
    if resp.status_code >= 400:
        raise ImageUploadTimeout(_json(resp).get("message", f"image-store returned {resp.status_code}"))
    return resp.json()


def image_upload(tank: TankRequest, ctx: dict) -> dict:
    span = tracer.current_span()
    for attempt in range(1, UPLOAD_RETRIES + 2):
        try:
            body = _upload_once(tank)
            ctx["image_uris"] = body["uris"]
            span.set_tag("upload.attempts", attempt)
            return body
        except ImageUploadTimeout as exc:
            if attempt > UPLOAD_RETRIES:
                span.set_tag("upload.attempts", attempt)
                raise
            backoff = 0.5 * 2 ** (attempt - 1)
            span._add_event("image.upload.retry", {"attempt": attempt, "backoff_seconds": backoff,
                                                   "error.type": type(exc).__name__, "error.message": str(exc)})
            log_event(log, logging.WARNING, "image_upload_retry", tank_id=tank.tank_id, plant=tank.plant,
                      line=tank.line, step="image.upload", attempt=attempt, reason=str(exc))
            time.sleep(backoff)


def log_write(tank: TankRequest, ctx: dict) -> dict:
    time.sleep(random.uniform(0.003, 0.007))
    record = {
        **tank.model_dump(exclude={"shift", "barcode_serial"}),
        "step_results": dict(ctx["results"]),
        "image_uris": ctx.get("image_uris", []),
        "retention_until": (datetime.now(timezone.utc) + timedelta(days=365 * RETENTION_YEARS)).isoformat(),
    }
    if random.random() < LOG_WRITE_FAIL_RATE:
        raise LogWriteError("audit evidence sink rejected write: disk quota exceeded")
    try:
        written = audit.write(record)
    except OSError as exc:
        raise LogWriteError(f"audit evidence write failed: {exc}") from exc
    ctx["log_ref"] = written["checksum_sha256"]
    log_event(log, logging.INFO, "tank_record_written", tank_id=tank.tank_id, serial_number=tank.serial_number,
              plant=tank.plant, line=tank.line, step="log.write", log_ref=ctx["log_ref"])
    return {"log_ref": ctx["log_ref"]}


def correlation_txn(tank: TankRequest, ctx: dict) -> dict:
    payload = {**tank.model_dump(exclude={"shift"}), "vision_result": ctx.get("vision_result"),
               "image_uris": ctx.get("image_uris", []), "log_ref": ctx.get("log_ref"),
               "status": "HOLD" if ctx["failure"] else "COMPLETE"}
    try:
        resp = _post(f"{CORRELATION_URL}/correlations", payload)
    except httpx.HTTPError as exc:
        raise CorrelationTxnFailed(f"correlation-db-api unreachable: {exc}") from exc
    if resp.status_code >= 400:
        raise CorrelationTxnFailed(_json(resp).get("message", f"correlation-db-api returned {resp.status_code}"))
    return resp.json()


STEP_FUNCS = dict(zip(STEPS, (vision_checks, barcode_match, image_upload, log_write, correlation_txn)))
# Any unexpected failure inside a step (bad response body, HTTP status error, client bug) still holds the
# tank with that step's error class instead of surfacing as an HTTP 500 that loses the tank entirely.
STEP_ERRORS = dict(zip(STEPS, (VisionCheckFailed, SerialBarcodeMismatch, ImageUploadTimeout, LogWriteError,
                               CorrelationTxnFailed)))


def run_step(step: str, tank: TankRequest, ctx: dict, tags: dict) -> None:
    start = time.monotonic()
    with tracer.trace(step, resource=step) as span:
        span.set_tags({**tags, "step": step})
        try:
            try:
                STEP_FUNCS[step](tank, ctx)
            except ComFuelError:
                raise
            except Exception as unexpected:  # noqa: BLE001 - see STEP_ERRORS
                raise STEP_ERRORS[step](f"{step} failed: {type(unexpected).__name__}: {unexpected}") from unexpected
            ctx["results"][step] = "ok"
        except ComFuelError as exc:
            ctx["results"][step] = "fail"
            ctx["failure"] = ctx["failure"] or (step, exc)
            record_exception(span, exc)
            log_event(log, logging.ERROR, "step_failed", exc=exc, step=step, tank_id=tank.tank_id,
                      serial_number=tank.serial_number, plant=tank.plant, line=tank.line)
        finally:
            duration_ms = (time.monotonic() - start) * 1000
            span.set_tag("result", ctx["results"].get(step, "fail"))
            span.set_metric("duration_ms", round(duration_ms, 2))
            metrics.distribution("comfuel.step.duration", duration_ms, plant=tank.plant, line=tank.line, step=step)


def _report_outcome(tank: TankRequest, state: str, ctx: dict) -> None:
    step, exc = ctx["failure"] or (None, None)
    payload = {**tank.model_dump(exclude={"shift", "barcode_serial"}), "state": state, "failed_step": step,
               "reason": type(exc).__name__ if exc else None, "step_results": ctx["results"]}
    try:
        _post(f"{CORRELATION_URL}/tank-state", payload).raise_for_status()
    except httpx.HTTPError as exc2:
        log_event(log, logging.WARNING, "tank_state_report_failed", exc=exc2, tank_id=tank.tank_id)


@app.post("/tanks/complete")
def complete_tank(tank: TankRequest):
    if chaos.enabled("S8") and random.random() < 0.10:
        exc = WorkflowStateCorrupted(f"workflow state for tank {tank.tank_id} failed integrity check")
        log_event(log, logging.ERROR, "workflow_state_corrupted", exc=exc, tank_id=tank.tank_id,
                  plant=tank.plant, line=tank.line)
        raise exc
    shift = bounded(tank.shift, SHIFTS, "shift-1")
    oem = bounded(tank.oem, OEMS)
    part = bounded(tank.part_number, PART_NUMBERS.get(oem, ()))
    tags = {"tank_id": tank.tank_id, "serial_number": tank.serial_number, "plant": tank.plant,
            "line": tank.line, "oem": oem, "part_number": part}
    mtags = {"plant": tank.plant, "line": tank.line, "oem": oem, "part_number": part, "shift": shift}
    metrics.increment("comfuel.tank.started", **mtags)
    ctx = {"results": {}, "failure": None}
    start = time.monotonic()
    with tracer.trace("tank.complete", resource="tank.complete") as root:
        root.set_tags({**tags, "shift": shift})
        for step in STEPS:
            run_step(step, tank, ctx, tags)
        state = "HOLD" if ctx["failure"] else "COMPLETE"
        root.set_tags({"result": "ok" if state == "COMPLETE" else "fail", "tank.state": state})
        if ctx["failure"]:
            step, exc = ctx["failure"]
            reason = type(exc).__name__
            root.set_tag("step", step)
            record_exception(root, exc)
            record_exception(tracer.current_root_span(), exc)
            metrics.increment("comfuel.tank.hold", plant=tank.plant, line=tank.line, step=step, reason=reason,
                              shift=shift)
            if random.random() < SHIPMENT_LATE_ON_HOLD:
                metrics.increment("comfuel.shipment.late", plant=tank.plant, oem=oem)
            log_event(log, logging.ERROR, "tank_hold", exc=exc, step=step, reason=reason, **tags)
        else:
            metrics.increment("comfuel.tank.completed", **mtags)
            log_event(log, logging.INFO, "tank_completed", **tags)
        _report_outcome(tank, state, ctx)
    step, exc = ctx["failure"] or (None, None)
    return {"tank_id": tank.tank_id, "state": state, "failed_step": step,
            "reason": type(exc).__name__ if exc else None, "steps": ctx["results"],
            "duration_ms": round((time.monotonic() - start) * 1000, 1)}


@app.get("/tanks/{tank_id}")
def get_tank(tank_id: str):
    resp = http.get(f"{CORRELATION_URL}/tank-state/{tank_id}")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"tank {tank_id} not found")
    resp.raise_for_status()
    return resp.json()


@app.post("/lines/{plant}/{line}/state")
def set_line_state(plant: str, line: str, req: LineStateRequest):
    """Control endpoint used by label-printer-sim; line state lives in correlation-db-api."""
    log_event(log, logging.WARNING if req.down else logging.INFO, "line_state_request", plant=plant, line=line,
              down=req.down, cause=req.cause, source=req.source)
    resp = http.post(f"{CORRELATION_URL}/lines/{plant}/{line}/manual", json=req.model_dump())
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


if __name__ == "__main__":
    run(app)
