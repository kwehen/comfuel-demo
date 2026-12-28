"""ComFuel smoke check. Runs inside the compose network (see test/smoke.sh).

  smoke_check.py run          API, traces (APM test agent), DogStatsD, scenarios, OpenMetrics, TCP
  smoke_check.py logs STATE   log/trace correlation and audit lines (logs piped on stdin)
  smoke_check.py s3           vision-gateway 2.4.1 regression (after the image is swapped)

The S3 canary (chaos S3 on: toledo line-2 goes to vision-gateway-canary 2.4.1) is checked in run and logs.

Prints PASS/FAIL per assertion and exits non-zero on any failure.
"""
import json
import socket
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
from prometheus_client.openmetrics.parser import text_string_to_metric_families

TA, SD = "http://testagent:8126", "http://statsd:8080"
ORCH, CHAOS = "http://quality-orchestrator:8080", "http://chaos-controller:8080"
CORR, PRINTER = "http://correlation-db-api:8080", "http://label-printer-sim:8080"
VISION, REPORT = "http://vision-gateway:8080", "http://reporting-service:8080"
CANARY = "http://vision-gateway-canary:8080"
SERVICES = {"chaos-controller": CHAOS, "vision-gateway": VISION, "vision-gateway-canary": CANARY,
            "quality-orchestrator": ORCH,
            "image-store": "http://image-store:8080", "correlation-db-api": CORR, "label-printer-sim": PRINTER,
            "plc-sim": "http://plc-sim:8080", "reporting-service": REPORT, "load-generator": "http://load-generator:8080"}
STEPS = ("vision.checks", "serial.barcode.match", "image.upload", "log.write", "correlation.txn")
SPAN_TAGS = ("tank_id", "serial_number", "plant", "line", "oem", "part_number", "step", "result")
FAILURES = []


def check(name: str, ok: bool, detail="") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""), flush=True)
    if not ok:
        FAILURES.append(name)
    return ok


def wait_for(fn, timeout: float, interval: float = 1.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return None


def new_tank(plant="kalamazoo", line="line-1", mismatch=False) -> dict:
    serial = f"CF-SMK{line[-1]}-{uuid.uuid4().hex[:10].upper()}"
    return {"tank_id": f"TK-smoke-{uuid.uuid4().hex[:10]}", "serial_number": serial,
            "barcode_serial": serial + ("X" if mismatch else ""), "plant": plant, "line": line,
            "oem": "oem-b", "part_number": "PN-B-2040", "shift": "shift-2"}


def post_tank(tank: dict) -> httpx.Response:
    return httpx.post(f"{ORCH}/tanks/complete", json=tank, timeout=200)


def post_many(tanks: list, workers: int = 10) -> list:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(post_tank, tanks))


def chaos(action: str, sid: str = "") -> None:
    url = f"{CHAOS}/scenarios/clear" if action == "clear" else f"{CHAOS}/scenarios/{sid}/{action}"
    httpx.post(url, timeout=10).raise_for_status()
    time.sleep(5)  # services poll every 2 s in the smoke stack


# ---------------------------------------------------------------- traces
def all_spans() -> list:
    body = httpx.get(f"{TA}/test/session/traces", timeout=60).json()
    return [span for chunk in body for span in chunk]


def trace_for(tank_id: str):
    spans = all_spans()
    ids = {s["trace_id"] for s in spans if s.get("meta", {}).get("tank_id") == tank_id}
    if len(ids) != 1:
        return ids, []
    tid = ids.pop()
    return {tid}, [s for s in spans if s["trace_id"] == tid]


def trace_hex(spans: list) -> str:
    high = next((s["meta"]["_dd.p.tid"] for s in spans if "_dd.p.tid" in s.get("meta", {})), "0" * 16)
    return f"{high}{spans[0]['trace_id']:016x}"


def span_events(span: dict) -> list:
    if span.get("span_events"):
        return span["span_events"]
    raw = span.get("meta", {}).get("events")
    return json.loads(raw) if raw else []


def check_tank_trace(label: str, tank_id: str, failing_step: str = None, error_type: str = None) -> dict:
    ids, spans = wait_for(lambda: (lambda r: r if r[1] else None)(trace_for(tank_id)), 30, 2) or (set(), [])
    check(f"{label}: exactly one trace for the tank", len(spans) > 0, f"trace ids={len(ids) if not spans else 1}")
    names = [s["name"] for s in spans]
    check(f"{label}: tank.complete span present", names.count("tank.complete") == 1)
    for step in STEPS:
        step_spans = [s for s in spans if s["name"] == step and s["service"] == "quality-orchestrator"]
        if not check(f"{label}: step span {step} present once", len(step_spans) == 1):
            continue
        s = step_spans[0]
        missing = [t for t in SPAN_TAGS if t not in s.get("meta", {})]
        check(f"{label}: {step} has span tags {','.join(SPAN_TAGS)},duration_ms",
              not missing and "duration_ms" in s.get("metrics", {}), f"missing={missing}")
        if step == failing_step:
            m = s["meta"]
            check(f"{label}: failed step {step} carries error type/message/stack",
                  s["error"] == 1 and m.get("error.type", "").endswith(error_type) and m.get("error.message")
                  and "Traceback" in m.get("error.stack", ""), f"error.type={m.get('error.type')}")
    root = next((s for s in spans if s["name"] == "tank.complete"), {})
    check(f"{label}: tank.complete error flag", root.get("error") == (1 if failing_step else 0))
    services = sorted({s["service"] for s in spans})
    print(f"      services in trace: {services}")
    print(f"      span names: {sorted(set(names))}")
    return {"tank_id": tank_id, "trace_hex": trace_hex(spans) if spans else "",
            "span_ids": [str(s["span_id"]) for s in spans]}


# ---------------------------------------------------------------- statsd
def packets(since: float = 0) -> list:
    out = []
    for ts, line in httpx.get(f"{SD}/packets", params={"since": since}, timeout=30).json():
        head, *parts = line.split("|")
        name, _, value = head.partition(":")
        tags = next((p[1:].split(",") for p in parts if p.startswith("#")), [])
        out.append({"ts": ts, "name": name, "value": value, "type": parts[0] if parts else "",
                    "tags": dict(t.split(":", 1) if ":" in t else (t, "") for t in tags)})
    return out


REQUIRED_METRICS = {
    "comfuel.tank.started": ("c", {"plant", "line", "oem", "part_number"}),
    "comfuel.tank.completed": ("c", {"plant", "line", "oem", "part_number"}),
    "comfuel.tank.hold": ("c", {"plant", "line", "step", "reason"}),
    "comfuel.step.duration": ("d", {"plant", "line", "step"}),
    "comfuel.line.downtime_seconds": ("c", {"plant", "line", "cause"}),
    "comfuel.line.state": ("g", {"plant", "line"}),
    "comfuel.shipment.late": ("c", {"plant", "oem"}),
    "comfuel.images.uploaded": ("c", {"plant", "line"}),
    "comfuel.images.upload_bytes": ("c", {"plant", "line"}),
    "comfuel.retention.records_expected": ("g", {"plant"}),
    "comfuel.retention.records_archived": ("c", {"plant"}),
    "comfuel.retention.lag_records": ("g", {"plant"}),
    "comfuel.retention.oldest_record_age_days": ("g", {"plant"}),
}


def check_metrics() -> None:
    pk = packets()
    comfuel = [p for p in pk if p["name"].startswith("comfuel.")]
    for name, (mtype, keys) in REQUIRED_METRICS.items():
        mine = [p for p in comfuel if p["name"] == name]
        with_keys = [p for p in mine if keys <= set(p["tags"])]
        check(f"metric {name} ({mtype}) with tags {sorted(keys)} + env:demo",
              bool(with_keys) and all(p["type"] == mtype and p["tags"].get("env") == "demo" for p in mine),
              f"packets={len(mine)}")
    leaked = [p for p in comfuel if {"tank_id", "serial_number"} & set(p["tags"])
              or any(str(v).startswith(("TK-", "CF-")) for v in p["tags"].values())]
    check("no metric carries tank_id or serial_number", not leaked, f"{len(comfuel)} comfuel packets inspected")
    runtime = {p["name"] for p in pk if p["name"].startswith("runtime.python")}
    check("ddtrace runtime metrics arrive over DogStatsD", len(runtime) > 5, f"{len(runtime)} runtime.python.* names")


# ---------------------------------------------------------------- scenarios
def scenario_s1() -> None:
    chaos("enable", "S1")
    tanks = [new_tank("fort-wayne", "line-2") for _ in range(6)]
    res = [r.json() for r in post_many(tanks, 6)]
    reasons = [r["reason"] for r in res]
    check("S1: tanks held with ImageUploadTimeout", "ImageUploadTimeout" in reasons, f"reasons={reasons}")
    held = next((t for t, r in zip(tanks, res) if r["reason"] == "ImageUploadTimeout"), None)
    if held:
        up = wait_for(lambda: next((s for s in trace_for(held["tank_id"])[1] if s["name"] == "image.upload"
                                    and s["service"] == "quality-orchestrator"), None), 30, 2) or {}
        events = [e.get("name") for e in span_events(up)]
        check("S1: image.upload span has error ImageUploadTimeout and retry span events",
              up.get("meta", {}).get("error.type", "").endswith("ImageUploadTimeout") and "image.upload.retry" in events,
              f"events={events}")
    chaos("disable", "S1")


def scenario_s2() -> None:
    t0 = time.time()
    chaos("enable", "S2")
    res = [r.json() for r in post_many([new_tank("toledo", "line-1") for _ in range(16)], 8)]
    reasons = [r["reason"] for r in res]
    check("S2: correlation txn failures (CorrelationTxnFailed)", "CorrelationTxnFailed" in reasons,
          f"reasons={reasons}")
    chaos("disable", "S2")
    durs = sorted(float(p["value"]) for p in packets(t0) if p["name"] == "comfuel.step.duration"
                  and p["tags"].get("step") == "correlation.txn")
    base = sorted(float(p["value"]) for p in packets() if p["name"] == "comfuel.step.duration"
                  and p["tags"].get("step") == "correlation.txn" and p["ts"] < t0)
    p95 = lambda xs: xs[int(len(xs) * 0.95) - 1] if xs else 0  # noqa: E731
    check("S2: p95 correlation.txn latency rises", p95(durs) > 3 * p95(base),
          f"baseline p95={p95(base):.0f}ms S2 p95={p95(durs):.0f}ms")


def vision_trail(tank_ids: list) -> list:
    """(vision.route tag, vision-gateway span versions) per tank, from the APM test agent."""
    spans = all_spans()
    out = []
    for tid in tank_ids:
        trace = {s["trace_id"] for s in spans if s.get("meta", {}).get("tank_id") == tid}
        mine = [s for s in spans if s["trace_id"] in trace]
        routes = {s["meta"].get("vision.route") for s in mine if s["service"] == "quality-orchestrator"
                  and s["name"] in ("vision.checks", "serial.barcode.match")}
        versions = {s["meta"].get("version") for s in mine if s["service"] == "vision-gateway"}
        out.append((routes, versions))
    return out


def scenario_s3_canary(state: dict) -> None:
    """Chaos S3 on: toledo line-2 goes to the 2.4.1 canary, every other line stays on 2.4.0."""
    t0 = time.time()
    chaos("enable", "S3")
    canary = [new_tank("toledo", "line-2") for _ in range(12)]
    stable = [new_tank("kalamazoo", "line-2") for _ in range(12)] + [new_tank("toledo", "line-1") for _ in range(4)]
    post_many(canary + stable, 8)
    state["canary"] = [t["tank_id"] for t in canary]
    time.sleep(4)
    trail = wait_for(lambda: (lambda r: r if all(v for _, v in r) else None)(
        vision_trail([t["tank_id"] for t in canary + stable])), 30, 2) or []
    on_canary, on_stable = trail[:len(canary)], trail[len(canary):]
    check("S3 canary: toledo line-2 traces have vision.route=canary and vision-gateway version 2.4.1",
          bool(on_canary) and all(r == {"canary"} and v == {"2.4.1"} for r, v in on_canary), str(on_canary[:3]))
    check("S3 canary: other lines stay on vision.route=stable and 2.4.0",
          bool(on_stable) and all(r == {"stable"} and v == {"2.4.0"} for r, v in on_stable), str(on_stable[:3]))
    durs = {}
    for p in packets(t0):
        if p["name"] == "comfuel.step.duration" and p["tags"].get("step") == "vision.checks":
            durs.setdefault((p["tags"]["plant"], p["tags"]["line"]), []).append(float(p["value"]))
    mean = lambda xs: sum(xs) / len(xs) if xs else 0  # noqa: E731
    bad = mean(durs.get(("toledo", "line-2"), []))
    ok = mean([v for k, vs in durs.items() if k != ("toledo", "line-2") for v in vs])
    check("S3 canary: vision.checks step duration roughly doubles on toledo line-2 only", bad > 1.6 * ok > 0,
          f"toledo/line-2={bad:.0f}ms other lines={ok:.0f}ms")
    chaos("disable", "S3")
    back = [new_tank("toledo", "line-2") for _ in range(4)]
    post_many(back, 4)
    time.sleep(4)
    trail = wait_for(lambda: (lambda r: r if all(v for _, v in r) else None)(
        vision_trail([t["tank_id"] for t in back])), 30, 2) or []
    check("S3 canary: after S3 is disabled toledo line-2 is back on stable 2.4.0",
          bool(trail) and all(r == {"stable"} and v == {"2.4.0"} for r, v in trail), str(trail[:3]))


def scenario_s4() -> None:
    t0 = time.time()
    chaos("enable", "S4")
    first = httpx.get(f"{PRINTER}/printers/toledo-line1-p2").json()
    jammed = wait_for(lambda: (lambda p: p if p["state"] == "jam" else None)(
        httpx.get(f"{PRINTER}/printers/toledo-line1-p2").json()), 120)
    check("S4: printer toledo-line1-p2 drains and jams", bool(jammed),
          f"ribbon {first['ribbon_pct']} -> {jammed and jammed['ribbon_pct']}, queue -> {jammed and jammed['queue_depth']}")
    stopped = wait_for(lambda: any(r["plant"] == "toledo" and r["line"] == "line-1" and r["state"] == "stopped"
                                   for r in httpx.get(f"{CORR}/lines").json()), 30)
    check("S4: toledo line-1 marked stopped", bool(stopped))
    time.sleep(5)
    pk = packets(t0)
    check("S4: comfuel.line.state=0 for toledo line-1", any(
        p["name"] == "comfuel.line.state" and p["value"] == "0" and p["tags"].get("plant") == "toledo"
        and p["tags"].get("line") == "line-1" for p in pk))
    check("S4: downtime accrues with cause printer_jam", any(
        p["name"] == "comfuel.line.downtime_seconds" and p["tags"].get("cause") == "printer_jam" for p in pk))
    jam_spans = [s for s in all_spans() if s["name"] == "printer.jam"]
    check("S4: printer.jam span carries PrinterJam error",
          any(s["meta"].get("error.type", "").endswith("PrinterJam") for s in jam_spans), f"{len(jam_spans)} spans")
    chaos("disable", "S4")
    httpx.post(f"{CHAOS}/printers/toledo-line1-p2/fix", timeout=20).raise_for_status()
    running = wait_for(lambda: all(r["state"] == "running" for r in httpx.get(f"{CORR}/lines").json()
                                   if r["plant"] == "toledo" and r["line"] == "line-1"), 20)
    check("S4: fix through chaos-controller brings the line back", bool(running))


def scenario_s6() -> None:
    chaos("enable", "S6")
    t0 = time.time()
    time.sleep(50)  # three retention passes in the smoke stack
    pk = [p for p in packets(t0) if p["name"].startswith("comfuel.retention.")]
    fw_arch = [float(p["value"]) for p in pk if p["name"].endswith("records_archived") and p["tags"]["plant"] == "fort-wayne"]
    tol_arch = [float(p["value"]) for p in pk if p["name"].endswith("records_archived") and p["tags"]["plant"] == "toledo"]
    fw_lag = [float(p["value"]) for p in pk if p["name"].endswith("lag_records") and p["tags"]["plant"] == "fort-wayne"]
    check("S6: retention skips fort-wayne (archived 0) while toledo archives",
          fw_arch and not any(fw_arch) and any(tol_arch), f"fort-wayne={fw_arch} toledo={tol_arch}")
    check("S6: fort-wayne lag_records grows", len(fw_lag) >= 2 and fw_lag[-1] > fw_lag[0], f"lag={fw_lag}")
    chaos("disable", "S6")


def scenario_s8() -> None:
    chaos("enable", "S8")
    res = post_many([new_tank("kalamazoo", "line-2") for _ in range(60)], 20)
    errors = [r for r in res if r.status_code == 500]
    kinds = {r.json().get("error") for r in errors}
    check("S8: ~10% of orchestrator requests return 500 WorkflowStateCorrupted",
          0 < len(errors) <= 20 and kinds == {"WorkflowStateCorrupted"}, f"{len(errors)}/60 errors, kinds={kinds}")
    chaos("disable", "S8")


def scenario_clear() -> None:
    for sid in ("S1", "S2", "S4", "S8"):
        httpx.post(f"{CHAOS}/scenarios/{sid}/enable", timeout=10)
    chaos("clear")
    states = httpx.get(f"{CHAOS}/scenarios").json()["scenarios"]
    check("clear: every scenario disabled", not any(s["enabled"] for s in states))
    res = [r.json() for r in post_many([new_tank() for _ in range(10)], 5)]
    done = sum(r["state"] == "COMPLETE" for r in res)
    check("clear: tanks complete again at baseline", done >= 9, f"{done}/10 complete")
    printer = httpx.get(f"{PRINTER}/printers/toledo-line1-p2").json()
    check("clear: S4 printer not jammed", printer["state"] != "jam", printer["state"])
    lines_ok = wait_for(lambda: all(r["state"] == "running" for r in httpx.get(f"{CORR}/lines").json()), 90, 3)
    check("clear: all lines running", bool(lines_ok))


def scenario_autopilot() -> None:
    """Autopilot is off in the smoke stack; switch it on with tiny blip timings, then off again."""
    def status() -> dict:
        return httpx.get(f"{CHAOS}/autopilot", timeout=10).json()

    since = time.time()
    check("autopilot: off by configuration in the smoke stack", status()["enabled"] is False)
    httpx.post(f"{CHAOS}/autopilot/enable", timeout=10).raise_for_status()
    blip = wait_for(lambda: next((h for h in status()["history"] if h["kind"] == "blip"), None), 40, 0.5)
    check("autopilot: a blip starts and ends on its own",
          bool(blip) and blip["scenario"] in ("S1", "S2", "S8") and blip["end_reason"] == "completed",
          json.dumps(blip))
    s7 = httpx.post(f"{CHAOS}/autopilot/trigger", params={"scenario": "S7"}, timeout=10)
    check("autopilot: trigger rejects S7 (manual only)", s7.status_code == 400, s7.text[:200])
    resp = httpx.post(f"{CHAOS}/autopilot/trigger", params={"scenario": "S8", "duration_seconds": 6}, timeout=10)
    started = resp.status_code == 200 and resp.json()["kind"] == "incident"
    enabled = {s["id"] for s in httpx.get(f"{CHAOS}/scenarios").json()["scenarios"] if s["enabled"]}
    check("autopilot: trigger starts an S8 incident now", started and "S8" in enabled, resp.text[:200])
    inc_id = resp.json().get("id") if started else None
    ended = wait_for(lambda: next((h for h in status()["history"] if h["id"] == inc_id), None), 30, 0.5)
    check("autopilot: the incident ends on its own after its duration",
          bool(ended) and ended["end_reason"] == "completed" and 5 <= ended["actual_seconds"] <= 9, json.dumps(ended))
    events = [line for _, line in httpx.get(f"{SD}/packets", params={"since": since}, timeout=30).json()
              if line.startswith("_e{")]
    for phase in ("started", "ended"):
        mine = [e for e in events if f"ComFuel chaos: S8 {phase} (autopilot)" in e]
        check(f"autopilot: DogStatsD event 'S8 {phase}' with demo tags",
              bool(mine) and all(t in mine[0] for t in ("demo:comfuel", "source:comfuel-chaos", "scenario:s8",
                                                        "kind:incident")), f"{len(events)} events")
    check("autopilot: no DogStatsD events for blips", not any("blip" in e for e in events))
    spans = wait_for(lambda: [sp for sp in all_spans() if sp["name"] == "autopilot.incident"
                              and sp.get("meta", {}).get("end_reason") == "completed"], 20, 2) or []
    check("autopilot: autopilot.incident span covers the incident",
          any(sp["resource"] == "S8" and sp["duration"] >= 5e9 for sp in spans), f"{len(spans)} spans")
    s3 = httpx.post(f"{CHAOS}/autopilot/trigger", params={"scenario": "S3", "duration_seconds": 120}, timeout=10)
    enabled = {s["id"] for s in httpx.get(f"{CHAOS}/scenarios").json()["scenarios"] if s["enabled"]}
    check("autopilot: trigger accepts S3 (canary)", s3.status_code == 200 and s3.json()["scenario"] == "S3"
          and enabled == {"S3"}, s3.text[:200])
    off = httpx.post(f"{CHAOS}/autopilot/disable", timeout=10).json()
    states = httpx.get(f"{CHAOS}/scenarios").json()["scenarios"]
    check("autopilot: disable ends everything it owned",
          off["enabled"] is False and off["current"] is None and not any(s["enabled"] for s in states))


# ---------------------------------------------------------------- other surfaces
def check_openmetrics() -> None:
    expected = {
        "label-printer-sim": {"comfuel_printer_ribbon_pct", "comfuel_printer_label_stock_pct",
                              "comfuel_printer_queue_depth", "comfuel_printer_jam", "comfuel_printer_up"},
        "plc-sim": {"comfuel_plc_line_speed_tanks_per_min", "comfuel_plc_fault_code",
                    "comfuel_plc_cycle_time_seconds", "comfuel_plc_estop", "comfuel_plc_temperature_c"},
    }
    for svc, names in expected.items():
        text = httpx.get(f"http://{svc}:9100/metrics",
                         headers={"Accept": "application/openmetrics-text; version=1.0.0"}).text
        try:
            fams = {f.name: f for f in text_string_to_metric_families(text) if f.name.startswith("comfuel_")}
            ok = names <= set(fams)
            detail = f"families={sorted(fams)}"
        except ValueError as exc:
            ok, detail = False, f"parse error {exc}"
        check(f"{svc}: /metrics is valid OpenMetrics with spec metric names", ok, detail)
        if ok:
            labels = set().union(*(s.labels.keys() for f in fams.values() for s in f.samples))
            want = {"printer_id", "plant", "line"} if svc == "label-printer-sim" else {"plant", "line", "zone"}
            check(f"{svc}: metric labels {sorted(want)}", want <= labels, f"labels={sorted(labels)}")
            if svc == "label-printer-sim":
                check("label-printer-sim: comfuel_printer_jam exposed as counter (_total sample)",
                      fams["comfuel_printer_jam"].type == "counter"
                      and fams["comfuel_printer_jam"].samples[0].name == "comfuel_printer_jam_total")


def check_tcp() -> None:
    with socket.create_connection(("image-store", 2121), timeout=5) as sock:
        banner = sock.recv(128)
    check("image-store TCP 2121 returns an FTP banner", banner.startswith(b"220 "), banner.decode().strip())


def phase_run() -> None:
    for svc, url in SERVICES.items():
        ok = wait_for(lambda: httpx.get(f"{url}/readyz", timeout=5).status_code == 200, 180, 2)
        check(f"{svc} /healthz and /readyz", bool(ok) and httpx.get(f"{url}/healthz").status_code == 200)
    good = None
    for _ in range(5):
        tank = new_tank()
        if post_tank(tank).json()["state"] == "COMPLETE":
            good = tank
            break
    check("completed tank returns COMPLETE", good is not None)
    bad = new_tank(mismatch=True)
    body = post_tank(bad).json()
    check("failed tank returns HOLD at serial.barcode.match",
          body["state"] == "HOLD" and body["failed_step"] == "serial.barcode.match", json.dumps(body))
    time.sleep(4)
    state = {"complete": check_tank_trace("completed tank", good["tank_id"]),
             "failed": check_tank_trace("failed tank", bad["tank_id"], "serial.barcode.match", "SerialBarcodeMismatch")}
    st = httpx.get(f"{ORCH}/tanks/{good['tank_id']}").json()
    check("GET /tanks/{id} returns stored state via correlation-db-api", st.get("state") == "COMPLETE")
    rep = httpx.get(f"{REPORT}/report/tank/{good['serial_number']}", timeout=30)
    check("reporting-service rehydrates the tank with image links",
          rep.status_code == 200 and len(rep.json()["images"]) == 6)
    check("reporting-service /report/daily", httpx.get(f"{REPORT}/report/daily", timeout=60).status_code == 200)
    check_tcp()
    check_openmetrics()
    for fn in (scenario_s1, scenario_s2, scenario_s3_canary, scenario_s4, scenario_s6, scenario_s8, scenario_clear,
               scenario_autopilot):
        print(f"--- {fn.__name__}", flush=True)
        try:
            fn(state) if fn is scenario_s3_canary else fn()
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} ran without exceptions", False, repr(exc))
    check_metrics()
    print("STATE " + json.dumps(state))


# ---------------------------------------------------------------- logs phase
def phase_logs(state: dict) -> None:
    sections, current = {}, None
    for line in sys.stdin.read().splitlines():
        if line.startswith("### "):
            current = line[4:].strip()
            sections[current] = []
        elif line.strip() and current:
            sections[current].append(line)
    for svc, lines in sections.items():
        # The tracer's native layer prints this once per process when the agent does not report
        # a version (true for the APM test agent, not for a real Agent 7.x).
        known = [ln for ln in lines if ln.startswith("debugger::unsupported_agent")]
        bad = [ln for ln in lines if not ln.startswith("{") and ln not in known]
        parsed = [json.loads(ln) for ln in lines if ln.startswith("{")]
        check(f"{svc}: every log line is JSON", not bad, f"{len(lines)} lines, tracer notices={len(known)}, non-JSON sample={bad[:2]}")
        if parsed and svc != "audit-shipper":
            check(f"{svc}: logs carry timestamp/level/message/service",
                  all({"timestamp", "level", "message", "service"} <= set(p) for p in parsed))
    orch = [json.loads(ln) for ln in sections.get("quality-orchestrator", []) if ln.startswith("{")]
    for kind, msg in (("complete", "tank_completed"), ("failed", "tank_hold")):
        info = state[kind]
        logs = [p for p in orch if p.get("message") == msg and p.get("tank_id") == info["tank_id"]]
        check(f"{kind} tank: {msg} log present with business fields",
              len(logs) == 1 and all(k in logs[0] for k in ("serial_number", "plant", "line")))
        if logs:
            check(f"{kind} tank: log dd.trace_id/dd.span_id match the trace",
                  logs[0].get("dd.trace_id") == info["trace_hex"] and logs[0].get("dd.span_id") in info["span_ids"],
                  f"log={logs[0].get('dd.trace_id')} trace={info['trace_hex']}")
        if kind == "failed" and logs:
            check("failed tank: log has error.kind/message/stack",
                  logs[0].get("error.kind") == "SerialBarcodeMismatch" and "Traceback" in logs[0].get("error.stack", ""))
    vision = [json.loads(ln) for ln in sections.get("vision-gateway", []) if ln.startswith("{")]
    vlog = [p for p in vision if p.get("message") == "serial_barcode_mismatch"
            and p.get("tank_id") == state["failed"]["tank_id"]]
    check("vision-gateway mismatch log joins the same trace",
          bool(vlog) and vlog[0].get("dd.trace_id") == state["failed"]["trace_hex"])
    canary = [json.loads(ln) for ln in sections.get("vision-gateway-canary", []) if ln.startswith("{")]
    stale = [p for p in canary if p.get("message") == "camera_calibration_stale"]
    check("S3 canary: camera_calibration_stale logged by the canary (2.4.1, toledo line-2) for canary tanks",
          bool(stale) and all(p.get("app_version") == "2.4.1" and p.get("version") == "2.4.1"
                              and (p.get("plant"), p.get("line")) == ("toledo", "line-2") for p in stale)
          and set(state.get("canary", [])) <= {p.get("tank_id") for p in stale}, f"{len(stale)} lines")
    check("S3 canary: stable vision-gateway (2.4.0) logs no camera_calibration_stale",
          not any(p.get("message") == "camera_calibration_stale" for p in vision))
    audit = [json.loads(ln) for ln in sections.get("audit-shipper", []) if ln.startswith("{")]
    mine = [a for a in audit if a.get("tank_id") == state["complete"]["tank_id"]]
    needed = {"tank_id", "serial_number", "plant", "line", "oem", "part_number", "step_results", "image_uris",
              "checksum_sha256", "retention_until", "log_type", "ddsource"}
    check("audit-shipper sidecar streams the audit evidence line",
          len(mine) == 1 and needed <= set(mine[0]) and mine[0]["log_type"] == "audit_evidence"
          and mine[0]["ddsource"] == "comfuel-audit" and mine[0].get("dd.trace_id") == state["complete"]["trace_hex"],
          f"{len(audit)} audit lines total")


# ---------------------------------------------------------------- S3 phase
def phase_s3() -> None:
    wait_for(lambda: httpx.get(f"{VISION}/readyz").status_code == 200, 90)
    version = httpx.get(f"{VISION}/healthz").json()["version"]
    check("vision-gateway now reports 2.4.1", version == "2.4.1", version)

    def run(plant, line, n=300):
        mism, lat = 0, []
        for _ in range(n):
            t = new_tank(plant, line)
            mism += httpx.post(f"{VISION}/barcode/match", json=t, timeout=10).status_code == 409
        for _ in range(15):
            start = time.perf_counter()
            httpx.post(f"{VISION}/checks", json=new_tank(plant, line), timeout=10)
            lat.append(time.perf_counter() - start)
        return mism / n, sum(lat) / len(lat)

    bad_rate, bad_lat = run("toledo", "line-2")
    ok_rate, ok_lat = run("kalamazoo", "line-1")
    check("S3: mismatch rate rises only on toledo line-2", bad_rate > 0.03 and ok_rate < 0.02,
          f"toledo/line-2={bad_rate:.1%} kalamazoo/line-1={ok_rate:.1%}")
    check("S3: /checks latency roughly doubles on toledo line-2", bad_lat > 1.6 * ok_lat,
          f"{bad_lat * 1000:.0f}ms vs {ok_lat * 1000:.0f}ms")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "run":
        phase_run()
    elif mode == "logs":
        phase_logs(json.loads(sys.argv[2]))
    elif mode == "s3":
        phase_s3()
    print(f"RESULT {mode}: {'FAIL ' + str(len(FAILURES)) if FAILURES else 'PASS'}", flush=True)
    sys.exit(1 if FAILURES else 0)
