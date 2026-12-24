"""Run every widget query of the ComFuel dashboards and report which return data.

Usage: python validate_dashboards.py [plant=toledo] [hours=4]
Template variables not given are treated as * (removed from the query).
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ddapi import dd  # noqa: E402

ARGS = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
HOURS = float(ARGS.pop("hours", 4))
VARS = {"plant": "*", "line": "*", "oem": "*", "service": "*", "version": "*"}
VARS.update(ARGS)


def sub_metric(q):
    for k, v in VARS.items():
        q = q.replace(f"${k}.value", v)
        q = re.sub(r",\$" + k + r"\b", "" if v == "*" else f",{k}:{v}", q)
        q = re.sub(r"\{\$" + k + r",", "{" if v == "*" else "{" + f"{k}:{v},", q)
    return q


def sub_search(q):
    for k, v in VARS.items():
        q = q.replace(f"${k}.value", v)
        q = re.sub(r"\$" + k + r"\b", "" if v == "*" else f"{k}:{v}", q)
    return " ".join(q.split())


def run(queries, formulas):
    now = int(time.time() * 1000)
    qs = []
    for q in queries:
        q = json.loads(json.dumps(q))
        if q["data_source"] == "metrics":
            q["query"] = sub_metric(q["query"])
            q.pop("aggregator", None)
        else:
            q["search"]["query"] = sub_search(q["search"]["query"])
            q.pop("indexes", None)
        qs.append(q)
    body = {"data": {"type": "timeseries_request", "attributes": {
        "from": now - int(HOURS * 3600 * 1000), "to": now, "interval": 60000 * 5,
        "queries": qs, "formulas": [{"formula": f["formula"]} for f in formulas]}}}
    s, r = dd("POST", "/api/v2/query/timeseries", body)
    if s != 200:
        return f"HTTP {s}: {str(r)[:200]}", None
    attrs = r["data"]["attributes"]
    vals = [v for series in attrs.get("values", []) for v in series if v is not None]
    if attrs.get("errors"):
        return "ERR " + str(attrs["errors"])[:200], None
    return (f"{len(attrs.get('series', []))} series, {len(vals)} pts" if vals else "NO DATA"), \
        (round(sum(vals), 2) if vals else None)


def walk(ws, path=""):
    for w in ws:
        d = w["definition"]
        if d["type"] == "group":
            yield from walk(d["widgets"], d["title"])
        else:
            yield path, d


def main():
    ids = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard-ids.json")))
    print("vars:", {k: v for k, v in VARS.items() if v != "*"} or "all *", f"window {HOURS}h")
    bad = 0
    for key, did in ids.items():
        s, dash = dd("GET", f"/api/v1/dashboard/{did}")
        print(f"\n== {dash['title']}")
        for group, d in walk(dash["widgets"]):
            title = d.get("title", d["type"])
            if d["type"] in ("note", "manage_status", "slo", "servicemap"):
                print(f"  [skip {d['type']}] {title[:70]}")
                continue
            if d["type"] == "list_stream":
                rq = d["requests"][0]["query"]
                if rq["data_source"] == "logs_stream":
                    body = {"filter": {"from": f"now-{int(HOURS)}h", "to": "now",
                                       "query": sub_search(rq["query_string"])}, "page": {"limit": 5}}
                    s, r = dd("POST", "/api/v2/logs/events/search", body)
                    n = len(r.get("data", [])) if s == 200 else f"HTTP {s}"
                    status = f"{n} logs" if n else "NO DATA"
                else:
                    status = "not checkable via API (issue stream)"
                print(f"  {status:<28} {title[:80]}")
                bad += status == "NO DATA"
                continue
            for req in d.get("requests", []):
                status, total = run(req["queries"], req["formulas"])
                bad += status.startswith(("NO", "ERR", "HTTP"))
                print(f"  {status:<28} {title[:80]}  sum={total}")
    print("\nwidgets without data or with errors:", bad)


if __name__ == "__main__":
    main()
