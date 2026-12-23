"""Polls chaos-controller GET /scenarios every few seconds.

Uses urllib (not instrumented by ddtrace) so polling does not create a trace
every 5 seconds in every service.
"""
import json
import logging
import threading
import time
import urllib.request

from .config import env_float, env_str
from .logs import log_event

log = logging.getLogger("comfuel.chaos")


def fetch_enabled(url: str, timeout: float = 3.0) -> set:
    with urllib.request.urlopen(f"{url.rstrip('/')}/scenarios", timeout=timeout) as resp:
        body = json.load(resp)
    return {s["id"] for s in body.get("scenarios", []) if s.get("enabled")}


class ChaosState:
    def __init__(self, url: str = None, interval: float = None):
        self.url = url or env_str("CHAOS_URL", "http://chaos-controller:8080")
        self.interval = interval or env_float("CHAOS_POLL_SECONDS", 5.0)
        self._enabled = set()
        self._thread = None

    def start(self) -> "ChaosState":
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="chaos-poller", daemon=True)
            self._thread.start()
        return self

    def enabled(self, scenario_id: str) -> bool:
        return scenario_id in self._enabled

    def _loop(self) -> None:
        while True:
            try:
                current = fetch_enabled(self.url)
                if current != self._enabled:
                    log_event(log, logging.INFO, "chaos_state_changed", enabled=sorted(current),
                              previous=sorted(self._enabled))
                self._enabled = current
            except Exception as exc:  # noqa: BLE001 - controller may be restarting
                log.debug("chaos poll failed: %s", exc)
            time.sleep(self.interval)


chaos = ChaosState()
