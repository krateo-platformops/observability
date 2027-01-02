#!/usr/bin/env python3
"""config.kyvernoQueue of otel-collector-daemonset (0.1.79), run in the pinned collector against a made-up /metrics page.

Kubernetes discovery cannot run in Docker, so the chart is rendered with the switch on, for the node agent and for a child's Deployment; the job's relabel rules, the processors and the
pipeline are kept as rendered, and only the discovery is replaced by targets that carry the labels the pod role gives. A page with many metrics is served on port 8000. Checked:
  1. the whole rendered configuration passes the image's own `validate` (the discovery settings too);
  2. exactly one metric arrives, kyverno_updaterequest_total, a gauge with the page's value, with the namespace and the pod of each of two copies, and none of the receiver's own series;
  3. a pod that declares two ports is read as often as one that declares one; a pod that has ended is not read; the port is 8000, whatever the pod declares;
  4. krateo-observability's alert sre-kyverno-queue-long reads that metric, and both charts read the same namespace by default;
  5. planted: without the two rules on the name, other metrics arrive, so 2 would be red.

Run: python3 tests/kyverno-queue-scrape-docker.py [repo-root]     Needs Docker and Helm. Exit 0 = every check passed.
"""
import copy
import importlib.util
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ccv = module("configvalidate", "collector-config-validate-docker.py")   # the image, its validate and the host's folders
chd = module("chscrape", "clickhouse-disk-scrape-docker.py")            # read_points and docker

CHART, METRIC, NAME, VALUE = "otel-collector-daemonset", "kyverno_updaterequest_total", "kyverno-queue", 137
ON = ["--set", "opentelemetry-collector.config.kyvernoQueue.enabled=true"]
PAGE = f"""# HELP {METRIC} made up
# TYPE {METRIC} gauge
{METRIC}{{resource_namespace="kyverno"}} {VALUE}
# TYPE kyverno_updaterequest_total_other gauge
kyverno_updaterequest_total_other 1
# TYPE kyverno_policy_results counter
kyverno_policy_results_total{{policy_name="made-up",resource_namespace="made-up"}} 5
# TYPE kyverno_policy_execution_duration_seconds histogram
kyverno_policy_execution_duration_seconds_bucket{{le="1"}} 3
kyverno_policy_execution_duration_seconds_bucket{{le="+Inf"}} 3
kyverno_policy_execution_duration_seconds_sum 1
kyverno_policy_execution_duration_seconds_count 3
# TYPE process_cpu_seconds counter
process_cpu_seconds_total 9
""" + "".join(f"# TYPE made_up_{i} gauge\nmade_up_{i} {i}\n" for i in range(200))
FAILS = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILS.append(what)


def target(pod, port, phase="Running", address=None):
    return {"targets": [f"{pod}:{port}"], "labels": {"__meta_kubernetes_pod_ip": address or pod, "__meta_kubernetes_namespace": "kyverno", "__meta_kubernetes_pod_name": f"{pod}-0",
            "__meta_kubernetes_pod_phase": phase, "__meta_kubernetes_pod_container_port_number": str(port)}}


def cut(relay, open_=False):
    """The chart's receiver and pipeline with other targets and a file in place of ClickHouse; open_: without the two rules on the name."""
    relay = copy.deepcopy(relay)
    receiver, pipe = relay["receivers"][f"prometheus/{NAME}"], relay["service"]["pipelines"][f"metrics/{NAME}"]
    job = receiver["config"]["scrape_configs"][0]
    job.pop("kubernetes_sd_configs")
    job.update(file_sd_configs=[{"files": ["/cfg/targets.json"]}], scrape_interval="2s", scrape_timeout="2s")
    processors = list(pipe["processors"])
    if open_:
        job.pop("metric_relabel_configs")
        processors.remove(f"filter/{NAME}")
    return {"receivers": {f"prometheus/{NAME}": receiver}, "processors": {p: relay["processors"][p] for p in processors}, "exporters": {"file": {"path": "/out/metrics.json"}},
            "service": {"pipelines": {f"metrics/{NAME}": {"receivers": [f"prometheus/{NAME}"], "processors": processors, "exporters": ["file"]}}}}


def scrape(image, config, label):
    """Run the collector until the copy with one port was read 6 times. Returns the points by metric name, and the names of the two copies."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="kyvernoqueue-"))
    os.chmod(work, 0o755)
    for d, mode in (("out", 0o777), ("www", 0o755)):
        (work / d).mkdir()
        os.chmod(work / d, mode)
    net = f"kyvernoqueue-{os.getpid()}-{label}"
    one, two, ended = f"{net}-one", f"{net}-two", f"{net}-ended"
    (work / "www" / "metrics").write_text(PAGE)
    (work / "targets.json").write_text(json.dumps([target(one, 9443), target(two, 9443), target(two, 8000), target(ended, 8000, "Succeeded")]))
    (work / "relay.yaml").write_text(yaml.safe_dump(config))
    for f in ("www/metrics", "targets.json", "relay.yaml"):
        os.chmod(work / f, 0o644)
    names, got, col = [], {}, f"{net}-collector"
    chd.docker("network", "create", net)
    try:
        for n in (one, two, ended):
            chd.docker("run", "-d", "--name", n, "--network", net, "-v", f"{work / 'www'}:/srv:ro", "python:3.12-alpine", "python3", "-m", "http.server", "8000", "--directory", "/srv")
            names.append(n)
        names.append(col)
        chd.docker("run", "-d", "--name", col, "--network", net, "-e", "MY_POD_IP=0.0.0.0", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/relay.yaml")
        for _ in range(90):
            time.sleep(1)
            if chd.docker("inspect", "-f", "{{.State.Running}}", col, check=False).stdout.strip() != "true":
                raise SystemExit("FAIL the collector ended: " + chd.docker("logs", col, check=False).stderr[-2000:])
            got = chd.read_points(work / "out" / "metrics.json")
            if sum(r.get("k8s.pod.name") == f"{one}-0" for _, r, _ in got.get(METRIC, [])) >= 6:
                break
        kind = {m["name"]: [k for k in ("gauge", "sum", "histogram", "summary") if k in m] for line in (work / "out" / "metrics.json").read_text().rpartition("\n")[0].splitlines()
                for rm in json.loads(line).get("resourceMetrics", []) for sm in rm.get("scopeMetrics", []) for m in sm.get("metrics", [])}
    finally:
        for n in names:
            chd.docker("rm", "-f", n, check=False)
        chd.docker("network", "rm", net, check=False)
    return got, kind, one, two, ended


def main():
    if platform.system() == "Darwin":
        sys.exit("this test needs a Linux machine with Docker")
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    values = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]
    own = yaml.safe_load((root / "charts" / CHART / "values.yaml").read_text())["opentelemetry-collector"]["config"]["kyvernoQueue"]
    where = next(a["where"] for a in values["alerts"] if a["name"] == "sre-kyverno-queue-long")
    check(f"MetricName = '{METRIC}'" in where and "FROM otel_metrics_gauge" in where, "the alert reads this metric, as a gauge")
    check(own == {"enabled": False, "namespace": values["kyverno"]["namespace"]}, f"off by default, and both charts read one namespace ({own})")
    for label, args in (("agent", []), ("child", ["-f", "tests/fixtures/collector-child-values.yaml"])):
        docs = ccv.collector_docs(root, CHART, [*args, *ON])
        (relay,), (image,) = ccv.relays(docs, as_rendered=True).values(), ccv.images(docs)
        rc, text = ccv.cv.validate(image, ccv.without_kubelet(relay), ccv.HOST)
        check(rc == 0, f"{label}: the collector accepts the configuration ({text[-300:] or 'no output'})")
        got, kind, one, two, ended = scrape(image, cut(relay), label)
        check(sorted(kind) == [METRIC] and kind.get(METRIC) == ["gauge"], f"{label}: exactly one metric arrives, a gauge ({kind})")
        points = got.get(METRIC, [])
        check(bool(points) and all(v == VALUE for v, _, _ in points), f"{label}: with the page's value")
        pods = {r.get("k8s.pod.name") for _, r, _ in points}
        check(pods == {f"{one}-0", f"{two}-0"} and {r.get("k8s.namespace.name") for _, r, _ in points} == {"kyverno"}, f"{label}: with the namespace and the pod of each copy, the ended pod is not read ({pods})")
        n = [sum(r.get("k8s.pod.name") == f"{p}-0" for _, r, _ in points) for p in (one, two)]
        check(n[0] >= 6 and abs(n[0] - n[1]) <= 2, f"{label}: the pod with two ports is read once each time ({n[0]} and {n[1]} readings)")
    _, kind, *_ = scrape(image, cut(relay, open_=True), "planted")
    check(len(kind) > 200 and "up" in kind, f"planted: without the two rules on the name {len(kind)} metrics arrive")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
