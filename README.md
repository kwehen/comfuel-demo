# ComFuel demo

Small simulated services for a fictional fuel tank manufacturer, ComFuel. They
exist to produce realistic telemetry (traces, logs, metrics, errors, events) for
a Datadog demo: dashboards, monitors, SLOs, Error Tracking, Database
Monitoring, Synthetics, Deployment Tracking and log archiving. There are no
front ends.

The original build spec is kept outside this repo. Where this repo differs from
it, see [Deviations from the spec](#deviations-from-the-spec).

## Contents

- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Deploying to the homelab (Talos + Flux)](#deploying-to-the-homelab-talos--flux)
- [Deploying to k3s](#deploying-to-k3s)
- [Make targets](#make-targets)
- [Scenario cheat sheet](#scenario-cheat-sheet)
- [Autopilot (built-in intermittent failures)](#autopilot-built-in-intermittent-failures)
- [Telemetry reference](#telemetry-reference)
- [Datadog features by service](#datadog-features-by-service)
- [Postgres Database Monitoring](#postgres-database-monitoring)
- [Synthetics](#synthetics)
- [Audit logs, archives and history seeding](#audit-logs-archives-and-history-seeding)
- [Resource sizing](#resource-sizing)
- [Local smoke test](#local-smoke-test)
- [k3s notes](#k3s-notes)
- [Troubleshooting](#troubleshooting)
- [Deviations from the spec](#deviations-from-the-spec)

## Architecture

```mermaid
flowchart LR
  LG[load-generator x3<br/>one per plant] -->|POST /tanks/complete| QO[quality-orchestrator x2]
  QO -->|1 vision.checks<br/>2 serial.barcode.match| VG[vision-gateway<br/>2.4.0 / 2.4.1]
  QO -.->|S3 on: toledo line-2 only| VGC[vision-gateway-canary<br/>2.4.1]
  QO -->|3 image.upload| IS[image-store<br/>HTTP + TCP 2121]
  IS -->|S3 API| MINIO[(MinIO)]
  QO -->|4 log.write| AUD[audit file] --> SHIP[audit-shipper sidecar<br/>source:comfuel-audit]
  QO -->|5 correlation.txn<br/>tank outcome| CDB[correlation-db-api]
  CDB --> PG[(Postgres 17<br/>DBM)]
  LPS[label-printer-sim] -->|jam: line down| QO
  PLC[plc-sim] -->|reads line state| CDB
  RS[reporting-service] --> CDB
  LG --> RS
  RJ[retention-job CronJob] --> PG
  RJ --> MINIO
  CC[chaos-controller] -.->|GET /scenarios every 5 s| QO & IS & CDB & LPS & PLC & RS
  AGENT[Datadog Agent] -.->|OpenMetrics :9100| LPS & PLC
  AGENT -.->|postgres check + DBM| PG
```

A tank completes only when all five steps succeed. quality-orchestrator owns
the `tank.complete` span with one child span per step. Every step runs even
after an earlier one fails, so a held tank still has full evidence and its trace
always contains all five step spans. Any failure puts the tank on HOLD.

Line state lives in correlation-db-api (one replica) because the orchestrator
runs two replicas. Tables `line_state` and `tank_state` record each line and
every tank outcome. A loop evaluates every line every 5 seconds. A line is
stopped when a printer jam is reported, or when it has produced only HOLD
outcomes for more than `LINE_HOLD_DOWN_SECONDS` (default 60). Line and tank state
use their own connection pool and tables, so S2 lock contention does not block
them.

## Repository layout

```
Makefile                         build, push, deploy, scenarios, release-bad/good, smoke
services/
  common/comfuel_common/         shared package: JSON logs + trace ids, audit writer, DogStatsD
                                 wrapper with bounded tags, chaos poller, DB schema/pool, errors
  <service>/main.py              one FastAPI service each (retention-job: retention.py + seed_history.py)
  chaos-controller/autopilot.py  autopilot scheduler (unit tests: test_autopilot.py next to it)
  <service>/requirements.in      direct dependencies
  <service>/requirements.txt     fully pinned lock (scripts/lock-requirements.sh)
  <service>/Dockerfile           build context is services/
k8s/
  base/                          namespace, config, postgres, minio, services, jobs (no Datadog Agent)
  overlays/k3s/                  local-path storage, NodePorts, DD_AGENT_HOST from the node IP
  overlays/homelab/              Harbor images, Longhorn, MetalLB, ExternalSecrets, vision-gateway version
  components/synthetics-private-location/   optional private location worker (off by default)
  datadog/                       DatadogAgent CR + secret example for the k3s path only
scripts/
  build-images.sh                builds every image (vision-gateway twice)
  lock-requirements.sh           resolves requirements.in to pinned requirements.txt inside Docker
  seed-history.py                symlink to services/retention-job/seed_history.py
test/
  docker-compose.yml, smoke.sh, smoke_check.py, statsd_sink.py   local integration test
  check_manifests.py             renders overlays and checks Pod Security "restricted"
```

## Deploying to the homelab (Talos + Flux)

The homelab is a 3-node Talos Kubernetes cluster with Flux, Longhorn, MetalLB,
External Secrets (Vault) and an existing Helm-managed Datadog Agent in namespace
`monitoring`. The overlay `k8s/overlays/homelab` adds no Agent of its own.

1. Build and push the images (both vision-gateway versions are built from the same source):

   ```sh
   make build-homelab push
   ```

   Images are `registry.home.kamau.cloud/comfuel/<service>:<version>`.

2. Make sure Vault key `kube/comfuel` has the properties `POSTGRES_USER`,
   `POSTGRES_PASSWORD`, `DD_POSTGRES_PASSWORD`, `MINIO_ROOT_USER` and
   `MINIO_ROOT_PASSWORD`. The overlay's two ExternalSecrets
   (`external-secrets.io/v1`, ClusterSecretStore `vault-backend`) create
   `comfuel-secrets` (all five keys) and `comfuel-datadog` (key `password`).

3. Point Flux at the overlay. Example:

   ```yaml
   apiVersion: source.toolkit.fluxcd.io/v1
   kind: GitRepository
   metadata:
     name: comfuel-demo
     namespace: flux-system
   spec:
     interval: 1m
     url: https://github.com/kwehen/comfuel-demo
     ref:
       branch: main
   ---
   apiVersion: kustomize.toolkit.fluxcd.io/v1
   kind: Kustomization
   metadata:
     name: comfuel
     namespace: flux-system
   spec:
     interval: 1m
     path: ./k8s/overlays/homelab
     prune: true
     sourceRef:
       kind: GitRepository
       name: comfuel-demo
   ```

   The overlay renders with plain `kubectl kustomize k8s/overlays/homelab` and
   contains no `${...}` strings, so Flux post-build substitution is not needed.
   The one-off Jobs (`seed-history`, `postgres-dbm-setup`) carry
   `kustomize.toolkit.fluxcd.io/force: enabled`. Job specs are immutable, so
   Flux recreates a Job instead of failing when its spec changes.

4. Datadog Agent settings the demo relies on (owned by the cluster's Helm release):
   - Process collection and Universal Service Monitoring (planned by the owner).
   - The secret backend for the Postgres check password. The annotation uses
     `ENC[k8s_secret@comfuel/comfuel-datadog/password]`. That notation belongs
     to the `/readsecret_multiple_providers.sh` command backend:
     ```yaml
     datadog:
       secretBackend:
         command: /readsecret_multiple_providers.sh
         enableGlobalPermissions: false
         roles:
           - namespace: comfuel
             secrets: [comfuel-datadog]
     ```
     The newer built-in `type: k8s.secrets` backend uses a different notation
     (`ENC[comfuel/comfuel-datadog;password]`). If the Agent is configured with
     `type`, change the annotation in `k8s/base/postgres.yaml` to match.
   - DogStatsD must accept traffic from other pods (`datadog.dogstatsd.nonLocalTraffic`,
     on by default in the chart). Services send traces to
     `datadog-agent.monitoring.svc.cluster.local:8126` and DogStatsD to the same
     host on 8125. The Service uses `internalTrafficPolicy: Local`, so each pod
     talks to the Agent on its own node.

5. Exposure. One MetalLB IP, `10.0.4.91`, is shared by several LoadBalancer
   Services (`metallb.io/allow-shared-ip: comfuel-demo`, all
   `externalTrafficPolicy: Cluster`):

   | Port | Target |
   |---|---|
   | 8080 | chaos-controller |
   | 8081 | reporting-service |
   | 8082 | quality-orchestrator |
   | 8083 | image-store HTTP |
   | 2121 | image-store TCP banner |
   | 8084 | label-printer-sim API |
   | 9001 | MinIO console |

## Deploying to k3s

This is the portable path from the spec: a single-node k3s cluster with the
Datadog Operator.

```sh
# k3s (Traefik is not needed; NodePorts are used)
curl -sfL https://get.k3s.io | sh -
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml

# Helm, if missing
curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash

# Datadog keys and site (never committed)
export DD_API_KEY=... DD_APP_KEY=... DD_SITE=datadoghq.com

# Build, import into k3s, create secrets, install Operator + DatadogAgent, deploy, wait
make DEPLOY_MODE=kubectl up
```

`make up` runs these targets in order:
- `build` builds images as `comfuel/<service>:<version>` and imports them with
  `docker save | sudo k3s ctr images import -`. This was chosen over a local
  registry because it needs no extra moving parts. Pods use
  `imagePullPolicy: IfNotPresent`.
- `secrets` creates `comfuel-secrets` and `comfuel-datadog` once, with random
  passwords from `openssl rand`.
- `datadog` installs the `datadog-operator` Helm chart in namespace `datadog`,
  creates `datadog-secret` from `DD_API_KEY`/`DD_APP_KEY`, and applies
  `k8s/datadog/datadog-agent.yaml` with `site` replaced by `DD_SITE`. The CR
  enables APM (host port 8126), DogStatsD (host port 8125, origin detection),
  logs with container collect all, live processes and containers, process
  discovery, the Orchestrator Explorer, cluster checks, USM, and the secret
  backend role for `comfuel/comfuel-datadog`. It also sets the tags
  `env:demo` and `company:comfuel`.
- `deploy` runs `kubectl apply -k k8s/overlays/k3s`.
- `wait` waits for the StatefulSets and every Deployment.

NodePorts on the k3s node: 30080 chaos-controller, 30081 reporting-service,
30082 quality-orchestrator, 30083 image-store HTTP, 32121 image-store banner,
30084 label-printer-sim, 30901 MinIO console. Scenario targets default to
`CHAOS_URL=http://127.0.0.1:30080` in kubectl mode.

## Make targets

All targets default to `DEPLOY_MODE=gitops` (homelab). Add `DEPLOY_MODE=kubectl` for k3s.

| Target | What it does |
|---|---|
| `make help` | List targets |
| `make lock` | Re-resolve `requirements.in` into pinned `requirements.txt` inside the base image |
| `make build` | Build all images; in kubectl mode also import them into k3s |
| `make build-homelab` | Build all images with the Harbor names |
| `make push` | Push all images, both vision-gateway versions included |
| `make secrets` | kubectl mode: create the two app Secrets once with random values |
| `make datadog` | kubectl mode: install the Datadog Operator and DatadogAgent |
| `make deploy` | kubectl mode: apply the k3s overlay. gitops mode: explains the Flux flow |
| `make up` | kubectl mode: build, secrets, datadog, deploy, wait |
| `make wait` | Wait for Postgres, MinIO and every Deployment |
| `make status` | Pods and scenario state |
| `make down` | kubectl mode: delete namespace `comfuel` |
| `make seed` | Re-run the seed-history Job (skips if already seeded) |
| `make smoke` | Local docker compose integration test |
| `make check-manifests` | Render overlays and check Pod Security "restricted" |
| `make s1` ... `make s8` | Enable a scenario (s3 is the full bad release plus the S3 switch) |
| `make scenario ID=S5 ACTION=disable` | Toggle any scenario |
| `make clear` | Return every scenario to baseline |
| `make fix-printer` | The site lead fixes printer toledo-line1-p2 |
| `make release-bad` / `make release-good` | Roll vision-gateway to 2.4.1 / back to 2.4.0 |
| `make autopilot-on` / `make autopilot-off` | Switch the [autopilot](#autopilot-built-in-intermittent-failures) on or off |
| `make autopilot-status` | Autopilot state, next planned incident and blip, last 20 entries |
| `make autopilot-trigger [ID=S1]` | Start an autopilot incident now (random scenario without `ID`) |
| `make demo-clean` | Clean demo: autopilot off and every scenario back to baseline |

`make release-bad` in gitops mode edits the one file that holds the
vision-gateway version (`k8s/overlays/homelab/vision-gateway-version.yaml`:
image tag, `DD_VERSION`, and the `tags.datadoghq.com/version` label on the
Deployment and pod template), commits and pushes. Flux rolls it out within about
a minute, which is the Deployment Tracking demo. In kubectl mode it uses
`kubectl set image`, `kubectl set env`, `kubectl label` and a pod template label
patch. Neither path touches the `vision-gateway-canary` Deployment, which always
runs 2.4.1 (see S3 below).

## Scenario cheat sheet

Scenario state lives in chaos-controller memory. Services poll
`GET /scenarios` every 5 seconds. Restarting the chaos-controller pod returns
everything to baseline.

| ID | Command | What it looks like in Datadog | Time to effect |
|---|---|---|---|
| S1 FTP/image upload degradation | `make s1` | image-store latency jumps to 8 to 25 s. `ImageUploadTimeout` issues appear in Error Tracking with `image.upload.retry` span events. `comfuel.tank.hold{step:image.upload}` rises and the completion rate falls to roughly 40 percent. Lines may flap to stopped. | 1 to 2 min |
| S2 DB lock contention | `make s2` | A "batch reconciler" holds an EXCLUSIVE lock on `tank_correlation` for 4 to 10 s at a time (`S2_LOCK_HOLD_MIN/MAX_SECONDS`), longer than the 3 s `DB_LOCK_TIMEOUT_MS`, so roughly 40% of correlation writes fail. DBM shows lock waits and blocking queries, with occasional deadlocks. `correlation.txn` p95 goes from about 40 ms to several seconds. `CorrelationTxnFailed` issues appear and tanks are held at step 5. | 30 s |
| S3 Bad release | Canary: `make scenario ID=S3 ACTION=enable` or autopilot. Full rollout: `make release-bad` (or `make s3`) | Deployment Tracking shows vision-gateway 2.4.1 (as a second version next to 2.4.0 during the canary). Only toledo line-2 regresses: `SerialBarcodeMismatch` rate about 8 percent, `/checks` latency more than doubles (sleep plus CPU burn, visible in the profiler), and `camera_calibration_stale` warnings appear. | Flux sync plus rollout, 1 to 2 min |
| S4 Label printer failure | `make s4` | The time series `comfuel.printer.ribbon_pct{printer_id:toledo-line1-p2}` drains and `comfuel.printer.queue_depth` grows. The printer then jams: a `PrinterJam` error and a `printer_jam` log, then `comfuel.line.state{plant:toledo,line:line-1}` drops to 0 and `comfuel.line.downtime_seconds{cause:printer_jam}` accrues. `make fix-printer` (or a Datadog Workflow calling `POST /printers/toledo-line1-p2/spooler-restart` on chaos-controller) clears it. | 2 to 3 min to jam |
| S5 PLC drift | `make s5` | `comfuel.plc.cycle_time_seconds` drifts upward (about 5 percent per minute, capped at 1.8x) and the weld zone temperature rises with it. `comfuel.plc.fault_code` shows 217, 304 or 512 intermittently. Good for anomaly or forecast monitors. | Gradual, 5+ min |
| S6 Retention gap | `make s6` | retention-job silently skips fort-wayne. `comfuel.retention.lag_records{plant:fort-wayne}` and `oldest_record_age_days` grow every run, while the other plants stay flat. | One CronJob run (5 min) |
| S7 Memory leak | `make s7` | reporting-service memory climbs about 1 MB/s until the container is OOMKilled at 256Mi. Restarts and OOMKilled events show in the Kubernetes views. It repeats while S7 is on. | 2 to 4 min |
| S8 Host green, app broken | `make s8` | The orchestrator returns 500 `WorkflowStateCorrupted` for 10 percent of requests while pod CPU and memory stay normal. APM error rate and Error Tracking catch it; infrastructure metrics do not. | 30 s |
| Clear | `make clear` | Every scenario off. The S4 printer is fixed and lines recover on the next good tank. | Under 2 min |

S3 note: the regression is baked into the 2.4.1 image (build arg `APP_VERSION`)
and only shows on toledo line-2. S3 can happen two ways:

- Canary (the S3 switch, used by autopilot). A second Deployment,
  `vision-gateway-canary`, always runs one replica of 2.4.1 with the same
  `DD_SERVICE=vision-gateway` and its own Service, so the `vision-gateway`
  Service never sends it traffic. While S3 is enabled, quality-orchestrator
  sends both vision calls for toledo line-2 tanks (`CANARY_PLANT` /
  `CANARY_LINE`) to `VISION_CANARY_URL`; every other line stays on the stable
  release. The step spans carry `vision.route:canary` or `vision.route:stable`.
  Both versions run at once, so Datadog sees 2.4.1 as a new version of
  vision-gateway next to 2.4.0. Disabling S3 sends toledo line-2 back to stable
  within one chaos poll (5 s).
- Full rollout: `make release-bad` rolls the whole `vision-gateway` Deployment
  to 2.4.1 (a git commit in gitops mode). `make release-good` rolls it back and
  disables S3. With 2.4.1 everywhere the S3 switch changes nothing for the
  camera calls, since both routes run the same release.

## Autopilot (built-in intermittent failures)

chaos-controller 1.2.0 runs an autopilot so failures happen on their own while
the demo environment sits idle. It is on by default and switchable at runtime.
It only flips the same scenario switches the presenter uses, so every service
sees it through `GET /scenarios` as usual.

What it does:
- Incidents: one at a time, picked at random from S1, S2, S3, S4, S5, S6 and
  S8, never the same scenario twice in a row. S3 runs as the canary (toledo
  line-2 on vision-gateway 2.4.1, see the S3 note above); it never touches the
  stable Deployment. S7 is never automatic. The
  gap to the next incident is 20 to 40 minutes (about 30 on average; set in the
  base manifest; the code default is 15 to 25), counted
  from the end of the previous one.
- Blips: every 5 to 10 minutes, while no incident runs, S1, S2 or S8 is on for
  20 to 30 seconds. That gives a handful of real errors in Error Tracking and
  the error logs, without stopping a line or tripping 5 to 10 minute monitors.
  Tanks arrive every 34 to 46 seconds per line, so a blip of 30 seconds or
  less hits at most one tank per line. A line only stops after 60 seconds of
  nothing but holds, which takes at least two held tanks in a row. S8 never
  holds a tank at all (it fails the request before an outcome is recorded), so
  S8 blips are the quietest: often zero or one error.
- Ownership: autopilot only ever switches off what it switched on. While any
  scenario is enabled by hand, it starts nothing. Once they are all off, it
  waits a full gap before its next incident. Enabling a scenario by hand during
  an autopilot incident is fine; the end of the incident leaves it alone. If
  the presenter enables or disables the very scenario autopilot is running, the
  scenario becomes theirs and autopilot lets go of it.
- `POST /scenarios/clear` (`make clear`) still returns everything to baseline
  and fixes the S4 printer. It also ends any autopilot incident or blip, but
  does not change whether autopilot is on.

Incident durations per scenario (picked at random within the range), from what
the services do:

| Scenario | Duration | Why |
|---|---|---|
| S1 | 4 to 7 min | Uploads stall 8 to 25 s and most attempts exceed the 12 s client timeout, so about half the tanks are held from the first minute. 4+ minutes gives clear hold counts and time for a hold-only line to pass the 60 s rule. |
| S2 | 4 to 7 min | Lock waits start within one poll. Same reasoning as S1 for holds and line-down. |
| S3 | 15 to 20 min | The canary roughly doubles vision.checks on toledo line-2 (about 330 ms to about 650 ms). "Camera inspection slowing the line" alerts on a 10 minute average above 580 ms, which the line crosses about 8 minutes in, so 15 to 20 minutes gives several minutes of alert. The average then needs up to 10 minutes after the end to recover. S3 is never a blip. |
| S4 | 5 to 6 min | At the 5 s printer tick the queue grows 1 to 3 per tick and the printer jams at 30, so the jam comes 50 to 150 s in (the ribbon drains 2 to 3 percent per tick as well). 5 minutes leaves at least about 2.4 minutes of line down even in the slowest case. At the end autopilot calls the printer fix, as `make clear` does, and the line comes back. |
| S5 | 10 to 15 min | Drift grows 0.2 to 0.6 percent per 5 s tick, about 5 percent per minute, so 10 to 15 minutes reaches 1.5 to 1.7 times the normal cycle time (cap 1.8). It relaxes within about a minute after. |
| S6 | 16 to 20 min | retention-job runs every 5 minutes, so this covers at least 3 skipped runs and fort-wayne lag grows visibly. |
| S8 | 4 to 7 min | 10 percent 500s. Long enough for APM error rate monitors. S8 never stops a line, because the request fails before a tank outcome is recorded. |

Settings (environment of the chaos-controller Deployment, all listed with
their defaults in `k8s/base/services/chaos-controller.yaml`):

| Variable | Default | Meaning |
|---|---|---|
| `AUTOPILOT_ENABLED` | `true` | Start with autopilot on |
| `AUTOPILOT_SCENARIOS` | `S1,S2,S3,S4,S5,S6,S8` | Incident pool (S7 is dropped if listed) |
| `AUTOPILOT_GAP_MIN_SECONDS` / `_MAX_SECONDS` | `1200` / `2400` (code default `900` / `1500`) | Gap from the end of one incident to the start of the next |
| `AUTOPILOT_DURATION_MIN_SECONDS` / `_MAX_SECONDS` | `180` / `360` | Fallback duration for a scenario without its own range |
| `AUTOPILOT_DURATIONS` | `S1=240-420,S2=240-420,S3=900-1200,S4=300-360,S5=600-900,S6=960-1200,S8=240-420` | Per-scenario ranges in seconds |
| `AUTOPILOT_BLIPS_ENABLED` | `true` | Blips on or off |
| `AUTOPILOT_BLIP_SCENARIOS` | `S1,S2,S8` | Blip pool (only these three are allowed) |
| `AUTOPILOT_BLIP_MIN_SECONDS` / `_MAX_SECONDS` | `300` / `600` | Time between blips |
| `AUTOPILOT_BLIP_DURATION_MIN_SECONDS` / `_MAX_SECONDS` | `20` / `30` | Blip length. Keep it well under 34 s (see above). |

API on chaos-controller:

| Call | What it does |
|---|---|
| `GET /autopilot` | Flags, the running incident or blip (`scenario`, `started_at`, `ends_at`), next planned incident and blip, scenarios blocking it, settings, and the last 20 incidents and blips |
| `POST /autopilot/enable` | Switch on. The first incident comes one full gap later. |
| `POST /autopilot/disable` | Switch off, end the running incident or blip and return what autopilot owned to baseline (S4 printer fixed) |
| `POST /autopilot/trigger?scenario=S1&duration_seconds=300` | Start an incident now. Both parameters are optional (random scenario, its normal duration). A running blip gives way. Works while autopilot is off; the incident still ends on its own. Returns 409 if an autopilot incident already runs or the scenario is on by hand. |

Each incident and blip logs `autopilot_incident_started` /
`autopilot_incident_ended` or `autopilot_blip_started` / `autopilot_blip_ended`
with `scenario`, `kind`, `duration_seconds` and, on the end, `end_reason` and
`actual_seconds`. Scenario switches made by autopilot log `scenario_enabled` /
`scenario_disabled` with `source:autopilot`. Incidents (not blips) also get an
`autopilot.incident` span covering the whole incident, and a Datadog event
through DogStatsD at start and end, titled for example `ComFuel chaos: S1
started (autopilot)`, with tags `demo:comfuel`, `env:demo`,
`source:comfuel-chaos`, `scenario:s1` and `kind:incident`. The events make
good overlays on dashboards and monitors.

Before a scripted demo, run `make demo-clean` so nothing fires on its own
during the story. Run `make autopilot-on` afterwards to bring the background
failures back.

## Telemetry reference

### Spans

| Span | Service | Notes |
|---|---|---|
| `loadgen.tank` | load-generator | Root of a production trace |
| `fastapi.request`, `http.request` | all | ddtrace FastAPI and httpx integrations, context propagated over HTTP |
| `tank.complete` | quality-orchestrator | Business root. Tags `tank_id, serial_number, plant, line, oem, part_number, shift, result, tank.state`. `error` with exception info on HOLD |
| `vision.checks`, `serial.barcode.match`, `image.upload`, `log.write`, `correlation.txn` | quality-orchestrator | Step spans. Tags `tank_id, serial_number, plant, line, oem, part_number, step, result`, metric `duration_ms`. The failing step carries `error.type/message/stack`. `image.upload` has `image.upload.retry` span events |
| `vision.camera_check`, `barcode.compare` | vision-gateway | One per camera check. Mismatches carry `SerialBarcodeMismatch` |
| `ftp.transfer.stall`, `s3.command` | image-store | S1 stall span and botocore spans to MinIO (`aws.s3`) |
| `postgres.query` | correlation-db-api, retention-job, seed-history | psycopg integration (`postgres` service in APM) |
| `printer.jam` | label-printer-sim | `PrinterJam` with stack, then a call to the orchestrator control endpoint |
| `retention.run`, `retention.plant` | retention-job | One trace per CronJob run |
| `autopilot.incident` | chaos-controller | One span per autopilot incident, from start to end. Tags `scenario, kind, trigger, duration_seconds, end_reason` |

Exception classes (Error Tracking groups on these): `VisionCheckFailed`,
`SerialBarcodeMismatch`, `ImageUploadTimeout`, `LogWriteError`,
`CorrelationTxnFailed`, `PrinterJam`, `PlcFault`, `WorkflowStateCorrupted`,
`ReportBuildError`. ddtrace reports them fully qualified, for example
`comfuel_common.errors.ImageUploadTimeout`.

### DogStatsD metrics

Every metric also carries `env:demo`, `service` and `version` (set from
`DD_ENV`/`DD_SERVICE`/`DD_VERSION`) and the origin detection entity id. Tag
values come from fixed lists, so cardinality is bounded. No metric is ever tagged
with `tank_id` or `serial_number`.

| Metric | Type | Tags | Emitted by |
|---|---|---|---|
| `comfuel.tank.started` | count | plant, line, oem, part_number, shift | quality-orchestrator |
| `comfuel.tank.completed` | count | plant, line, oem, part_number, shift | quality-orchestrator |
| `comfuel.tank.hold` | count | plant, line, step, reason, shift | quality-orchestrator |
| `comfuel.step.duration` | distribution (ms) | plant, line, step | quality-orchestrator |
| `comfuel.shipment.late` | count | plant, oem | quality-orchestrator (35 percent of holds) |
| `comfuel.line.state` | gauge (1 running, 0 stopped) | plant, line | correlation-db-api, every 5 s |
| `comfuel.line.downtime_seconds` | count | plant, line, cause | correlation-db-api, 5 s per evaluation while stopped |
| `comfuel.images.uploaded` | count | plant, line | image-store |
| `comfuel.images.upload_bytes` | count (logical bytes, about 3 MB per image) | plant, line | image-store |
| `comfuel.retention.records_expected` | gauge | plant | retention-job |
| `comfuel.retention.records_archived` | count | plant | retention-job |
| `comfuel.retention.lag_records` | gauge | plant | retention-job |
| `comfuel.retention.oldest_record_age_days` | gauge | plant | retention-job |
| `comfuel.loadgen.response`, `comfuel.loadgen.dropped` | count | plant, status_class / line | load-generator |
| `runtime.python.*` | ddtrace runtime metrics | service, env, version | every Python service |

### OpenMetrics (Agent openmetrics check through pod annotations)

The annotations list metric names explicitly (no `.*`) and rename them under
the `comfuel` namespace. Counters get the `.count` suffix from the check.

| Exposed name (port 9100) | Datadog metric | Labels |
|---|---|---|
| `comfuel_printer_ribbon_pct` | `comfuel.printer.ribbon_pct` | printer_id, plant, line |
| `comfuel_printer_label_stock_pct` | `comfuel.printer.label_stock_pct` | printer_id, plant, line |
| `comfuel_printer_queue_depth` | `comfuel.printer.queue_depth` | printer_id, plant, line |
| `comfuel_printer_jam_total` (counter) | `comfuel.printer.jam.count` | printer_id, plant, line |
| `comfuel_printer_up` | `comfuel.printer.up` | printer_id, plant, line |
| `comfuel_plc_line_speed_tanks_per_min` | `comfuel.plc.line_speed_tanks_per_min` | plant, line |
| `comfuel_plc_fault_code` | `comfuel.plc.fault_code` | plant, line |
| `comfuel_plc_cycle_time_seconds` | `comfuel.plc.cycle_time_seconds` | plant, line |
| `comfuel_plc_estop_total` (counter) | `comfuel.plc.estop.count` | plant, line |
| `comfuel_plc_temperature_c` | `comfuel.plc.temperature_c` | plant, line, zone |

### Logs

| Source | Service | What |
|---|---|---|
| `python` | each service | JSON, one event per line: `timestamp, level, message, service, env, version, logger`, business fields (`tank_id, serial_number, plant, line, step`), `error.kind, error.message, error.stack` on errors, and `dd.trace_id, dd.span_id` |
| `comfuel-audit` | quality-orchestrator (audit-shipper container) | One audit evidence line per tank: `tank_id, serial_number, plant, line, oem, part_number, step_results, image_uris, checksum_sha256, retention_until, log_type:"audit_evidence", ddsource:"comfuel-audit"` plus trace ids |
| `python` | retention-job | `record_archived` audit lines (`log_type:"audit_evidence"`) and run summaries |
| `postgresql` | comfuel-postgres | Postgres server logs |
| `minio` | comfuel-minio | MinIO server logs |

Notable events: `tank_completed`, `tank_hold`, `step_failed`, `line_down`,
`line_up`, `printer_jam`, `camera_calibration_stale`, `serial_barcode_mismatch`,
`image_upload_retry`, `plc_fault`, `report_cache_growth`, `scenario_enabled`,
`scenario_disabled`, `autopilot_incident_started`, `autopilot_incident_ended`,
`autopilot_blip_started`, `autopilot_blip_ended`.

## Datadog features by service

| Service | Datadog features exercised |
|---|---|
| quality-orchestrator | APM distributed traces with manual business spans and span events, Error Tracking (5 step exception classes plus `WorkflowStateCorrupted`), DogStatsD custom metrics, log and trace correlation, audit logs with their own source for a dedicated index and archive, Continuous Profiler, runtime metrics, Unified Service Tagging, USM |
| vision-gateway | APM, Deployment Tracking (2.4.0 to 2.4.1, or both side by side during the S3 canary), Error Tracking (`SerialBarcodeMismatch`), Continuous Profiler (CPU burn in 2.4.1), Watchdog/APM latency comparison by version |
| image-store | APM including botocore S3 spans to MinIO, Error Tracking (`ImageUploadTimeout`), DogStatsD, Synthetics HTTP and TCP (2121) targets |
| correlation-db-api | APM psycopg spans, Database Monitoring (slow queries, explain plans, lock waits and deadlocks under S2), DogStatsD line metrics, `line_down`/`line_up` log events |
| label-printer-sim | OpenMetrics autodiscovery, Error Tracking (`PrinterJam`), APM, a Workflow Automation target (`spooler-restart` through chaos-controller) |
| plc-sim | OpenMetrics autodiscovery, anomaly and forecast monitors |
| reporting-service | APM (rehydration path, slow DB-backed report), Kubernetes OOMKilled events and restarts (S7), Live Containers, Synthetics API target |
| retention-job | CronJob in the Orchestrator Explorer, DogStatsD retention metrics, audit logs |
| load-generator | Trace roots, DogStatsD |
| chaos-controller | Synthetics target, scenario change logs, autopilot incident spans and Datadog events (good for event overlays) |
| comfuel-postgres | Postgres integration with DBM, logs, Unified Service Tagging |

## Postgres Database Monitoring

Postgres (`postgres:17.12`) runs with `shared_preload_libraries=pg_stat_statements`,
`pg_stat_statements.track=all`, `track_activity_query_size=4096` and
`track_io_timing=on`.

`k8s/base/postgres/datadog-dbm-setup.sh` follows the Datadog self-hosted
Postgres 15+ instructions. In every database it creates the `datadog` user
(`ALTER ROLE datadog INHERIT`), the `datadog` schema, grants
(`USAGE` on schemas `datadog` and `public`, `pg_monitor`), the
`pg_stat_statements` extension, and the functions `datadog.explain_statement`
and `datadog.column_statistics`. The password comes from the
`DD_POSTGRES_PASSWORD` environment variable; nothing is hard-coded. The script
is idempotent. It runs from `/docker-entrypoint-initdb.d` on first start, and the
`postgres-dbm-setup` Job runs it again against the Service. That Job covers a
volume that existed before the script did.

The pod annotation configures the check:

```json
{"postgres": {"init_config": {}, "instances": [{"dbm": true, "host": "%%host%%", "port": 5432,
  "username": "datadog", "password": "ENC[k8s_secret@comfuel/comfuel-datadog/password]",
  "dbname": "comfuel", "tags": ["env:demo", "service:comfuel-postgres"]}]}}
```

Intentionally slow queries for DBM:
- `GET /correlations/by-serial/{serial}`: sequential scan, because `serial_number` has no index.
- `GET /correlations/search?q=`: a leading-wildcard `LIKE '%x%'`.
- `GET /reports/daily`: an aggregate over unindexed `created_at` with a jsonb scan.
- The retention scan per plant.

The seeded 20,000 history rows make these visibly slow.

## Synthetics

Suggested tests:
- HTTP `GET /healthz` on every service.
- HTTP `GET /readyz` on image-store and correlation-db-api (they check MinIO and Postgres).
- TCP 2121 on image-store ("FTP server is reachable", banner starts with `220`).
- An API test on `GET /report/tank/{serial}`.

Two ways to reach the targets:
- From outside the cluster (public locations through your own routing, or a
  private location on the LAN): use `http://10.0.4.91:<port>` in the homelab or
  `http://<node-ip>:<nodeport>` on k3s.
- From a private location running inside the cluster: use ClusterIP DNS names,
  for example `http://chaos-controller.comfuel.svc.cluster.local:8080/healthz`
  and `image-store.comfuel.svc.cluster.local:2121`.

The optional component `k8s/components/synthetics-private-location/` runs the
worker (`datadog/synthetics-private-location-worker:1.77.0`) in namespace
`comfuel`, reading its config from Secret `synthetics-private-location` key
`config.json`. It is not enabled by default. To turn it on:
1. Create the private location in Datadog (Synthetic Monitoring, Settings,
   Private Locations) and download the JSON config.
2. Set `"enableDefaultBlockedIpRanges": false` in that config, or list
   `allowedIPRanges`. Under the restricted profile the worker cannot run the
   iptables-based blocking, and it must reach private addresses anyway.
3. Store the config as Secret `synthetics-private-location` (key
   `config.json`) in namespace `comfuel`. A Vault property plus a third
   ExternalSecret is the clean way.
4. Add `components: [../../components/synthetics-private-location]` to
   `k8s/overlays/homelab/kustomization.yaml` and push.

Under the restricted profile, HTTP, TCP, SSL, DNS and multistep API tests work.
ICMP and traceroute need `NET_RAW` and do not, and browser tests are not sized
for this cluster. The worker logs a few harmless `sudo` warnings at start.

On a lab that is not internet reachable, the same worker can run anywhere with
Docker: `docker run -d -v $PWD/config.json:/etc/datadog/synthetics-check-runner.json datadog/synthetics-private-location-worker:1.77.0`.

## Audit logs, archives and history seeding

Audit evidence: quality-orchestrator writes one JSON line per tank to
`/audit/audit.log` on a 32Mi emptyDir. The file rotates at 4 MB with one backup.
The `audit-shipper` sidecar (`busybox:1.37.0`, restricted security context) runs
`tail -F` on it to stdout. Its annotation
`ad.datadoghq.com/audit-shipper.logs: [{"source":"comfuel-audit","service":"quality-orchestrator"}]`
gives the lines `source:comfuel-audit`. Suggested setup in Datadog:
- An index `comfuel-audit` with filter `source:comfuel-audit OR @log_type:audit_evidence`
  (the second part also catches retention-job's `record_archived` lines).
- A Log Archive with the same filter.

Pointing a Datadog Log Archive at real storage: Datadog writes archives only to
Amazon S3, Azure Blob Storage or Google Cloud Storage.
- Azure Blob: create a storage account and container, register an app in
  Microsoft Entra ID with the Storage Blob Data Contributor role on it, add the
  Azure integration in Datadog, then create the archive under Logs,
  Configuration, Archives.
- S3: create a bucket and an IAM role that Datadog's AWS integration can assume
  with `s3:PutObject` and `s3:GetObject`.

Datadog writes gzipped JSON files under
`/dt=YYYYMMDD/hour=HH/archive_HHMMSS.xxxx.<id>.json.gz`. Archive Search (where
your plan includes it) queries an archive in place. Rehydrate from Archives
loads a time range back into an index for full search and analytics. A
self-hosted MinIO cannot be an archive destination.

History seeding: `scripts/seed-history.py` (the same code as
`services/retention-job/seed_history.py`, run by the `seed-history` Job)
writes `SEED_RECORDS` (default 20,000) `tank_correlation` rows with `created_at`
spread over the last `SEED_YEARS` (default 8) years, already marked archived.
It also writes the matching `audit_evidence` events as gzipped NDJSON into the
MinIO bucket `comfuel-archive` under `datadog-archive-sim/dt=YYYYMMDD/hour=HH/`.
The files use the Datadog archive line shape (`_id, date, service, host, source,
status, message, tags, attributes`), one file per day. Real archives are created
by Datadog itself; this script only simulates older application records so the
"audit on demand" story has years of history in the database and in blob
storage. The script is idempotent: a finished run is recorded in table
`seed_runs` and later runs exit immediately. A rerun after a partial failure
skips rows that already exist.

## Resource sizing

Requests and limits per pod (steady state, both overlays):

| Workload | Containers | CPU request | Memory request | CPU limit | Memory limit |
|---|---|---|---|---|---|
| 8 Python Deployments (chaos, vision, image-store, correlation, printer, plc, reporting, orchestrator x2) | 9 | 9 x 25m | 9 x 96Mi | 9 x 300m | 9 x 256Mi |
| load-generator x3 | 3 | 3 x 25m | 3 x 96Mi | 3 x 300m | 3 x 256Mi |
| audit-shipper sidecar x2 | 2 | 2 x 5m | 2 x 8Mi | 2 x 50m | 2 x 32Mi |
| postgres | 1 | 100m | 256Mi | 1 | 1Gi |
| minio | 1 | 50m | 384Mi | 500m | 1Gi |
| **Total** | **16** | **460m** | **1,808Mi** | **5.2 CPU** | **5,184Mi** |

Transient pods: retention-job every 5 minutes (25m/96Mi, limit 300m/256Mi),
seed-history once (50m/128Mi, limit 500m/512Mi), postgres-dbm-setup once
(10m/32Mi, limit 200m/128Mi). Storage: 5Gi Postgres plus 10Gi MinIO. The
private location component, if enabled, adds 100m/256Mi (limit 1 CPU/1Gi).

A minimal k3s host needs about 2 vCPU and 4 GB RAM for the app plus the
Datadog Agent; 4 vCPU and 8 GB is comfortable. Measured in the smoke stack
under load, Python containers use about 65 to 100 MiB each with ddtrace and the
profiler, and MinIO about 320 MiB with the seeded archive. The 256Mi limit
leaves headroom; reporting-service's 256Mi limit is what makes S7 end in an
OOMKill.

## Local smoke test

`make smoke` (or `test/smoke.sh`) runs the whole stack with docker compose
(`test/docker-compose.yml`). It uses the
[Datadog APM test agent](https://github.com/DataDog/dd-apm-test-agent) as the
trace receiver and a small UDP sink that records DogStatsD packets. No host
ports are published; checks run from a runner container on the compose network.
It proves that:
- the DBM grants work, as the `datadog` user;
- the seed is idempotent;
- a completed tank and a failed tank each produce one trace with `tank.complete`
  and all five step spans with the required tags, and the failing span carries
  error type, message and stack;
- JSON logs carry the same `dd.trace_id`/`dd.span_id` as the trace;
- the audit sidecar streams audit lines;
- every spec metric appears with its tag keys and never with `tank_id` or
  `serial_number`;
- S1, S2, S4, S6 and S8 behave as described, and `POST /scenarios/clear`
  returns to baseline;
- the autopilot (off in the smoke stack, `AUTOPILOT_ENABLED=false`) runs a
  blip and a triggered incident that each end on their own, sends the start and
  end events for the incident only, and leaves nothing enabled when switched off;
- OpenMetrics output is valid;
- TCP 2121 answers;
- with S3 enabled, toledo line-2 tanks go to the 2.4.1 canary (vision-gateway
  spans at 2.4.1, `vision.route:canary`, vision.checks about twice as slow,
  `camera_calibration_stale` logged by the canary) while other lines stay on
  2.4.0, and disabling S3 sends the line back to stable;
- vision-gateway 2.4.1 regresses only on toledo line-2.

Unit tests for the autopilot scheduler run on the host with pytest:
`python -m pytest services/chaos-controller/test_autopilot.py`. The
orchestrator canary routing test needs ddtrace and FastAPI, so it runs in the
image (command in `services/quality-orchestrator/test_routing.py`).

Images must be built first (`make build-homelab`). `KEEP=1 test/smoke.sh` leaves
the stack up for poking around; `docker compose -f test/docker-compose.yml --profile jobs down -v` removes it.

The compose stack runs one orchestrator replica (with its sidecar) and
speeds things up for the test: a 1 s printer and PLC tick, a 2 s chaos poll,
10 tanks per minute per line, and a retention pass every 15 s with a 0 minute window.

## k3s notes

- Container runtime: k3s embeds containerd. Its socket is
  `/run/k3s/containerd/containerd.sock`, not `/var/run/containerd/containerd.sock`.
  The DatadogAgent sets `global.criSocketPath` to it. Without it, Live
  Containers and log collection see no containers.
- Kubelet TLS: k3s kubelet serving certificates are self-signed, so the CR
  sets `global.kubelet.tlsVerify: false` (`DD_KUBELET_TLS_VERIFY=false`). This
  is fine for a lab; use the kubelet CA (`global.kubelet.hostCAPath`) elsewhere.
- Images: `make build` imports with `sudo k3s ctr images import -`. Override with
  `K3S_IMPORT=...` if you run k3s rootless or remotely.
- Ingress: Traefik ships with k3s, but this repo uses NodePorts so the TCP banner
  port works without TCP routing configuration.
- USM needs system-probe with eBPF. Recent distro kernels (5.x with BTF) work;
  if system-probe crashloops, set `features.usm.enabled: false`.
- The DatadogAgent CR uses host ports 8126 and 8125, and pods find the Agent
  through `status.hostIP`.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Pods stuck in `CreateContainerConfigError` | `comfuel-secrets` missing. Homelab: check the ExternalSecret status (`kubectl -n comfuel get externalsecret`) and the Vault key. k3s: `make secrets`. |
| Pods rejected with a PodSecurity error | Something added a non-compliant pod to namespace `comfuel` (enforce=restricted). Run `make check-manifests`. |
| No traces in APM | `DD_AGENT_HOST` wrong or the Agent is not listening on 8126. Homelab: check `datadog-agent.monitoring.svc.cluster.local` resolves and APM is enabled in the Helm release. k3s: the CR's `hostPortConfig`. |
| Two tracers or duplicate spans | Cluster SSI injected a tracer. Every pod template carries `admission.datadoghq.com/enabled: "false"`; check the label is present. |
| Custom metrics missing | DogStatsD non-local traffic is off in the Agent, or UDP 8125 is blocked. Runtime metrics (`runtime.python.*`) missing too means the same. |
| Postgres check fails with auth errors | The secret backend is not set up for `k8s_secret@` (see step 4 of the homelab section), or the `datadog` user predates the current password: rerun the `postgres-dbm-setup` Job (`kubectl -n comfuel delete job postgres-dbm-setup` then let Flux or `make deploy` recreate it). |
| DBM shows no explain plans | `datadog.explain_statement` missing in the `comfuel` database: rerun `postgres-dbm-setup`. |
| OpenMetrics metrics missing | The Agent's autodiscovery reads the container name in the annotation. It must match the container (`label-printer-sim`, `plc-sim`). Check `agent status` on the node running the pod. |
| Audit logs arrive with `source:python` | You are looking at the orchestrator container. The `comfuel-audit` lines come from the `audit-shipper` container. |
| Line stays stopped after `make clear` | A line recovers on its next completed tank (about 40 s) or, for a jam, after the printer is fixed. `make clear` fixes the S4 printer automatically. |
| seed-history Job "Completed" but no data | It skipped: table `seed_runs` already has `history-v1`. Delete that row to reseed. |
| k3s: `ErrImageNeverPull` / `ImagePullBackOff` for `comfuel/...` | The image was not imported into k3s containerd. Run `make DEPLOY_MODE=kubectl build`. |

## Deviations from the spec

| Spec | This repo | Why |
|---|---|---|
| Datadog Agent through the Operator on k3s | Kept for the k3s path (`k8s/datadog/`). The homelab overlay deploys no Agent and uses the existing Helm-managed Agent in `monitoring`. | Owner's cluster already runs the Agent (chart 3.293.0). |
| Single flat `k8s/` layout (`namespace.yaml`, `postgres.yaml`, `services/*.yaml`) | Kustomize `k8s/base/` with `overlays/k3s`, `overlays/homelab` and an optional component. | One base for both targets; Flux applies the homelab overlay. |
| k3s only | Homelab Talos target added (Longhorn, MetalLB, External Secrets, Harbor). The k3s path remains the portable one. | Real target environment. |
| `local-path` PVCs | `local-path` in k3s, `longhorn` in the homelab. | Homelab storage. |
| Traefik Ingress or NodePort | k3s: NodePorts. Homelab: MetalLB LoadBalancer Services sharing 10.0.4.91. | TCP 2121 needs no ingress TCP routes; the homelab has MetalLB. |
| Secrets from a Kubernetes Secret (`secret.example.yaml`) | k3s: `make secrets` with random values. Homelab: ExternalSecrets from Vault. | No secret values in git. |
| `make build` imports into k3s | Kept. `make build-homelab push` builds and pushes Harbor images in gitops mode. | Homelab uses a registry. |
| Version switch as a Helm/Kustomize value or Make target | One file `k8s/overlays/homelab/vision-gateway-version.yaml`. `make release-bad/good` edits, commits and pushes (gitops), or uses `kubectl set image/env` and `label` (kubectl mode). A separate `vision-gateway-canary` Deployment (2.4.1) lets the S3 switch and autopilot run the bad release on toledo line-2 without a commit. | Deployment Tracking through Flux. |
| Each service under about 300 lines | Shared code in `services/common/comfuel_common` (logging, metrics, chaos, DB). Each Dockerfile uses `services/` as build context. | Keeps services short and telemetry identical. |
| Audit logs "tagged `source:comfuel-audit`" | Written to a file and shipped by an `audit-shipper` sidecar whose log annotation sets the source. Lines also include `ddsource` and `log_type`. | A container's log source is set per container, so a separate container is the reliable way to get a separate source. |
| OpenMetrics annotation with `"metrics": [".*"]` | Explicit metric list with renames (`comfuel.printer.*`, `comfuel.plc.*`), including both counter name forms. | Keeps the check bounded and the names readable. |
| `DD_TRACE_SAMPLE_RATE=1.0` | Still set, plus `DD_TRACE_SAMPLING_RULES='[{"sample_rate":1.0}]'`. | ddtrace 4.x accepts but ignores `DD_TRACE_SAMPLE_RATE` (verified: no sampling rule is created). The rules variable is what takes effect. |
| `retention-job` "marks records older than a window as archived" | Added columns `status` and `archived_at` to `tank_correlation`. The window is `ARCHIVE_AFTER_MINUTES` (default 15) in demo mode. Each run also uploads the archived batch as NDJSON to MinIO. | Needed to track archival; minutes make the demo move. |
| `line_state(plant, line, state, cause, since, manual_down)` | Same columns plus `manual_cause`, `first_hold_at`, `last_hold_cause`, `last_complete_at`. | Needed to evaluate the hold-only rule. |
| A failed step ends the workflow | All five steps always run; the first failure decides the HOLD reason. | Spec acceptance requires all five step spans in a failed tank's trace; evidence is still captured for held tanks. |
| `comfuel.shipment.late` source unspecified | Emitted by the orchestrator for 35 percent of held tanks. | Simplest plausible rule. |
| Line downtime from a printer jam "through the orchestrator's control endpoint" | Kept. The orchestrator forwards to correlation-db-api, which owns line state. | Orchestrator runs 2 replicas. |
| `make clear` returns all metrics to baseline | It also fixes the S4 printer through label-printer-sim. | A jam otherwise needs a manual fix. |
| MinIO image | `pgsty/minio:RELEASE.2026-08-04T00-00-00Z`, a maintained MinIO build. | `minio/minio` is no longer on Docker Hub, and `quay.io/minio/minio` needs authentication. |
| Exception names | Added `PlcFault`, `WorkflowStateCorrupted` (S8) and `ReportBuildError`. | Distinct classes for the remaining failure types. |
| Synthetics private location setup documented | Also an optional kustomize component, single container under the restricted profile. | Reserved IP blocking and ICMP need privileges that "restricted" forbids. |
| Seed archive layout "the same layout Datadog's archive would use" | One file per day under `dt=YYYYMMDD/hour=HH`, where HH is the hour of that day's first record. | About 2,900 objects instead of about 20,000. |
