"""seed-history: backfills years of synthetic tank records for the audit demo.

Writes SEED_RECORDS (default 20,000) tank_correlation rows with created_at
spread over the last SEED_YEARS (default 8) years, marked as already
archived, plus the matching audit_evidence lines as gzipped NDJSON in the
archive bucket using the Datadog log archive layout
(dt=YYYYMMDD/hour=HH/archive_*.json.gz).

Real Datadog archives are written by Datadog itself. This script only
simulates older application records so the archive and rehydration story
has history behind it. It is idempotent: a finished run is recorded in
seed_runs and the next run exits immediately.
"""
import gzip
import hashlib
import json
import logging
import os
import random
import sys
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from comfuel_common.config import ALL_LINES, ALL_PLANTS, OEMS, PART_NUMBERS, PLANT_CODES, env_int, env_str
from comfuel_common.db import connect, ensure_schema
from comfuel_common.logs import log_event, setup_logging

log = logging.getLogger("seed-history")

RECORDS = env_int("SEED_RECORDS", 20000)
YEARS = env_int("SEED_YEARS", 8)
BUCKET = env_str("ARCHIVE_BUCKET", "comfuel-archive")
PREFIX = env_str("SEED_ARCHIVE_PREFIX", "datadog-archive-sim")
RUN_NAME = env_str("SEED_RUN_NAME", "history-v1")
UPLOAD_THREADS = 16
CHECKS = ("weld_seam", "surface_defect", "dimension", "cap_fit")


def make_record(i: int, rng: random.Random, now: datetime) -> dict:
    created = now - timedelta(seconds=rng.uniform(3600, YEARS * 365.25 * 86400))
    plant, line, oem = rng.choice(ALL_PLANTS), rng.choice(ALL_LINES), rng.choice(OEMS)
    tank_id = f"HIST-{i:06d}"
    serial = f"CF-{PLANT_CODES[plant]}{line[-1]}-{created:%y%m%d}-H{i:06d}"
    uris = [f"s3://comfuel-images/{plant}/{line}/{created:%Y/%m/%d}/{tank_id}/img_{n:02d}.jpg" for n in range(1, 7)]
    held = rng.random() < 0.003
    return {"tank_id": tank_id, "serial_number": serial, "barcode_serial": serial, "plant": plant, "line": line,
            "oem": oem, "part_number": rng.choice(PART_NUMBERS[oem]), "status": "HOLD" if held else "COMPLETE",
            "vision_result": {"passed": True, "checks": [{"name": c, "passed": True,
                                                          "confidence": round(rng.uniform(0.93, 0.999), 3)}
                                                         for c in CHECKS]},
            "image_uris": uris, "created_at": created, "retention_until": created + timedelta(days=365 * 7),
            "archived_at": min(created + timedelta(days=1), now)}


def archive_event(rec: dict) -> dict:
    """One audit evidence event in the shape of a Datadog archive line."""
    attrs = {k: rec[k] for k in ("tank_id", "serial_number", "plant", "line", "oem", "part_number", "image_uris")}
    attrs.update({"step_results": {"vision.checks": "ok", "serial.barcode.match": "ok", "image.upload": "ok",
                                   "log.write": "ok", "correlation.txn": "ok" if rec["status"] == "COMPLETE" else "fail"},
                  "retention_until": rec["retention_until"].isoformat(), "log_type": "audit_evidence"})
    attrs["checksum_sha256"] = hashlib.sha256(json.dumps(attrs, sort_keys=True).encode()).hexdigest()
    return {"_id": uuid.uuid5(uuid.NAMESPACE_URL, rec["tank_id"]).hex, "date": rec["created_at"].isoformat(),
            "service": "quality-orchestrator", "host": f"{rec['plant']}-mes-01", "source": "comfuel-audit",
            "status": "info", "message": "audit_evidence",
            "tags": ["env:demo", "source:comfuel-audit", f"plant:{rec['plant']}", f"line:{rec['line']}"],
            "attributes": attrs}


def write_db(records: list) -> None:
    cols = ("tank_id", "serial_number", "barcode_serial", "plant", "line", "oem", "part_number", "status",
            "vision_result", "image_uris", "log_ref", "created_at", "retention_until", "archived_at")
    with connect() as conn:
        conn.execute("CREATE TEMP TABLE seed_tmp (LIKE tank_correlation INCLUDING DEFAULTS) ON COMMIT DROP")
        with conn.cursor().copy(f"COPY seed_tmp ({', '.join(cols)}) FROM STDIN") as copy:
            for r in records:
                copy.write_row([r["tank_id"], r["serial_number"], r["barcode_serial"], r["plant"], r["line"],
                                r["oem"], r["part_number"], r["status"], Jsonb(r["vision_result"]), r["image_uris"],
                                f"seed:{r['tank_id']}", r["created_at"], r["retention_until"], r["archived_at"]])
        conn.execute("INSERT INTO tank_correlation SELECT * FROM seed_tmp ON CONFLICT (tank_id) DO NOTHING")


def write_archive(records: list) -> int:
    import boto3
    from botocore.config import Config
    s3 = boto3.client("s3", endpoint_url=env_str("S3_ENDPOINT", "http://minio:9000"),
                      aws_access_key_id=os.getenv("MINIO_ROOT_USER", ""),
                      aws_secret_access_key=os.getenv("MINIO_ROOT_PASSWORD", ""), region_name="us-east-1",
                      config=Config(max_pool_connections=UPLOAD_THREADS))
    if BUCKET not in {b["Name"] for b in s3.list_buckets().get("Buckets", [])}:
        s3.create_bucket(Bucket=BUCKET)
    by_day = defaultdict(list)
    for rec in records:
        by_day[rec["created_at"].strftime("%Y%m%d")].append(rec)

    def put(day_records: list) -> None:
        day_records.sort(key=lambda r: r["created_at"])
        first = day_records[0]["created_at"]
        key = (f"{PREFIX}/dt={first:%Y%m%d}/hour={first:%H}/archive_{first:%H%M%S}.0000."
               f"{uuid.uuid5(uuid.NAMESPACE_URL, first.isoformat()).hex[:22]}.json.gz")
        body = "\n".join(json.dumps(archive_event(r), default=str) for r in day_records).encode()
        s3.put_object(Bucket=BUCKET, Key=key, Body=gzip.compress(body))

    with ThreadPoolExecutor(max_workers=UPLOAD_THREADS) as pool:
        list(pool.map(put, by_day.values()))
    return len(by_day)


def main() -> int:
    setup_logging()
    ensure_schema()
    with connect() as conn:
        done = conn.execute("SELECT records, completed_at FROM seed_runs WHERE name = %s", (RUN_NAME,)).fetchone()
    if done:
        log_event(log, logging.INFO, "seed_skipped", reason="already seeded", records=done[0], completed_at=done[1])
        return 0
    rng = random.Random(42)  # deterministic, so a partial rerun writes the same rows and keys
    now = datetime.now(timezone.utc).replace(microsecond=0)
    records = [make_record(i, rng, now) for i in range(RECORDS)]
    write_db(records)
    files = write_archive(records)
    with connect() as conn:
        conn.execute("INSERT INTO seed_runs (name, records) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                     (RUN_NAME, RECORDS))
    log_event(log, logging.INFO, "seed_completed", records=RECORDS, archive_files=files, bucket=BUCKET)
    return 0


if __name__ == "__main__":
    sys.exit(main())
