#!/usr/bin/env python3
"""The audit collector's queue on disk (otel-collector-daemonset 0.1.65), counted id by id against a real ClickHouse 26.10.3.7.

The REAL contrib collector (the chart's image) runs the chart's own audit exporter (clickhouse/audit with its byte queue, batch, retry), memory limiter and
audit filter, as the audit pod renders them, with the pod's own restrictions (user 10001, read-only root file system, /tmp writable only, the queue volume
mounted at /var/lib/otelcol). Two VARIANTS of the same render: DISK (auditCollector.queue.disk.enabled, the queue in a file on a volume that outlives the
container) and MEMORY (the same chart with it off: 0.1.64's queue). A sender sends one audit record per request with an id and repeats a REFUSED or timed-out
request (like an SDK); an accepted request (HTTP 200) is never sent again.

For every scenario the output has the figures, id by id:  created, accepted, refused, stored (distinct ids in krateo_audit), difference (accepted minus stored),
double (rows beyond the first of an id), extra (stored and never accepted: a request that timed out on the client may have been taken).
  A  outage90-replace   ClickHouse away 90 s; the collector is stopped (graceful, 60 s) and replaced 30 s into it, same volume
  B  outage7min         ClickHouse away 7 min, the collector stays
  C  replace-up         the collector is replaced (graceful) while ClickHouse is up
  D  hardkill-outage    ClickHouse away 90 s; the collector is KILLED (SIGKILL) 30 s into it and started again
  HARDKILL-UP hardkill-up        the collector is KILLED while ClickHouse is up and records flow
  E  two-replicas       two collectors, each with its own volume, behind a sender that moves to the other when one refuses; one after the other is killed and
                        started, ClickHouse away 90 s in the middle
  FILE-FULL file-full          the file's max_size (20 MiB) is reached before the queue size (64 MiB): the answers are printed and must be refusals a sender repeats; every accepted record is stored
  F  queue-full         ClickHouse away; large records until the queue REFUSES (HTTP 503 / 429); then ClickHouse back; refused is counted, every accepted record is stored
  G  damaged-file       the queue file is overwritten with garbage while the collector is stopped; it must start, move the file aside (a *.backup next to it)
                        and log it; what the file held is counted (not in the table, said so); what came after is stored
  H  upgrade-and-back   MEMORY (0.1.64) -> DISK -> MEMORY -> DISK, ClickHouse up; then the way back with records on the volume: the memory variant does not
                        drain it, DISK again does (the drain step)
RULES. A scenario counts only if its CONTROL (the MEMORY variant, same run, same actions) stores fewer records than it accepted; where nothing can differ in memory (B, F, H) it
is a plain count. The DISK variant must show a difference of 0, except G (said above). Doubles are PRINTED, not judged (at-least-once); for the kill the
printed figure is next to the batch bound (the exporter's batch, records dispatched and not yet acknowledged).
fsync cost: a last block sends 200 requests of 8 MiB-class (one 4 MB record) and 2000 requests of one small record, with fsync true and false: times printed.
Run: python3 tests/audit-disk-queue-docker.py [repo-root]    SCALE=0.2 for a smoke run (outage times times SCALE).    Needs docker, helm, PyYAML."""
import json
import random
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".").resolve()
sys.path.insert(0, str(ROOT / "tests"))
import chart_schema  # noqa: E402

CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
SCALE = float(os.environ.get("SCALE", "1"))
ONLY = [s for s in os.environ.get("ONLY", "").split(",") if s]
CASES = []  # every case main() came by, chosen or not


def chosen(name):
    CASES.append(name)
    return not ONLY or name in ONLY


RUN = uuid.uuid4().hex[:8]
PID = os.getpid()
failures = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def sh(*cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(list(cmd), **kw)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def render(disk, *extra):
    args = ["helm", "template", "t", str(ROOT / "charts/otel-collector-daemonset"), "-n", "krateo-system", "--set", "auditCollector.enabled=true", *extra]
    if disk:
        args += ["--set", "auditCollector.queue.disk.enabled=true"]
    r = sh(*args)
    if r.returncode:
        raise SystemExit("helm template failed: " + r.stderr[-400:])
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-audit"))
    wl = next(d for d in docs if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit"))
    return yaml.safe_load(cm["data"]["relay"]), wl["spec"]["template"]["spec"]["containers"][0]["image"], wl["spec"]["template"]["spec"]["containers"][0]


def pod_limits(container):
    """The container's memory limit (as docker takes it: 1Gi -> 1g, 512Mi -> 512m) and its GOMEMLIMIT, read from the RENDERED pod, so the test runs like the pod."""
    mem = container["resources"]["limits"]["memory"]
    mem = mem.replace("Gi", "g").replace("Mi", "m")
    env = [f"{e['name']}={e['value']}" for e in container.get("env", []) if e["name"] == "GOMEMLIMIT"]
    return mem, env


def reduced(relay, endpoint):
    """The audit pod's own exporter, memory limiter, audit filter and request limit; OTLP/HTTP only; one pipeline."""
    ex = relay["exporters"]["clickhouse/audit"]
    ex["endpoint"], ex["username"], ex["password"] = endpoint, "default", ""
    prot = relay["receivers"]["otlp"]["protocols"]["http"]
    exts = {"health_check": {"endpoint": "0.0.0.0:13133"}}
    if "file_storage" in relay.get("extensions", {}):
        exts["file_storage"] = relay["extensions"]["file_storage"]
    return {
        "extensions": exts,
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318", "max_request_body_size": prot["max_request_body_size"]}}}},
        "processors": {"memory_limiter": relay["processors"]["memory_limiter"], "filter/audit-only": relay["processors"]["filter/audit-only"]},
        "exporters": {"clickhouse/audit": ex},
        "service": {"extensions": list(exts),
                    "telemetry": {"metrics": {"readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                    "pipelines": {"logs/audit": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/audit-only"], "exporters": ["clickhouse/audit"]}}},
    }


class Stack:
    """One ClickHouse and n collectors (each with its own volume in the DISK variant)."""

    def __init__(self, tag, disk, n=1, extra=(), tmpfs=None, mut=None):
        self.tag, self.disk, self.n, self.tmpfs, self.mut = tag, disk, n, tmpfs, mut
        self.net = f"adq-{tag}-{PID}"
        self.ch, self.alias = f"adq-ch-{tag}-{PID}", f"chtest-{tag}"
        self.work = pathlib.Path(tempfile.mkdtemp(prefix=f"adq-{tag}-"))
        os.chmod(self.work, 0o755)
        sh("docker", "network", "create", self.net)
        self.relay, self.image, self.container = render(disk, *extra)
        self.mem, self.env = pod_limits(self.container)  # the pod's own memory limit and GOMEMLIMIT, from the render
        self.cols = [dict(name=f"adq-col-{tag}-{i}-{PID}", vol=f"adq-vol-{tag}-{i}-{PID}", port=free_port(), health=free_port(), metrics=free_port(), pprof=free_port()) for i in range(n)]
        self.cfg_path = self.work / "otel.yaml"
        self.write_cfg()
        os.chmod(self.cfg_path, 0o644)
        for c in self.cols:
            if disk and not tmpfs:
                sh("docker", "volume", "create", c["vol"])
                sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "chown 0:10001 /v && chmod 2775 /v")

    def set_variant(self, disk, *extra):
        """Another render of the same chart (0.1.64's memory queue, or the disk queue) for the next start of the collectors."""
        self.disk = disk
        self.relay, self.image, self.container = render(disk, *extra)
        self.mem, self.env = pod_limits(self.container)
        self.write_cfg()

    def write_cfg(self):
        cfg = reduced(self.relay, f"tcp://{self.alias}:9000")
        if self.mut:
            self.mut(cfg)
        self.cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False))

    def start_ch(self):
        sh("docker", "run", "-d", "--name", self.ch, "--network", self.net, "--network-alias", self.alias, "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", CH_IMAGE)
        for _ in range(120):
            if self.q("SELECT 1").strip() == "1":
                break
            time.sleep(1)
        rc, log = chart_schema.make_tables(self.ch, ROOT)
        return check(rc == 0, f"{self.tag}: the tables were made by the chart's schema Job")

    def q(self, sql):
        r = sh("docker", "exec", self.ch, "clickhouse-client", "-q", sql, "--format", "TSV")
        return r.stdout if r.returncode == 0 else ""

    def ch_down(self):
        sh("docker", "stop", "-t", "2", self.ch)

    def ch_up(self):
        sh("docker", "start", self.ch)
        for _ in range(120):
            if self.q("SELECT 1").strip() == "1":
                return
            time.sleep(1)

    def start(self, i=0):
        c = self.cols[i]
        sh("docker", "rm", "-f", c["name"])
        cmd = ["docker", "run", "-d", "--name", c["name"], "--network", self.net, "--user", "10001", "--read-only", "--tmpfs", "/tmp",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", self.mem, "--memory-swap", self.mem, "--cpus", "0.5",
               *[x for e in self.env for x in ("-e", e)], "-p", f"127.0.0.1:{c['pprof']}:1777",
               "-p", f"127.0.0.1:{c['port']}:4318", "-p", f"127.0.0.1:{c['health']}:13133", "-p", f"127.0.0.1:{c['metrics']}:8888",
               "-v", f"{self.cfg_path}:/cfg/otel.yaml:ro"]
        if self.disk:
            cmd += ["--mount", f"type=tmpfs,destination=/var/lib/otelcol,tmpfs-size={self.tmpfs},tmpfs-mode=2775"] if self.tmpfs else ["-v", f"{c['vol']}:/var/lib/otelcol"]
            cmd += ["--group-add", "10001"]  # what the pod's fsGroup 10001 does: the volume belongs to that group, and the image's user is in group 0
        r = sh(*cmd, self.image, "--config=/cfg/otel.yaml")
        if r.returncode:
            return False
        for _ in range(60):
            if self.ready(i):
                return True
            time.sleep(1)
        return False

    def ready(self, i=0):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.cols[i]['health']}/", timeout=3) as r:
                return r.status == 200
        except Exception:
            return False

    def stop(self, i=0, grace=60):
        sh("docker", "stop", "-t", str(grace), self.cols[i]["name"])

    def kill(self, i=0):
        sh("docker", "kill", "-s", "KILL", self.cols[i]["name"])

    def counters(self, i=0):
        out = {}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.cols[i]['metrics']}/metrics", timeout=5) as r:
                for ln in r.read().decode().splitlines():
                    if ln.startswith(("otelcol_exporter_queue_size", "otelcol_exporter_queue_capacity", "otelcol_receiver_refused_log", "otelcol_exporter_enqueue_failed_log")):
                        k, _, v = ln.rpartition(" ")
                        out[k.split("{")[0]] = out.get(k.split("{")[0], 0) + float(v)
        except Exception as e:
            out["error"] = str(e)
        return out

    def logs(self, i=0, tail=80):
        r = sh("docker", "logs", "--tail", str(tail), self.cols[i]["name"])
        return r.stdout + r.stderr

    def volume_files(self, i=0):
        c = self.cols[i]
        src = ["-v", f"{c['vol']}:/v"] if not self.tmpfs else []
        if self.tmpfs:
            return sh("docker", "exec", c["name"], "ls", "-la", "/var/lib/otelcol/queue").stdout
        return sh("docker", "run", "--rm", *src, "busybox", "sh", "-c", "ls -la /v/queue 2>&1").stdout

    def close(self):
        for c in self.cols:
            sh("docker", "rm", "-f", c["name"])
            sh("docker", "volume", "rm", "-f", c["vol"])
        sh("docker", "rm", "-f", self.ch)
        sh("docker", "network", "rm", self.net)


def kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def body(ids, size=0):
    now = time.time_ns()
    recs = [{"timeUnixNano": str(now + i), "severityText": "INFO", "body": {"stringValue": "x" * size if size else rid},
             "attributes": [kv("test.id", rid), kv("event.name", "audit")]} for i, rid in enumerate(ids)]
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", f"adq-{RUN}")]}, "scopeLogs": [{"scope": {"name": "adq"}, "logRecords": recs}]}]}


NETERR = ("timeout", "refused", "reset", "net-error")


def net_error(e):
    """What a request that got no HTTP answer was: the sender's own time limit ran out (timeout), nobody listened (refused), the connection was cut (reset), anything else."""
    import socket
    r = getattr(e, "reason", e)
    if isinstance(r, (socket.timeout, TimeoutError)) or "timed out" in str(r):
        return "timeout"
    if isinstance(r, ConnectionRefusedError):
        return "refused"
    if isinstance(r, (ConnectionResetError, BrokenPipeError)) or "reset" in str(r).lower() or "RemoteDisconnected" in type(r).__name__ or "Remote end closed" in str(r):
        return "reset"
    return "net-error"


def post(port, data, timeout=10):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return net_error(e)


class Sender:
    """One record per request, an id each; a refusal or a timeout is sent again (to the next collector when there are several), an accepted one never."""

    def __init__(self, stack, rate=20, size=0, prefix="A", clients=2):
        self.s, self.rate, self.size, self.prefix, self.clients = stack, rate, size, prefix, clients
        self.created, self.accepted, self.statuses = set(), set(), {}
        self.abandon = False  # set before stop(): a request being repeated is given up (NODECRASH: the collector is gone for good)
        self.lock, self.stop_flag, self.threads, self.n = threading.Lock(), threading.Event(), [], 0

    def _one(self, rid):
        data = body([rid], self.size)
        end = time.time() + 20 * 60
        k = 0
        while time.time() < end and not self.abandon:
            port = self.s.cols[k % len(self.s.cols)]["port"]
            st = post(port, data)
            with self.lock:
                self.statuses[st] = self.statuses.get(st, 0) + 1
            if st == 200:
                with self.lock:
                    self.accepted.add(rid)
                return
            k += 1
            time.sleep(0.2)

    def _loop(self, cid):
        while not self.stop_flag.is_set():
            with self.lock:
                self.n += 1
                rid = f"{self.prefix}-{RUN}-{cid}-{self.n}"
                self.created.add(rid)
            self._one(rid)
            time.sleep(max(0.0, 1.0 / self.rate))

    def start(self):
        for cid in range(self.clients):
            t = threading.Thread(target=self._loop, args=(cid,), daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        self.stop_flag.set()
        for t in self.threads:
            t.join(timeout=60 * 21)


def stored(stack, prefix):
    out = stack.q(f"SELECT LogAttributes['test.id'], count() FROM krateo_audit WHERE LogAttributes['test.id'] LIKE '{prefix}-{RUN}-%' GROUP BY 1")
    got = {}
    for ln in out.splitlines():
        k, _, v = ln.partition("\t")
        got[k] = int(v)
    return got


def settle(stack, sender, secs=240):
    """Wait until every accepted id is stored, or nothing changes for 45 s."""
    last, still = -1, 0
    end = time.time() + secs
    while time.time() < end:
        got = stored(stack, sender.prefix)
        n = len(set(got) & sender.accepted)
        if n == len(sender.accepted):
            time.sleep(15)  # a double would arrive late
            return
        still = still + 1 if n == last else 0
        last = n
        if still >= 9:
            return
        time.sleep(5)


def figures(stack, sender, label):
    got = stored(stack, sender.prefix)
    acc = sender.accepted
    diff = sorted(acc - set(got))
    dbl = sum(v - 1 for v in got.values() if v > 1)
    extra = len(set(got) - acc)
    refused = sum(v for k, v in sender.statuses.items() if k != 200)
    print(f"     FIGURES {label}: created {len(sender.created)}, accepted {len(acc)}, answers that were not 200: {refused} {dict((str(k), v) for k, v in sender.statuses.items() if k != 200)}, "
          f"stored {len(got)}, DIFFERENCE {len(diff)}, DOUBLE {dbl}, extra {extra}", flush=True)
    return dict(created=len(sender.created), accepted=len(acc), stored=len(got), diff=len(diff), double=dbl, extra=extra, refused=refused, diff_ids=diff[:3])


def batching(stack, label):
    """rows per INSERT into krateo_audit: with one record per request, more than 1 means the exporter's batch really cut batches from a queue that is on file_storage."""
    stack.q("SYSTEM FLUSH LOGS")
    n = int(stack.q("SELECT count() FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Insert' AND position(query, 'krateo_audit') > 0 AND written_rows > 0").strip() or 0)
    rows = int(stack.q("SELECT sum(written_rows) FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Insert' AND position(query, 'krateo_audit') > 0").strip() or 0)
    per = rows / n if n else 0
    print(f"     BATCHING {label}: {n} inserts into krateo_audit wrote {rows} rows = {per:.1f} rows per insert", flush=True)
    return per


def sec(x):
    return max(2, int(x * SCALE))


def run_scenario(name, disk, action, n=1, size=0, rate=20, extra=(), tmpfs=None, mut=None, **kw):
    stack = Stack(f"{name}{'d' if disk else 'm'}", disk, n, extra, tmpfs, mut)
    try:
        if not stack.start_ch():
            return None
        ok = all(stack.start(i) for i in range(n))
        check(ok, f"{name} {'DISK' if disk else 'MEMORY'}: the collector is ready")
        sender = Sender(stack, rate=rate, size=size)
        sender.start()
        time.sleep(sec(10))
        action(stack, sender)
        time.sleep(sec(10))
        sender.stop()
        settle(stack, sender)
        f = figures(stack, sender, f"{name} {'DISK' if disk else 'MEMORY'}")
        f["rows_per_insert"] = batching(stack, f"{name} {'DISK' if disk else 'MEMORY'}")
        f["stack"] = stack
        f["sender"] = sender
        return f
    finally:
        pass


def scenario(name, action, control_must_lose, must_refuse=False, **kw):
    if not chosen(name):
        return
    print(f"--- {name}", flush=True)
    res = {}
    for disk in (False, True):
        r = None
        try:
            r = run_scenario(name, disk, action, **kw)
            if r:
                res[disk] = {k: v for k, v in r.items() if k not in ("stack", "sender")}
                if disk and name == "G":
                    pass
        finally:
            if r:
                r["stack"].close()
    if not res.get(True) or not res.get(False):
        return check(False, f"{name}: both variants ran")
    d, m = res[True], res[False]
    check(d["accepted"] >= 100, f"{name}: DISK accepted at least 100 records for the count to mean anything ({d['accepted']})")
    if control_must_lose:
        check(m["diff"] > 0, f"{name}: CONTROL (memory, same actions) stored {m['diff']} fewer records than it accepted, so the scenario counts")
    if name == "FILE-FULL":
        print(f"     FILE-FULL (PRINTED, not required to be 0: the chart excludes this case, the file limit is 3 x the queue): DISK: accepted minus stored = {d['diff']} while the file was full", flush=True)
    else:
        check(d["diff"] == 0, f"{name}: DISK: difference 0 (accepted minus stored) (difference {d['diff']} {d['diff_ids']})")
    if must_refuse:
        check(d["refused"] > 0, f"{name}: DISK refused requests with a status a sender repeats ({d['refused']} answers that were not 200); without refusals the queue was never full")
    if name in ("C", "D"):
        check(d["rows_per_insert"] > 1.5, f"{name}: DISK: batches are cut from the queue on file_storage ({d['rows_per_insert']:.1f} rows per insert with one record per request): sending_queue.batch works with storage")
    print(f"     DOUBLES {name}: DISK {d['double']} (printed, at-least-once), MEMORY {m['double']}", flush=True)


# ---- the actions -------------------------------------------------------------------------------------------------
def a_outage90_replace(st, sd):
    st.ch_down()
    time.sleep(sec(30))
    st.stop(0)
    time.sleep(2)
    st.start(0)
    time.sleep(sec(60))
    st.ch_up()


def a_outage7(st, sd):
    st.ch_down()
    time.sleep(sec(420))
    st.ch_up()


def a_replace_up(st, sd):
    st.stop(0)
    st.start(0)


def a_hardkill_outage(st, sd):
    st.ch_down()
    time.sleep(sec(30))
    st.kill(0)
    time.sleep(2)
    st.start(0)
    time.sleep(sec(60))
    st.ch_up()


def a_hardkill_up(st, sd):
    st.kill(0)
    time.sleep(1)
    st.start(0)


def a_two(st, sd):
    st.ch_down()
    time.sleep(sec(15))
    st.kill(0)
    time.sleep(sec(15))
    st.start(0)
    st.kill(1)
    time.sleep(sec(15))
    st.start(1)
    time.sleep(sec(30))
    st.ch_up()


def a_full(st, sd):
    st.ch_down()
    t0 = time.time()
    while time.time() - t0 < sec(240):
        c = st.counters(0)
        if sd.statuses.get(503, 0) + sd.statuses.get(429, 0) > 20:
            break
        time.sleep(3)
    sd.seen_full = sd.statuses.get(503, 0) + sd.statuses.get(429, 0) > 0
    st.ch_up()



def special(name, fn):
    if not chosen(name):
        return
    print(f"--- {name}", flush=True)
    stack = Stack(name.lower(), True)
    try:
        if stack.start_ch():
            fn(stack)
    finally:
        stack.close()


def g(st):
    """G: the queue file is damaged while the collector is stopped."""
    check(st.start(0), "G: the collector is ready")
    sd = Sender(st)
    sd.start()
    time.sleep(sec(10))
    st.ch_down()
    time.sleep(sec(25))
    st.stop(0)
    held = len(sd.accepted)
    print("     the queue directory before the damage:\n" + st.volume_files(0), flush=True)
    c = st.cols[0]
    sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "for f in /v/queue/*; do head -c 200000 /dev/urandom > \"$f\"; done")
    before = set(sd.accepted)
    ok = st.start(0)
    check(not ok and not st.ready(0), "G: the collector does NOT start with a damaged queue file (it stays down, it does not make a new empty queue by itself)")
    state = sh("docker", "inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}}", c["name"]).stdout.strip()
    lg = st.logs(0, 200)
    errs = [ln for ln in lg.splitlines() if "invalid database" in ln or "file size too small" in ln or "Page expected" in ln or "failed to start" in ln]
    check(bool(errs), "G: it says why in its log (the error an operator and an alert read)")
    for ln in errs[:3]:
        print("     G ERROR AS WRITTEN: " + ln[:400], flush=True)
    print("     G container state: " + state, flush=True)
    ls = st.volume_files(0)
    check(".backup" not in ls and "damaged" not in ls and ls.count("200000") >= 1, "G: the damaged file is still there, untouched (nothing deleted, nothing moved by the collector)")
    print("     the queue directory with the damaged file:\n" + ls, flush=True)
    # the runbook: a person moves the file aside (never deletes it), the pod starts with a new empty queue
    sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "for f in /v/queue/*; do mv \"$f\" \"$f.damaged-test\"; done")
    check(st.start(0) and st.ready(0), "G: after the file is moved aside, the collector starts (a new empty queue)")
    ls2 = st.volume_files(0)
    check(".damaged-test" in ls2, "G: the moved file is still on the volume")
    print("     the queue directory after the move:\n" + ls2, flush=True)
    print("     G volume use: " + sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "du -sk /v; df -k /v | tail -1").stdout.strip().replace("\n", " | "), flush=True)
    st.ch_up()
    time.sleep(sec(20))
    sd.stop()
    settle(st, sd)
    f = figures(st, sd, "G DISK")
    after = set(sd.accepted) - before
    got = stored(st, sd.prefix)
    miss_after = sorted(after - set(got))
    check(len(after) >= 50 and not miss_after, f"G: what was accepted AFTER the restart is all stored ({len(after)} accepted, {len(miss_after)} missing)")
    print(f"     G: {f['diff']} accepted records were in the damaged file and are NOT in the table (accepted before the damage: {len(before)}; held in the file when stopped: about {held}). They are in the moved file for repair.", flush=True)
    check(f["diff"] > 0, "G: the damage really hit records (the case needs real damage)")


def h(st):
    """H: 0.1.64 (memory) -> DISK -> 0.1.64 with records on the volume -> DISK, the way back and the drain."""
    check(st.start(0), "H: DISK started")
    st.stop(0)
    st.set_variant(False)
    check(st.start(0), "H: MEMORY (0.1.64's render) started, ClickHouse up")
    sd = Sender(st)
    sd.start()
    time.sleep(sec(15))
    st.stop(0)
    st.set_variant(True)
    check(st.start(0), "H: switched to DISK, ClickHouse up")
    time.sleep(sec(15))
    st.ch_down()
    time.sleep(sec(20))
    st.stop(0)  # graceful: the persistent queue is NOT drained
    st.set_variant(False)
    check(st.start(0), "H: back to MEMORY with ClickHouse still away")
    time.sleep(sec(10))
    st.ch_up()
    time.sleep(sec(30))
    held = len(sd.accepted)
    snap = figures(st, sd, "H after the way back, before the drain")
    check(snap["diff"] > 0, f"H: the records accepted while ClickHouse was away stay on the volume and are NOT delivered by the memory variant ({snap['diff']}): this is why NOTES.txt has a drain step")
    st.stop(0)
    st.set_variant(True)
    check(st.start(0), "H: DISK again (the drain)")
    time.sleep(sec(20))
    sd.stop()
    settle(st, sd)
    f = figures(st, sd, "H after the drain")
    check(f["diff"] == 0, f"H: after the drain every accepted record is stored (difference {f['diff']})")


def cost(st):
    """The cost of fsync: 2000 requests of one small record, 40 requests of one 7.5 MB record, with fsync true and false, and the memory variant."""
    rows = []
    odd = []  # (label, sequential|parallel, kind, seconds waited, the sender's limit) of every big request that got NO HTTP answer
    refusals = []  # (label, status) of every big request that was not accepted
    for label, disk, extra in (("memory", False, ()), ("disk fsync false", True, ("--set", "auditCollector.queue.disk.fsync=false")), ("disk fsync true", True, ())):
        st.stop(0)
        st.set_variant(disk, *extra)
        sh("docker", "volume", "rm", "-f", st.cols[0]["vol"])
        sh("docker", "volume", "create", st.cols[0]["vol"])
        sh("docker", "run", "--rm", "-v", f"{st.cols[0]['vol']}:/v", "busybox", "sh", "-c", "chown 0:10001 /v && chmod 2775 /v")
        st.start(0)
        t0 = time.time()
        okc = 0
        for i in range(2000):
            okc += post(st.cols[0]["port"], body([f"COST-{RUN}-s{i}"])) == 200
        t_small = time.time() - t0
        t0 = time.time()
        okb = 0
        for i in range(40):
            t1 = time.time()
            code = post(st.cols[0]["port"], body([f"COST-{RUN}-b{i}"], 7_500_000), timeout=60)
            okb += code == 200
            if code != 200:
                refusals.append((label, code))
                if code in NETERR:
                    odd.append((label, "sequential", code, round(time.time() - t1, 1), 60))
        t_big = time.time() - t0
        # SEVERAL SENDERS AT THE SAME TIME: 20 in parallel, each 100 one-record requests and 2 requests of 7.5 MB (every accepted request waits for the disk)
        lock, cnt = threading.Lock(), {"s": 0, "b": 0}

        def par(kind):
            for i in range(100 if kind == "s" else 2):
                t2 = time.time()
                st_ = post(st.cols[0]["port"], body([f"COSTP-{RUN}-{kind}{threading.get_ident()}-{i}"], 0 if kind == "s" else 7_500_000), timeout=120)
                if st_ == 200:
                    with lock:
                        cnt[kind] += 1
                elif kind == "b":
                    with lock:
                        refusals.append((label, st_))
                        if st_ in NETERR:
                            odd.append((label, "parallel", st_, round(time.time() - t2, 1), 120))
        pt = {}
        for kind in ("s", "b"):
            t0 = time.time()
            ths = [threading.Thread(target=par, args=(kind,)) for _ in range(20)]
            [t.start() for t in ths]
            [t.join() for t in ths]
            pt[kind] = time.time() - t0
        print(f"     COST PARALLEL {label}: 20 senders x 100 one-record requests ({cnt['s']} of 2000 accepted) {pt['s']:.1f} s = {2000 / pt['s']:.0f} requests/s; 20 senders x 2 requests of 7.5 MB ({cnt['b']} of 40 accepted) {pt['b']:.1f} s", flush=True)
        rows.append((label, okc, t_small, okb, t_big))
    for label, okc, ts, okb, tb in rows:
        print(f"     COST {label}: 2000 one-record requests ({okc} accepted) {ts:.1f} s = {1000 * ts / 2000:.2f} ms each; 40 requests of 7.5 MB ({okb} accepted) {tb:.1f} s = {1000 * tb / 40:.0f} ms each", flush=True)
    # The one-record requests must all be accepted. The 7.5 MB ones (20 senders x 2 = 300 MB at once) may exceed what the queue holds: then the answer must be a refusal the sender may repeat (503 or 429), never a timeout or another status.
    check(all(r[1] == 2000 for r in rows), "COST: every one-record request of the measurement was accepted")
    for o in odd:
        print(f"     COST no answer: {o[0]}, {o[1]}: {o[2]} after {o[3]} s (the sender's limit was {o[4]} s)", flush=True)
    if odd:
        ins = sh("docker", "inspect", "-f", "restarts {{.RestartCount}} exit {{.State.ExitCode}} oom {{.State.OOMKilled}} status {{.State.Status}}", st.cols[0]["name"]).stdout.strip()
        print(f"     COST collector after the run: {ins}; last log lines:", flush=True)
        for ln in st.logs(0, 12).rpartition("\n")[0].splitlines():
            print("       " + ln[:220], flush=True)
    bad = [x for x in refusals if x[1] not in (503, 429)]
    print(f"     COST big requests refused: {len(refusals)} (statuses {sorted(set(x[1] for x in refusals), key=str)})", flush=True)
    check(not bad, f"COST: every refusal of a big request was a 503 or 429 the sender may repeat ({bad[:3]})")
    print("     fsync against a NODE crash: see NODECRASH (a container kill leaves the page cache; this case measures only the cost)", flush=True)


def small_file(cfg):
    """The file's max_size (20 MiB) below the queue size (64 MiB): the FILE limit is reached first. Only the disk variant has the extension."""
    fs = cfg["extensions"].get("file_storage")
    if fs:
        fs["max_size"] = 20 * 1048576
        # the collector refuses to start when the compaction threshold is above max_size (0.158.0: "compaction rebound needed threshold cannot be greater than max size")
        fs["compaction"].update({"rebound_needed_threshold_mib": 10, "rebound_trigger_threshold_mib": 5})


def a_full_file(st, sd):
    st.ch_down()
    t0 = time.time()
    while time.time() - t0 < sec(240):
        if sum(v for k, v in sd.statuses.items() if k != 200 and k not in NETERR) > 20:
            break
        time.sleep(3)
    print("     FILE-FULL the answers while the file was full: " + str({str(k): v for k, v in sd.statuses.items()}), flush=True)
    print("     FILE-FULL the queue directory:\n" + st.volume_files(0), flush=True)
    st.ch_up()
    check(st.ready(0), "FILE-FULL: the collector is still ready with a full file")
    odd = sorted(str(k) for k in sd.statuses if k not in (200, 429, 503, *NETERR))
    check(not odd, f"FILE-FULL: every answer is 200 or a refusal a sender repeats (429, 503, connection refused); others: {odd}")
    sd.full_file_statuses = {k: v for k, v in sd.statuses.items() if k != 200}


def nodecrash_copy(sudo, loop, img, snap):
    """Copies a SUSPENDED loop device. Returns (True, "") when the copy is what the device holds, (False, what differs) when it is not, (None, error) when a tool failed."""
    r = sudo("dd", f"if={loop}", f"of={snap}", "bs=1M", "iflag=direct", "conv=sparse", "status=none")
    if r.returncode:
        return None, "dd: " + r.stderr.strip()[-300:]
    sudo("truncate", "-s", str(pathlib.Path(img).stat().st_size), str(snap))  # conv=sparse leaves a hole at the end out of the file's length
    r = sudo("cmp", str(snap), str(img))
    return (True, "") if r.returncode == 0 else (False, r.stdout.strip()[-300:]) if r.returncode == 1 else (None, "cmp: " + r.stderr.strip()[-300:])


def nodecrash_fsck(sudo, snap, work):
    """The copy's file system after the kernel has replayed the journal: a second copy is mounted, unmounted and read by `e2fsck -fn`. Returns (clean, what was said)."""
    second, mnt = pathlib.Path(f"{work}.chk"), pathlib.Path(f"{work}.chkmnt")
    mnt.mkdir(parents=True, exist_ok=True)
    try:
        for cmd in (("cp", "--sparse=always", str(snap), str(second)), ("mount", "-o", "loop", str(second), str(mnt)), ("umount", str(mnt))):
            r = sudo(*cmd)
            if r.returncode:
                return False, f"{cmd[0]}: {r.stderr.strip()[-300:]}"
        r = sudo("e2fsck", "-fn", str(second))
        return r.returncode == 0, " | ".join((r.stdout + r.stderr).strip().splitlines()[-6:])[-600:]
    finally:
        sudo("rm", "-f", str(second))


def nodecrash():
    """NODECRASH: an accepted record survives a NODE crash (the machine keeps only what was written to its disk), with fsync on; with fsync off it does not.
    The queue directory is on an ext4 on a loop device under a device-mapper device. Under load, with ClickHouse away, at a random moment the device is
    suspended without flushing (`dmsetup suspend --noflush --nolockfs`: every write that has not reached the device stays out) and the device is copied;
    the container is killed, the copy is mounted (the journal is replayed, as after a power cut), a collector starts on it and ClickHouse comes back.
    Every record the sender saw accepted BEFORE the suspension must be stored. Rounds: 10 with fsync on, 5 as the control with fsync off.
    THE COPY is read with O_DIRECT (nodecrash_copy): the file system writes through the device-mapper device, so the loop device's own page cache can hold
    older blocks. While the device is still suspended the copy is compared with the file behind the loop device, which also shows that nothing was written
    meanwhile. A copy that differs is no state of the disk: the round says "the copy isn't valid", is counted and is done again (at most 5 in all, then red).
    A copy that is equal counts, whatever comes of it: a file system with errors after the journal's replay is red, and so is a collector that does not start.
    Not simulated: the write cache inside a disk (what the file system handed to the device counts as written)."""
    if not chosen("NODECRASH"):
        return
    print("--- NODECRASH", flush=True)
    tools = sh("sh", "-c", "command -v dmsetup && command -v losetup && command -v mkfs.ext4 && command -v e2fsck && command -v cmp >/dev/null && sudo -n true && sudo modprobe dm_mod; echo $?").stdout.strip().endswith("0")
    if not tools:
        check(False, "NODECRASH: NOT MEASURED, dmsetup / losetup / mkfs.ext4 / e2fsck / cmp / sudo are not there")
        return
    base = pathlib.Path(tempfile.mkdtemp(prefix="adq-nc-"))

    def sudo(*a):
        return sh("sudo", "-n", *a)

    def attach(img, name, mnt):
        loop = sudo("losetup", "-f", "--show", str(img)).stdout.strip()
        sectors = sudo("blockdev", "--getsz", loop).stdout.strip()
        r1 = sudo("dmsetup", "create", name, "--table", f"0 {sectors} linear {loop} 0")
        mnt.mkdir(parents=True, exist_ok=True)
        r2 = sudo("mount", f"/dev/mapper/{name}", str(mnt))
        return loop, r1.returncode == 0 and r2.returncode == 0

    def detach(loop, name, mnt):
        sudo("umount", "-l", str(mnt))
        sudo("dmsetup", "remove", "-f", name)
        sudo("losetup", "-d", loop)

    for fsync, rounds in ((True, 10), (False, 5)):
        diff_rounds, total_diff, total_acc, notstart, invalid, attempt, done = 0, 0, 0, 0, 0, 0, 0
        while done < rounds and invalid <= 5:
            tag = f"{'on' if fsync else 'off'}{attempt}"
            attempt += 1
            done += 1  # taken back below when the copy isn't valid
            name = f"adqnc{os.getpid()}{tag}"
            img, snap = base / f"{tag}.img", base / f"{tag}.snap"
            sh("truncate", "-s", "1G", str(img))
            sudo("mkfs.ext4", "-q", "-F", str(img))
            mnt = base / f"m-{tag}"
            loop, ok = attach(img, name, mnt)
            if not ok:
                check(False, f"NODECRASH {tag}: the device and the file system could not be set up")
                detach(loop, name, mnt)
                continue
            sudo("chown", "0:10001", str(mnt)); sudo("chmod", "2775", str(mnt))
            stack = Stack(f"nc{tag}", True, 1, ("--set", "auditCollector.queue.disk.queueBytes=33554432", "--set", f"auditCollector.queue.disk.fsync={'true' if fsync else 'false'}"))
            stack.cols[0]["vol"] = str(mnt)
            loop2 = name2 = mnt2 = None
            try:
                if not stack.start_ch() or not stack.start(0):
                    check(False, f"NODECRASH {tag}: the collector is ready")
                    continue
                stack.ch_down()
                sd = Sender(stack, rate=60, size=0, prefix=f"N{tag}")
                sd.start()
                time.sleep(random.uniform(8, 25))
                acc = set(sd.accepted)
                cut = sudo("dmsetup", "suspend", "--noflush", "--nolockfs", name)
                same, why = nodecrash_copy(sudo, loop, img, snap) if cut.returncode == 0 else (None, "dmsetup suspend: " + cut.stderr.strip()[-300:])
                sudo("dmsetup", "resume", name)  # the copy is the power cut; resume BEFORE the kill, or docker kill waits for a process stuck in disk I/O
                stack.kill(0)
                sd.abandon = True
                sd.stop()
                detach(loop, name, mnt)
                if same is None:
                    check(False, f"NODECRASH {tag}: the device could not be copied: {why}")
                    continue
                if not same:
                    invalid += 1
                    done -= 1
                    print(f"     NODECRASH {tag}: the copy isn't valid ({why}); the round is done again (number {invalid})", flush=True)
                    continue
                clean, said = nodecrash_fsck(sudo, snap, base / tag)
                print(f"     NODECRASH {tag}: the copy equals the device; e2fsck after the journal's replay: {'clean' if clean else 'ERRORS'}", flush=True)
                check(clean, f"NODECRASH {tag}: the file system of an exact copy is clean after the journal's replay" + ("" if clean else f": {said}"))
                sudo("chown", f"{os.getuid()}", str(snap))
                name2 = name + "r"; mnt2 = base / f"r-{tag}"
                loop2, ok2 = attach(snap, name2, mnt2)
                stack.cols[0]["vol"] = str(mnt2)
                started = ok2 and stack.start(0)
                if not started:
                    notstart += 1
                    print(f"     NODECRASH {tag}: the collector did NOT start on the copy: {[l[:200] for l in stack.logs(0, 40).splitlines() if 'rror' in l or 'invalid' in l or 'anic' in l][:3]}", flush=True)
                    continue
                stack.ch_up()
                end = time.time() + 180
                miss = set(acc)
                while time.time() < end and miss:
                    miss = acc - set(stored(stack, sd.prefix))
                    if miss:
                        time.sleep(5)
                total_diff += len(miss); total_acc += len(acc); diff_rounds += 1 if miss else 0
                print(f"     NODECRASH {tag} fsync {'on' if fsync else 'off'}: accepted before the crash {len(acc)}, missing afterwards {len(miss)}", flush=True)
            finally:
                stack.close()
                if loop2:
                    detach(loop2, name2, mnt2)
                sh("rm", "-f", str(img), str(snap))
        print(f"     NODECRASH fsync {'on' if fsync else 'off'}: {done} rounds, {invalid} more done again because the copy wasn't valid, {diff_rounds} with missing records, {total_diff} of {total_acc} accepted records missing, the collector did not start {notstart} times", flush=True)
        check(done == rounds and invalid <= 5, f"NODECRASH fsync {'on' if fsync else 'off'}: all {rounds} rounds had a valid copy ({done} done, {invalid} copies not valid)")
        if fsync:
            check(total_acc > 0 and total_diff == 0 and notstart == 0, f"NODECRASH fsync on: no accepted record missing after a node crash ({total_diff} of {total_acc}; {notstart} did not start)")
        else:
            check(total_diff > 0, f"NODECRASH fsync off (the control): the test sees a difference ({total_diff} of {total_acc}); a control with no difference proves nothing")


def big_file(cfg):
    """RATIO: the file's limit far above anything the queue can reach, so only the queue's own limit refuses."""
    fs = cfg["extensions"].get("file_storage")
    if fs:
        fs["max_size"] = 2 * 1024 ** 3


def ratio(_unused=None):
    """RATIO: how big is the queue FILE when the queue (32 MiB of requests, ClickHouse away) has just refused? bbolt works in 4 KiB pages, so small requests
    take more room than their bytes. Printed per request size: file size / queue bytes. The chart's rule is file limit = 3 x queueBytes: the largest ratio must stay below 3."""
    if not chosen("RATIO"):
        return
    print("--- RATIO", flush=True)
    worst = 0.0
    for size in (300, 2100, 4200, 20000, 1000000):
        stack = Stack(f"ratio{size}", True, 1, ("--set", "auditCollector.queue.disk.queueBytes=33554432"), None, big_file)
        try:
            if not stack.start_ch() or not stack.start(0):
                check(False, f"RATIO {size}: the collector is ready")
                continue
            stack.ch_down()
            time.sleep(sec(5))
            stop, lock, n = threading.Event(), threading.Lock(), {"ok": 0, "ref": 0, "other": 0, "i": 0}

            def worker():
                while not stop.is_set():
                    with lock:
                        n["i"] += 1
                        rid = f"r{size}-{n['i']}"
                    st = post(stack.cols[0]["port"], body([rid], size), timeout=20)
                    with lock:
                        if st == 200:
                            n["ok"] += 1
                        elif st in (429, 503):
                            n["ref"] += 1
                            if n["ref"] >= 5:
                                stop.set()
                        else:
                            n["other"] += 1
            ths = [threading.Thread(target=worker, daemon=True) for _ in range(16)]
            for t in ths:
                t.start()
            t0 = time.time()
            while not stop.is_set() and time.time() - t0 < sec(480):
                time.sleep(2)
            stop.set()
            for t in ths:
                t.join(timeout=30)
            time.sleep(sec(3))
            qb = stack.counters(0).get("otelcol_exporter_queue_size", 0)
            sizes = [int(ln.split()[4]) for ln in stack.volume_files(0).splitlines() if ln.startswith("-") and len(ln.split()) >= 9 and ".backup" not in ln]
            f = max(sizes) if sizes else 0
            r = f / qb if qb else 0.0
            worst = max(worst, r)
            print(f"     RATIO request {size} B: accepted {n['ok']}, refused {n['ref']}, other answers {n['other']}, queue {int(qb)} bytes, file {f} bytes, file / queue = {r:.2f}", flush=True)
            check(n["ref"] >= 5 and qb > 0, f"RATIO {size}: the queue was filled to its first refusal")
        finally:
            stack.close()
    print(f"     RATIO the largest file / queue: {worst:.2f} (the chart plans 3.00)", flush=True)
    check(0 < worst < 3.0, f"RATIO: the file stays below 3 x the queue ({worst:.2f})")


def main():
    pre = sh("docker", "version")
    if pre.returncode:
        raise SystemExit("docker is needed")
    scenario("A", a_outage90_replace, True)
    scenario("B", a_outage7, False)
    scenario("C", a_replace_up, False)
    scenario("D", a_hardkill_outage, True)
    scenario("HARDKILL-UP", a_hardkill_up, False)
    scenario("E", a_two, True, n=2)
    scenario("F", a_full, False, must_refuse=True, size=200_000, rate=40, extra=("--set", "auditCollector.queue.disk.queueBytes=33554432"))
    scenario("FILE-FULL", a_full_file, False, must_refuse=True, size=200_000, rate=40, mut=small_file,
             extra=("--set", "auditCollector.queue.disk.queueBytes=67108864"))
    ratio()
    nodecrash()
    special("G", g)
    special("H", h)
    special("COST", cost)
    unknown = [s for s in ONLY if s not in CASES]
    if unknown:
        check(False, f"ONLY names cases that do not exist: {', '.join(unknown)} (there are {', '.join(CASES)})")
    print()
    print("figures above are the evidence; FAIL lines name the case.", flush=True)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
