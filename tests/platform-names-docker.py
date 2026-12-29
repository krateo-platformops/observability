#!/usr/bin/env python3
"""The platform's names on pushed metrics, stored or deleted, and their count (otel-collector-daemonset 0.1.73).

The chart is rendered as node agent and in child mode, and its pipelines for pushed metrics run as rendered in the pinned collector image; the ClickHouse exporter becomes
one file per pipeline. k8sattributes needs a cluster: a stand-in names a pod in the namespace a request gives as test.connection; without it the connection belongs to
no pod. Every metric is made up.
  1. NAMES. By default, and in child mode whatever the setting says, a pushed metric is stored as sent, krateo.tenant, krateo.org and krateo.blueprint included.
     With platformNamesOnPushedMetrics `remove` the node agent does not store the three; everything else of the metric is as sent.
  2. COUNT. krateo.collector.intake.platform_name has one per metric and name, with the sending pod's namespace and name, or `unknown`, and with the action
     would_remove or removed; no value of a name. A metric of four data points counts once, a metric without one of the names not at all.
  3. Another word for the setting is refused.
  4. CONTROL: with `remove` and the deleting step taken out the names are stored.
Run: python3 tests/platform-names-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import json
import pathlib
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import yaml  # noqa: E402
import export_senders_lib as L  # noqa: E402
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

spec = importlib.util.spec_from_file_location("gwwarn", HERE / "gateway-proxy-warning-docker.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)  # the collector in a container

CHART = "otel-collector-daemonset"
NAMES = ("krateo.tenant", "krateo.org", "krateo.blueprint")
PLATFORM_NAME = "krateo.collector.intake.platform_name"
S = 1_000_000_000
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def kv(d):
    return [{"key": k, "value": {"stringValue": v}} for k, v in d.items()]


def flat(ats):
    return {a["key"]: next(iter(a["value"].values()), None) for a in ats or []}


def config(relay, pipelines, out=()):
    """The pipelines as rendered; `out`: the processors taken out."""
    stand_in = [{"context": "resource", "statements": [
        'set(attributes["k8s.pod.uid"], "made-up-uid") where attributes["test.connection"] != nil',
        'set(attributes["k8s.namespace.name"], attributes["test.connection"]) where attributes["test.connection"] != nil',
        'set(attributes["k8s.pod.name"], "made-up-pod") where attributes["test.connection"] != nil']}]
    procs = {"transform/stand-in": {"error_mode": "propagate", "log_statements": stand_in, "metric_statements": stand_in}}
    pipes, conns, files = {}, {}, {}
    for name in pipelines:
        p = copy.deepcopy(relay["service"]["pipelines"][name])
        p["processors"] = ["transform/stand-in" if x == "k8sattributes" else x for x in p["processors"] if x not in out]
        procs.update({x: copy.deepcopy(relay["processors"][x]) for x in p["processors"] if x in relay["processors"]})
        ends = []
        for e in p["exporters"]:
            if e in relay["connectors"]:
                conns[e] = copy.deepcopy(relay["connectors"][e])
                ends.append(e)
            else:
                f = "file/" + name.replace("/", "-")
                files[f] = {"path": f"/out/{name.replace('/', '-')}.jsonl", "flush_interval": "200ms"}
                ends.append(f)
        p["exporters"] = ends
        pipes[name] = p
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procs, "connectors": conns, "exporters": files,
            "service": {"pipelines": pipes}}


def points(folder, name):
    """-> [(resource attributes, metric name, attributes, value, time)] of one pipeline's file"""
    f, out = folder / f"{name.replace('/', '-')}.jsonl", []
    for line in (f.read_text().rpartition("\n")[0].splitlines() if f.exists() else []):
        for rm in json.loads(line).get("resourceMetrics", []):
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for dp in (m.get("sum") or m.get("gauge") or {}).get("dataPoints", []):
                        out.append((flat(rm.get("resource", {}).get("attributes")), m["name"], flat(dp.get("attributes")), int(dp.get("asInt", 0)), int(dp.get("timeUnixNano", 0))))
    return out


def run(image, cfg, signal, requests, reads, done):
    """Sends the requests; reads the files of the pipelines `reads` until done(files) or 40 s, then 3 s more. -> (files, the collector's log)"""
    port = free_port()
    c = gw.Collector(image, cfg, (port, 4318))
    try:
        for r in requests:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/{signal}", data=json.dumps(r).encode(), headers={"content-type": "application/json"},
                                                          method="POST"), timeout=20).read()
        end = time.monotonic() + 40
        while time.monotonic() < end and not done({n: points(c.work / "out", n) for n in reads}):
            time.sleep(0.5)
        time.sleep(3)
        return {n: points(c.work / "out", n) for n in reads}, c.log()
    finally:
        c.close()


def errors(log):
    return [x for x in log.splitlines() if "\terror\t" in x or "failed to execute" in x]


def total(rows, metric):
    """{the attributes, sorted: the sum of the values}"""
    out = {}
    for _, name, attrs, value, _ in rows:
        if name == metric:
            key = tuple(sorted(attrs.items()))
            out[key] = out.get(key, 0) + value
    return out


def metrics_request(case, metrics, resource, now, points=1):
    return {"resourceMetrics": [{"resource": {"attributes": kv({"service.name": "made-up-app", "case": case, **resource})}, "scopeMetrics": [{"scope": {"name": "made-up"}, "metrics": [
        {"name": f"made.up.{i}", "gauge": {"dataPoints": [{"timeUnixNano": str(now), "asInt": "7", "attributes": kv({"color": "blue"})}] * points}} for i in range(metrics)]}]}]}


def names(relay, image, label, pushed="metrics/otlp", removes=False):
    print(f"--- the platform's names on pushed metrics: {label}")
    action = "removed" if removes else "would_remove"
    now, pod = time.time_ns(), {"test.connection": "made-up-ns"}
    three = {n: "made-up-value" for n in NAMES}
    reqs = [metrics_request("one", 1, {**pod, NAMES[0]: "made-up-value"}, now), metrics_request("three", 2, {**pod, **three}, now),
            metrics_request("none", 1, pod, now), metrics_request("no-pod", 1, {NAMES[1]: "made-up-value"}, now),
            metrics_request("points", 1, {**pod, NAMES[1]: "made-up-value"}, now, points=4)]
    want_stored = {"one": 1, "three": 2, "none": 1, "no-pod": 1, "points": 4}
    at = lambda n, ns, p: tuple(sorted({"name": n, "action": action, "sender_namespace": ns, "sender_pod": p}.items()))
    want = {at(NAMES[0], "made-up-ns", "made-up-pod"): 3, at(NAMES[1], "made-up-ns", "made-up-pod"): 3, at(NAMES[2], "made-up-ns", "made-up-pod"): 2, at(NAMES[1], "unknown", "unknown"): 1}
    pipes = [pushed, "metrics/platform-names", "metrics/platform-names-counted"]
    reads = [pushed, "metrics/platform-names-counted"]
    done = lambda f: len(f[pushed]) >= 9 and sum(total(f["metrics/platform-names-counted"], PLATFORM_NAME).values()) >= 9
    files, log = run(image, config(relay, pipes), "metrics", reqs, reads, done)
    stored, counted = files[pushed], files["metrics/platform-names-counted"]
    check(not errors(log), f"no statement failed ({errors(log)[:2]})")
    got = {c: sum(1 for r in stored if r[0].get("case") == c) for c in want_stored}
    check(got == want_stored and len(stored) == 9, f"1. every metric is stored once ({got})")
    left = {r[0]["case"]: {k: v for k, v in r[0].items() if k in NAMES} for r in stored}
    sent = {"one": {NAMES[0]: "made-up-value"}, "three": three, "none": {}, "no-pod": {NAMES[1]: "made-up-value"}, "points": {NAMES[1]: "made-up-value"}}
    check(left == ({c: {} for c in sent} if removes else sent), f"1. {label}: the three names are {'not stored' if removes else 'stored as sent'} ({left})")
    check(all(r[0].get("service.name") == "made-up-app" and r[2] == {"color": "blue"} and r[3] == 7 and r[4] == now for r in stored), "1. the rest of the metric is as sent")
    check(total(counted, PLATFORM_NAME) == want, f"2. one per metric and name, with the sending pod; one for a metric of four points, none for a metric without a name ({total(counted, PLATFORM_NAME)})")
    check({r[1] for r in counted} == {PLATFORM_NAME}, f"2. one metric name ({sorted({r[1] for r in counted})})")
    check(counted and all(r[0] == {"service.name": CHART} for r in counted), f"2. nothing of the sender's resource is on the count ({[r[0] for r in counted][:2]})")
    check("made-up-value" not in json.dumps([r[:4] for r in counted]), "2. no value of a name is on the count")
    if not removes:
        return
    files, _ = run(image, config(relay, pipes, ("transform/platform-names",)), "metrics", reqs, reads, done)
    kept = {k for r in files[pushed] for k in r[0] if k in NAMES}
    check(kept == set(NAMES), f"4. CONTROL: without the deleting step the names are stored ({sorted(kept)})")


def refused(root):
    r = L.sh("helm", "template", "x", str(root / "charts" / CHART), "--set", "opentelemetry-collector.config.platformNamesOnPushedMetrics=delete", check=False)
    check(r.returncode != 0 and "platformNamesOnPushedMetrics" in r.stderr, f"3. another word than count and remove: refused ({r.stderr.strip()[-160:]!r})")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image, _ = L.render_chart(root, CHART)
    removing = {"opentelemetry-collector": {"config": {"platformNamesOnPushedMetrics": "remove"}}}
    names(relay, image, "count, the default")
    names(L.render_chart(root, CHART, removing)[0], image, "remove", removes=True)
    child = yaml.safe_load((root / "tests/fixtures/collector-child-values.yaml").read_text())
    child["opentelemetry-collector"].setdefault("config", {}).update(removing["opentelemetry-collector"]["config"])
    names(L.render_chart(root, CHART, child)[0], image, "child mode, with `remove`", pushed="metrics")
    refused(root)
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
