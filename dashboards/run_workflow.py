"""Run the printer spooler workflow through its API trigger and wait for the result.

Usage: python run_workflow.py [printer_id]     (default toledo-line1-p2)
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ddapi import dd  # noqa: E402

WID = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "workflow-ids.json")))["workflow_id"]
printer = sys.argv[1] if len(sys.argv) > 1 else "toledo-line1-p2"
s, r = dd("POST", f"/api/v2/workflows/{WID}/instances", {"meta": {"payload": {"printer_id": printer}}})
if s not in (200, 201):
    sys.exit(f"start failed: {s} {r}")
iid = r["data"]["id"]
print("instance", iid, f"https://app.datadoghq.com/workflow/{WID}/run/{iid}")
for _ in range(40):
    time.sleep(3)
    s, r = dd("GET", f"/api/v2/workflows/{WID}/instances/{iid}")
    if s != 200:
        print("poll", s, str(r)[:200])
        continue
    attrs = r["data"]["attributes"]
    inst = attrs.get("instance") or attrs
    status = (inst.get("instanceStatus") or {}).get("detailsKind")
    if status and status.upper() not in ("PENDING", "RUNNING", "IN_PROGRESS", "STARTED", "WAITING"):
        print("status:", status, "| outputs:", json.dumps(attrs.get("outputs")),
              "| seconds:", attrs.get("startTimestamp"), "->", attrs.get("endTimestamp"))
        break
else:
    print("still running:", json.dumps(r)[:1500])
