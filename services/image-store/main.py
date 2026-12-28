"""image-store: SFTP/FTP-like image upload gateway backed by object storage.

Real-world stand-in: the plant's FTP drop that receives tank photos and
pushes them to Azure Blob. Here MinIO plays the blob store (S3 API, traced
through ddtrace's botocore integration). TCP port 2121 answers with an
FTP-style banner so a Synthetics TCP test can check reachability.

Each image is a small random payload (IMAGE_SIZE_BYTES, default 50 KB) but
metrics report LOGICAL_IMAGE_BYTES (about 3 MB) so storage math looks real.
Under S1 uploads stall 8-25 s and 30 percent raise ImageUploadTimeout.
"""
import asyncio
import logging
import os
import random
import time
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from ddtrace.trace import tracer
from pydantic import BaseModel

from comfuel_common.chaos import chaos
from comfuel_common.config import env_float, env_int, env_str
from comfuel_common.errors import ImageStorageFull, ImageUploadTimeout
from comfuel_common.logs import log_event
from comfuel_common.metrics import metrics
from comfuel_common.web import make_app, run

log = logging.getLogger("image-store")

BUCKET = env_str("IMAGE_BUCKET", "comfuel-images")
IMAGE_SIZE = env_int("IMAGE_SIZE_BYTES", 50 * 1024)
LOGICAL_SIZE = env_int("LOGICAL_IMAGE_BYTES", 3 * 1024 * 1024)
UPLOAD_FAIL_RATE = env_float("UPLOAD_FAIL_RATE", 0.0005)
FTP_PORT = env_int("FTP_PORT", 2121)
BANNER = b"220 ComFuel image-store FTP gateway ready\r\n"

s3 = boto3.client(
    "s3",
    endpoint_url=env_str("S3_ENDPOINT", "http://minio:9000"),
    aws_access_key_id=os.getenv("MINIO_ROOT_USER", ""),
    aws_secret_access_key=os.getenv("MINIO_ROOT_PASSWORD", ""),
    region_name="us-east-1",
    config=Config(retries={"max_attempts": 2}, connect_timeout=3, read_timeout=10, max_pool_connections=50),
)


def ensure_bucket() -> None:
    for attempt in range(30):
        try:
            existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
            if BUCKET not in existing:
                s3.create_bucket(Bucket=BUCKET)
            return
        except Exception as exc:  # noqa: BLE001 - MinIO may still be starting
            log.warning("object store not ready (attempt %s): %s", attempt + 1, exc)
            time.sleep(2)


async def _ftp_banner(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.write(BANNER)
    try:
        await writer.drain()
        await asyncio.wait_for(reader.read(256), timeout=2)
        writer.write(b"221 Goodbye\r\n")
        await writer.drain()
    except (asyncio.TimeoutError, ConnectionError):
        pass
    finally:
        writer.close()


async def _startup(app):
    chaos.start()
    await asyncio.to_thread(ensure_bucket)
    app.state.ftp = await asyncio.start_server(_ftp_banner, "0.0.0.0", FTP_PORT)
    log_event(log, logging.INFO, "ftp_banner_listening", port=FTP_PORT)


async def _shutdown(app):
    app.state.ftp.close()


def _ready() -> None:
    s3.head_bucket(Bucket=BUCKET)


app = make_app("image-store", ready_check=_ready, startup=_startup, shutdown=_shutdown)


class UploadRequest(BaseModel):
    tank_id: str
    plant: str
    line: str
    count: int = 6


def _simulate_s1(req: UploadRequest) -> None:
    delay = random.uniform(8, 25)
    with tracer.trace("ftp.transfer.stall", resource="s1_degradation") as span:
        span.set_tags({"tank_id": req.tank_id, "plant": req.plant, "line": req.line, "stall_seconds": delay})
        time.sleep(delay)
    if random.random() < 0.30:
        raise ImageUploadTimeout(f"FTP transfer of {req.count} images timed out after {delay:.1f}s")


def _put_images(req: UploadRequest) -> list:
    now = datetime.now(timezone.utc)
    uris = []
    for n in range(1, req.count + 1):
        key = f"{req.plant}/{req.line}/{now:%Y/%m/%d}/{req.tank_id}/img_{n:02d}.jpg"
        try:
            s3.put_object(Bucket=BUCKET, Key=key, Body=os.urandom(IMAGE_SIZE), ContentType="image/jpeg")
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "ClientError")
            if code in ("XMinioStorageFull", "InsufficientStorage", "QuotaExceeded"):
                raise ImageStorageFull(f"blob storage is full, write refused ({code})") from exc
            raise ImageUploadTimeout(f"blob storage rejected the upload ({code})") from exc
        except BotoCoreError as exc:
            raise ImageUploadTimeout(f"blob storage unreachable: {exc}") from exc
        uris.append(f"s3://{BUCKET}/{key}")
    return uris


@app.post("/uploads")
def upload(req: UploadRequest):
    span = tracer.current_span()
    if span:
        span.set_tags({"tank_id": req.tank_id, "plant": req.plant, "line": req.line, "image.count": req.count})
    count = max(1, min(req.count, 12))
    req.count = count
    time.sleep(random.uniform(0.3, 0.9))  # simulated WAN transfer to blob storage
    try:
        if chaos.enabled("S1"):
            _simulate_s1(req)
        if random.random() < UPLOAD_FAIL_RATE:
            raise ImageUploadTimeout("FTP data channel closed before transfer completed")
    except ImageUploadTimeout as exc:
        log_event(log, logging.ERROR, "image_upload_timeout", exc=exc, tank_id=req.tank_id, plant=req.plant,
                  line=req.line, step="image.upload")
        raise
    try:
        uris = _put_images(req)
    except (ImageStorageFull, ImageUploadTimeout) as exc:
        log_event(log, logging.ERROR, "image_upload_failed", exc=exc, tank_id=req.tank_id, plant=req.plant,
                  line=req.line, step="image.upload")
        raise
    metrics.increment("comfuel.images.uploaded", count, plant=req.plant, line=req.line)
    metrics.count("comfuel.images.upload_bytes", count * LOGICAL_SIZE, plant=req.plant, line=req.line)
    log_event(log, logging.INFO, "images_uploaded", tank_id=req.tank_id, plant=req.plant, line=req.line,
              step="image.upload", image_count=count, logical_bytes=count * LOGICAL_SIZE)
    return {"tank_id": req.tank_id, "uris": uris, "logical_size_bytes": count * LOGICAL_SIZE}


@app.get("/images/{key:path}")
def image_info(key: str):
    head = s3.head_object(Bucket=BUCKET, Key=key)
    return {"key": key, "size_bytes": head["ContentLength"], "logical_size_bytes": LOGICAL_SIZE}


if __name__ == "__main__":
    run(app)
