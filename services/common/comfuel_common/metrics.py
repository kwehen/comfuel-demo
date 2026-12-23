"""DogStatsD wrapper that enforces bounded tag keys per metric.

Metrics never carry tank_id or serial_number: those belong on spans and logs.
The datadog client adds env/service/version from DD_ENV/DD_SERVICE/DD_VERSION
and the origin-detection entity id from DD_ENTITY_ID automatically.
"""
import logging
import os

from datadog.dogstatsd import DogStatsd

log = logging.getLogger(__name__)

TANK_KEYS = {"plant", "line", "oem", "part_number", "shift"}
METRIC_TAG_KEYS = {
    "comfuel.tank.started": TANK_KEYS,
    "comfuel.tank.completed": TANK_KEYS,
    "comfuel.tank.hold": {"plant", "line", "step", "reason", "shift"},
    "comfuel.step.duration": {"plant", "line", "step"},
    "comfuel.line.downtime_seconds": {"plant", "line", "cause"},
    "comfuel.line.state": {"plant", "line"},
    "comfuel.shipment.late": {"plant", "oem"},
    "comfuel.images.uploaded": {"plant", "line"},
    "comfuel.images.upload_bytes": {"plant", "line"},
    "comfuel.retention.records_expected": {"plant"},
    "comfuel.retention.records_archived": {"plant"},
    "comfuel.retention.lag_records": {"plant"},
    "comfuel.retention.oldest_record_age_days": {"plant"},
    "comfuel.loadgen.dropped": {"plant", "line"},
    "comfuel.loadgen.response": {"plant", "status_class"},
}
FORBIDDEN_KEYS = {"tank_id", "serial_number", "barcode_serial", "ocr_serial"}


def _url_host_port():
    """Honour DD_DOGSTATSD_URL (udp://host:port) if set, else DD_AGENT_HOST."""
    url = os.getenv("DD_DOGSTATSD_URL", "")
    if url.startswith("udp://"):
        host, _, port = url[len("udp://"):].partition(":")
        return host, int(port or 8125)
    return os.getenv("DD_AGENT_HOST", "localhost"), int(os.getenv("DD_DOGSTATSD_PORT", "8125"))


class Metrics:
    def __init__(self):
        host, port = _url_host_port()
        self.client = DogStatsd(host=host, port=port, disable_telemetry=True)

    @staticmethod
    def tags_for(name: str, tags: dict) -> list:
        allowed = METRIC_TAG_KEYS.get(name)
        out = []
        for key, value in tags.items():
            if value is None or key in FORBIDDEN_KEYS:
                continue
            if allowed is not None and key not in allowed:
                continue
            out.append(f"{key}:{value}")
        return out

    def increment(self, name: str, value: float = 1, **tags) -> None:
        self.client.increment(name, value, tags=self.tags_for(name, tags))

    def count(self, name: str, value: float, **tags) -> None:
        self.client.increment(name, value, tags=self.tags_for(name, tags))

    def gauge(self, name: str, value: float, **tags) -> None:
        self.client.gauge(name, value, tags=self.tags_for(name, tags))

    def distribution(self, name: str, value: float, **tags) -> None:
        self.client.distribution(name, value, tags=self.tags_for(name, tags))

    def flush(self) -> None:
        try:
            self.client.flush()
        except Exception:  # noqa: BLE001 - best effort on shutdown
            log.debug("dogstatsd flush failed", exc_info=True)


metrics = Metrics()
