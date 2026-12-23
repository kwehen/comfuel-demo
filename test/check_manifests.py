"""Static checks for the Kubernetes manifests (make check-manifests).

1. YAML-parses every manifest file in k8s/ and test/docker-compose.yml.
2. Renders base, k3s and homelab with `kubectl kustomize`, plus homelab with the
   synthetics private location component switched on.
3. Checks every rendered pod spec against the Pod Security "restricted" profile
   (https://kubernetes.io/docs/concepts/security/pod-security-standards/) and
   the ComFuel conventions (explicit UIDs, UST labels, Datadog env, probes).

Usage: python test/check_manifests.py   (needs kubectl and PyYAML)
"""
import pathlib
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
ALLOWED_VOLUMES = {"configMap", "csi", "downwardAPI", "emptyDir", "ephemeral", "persistentVolumeClaim",
                   "projected", "secret"}
SAFE_SYSCTLS = {"kernel.shm_rmid_forced", "net.ipv4.ip_local_port_range", "net.ipv4.ip_unprivileged_port_start",
                "net.ipv4.tcp_syncookies", "net.ipv4.ping_group_range", "net.ipv4.ip_local_reserved_ports",
                "net.ipv4.tcp_keepalive_time", "net.ipv4.tcp_fin_timeout", "net.ipv4.tcp_keepalive_intvl",
                "net.ipv4.tcp_keepalive_probes"}
DD_ENV_REQUIRED = {"DD_ENV": "demo", "DD_SERVICE": None, "DD_VERSION": None, "DD_ENTITY_ID": None,
                   "DD_LOGS_INJECTION": "true", "DD_RUNTIME_METRICS_ENABLED": "true",
                   "DD_PROFILING_ENABLED": "true", "DD_TRACE_SAMPLE_RATE": "1.0", "DD_AGENT_HOST": None}
PYTHON_IMAGES = ("comfuel/", "registry.home.kamau.cloud/comfuel/")
problems = []


def fail(where: str, msg: str) -> None:
    problems.append(f"{where}: {msg}")


def parse_all_files() -> int:
    files = sorted(list((ROOT / "k8s").rglob("*.yaml")) + [ROOT / "test/docker-compose.yml"])
    for f in files:
        try:
            list(yaml.safe_load_all(f.read_text()))
        except yaml.YAMLError as exc:
            fail(str(f.relative_to(ROOT)), f"YAML parse error: {exc}")
    return len(files)


def render(path: pathlib.Path) -> list:
    out = subprocess.run(["kubectl", "kustomize", str(path)], capture_output=True, text=True)
    if out.returncode != 0:
        fail(str(path), out.stderr.strip())
        return []
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def pod_spec(doc: dict):
    kind = doc.get("kind")
    if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet"):
        return doc["spec"]["template"]
    if kind == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]
    if kind == "Pod":
        return doc
    return None


def check_restricted(where: str, spec: dict) -> None:
    psc = spec.get("securityContext", {})
    for host in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(host):
            fail(where, f"{host} is not allowed")
    for vol in spec.get("volumes", []):
        vtype = next(k for k in vol if k != "name")
        if vtype not in ALLOWED_VOLUMES:
            fail(where, f"volume {vol['name']} type {vtype} not allowed")
    for sysctl in psc.get("sysctls", []):
        if sysctl["name"] not in SAFE_SYSCTLS:
            fail(where, f"unsafe sysctl {sysctl['name']}")
    if psc.get("runAsUser") == 0:
        fail(where, "pod runAsUser 0")
    for key in ("runAsUser", "fsGroup"):
        if key not in psc:
            fail(where, f"pod securityContext.{key} must be explicit")
    containers = spec.get("containers", []) + spec.get("initContainers", []) + spec.get("ephemeralContainers", [])
    for c in containers:
        cw = f"{where}/{c['name']}"
        csc = c.get("securityContext", {})
        if csc.get("privileged"):
            fail(cw, "privileged")
        if csc.get("allowPrivilegeEscalation") is not False:
            fail(cw, "allowPrivilegeEscalation must be false")
        caps = csc.get("capabilities", {})
        if "ALL" not in caps.get("drop", []):
            fail(cw, "capabilities.drop must include ALL")
        if set(caps.get("add", [])) - {"NET_BIND_SERVICE"}:
            fail(cw, f"capabilities.add {caps['add']} not allowed")
        run_as_non_root = csc.get("runAsNonRoot", psc.get("runAsNonRoot"))
        if run_as_non_root is not True:
            fail(cw, "runAsNonRoot must be true")
        if csc.get("runAsUser") == 0:
            fail(cw, "runAsUser 0")
        seccomp = csc.get("seccompProfile", psc.get("seccompProfile", {})).get("type")
        if seccomp not in ("RuntimeDefault", "Localhost"):
            fail(cw, "seccompProfile must be RuntimeDefault or Localhost")
        if csc.get("procMount", "Default") != "Default":
            fail(cw, "procMount must be Default")
        for port in c.get("ports", []):
            if port.get("hostPort"):
                fail(cw, "hostPort not allowed")
        if not c.get("resources", {}).get("limits") or not c.get("resources", {}).get("requests"):
            fail(cw, "resources requests and limits must be set")


def check_comfuel(where: str, doc: dict, tpl: dict, overlay: str) -> None:
    spec = tpl["spec"]
    main = spec["containers"][0]
    if not main["image"].startswith(PYTHON_IMAGES):
        return
    labels = tpl["metadata"].get("labels", {})
    ann = tpl["metadata"].get("annotations", {})
    for key in ("tags.datadoghq.com/env", "tags.datadoghq.com/service", "tags.datadoghq.com/version"):
        if key not in labels:
            fail(where, f"pod template label {key} missing")
    if labels.get("admission.datadoghq.com/enabled") != "false":
        fail(where, "pod label admission.datadoghq.com/enabled must be \"false\"")
    if f"ad.datadoghq.com/{main['name']}.logs" not in ann:
        fail(where, f"log annotation for container {main['name']} missing")
    if spec.get("enableServiceLinks") is not False:
        fail(where, "enableServiceLinks must be false (POSTGRES_PORT collision)")
    env = {e["name"]: e for e in main.get("env", [])}
    for name, value in DD_ENV_REQUIRED.items():
        if name == "DD_AGENT_HOST" and overlay == "base":
            continue
        if name not in env:
            fail(where, f"env {name} missing")
        elif value is not None and env[name].get("value") != value:
            fail(where, f"env {name} must be {value}")
    if env.get("DD_SERVICE", {}).get("value") != labels.get("tags.datadoghq.com/service"):
        fail(where, "DD_SERVICE does not match tags.datadoghq.com/service")
    if env.get("DD_VERSION", {}).get("value") != labels.get("tags.datadoghq.com/version"):
        fail(where, "DD_VERSION does not match tags.datadoghq.com/version")
    if not main["image"].endswith(":" + labels.get("tags.datadoghq.com/version", "?")) and "retention-job" not in main["image"]:
        fail(where, f"image tag does not match version label ({main['image']})")
    if doc["kind"] == "Deployment" and "startupProbe" not in main:
        fail(where, "startupProbe missing")
    if overlay == "homelab" and "${" in yaml.safe_dump(doc):
        fail(where, "contains ${...}")


def main() -> int:
    nfiles = parse_all_files()
    print(f"parsed {nfiles} YAML files")
    # kustomize only accepts relative paths, so the temporary overlay lives next to the real ones.
    with tempfile.TemporaryDirectory(dir=ROOT / "k8s/overlays", prefix=".check-") as tmp:
        pl = pathlib.Path(tmp)
        (pl / "kustomization.yaml").write_text(
            "resources:\n  - ../homelab\ncomponents:\n  - ../../components/synthetics-private-location\n")
        targets = {"base": ROOT / "k8s/base", "k3s": ROOT / "k8s/overlays/k3s",
                   "homelab": ROOT / "k8s/overlays/homelab", "homelab+private-location": pl}
        for name, path in targets.items():
            docs = render(path)
            pods = 0
            for doc in docs:
                tpl = pod_spec(doc)
                if tpl is None:
                    continue
                pods += 1
                where = f"{name}:{doc['kind']}/{doc['metadata']['name']}"
                check_restricted(where, tpl["spec"])
                check_comfuel(where, doc, tpl, name.split("+")[0])
            ns = [d for d in docs if d["kind"] == "Namespace"]
            if ns and ns[0]["metadata"]["labels"].get("pod-security.kubernetes.io/enforce") != "restricted":
                fail(name, "namespace is not enforce=restricted")
            # Flux (and kubectl apply without -n) rejects namespaced objects with no namespace.
            for d in docs:
                if d["kind"] != "Namespace" and d["metadata"].get("namespace") != "comfuel":
                    fail(f"{name}:{d['kind']}/{d['metadata']['name']}", "metadata.namespace is not comfuel")
            print(f"rendered {name}: {len(docs)} objects, {pods} pod templates checked")
    for p in problems:
        print("FAIL", p)
    print("RESULT:", "FAIL" if problems else "PASS")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
