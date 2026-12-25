#!/usr/bin/env python3
"""sre-image-pull-failure against a registry that really fails: the kubelet's own events, in a kind cluster.

The alert (0.1.128) counts a pod only once the kubelet's one event of its failing pull has gone on for three minutes (lastTimestamp - firstTimestamp
>= 180 s), so one failed attempt that works the next time stays silent. The docker test proves that over rows built by hand and over rows of a
wrong tag; this one takes the rows from a real kubelet that really met a failing registry.

The registry: a registry:2 holding three repositories (one, two, calm) behind tests/fixtures/faulty-registry-front.py, both containers on the "kind"
docker network, the node's containerd pointed at the front by a hosts.toml (plain http). The front answers 502 to every manifest request of a
repository inside a WINDOW (5 s) that opens at the first manifest request, and it opens as many windows as the repository has faults. So ONE pull
attempt (the runtime asks twice or three times for the manifest, in the same second) is refused as a whole and cannot use up the fault, and the
kubelet's next attempt (10 s or more later, after its back-off) is the next window or the first success.
Pods, created together, each an own repository:
  one    image :1, one fault   -> one failed attempt, then it pulls and runs
  two    image :1, two faults  -> two failed attempts 10-30 s apart, then it pulls and runs
  calm   image :1, no fault    -> no failure row at all
  wrong  image calm:missing    -> a tag that does not exist, for OBSERVE minutes (default 13): fails for as long as the test runs
The kubelet's events are read through the real API (kubectl get events --watch --output-watch-events: one {type, object} per change, the shape the
collector writes into Body) and every change becomes a row, timed by when it arrived.

A case is VOID, not green, unless the events and the front's log show that the failure really happened: the front's log has the windows of the
repository ("WINDOW one 1 start", "WINDOW two 2 start") with refused requests, the pod's events have a Failed row that names a pull image, the pod
ends Running, and "calm" has no pull failure row. A void case fails the test.
Expected, with the rendered where of sre-image-pull-failure evaluated as the alert does (rows of the last 5 minutes, at every 15 s of the run):
  1. one, two: the where counts nothing at any time, and the where of before 0.1.128 (the same without its last term) counts something: the control;
  2. calm: nothing under either where;
  3. wrong: the where counts nothing before the first row + 3 minutes, starts to count before first + 7 minutes and then counts at every evaluation to the end, and the old where
     counts from the first rows on.

When to run: no workflow runs it (see hack/tests-not-in-ci.txt): it watches a real kubelet for 13 minutes, 14 minutes with the kind cluster. Run it on a disposable machine whenever the where of
sre-image-pull-failure or the collection of Kubernetes events changes. Its two counter-checks (the registry fails nothing; the where without its span term) are run and judged by
tests/image-pull-registry-kind-tools/run-counter-checks.sh (under 3 and under 5 minutes); the judge has a text-only self-test, judge-selftest.sh, that runs in seconds.
Run: python3 tests/image-pull-registry-kind.py [repo-root] [--keep]    Needs docker, kind, kubectl, helm (for helm template only). Exit 0 = passed.
Env: FRONT_FAULTS (only for the mutant that makes the front fail nothing), OBSERVE (minutes, default 13), KIND_NODE_IMAGE, BUSYBOX_IMAGE (default busybox:1.37), FRONT_IMAGE (default python:3.12-slim).
"""
import datetime as dt
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("pullalerts", HERE / "image-pull-failure-docker.py")
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)
da = pf.da

CLUSTER = "pullreg-" + uuid.uuid4().hex[:6]
NS = "lab"
OBSERVE = float(os.environ.get("OBSERVE", "13"))
BUSYBOX = os.environ.get("BUSYBOX_IMAGE", "busybox:1.37")
FRONT_IMAGE = os.environ.get("FRONT_IMAGE", "python:3.12-slim")
WORK = pathlib.Path(tempfile.mkdtemp(prefix="pullreg-kind-"))
KC = str(WORK / "kubeconfig")
FAULTS = {"one": 1, "two": 2}
HOST = "faultfront:5000"
STEP = 15


def sh(*a, check=True, input=None, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, *a, **kw)


def pod_yaml(name, image):
    return f"""apiVersion: v1
kind: Pod
metadata: {{name: {name}, labels: {{app: {name}}}}}
spec:
  terminationGracePeriodSeconds: 0
  containers:
    - {{name: c, image: "{image}", imagePullPolicy: IfNotPresent, command: ["sleep", "3600"]}}
"""


class Watch:
    """kubectl get events --watch --output-watch-events -o json: concatenated JSON objects, each one change."""

    def __init__(self):
        self.rows = []      # (arrival time, {"type":, "object":})
        self.lock = threading.Lock()
        self.p = subprocess.Popen(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "get", "events", "--watch",
                                   "--output-watch-events", "-o", "json"], stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        dec, buf = json.JSONDecoder(), ""
        for chunk in iter(lambda: self.p.stdout.read1(65536) if hasattr(self.p.stdout, "read1") else self.p.stdout.readline(), ""):
            buf += chunk
            while True:
                buf = buf.lstrip()
                if not buf:
                    break
                try:
                    obj, n = dec.raw_decode(buf)
                except ValueError:
                    break
                buf = buf[n:]
                now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                with self.lock:
                    self.rows.append((now, {"type": obj["type"], "object": obj["object"]}))

    def snapshot(self):
        with self.lock:
            return list(self.rows)

    def stop(self):
        self.p.terminate()


def pod_of(row):
    return row["object"].get("involvedObject", {}).get("name", "")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    spec = pf.render(root)
    if not spec:
        sys.exit(1)
    where = spec["where"]
    old_where = pf.PRE_WHERE_OF(where)
    da.check(old_where != where and old_where.count("firstTimestamp") == 0, "the control where (before 0.1.128) is the rendered one without its last term")
    front_src = HERE / "fixtures" / "faulty-registry-front.py"
    watch = None
    try:
        for i in (BUSYBOX, FRONT_IMAGE, "registry:2"):
            if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
                sh("docker", "pull", "-q", i)
        cfg = WORK / "kind.yaml"
        cfg.write_text('kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\ncontainerdConfigPatches:\n- |-\n'
                       '  [plugins."io.containerd.grpc.v1.cri".registry]\n    config_path = "/etc/containerd/certs.d"\n')
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--config", str(cfg), "--wait", "120s",
           *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        net = "kind"
        reg, front = f"{CLUSTER}-reg", "faultfront"
        sh("docker", "rm", "-f", reg, front, check=False)
        port = da.free_port()
        sh("docker", "run", "-d", "--name", reg, "--network", net, "-p", f"127.0.0.1:{port}:5000", "registry:2")
        for _ in range(30):
            if subprocess.run(["curl", "-fs", f"http://127.0.0.1:{port}/v2/"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        for repo in ("one", "two", "calm"):
            sh("docker", "tag", BUSYBOX, f"127.0.0.1:{port}/{repo}:1")
            sh("docker", "push", "-q", f"127.0.0.1:{port}/{repo}:1")
        sh("docker", "run", "-d", "--name", front, "--network", net, "-v", f"{front_src}:/front.py:ro",
           "-e", f"UPSTREAM=http://{reg}:5000", "-e", "FAULTS=" + os.environ.get("FRONT_FAULTS", ",".join(f"{k}={v}" for k, v in FAULTS.items())), "-e", "WINDOW=5",
           FRONT_IMAGE, "python", "-u", "/front.py")
        node = f"{CLUSTER}-control-plane"
        hosts = f'server = "http://{HOST}"\n\n[host."http://{HOST}"]\n  capabilities = ["pull", "resolve"]\n'
        sh("docker", "exec", node, "mkdir", "-p", f"/etc/containerd/certs.d/{HOST}")
        sh("docker", "exec", "-i", node, "sh", "-c", f"cat > /etc/containerd/certs.d/{HOST}/hosts.toml", input=hosts)
        time.sleep(3)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        for _ in range(60):
            if kc("get", "sa", "default", check=False).strip():
                break
            time.sleep(1)

        watch = Watch()
        time.sleep(2)
        t0 = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        for name, image in (("one", f"{HOST}/one:1"), ("two", f"{HOST}/two:1"), ("calm", f"{HOST}/calm:1"), ("wrong", f"{HOST}/calm:missing")):
            kc("apply", "-f", "-", input=pod_yaml(name, image))
        print(f"pods created; observing {OBSERVE:g} minutes", flush=True)
        deadline = time.time() + OBSERVE * 60
        while time.time() < deadline:
            time.sleep(10)
        final = {p: kc("get", "pod", p, "-o", "jsonpath={.status.phase}/{.status.containerStatuses[0].state.waiting.reason}", check=False) for p in ("one", "two", "calm", "wrong")}
        lg = subprocess.run(["docker", "logs", front], capture_output=True, text=True)
        front_log = lg.stdout + lg.stderr
        rows = watch.snapshot()
        watch.stop()
        (WORK / "events.jsonl").write_text("".join(json.dumps({"at": a.isoformat(), **r}) + "\n" for a, r in rows))
        (WORK / "front.log").write_text(front_log)
        out = os.environ.get("RESULTS")
        if out:
            pathlib.Path(out).mkdir(parents=True, exist_ok=True)
            for f in ("events.jsonl", "front.log"):
                (pathlib.Path(out) / f).write_text((WORK / f).read_text())
        print(f"{len(rows)} event rows; phases: {final}", flush=True)

        by = {p: [(a, r) for a, r in rows if pod_of(r) == p] for p in FAULTS | {"calm": 0, "wrong": 0}}
        def fails(p):
            return [(a, r) for a, r in by[p] if r["object"].get("reason") in ("Failed", "BackOff") and "pull" in (r["object"].get("message") or "").lower()]

        # the cases must really have happened (otherwise VOID)
        for repo, n in FAULTS.items():
            starts = [l for l in front_log.splitlines() if f" WINDOW {repo} " in l and " start" in l]
            refused = [l for l in front_log.splitlines() if f" REFUSED {repo} " in l]
            da.check(len(starts) == n and len(refused) >= n, f"{repo}: the front opened {len(starts)} window(s) of the {n} it holds and refused {len(refused)} request(s) (VOID if not)")
            da.check(len(fails(repo)) >= 1, f"{repo}: the kubelet's events carry a failed pull image row ({len(fails(repo))} rows) (VOID if not)")
            da.check(final[repo].startswith("Running"), f"{repo}: the pod ends Running after the faults ({final[repo]}) (VOID if not)")
            spans = sorted({span(r) for _, r in fails(repo)})
            print(f"{repo}: event spans over its failure rows {spans} s; messages {sorted({r['object'].get('message', '')[:60] for _, r in fails(repo)})}", flush=True)
            da.check(max(spans or [999]) < 180, f"{repo}: the failure lasted under 180 s on the event's own timestamps (max span {max(spans or [-1])})")
        two_fail = [r for _, r in fails("two") if r["object"].get("reason") == "Failed" and "Failed to pull image" in r["object"].get("message", "")]
        da.check(len(two_fail) >= 1 and max(int(r["object"].get("count") or 1) for r in two_fail) >= 2,
                 f"two: the kubelet recorded the failed pull twice (largest count on the event {max([int(r['object'].get('count') or 1) for r in two_fail] or [0])}) (VOID if not)")
        da.check(len(fails("calm")) == 0, "calm: no pull failure row at all")
        wrong_rows = fails("wrong")
        da.check(len(wrong_rows) >= 4, f"wrong: the kubelet's failure rows are there ({len(wrong_rows)}) (VOID if not)")
        da.check(final["wrong"].split("/")[-1] in ("ImagePullBackOff", "ErrImagePull"), f"wrong: the pod still waits on its image ({final['wrong']})")

        with da.DB(root) as db:
            def counts(p, w, first):
                """at every STEP seconds from the first row of the pod: rows of the last 5 minutes the where counts."""
                mine = [(a, r) for a, r in by[p]]
                db.load([da.log_row(a, r, "", "k8s-events") for a, r in mine])
                end = max(a for a, _ in rows)
                out, t = [], first
                while t <= end + dt.timedelta(seconds=STEP):
                    lo, hi = t - dt.timedelta(minutes=5), t
                    q = w + f" AND Timestamp > '{lo:%Y-%m-%d %H:%M:%S.%f}' AND Timestamp <= '{hi:%Y-%m-%d %H:%M:%S.%f}'"
                    out.append(((t - first).total_seconds(), db.count(q, windowed=False)))
                    t += dt.timedelta(seconds=STEP)
                return out
            for p in ("one", "two"):
                first = by[p][0][0]
                new, old = counts(p, where, first), counts(p, old_where, first)
                da.check(all(c == 0 for _, c in new), f"{p}: the where counts nothing at any of {len(new)} evaluations")
                da.check(any(c > 0 for _, c in old), f"{p}: control, the where of before 0.1.128 counts it at {sum(1 for _, c in old if c > 0)} of {len(old)} evaluations")
            first = by["calm"][0][0] if by["calm"] else rows[0][0]
            da.check(all(c == 0 for _, c in counts("calm", where, first)) and all(c == 0 for _, c in counts("calm", old_where, first)), "calm: neither where counts anything")
            if not wrong_rows:
                da.check(False, "wrong: no failure rows, nothing to evaluate (VOID)")
                raise SystemExit(1)
            first = wrong_rows[0][0]
            new, old = counts("wrong", where, first), counts("wrong", old_where, first)
            before = [c for s, c in new if s < 180]
            first_new = next((s for s, c in new if c > 0), None)
            print(f"wrong: the first evaluation that counts is {first_new} s after its first row", flush=True)
            da.check(all(c == 0 for c in before), f"wrong: nothing counted in the first 3 minutes ({len(before)} evaluations)")
            da.check(first_new is not None and 180 <= first_new <= 420, f"wrong: it starts to count between 3 and 7 minutes after its first row ({first_new})")
            after = [c for s, c in new if first_new is not None and s >= first_new]
            da.check(len(after) > 4 and all(c > 0 for c in after), f"wrong: once it counts it counts at every evaluation to the end ({sum(1 for c in after if c > 0)} of {len(after)})")
            da.check(any(c > 0 for s, c in old if s <= 30), "wrong: control, the where of before 0.1.128 counts from the first rows")
    finally:
        if watch:
            watch.stop()
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, check=False)
            sh("docker", "rm", "-f", f"{CLUSTER}-reg", "faultfront", check=False)
    print(f"\n{da.FAILS} failure(s)" if da.FAILS else "\nall passed")
    sys.exit(1 if da.FAILS else 0)


def span(r):
    o = r["object"]
    try:
        f = dt.datetime.fromisoformat(o["firstTimestamp"].replace("Z", "+00:00"))
        l = dt.datetime.fromisoformat(o["lastTimestamp"].replace("Z", "+00:00"))
        return int((l - f).total_seconds())
    except Exception:
        return -1


if __name__ == "__main__":
    main()
