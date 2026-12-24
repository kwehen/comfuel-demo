"""Print ComFuel monitor states (and alerting groups) plus the autopilot's current incident.

Usage: python monitor_status.py [--all]   (default: only monitors not OK)
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ddapi import dd  # noqa: E402

CHAOS_URL = os.environ.get("CHAOS_URL", "http://10.0.4.91:8080")


def main():
    try:
        with urllib.request.urlopen(f"{CHAOS_URL}/autopilot", timeout=5) as r:
            ap = json.load(r)
        cur = ap.get("current")
        print("autopilot:", "on" if ap["enabled"] else "off", "| current:",
              f"{cur['kind']} {cur['scenario']} until {cur['ends_at']}" if cur else "none",
              "| next incident:", ap.get("next_incident_at"))
    except Exception as exc:  # noqa: BLE001
        print("autopilot: unreachable", exc)
    s, mons = dd("GET", "/api/v1/monitor", params={"monitor_tags": "demo:comfuel", "page_size": 100,
                                                    "group_states": "alert,warn"})
    if s != 200:
        sys.exit(f"monitor list failed: {s} {mons}")
    for m in sorted(mons, key=lambda m: m["name"]):
        state = m["overall_state"]
        if state == "OK" and "--all" not in sys.argv:
            continue
        groups = [f"{g}={v['status']}" for g, v in (m.get("state", {}).get("groups") or {}).items()
                  if v.get("status") in ("Alert", "Warn")]
        print(f"{state:<8} {m['name'].replace('[ComFuel] ', '')[:60]:<60} {', '.join(groups)[:110]}")


if __name__ == "__main__":
    main()
