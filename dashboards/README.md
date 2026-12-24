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
- No monitors and no Synthetics tests exist yet: the monitor summary is empty and the Synthetics area is a note.
- OOMKilled terminations show up only after one happens (S7).

## Threshold and layout choices

- Titles cover the dashboard window (default 4 hours), not "today", so widgets read correctly at 1 hour.
- "Lines stopped right now" and "Printers down right now" replace "N of 6" and "N of 12", so they stay correct when filtered by plant.
- Printer supply alert at 5% (the simulator swaps supplies at 5% on schedule; at 15% several healthy printers are always flagged). The technical charts show both lines.
- Late shipments: green 0, yellow 1 to 5, red 6+. Normal holds make about 3 late shipments per 4 hours.
- Records archived: green 99.5%+, yellow 98 to 99.5%, red below 98%.
- Downtime causes: the stacked chart uses business names; the top list shows raw cause values, with a mapping note.

## Recommended monitors (not created)

| Monitor | Query idea | Threshold | Tags |
|---|---|---|---|
| Line stopped | `min:comfuel.line.state{env:demo} by {plant,line}` | < 1 for 2 min | audience:business |
| Completion rate low | `completed / (started + 5xx)` over 10 min | warn < 99%, alert < 95% | audience:business |
| Downtime building | `sum(last_1h):comfuel.line.downtime_seconds{env:demo}.as_count()` | warn > 300, alert > 1800 | audience:business |
| Late shipments | `sum(last_4h):comfuel.shipment.late{env:demo} by {oem}.as_count()` | alert >= 6 | audience:business |
| Archive backlog | `max(last_15m):comfuel.retention.lag_records{env:demo} by {plant}.fill(null)` | > 0 for 3 runs | audience:business |
| Printer needs attention | ribbon or label stock < 5%, or `comfuel.printer.up` < 1, or jams > 0 | alert | audience:business |
| SLO burn rate | Tank completion success | 14.4x over 1h / 6x over 6h | audience:business |
| Service error rate | `trace.fastapi.request.errors / hits` by service | alert > 5% for 5 min | team:sales-engineering |
| vision-gateway latency | p95 `trace.fastapi.request{service:vision-gateway}` | 2x baseline, or a Watchdog / deployment monitor | team:sales-engineering |
| image-store latency | p95 `post_/uploads` | > 5 s for 5 min | team:sales-engineering |
| Postgres contention | `postgresql.activity.blocked_connections` > 0, `postgresql.deadlocks.count` > 0 | 5 min | team:sales-engineering |
| PLC drift | anomaly on `comfuel.plc.cycle_time_seconds` by plant,line | agile, 2 bounds | team:sales-engineering |
| reporting-service memory | working set > 85% of 256Mi, or OOMKilled | alert | team:sales-engineering |

Tag all of them `demo:comfuel` and `env:demo` so the business monitor summary picks up the business ones.

## Recommended Synthetics tests (not created)

- HTTP `GET /healthz` on each service, every 1 minute, from a Private Location in the cluster (ClusterIP names) or against 10.0.4.91 (ports 8080 to 8084).
- TCP test on image-store port 2121 ("FTP server is reachable"), every 1 minute.
- API test `GET /report/tank/{serial}` on reporting-service (8081), assert 200 and response time under 2 s.
