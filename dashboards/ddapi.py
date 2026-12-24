"""Minimal Datadog API helper for the ComFuel dashboards.

Keys are read from DD_API_KEY / DD_APP_KEY in the environment, or from the
env file named by DD_ENV_FILE (default ~/.secrets/homelab.env). Key values are
never printed. Site comes from DD_SITE (default datadoghq.com).
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request


def _keys():
    keys = {k: os.environ[k] for k in ("DD_API_KEY", "DD_APP_KEY") if os.environ.get(k)}
    path = os.path.expanduser(os.environ.get("DD_ENV_FILE", "~/.secrets/homelab.env"))
    if len(keys) < 2 and os.path.exists(path):
        for line in open(path):
            line = line.strip()
            for k in ("DD_API_KEY", "DD_APP_KEY"):
                if line.startswith(k + "=") and k not in keys:
                    keys[k] = line.split("=", 1)[1].strip().strip("'\"")
    missing = {"DD_API_KEY", "DD_APP_KEY"} - keys.keys()
    if missing:
        raise SystemExit(f"missing {sorted(missing)}")
    return keys


_K = _keys()
BASE = "https://api." + os.environ.get("DD_SITE", "datadoghq.com")


def dd(method, path, body=None, params=None):
    url = BASE + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    req = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"DD-API-KEY": _K["DD_API_KEY"], "DD-APPLICATION-KEY": _K["DD_APP_KEY"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            t = r.read()
            return r.status, (json.loads(t) if t else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:3000]


def q(query, hours=6, to=None):
    """Metric query summary: [(scope, points, sum)]."""
    to = to or int(time.time())
    s, r = dd("GET", "/api/v1/query", params={"from": to - hours * 3600, "to": to, "query": query})
    if s != 200:
        return s, r
    out = []
    for se in r.get("series", []):
        pts = [p[1] for p in se["pointlist"] if p[1] is not None]
        out.append((se["scope"], len(pts), round(sum(pts), 2) if pts else None, pts[-1] if pts else None))
    return out
