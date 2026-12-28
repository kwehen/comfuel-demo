"""Submit one tank to quality-orchestrator and print the HTTP status and outcome (run inside the smoke network)."""
import json
import sys
import urllib.error
import urllib.request
import uuid

tank = {"tank_id": f"TK-{uuid.uuid4().hex[:12]}", "serial_number": "CF-TEST-1", "barcode_serial": "CF-TEST-1",
        "plant": "toledo", "line": "line-1", "oem": "oem-a", "part_number": "pn-a-1100", "shift": "shift-1"}
req = urllib.request.Request("http://quality-orchestrator:8080/tanks/complete", data=json.dumps(tank).encode(),
                             headers={"Content-Type": "application/json"}, method="POST")
try:
    with urllib.request.urlopen(req, timeout=90) as r:
        body = json.load(r)
        print(sys.argv[1] if len(sys.argv) > 1 else "", "HTTP", r.status, body.get("state"), body.get("failed_step"),
              body.get("reason"))
except urllib.error.HTTPError as e:
    print(sys.argv[1] if len(sys.argv) > 1 else "", "HTTP", e.code, e.read()[:200])
