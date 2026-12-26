"""Create or update the ComFuel printer spooler workflow (Datadog Workflow Automation).

Usage: python workflow.py [--apply] [--connection-id <id>] [--publish]

The HTTP steps run on the private action runner "comfuel-plant-runner" in the comfuel namespace,
through an HTTP connection bound to that runner. The public API cannot bind a connection to a
runner, so create the connection once in the UI and pass its id with --connection-id.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ddapi import dd  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
IDS = os.path.join(HERE, "workflow-ids.json")
NAME = "ComFuel: Restart label printer spooler"
BASE = "http://label-printer-sim.comfuel.svc.cluster.local:8080"
LABEL = "INTEGRATION_NONE"  # the UI names no-auth HTTP connections this way
# HTTP connection "comfuel-plant-printers" (no auth) bound to runner comfuel-plant-runner, created in the UI.
CONNECTION_ID = "a9709111-7634-41ee-819d-72af8bb2146c"

NOTE = (
    "### Label printer spooler restart\n"
    "Runs on the private action runner **comfuel-plant-runner** inside the plant network (Kubernetes "
    "namespace `comfuel`), so Datadog never needs inbound access to the shop floor.\n\n"
    "1. **Restart_spooler**: `POST /printers/{printer_id}/spooler-restart` on the label printer service.\n"
    "2. **Confirm_printer_status**: `GET /printers/{printer_id}` returns the printer state (expect `ready`).\n\n"
    "**Say plainly in the demo:** here it restarts a *simulated* spooler. In a real plant this step would "
    "open a ticket (ServiceNow, Jira), page the site lead, or run a scripted fix on the print server."
)


def spec(connection_id=None):
    s = {
        "annotations": [{
            "id": "6f1c2a52-6f0b-4c3e-9a51-3c2b1f0d7a11",
            "display": {"bounds": {"x": -480, "y": 0, "width": 420, "height": 300}},
            "markdownTextAnnotation": {"text": NOTE},
        }],
        "inputSchema": {"parameters": [{
            "name": "printer_id", "type": "STRING", "defaultValue": "toledo-line1-p2", "label": "Printer",
            "description": "Printer to restart, for example toledo-line1-p2 (the S4 printer).",
        }]},
        "outputSchema": {"parameters": [
            {"name": "printer_state", "type": "STRING", "value": "{{ Steps.Confirm_printer_status.body.state }}"},
        ]},
        "triggers": [
            {"dashboardTrigger": {}, "startStepNames": ["Restart_spooler"]},
            {"apiTrigger": {}, "startStepNames": ["Restart_spooler"]},
            {"monitorTrigger": {"rateLimit": {"count": 1, "interval": "600s"}}, "startStepNames": ["Restart_spooler"]},
        ],
        "steps": [
            {"name": "Restart_spooler", "actionId": "com.datadoghq.http.request", "connectionLabel": LABEL,
             "parameters": [
                 {"name": "verb", "value": "POST"},
                 {"name": "url", "value": BASE + "/printers/{{ Trigger.printer_id }}/spooler-restart"},
             ],
             "outboundEdges": [{"branchName": "main", "nextStepName": "Confirm_printer_status"}],
             "display": {"bounds": {"x": 0, "y": 180}}},
            {"name": "Confirm_printer_status", "actionId": "com.datadoghq.http.request", "connectionLabel": LABEL,
             "parameters": [
                 {"name": "verb", "value": "GET"},
                 {"name": "url", "value": BASE + "/printers/{{ Trigger.printer_id }}"},
             ],
             "display": {"bounds": {"x": 0, "y": 360}}},
        ],
    }
    if connection_id:
        s["connectionEnvs"] = [{"env": "default", "connections": [{"connectionId": connection_id, "label": LABEL}]}]
    else:  # steps without a connection until the runner-bound connection exists
        for step in s["steps"]:
            step.pop("connectionLabel")
    return s


def main():
    args = sys.argv[1:]
    conn = args[args.index("--connection-id") + 1] if "--connection-id" in args else CONNECTION_ID
    ids = json.load(open(IDS)) if os.path.exists(IDS) else {}
    body = {"data": {"type": "workflows", "attributes": {
        "name": NAME,
        "description": "Restarts the spooler on a ComFuel label printer through the plant's private action "
                       "runner, then confirms the printer is ready. Demo: simulated spooler. Real plant: a "
                       "ticket, a page, or a scripted fix. (demo:comfuel)",
        "tags": ["team:sales-engineering", "service:label-printer-sim"],
        "published": "--publish" in args,
        "spec": spec(conn),
    }}}
    if "--apply" not in args:
        print(json.dumps(body, indent=2))
        return
    if ids.get("workflow_id"):
        body["data"]["id"] = ids["workflow_id"]
        s, r = dd("PATCH", f"/api/v2/workflows/{ids['workflow_id']}", body)
    else:
        s, r = dd("POST", "/api/v2/workflows", body)
    if s not in (200, 201):
        sys.exit(f"FAILED {s} {r}")
    wid = r["data"]["id"]
    json.dump({"workflow_id": wid}, open(IDS, "w"), indent=2)
    print("ok", wid, "published" if r["data"]["attributes"].get("published") else "draft",
          f"https://app.datadoghq.com/workflow/{wid}")


if __name__ == "__main__":
    main()
