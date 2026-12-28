"""Autopilot: failures that happen on their own during demo time.

One incident at a time, picked at random from AUTOPILOT_SCENARIOS (S7 is
never automatic), never the same scenario twice in a row. The gap to the
next incident is measured from the end of the previous one. Between
incidents, short blips of S1, S2 or S8 add a handful of real errors without
taking a line down.

Ownership: autopilot only disables scenarios it enabled itself. While the
presenter has any scenario enabled by hand it starts nothing; once they are
all off it waits a full gap before the next incident.

This module is plain Python (no FastAPI, no tracer) so the rules can be unit
tested with a fake clock. main.py wires in the scenario switch, the printer
fix and telemetry.
"""
import logging
import os
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

log = logging.getLogger("chaos-controller.autopilot")

AUTOMATIC = ("S1", "S2", "S3", "S4", "S5", "S6", "S8")  # S7 (OOMKill) stays manual
BLIP_SCENARIOS = ("S1", "S2", "S8")
S4 = "S4"
# Incident duration range per scenario, in seconds. Reasoning is in the README (Autopilot section).
DURATIONS = {
    "S1": (240, 420),   # uploads stall 8-25 s; hold-only lines stop after 60 s
    "S2": (240, 420),   # lock waits within 30 s; held tanks then line-down
    "S3": (900, 1200),  # canary doubles vision.checks; the 10 min avg passes 580 ms after about 8 min
    "S4": (300, 360),   # jam after 50-150 s at a 5 s printer tick, then 2+ min of line down
    "S5": (600, 900),   # drift about 5%/min: 10-15 min reaches 1.5-1.7x cycle time
    "S6": (960, 1200),  # retention runs every 5 min: at least 3 skipped runs
    "S8": (240, 420),   # 10% 500s; long enough for APM error-rate monitors
}


def _bool(env, name: str, default: bool) -> bool:
    return env.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _range(env, prefix: str, default: tuple) -> tuple:
    lo = float(env.get(f"{prefix}_MIN_SECONDS", default[0]))
    hi = float(env.get(f"{prefix}_MAX_SECONDS", default[1]))
    return (min(lo, hi), max(lo, hi))


def _ids(env, name: str, default: tuple, allowed: tuple) -> tuple:
    raw = env.get(name, "")
    ids = [s.strip().upper() for s in raw.split(",") if s.strip()] if raw else default
    return tuple(s for s in ids if s in allowed)


def _durations(raw: str) -> dict:
    """AUTOPILOT_DURATIONS="S4=300-360,S5=600-900" overrides single entries."""
    out = dict(DURATIONS)
    for item in filter(None, (p.strip() for p in raw.split(","))):
        sid, _, span = item.partition("=")
        lo, _, hi = span.partition("-")
        out[sid.strip().upper()] = (float(lo), float(hi or lo))
    return out


def iso(ts) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts is not None else None


@dataclass
class Config:
    enabled: bool = True
    blips_enabled: bool = True
    scenarios: tuple = AUTOMATIC
    blip_scenarios: tuple = BLIP_SCENARIOS
    gap: tuple = (900, 1500)
    duration: tuple = (180, 360)  # fallback for a scenario without an entry in durations
    durations: dict = field(default_factory=lambda: dict(DURATIONS))
    blip_gap: tuple = (300, 600)
    blip_duration: tuple = (20, 30)
    tick: float = 1.0

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        return cls(
            enabled=_bool(env, "AUTOPILOT_ENABLED", True),
            blips_enabled=_bool(env, "AUTOPILOT_BLIPS_ENABLED", True),
            scenarios=_ids(env, "AUTOPILOT_SCENARIOS", AUTOMATIC, AUTOMATIC),
            blip_scenarios=_ids(env, "AUTOPILOT_BLIP_SCENARIOS", BLIP_SCENARIOS, BLIP_SCENARIOS),
            gap=_range(env, "AUTOPILOT_GAP", (900, 1500)),
            duration=_range(env, "AUTOPILOT_DURATION", (180, 360)),
            durations=_durations(env.get("AUTOPILOT_DURATIONS", "")),
            blip_gap=_range(env, "AUTOPILOT_BLIP", (300, 600)),
            blip_duration=_range(env, "AUTOPILOT_BLIP_DURATION", (20, 30)),
            tick=float(env.get("AUTOPILOT_TICK_SECONDS", 1.0)),
        )


class Conflict(Exception):
    """The request clashes with what is running now (HTTP 409)."""


class Autopilot:
    def __init__(self, config: Config, set_scenario, enabled_scenarios, fix_printer,
                 notify=lambda event, entry: None, clock=time.time, rng=None):
        self.cfg = config
        self._set_scenario = set_scenario        # (sid, enabled) -> switches the shared scenario state
        self._enabled_scenarios = enabled_scenarios  # () -> set of enabled scenario ids
        self._fix_printer = fix_printer          # () -> fixes the S4 printer, like /scenarios/clear
        self._notify = notify                    # (event, entry) -> logs, events, spans
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._seq = 0
        self.enabled = config.enabled
        self.current = None
        self.history = deque(maxlen=20)
        self.last_incident = None
        self.blocked_by = []
        self.next_incident_at = self.next_blip_at = None
        if self.enabled:
            self._plan(self._clock())

    # ------------------------------------------------------------ public API
    def start(self) -> None:
        threading.Thread(target=self._loop, name="autopilot", daemon=True).start()

    def tick(self) -> None:
        with self._lock:
            now = self._clock()
            if self.current and now >= self.current["ends_at"]:
                self._end("completed", now)
            if not self.enabled or self.current:
                return
            manual = sorted(self._enabled_scenarios())  # nothing is ours while current is None
            if manual:
                self.blocked_by = manual
                return
            if self.blocked_by:
                self.blocked_by = []
                self._plan(now)  # the presenter just finished: give the room a full gap
                return
            if self.cfg.scenarios and now >= self.next_incident_at:
                sid = self._pick(self.cfg.scenarios, set())
                self._start("incident", sid, self._duration(sid), now, "schedule")
            elif self.cfg.blips_enabled and self.cfg.blip_scenarios and now >= self.next_blip_at:
                sid = self._rng.choice(self.cfg.blip_scenarios)
                self._start("blip", sid, self._rng.uniform(*self.cfg.blip_duration), now, "schedule")

    def enable(self) -> dict:
        with self._lock:
            if not self.enabled:
                self.enabled, self.blocked_by = True, []
                self._plan(self._clock())
            return self.status()

    def disable(self) -> dict:
        with self._lock:
            self.enabled = False
            if self.current:
                self._end("autopilot_disabled", self._clock())
            return self.status()

    def trigger(self, scenario: str = None, duration: float = None) -> dict:
        """Start an incident now (presenter request), even while autopilot is disabled."""
        with self._lock:
            now = self._clock()
            if self.current and self.current["kind"] == "incident":
                raise Conflict(f"autopilot incident {self.current['scenario']} is already running")
            manual = set(self._enabled_scenarios()) - self._owned()
            if scenario:
                scenario = scenario.upper()
                if scenario not in AUTOMATIC:
                    raise ValueError(f"{scenario} cannot run on autopilot (allowed: {', '.join(AUTOMATIC)})")
                if scenario in manual:
                    raise Conflict(f"{scenario} is already enabled by hand")
            else:
                scenario = self._pick(self.cfg.scenarios or AUTOMATIC, manual)
                if scenario is None:
                    raise Conflict("every autopilot scenario is already enabled by hand")
            if self.current:  # a blip gives way to the incident
                self._end("preempted", now)
            return self._start("incident", scenario, duration or self._duration(scenario), now, "api")

    def release(self, sid: str, reason: str) -> None:
        """The presenter switched sid by hand: it is theirs now, so autopilot lets go without touching it."""
        with self._lock:
            if self.current and self.current["scenario"] == sid:
                self._end(reason, self._clock(), switch_off=False)

    def abort(self, reason: str) -> None:
        """End whatever autopilot runs (POST /scenarios/clear). Leaves autopilot enabled."""
        with self._lock:
            if self.current:
                self._end(reason, self._clock())

    def status(self) -> dict:
        with self._lock:
            on = self.enabled
            return {
                "enabled": on,
                "blips_enabled": self.cfg.blips_enabled,
                "current": self._view(self.current),
                "next_incident_at": iso(self.next_incident_at) if on and self.cfg.scenarios else None,
                "next_blip_at": iso(self.next_blip_at) if on and self.cfg.blips_enabled else None,
                "blocked_by_manual": list(self.blocked_by),
                "settings": {
                    "scenarios": list(self.cfg.scenarios), "blip_scenarios": list(self.cfg.blip_scenarios),
                    "gap_seconds": list(self.cfg.gap), "blip_gap_seconds": list(self.cfg.blip_gap),
                    "blip_duration_seconds": list(self.cfg.blip_duration),
                    "duration_seconds": {s: list(self.cfg.durations.get(s, self.cfg.duration)) for s in AUTOMATIC},
                },
                "history": [self._view(e) for e in self.history],
            }

    # ------------------------------------------------------------ internals
    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - keep the autopilot alive
                log.exception("autopilot_tick_failed")
            time.sleep(self.cfg.tick)

    def _owned(self) -> set:
        return {self.current["scenario"]} if self.current else set()

    def _plan(self, now: float, incident: bool = True) -> None:
        if incident:
            self.next_incident_at = now + self._rng.uniform(*self.cfg.gap)
        self.next_blip_at = now + self._rng.uniform(*self.cfg.blip_gap)

    def _pick(self, pool, exclude: set):
        choices = [s for s in pool if s not in exclude]
        fresh = [s for s in choices if s != self.last_incident]
        return self._rng.choice(fresh or choices) if choices else None

    def _duration(self, sid: str) -> float:
        return self._rng.uniform(*self.cfg.durations.get(sid, self.cfg.duration))

    def _start(self, kind: str, sid: str, duration: float, now: float, trigger: str) -> dict:
        self._seq += 1
        entry = {"id": self._seq, "kind": kind, "scenario": sid, "trigger": trigger,
                 "duration_seconds": round(duration, 1), "started_at": now, "ends_at": now + duration}
        self._set_scenario(sid, True)
        self.current = entry
        if kind == "incident":
            self.last_incident = sid
        self._notify(f"autopilot_{kind}_started", dict(entry))
        return self._view(entry)

    def _end(self, reason: str, now: float, switch_off: bool = True) -> None:
        entry, self.current = self.current, None
        if switch_off:
            self._set_scenario(entry["scenario"], False)
            if entry["scenario"] == S4:
                self._fix_printer()  # baseline means a working line, as /scenarios/clear does
        entry.update(ended_at=now, end_reason=reason, actual_seconds=round(now - entry["started_at"], 1))
        self.history.appendleft(entry)
        self._notify(f"autopilot_{entry['kind']}_ended", dict(entry))
        self._plan(now, incident=entry["kind"] == "incident")  # gaps count from the end

    @staticmethod
    def _view(entry):
        if entry is None:
            return None
        return {**entry, "started_at": iso(entry["started_at"]), "ends_at": iso(entry["ends_at"]),
                **({"ended_at": iso(entry["ended_at"])} if "ended_at" in entry else {})}
