#!/usr/bin/env python3
"""Functional test of otel-collector-daemonset's k8s.volume.used_percent (0.1.60), on the real collector image.

The chart derives the percent of a PersistentVolumeClaim in use from kubeletstats' k8s.volume.capacity and
k8s.volume.available, with two metricsgeneration processors and a filter that drops the intermediate
(k8s.volume.used). This renders the chart, keeps the four processors exactly as rendered and in the rendered
order, and runs them in the pinned image between an OTLP receiver and a file exporter. Kubelet is not
available in Docker, and the repository has no recorded kubeletstats output, so the points are built by hand
in the shape the receiver writes: one resource per volume (k8s.namespace.name, k8s.pod.name,
k8s.volume.name, k8s.volume.type, k8s.persistentvolumeclaim.name), the two metrics as gauges of bytes.

Cases, each a volume of its own:
  claim at 79 %, 81 %, 91 %            used_percent 79, 81, 91, on the claim's own resource
  an emptyDir                          no k8s.volume.* point at all (filter/pvc-volumes), and no used_percent
  two claims of one name, 2 namespaces two series, each with its own percent
  a claim with capacity 0              no used_percent point, or a 0 one (never Inf, never NaN)
And: the intermediate k8s.volume.used is not exported, and capacity and available are (the existing
readers still have them).

Run: python3 tests/volume-used-percent-docker.py [repo-root]
Needs docker and helm. Exit 0 = every check passed, 1 = at least one did not.
"""
import json
import math
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-daemonset"
VOLUME_PROCESSORS = ("filter/pvc-volumes", "metricsgeneration/volume-used",
                     "metricsgeneration/volume-used-percent", "filter/volume-used-intermediate")
# (namespace, claim or None, volume type, capacity, available) -> expected percent, None = no point
CASES = [
    ("ns-a", "claim-79", "persistentVolumeClaim", 100, 21, 79.0),
    ("ns-a", "claim-81", "persistentVolumeClaim", 100, 19, 81.0),
    ("ns-a", "claim-91", "persistentVolumeClaim", 100, 9, 91.0),
    ("ns-a", "same-name", "persistentVolumeClaim", 1000, 750, 25.0),
    ("ns-b", "same-name", "persistentVolumeClaim", 200, 100, 50.0),
    ("ns-a", None, "emptyDir", 100, 10, None),
    ("ns-a", "claim-zero", "persistentVolumeClaim", 0, 0, None),
]
failed = False


def check(ok, msg):
    global failed
    failed |= not ok
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True)


def render(root):
    require_vendored(str(root / CHART))
    out = subprocess.run(["helm", "template", "gate", str(root / CHART), "-n", "krateo-system"],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return yaml.safe_load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def attr(k, v):
    return {"key": k, "value": {"stringValue": v}}


def gauge(name, value, now):
    return {"name": name, "unit": "By", "gauge": {"dataPoints": [{"timeUnixNano": str(now), "asInt": str(value)}]}}


def payload():
    now = time.time_ns()
    rms = []
    for i, (ns, claim, vtype, cap, avail, _) in enumerate(CASES):
        res = [attr("k8s.namespace.name", ns), attr("k8s.pod.name", f"pod-{i}"), attr("k8s.pod.uid", f"uid-{i}"),
               attr("k8s.volume.name", f"vol-{i}"), attr("k8s.volume.type", vtype)]
        if claim:
            res.append(attr("k8s.persistentvolumeclaim.name", claim))
        rms.append({"resource": {"attributes": res}, "scopeMetrics": [{
            "scope": {"name": "github.com/open-telemetry/opentelemetry-collector-contrib/receiver/kubeletstatsreceiver"},
            "metrics": [gauge("k8s.volume.capacity", cap, now), gauge("k8s.volume.available", avail, now)]}]})
    return {"resourceMetrics": rms}


def read(path):
    """[(metric name, value, resource attrs)] over every line the file exporter wrote."""
    got = []
    if not path.exists():
        return got
    for line in path.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
        for rm in json.loads(line).get("resourceMetrics", []):
            res = {a["key"]: next(iter(a["value"].values())) for a in rm["resource"].get("attributes", [])}
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for dp in m.get("gauge", {}).get("dataPoints", []):
                        got.append((m["name"], float(dp.get("asInt", dp.get("asDouble", "nan"))), res))
    return got


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = render(root)
    pipe = relay["service"]["pipelines"]["metrics"]["processors"]
    ours = [p for p in pipe if p in VOLUME_PROCESSORS]
    check(ours == list(VOLUME_PROCESSORS), f"the node agent's metrics pipeline runs the four volume processors in order: {ours}")
    check(pipe.index("filter/pvc-volumes") < pipe.index("k8sattributes"), "they run before k8sattributes")
    cfg = {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {p: relay["processors"][p] for p in ours},
        "exporters": {"file": {"path": "/out/metrics.json"}},
        "service": {"pipelines": {"metrics": {"receivers": ["otlp"], "processors": ours, "exporters": ["file"]}}},
    }
    work = pathlib.Path(tempfile.mkdtemp(prefix="volpct-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "relay.yaml").write_text(yaml.safe_dump(cfg))
    os.chmod(work / "relay.yaml", 0o644)
    port = free_port()
    name = f"volpct-{os.getpid()}"
    docker("run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro",
           "-v", f"{work / 'out'}:/out", image, "--config=/cfg/relay.yaml")
    got = []
    try:
        body = json.dumps(payload()).encode()
        sent = False
        for _ in range(60):
            time.sleep(1)
            if docker("inspect", "-f", "{{.State.Running}}", name, check=False).stdout.strip() != "true":
                check(False, "collector exited:\n" + docker("logs", name, check=False).stderr[-3000:])
                return 1
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/metrics", data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=5).read()
                sent = True
                break
            except Exception:
                continue
        check(sent, "the collector accepted the points")
        for _ in range(30):
            time.sleep(1)
            got = read(work / "out" / "metrics.json")
            if len([g for g in got if g[0] == "k8s.volume.capacity"]) >= 6:
                time.sleep(2)
                got = read(work / "out" / "metrics.json")
                break
    finally:
        docker("rm", "-f", name, check=False)
    names = sorted({g[0] for g in got})
    print(f"info metric names exported: {names}")
    check("k8s.volume.used" not in names, "the intermediate k8s.volume.used is not exported")
    for ns, claim, vtype, cap, avail, want in CASES:
        def mine(metric):
            return [v for n, v, r in got if n == metric and r.get("k8s.namespace.name") == ns
                    and r.get("k8s.persistentvolumeclaim.name") == claim and r.get("k8s.volume.type") == vtype]
        label = f"{ns}/{claim or vtype}"
        if vtype != "persistentVolumeClaim":
            check(not [1 for n, _, r in got if n.startswith("k8s.volume.") and r.get("k8s.volume.type") == vtype],
                  f"{label}: no k8s.volume.* point for an {vtype}")
            continue
        pct = mine("k8s.volume.used_percent")
        if want is None:
            # Capacity 0 may give no point or a 0 point; Inf and NaN are what must never be stored.
            check(all(math.isfinite(x) and x == 0 for x in pct),
                  f"{label}: capacity {cap} gives no used_percent point or a 0 one, never Inf or NaN (got {pct})")
        else:
            check(len(pct) == 1 and not math.isnan(pct[0]) and abs(pct[0] - want) < 0.01,
                  f"{label}: used_percent {want} (got {pct})")
        check(mine("k8s.volume.capacity") == [float(cap)] and mine("k8s.volume.available") == [float(avail)],
              f"{label}: capacity and available still exported unchanged")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
