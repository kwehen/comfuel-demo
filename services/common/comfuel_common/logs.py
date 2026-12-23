"""JSON logging with trace correlation, plus the audit evidence writer.

Every log line is one JSON object on stdout with the fields the Datadog log
pipeline expects (timestamp, level, message, service, dd.trace_id, ...).
Business fields are passed with log_event(..., tank_id=..., plant=...).
"""
import hashlib
import json
import logging
import logging.handlers
import os
import sys
import traceback
from datetime import datetime, timezone

from ddtrace.trace import tracer

from .config import ENV, SERVICE, VERSION

BUSINESS_FIELDS = ("tank_id", "serial_number", "plant", "line", "step")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def trace_fields() -> dict:
    """dd.trace_id / dd.span_id of the active span, in the format Datadog correlates."""
    ctx = tracer.get_log_correlation_context()
    if not ctx.get("dd.trace_id") or ctx.get("dd.trace_id") == "0":
        return {}
    return {"dd.trace_id": ctx["dd.trace_id"], "dd.span_id": ctx["dd.span_id"]}


def error_fields(exc: BaseException) -> dict:
    return {
        "error.kind": type(exc).__name__,
        "error.message": str(exc),
        "error.stack": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
    }


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "timestamp": _now_iso(),
            "level": record.levelname.lower(),
            "message": record.getMessage(),
            "service": SERVICE,
            "env": ENV,
            "version": VERSION,
            "logger": record.name,
        }
        out.update(getattr(record, "fields", {}) or {})
        out.update(trace_fields())
        if record.exc_info and record.exc_info[1] is not None:
            out.update(error_fields(record.exc_info[1]))
        return json.dumps(out, default=str)


def setup_logging(level: str = None) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level or os.getenv("LOG_LEVEL", "INFO"))
    for noisy in ("httpx", "httpcore", "botocore", "boto3", "urllib3", "ddtrace", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers[:] = []
        logging.getLogger(name).propagate = True


def log_event(logger: logging.Logger, level: int, message: str, exc: BaseException = None, **fields) -> None:
    """Log one structured event. exc adds error.kind/message/stack."""
    clean = {k: v for k, v in fields.items() if v is not None}
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    logger.log(level, message, extra={"fields": clean}, exc_info=exc_info)


def checksum(record: dict) -> str:
    body = json.dumps(record, sort_keys=True, default=str).encode()
    return hashlib.sha256(body).hexdigest()


class AuditWriter:
    """Writes audit evidence records as JSON lines.

    With AUDIT_LOG_PATH set, lines go to a size-capped rotating file that the
    audit-shipper sidecar tails to stdout (so the Agent tags them
    source:comfuel-audit). Without it, lines go to stdout.
    """

    def __init__(self, path: str = None, max_bytes: int = 4 * 1024 * 1024):
        self.path = path if path is not None else os.getenv("AUDIT_LOG_PATH", "")
        self.logger = logging.getLogger("comfuel.audit")
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        if self.path:
            handler = logging.handlers.RotatingFileHandler(self.path, maxBytes=max_bytes, backupCount=1)
            open(self.path, "a").close()  # the sidecar's tail -F needs the file to exist
        else:
            handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger.handlers[:] = [handler]

    def write(self, record: dict, event: str = "audit_evidence") -> dict:
        body = dict(record)
        body["checksum_sha256"] = checksum(record)
        body.update(
            {
                "timestamp": _now_iso(),
                "level": "info",
                "message": event,
                "service": SERVICE,
                "env": ENV,
                "version": VERSION,
                "ddsource": "comfuel-audit",
                "log_type": "audit_evidence",
            }
        )
        body.update(trace_fields())
        line = json.dumps(body, default=str)
        handler = self.logger.handlers[0]
        if isinstance(handler, logging.handlers.RotatingFileHandler):
            # Write through the handler directly so I/O errors surface as exceptions.
            if handler.shouldRollover(logging.makeLogRecord({"msg": line})):
                handler.doRollover()
            handler.stream.write(line + "\n")
            handler.stream.flush()
        else:
            self.logger.info(line)
        return body
