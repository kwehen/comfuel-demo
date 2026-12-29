"""Create or update the ComFuel demo monitors (idempotent by name).

Usage: python monitors.py [--apply]     (without --apply: validate only)

Sparse metrics (only reported while something goes wrong) are wrapped in default_zero(), or the
monitor freezes in its last state when the metric stops reporting instead of resolving.
Every monitor is tagged demo:comfuel, env:demo, team:sales-engineering and either
audience:business (shows on the Plant Operations dashboard) or audience:technical.
No notification handles are set yet; each message says where one would go.
Windows and thresholds are chosen so autopilot incidents fire them and the short
background blips (20 to 40 s) do not.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ddapi import dd  # noqa: E402

SLO_ID = "76fef0565616537881e04d7a32cbd11b"
BIZ = "https://app.datadoghq.com/dashboard/q4y-ybi-fjn"
TECH = "https://app.datadoghq.com/dashboard/zhv-u93-tp5"
BASE_TAGS = ["demo:comfuel", "env:demo", "team:sales-engineering"]
NOTIFY = "Notify: none yet (add a Slack, Teams or PagerDuty handle here)."


def msg(alert, impact, action, recover, link):
    return (f"{{{{#is_alert}}}}{alert}\n\n**Business impact:** {impact}\n\n**What to do:** {action}\n{{{{/is_alert}}}}\n"
            f"{{{{#is_warning}}}}Early warning: {alert}\n{{{{/is_warning}}}}\n"
            f"{{{{#is_recovery}}}}{recover}{{{{/is_recovery}}}}\n\n"
            f"Dashboard: {link}\n\n{NOTIFY}")


def mon(name, mtype, query, message, audience, thresholds, priority, extra_tags=(), **opts):
    options = {"thresholds": thresholds, "notify_no_data": False, "require_full_window": False,
               "include_tags": True, "new_group_delay": 60, "renotify_interval": 0, "notify_audit": False}
    options.update(opts)
    if " by {" not in query and ".by(" not in query:
        options.pop("new_group_delay")      # only valid on multi-alert monitors
    if mtype == "slo alert":
        options = {"thresholds": thresholds, "notify_no_data": False}
    return {"name": name, "type": mtype, "query": query, "message": message,
            "tags": BASE_TAGS + [f"audience:{audience}"] + list(extra_tags),
            "priority": priority, "options": options}


MONITORS = [
    # ---------------------------------------------------------------- business
    mon("[ComFuel] Production line stopped: {{plant.name}} {{line.name}}", "metric alert",
        "max(last_1m):min:comfuel.line.state{env:demo} by {plant,line} < 1",
        msg("Line **{{line.name}}** at **{{plant.name}}** has been stopped for at least 1 minute.",
            "No tanks ship from this line while it is down. Estimated cost is $45,000 per line-hour "
            "(about $750 per minute). Low floor stock means OEM shipments slip next.",
            f"Open the Plant Operations dashboard filtered to this plant ({BIZ}?tpl_var_plant={{{{plant.name}}}}) "
            "and check *Why lines stop*. Engineering drills down on the Application Layer dashboard.",
            "Line {{line.name}} at {{plant.name}} is running again.", BIZ),
        "business", {"critical": 1}, 1),
    mon("[ComFuel] First-pass completion below target: {{plant.name}}", "metric alert",
        # completed / (completed + held): both are recorded when a tank finishes, so the ratio is not skewed by
        # started and completed counts arriving through different agents a few seconds apart.
        "sum(last_15m):100 * sum:comfuel.tank.completed{env:demo} by {plant}.as_count() / "
        "(sum:comfuel.tank.completed{env:demo} by {plant}.as_count() + "
        "default_zero(sum:comfuel.tank.hold{env:demo} by {plant}.as_count())) < 90",
        msg("Only **{{value}}%** of tanks at **{{plant.name}}** passed all five quality steps in the last 15 minutes "
            "(target 99%).",
            "Every held tank is revenue at risk (estimated $220 per tank) and may turn into a late shipment.",
            f"Check which quality step is failing on the Application Layer dashboard ({TECH}).",
            "Completion at {{plant.name}} is back above target.", BIZ),
        "business", {"critical": 90, "warning": 94}, 2, evaluation_delay=120),
    mon("[ComFuel] Line downtime is costing money: {{plant.name}}", "metric alert",
        "sum(last_30m):default_zero(sum:comfuel.line.downtime_seconds{env:demo} by {plant}.as_count()) > 300",
        msg("**{{plant.name}}** lost **{{value}} seconds** of line time in the last 30 minutes.",
            "At an estimated $45,000 per line-hour, every minute of downtime is about $750.",
            "Find the cause in *Why lines stop* and confirm a fix is in progress.",
            "Downtime at {{plant.name}} has stopped growing.", BIZ),
        "business", {"critical": 300, "warning": 60}, 2),
    mon("[ComFuel] Late shipments piling up", "metric alert",
        "sum(last_1h):default_zero(sum:comfuel.shipment.late{env:demo}.as_count()) >= 5",
        msg("**{{value}}** shipments went out late in the last hour (normal is 0 to 2).",
            "OEMs charge fines for late deliveries and track supplier performance for contract renewals.",
            f"Tell the account teams; see *Late shipments by customer (OEM)* on {BIZ} for which OEMs are affected.",
            "Late shipments are back to normal.", BIZ),
        "business", {"critical": 5, "warning": 3}, 2),
    mon("[ComFuel] Audit records not archived: {{plant.name}}", "metric alert",
        "max(last_10m):max:comfuel.retention.lag_records{env:demo} by {plant} > 40",
        msg("**{{value}}** quality records at **{{plant.name}}** are past due for archiving.",
            "OEMs require 10 years of records for every delivered part. Unarchived records are an audit finding "
            "waiting to happen, and audit findings can end contracts.",
            "Check the archive job for this plant (Application Layer dashboard, retention-job logs).",
            "Archiving at {{plant.name}} has caught up.", BIZ),
        "business", {"critical": 40, "warning": 20}, 2),
    # S4 jams at ribbon < 12% or queue >= 30, so ribbon never reaches a "missed swap" level; the print
    # queue backing up is the early warning (baseline queue stays at 3 or less).
    mon("[ComFuel] Label printer falling behind: {{printer_id.name}}", "metric alert",
        "min(last_1m):max:comfuel.printer.queue_depth{env:demo} by {printer_id,plant,line} > 15",
        msg("Printer **{{printer_id.name}}** has **{{value}}** labels waiting (normal is 3 or fewer).",
            "A printer that falls behind jams next, and without labels finished tanks cannot ship.",
            "Send the site lead to check ribbon and labels on this printer now, before it jams.",
            "Printer {{printer_id.name}} has caught up.", BIZ),
        "business", {"critical": 15, "warning": 8}, 2),
    mon("[ComFuel] Label printer jammed: {{printer_id.name}}", "metric alert",
        "sum(last_5m):default_zero(sum:comfuel.printer.jam.count{env:demo} by {printer_id,plant,line}.as_count()) > 0",
        msg("Printer **{{printer_id.name}}** jammed.",
            "The paired line stops until the printer is fixed.",
            "Site lead: clear the jam. Automation option: a Datadog Workflow can call the spooler restart endpoint.",
            "Printer {{printer_id.name}} has had no new jams for 5 minutes.", BIZ),
        "business", {"critical": 0}, 1),
    mon("[ComFuel] Tank completion SLO burning fast", "slo alert",
        f'burn_rate("{SLO_ID}").over("7d").long_window("1h").short_window("5m") > 14.4',
        msg("The tank completion SLO (99.5%) is burning its error budget at **{{value}}x** the sustainable rate.",
            "At this rate the weekly quality target is missed within hours.",
            "Treat as an incident: find the failing step on the Application Layer dashboard.",
            "The SLO burn rate is back to normal.", BIZ),
        "business", {"critical": 14.4, "warning": 6}, 1),

    # ---------------------------------------------------------------- technical
    mon("[ComFuel] {{service.name}} error rate high", "metric alert",
        "sum(last_10m):100 * default_zero(sum:trace.fastapi.request.errors{env:demo} by {service}.as_count()) / "
        "sum:trace.fastapi.request.hits{env:demo} by {service}.as_count() > 7",
        msg("**{{service.name}}** is failing **{{value}}%** of requests (fastapi.request, last 10 min; normal is under 3%).",
            "Failed requests hold tanks or reject them outright.",
            "Open the service page, check Error Tracking and the latest deployment. Pods may look healthy (S8).",
            "{{service.name}} error rate is back under threshold.", TECH),
        "technical", {"critical": 7, "warning": 4.5}, 2),
    mon("[ComFuel] image-store upload latency high", "query alert",
        "percentile(last_10m):p75:trace.fastapi.request{env:demo,service:image-store,resource_name:post_/uploads} > 5",
        msg("image-store p75 upload latency is **{{value}} s** (last 10 min).",
            "Slow uploads time out, so tanks are held at the image.upload step.",
            "Check the FTP/blob backend (MinIO) and image-store traces for slow s3.putobject spans.",
            "image-store latency is back to normal.", TECH),
        "technical", {"critical": 5, "warning": 2}, 2, extra_tags=["service:image-store"]),
    mon("[ComFuel] Postgres lock contention", "metric alert",
        # DBM activity samples (every ~15 s) of sessions waiting on a table lock: none at baseline,
        # 3 to 4 per 5 min under S2. blocked_connections was too spiky at this traffic level.
        "sum(last_5m):default_zero(sum:postgresql.activity.wait_event{kube_namespace:comfuel,wait_event:relation}) >= 3",
        msg("Postgres sessions keep waiting on a table lock (**{{value}}** lock-wait samples in 5 min; normal is 0).",
            "Correlation transactions wait or deadlock, so tanks are held at the correlation.txn step.",
            "Open Database Monitoring: Query Samples and the blocking-query view for the comfuel database.",
            "Lock contention has cleared.", TECH),
        "technical", {"critical": 3, "warning": 2}, 2, extra_tags=["service:comfuel-postgres"]),
    mon("[ComFuel] Postgres deadlocks", "metric alert",
        "sum(last_10m):default_zero(sum:postgresql.deadlocks.count{kube_namespace:comfuel}.as_count()) > 2",
        msg("Postgres detected **{{value}}** deadlocks in the last 10 minutes.",
            "Each deadlock aborts a correlation transaction and holds a tank.",
            "Check DBM for the competing writer and lock waits.",
            "No new deadlocks.", TECH),
        "technical", {"critical": 2}, 3, extra_tags=["service:comfuel-postgres"]),
    # 'basic' with 3 bounds and a 5 min / 80% window: the S5 ramp keeps up to 97% of a 5 min window above
    # the band, baseline noise 0% over 3 h. 'agile' and 2 bounds either chased the ramp or flagged noise.
    mon("[ComFuel] PLC cycle time anomaly: {{plant.name}} {{line.name}}", "query alert",
        "avg(last_1h):anomalies(avg:comfuel.plc.cycle_time_seconds{env:demo} by {plant,line}, 'basic', 3, "
        "direction='above', interval=20, alert_window='last_5m', count_default_zero='true') >= 0.8",
        msg("PLC cycle time on **{{plant.name}} {{line.name}}** is rising outside its normal band "
            "(anomaly detection).",
            "Slower cycles mean fewer tanks per shift, before anything visibly breaks.",
            "Check fault codes and e-stops on the Application Layer dashboard; schedule maintenance.",
            "Cycle time is back inside its normal band.", TECH),
        "technical", {"critical": 0.8, "critical_recovery": 0.2}, 3,
        threshold_windows={"trigger_window": "last_5m", "recovery_window": "last_5m"}),
    mon("[ComFuel] PLC cycle time drifting up: {{plant.name}} {{line.name}}", "query alert",
        "pct_change(avg(last_5m),last_30m):avg:comfuel.plc.cycle_time_seconds{env:demo} by {plant,line} > 15",
        msg("PLC cycle time on **{{plant.name}} {{line.name}}** is **{{value}}%** higher than 30 minutes ago.",
            "Each 10% of cycle-time drift costs about 10% of the line's output.",
            "Check fault codes and e-stops on the Application Layer dashboard; schedule maintenance.",
            "Cycle time is back to normal.", TECH),
        "technical", {"critical": 15, "warning": 8}, 3),
    mon("[ComFuel] Pod restarting: {{service.name}}", "query alert",
        "change(max(last_10m),last_10m):max:kubernetes.containers.restarts{kube_namespace:comfuel} by {service} > 0",
        msg("**{{service.name}}** restarted in the last 10 minutes (crash or OOMKilled).",
            "Restarts drop in-flight work; repeated OOMKills point to a memory leak (S7).",
            "Check container memory against its limit and the previous container's logs.",
            "{{service.name}} has stopped restarting.", TECH),
        "technical", {"critical": 0}, 3),
    # Camera app (vision-gateway). Symptom-first: per-line camera check time. S3 (2.4.1) doubles it on
    # toledo line-2 (about 330 ms to 650 ms); the highest 10 min average across all lines in 30 h of
    # baseline was 496 ms. The message is a root-cause walkthrough for the demo.
    mon("[ComFuel] Camera inspection slowing the line: {{plant.name}} {{line.name}}", "metric alert",
        "avg(last_10m):avg:comfuel.step.duration{env:demo,step:vision.checks} by {plant,line} > 580",
        "{{#is_alert}}Camera checks on **{{plant.name}} {{line.name}}** average **{{value}} ms** over 10 minutes "
        "(normal is about 330 ms).\n\n"
        "**Business impact:** every tank waits on the camera, so the line slows; if the camera also misreads "
        "serials, tanks are held at the barcode check and shipments slip.\n\n"
        "**Walk it to root cause:**\n"
        "1. Application Layer dashboard, *Tank completion workflow*: vision.checks is the slow step "
        "and holds at serial.barcode.match rise on this line only. " + TECH + "?tpl_var_plant={{plant.name}}"
        "&tpl_var_line={{line.name}}\n"
        "2. APM traces: `service:quality-orchestrator operation_name:tank.complete @plant:{{plant.name}} "
        "@line:{{line.name}}`. Open a slow or held tank: the vision.checks span calls vision-gateway, and the "
        "barcode span carries SerialBarcodeMismatch.\n"
        "3. On the vision-gateway span, check `version`: 2.4.1. In *Release comparison*, SerialBarcodeMismatch "
        "by version, plant and line points at 2.4.1 on this line, and the deployment marker (New APM Deployment "
        "Version) lines up with the start. Overall vision-gateway p95 barely moves because only one line is "
        "affected, which is why per-line signals matter.\n"
        "4. Logs from that trace: `service:vision-gateway camera_calibration_stale`, the new release ships "
        "a stale camera calibration for this line.\n"
        "5. Fix: if the span shows `vision.route: canary`, only this line was on the 2.4.1 canary: stop the "
        "canary (`make scenario ID=S3 ACTION=disable`, or let it end). If every line runs 2.4.1, roll back with "
        "`make release-good`. Either way this monitor recovers within about 10 minutes.\n"
        "{{/is_alert}}\n{{#is_warning}}Camera checks on {{plant.name}} {{line.name}} are slowing "
        "({{value}} ms).{{/is_warning}}\n{{#is_recovery}}Camera checks on {{plant.name}} {{line.name}} are back "
        "to normal.{{/is_recovery}}\n\nDashboard: " + TECH + "\n\n" + NOTIFY,
        "technical", {"critical": 580, "warning": 530}, 2, extra_tags=["service:vision-gateway"]),
    mon("[ComFuel] Barcode mismatches spiking: {{@plant.name}} {{@line.name}}", "log alert",
        'logs("env:demo service:vision-gateway @error.kind:SerialBarcodeMismatch").index("*")'
        '.rollup("count").by("@plant,@line").last("30m") >= 3',
        msg("**{{value}}** serial/barcode mismatches on **{{@plant.name}} {{@line.name}}** in 30 minutes.",
            "Mismatched tanks are held; a bad camera release or stale calibration is the usual cause.",
            "Compare vision-gateway versions on the Release comparison section (2.4.0 vs 2.4.1).",
            "Mismatches are back to normal.", TECH),
        "technical", {"critical": 3}, 2, extra_tags=["service:vision-gateway"]),
]


def main():
    apply = "--apply" in sys.argv
    s, existing = dd("GET", "/api/v1/monitor", params={"monitor_tags": "demo:comfuel", "page_size": 100})
    by_name = {m["name"]: m["id"] for m in existing} if s == 200 else {}
    ids = {}
    for m in MONITORS:
        s, r = dd("POST", "/api/v1/monitor/validate", m)
        if s != 200:
            print("INVALID", m["name"], s, r)
            continue
        if not apply:
            print("valid  ", m["name"])
            continue
        if m["name"] in by_name:
            s, r = dd("PUT", f"/api/v1/monitor/{by_name[m['name']]}", m)
        else:
            s, r = dd("POST", "/api/v1/monitor", m)
        print("ok" if s == 200 else f"FAILED {s} {r}", r.get("id") if s == 200 else "", m["name"])
        if s == 200:
            ids[m["name"]] = r["id"]
    if apply:
        json.dump(ids, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor-ids.json"), "w"),
                  indent=2)


if __name__ == "__main__":
    main()
