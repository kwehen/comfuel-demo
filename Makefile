# ComFuel demo. Run `make help` for the target list.
#
# Two deployment modes:
#   DEPLOY_MODE=gitops   (default) homelab: images go to Harbor, Flux applies k8s/overlays/homelab
#   DEPLOY_MODE=kubectl  single-node k3s: images are imported into k3s, kubectl applies k8s/overlays/k3s

DEPLOY_MODE ?= gitops
APP_VERSION ?= 1.0.0
CHAOS_VERSION ?= 1.1.0
DD_SITE     ?= datadoghq.com
NAMESPACE   := comfuel
SERVICES    := chaos-controller vision-gateway quality-orchestrator image-store correlation-db-api \
               label-printer-sim plc-sim reporting-service retention-job load-generator
VG_FILE     := k8s/overlays/homelab/vision-gateway-version.yaml
K3S_IMPORT  ?= sudo k3s ctr images import -

ifeq ($(DEPLOY_MODE),gitops)
REGISTRY  ?= registry.home.kamau.cloud/comfuel
CHAOS_URL ?= http://10.0.4.91:8080
OVERLAY   := k8s/overlays/homelab
else
REGISTRY  ?= comfuel
CHAOS_URL ?= http://127.0.0.1:30080
OVERLAY   := k8s/overlays/k3s
endif

CURL := curl -fsS -X POST

.PHONY: help lock build build-homelab push secrets datadog-secret datadog deploy up wait status down \
        seed smoke check-manifests scenario clear s1 s2 s3 s4 s5 s6 s7 s8 fix-printer \
        release-bad release-good autopilot-on autopilot-off autopilot-status autopilot-trigger demo-clean

help: ## Show this help
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-16s %s\n", $$1, $$2}'

lock: ## Re-resolve services/*/requirements.in into pinned requirements.txt (in Docker)
	scripts/lock-requirements.sh

build: ## Build all images; in kubectl mode also import them into k3s containerd
	REGISTRY=$(REGISTRY) APP_VERSION=$(APP_VERSION) CHAOS_VERSION=$(CHAOS_VERSION) scripts/build-images.sh
ifneq ($(DEPLOY_MODE),gitops)
	@for svc in $(SERVICES); do \
	  for img in $$(docker images --format '{{.Repository}}:{{.Tag}}' "$(REGISTRY)/$$svc"); do \
	    echo "import $$img"; docker save "$$img" | $(K3S_IMPORT); \
	  done; \
	done
endif

build-homelab: ## Build all images with the Harbor names (registry.home.kamau.cloud/comfuel/...)
	REGISTRY=registry.home.kamau.cloud/comfuel APP_VERSION=$(APP_VERSION) CHAOS_VERSION=$(CHAOS_VERSION) scripts/build-images.sh

push: ## Push all images (both vision-gateway versions) to REGISTRY
	@for svc in $(SERVICES); do \
	  for img in $$(docker images --format '{{.Repository}}:{{.Tag}}' "$(REGISTRY)/$$svc"); do \
	    echo "push $$img"; docker push "$$img"; \
	  done; \
	done

secrets: ## kubectl mode: create comfuel-secrets and comfuel-datadog with random passwords (once)
	kubectl apply -f k8s/base/namespace.yaml
	@if kubectl -n $(NAMESPACE) get secret comfuel-secrets >/dev/null 2>&1; then \
	  echo "comfuel-secrets already exists; keeping it (passwords are baked into the Postgres volume)"; \
	else \
	  PG=$$(openssl rand -hex 16); DD=$$(openssl rand -hex 16); MN=$$(openssl rand -hex 16); \
	  kubectl -n $(NAMESPACE) create secret generic comfuel-secrets \
	    --from-literal=POSTGRES_USER=comfuel --from-literal=POSTGRES_PASSWORD=$$PG \
	    --from-literal=DD_POSTGRES_PASSWORD=$$DD --from-literal=MINIO_ROOT_USER=comfuel \
	    --from-literal=MINIO_ROOT_PASSWORD=$$MN; \
	  kubectl -n $(NAMESPACE) create secret generic comfuel-datadog --from-literal=password=$$DD; \
	fi

datadog-secret: ## kubectl mode: create the datadog/datadog-secret from DD_API_KEY and DD_APP_KEY
	@test -n "$$DD_API_KEY" -a -n "$$DD_APP_KEY" || { echo "export DD_API_KEY and DD_APP_KEY first"; exit 1; }
	kubectl create namespace datadog --dry-run=client -o yaml | kubectl apply -f -
	@kubectl -n datadog create secret generic datadog-secret \
	  --from-literal=api-key="$$DD_API_KEY" --from-literal=app-key="$$DD_APP_KEY" \
	  --dry-run=client -o yaml | kubectl apply -f -

datadog: datadog-secret ## kubectl mode: install the Datadog Operator and the DatadogAgent (site from DD_SITE)
	helm repo add datadog https://helm.datadoghq.com >/dev/null 2>&1 || true
	helm repo update datadog
	helm upgrade --install datadog-operator datadog/datadog-operator -n datadog --wait
	sed 's/^    site: datadoghq.com$$/    site: $(DD_SITE)/' k8s/datadog/datadog-agent.yaml | kubectl apply -f -

deploy: ## Apply the overlay (kubectl mode) or explain the Flux flow (gitops mode)
ifeq ($(DEPLOY_MODE),gitops)
	@echo "gitops mode: Flux applies $(OVERLAY) from github.com/kwehen/comfuel-demo (main)."
	@echo "Push images with 'make build-homelab push', then commit and push manifest changes."
else
	kubectl apply -k $(OVERLAY)
endif

up: ## kubectl mode: build, secrets, Datadog Agent, deploy and wait (single-node k3s)
	$(MAKE) DEPLOY_MODE=kubectl build secrets datadog deploy wait

wait: ## Wait for every ComFuel Deployment and StatefulSet to be ready
	kubectl -n $(NAMESPACE) rollout status statefulset/postgres --timeout=5m
	kubectl -n $(NAMESPACE) rollout status statefulset/minio --timeout=5m
	@for d in $$(kubectl -n $(NAMESPACE) get deploy -o name); do kubectl -n $(NAMESPACE) rollout status $$d --timeout=5m; done

status: ## Show pods, scenario state and line state
	kubectl -n $(NAMESPACE) get pods -o wide
	@curl -fsS $(CHAOS_URL)/scenarios | python3 -m json.tool || true

down: ## kubectl mode: delete the comfuel namespace (data included)
ifeq ($(DEPLOY_MODE),gitops)
	@echo "gitops mode: suspend or delete the Flux Kustomization for comfuel instead."
else
	kubectl delete namespace $(NAMESPACE) --ignore-not-found
endif

seed: ## Re-run the seed-history Job (it skips itself if history already exists)
	kubectl -n $(NAMESPACE) delete job seed-history --ignore-not-found
	kubectl kustomize $(OVERLAY) | python3 -c "import sys;d=sys.stdin.read().split('\n---\n');print('\n---\n'.join(x for x in d if 'name: seed-history' in x and 'kind: Job' in x))" | kubectl apply -f -

smoke: ## Local docker compose integration test with the APM test agent (needs built images)
	REGISTRY=$(REGISTRY) test/smoke.sh

check-manifests: ## Render all overlays and check them against Pod Security "restricted"
	python3 test/check_manifests.py

scenario: ## Toggle a scenario: make scenario ID=S1 ACTION=enable|disable
	$(CURL) $(CHAOS_URL)/scenarios/$(ID)/$(ACTION); echo

clear: ## Return every scenario to baseline
	$(CURL) $(CHAOS_URL)/scenarios/clear; echo

s1: ## Enable S1 FTP/image upload degradation
	$(CURL) $(CHAOS_URL)/scenarios/S1/enable; echo
s2: ## Enable S2 DB lock contention
	$(CURL) $(CHAOS_URL)/scenarios/S2/enable; echo
s3: release-bad ## S3 bad release (same as release-bad)
	$(CURL) $(CHAOS_URL)/scenarios/S3/enable; echo
s4: ## Enable S4 label printer failure
	$(CURL) $(CHAOS_URL)/scenarios/S4/enable; echo
s5: ## Enable S5 PLC drift
	$(CURL) $(CHAOS_URL)/scenarios/S5/enable; echo
s6: ## Enable S6 retention gap
	$(CURL) $(CHAOS_URL)/scenarios/S6/enable; echo
s7: ## Enable S7 reporting-service memory leak
	$(CURL) $(CHAOS_URL)/scenarios/S7/enable; echo
s8: ## Enable S8 host green, app broken
	$(CURL) $(CHAOS_URL)/scenarios/S8/enable; echo

fix-printer: ## The site lead fixes printer toledo-line1-p2
	$(CURL) $(CHAOS_URL)/printers/toledo-line1-p2/fix; echo

autopilot-on: ## Turn the autopilot (intermittent failures) on
	$(CURL) $(CHAOS_URL)/autopilot/enable; echo
autopilot-off: ## Turn the autopilot off and end what it is running
	$(CURL) $(CHAOS_URL)/autopilot/disable; echo
autopilot-status: ## Show autopilot state, next planned times and history
	@curl -fsS $(CHAOS_URL)/autopilot | python3 -m json.tool
autopilot-trigger: ## Start an autopilot incident now: make autopilot-trigger [ID=S1]
	$(CURL) "$(CHAOS_URL)/autopilot/trigger$(if $(ID),?scenario=$(ID))"; echo
demo-clean: ## Clean demo: autopilot off and every scenario back to baseline
	$(CURL) $(CHAOS_URL)/autopilot/disable; echo
	$(CURL) $(CHAOS_URL)/scenarios/clear; echo

release-bad: ## Roll vision-gateway to 2.4.1 (gitops: edit, commit, push; kubectl: set image)
	$(call release,2.4.0,2.4.1)

release-good: ## Roll vision-gateway back to 2.4.0
	$(call release,2.4.1,2.4.0)
	-$(CURL) $(CHAOS_URL)/scenarios/S3/disable; echo

ifeq ($(DEPLOY_MODE),gitops)
define release
	sed -i 's/$(subst .,\.,$(1))/$(2)/g' $(VG_FILE)
	git add $(VG_FILE)
	git commit -m "vision-gateway $(2)"
	git push
	@echo "Pushed. Flux rolls vision-gateway to $(2) within about a minute."
endef
else
define release
	kubectl -n $(NAMESPACE) set image deploy/vision-gateway vision-gateway=$(REGISTRY)/vision-gateway:$(2)
	kubectl -n $(NAMESPACE) set env deploy/vision-gateway DD_VERSION=$(2)
	kubectl -n $(NAMESPACE) label deploy/vision-gateway tags.datadoghq.com/version=$(2) --overwrite
	kubectl -n $(NAMESPACE) patch deploy/vision-gateway --type merge \
	  -p '{"spec":{"template":{"metadata":{"labels":{"tags.datadoghq.com/version":"$(2)"}}}}}'
endef
endif
