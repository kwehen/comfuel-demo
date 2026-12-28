"""Unit tests for the autopilot scheduler (fake clock, no network).

Run: env -u PYTHONPATH .venv/bin/python -m pytest services/chaos-controller/test_autopilot.py
"""
import random

import pytest

from autopilot import AUTOMATIC, DURATIONS, Autopilot, Config, Conflict


class World:
    """Stands in for chaos-controller: the scenario switchboard, the printer and the clock."""

    def __init__(self):
        self.now = 1_000_000.0
        self.enabled = set()
        self.fixes = 0
        self.events = []

    def set(self, sid, on):
        (self.enabled.add if on else self.enabled.discard)(sid)

    def enabled_ids(self):
        return set(self.enabled)

    def fix(self):
        self.fixes += 1

    def notify(self, event, entry):
        self.events.append((event, entry))


def make(world, seed=1, **overrides):
    cfg = Config(**{"gap": (100, 150), "blip_gap": (30, 60), "blip_duration": (20, 30),
                    "durations": {s: (40, 60) for s in AUTOMATIC}, **overrides})
    return Autopilot(cfg, world.set, world.enabled_ids, world.fix, world.notify,
                     clock=lambda: world.now, rng=random.Random(seed))


def run(ap, world, seconds, on_tick=None):
    for _ in range(int(seconds)):
        world.now += 1
        ap.tick()
        if on_tick:
            on_tick()


def incidents(world):
    return [e for ev, e in world.events if ev == "autopilot_incident_started"]


def test_defaults_match_the_owner_spec():
    cfg = Config.from_env({})
    assert cfg.enabled and cfg.blips_enabled
    assert cfg.scenarios == ("S1", "S2", "S3", "S4", "S5", "S6", "S8")
    assert cfg.gap == (900, 1500) and cfg.duration == (180, 360)
    assert cfg.blip_gap == (300, 600) and cfg.blip_scenarios == ("S1", "S2", "S8")
    assert 20 <= cfg.blip_duration[0] <= cfg.blip_duration[1] <= 40
    assert cfg.durations == DURATIONS
    assert DURATIONS["S3"] == (900, 1200)  # the 10 min camera monitor needs about 8 min to cross


def test_env_overrides_and_s7_filtered():
    cfg = Config.from_env({"AUTOPILOT_ENABLED": "false", "AUTOPILOT_SCENARIOS": "s1,S3,S7,S5",
                           "AUTOPILOT_GAP_MIN_SECONDS": "5", "AUTOPILOT_GAP_MAX_SECONDS": "9",
                           "AUTOPILOT_DURATIONS": "S5=10-20,S4=30"})
    assert not cfg.enabled
    assert cfg.scenarios == ("S1", "S3", "S5")
    assert cfg.gap == (5.0, 9.0)
    assert cfg.durations["S5"] == (10.0, 20.0) and cfg.durations["S4"] == (30.0, 30.0)


def test_one_at_a_time_no_repeats_never_s7():
    w = World()
    ap = make(w, scenarios=Config.from_env({"AUTOPILOT_SCENARIOS": "S1,S2,S3,S4,S5,S6,S7,S8"}).scenarios)

    def one_at_a_time():
        assert len(w.enabled) <= 1
        assert ap.current is None or w.enabled == {ap.current["scenario"]}

    run(ap, w, 8 * 3600, one_at_a_time)
    seq = [e["scenario"] for e in incidents(w)]
    assert len(seq) > 50
    assert all(a != b for a, b in zip(seq, seq[1:]))
    assert "S7" not in seq and "S3" in seq
    assert set(seq) == set(AUTOMATIC)
    blips = [e["scenario"] for ev, e in w.events if ev == "autopilot_blip_started"]
    assert blips and set(blips) <= {"S1", "S2", "S8"}


def test_incident_durations_and_gap_from_the_end():
    w = World()
    ap = make(w, blips_enabled=False)
    run(ap, w, 4 * 3600)
    ends = [e for ev, e in w.events if ev == "autopilot_incident_ended"]
    starts = incidents(w)
    for end, nxt in zip(ends, starts[1:]):
        assert 40 <= end["actual_seconds"] <= 61
        assert 100 <= nxt["started_at"] - end["ended_at"] <= 151


def test_blips_only_between_incidents():
    w = World()
    ap = make(w)
    run(ap, w, 4 * 3600)
    # Entries alternate cleanly: every start is followed by its own end before the next start.
    kinds = [(ev.rsplit("_", 1)[1], e["id"]) for ev, e in w.events]
    for (a, ida), (b, idb) in zip(kinds[::2], kinds[1::2]):
        assert a == "started" and b == "ended" and ida == idb
    for ev, e in w.events:
        if ev == "autopilot_blip_ended" and e["end_reason"] == "completed":
            assert 20 <= e["actual_seconds"] <= 31


def test_trigger_rejects_s7_and_a_second_incident():
    w = World()
    ap = make(w)
    for sid in ("S7", "S9"):
        with pytest.raises(ValueError):
            ap.trigger(sid)
    ap.trigger("S1", duration=30)
    with pytest.raises(Conflict):
        ap.trigger("S2")


def test_trigger_accepts_s3_with_its_own_duration():
    w = World()
    ap = make(w, blips_enabled=False, durations=dict(DURATIONS))
    entry = ap.trigger("s3")
    assert entry["kind"] == "incident" and entry["scenario"] == "S3" and w.enabled == {"S3"}
    assert 900 <= entry["duration_seconds"] <= 1200
    run(ap, w, 1201)
    assert w.enabled == set() and ap.history[0]["end_reason"] == "completed"
    assert "S3" in ap.status()["settings"]["duration_seconds"]


def test_s3_is_never_a_blip():
    cfg = Config.from_env({"AUTOPILOT_BLIP_SCENARIOS": "S1,S3,S7,S8"})
    assert cfg.blip_scenarios == ("S1", "S8")
    w = World()
    ap = make(w, scenarios=(), blip_gap=(5, 10))
    run(ap, w, 6 * 3600)
    blips = [e["scenario"] for ev, e in w.events if ev == "autopilot_blip_started"]
    assert len(blips) > 100 and "S3" not in blips and not incidents(w)


def test_manual_scenario_blocks_autopilot_until_all_off():
    w = World()
    ap = make(w)
    w.set("S7", True)  # presenter enabled S7 by hand
    run(ap, w, 1000)
    assert incidents(w) == [] and ap.current is None
    assert ap.status()["blocked_by_manual"] == ["S7"]
    w.set("S7", False)
    run(ap, w, 29)  # nothing straight after the presenter finishes
    assert ap.current is None
    run(ap, w, 200)
    assert incidents(w) or any(ev == "autopilot_blip_started" for ev, _ in w.events)


def test_never_disables_a_manual_scenario():
    w = World()
    ap = make(w, blips_enabled=False)
    ap.trigger("S1", duration=30)
    w.set("S5", True)  # manual enable during an autopilot incident is allowed
    run(ap, w, 40)
    assert "S1" not in w.enabled and "S5" in w.enabled
    ap.disable()
    assert "S5" in w.enabled


def test_manual_takeover_of_the_running_scenario():
    w = World()
    ap = make(w, blips_enabled=False)
    ap.trigger("S2", duration=30)
    ap.release("S2", "manual_enable")  # presenter enabled S2 by hand: it is theirs now
    run(ap, w, 60)
    assert "S2" in w.enabled and ap.current is None
    assert ap.history[0]["end_reason"] == "manual_enable"


def test_clear_ends_incident_but_keeps_autopilot_enabled():
    w = World()
    ap = make(w)
    ap.trigger("S8", duration=300)
    ap.abort("scenarios_cleared")
    assert ap.enabled and ap.current is None and "S8" not in w.enabled
    assert ap.history[0]["end_reason"] == "scenarios_cleared"
    assert ap.status()["next_incident_at"] is not None


def test_disable_returns_owned_scenario_to_baseline():
    w = World()
    ap = make(w)
    ap.trigger("S6", duration=300)
    assert w.enabled == {"S6"}
    status = ap.disable()
    assert not status["enabled"] and status["current"] is None and w.enabled == set()
    assert status["next_incident_at"] is None
    run(ap, w, 2000)
    assert len(incidents(w)) == 1  # nothing new while disabled
    ap.enable()
    run(ap, w, 200)
    assert len(incidents(w)) == 2


def test_s4_end_calls_printer_fix():
    w = World()
    ap = make(w, blips_enabled=False)
    ap.trigger("S4", duration=10)
    run(ap, w, 11)
    assert w.fixes == 1 and "S4" not in w.enabled
    ap.trigger("S4", duration=100)
    ap.disable()
    assert w.fixes == 2
    ap.trigger("S1", duration=5)
    run(ap, w, 6)
    assert w.fixes == 2  # only S4 needs the printer fix


def test_trigger_preempts_a_blip_and_works_while_disabled():
    w = World()
    ap = make(w, blip_gap=(1, 1), gap=(10_000, 10_000))
    run(ap, w, 2)
    assert ap.current and ap.current["kind"] == "blip"
    blip_sid = ap.current["scenario"]
    entry = ap.trigger(duration=20)
    assert entry["kind"] == "incident" and w.enabled == {entry["scenario"]}
    assert ap.history[0]["end_reason"] == "preempted" and ap.history[0]["scenario"] == blip_sid
    ap.disable()
    entry = ap.trigger("S5", duration=5)
    run(ap, w, 6)
    assert ap.history[0]["id"] == entry["id"] and ap.history[0]["end_reason"] == "completed"
    assert w.enabled == set()


def test_history_keeps_last_20():
    w = World()
    ap = make(w)
    run(ap, w, 6 * 3600)
    status = ap.status()
    assert len(status["history"]) == 20
    assert status["history"][0]["id"] > status["history"][-1]["id"]
