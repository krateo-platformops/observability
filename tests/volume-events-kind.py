#!/usr/bin/env python3
"""A REAL FailedMount event, from a kind cluster, through the where of sre-volume-attach-failure.

The unit cases of tests/customer-order-alerts-docker.py build event rows by hand, from client-go's source (the kubelet patches ONE event for
every retry: count + 1, firstTimestamp kept). This test takes the shape from a cluster: a pod mounts a Secret that does not exist, kind's
kubelet writes FailedMount within seconds, `kubectl get events -o json` is read, and each item becomes a row of the events collector
({"type": "MODIFIED", "object": <the event>}). On those rows:

  1. the pair is filled: the event has reason FailedMount, firstTimestamp, lastTimestamp, a count, and the kubelet as its source;
  2. the rule until 0.1.116 (at least 4 updates in 15 minutes) counts the real start as ONE event with count >= 2 (the false alarm's
     source), and the new rule does not fire: lastTimestamp - firstTimestamp is seconds;
  3. the same real event with its firstTimestamp moved 12 minutes into the past (what a pod that has waited 12 minutes looks like)
     fires, and with lastTimestamp 20 minutes old (an event that healed, sent again by a restarted collector) does not.

The event JSON is printed so that it can be kept as a fixture.

Run: python3 tests/volume-events-kind.py [repo-root]
Needs docker, kind, kubectl, helm. Uses its own kubeconfig; never the caller's. Exit 0 = passed.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import uuid

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)
spec2 = importlib.util.spec_from_file_location("orders", HERE / "customer-order-alerts-docker.py")
orders = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(orders)

CLUSTER = "volev-" + uuid.uuid4().hex[:6]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="volev-kind-"))
KC = str(WORK / "kubeconfig")
POD = """apiVersion: v1
kind: Pod
metadata: {name: waits-for-a-secret, namespace: default}
spec:
  containers:
  - {name: c, image: busybox:1.36, command: ["sleep", "3600"], volumeMounts: [{name: cert, mountPath: /cert}]}
  volumes:
  - {name: cert, secret: {secretName: does-not-exist-yet}}
"""


def sh(*a, check=True, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:6])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def k(*a, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", *a, **kw)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    new = alerts["sre-volume-attach-failure"]["where"]
    sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s")
    try:
        (WORK / "pod.yaml").write_text(POD)
        k("apply", "-f", str(WORK / "pod.yaml"))
        items = []
        for _ in range(60):
            items = [e for e in json.loads(k("get", "events", "-A", "-o", "json"))["items"] if e.get("reason") in ("FailedMount", "FailedAttachVolume")]
            if items and max(e.get("count", 1) for e in items) >= 2:
                break
            time.sleep(2)
        da.check(bool(items), f"the kubelet wrote a FailedMount event ({len(items)} objects)")
        if not items:
            return
        print(json.dumps(items[0], indent=2, sort_keys=True))
        e = items[0]
        da.check(e["reason"] == "FailedMount" and e.get("firstTimestamp") and e.get("lastTimestamp") and e.get("count", 0) >= 1,
                 f"the real event carries reason, firstTimestamp, lastTimestamp and count: {e.get('firstTimestamp')} {e.get('lastTimestamp')} count {e.get('count')}")
        da.check(e.get("source", {}).get("component") == "kubelet" or e.get("reportingComponent") == "kubelet", "the source is the kubelet")
        first = dt.datetime.strptime(e["firstTimestamp"], "%Y-%m-%dT%H:%M:%SZ")
        last = dt.datetime.strptime(e["lastTimestamp"], "%Y-%m-%dT%H:%M:%SZ")
        with da.DB(root) as db:
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

            def row(obj, ts=None, kind="MODIFIED"):
                return da.log_row(ts or now, {"type": kind, "object": obj}, "", "k8s-events")

            real = [row(e)]
            db.load(real)
            da.check(db.count(new) == 0, f"the real start ({(last - first).seconds} s between first and last) does not fire the new rule")
            slow = dict(e, firstTimestamp=orders.iso(now - 12 * dt.timedelta(minutes=1)), lastTimestamp=orders.iso(now - dt.timedelta(seconds=30)))
            db.load([row(slow)])
            da.check(db.count(new) == 1, "the same event, first 12 minutes ago and updated 30 seconds ago, fires")
            healed = dict(e, firstTimestamp=orders.iso(now - 40 * dt.timedelta(minutes=1)), lastTimestamp=orders.iso(now - 20 * dt.timedelta(minutes=1)))
            db.load([row(healed, kind="ADDED")])
            da.check(db.count(new) == 0, "the same event, healed 20 minutes ago and sent again by a restarted collector, does not fire")
    finally:
        sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
