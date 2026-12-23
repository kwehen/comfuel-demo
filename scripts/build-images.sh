#!/usr/bin/env bash
# Builds every ComFuel image from services/ (shared build context).
#   REGISTRY   image prefix, default comfuel (k3s). Homelab: registry.home.kamau.cloud/comfuel
#   APP_VERSION  version for all services except vision-gateway (default 1.0.0)
# vision-gateway is always built twice from the same source: 2.4.0 (good) and 2.4.1 (S3 regression).
set -euo pipefail
cd "$(dirname "$0")/.."
REGISTRY="${REGISTRY:-comfuel}"
APP_VERSION="${APP_VERSION:-1.0.0}"
GIT_COMMIT_SHA="$(git rev-parse --verify -q HEAD || echo unknown)"
SERVICES="quality-orchestrator image-store correlation-db-api label-printer-sim plc-sim reporting-service retention-job load-generator chaos-controller"

build() { # service version
  echo ">> ${REGISTRY}/$1:$2"
  docker build -q -f "services/$1/Dockerfile" \
    --build-arg "APP_VERSION=$2" --build-arg "GIT_COMMIT_SHA=${GIT_COMMIT_SHA}" \
    -t "${REGISTRY}/$1:$2" services/
}

for svc in ${ONLY:-$SERVICES}; do
  [ "$svc" = vision-gateway ] && continue
  build "$svc" "$APP_VERSION"
done
if [ -z "${ONLY:-}" ] || [[ " ${ONLY} " == *" vision-gateway "* ]]; then
  build vision-gateway 2.4.0
  build vision-gateway 2.4.1
fi
