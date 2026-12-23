"""vision-gateway: camera capture and OCR gateway on the tank line.

Real-world stand-in: the industrial camera PCs that photograph each tank,
run surface/weld/dimension checks and OCR the stamped serial number.

The version is baked in at build time (APP_VERSION). 2.4.0 is healthy.
2.4.1 carries the S3 regression: on toledo line-2 only, /checks latency
doubles (sleep plus CPU burn) and OCR serial mismatches rise to 8 percent.
"""
import hashlib
import logging
import random
import time

from ddtrace.trace import tracer
from fastapi import Response
from pydantic import BaseModel

from comfuel_common.config import env_float, env_str
from comfuel_common.errors import SerialBarcodeMismatch, record_exception
from comfuel_common.logs import log_event
from comfuel_common.web import make_app, run

log = logging.getLogger("vision-gateway")

APP_VERSION = env_str("APP_VERSION", "2.4.0")
CHECKS = ("weld_seam", "surface_defect", "dimension", "cap_fit")
VISION_FAIL_RATE = env_float("VISION_FAIL_RATE", 0.001)
MISMATCH_RATE = env_float("BARCODE_MISMATCH_RATE", 0.0008)
REGRESSION_MISMATCH_RATE = 0.08

app = make_app("vision-gateway")


class TankRef(BaseModel):
    tank_id: str
    serial_number: str
    plant: str
    line: str
    oem: str = ""
    part_number: str = ""


class BarcodeRequest(TankRef):
    barcode_serial: str


def regressed(plant: str, line: str) -> bool:
    return APP_VERSION == "2.4.1" and plant == "toledo" and line == "line-2"


def _burn_cpu(seconds: float) -> None:
    """Busy loop so the regression shows up in CPU and the profiler."""
    end = time.perf_counter() + seconds
    digest = b"comfuel"
    while time.perf_counter() < end:
        digest = hashlib.sha256(digest).digest()


def _run_check(name: str, budget: float, slow: bool, force_fail: bool) -> dict:
    with tracer.trace("vision.camera_check", resource=name) as span:
        time.sleep(budget * random.uniform(0.8, 1.2))
        if slow:  # S3 regression: a bit more than double the normal capture time
            _burn_cpu(budget * 0.6)
            time.sleep(budget * 0.6)
        confidence = round(random.uniform(0.35, 0.6) if force_fail else random.uniform(0.93, 0.999), 3)
        passed = confidence >= 0.9
        span.set_tags({"check": name, "confidence": confidence, "result": "ok" if passed else "fail"})
        return {"name": name, "passed": passed, "confidence": confidence}


@app.post("/checks")
def checks(req: TankRef):
    span = tracer.current_span()
    slow = regressed(req.plant, req.line)
    if slow:
        log_event(log, logging.WARNING, "camera_calibration_stale", tank_id=req.tank_id,
                  plant=req.plant, line=req.line, app_version=APP_VERSION, camera="cam-2")
    failing = random.choice(CHECKS) if random.random() < VISION_FAIL_RATE else None
    budget = random.uniform(0.15, 0.4) / len(CHECKS)
    results = [_run_check(name, budget, slow, name == failing) for name in CHECKS]
    passed = all(r["passed"] for r in results)
    if span:
        span.set_tags({"tank_id": req.tank_id, "plant": req.plant, "line": req.line,
                       "app_version": APP_VERSION, "result": "ok" if passed else "fail"})
    return {"passed": passed, "checks": results, "failed_check": failing, "version": APP_VERSION}


def _read_serial(serial: str, misread_rate: float) -> str:
    """Simulated OCR of the stamped serial; occasionally misreads one character."""
    if random.random() >= misread_rate:
        return serial
    pos = random.randrange(len(serial))
    return serial[:pos] + random.choice("0123456789ABCDEF") + serial[pos + 1:]


def _compare(ocr: str, barcode: str, req: BarcodeRequest) -> None:
    if ocr != barcode:
        raise SerialBarcodeMismatch(
            f"OCR serial {ocr} does not match barcode {barcode} "
            f"(plant={req.plant} line={req.line} version={APP_VERSION})"
        )


@app.post("/barcode/match")
def barcode_match(req: BarcodeRequest, response: Response):
    time.sleep(random.uniform(0.02, 0.08))
    rate = REGRESSION_MISMATCH_RATE if regressed(req.plant, req.line) else MISMATCH_RATE
    ocr = _read_serial(req.serial_number, rate)
    with tracer.trace("barcode.compare", resource="ocr_vs_barcode") as span:
        span.set_tags({"tank_id": req.tank_id, "serial_number": req.serial_number,
                       "plant": req.plant, "line": req.line, "app_version": APP_VERSION})
        try:
            _compare(ocr, req.barcode_serial, req)
            span.set_tag("result", "ok")
        except SerialBarcodeMismatch as exc:
            span.set_tag("result", "fail")
            record_exception(span, exc)
            record_exception(tracer.current_root_span(), exc)
            log_event(log, logging.ERROR, "serial_barcode_mismatch", exc=exc, tank_id=req.tank_id,
                      serial_number=req.serial_number, plant=req.plant, line=req.line,
                      step="serial.barcode.match", ocr_serial=ocr, app_version=APP_VERSION)
            response.status_code = 409
            return {"match": False, "ocr_serial": ocr, "error": type(exc).__name__, "message": str(exc)}
    return {"match": True, "ocr_serial": ocr, "version": APP_VERSION}


if __name__ == "__main__":
    run(app)
