#!/usr/bin/env bash
# Builds every ComFuel image from services/ (shared build context).
#   REGISTRY     image prefix, default comfuel (k3s). Homelab: registry.home.kamau.cloud/comfuel
#   APP_VERSION  version for services not listed in services/versions.env (default 1.0.0)
#   ONLY         space-separated subset of services to build
# Per-service versions live in services/versions.env (one "service=version" per line); keep them in step
# with the image tag, DD_VERSION and tags.datadoghq.com/version in k8s/base/services/<service>.yaml.
# vision-gateway is always built twice from the same source: 2.4.0 (good) and 2.4.1 (S3 regression).
set -euo pipefail
cd "$(dirname "$0")/.."
REGISTRY="${REGISTRY:-comfuel}"
APP_VERSION="${APP_VERSION:-1.0.0}"
GIT_COMMIT_SHA="$(git rev-parse --verify -q HEAD || echo unknown)"
SERVICES="quality-orchestrator image-store correlation-db-api label-printer-sim plc-sim reporting-service retention-job load-generator chaos-controller"

version_of() { # service
  local v
  v="$(grep -E "^$1=" services/versions.env 2>/dev/null | cut -d= -f2 || true)"
  echo "${v:-$APP_VERSION}"
}

build() { # service version
  echo ">> ${REGISTRY}/$1:$2"
  docker build -q -f "services/$1/Dockerfile" \
    --build-arg "APP_VERSION=$2" --build-arg "GIT_COMMIT_SHA=${GIT_COMMIT_SHA}" \
    -t "${REGISTRY}/$1:$2" services/
}

for svc in ${ONLY:-$SERVICES}; do
  [ "$svc" = vision-gateway ] && continue
  build "$svc" "$(version_of "$svc")"
done
if [ -z "${ONLY:-}" ] || [[ " ${ONLY} " == *" vision-gateway "* ]]; then
  build vision-gateway 2.4.0
  build vision-gateway 2.4.1
fi
