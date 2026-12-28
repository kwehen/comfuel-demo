# ComFuel dashboards

Two Datadog dashboards built from the live telemetry of this demo (US1 site).

| Dashboard | Audience | URL |
|---|---|---|
| ComFuel Plant Operations | plant managers, operations, finance, executives | https://app.datadoghq.com/dashboard/q4y-ybi-fjn |
| ComFuel Application Layer | IT operations, application owners, engineers | https://app.datadoghq.com/dashboard/zhv-u93-tp5 |

SLO: **ComFuel: Tank completion success** (metric SLO, 99.5% over 7 and 30 days, id `76fef0565616537881e04d7a32cbd11b`).

## Files

- `build_dashboards.py`: the source of both dashboards. `--apply` creates or updates them (by the ids in `dashboard-ids.json`) and saves what Datadog stored.
- `comfuel-business.json`, `comfuel-technical.json`: re-importable dashboard JSON (Dashboards > New > Import, or POST to `/api/v1/dashboard`).
- `validate_dashboards.py`: runs every widget query and reports which return data. Example: `python validate_dashboards.py plant=toledo hours=1`.
- `monitors.py`: creates or updates the monitors (see below).
- `monitor_status.py`: prints the autopilot's current incident and every ComFuel monitor that is not OK (`--all` for every monitor). Handy during a demo.
- `workflow.py`: creates or updates the Workflow Automation workflow (see below); `run_workflow.py [printer_id]` runs it through its API trigger and prints the result.
- `ddapi.py`: API helper. Reads `DD_API_KEY`, `DD_APP_KEY` (environment or `DD_ENV_FILE`) and `DD_SITE`; never prints them.

Dollar estimates are constants at the top of `build_dashboards.py` (`LINE_HOUR_COST = 45000`, `TANK_REVENUE = 220`). Change them for a customer and rerun with `--apply`.

## Verified names (differ from the original spec)

| Spec name | Name in Datadog |
|---|---|
| `comfuel_printer_ribbon_pct`, `_label_stock_pct`, `_queue_depth`, `_up` | `comfuel.printer.ribbon_pct`, `.label_stock_pct`, `.queue_depth`, `.up` |
| `comfuel_printer_jam_total` | `comfuel.printer.jam.count` |
| `comfuel_plc_line_speed_tanks_per_min`, `_fault_code`, `_cycle_time_seconds`, `_temperature_c` | `comfuel.plc.line_speed_tanks_per_min`, `.fault_code`, `.cycle_time_seconds`, `.temperature_c` (zone: weld, paint_cure, leak_test) |
| `comfuel_plc_estop_total` | `comfuel.plc.estop.count` |
| DogStatsD counts (`tank.*`, `shipment.late`, `images.*`, `line.downtime_seconds`, `retention.records_archived`) | stored as type `rate`; queried with `.as_count()` |
| `retention.records_expected`, `lag_records`, `oldest_record_age_days` | gauges |
| APM operation | `fastapi.request` on every HTTP service; `loadgen.tank` (load-generator), `retention.run` (retention-job) |

Extra metric used: `comfuel.loadgen.response` (tags plant, status_class), which counts every request the load generator sent.

## Gaps and how the dashboards handle them

- `comfuel.tank.hold` has no `oem` tag. "Tanks on hold by OEM" and "Revenue at risk" use `started - completed` (same tanks, has oem).
- S8 rejects requests before `tank.started` is counted, so completed/started would not move. The completion rate is `completed / (started + rejected requests)`, where rejected = `comfuel.loadgen.response{status_class:5xx}` (plant tag only).
- `tank.complete` is a child span, so it has no `trace.*` metrics. Its error rate uses indexed spans (retention keeps 100% here).
- `comfuel.step.duration` has no percentiles enabled, so the step chart shows avg and max. Enable percentiles on that metric in Metrics Summary to switch to p50/p95.
- `comfuel.retention.oldest_record_age_days` is the age of the oldest record **not yet archived**, not retention depth. There is no metric for "oldest record on file vs 3,650 days"; the widget is titled honestly.
- Every retention-job run is a new pod, so Datadog interpolated its sparse gauges across runs (sums doubled). Retention gauge queries use `.fill(null)`.
- One retention run (toledo, 13:50 UTC Dec 24) lost its `records_archived` count, probably a UDP packet lost at pod exit. The emitter should flush and wait briefly before exiting.
- `company:comfuel` exists on nothing. Metrics also carry `env:prod` from the cluster agent's host tag; every query filters `env:demo`.
- Dashboards accept only `team:` tags, so `demo:comfuel` is in the description instead.
- No Synthetics tests exist yet: the Synthetics area is a note.
- OOMKilled terminations show up only after one happens (S7).

## Threshold and layout choices

- Titles cover the dashboard window (default 4 hours), not "today", so widgets read correctly at 1 hour.
- "Lines stopped right now" and "Printers down right now" replace "N of 6" and "N of 12", so they stay correct when filtered by plant.
- Printers needing attention counts printers whose print queue is backing up (9+ labels; baseline max 3) or whose ribbon or labels fell under 5% (the simulator swaps supplies at 5%; at 15% several healthy printers are always flagged). In S4 the printer jams at 12% ribbon or a queue of 30, so the queue is the early signal. The technical charts show 15% and 5% lines.
- Late shipments: green 0, yellow 1 to 5, red 6+. Normal holds make about 3 late shipments per 4 hours.
- Records archived: green 99.5%+, yellow 98 to 99.5%, red below 98%.
- Downtime causes: the stacked chart uses business names; the top list shows raw cause values, with a mapping note.

## Monitors (created)

`monitors.py` creates or updates 17 monitors (idempotent by name; `--apply` to write, without it only validates). All are tagged `demo:comfuel`, `env:demo`, `team:sales-engineering` and `audience:business` or `audience:technical`. They have no notification handles yet; each message has a "Notify:" line where a Slack, Teams or PagerDuty handle goes. Thresholds were checked against 20 hours of baseline data (none would have fired) and sit above it, so autopilot incidents fire them and its 20 to 40 second blips do not.

| Monitor | Audience | Query (short) | Thresholds | Fires on |
|---|---|---|---|---|
| Production line stopped | business | `max(last_1m)` of `min:comfuel.line.state` by plant,line | < 1 | S1, S2, S4 |
| First-pass completion below target | business | completed / started by plant, 15 min | warn < 94%, crit < 90% (baseline low 95.6%) | S1, S2 |
| Line downtime is costing money | business | downtime seconds by plant, 30 min | warn > 60 s, crit > 300 s | S1, S2, S4 |
| Late shipments piling up | business | late shipments, 1 h, all OEMs | warn >= 3, crit >= 5 (baseline max 2) | S1, S2 |
| Audit records not archived | business | `max:retention.lag_records` by plant, 10 min | warn > 20, crit > 40 | S6 |
| Label printer falling behind | business | print queue above threshold for 1 min, by printer | warn > 8, crit > 15 (baseline max 3) | S4 |
| Label printer jammed | business | jam count by printer, 5 min | > 0 | S4 |
| Tank completion SLO burning fast | business | SLO burn rate, 1 h and 5 min windows | warn 6x, crit 14.4x | S1, S2 |
| Service error rate high | technical | fastapi.request errors / hits by service, 10 min | warn > 4.5%, crit > 7% (baseline max 3.3%) | S8, S1 |
| image-store upload latency high | technical | p75 `post_/uploads`, 10 min | warn > 2 s, crit > 5 s | S1 |
| Postgres lock contention | technical | DBM samples with `wait_event:relation` (table lock waits), 5 min | warn >= 2, crit >= 3 (baseline 0) | S2 |
| Postgres deadlocks | technical | deadlocks, 10 min | > 2 | S2 |
| PLC cycle time anomaly | technical | `anomalies(..., 'basic', 3)` by plant,line, 80% of last 5 min above band | above band | S5 |
| PLC cycle time drifting up | technical | `pct_change` of 5 min avg vs 30 min ago, by plant,line | warn > 8%, crit > 15% | S5 |
| Pod restarting | technical | change in container restarts by service, 10 min | > 0 | S7 (manual) |
| Camera inspection slowing the line | technical | `avg(last_10m)` of `avg:comfuel.step.duration{step:vision.checks}` by plant,line | warn > 530 ms, crit > 580 ms (normal about 330 ms, baseline 10 min max 496 ms) | S3 (autopilot canary or manual) |
| Barcode mismatches spiking | technical | log count `@error.kind:SerialBarcodeMismatch` by plant,line, 30 min | >= 3 | S3 (autopilot canary or manual) |

The business ones show on the Plant Operations dashboard (monitor summary filtered on `audience:business`).

Sparse metrics (late shipments, downtime, jams, deadlocks, lock waits, error counts) are wrapped in `default_zero()`. Without it a monitor freezes in its last state when the metric stops reporting after an incident, instead of resolving.

### Verified live (Dec 24, triggered through `/autopilot/trigger`)

| Scenario | Monitors that fired |
|---|---|
| S5 PLC drift (scheduled by autopilot) | PLC cycle time anomaly, PLC cycle time drifting up (every line) |
| S1 image storage | First-pass completion (all plants), Late shipments, SLO burn (warn), image-store latency, error rate (orchestrator, image-store), Line downtime (warn) |
| S4 label printer | Label printer jammed (toledo-line1-p2), Production line stopped (toledo line-1), Line downtime |
| S2 database | Postgres lock contention, Postgres deadlocks, Production line stopped (kalamazoo line-2), SLO burn (alert), completion, downtime, error rate |
| S8 app broken | error rate on quality-orchestrator only (pods stayed healthy) |
| S6 retention gap | Audit records not archived (fort-wayne: warn after 2 skipped runs, alert after 3) |
| S2 blip (27 s) | nothing (as intended) |
| S3 bad release (Dec 26, `vision-gateway 2.4.1` commit) | Camera inspection slowing the line (toledo line-2 only, about 10 min after rollout), completion warn at toledo |

### Demo: camera app alert to root cause (S3)

The alert can come from two places, and the trail below is the same for both:

- Autopilot (chaos-controller 1.2.0): an S3 incident routes toledo line-2 to the `vision-gateway-canary` Deployment (2.4.1) for 15 to 20 minutes. Nothing is committed and the stable Deployment stays on 2.4.0. The `ComFuel chaos: S3 started (autopilot)` event marks the start.
- Manual full rollout: `make release-bad` rolls the whole vision-gateway Deployment to 2.4.1 (a commit, so Flux and Deployment Tracking show a rollout).

1. Before the demo (about 12 minutes ahead): `make demo-clean`, then either `make release-bad` (Flux rolls vision-gateway to 2.4.1 within a minute) or `make autopilot-trigger ID=S3` (canary on toledo line-2 right away; autopilot itself stays off after `demo-clean`). If autopilot is on during the day, it may already have started S3 on its own.
2. Show the alert: **[ComFuel] Camera inspection slowing the line: toledo line-2**. Its message is the walkthrough.
3. Application Layer dashboard filtered to toledo / line-2: vision.checks is the slow step; holds at serial.barcode.match appear on this line only.
4. Traces: `service:quality-orchestrator operation_name:tank.complete @plant:toledo @line:line-2`. A held tank's barcode span carries SerialBarcodeMismatch; its vision-gateway spans are tagged `version:2.4.1`. During the canary the orchestrator step spans also carry `vision.route:canary` (other lines show `vision.route:stable` and vision-gateway `version:2.4.0`).
5. Release comparison: SerialBarcodeMismatch by version, plant and line points at 2.4.1 on toledo line-2. The deployment marker ("New APM Deployment Version: 2.4.1") lines up with the start. During the canary both versions run at once, which is exactly what this section shows: 2.4.0 and 2.4.1 side by side, with only 2.4.1 regressing. Overall vision-gateway p95 barely moves because only one line of six is affected: a good point about per-line signals.
6. Logs from the trace: `camera_calibration_stale`, only from 2.4.1 on toledo line-2. Root cause: the release ships a stale camera calibration.
7. Fix live: `make release-good` (rolls back and disables S3), or for the canary `make scenario ID=S3 ACTION=disable` (toledo line-2 returns to 2.4.0 within 5 s; autopilot lets go of S3). Autopilot also ends its own canary when the incident's time is up. The monitor recovers within about 10 minutes. Then `make autopilot-on` if it was off.

"Label printer falling behind" was added after the S4 run (the original ribbon-based monitor could not fire because S4 jams at 12% ribbon); its threshold sits between the baseline max (3) and the S4 values (24, then 38).

## Recommended Synthetics tests (not created)

- HTTP `GET /healthz` on each service, every 1 minute, from a Private Location in the cluster (ClusterIP names) or against 10.0.4.91 (ports 8080 to 8084).
- TCP test on image-store port 2121 ("FTP server is reachable"), every 1 minute.
- API test `GET /report/tank/{serial}` on reporting-service (8081), assert 200 and response time under 2 s.


## Workflow Automation: restart a printer spooler

**Workflow:** [ComFuel: Restart label printer spooler](https://app.datadoghq.com/workflow/97fbe0e4-b017-458f-af06-305336f4300e) (published, owner Kwesi). Input `printer_id` (default `toledo-line1-p2`). Triggers: dashboard (the **Fix it from here** widget in *Label printer readiness* on Plant Operations), API, and monitor (not attached to any monitor yet).

Steps, both through the private action runner:
1. `Restart_spooler`: `POST http://label-printer-sim.comfuel.svc.cluster.local:8080/printers/{printer_id}/spooler-restart`
2. `Confirm_printer_status`: `GET .../printers/{printer_id}`; the workflow output `printer_state` should read `ready` or `printing`.

**How it reaches the plant:** a standalone Datadog Private Action Runner, `comfuel-plant-runner`, runs in namespace `comfuel` (`k8s/overlays/homelab/private-action-runner.yaml`). It only pulls work from Datadog (no inbound port) and may only run `com.datadoghq.http.request`. Its identity (URN and private key) is in Vault `kube/comfuel-par` and reaches the pod through an ExternalSecret. The HTTP connection `comfuel-plant-printers` (no auth, base URL above) is bound to that runner; it was created in the UI because the public API cannot bind a connection to a runner.

**What a restart does in the simulator** (label-printer-sim 1.0.1): clears the jam and the queue, puts the ribbon back to at least 60%, brings the paired line back up, and clears the S4 fault for the rest of that S4 run so the printer stays fixed. The fault returns the next time S4 starts.

**Verified Dec 26:** S4 jammed toledo-line1-p2 at 01:53:44 and stopped toledo line-1; *Label printer jammed*, *Label printer falling behind* and *Production line stopped* fired. The workflow ran at 01:55:58 (2 s, output `printing`), the line was back up at 01:55:59, the printer stayed up for the rest of the S4 run, and all three monitors recovered.

### Demo script

1. Start the printer failure: `make autopilot-trigger ID=S4` (or wait for autopilot). It jams about 70 s later.
2. Plant Operations: *Printers down right now* turns red, *Lines stopped right now* shows 1, and the jam and line-stopped alerts appear in *Alerts that matter to the business*.
3. Click **Run Workflow** on *Fix it from here: restart a printer spooler* (printer `toledo-line1-p2`). Open the run to show both steps succeed and the output state.
4. Back on the dashboard: printers down and lines stopped return to 0 within about a minute, and the alerts recover.
5. Say it plainly: *in this demo the workflow restarts a simulated spooler. In your plants the same step would open a ticket, page the site lead, or run a scripted fix on the print server, through a runner that sits inside your network.*
6. Optional: attach the workflow to the *Label printer jammed* monitor (Configure notifications > Add Workflow) to show the same fix running automatically.
