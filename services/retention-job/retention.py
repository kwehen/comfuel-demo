"""retention-job: nightly archive and retention compliance run (CronJob).

Real-world stand-in: the compliance batch that moves aged tank records to
cold storage and proves it with audit evidence. Every run, per plant, it
archives records older than ARCHIVE_AFTER_MINUTES (demo mode), writes one
audit evidence line per archived record, uploads the batch as NDJSON to the
archive bucket, and emits comfuel.retention.* metrics.

Under S6 it silently skips fort-wayne, so lag_records grows run after run.
"""
import gzip
import json
import logging
import os
import sys
from datetime import datetime, timezone

from ddtrace.trace import tracer
from psycopg.rows import dict_row

from comfuel_common.chaos import fetch_enabled
from comfuel_common.config import PLANTS, env_int, env_str
from comfuel_common.db import connect, ensure_schema
from comfuel_common.logs import AuditWriter, log_event, setup_logging
from comfuel_common.metrics import metrics

log = logging.getLogger("retention-job")

ARCHIVE_AFTER_MINUTES = env_int("ARCHIVE_AFTER_MINUTES", 15)
BATCH_LIMIT = env_int("ARCHIVE_BATCH_LIMIT", 5000)
ARCHIVE_BUCKET = env_str("ARCHIVE_BUCKET", "comfuel-archive")
SKIPPED_PLANT = "fort-wayne"
AUDIT_FIELDS = ("tank_id", "serial_number", "plant", "line", "oem", "part_number", "image_uris", "log_ref",
                "retention_until", "created_at")


def _s3():
    import boto3
    return boto3.client("s3", endpoint_url=env_str("S3_ENDPOINT", "http://minio:9000"),
                        aws_access_key_id=os.getenv("MINIO_ROOT_USER", ""),
                        aws_secret_access_key=os.getenv("MINIO_ROOT_PASSWORD", ""), region_name="us-east-1")


def _upload_batch(plant: str, rows: list, run_at: datetime) -> str:
    s3 = _s3()
    if ARCHIVE_BUCKET not in {b["Name"] for b in s3.list_buckets().get("Buckets", [])}:
        s3.create_bucket(Bucket=ARCHIVE_BUCKET)
    key = f"app-archive/plant={plant}/dt={run_at:%Y%m%d}/retention_{run_at:%H%M%S}.json.gz"
    body = gzip.compress("\n".join(json.dumps(r, default=str) for r in rows).encode())
    s3.put_object(Bucket=ARCHIVE_BUCKET, Key=key, Body=body)
    return f"s3://{ARCHIVE_BUCKET}/{key}"


def _stats(cur, plant: str) -> dict:
    return cur.execute(
        "SELECT count(*) FILTER (WHERE created_at < now() - make_interval(mins => %s)) AS expected,"
        " extract(epoch FROM now() - min(created_at)) / 86400.0 AS oldest_days"
        " FROM tank_correlation WHERE plant = %s AND archived_at IS NULL",
        (ARCHIVE_AFTER_MINUTES, plant)).fetchone()


def archive_plant(conn, plant: str, skip: bool, audit: AuditWriter, run_at: datetime) -> None:
    with tracer.trace("retention.plant", resource=plant) as span, conn.cursor(row_factory=dict_row) as cur:
        span.set_tag("plant", plant)
        before = _stats(cur, plant)
        archived = []
        if skip:
            log.debug("skipping %s", plant)  # S6: deliberately silent
        else:
            archived = cur.execute(
                "UPDATE tank_correlation SET archived_at = now() WHERE tank_id IN ("
                " SELECT tank_id FROM tank_correlation WHERE plant = %s AND archived_at IS NULL"
                " AND created_at < now() - make_interval(mins => %s) ORDER BY created_at LIMIT %s)"
                " RETURNING tank_id, serial_number, plant, line, oem, part_number, status, image_uris, log_ref,"
                " retention_until, created_at", (plant, ARCHIVE_AFTER_MINUTES, BATCH_LIMIT)).fetchall()
            conn.commit()
        archive_uri = _upload_batch(plant, archived, run_at) if archived else None
        for row in archived:
            audit.write({**{k: row[k] for k in AUDIT_FIELDS}, "step_results": {"retention.archive": "ok"},
                         "archive_uri": archive_uri, "archived_at": run_at.isoformat()}, event="record_archived")
        after = _stats(cur, plant)
        metrics.gauge("comfuel.retention.records_expected", before["expected"], plant=plant)
        metrics.count("comfuel.retention.records_archived", len(archived), plant=plant)
        metrics.gauge("comfuel.retention.lag_records", after["expected"], plant=plant)
        metrics.gauge("comfuel.retention.oldest_record_age_days", float(after["oldest_days"] or 0), plant=plant)
        span.set_tags({"records_expected": before["expected"], "records_archived": len(archived),
                       "lag_records": after["expected"]})
        log_event(log, logging.INFO, "retention_plant_done", plant=plant, records_expected=before["expected"],
                  records_archived=len(archived), lag_records=after["expected"], archive_uri=archive_uri)


def main() -> int:
    setup_logging()
    ensure_schema()
    try:
        enabled = fetch_enabled(env_str("CHAOS_URL", "http://chaos-controller:8080"))
    except Exception:  # noqa: BLE001 - run normally if the controller is down
        enabled = set()
    audit = AuditWriter(path="")
    run_at = datetime.now(timezone.utc)
    with tracer.trace("retention.run", resource="retention.run"), connect() as conn:
        for plant in PLANTS:
            archive_plant(conn, plant, "S6" in enabled and plant == SKIPPED_PLANT, audit, run_at)
    metrics.flush()
    tracer.shutdown(timeout=10)
    return 0


if __name__ == "__main__":
    sys.exit(main())
