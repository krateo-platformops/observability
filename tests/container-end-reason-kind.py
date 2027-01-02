#!/usr/bin/env python3
"""Why a container last ended, on the stored points of the cluster collector (otel-collector-deployment 0.3.41).

Kubernetes writes no event for a container that is stopped at its memory limit. The k8s_cluster receiver can put the reason on the points of the container; this
test shows it with the image the chart ships, from a real cluster into ClickHouse. A kind cluster, a ClickHouse with the tables the schema Job's script makes, the
chart with its default values, and pods with one container each, made when the collector runs:
  loop    passes its memory limit again and again          once    passes it a single time, then runs on
  exits   ends with exit code 1 again and again            calm    never ends
  0. THE PREMISE, before anything is measured: Kubernetes itself gives OOMKilled as the reason for once. It can say Error for a container that the kernel stopped
     at its memory limit (exit code 137). Then the pod is replaced by a new one under a new name, up to three times, each printed as PREMISE NOT MET. Any other end is red.
  1. The reason stands on the stored points of k8s.container.restarts, and it is the one Kubernetes has: OOMKilled for loop and once, Error for exits, none for calm.
  2. A QUERY over these points tells them apart: the restarts have risen and the newest reason is OOMKilled. It names loop and once, not exits and calm.
     With the reason Error it names exits. loop ends many times, and Kubernetes can call one of these ends Error too (see 0): what Kubernetes said of each end is
     written down while the test runs, and loop may be named for Error only when Kubernetes said so.
  3. It goes quiet: when once has run on for longer than the query looks back, it is not named any more. The query's 15 and 30 minutes are 4 and 8 here, nothing else.
  4. No gap: k8s.container.ready of loop and exits has a point at least every 60 seconds, grouped by namespace, pod and container, also when the reason changes.
  5. CONTROLS over the same rows: with another word for the reason it names none; without the rise of the restarts it still names once after 3.
  6. CONTROL with the setting off (helm upgrade): the new points carry no reason.
Printed as FIGURE: rows for each container and round of readings, and the length of the resource attributes, with and without the setting.
Not covered: an alert, HyperDX, a container that is stopped before the collector has read it once.
Run: python3 tests/container-end-reason-kind.py [repo-root] [--keep]     Needs docker, kind, kubectl, helm. Exit 0 = passed.
"""
import importlib.util
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit)
import chart_schema  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

_spec = importlib.util.spec_from_file_location("defrow", HERE / "definition-row-collector-kind.py")
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)  # its cluster helpers, its ClickHouse and its CRD
check, sh, kc, helm, ch, NS, CLUSTER, KC = D.check, D.sh, D.kc, D.helm, D.ch, D.NS, D.CLUSTER, D.KC
KEY = "k8s.container.status.last_terminated_reason"
POD, REASON = "ResourceAttributes['k8s.pod.name']", f"ResourceAttributes['{KEY}']"
KILL = "exec tail /dev/zero"
PODS = {  # name -> (what it runs, the reason expected)
    "loop": (f"sleep 45; {KILL}", "OOMKilled"),
    "once": (f"if [ -e /d/x ]; then exec sleep 36000; fi; touch /d/x; sleep 75; {KILL}", "OOMKilled"),
    "exits": ("sleep 45; exit 1", "Error"),
    "calm": ("exec sleep 36000", ""),
}
NEW_PODS = 3   # how often `once` is set up anew when Kubernetes does not call its end OOMKilled
NEAR, FAR = 4, 8   # minutes; 15 and 30 where an alert uses the query


def pod(name, command):
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": NS}, "spec": {
        "terminationGracePeriodSeconds": 1, "volumes": [{"name": "d", "emptyDir": {}}],
        "containers": [{"name": "c", "image": D.BUSY, "imagePullPolicy": "IfNotPresent", "command": ["sh", "-c", command], "volumeMounts": [{"name": "d", "mountPath": "/d"}],
                        "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "32Mi"}}}]}}


def last_end(name):
    """(restarts, how the container last ended) as the API server has them. A pod that was just made has no container status yet: no restart, no end."""
    s = (json.loads(kc("get", "pod", name, "-o", "json"))["status"].get("containerStatuses") or [{}])[0]
    return s.get("restartCount", 0), (s.get("lastState") or {}).get("terminated") or {}


def in_kubernetes(name):
    """(restarts, the reason of the last end) as the API server has them."""
    restarts, end = last_end(name)
    return restarts, end.get("reason", "")


def said(name, seconds=90):
    """in_kubernetes() of a pod that has to have a last end. Between two ends of a container its status can be without one for a moment, so it is asked until it
    names a reason; what it names is returned as it is, an empty one when the time is over."""
    end = time.time() + seconds
    while True:
        restarts, reason = in_kubernetes(name)
        if reason or time.time() > end:
            return restarts, reason
        time.sleep(2)


class Ends(threading.Thread):
    """Every reason that Kubernetes gives for an end of each pod, read every 3 seconds: {pod: {(restarts, reason)}}. A container here runs for at least 45 seconds between two ends."""
    def __init__(self):
        super().__init__(daemon=True)
        self.seen, self.reads = {}, 0

    def run(self):
        while True:
            try:
                for p in json.loads(kc("get", "pods", "-o", "json"))["items"]:
                    s = (p["status"].get("containerStatuses") or [{}])[0]
                    reason = ((s.get("lastState") or {}).get("terminated") or {}).get("reason")
                    if reason:
                        self.seen.setdefault(p["metadata"]["name"], set()).add((s.get("restartCount", 0), reason))
                self.reads += 1
            except (SystemExit, Exception):   # one failed reading says nothing; how many there were is printed
                pass
            time.sleep(3)

    def said(self, name, word):
        return any(reason == word for _, reason in self.seen.get(name, set()))


def premise():
    """The name of the pod whose single stop at its memory limit Kubernetes calls OOMKilled, or None (a FAIL is written). A pod that is given up is deleted and leaves
    PODS; the next one has a new name, so none of its points mix with those of the pod before."""
    name = "once"
    for again in range(NEW_PODS + 1):
        if not check(wait(240, lambda: last_end(name)[0] > 0 and last_end(name)[1]), f"0. {name} has ended and was started again"):
            return None
        restarts, end = last_end(name)
        reason, code = end.get("reason"), end.get("exitCode")
        said = f"reason {reason!r}, exitCode {code}, signal {end.get('signal')}, {restarts} restart(s)"
        if code != 137 or restarts != 1:
            check(False, f"0. {name} was stopped once, with exit code 137 ({said})")
            return None
        if reason == "OOMKilled":
            check(True, f"0. the premise: Kubernetes says that {name} was stopped at its memory limit ({said})")
            return name
        print(f"PREMISE NOT MET, {name}: {said}; {NEW_PODS - again} new pod(s) left", flush=True)
        if again < NEW_PODS:
            kc("delete", "pod", name, "--wait=true", "--timeout=60s")
            what = PODS.pop(name)
            name = f"once-{again + 2}"
            PODS[name] = what
            kc("apply", "-f", "-", input=json.dumps(pod(name, what[0])))
    check(False, f"0. the premise was not met by {NEW_PODS + 1} pods: Kubernetes never said OOMKilled")
    return None


def named(word="OOMKilled", rise=True):
    """The pods the query names."""
    newest = f"maxIf(Value, {REASON} = '{word}' AND TimeUnix > now() - INTERVAL {NEAR} MINUTE)"
    q = (f"SELECT {POD} AS p FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.container.restarts' AND ResourceAttributes['k8s.namespace.name'] = '{NS}' AND TimeUnix > now() - INTERVAL {FAR} MINUTE "
         f"GROUP BY ResourceAttributes['k8s.namespace.name'], p, ResourceAttributes['k8s.container.name'] HAVING {newest} > " + ("min(Value)" if rise else "0") + " ORDER BY p")
    return [x for x in ch(q).split("\n") if x in PODS]


def stored_reason(name, since=0):
    return ch(f"SELECT argMax({REASON}, TimeUnix) FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.container.restarts' AND {POD} = '{name}' AND toUnixTimestamp(toDateTime(TimeUnix)) >= {since}")


def longest_gap(name):
    t = [int(x) for x in ch(f"SELECT DISTINCT toUnixTimestamp(toDateTime(TimeUnix)) AS t FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.container.ready' AND {POD} = '{name}' ORDER BY t").split("\n") if x]
    return len(t), max((b - a for a, b in zip(t, t[1:])), default=None)


def figure(label, name, since):
    rows, rounds, length = ch(f"SELECT count(), uniqExact(TimeUnix), round(avg(length(toString(ResourceAttributes)))) FROM default.otel_metrics_gauge WHERE startsWith(MetricName, 'k8s.container.') "
                              f"AND {POD} = '{name}' AND toUnixTimestamp(toDateTime(TimeUnix)) >= {since}").split("\t")
    print(f"FIGURE {label}: {rows} rows of k8s.container.* for one container in {rounds} rounds, resource attributes {length} characters on average", flush=True)
    return int(rows) / max(int(rounds), 1)


def wait(seconds, done, every=5):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if done():
                return True
        except SystemExit:
            pass   # a single failed exec says nothing
        time.sleep(every)
    return False


def main():
    root = pathlib.Path(next((a for a in sys.argv[1:] if not a.startswith("--")), ".")).resolve()
    chart = root / D.DEPL_CHART
    require_vendored(str(chart))
    require_vendored(str(root / D.OBS_CHART))
    server = D.shipped_server_image(root)
    image = re.search(r'image:\s*"?([^"\s]+)"?', sh("helm", "template", D.DEPL, str(chart), "-n", NS)).group(1)
    for i in (server, image, D.BUSY):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            docker_guard.pull_image(i)
    print(f"collector image {image}; ClickHouse {server}", flush=True)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s", *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        for n, i in enumerate((server, image, D.BUSY)):
            tar = str(D.WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        kc("apply", "-f", "-", input=D.manifests(secrets.token_hex(12)).replace("{CH_IMAGE}", server))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        rc, log = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc == 0, f"the schema Job's script made the collector tables ({log.strip()[-200:]})")
        kc("apply", "-f", "-", input=D.CRD)
        kc("wait", "--for=condition=Established", "crd/compositiondefinitions.core.krateo.io", "--timeout=60s")
        helm("install", D.DEPL, str(chart))
        collector = kc("get", "deploy", "-l", f"app.kubernetes.io/instance={D.DEPL}", "-o", "name").strip()
        kc("rollout", "status", collector, "--timeout=240s")
        check(True, "the collector with the chart's default values is Ready")
        if not check(wait(240, lambda: int(ch("SELECT count() FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.container.restarts'")) > 0), "its points arrive"):
            return 1
        start = int(time.time())
        ends = Ends()
        ends.start()
        for name, (command, _) in PODS.items():
            kc("apply", "-f", "-", input=json.dumps(pod(name, command)))

        print("--- 0. the premise", flush=True)
        once = premise()
        if not once:
            return 1

        print("--- 1. the reason", flush=True)
        wait(420, lambda: all(stored_reason(n) == r and (not r or in_kubernetes(n)[0] > 0) for n, (_, r) in PODS.items()))
        for name, (_, want) in PODS.items():
            restarts, reason = said(name) if want else in_kubernetes(name)
            got = stored_reason(name)
            if not check(got == want == reason, f"1. {name}: stored reason {got!r}, in Kubernetes {reason!r}, expected {want!r} ({restarts} restarts)"):
                print(kc("get", "pod", name, "-o", "jsonpath={.status.containerStatuses}"), flush=True)

        print("--- 2. the query", flush=True)
        check(wait(150, lambda: named() == ["loop", once]), f"2. the query names the containers that passed their memory limit, and only them ({named()})")
        errors, loop_too = named("Error"), ends.said("loop", "Error")
        check("exits" in errors and set(errors) <= {"exits", *(["loop"] if loop_too else [])} and ends.reads >= 10,
              f"2. with the reason Error it names the one that ends with an error, and loop only when Kubernetes itself called an end of loop Error ({errors}; "
              f"loop: {sorted(ends.seen.get('loop', []))}, {ends.reads} readings)")
        check(named("made-up") == [], "5. CONTROL: with a word that is no reason it names none")
        first = in_kubernetes(once)[0]

        print("--- 3. it goes quiet", flush=True)
        check(wait(FAR * 60 + 180, lambda: once not in named()), f"3. {once} has run on: the query does not name it any more ({named()})")
        check(in_kubernetes(once) == (first, "OOMKilled") and first == 1, f"3. it was stopped a single time ({in_kubernetes(once)})")
        check(once in named(rise=False), f"5. CONTROL: without the rise of the restarts it would still be named ({named(rise=False)})")

        print("--- 4. no gap", flush=True)
        for name in ("loop", "exits"):
            n, gap = longest_gap(name)
            check(n >= 10 and gap is not None and gap <= 60, f"4. {name}: {n} readings of k8s.container.ready, the longest time between two is {gap} s")
        check(stored_reason("calm", start) == "", "1. calm still has no reason")
        with_it = figure("setting on", once, int(time.time()) - 240)

        print("--- 6. the setting off", flush=True)
        helm("upgrade", D.DEPL, str(chart), "--set", "opentelemetry-collector.config.receivers.k8s_cluster.resource_attributes.k8s\\.container\\.status\\.last_terminated_reason.enabled=false")
        kc("rollout", "status", collector, "--timeout=240s")
        time.sleep(45)      # the pod before it is gone, and what it had sent has arrived
        off = int(time.time())
        time.sleep(200)
        n = int(ch(f"SELECT count() FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.container.restarts' AND {POD} = '{once}' AND toUnixTimestamp(toDateTime(TimeUnix)) >= {off}"))
        check(n >= 3 and stored_reason(once, off) == "" and in_kubernetes(once)[1] == "OOMKilled", f"6. CONTROL: with the setting off {n} new points of {once} carry no reason, though Kubernetes has one")
        without = figure("setting off", once, off)
        check(abs(with_it - without) < 0.5, f"6. the setting adds no row: {with_it:.1f} and {without:.1f} rows for each round of readings")
    finally:
        if D.FAILS:
            print(kc("get", "pods", "-o", "wide", check=False)[-2000:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={D.DEPL}", "--tail=40", check=False)[-3000:])
        print(f"{len(D.FAILS)} failure(s)", flush=True)
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
    return 1 if D.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
