"""Build the two ComFuel dashboards (business + technical) as Datadog v1 JSON.

Usage:
  python build_dashboards.py            # write JSON files only
  python build_dashboards.py --apply    # also create/update them in Datadog (idempotent by title)

Verified metric names (Metrics Summary, Dec 2026) are used, not the spec's names:
  OpenMetrics arrive as comfuel.printer.* / comfuel.plc.* (counters with .count),
  DogStatsD counts are stored as type "rate" (queried with .as_count()),
  APM entry operation for every FastAPI service is fastapi.request.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- estimates
LINE_HOUR_COST = 45000   # estimated cost of one line-down hour (replace with customer number)
TANK_REVENUE = 220       # estimated revenue per tank (replace with customer number)
SLO_ID = os.environ.get("COMFUEL_SLO_ID", "76fef0565616537881e04d7a32cbd11b")
WORKFLOW_ID = "97fbe0e4-b017-458f-af06-305336f4300e"  # ComFuel: Restart label printer spooler (workflow.py)
DEPLOY_EVENTS = [{"q": "source:change_tracking service:vision-gateway"}]

GREEN, YELLOW, RED = "white_on_green", "white_on_yellow", "white_on_red"

# Display names for tag values (Datadog lowercases tag values; query tables relabel tag columns).
def _names(mapping):
    return [{"match": {"type": "is", "value": k}, "replace": {"type": "all", "with": v}} for k, v in mapping.items()]


OEM_IN = "oem IN (ford,gm,stellantis)"  # hides the pre-Dec 29 oem-a/b/c series while they age out
OEM_NAMES = _names({"ford": "Ford", "gm": "GM", "stellantis": "Stellantis"})
PLANT_NAMES = _names({"toledo": "Toledo", "fort-wayne": "Fort Wayne", "kalamazoo": "Kalamazoo"})
LINE_NAMES = _names({"line-1": "Line 1", "line-2": "Line 2"})

# ---------------------------------------------------------------- helpers
def cf(*rules):
    return [{"comparator": c, "value": v, "palette": p} for c, v, p in rules]


def mq(name, query, agg="sum"):
    return {"data_source": "metrics", "name": name, "query": query, "aggregator": agg}


def lq(name, search, group_by=None, ds="logs"):
    q = {"data_source": ds, "name": name, "search": {"query": search},
         "compute": {"aggregation": "count"}, "indexes": ["*"] if ds == "logs" else [],
         "group_by": []}
    for facet in group_by or []:
        q["group_by"].append({"facet": facet, "limit": 10, "sort": {"aggregation": "count", "order": "desc"}})
    return q


def fml(formula, alias=None, unit=None, conditional=None, limit=None):
    f = {"formula": formula}
    if alias:
        f["alias"] = alias
    if unit:
        f["number_format"] = {"unit": {"type": "canonical_unit", "unit_name": unit}}
    if conditional:
        f["conditional_formats"] = conditional
    if limit:
        f["limit"] = limit
    return f


def W(definition, w, h):
    return {"definition": definition, "_w": w, "_h": h}


def note(content, w=12, h=1, bg="white", size="14"):
    return W({"type": "note", "content": content, "background_color": bg, "font_size": size,
              "text_align": "left", "vertical_align": "center", "show_tick": False,
              "tick_pos": "50%", "tick_edge": "left", "has_padding": True}, w, h)


def qv(title, queries, formula, w=3, h=2, precision=0, bg=False, custom_unit=None):
    d = {"type": "query_value", "title": title, "title_size": "16", "title_align": "left",
         "requests": [{"response_format": "scalar", "queries": queries, "formulas": [formula]}],
         "autoscale": True, "precision": precision}
    if bg:
        d["timeseries_background"] = {"type": "bars", "yaxis": {"include_zero": True}}
    if custom_unit:
        d["custom_unit"] = custom_unit
    return W(d, w, h)


def ts(title, queries, formulas, w=6, h=3, display="line", events=False, markers=None, palette="dog_classic",
       legend="auto"):
    d = {"type": "timeseries", "title": title, "title_size": "16", "title_align": "left",
         "show_legend": True, "legend_layout": legend, "legend_columns": ["avg", "max", "value"],
         "requests": [{"response_format": "timeseries", "queries": queries, "formulas": formulas,
                       "display_type": display,
                       "style": {"palette": palette, "line_type": "solid", "line_width": "normal"}}]}
    if events:
        d["events"] = DEPLOY_EVENTS
    if markers:
        d["markers"] = markers
    return W(d, w, h)


def toplist(title, queries, formula, w=4, h=3, order="desc"):
    formula = dict(formula)
    formula["limit"] = {"count": 10, "order": order}
    return W({"type": "toplist", "title": title, "title_size": "16", "title_align": "left",
              "requests": [{"response_format": "scalar", "queries": queries, "formulas": [formula],
                            "sort": {"count": 10, "order_by": [{"type": "formula", "index": 0, "order": order}]}}],
              "style": {"display": {"type": "stacked", "legend": "automatic"}, "palette": "dog_classic"}}, w, h)


def table(title, queries, formulas, w=6, h=3, text_formats=None):
    req = {"response_format": "scalar", "queries": queries, "formulas": formulas,
           "sort": {"count": 50, "order_by": [{"type": "formula", "index": 0, "order": "desc"}]}}
    if text_formats:
        req["text_formats"] = text_formats
    return W({"type": "query_table", "title": title, "title_size": "16", "title_align": "left",
              "requests": [req], "has_search_bar": "never"}, w, h)


def group(title, color, widgets):
    return {"title": title, "color": color, "widgets": widgets}


def pack(groups):
    """Lay out widgets left to right in a 12-column grid inside each group."""
    out = []
    for g in groups:
        x = y = row_h = 0
        children = []
        for wd in g["widgets"]:
            w, h = wd["_w"], wd["_h"]
            if x + w > 12:
                x, y, row_h = 0, y + row_h, 0
            children.append({"definition": wd["definition"], "layout": {"x": x, "y": y, "width": w, "height": h}})
            x += w
            row_h = max(row_h, h)
        out.append({"definition": {"type": "group", "title": g["title"], "layout_type": "ordered",
                                   "background_color": g["color"], "show_title": True, "widgets": children},
                    "layout": {"x": 0, "y": 0, "width": 12, "height": y + row_h + 1}})
    y = 0
    for g in out:
        g["layout"]["y"] = y
        y += g["layout"]["height"]
    return out


def tvars(*names):
    return [{"name": n, "prefix": n, "available_values": [], "default": "*"} for n in names]


# ================================================================ business
B = "env:demo,$plant,$line,$oem"     # tank started/completed carry plant, line, oem
BPL = "env:demo,$plant,$line"         # line-level metrics (no oem)
BP = "env:demo,$plant"                # plant-level metrics
BPO = "env:demo,$plant,$oem"          # shipment.late carries plant and oem
REJ = f"sum:comfuel.loadgen.response{{{BP},status_class:5xx}}.as_count()"  # requests the system rejected (S8)


# First-pass completion = completed / (completed + held + rejected). completed and held are recorded when a tank
# finishes, so short windows are not skewed by started/completed counts arriving a few seconds apart (started-based
# math dipped to ~91% and rose above 100% with zero real holds). The hold metric has no oem tag, so with an OEM
# filter the held count is plant/line-wide.
def business():
    started = f"sum:comfuel.tank.started{{{B}}}.as_count()"
    completed = f"sum:comfuel.tank.completed{{{B}}}.as_count()"
    downtime = f"sum:comfuel.line.downtime_seconds{{{BPL}}}.as_count()"
    line_state = f"min:comfuel.line.state{{{BPL}}} by {{plant,line}}"
    audit_q = ("source:comfuel-audit @log_type:audit_evidence "
               "@plant:$plant.value @line:$line.value @oem:$oem.value")

    a = group("Right now: are we OK?", "vivid_green", [
        note("**How to read this page.** Every number covers the time window at the top right (default: "
             "past 4 hours). **Green** = on target, **Yellow** = watch, **Red** = act now; each title states "
             f"its goal. Dollar figures are **estimates** (${LINE_HOUR_COST:,} per line-down hour, "
             f"${TANK_REVENUE} revenue per tank); replace them with your own numbers.", w=12, h=1),
        qv("Tanks completed", [mq("a", completed)], fml("a", "Tanks completed"), bg=True),
        qv("First-pass completion · goal 99%+",
           [mq("a", completed), mq("b", f"sum:comfuel.tank.hold{{{BPL}}}.as_count()"), mq("c", REJ)],
           fml("100 * a / (a + default_zero(b) + default_zero(c))", "Completion rate", "percent",
               cf((">=", 99, GREEN), (">=", 95, YELLOW), ("<", 95, RED))), precision=1),
        qv("Lines stopped right now · goal 0",
           [mq("a", line_state, "last")],
           fml("count_not_null(a) - count_nonzero(a)", "Lines stopped",
               conditional=cf(("<=", 0, GREEN), ("<=", 1, YELLOW), (">", 1, RED))), custom_unit="lines"),
        qv("Line downtime (minutes) · watch 5+, act 30+",
           [mq("a", downtime)],
           fml("default_zero(a) / 60", "Downtime", "minute",
               cf(("<", 5, GREEN), ("<=", 30, YELLOW), (">", 30, RED))), precision=1),
        qv(f"Estimated downtime cost (${LINE_HOUR_COST // 1000}K per line-hour, estimate) · goal $0",
           [mq("a", downtime)],
           fml(f"default_zero(a) * {LINE_HOUR_COST} / 3600", "Estimated cost", "dollar",
               cf(("<=", 0, GREEN), (">", 0, RED)))),
        qv(f"Revenue at risk on held tanks (${TANK_REVENUE}/tank, estimate) · act above $11K",
           [mq("a", started), mq("b", completed)],
           fml(f"clamp_min(a - b, 0) * {TANK_REVENUE}", "Revenue at risk", "dollar",
               cf(("<=", 2200, GREEN), ("<=", 11000, YELLOW), (">", 11000, RED)))),
        qv("Late shipments · goal 0, act at 6+",
           [mq("a", f"sum:comfuel.shipment.late{{{BPO}}}.as_count()")],
           fml("default_zero(a)", "Late shipments",
               conditional=cf(("<", 1, GREEN), ("<", 6, YELLOW), (">=", 6, RED))),
           custom_unit="shipments"),
    ])

    b = group("Production by plant", "vivid_blue", [
        ts("Tanks completed by plant", [mq("a", f"sum:comfuel.tank.completed{{{B}}} by {{plant}}.as_count()")],
           [fml("a", "Tanks completed")], w=6, display="bars", events=True),
        toplist("First-pass completion by plant, worst first · goal 99%+",
                [mq("a", f"sum:comfuel.tank.completed{{{B}}} by {{plant}}.as_count()"),
                 mq("b", f"sum:comfuel.tank.hold{{{BPL}}} by {{plant}}.as_count()"),
                 mq("c", f"sum:comfuel.loadgen.response{{{BP},status_class:5xx}} by {{plant}}.as_count()")],
                fml("100 * a / (a + default_zero(b) + default_zero(c))", "Completion %", "percent",
                    cf((">=", 99, GREEN), (">=", 95, YELLOW), ("<", 95, RED))), w=3, order="asc"),
        table("Line status right now (1 = running, 0 = stopped)", [mq("a", line_state, "last")],
              [fml("a", "Running (1) / Stopped (0)", conditional=cf((">=", 1, GREEN), ("<", 1, RED)))], w=3,
              # text_formats relabel the tag columns (plant, line), not the values
              text_formats=[PLANT_NAMES, LINE_NAMES]),
    ])

    causes = [("image.upload", "Image storage"), ("correlation.txn", "Quality database"),
              ("serial.barcode.match", "Barcode check"), ("vision.checks", "Camera inspection"),
              ("log.write", "Quality records"), ("printer_jam", "Label printer")]
    cq = [mq(f"c{i}", f"sum:comfuel.line.downtime_seconds{{{BPL},cause:{c}}}.as_count()") for i, (c, _) in enumerate(causes)]
    c = group("Why lines stop", "vivid_orange", [
        toplist("Downtime minutes by cause",
                [mq("a", f"sum:comfuel.line.downtime_seconds{{{BPL}}} by {{cause}}.as_count()")],
                fml("a / 60", "Minutes", "minute"), w=4),
        ts("Downtime minutes over time, by cause", cq,
           [fml(f"c{i} / 60", alias) for i, (_, alias) in enumerate(causes)], w=5, display="bars", events=True),
        note("**What the causes mean.** image.upload = Image storage, correlation.txn = Quality database, "
             "serial.barcode.match = Barcode check, vision.checks = Camera inspection, log.write = Quality "
             "records, printer_jam = Label printer. Each cause maps to one system on the **ComFuel Application "
             "Layer** dashboard, where engineers find the failing component.", w=3, h=3, bg="yellow"),
    ])

    slo = ({"type": "slo", "title": "Tank completion success · goal 99.5%", "title_size": "16",
            "title_align": "left", "view_type": "detail", "slo_id": SLO_ID, "time_windows": ["7d", "30d"],
            "show_error_budget": True, "view_mode": "overall", "global_time_target": "0"}
           if SLO_ID else note("SLO not created yet", w=4, h=3))
    d = group("Customer and contract risk", "vivid_purple", [
        table("Customer impact by OEM",
              [mq("a", f"sum:comfuel.tank.started{{{B},{OEM_IN}}} by {{oem}}.as_count()"),
               mq("b", f"sum:comfuel.tank.completed{{{B},{OEM_IN}}} by {{oem}}.as_count()"),
               mq("c", f"sum:comfuel.shipment.late{{{BPO},{OEM_IN}}} by {{oem}}.as_count()")],
              [fml("clamp_min(a - b, 0)", "Tanks on hold",
                   conditional=cf(("<=", 0, GREEN), ("<=", 10, YELLOW), (">", 10, RED))),
               fml("default_zero(c)", "Late shipments",
                   conditional=cf(("<", 1, GREEN), ("<", 6, YELLOW), (">=", 6, RED))),
               fml(f"clamp_min(a - b, 0) * {TANK_REVENUE}", "Revenue at risk (est.)", "dollar")],
              w=8, text_formats=[OEM_NAMES]),
        W(slo, 4, 3) if SLO_ID else slo,
    ])

    e = group("Audit readiness (10-year record requirement)", "vivid_pink", [
        # Each CronJob run is a new pod (a new series), so gauges use .fill(null) to stop Datadog
        # interpolating between runs, and expected is summed per run with .rollup(sum).
        qv("Required records archived · goal 99.5%+, act below 98%",
           [mq("a", f"sum:comfuel.retention.records_archived{{{BP}}}.as_count()"),
            mq("b", f"sum:comfuel.retention.records_expected{{{BP}}}.fill(null).rollup(sum)")],
           fml("clamp_max(100 * a / b, 100)", "Archived", "percent",
               cf((">=", 99.5, GREEN), (">=", 98, YELLOW), ("<", 98, RED))), precision=1),
        toplist("Records not yet archived, by plant · goal 0",
                [mq("a", f"max:comfuel.retention.lag_records{{{BP}}} by {{plant}}.fill(null)", "last")],
                fml("a", "Records waiting", conditional=cf(("<=", 0, GREEN), (">", 0, RED))), w=3),
        qv("Oldest record still waiting to be archived (days) · goal under 1",
           [mq("a", f"max:comfuel.retention.oldest_record_age_days{{{BP}}}.fill(null)", "last")],
           fml("a", "Days", conditional=cf(("<", 1, GREEN), ("<", 7, YELLOW), (">=", 7, RED))), precision=2),
        qv("Audit evidence records logged", [lq("a", audit_q)], fml("a", "Records"), bg=True),
    ])

    f = group("Label printer readiness", "vivid_yellow", [
        qv("Printers down right now · goal 0",
           [mq("a", f"sum:comfuel.printer.up{{{BPL}}} by {{printer_id}}", "last")],
           fml("count_not_null(a) - count_nonzero(a)", "Printers down",
               conditional=cf(("<=", 0, GREEN), (">", 0, RED))), w=3, custom_unit="printers"),
        qv("Printers needing attention (labels backing up or supplies under 5%) · goal 0",
           [mq("a", f"max:comfuel.printer.queue_depth{{{BPL}}} by {{printer_id}}", "last"),
            mq("b", f"avg:comfuel.printer.ribbon_pct{{{BPL}}} by {{printer_id}}", "last"),
            mq("c", f"avg:comfuel.printer.label_stock_pct{{{BPL}}} by {{printer_id}}", "last")],
           fml("count_not_null(cutoff_min(a, 9)) + count_not_null(cutoff_max(b, 5)) + count_not_null(cutoff_max(c, 5))",
               "Printers", conditional=cf(("<=", 0, GREEN), (">", 0, RED))), w=3, custom_unit="printers"),
        qv("Label printer jams · goal 0",
           [mq("a", f"sum:comfuel.printer.jam.count{{{BPL}}}.as_count()")],
           fml("default_zero(a)", "Jams", conditional=cf(("<", 1, GREEN), (">=", 1, RED))), w=3,
           custom_unit="jams"),
        # Workflow Automation: restarts a printer spooler through the plant's private action runner.
        W({"type": "run_workflow", "title": "Fix it from here: restart a printer spooler",
           "title_size": "16", "title_align": "left", "workflow_id": WORKFLOW_ID,
           "inputs": [{"name": "printer_id", "value": "toledo-line1-p2"}]}, 3, 2),
    ])

    g = group("Alerts that matter to the business", "gray", [
        W({"type": "manage_status", "title": "Business alerts (monitors tagged audience:business)",
           "title_size": "16", "title_align": "left", "query": "tag:(demo:comfuel AND audience:business)",
           "summary_type": "monitors", "display_format": "countsAndList", "color_preference": "text",
           "hide_zero_counts": True, "show_status": True, "show_last_triggered": True, "show_priority": False,
           "sort": "status,asc", "count": 50, "start": 0}, 12, 3),
    ])

    return {
        "title": "ComFuel Plant Operations",
        "description": "Business view of the ComFuel fuel tank plants: production, downtime and its estimated "
                       "cost, customer risk, audit readiness and label printers. Dollar figures are estimates. "
                       "Engineers drill down on the ComFuel Application Layer dashboard. (demo:comfuel)",
        "layout_type": "ordered", "reflow_type": "fixed",
        "tags": ["team:sales-engineering"],
        "template_variables": [tv if tv["name"] != "oem" else {**tv, "available_values": ["ford", "gm", "stellantis"]}
                               for tv in tvars("plant", "line", "oem")],
        "widgets": pack([a, b, c, d, e, f, g]),
    }


# ================================================================ technical
TS = "env:demo,$service,$version"
TPL = "env:demo,$plant,$line"
K8S = "kube_namespace:comfuel,$service"


def technical():
    hits = f"sum:trace.fastapi.request.hits{{{TS}}} by {{service}}"
    errs = f"sum:trace.fastapi.request.errors{{{TS}}} by {{service}}"
    a = group("Service health (RED)", "vivid_blue", [
        table("Requests, errors and p95 latency by service (fastapi.request)",
              [mq("a", hits + ".as_rate()", "avg"), mq("b", errs + ".as_rate()", "avg"),
               mq("c", f"p95:trace.fastapi.request{{{TS}}} by {{service}}", "avg")],
              [fml("a", "req/s"),
               fml("100 * default_zero(b) / a", "error %", "percent",
                   cf(("<", 1, GREEN), ("<", 5, YELLOW), (">=", 5, RED))),
               fml("c", "p95 latency", "second")], w=6, h=4),
        ts("Error rate by service (%)",
           [mq("a", errs + ".as_count()"), mq("b", hits + ".as_count()")],
           [fml("100 * default_zero(a) / b", "error %")], w=6, h=4, events=True),
        W({"type": "servicemap", "title": "Service map (centered on quality-orchestrator)", "title_size": "16",
           "title_align": "left", "service": "quality-orchestrator", "filters": ["env:demo"]}, 12, 5),
    ])

    tank_all = "env:demo service:quality-orchestrator operation_name:tank.complete @plant:$plant.value @line:$line.value"
    b = group("Tank completion workflow", "vivid_green", [
        ts("Step duration avg / max by step, ms (comfuel.step.duration; percentiles not enabled)",
           [mq("a", f"avg:comfuel.step.duration{{{TPL}}} by {{step}}"),
            mq("b", f"max:comfuel.step.duration{{{TPL}}} by {{step}}")],
           [fml("a", "avg ms"), fml("b", "max ms")], w=6, events=True),
        toplist("Holds by step and reason",
                [mq("a", f"sum:comfuel.tank.hold{{{TPL}}} by {{step,reason}}.as_count()")],
                fml("a", "holds"), w=3),
        qv("tank.complete span error rate (indexed spans)",
           [lq("a", tank_all + " status:error", ds="spans"), lq("b", tank_all, ds="spans")],
           fml("100 * default_zero(a) / b", "error %", "percent",
               cf(("<", 0.5, GREEN), ("<", 5, YELLOW), (">=", 5, RED))), precision=2),
        ts("Holds over time by step and reason",
           [mq("a", f"sum:comfuel.tank.hold{{{TPL}}} by {{step,reason}}.as_count()")],
           [fml("a", "holds")], w=6, display="bars", events=True),
        W({"type": "list_stream", "title": "Error Tracking issues (env:demo)", "title_size": "16",
           "title_align": "left",
           "requests": [{"response_format": "event_list",
                         "query": {"data_source": "issue_stream", "query_string": "env:demo",
                                   "sort": {"column": "timestamp", "order": "desc"}},
                         "columns": [{"field": "details", "width": "auto"}]}]}, 6, 4),
        note("**From a held tank to its root cause.** 1) Find the tank in Logs: `@tank_id:<id>` or "
             "`@message:tank_hold @plant:toledo`. 2) Open the log and click the linked trace. 3) The "
             "`tank.complete` trace shows all five step spans; the red one carries `error.kind`, the message "
             "and the stack. 4) From the failing span, pivot to the downstream service, its DB queries (DBM) "
             "or its pod.", w=12, h=2, bg="blue"),
    ])

    c = group("Dependencies", "vivid_orange", [
        ts("image-store: upload p95 latency (s)",
           [mq("a", f"p95:trace.fastapi.request{{env:demo,service:image-store,resource_name:post_/uploads}}")],
           [fml("a", "upload p95", "second")], w=4, events=True),
        ts("image-store: ImageUploadTimeout holds",
           [mq("a", f"sum:comfuel.tank.hold{{{TPL},reason:imageuploadtimeout}} by {{plant}}.as_count()")],
           [fml("a", "timeouts")], w=4, display="bars"),
        ts("image-store: images uploaded and bytes",
           [mq("a", f"sum:comfuel.images.uploaded{{{TPL}}}.as_count()"),
            mq("b", f"sum:comfuel.images.upload_bytes{{{TPL}}}.as_count()")],
           [fml("a", "images"), fml("b", "bytes", "byte")], w=4),
        ts("correlation-db-api: Postgres query p95 (s)",
           [mq("a", "p95:trace.postgres.query{env:demo,service:correlation-db-api}"),
            mq("b", "p95:trace.fastapi.request{env:demo,service:correlation-db-api,resource_name:post_/correlations}")],
           [fml("a", "postgres.query p95", "second"), fml("b", "POST /correlations p95", "second")], w=4),
        ts("Postgres: lock waits, blocked sessions, deadlocks",
           [mq("a", "sum:postgresql.activity.waits{kube_namespace:comfuel}"),
            mq("b", "sum:postgresql.activity.blocked_connections{kube_namespace:comfuel}"),
            mq("c", "sum:postgresql.deadlocks.count{kube_namespace:comfuel}.as_count()")],
           [fml("a", "waiting sessions"), fml("b", "blocked sessions"), fml("c", "deadlocks")], w=4),
        ts("Postgres: connections and avg query time (DBM)",
           [mq("a", "sum:postgresql.connections{kube_namespace:comfuel}"),
            mq("b", "sum:postgresql.queries.time{kube_namespace:comfuel}"),
            mq("c", "sum:postgresql.queries.count{kube_namespace:comfuel}")],
           [fml("a", "connections"), fml("b / c / 1000000", "avg query ms")], w=4),
        ts("reporting-service: /report/daily vs /report/tank/{serial} p95 (s)",
           [mq("a", "p95:trace.fastapi.request{env:demo,service:reporting-service} by {resource_name}")],
           [fml("a", "p95", "second")], w=12, h=3),
    ])

    vg = "env:demo,service:vision-gateway,$version"
    d = group("Release comparison: vision-gateway 2.4.0 vs 2.4.1", "vivid_purple", [
        ts("vision-gateway error rate by version (%)",
           [mq("a", f"sum:trace.fastapi.request.errors{{{vg}}} by {{version}}.as_count()"),
            mq("b", f"sum:trace.fastapi.request.hits{{{vg}}} by {{version}}.as_count()")],
           [fml("100 * default_zero(a) / b", "error %")], w=4, events=True),
        ts("vision-gateway p95 latency by version and endpoint (s)",
           [mq("a", f"p95:trace.fastapi.request{{{vg}}} by {{version,resource_name}}")],
           [fml("a", "p95", "second")], w=4, events=True),
        toplist("SerialBarcodeMismatch by version, plant and line (logs)",
                [lq("a", "env:demo service:vision-gateway @error.kind:SerialBarcodeMismatch "
                         "@plant:$plant.value @line:$line.value",
                    ["version", "@plant", "@line"])],
                fml("a", "mismatches"), w=4),
    ])

    dev = "env:demo,$plant,$line"
    e = group("Shop floor devices (OpenMetrics)", "vivid_yellow", [
        ts("Printer ribbon % by printer (lines at 15% low, 5% swap)",
           [mq("a", f"avg:comfuel.printer.ribbon_pct{{{dev}}} by {{printer_id}}")], [fml("a", "ribbon %")],
           w=4, markers=[{"value": "y = 15", "display_type": "warning dashed", "label": "15% low"},
                     {"value": "y = 5", "display_type": "error dashed", "label": "5% scheduled swap"}]),
        ts("Printer label stock % by printer (lines at 15% low, 5% swap)",
           [mq("a", f"avg:comfuel.printer.label_stock_pct{{{dev}}} by {{printer_id}}")], [fml("a", "labels %")],
           w=4, markers=[{"value": "y = 15", "display_type": "warning dashed", "label": "15% low"},
                     {"value": "y = 5", "display_type": "error dashed", "label": "5% scheduled swap"}]),
        ts("Printer queue depth by printer",
           [mq("a", f"max:comfuel.printer.queue_depth{{{dev}}} by {{printer_id}}")], [fml("a", "queued labels")], w=4),
        ts("Printer jams by printer",
           [mq("a", f"sum:comfuel.printer.jam.count{{{dev}}} by {{printer_id}}.as_count()")], [fml("a", "jams")],
           w=4, display="bars"),
        ts("PLC cycle time by line, anomaly band",
           [mq("a", f"avg:comfuel.plc.cycle_time_seconds{{{dev}}} by {{plant,line}}")],
           [fml("anomalies(a, 'agile', 2)", "cycle time", "second")], w=4),
        ts("PLC fault codes and e-stops by line",
           [mq("a", f"max:comfuel.plc.fault_code{{{dev}}} by {{plant,line}}"),
            mq("b", f"sum:comfuel.plc.estop.count{{{dev}}} by {{plant,line}}.as_count()")],
           [fml("a", "fault code"), fml("b", "e-stops")], w=4),
        ts("PLC line speed by line (tanks/min)",
           [mq("a", f"avg:comfuel.plc.line_speed_tanks_per_min{{{dev}}} by {{plant,line}}")],
           [fml("a", "tanks/min")], w=12, h=3),
    ])

    f = group("Kubernetes and infrastructure (namespace comfuel)", "gray", [
        ts("Pod CPU by service (cores)",
           [mq("a", f"sum:kubernetes.cpu.usage.total{{{K8S}}} by {{service}}")], [fml("a / 1000000000", "cores")],
           w=4),
        ts("Pod memory working set by service",
           [mq("a", f"sum:kubernetes.memory.working_set{{{K8S}}} by {{service}}")], [fml("a", "memory", "byte")], w=4),
        ts("Container restarts and terminations (OOMKilled shows as reason:oomkilled)",
           [mq("a", f"max:kubernetes.containers.restarts{{{K8S}}} by {{service}}"),
            mq("b", f"sum:kubernetes.containers.last_state.terminated{{{K8S}}} by {{service,reason}}")],
           [fml("a", "restarts (cumulative)"), fml("b", "last terminated")], w=4),
        note("**Infra can look healthy while the app fails.** In scenario S8 quality-orchestrator returns HTTP "
             "500 for about 10% of tanks while its pods' CPU and memory stay flat and Kubernetes reports them "
             "Ready. Only the application signals above (error rate, holds, traces) catch it.", w=12, h=1,
             bg="yellow"),
    ])

    g = group("Logs and Synthetics", "vivid_pink", [
        W({"type": "list_stream", "title": "Error logs (env:demo status:error)", "title_size": "16",
           "title_align": "left",
           "requests": [{"response_format": "event_list",
                         "query": {"data_source": "logs_stream",
                                   "query_string": "env:demo status:error $service $version",
                                   "indexes": [], "storage": "hot",
                                   "sort": {"column": "timestamp", "order": "desc"}},
                         "columns": [{"field": "status_line", "width": "auto"},
                                     {"field": "timestamp", "width": "auto"},
                                     {"field": "service", "width": "auto"},
                                     {"field": "@plant", "width": "auto"},
                                     {"field": "@line", "width": "auto"},
                                     {"field": "@error.kind", "width": "auto"},
                                     {"field": "content", "width": "compact"}]}]}, 8, 5),
        ts("Log volume by service and status",
           [lq("a", "env:demo $service $version", ["service", "status"])], [fml("a", "logs")], w=4, h=5,
           display="bars"),
        note("**Synthetics placeholder.** No Synthetics tests exist yet for ComFuel. Recommended: HTTP "
             "tests on each service `/healthz` (via the in-cluster Private Location or 10.0.4.91), a TCP test "
             "on image-store port 2121 (\"FTP server\"), and an API test on reporting-service "
             "`/report/tank/{serial}`. Once created, replace this note with an uptime widget filtered on "
             "`demo:comfuel`.", w=12, h=2, bg="gray"),
    ])

    return {
        "title": "ComFuel Application Layer",
        "description": "Technical view for IT operations and engineers: service RED metrics, the five-step tank "
                       "workflow, dependencies (image store, Postgres DBM, reporting), release comparison, "
                       "shop-floor devices, Kubernetes, logs. Start here when a line goes down. (demo:comfuel)",
        "layout_type": "ordered", "reflow_type": "fixed",
        "tags": ["team:sales-engineering"],
        "template_variables": tvars("plant", "line", "service", "version"),
        "widgets": pack([a, b, c, d, e, f, g]),
    }


def main():
    sys.path.insert(0, HERE)
    dashes = {"business": business(), "technical": technical()}
    ids_path = os.path.join(HERE, "dashboard-ids.json")
    ids = json.load(open(ids_path)) if os.path.exists(ids_path) else {}
    for key, body in dashes.items():
        path = os.path.join(HERE, f"comfuel-{key}.json")
        if "--apply" in sys.argv:
            from ddapi import dd
            if ids.get(key):
                s, r = dd("PUT", f"/api/v1/dashboard/{ids[key]}", body)
            else:
                s, r = dd("POST", "/api/v1/dashboard", body)
            if s != 200:
                print(key, "FAILED", s, r)
                continue
            ids[key] = r["id"]
            print(key, "ok", r["id"], "https://app.datadoghq.com" + r["url"])
            json.dump(ids, open(ids_path, "w"), indent=2)
            # Save what Datadog stored (re-importable), minus server-only fields.
            for k in ("id", "url", "author_handle", "author_name", "created_at", "modified_at", "is_read_only",
                      "notify_list", "restricted_roles"):
                r.pop(k, None)
            body = r
        json.dump(body, open(path, "w"), indent=2)
        print("wrote", path)


if __name__ == "__main__":
    main()
