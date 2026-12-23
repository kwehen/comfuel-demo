"""reporting-service: rehydrates tank records for customer and auditor reports.

Real-world stand-in: the quality reporting portal that rebuilds a tank's
full record (DB row plus image links) when an OEM asks for evidence.

GET /report/tank/{serial} is the rehydration path. GET /report/daily runs an
unindexed aggregate (visible in APM and DBM). Under S7 a background thread
leaks memory until the container is OOMKilled (limit 256Mi).
"""
import logging
import os
import threading
import time

import httpx
from fastapi import HTTPException

from comfuel_common.chaos import chaos
from comfuel_common.config import env_float, env_int, env_str
from comfuel_common.errors import ReportBuildError
from comfuel_common.logs import log_event
from comfuel_common.web import make_app, run

log = logging.getLogger("reporting-service")

CORRELATION_URL = env_str("CORRELATION_URL", "http://correlation-db-api:8080")
IMAGE_BASE_URL = env_str("IMAGE_BASE_URL", "http://image-store:8080/images")
LEAK_CHUNK_MB = env_int("LEAK_CHUNK_MB", 2)
LEAK_INTERVAL = env_float("LEAK_INTERVAL_SECONDS", 2.0)

http = httpx.Client(base_url=CORRELATION_URL, timeout=30)
_report_cache = []  # S7: grows without bound while the leak is active


def _leaker() -> None:
    leaking = False
    while True:
        if chaos.enabled("S7"):
            if not leaking:
                log_event(log, logging.WARNING, "report_cache_unbounded", chunk_mb=LEAK_CHUNK_MB)
                leaking = True
            # Random bytes so pages are really committed and RSS grows.
            _report_cache.append(os.urandom(LEAK_CHUNK_MB * 1024 * 1024))
            if len(_report_cache) % 10 == 0:
                log_event(log, logging.WARNING, "report_cache_growth",
                          cached_mb=len(_report_cache) * LEAK_CHUNK_MB)
        elif leaking:
            _report_cache.clear()
            leaking = False
        time.sleep(LEAK_INTERVAL)


async def _startup(app):
    chaos.start()
    threading.Thread(target=_leaker, name="report-cache", daemon=True).start()


app = make_app("reporting-service", startup=_startup)


def _image_link(uri: str) -> str:
    # s3://bucket/plant/line/yyyy/mm/dd/tank/img_NN.jpg -> HTTP link served by image-store
    key = uri.split("/", 3)[3] if uri.startswith("s3://") else uri
    return f"{IMAGE_BASE_URL}/{key}"


def _fetch(path: str, params: dict = None):
    try:
        resp = http.get(path, params=params)
    except httpx.HTTPError as exc:
        raise ReportBuildError(f"correlation-db-api unavailable: {exc}") from exc
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=resp.json().get("detail", "not found"))
    if resp.status_code >= 400:
        raise ReportBuildError(f"correlation-db-api returned {resp.status_code} for {path}")
    return resp.json()


@app.get("/report/tank/{serial}")
def tank_report(serial: str):
    rec = _fetch(f"/correlations/by-serial/{serial}")
    images = [_image_link(u) for u in rec.get("image_uris") or []]
    log_event(log, logging.INFO, "tank_report_built", tank_id=rec["tank_id"], serial_number=serial,
              plant=rec["plant"], line=rec["line"], image_count=len(images))
    return {"tank_id": rec["tank_id"], "serial_number": serial, "plant": rec["plant"], "line": rec["line"],
            "oem": rec["oem"], "part_number": rec["part_number"], "status": rec["status"],
            "created_at": rec["created_at"], "retention_until": rec["retention_until"],
            "vision_result": rec.get("vision_result"), "log_ref": rec.get("log_ref"), "images": images}


@app.get("/report/daily")
def daily(days: int = 1):
    rows = _fetch("/reports/daily", {"days": days})
    totals = {"tanks": sum(r["tanks"] for r in rows), "held": sum(r["held"] for r in rows)}
    log_event(log, logging.INFO, "daily_report_built", rows=len(rows), **totals)
    return {"days": days, "totals": totals, "rows": rows}


@app.get("/report/search")
def search(q: str):
    return {"query": q, "results": _fetch("/correlations/search", {"q": q})}


if __name__ == "__main__":
    run(app)
