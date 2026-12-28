#!/usr/bin/env bash
# Local integration smoke test. Build the images first (make build-homelab or
# scripts/build-images.sh). Set KEEP=1 to leave the stack running afterwards.
set -euo pipefail
cd "$(dirname "$0")"
export REGISTRY="${REGISTRY:-registry.home.kamau.cloud/comfuel}"
DC=(docker compose -f docker-compose.yml)
JOBS=(docker compose -f docker-compose.yml --profile jobs)
PY_SERVICES="quality-orchestrator vision-gateway vision-gateway-canary correlation-db-api image-store label-printer-sim plc-sim reporting-service chaos-controller load-generator retention-job"

cleanup() {
  if [ "${KEEP:-0}" != 1 ]; then "${JOBS[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

echo "== starting stack"
"${DC[@]}" up -d --quiet-pull

echo "== DBM setup job (idempotent rerun of the initdb script)"
"${JOBS[@]}" run --rm postgres-dbm-setup
echo "== DBM grants as the datadog user"
"${DC[@]}" exec -T -e PGPASSWORD=smoke-only-datadog-password postgres \
  psql -h 127.0.0.1 -U datadog -d comfuel -At \
  -c "SELECT 'pg_stat_statements rows', count(*) FROM pg_stat_statements" \
  -c "SELECT 'explain_statement', datadog.explain_statement('SELECT 1') IS NOT NULL" \
  -c "SELECT 'pg_monitor', pg_has_role('datadog', 'pg_monitor', 'member')"

echo "== seed-history (twice: second run must skip)"
"${JOBS[@]}" run --rm seed-history | tail -n 2
"${JOBS[@]}" run --rm seed-history > /tmp/comfuel-seed2.txt 2>&1
if grep -q '"seed_skipped"' /tmp/comfuel-seed2.txt; then echo "seed-history second run skipped: OK"
else echo "seed-history second run did NOT skip"; SEED_FAILED=1; fi

echo "== phase 1: API, traces, metrics, scenarios"
"${JOBS[@]}" run --rm -T runner run | tee /tmp/comfuel-smoke-run.txt || true
STATE="$(sed -n 's/^STATE //p' /tmp/comfuel-smoke-run.txt)"
grep -q '^RESULT run: PASS' /tmp/comfuel-smoke-run.txt || RUN_FAILED=1

echo "== phase 2: logs"
{
  for svc in $PY_SERVICES audit-shipper; do
    echo "### $svc"
    "${DC[@]}" logs --no-log-prefix --no-color "$svc" 2>&1
  done
} | "${JOBS[@]}" run --rm -T runner logs "$STATE" || LOGS_FAILED=1

echo "== phase 3: S3 bad release (vision-gateway 2.4.1)"
VISION_VERSION=2.4.1 "${DC[@]}" up -d --no-deps vision-gateway
"${JOBS[@]}" run --rm -T runner s3 || S3_FAILED=1

if [ -n "${SEED_FAILED:-}${RUN_FAILED:-}${LOGS_FAILED:-}${S3_FAILED:-}" ]; then
  echo "SMOKE TEST FAILED"
  exit 1
fi
echo "SMOKE TEST PASSED"
