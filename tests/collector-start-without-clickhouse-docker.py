#!/usr/bin/env python3
"""The collectors start without ClickHouse, wait for it, and deliver everything exactly once (otel-collector-daemonset 0.1.64 and siblings).

The ClickHouse exporters of the collector charts run with create_schema false: the tables come from krateo-observability's schema Job. This test runs
the REAL contrib 0.167.0 collector with the chart's own exporters (which batch by themselves: no batch processor stands in front), memory limiter and receiver limits (unchanged but for the endpoint, the login and
the file paths), the chart's own file log receiver and the chart's own processor transform/event-name, against a real ClickHouse 26.10.3.7.

  0. CONTROL. The same collector with create_schema true exits when ClickHouse is not there (the failure this change removes).
  1. OUTAGE. The collector starts with NO ClickHouse (its name does not resolve, as in the DNS timeout that restarted a collector). It is ready, and stays
     running. For OUTAGE_S seconds (default 420, longer than the 300 s the exporters used to retry) a steady trickle (one file log line, one OTLP audit
     record, one metric point and one span a second) and, from the second minute, a flood (OTLP audit records in large requests from several clients, then a
     file with 100000 lines) go in. The clients behave like an SDK: a refusal or a timeout is sent again (for up to 25 minutes), an accepted request is never sent again. Then
     ClickHouse starts and the chart's schema Job (its own script) makes the tables. EVERY id the clients had accepted, file lines included, must be in its
     table exactly once; the audit table must hold none of the event records (a record whose event_name is "audit" and has no attribute stays in otel_logs,
     where transform/event-name gives it the attribute event.name). During the flood the collector's memory (docker stats) stays under its limit, it is
     never OOM-killed, and no client call times out. NO BATCH PROCESSOR stands in front of the exporters (the exporters batch); the audit queue (16 MiB) is
     driven past full: the flood must be REFUSED (503 or 429, a status a sender repeats), refusals must be seen (otherwise the queue was never full), every
     record the audit queue could not take must have been answered with a refusal (enqueue_failed against the receiver's refusals and the clients' own
     count), and nothing a client was told was accepted may be missing afterwards. Also in the run: one audit record of 1 MB and file lines of 16 kB.
  2. NEW INSTALLATION. ClickHouse is up but EMPTY; the collector starts first; the Job runs INSTALL_S seconds later (default 360, longer than 300 s).
     Same trickle, same exact counts.
  3. The cluster collector's image (core v0.118.0, a different exporter): `validate` accepts the chart's configuration (queue keys of that core), without the
     receivers that read the Kubernetes API (they need a real API server; said so in the output). Its queue counts requests (600), so no request can be larger
     than it, and it keeps its batch processor.

Run: python3 tests/collector-start-without-clickhouse-docker.py [repo-root]    OUTAGE_S=60 INSTALL_S=60 for a smoke run.
Exit 0 = every check passed. Needs docker, helm, python3-yaml; pulls the collector images and clickhouse/clickhouse-server:26.10.3.7."""
import copy
import json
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
# The release before the tables moved to the schema Job: otel-collector-daemonset 0.1.63, krateo-observability 0.1.121. A fixed commit, not the
# merge base with main: after the merge that is this change itself. Read from history, so the checkout needs fetch-depth 0.
BASE_SHA = "6d12d818cfcce8ac172a9ee67fe14cbdf942a428"
sys.path.insert(0, str(ROOT / "tests"))
import chart_schema  # noqa: E402

CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
OUTAGE_S = int(os.environ.get("OUTAGE_S", "420"))
INSTALL_S = int(os.environ.get("INSTALL_S", "360"))
RUN = uuid.uuid4().hex[:8]
PID = os.getpid()
failures = []
HALT = threading.Event()  # set when a phase ends, however it ends: the clients stop sending and the run ends as it is


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def sh(*cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(list(cmd), **kw)


def relay_of(chart, *args):
    r = sh("helm", "template", "t", str(ROOT / "charts" / chart), *args)
    if r.returncode != 0:
        raise SystemExit(f"helm template {chart} failed: {r.stderr[-300:]}")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}))
    img = None
    for d in docs:
        if d["kind"] in ("Deployment", "DaemonSet"):
            img = d["spec"]["template"]["spec"]["containers"][0]["image"]
    return yaml.safe_load(cm["data"]["relay"]), img


def collector_config(create_schema, endpoint):
    """The chart's exporters (they batch themselves), memory limiter, request limit, file log receiver and transform/event-name; our pipelines around them, with NO batch processor, as the chart's."""
    ds, image = relay_of("otel-collector-daemonset")
    ts, _ = relay_of("otel-collector-tailsampling")
    ex = {n: copy.deepcopy(ds["exporters"][n]) for n in ("clickhouse", "clickhouse/audit", "clickhouse/metrics")}
    ex["clickhouse/traces"] = copy.deepcopy(ts["exporters"]["clickhouse"])
    for e in ex.values():
        e["endpoint"] = endpoint
        e["username"], e["password"] = "default", ""
        e["create_schema"] = create_schema
    # the chart's value, kept: the retry horizon and the queue. (Not rewritten here: this is what is proven.)
    fl = copy.deepcopy(ds["receivers"]["filelog"])
    procs = {"memory_limiter": copy.deepcopy(ds["processors"]["memory_limiter"]),
             "filter/audit-only": copy.deepcopy(ds["processors"]["filter/audit-only"]),
             "transform/event-name": copy.deepcopy(ds["processors"]["transform/event-name"]),
             # only the event records enter otel_logs from OTLP here, so the audit records of the trickle do not
             "filter/events-only": {"error_mode": "ignore", "logs": {"log_record": ['attributes["test.kind"] != "evt"']}}}
    cfg = {
        "extensions": {"file_storage": {"directory": "/var/lib/otelcol"}, "health_check": {"endpoint": "0.0.0.0:13133"}},
        "receivers": {"filelog": fl, "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318",
                                                                      "max_request_body_size": ds["receivers"]["otlp"]["protocols"]["http"]["max_request_body_size"]}}}},
        "processors": procs,
        "exporters": ex,
        "service": {
            "extensions": ["health_check", "file_storage"],
            "telemetry": {"metrics": {"readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
            "pipelines": {
                "logs": {"receivers": ["filelog"], "processors": ["memory_limiter"], "exporters": ["clickhouse"]},
                "logs/events": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/events-only", "transform/event-name"], "exporters": ["clickhouse"]},
                "logs/audit": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/audit-only"], "exporters": ["clickhouse/audit"]},
                "metrics": {"receivers": ["otlp"], "processors": ["memory_limiter"], "exporters": ["clickhouse/metrics"]},
                "traces": {"receivers": ["otlp"], "processors": ["memory_limiter"], "exporters": ["clickhouse/traces"]},
            },
        },
    }
    return cfg, image


class Rig:
    def __init__(self, tag):
        self.tag = tag
        self.net = f"cswc-{tag}-{PID}"
        self.work = pathlib.Path(tempfile.mkdtemp(prefix=f"cswc-{tag}-"))
        os.chmod(self.work, 0o755)
        for d in ("logs/ns_pod_uid/ctr", "state"):
            (self.work / d).mkdir(parents=True)
        for d in (self.work / "logs", self.work / "logs/ns_pod_uid", self.work / "logs/ns_pod_uid/ctr", self.work / "state"):
            os.chmod(d, 0o777)
        self.ch = f"cswc-ch-{tag}-{PID}"
        self.col = f"cswc-col-{tag}-{PID}"
        self.alias = f"chtest-{tag}"
        self.port = None
        self.metrics_port = None
        sh("docker", "network", "create", self.net)

    def start_ch(self):
        sh("docker", "run", "-d", "--name", self.ch, "--network", self.net, "--network-alias", self.alias, "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", CH_IMAGE, check=True)
        for _ in range(120):
            if self.q("SELECT 1").strip() == "1":
                return True
            time.sleep(1)
        return False

    def q(self, sql):
        r = sh("docker", "exec", self.ch, "clickhouse-client", "-q", sql, "--format", "TSV")
        return r.stdout if r.returncode == 0 else ""

    def start_collector(self, cfg, image, name=None, detach=True):
        path = self.work / "otel.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False))
        os.chmod(path, 0o644)
        cname = name or self.col

        def run(port, health, metrics):
            self.port, self.health, self.metrics_port = port, health, metrics
            cmd = ["docker", "run", "-d", "--name", cname, "--network", self.net, "--memory", "512m", "--memory-swap", "512m", "--cpus", "0.5",
                   "-p", f"127.0.0.1:{port}:4318", "-p", f"127.0.0.1:{health}:13133", "-p", f"127.0.0.1:{metrics}:8888",
                   "-v", f"{self.work}/otel.yaml:/cfg/otel.yaml:ro", "-v", f"{self.work}/logs:/var/log/pods", "-v", f"{self.work}/state:/var/lib/otelcol",
                   image, "--config=/cfg/otel.yaml"]
            return sh(*cmd)
        # a port taken between the draw and docker's bind is the only failure that is repeated, with new ports; the container that was created and could not start is removed first
        return run_with_ports(run, ports=3, cleanup=lambda *_: sh("docker", "rm", "-f", cname))

    def status(self, name=None):
        r = sh("docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.RestartCount}}", name or self.col)
        return r.stdout.split() if r.returncode == 0 else ["gone", "-1", "?", "?"]

    def ready(self):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.health}/", timeout=3) as r:
                return r.status == 200
        except Exception:
            return False

    def counters(self):
        out = {}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.metrics_port}/metrics", timeout=5) as r:
                for ln in r.read().decode().splitlines():
                    if ln.startswith(("otelcol_receiver_refused", "otelcol_receiver_accepted", "otelcol_exporter_send_failed", "otelcol_exporter_enqueue_failed")):
                        k, _, v = ln.rpartition(" ")
                        out[k] = out.get(k, 0) + float(v)
        except Exception as e:
            out["error"] = str(e)
        return out

    def logs(self, tail=40):
        return sh("docker", "logs", "--tail", str(tail), self.col).stderr[-2500:]

    def close(self):
        for n in (self.col, self.ch):
            sh("docker", "rm", "-f", n)
        sh("docker", "network", "rm", self.net)
        sh("docker", "run", "--rm", "-v", f"{self.work}:/w", "busybox", "rm", "-rf", "/w/logs", "/w/state")  # the collector wrote as another user
        for p in sorted(self.work.rglob("*"), reverse=True):
            try:
                p.unlink() if p.is_file() else p.rmdir()
            except OSError:
                pass
        try:
            self.work.rmdir()
        except OSError:
            pass


def csum(counters, name, label=None):
    """Sum of the series whose metric name starts with `name` (the _total suffix included or not) and whose labels contain `label`."""
    return sum(v for k, v in counters.items() if k.startswith(name) and (label is None or label in k) and k != "error")


from free_ports import free_port, run_with_ports  # noqa: E402  (tests take their ports from one helper)


# ---------------------------------------------------------------------------------------------------- the clients --
def post(port, path, body, timeout):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return "timeout"


def kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def logs_body(records, kind):
    """records: [(id, attributes dict, event_name)]"""
    out = []
    now = time.time_ns()
    for i, (rid, attrs, ev) in enumerate(records):
        lr = {"timeUnixNano": str(now + i), "severityText": "INFO", "body": {"stringValue": attrs.get("_body", rid)},
              "attributes": [kv("test.id", rid), kv("test.kind", attrs.get("_kind", kind))] + [kv(k, v) for k, v in attrs.items() if not k.startswith("_")]}
        if ev:
            lr["eventName"] = ev
        out.append(lr)
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", f"cswc-{RUN}")]}, "scopeLogs": [{"scope": {"name": "cswc"}, "logRecords": out}]}]}


class Client:
    """Like an SDK exporter: an accepted request is never sent again; a refusal or a timeout is sent again after a pause, up to TRIES times."""
    TRIES = 1500  # a refused request waits for ClickHouse to come back (up to 25 minutes here), like an SDK with a long retry horizon

    def __init__(self, rig):
        self.rig, self.lock = rig, threading.Lock()
        self.accepted = {"audit": set(), "event": set(), "metric": set(), "trace": set(), "flood": set(), "floodevt": set()}
        self.outcomes = {"ok": 0, "refused": 0, "timeout": 0, "gave_up": 0}
        self.statuses = {}  # HTTP status -> answers
        self.refused_log_records = 0  # log records in the requests that were refused (each is sent again)
        self.file_n = 0
        self.wide_n = 0
        self.zline = False

    def send(self, path, body, timeout=15, n_records=1):
        for _ in range(self.TRIES):
            if HALT.is_set():
                return False
            st = post(self.rig.port, path, body, timeout)
            with self.lock:
                self.outcomes["ok" if st == 200 else "timeout" if st == "timeout" else "refused"] += 1
                self.statuses[st] = self.statuses.get(st, 0) + 1
                if st not in (200, "timeout") and path == "/v1/logs":
                    self.refused_log_records += n_records
            if st == 200:
                return True
            if st == 413:  # a sender does not repeat this one: the limit, not the queue, said no
                break
            time.sleep(1)
        with self.lock:
            self.outcomes["gave_up"] += 1
        return False

    def trickle_once(self, n):
        rid = lambda p: f"{p}-{RUN}-{n}"
        now = time.time_ns()
        if self.send("/v1/logs", logs_body([(rid("A"), {"event.name": "audit"}, None)], "aud")):
            with self.lock:
                self.accepted["audit"].add(rid("A"))
        if n == 5:  # ONE record of 1 MB: larger than any batch the exporter builds from small ones, far below the request limit and the queue
            big = f"A-{RUN}-big"
            if self.send("/v1/logs", logs_body([(big, {"event.name": "audit", "_body": "b" * 1_000_000}, None)], "aud")):
                with self.lock:
                    self.accepted["audit"].add(big)
        if n == 7:  # the largest audit record (121 kB as JSON), alone, and 64 of them in one request (what the audit library sends at most)
            one = f"A-{RUN}-r121"
            if self.send("/v1/logs", logs_body([(one, {"event.name": "audit", "_body": "r" * 121000}, None)], "aud")):
                with self.lock:
                    self.accepted["audit"].add(one)
            recs = [(f"A-{RUN}-r64-{i}", {"event.name": "audit", "_body": "r" * 121000}, None) for i in range(64)]
            if self.send("/v1/logs", logs_body(recs, "aud"), n_records=64):
                with self.lock:
                    self.accepted["audit"].update(r[0] for r in recs)
        if n == 9:  # a request near the limit made of ordinary records (2.7 kB each, 2500 of them: about 7.3 MB)
            recs = [(f"A-{RUN}-m8-{i}", {"event.name": "audit", "_body": "m" * 2700}, None) for i in range(2500)]
            if self.send("/v1/logs", logs_body(recs, "aud"), n_records=2500):
                with self.lock:
                    self.accepted["audit"].update(r[0] for r in recs)
        if n == 15:  # a file line of 2 MiB: cut by the receiver (1 MiB) and the merge cap (128 KiB), never dropped
            with open(self.rig.work / "logs/ns_pod_uid/ctr/0.log", "a") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.{now % 10**9:09d}Z stdout F FZ-{RUN}-{n} {'q' * 2097152}\n")
            self.zline = True
        if n % 10 == 0:  # an event record: event_name "audit" and NO attribute
            if self.send("/v1/logs", logs_body([(rid("E"), {}, "audit")], "evt")):
                with self.lock:
                    self.accepted["event"].add(rid("E"))
        if self.send("/v1/metrics", {"resourceMetrics": [{"resource": {"attributes": [kv("service.name", f"cswc-{RUN}")]}, "scopeMetrics": [{"metrics": [
                {"name": "cswc.gauge", "gauge": {"dataPoints": [{"timeUnixNano": str(now), "asDouble": float(n), "attributes": [kv("test.id", rid("M"))]}]}}]}]}]}):
            with self.lock:
                self.accepted["metric"].add(rid("M"))
        sid = f"{n:016x}"
        if self.send("/v1/traces", {"resourceSpans": [{"resource": {"attributes": [kv("service.name", f"cswc-{RUN}")]}, "scopeSpans": [{"spans": [{
                "traceId": uuid.uuid4().hex, "spanId": sid, "name": "cswc", "kind": 1, "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000),
                "attributes": [kv("test.id", rid("T"))]}]}]}]}):
            with self.lock:
                self.accepted["trace"].add(rid("T"))
        # one file log line (written once; the receiver reads the file, nothing is sent again)
        with open(self.rig.work / "logs/ns_pod_uid/ctr/0.log", "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.{now % 10**9:09d}Z stdout F F-{RUN}-{n}\n")
        if n % 5 == 0:  # a wide line: 16 kB, ten times what a log line usually is
            with open(self.rig.work / "logs/ns_pod_uid/ctr/0.log", "a") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.{now % 10**9:09d}Z stdout F FW-{RUN}-{n} {'w' * 16000}\n")
            with self.lock:
                self.wide_n += 1
        with self.lock:
            self.file_n = max(self.file_n, n)

    def flood(self, seconds, threads=6, per_request=1500, body_bytes=2000):
        end = time.time() + seconds
        counter = [0]

        def worker(t):
            seq = 0
            while time.time() < end:
                recs = [(f"FL-{RUN}-{t}-{seq}-{i}", {"event.name": "audit", "_body": "x" * body_bytes}, None) for i in range(per_request)]
                # one event record rides along: it goes to otel_logs (another pipeline, another queue) while the rest goes to the audit queue, so a
                # request the audit queue refuses and sends again stores this one twice. Counted, not judged.
                ev = (f"FE-{RUN}-{t}-{seq}", {"_kind": "evt"}, "audit")
                if self.send("/v1/logs", logs_body(recs + [ev], "flood"), timeout=15, n_records=per_request + 1):
                    with self.lock:
                        self.accepted["flood"].update(r[0] for r in recs)
                        self.accepted["floodevt"].add(ev[0])
                seq += 1
                counter[0] += 1
        ts = [threading.Thread(target=worker, args=(t,), daemon=True) for t in range(threads)]
        [t.start() for t in ts]
        return ts

    def file_flood(self, lines=100000):
        with open(self.rig.work / "logs/ns_pod_uid/ctr/0.log", "a") as f:
            for i in range(lines):
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.{i:09d}Z stdout F FF-{RUN}-{i} {'y' * 100}\n")
        return lines


def sample_memory(rig, stop, peak):
    while not stop.is_set():
        r = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", rig.col)
        try:
            used = r.stdout.split("/")[0].strip()
            n = float(used.rstrip("MiBGiKk")) * (1024 if used.endswith("GiB") else 1 if used.endswith("MiB") else 1 / 1024)
            peak[0] = max(peak[0], n)
        except Exception:
            pass
        stop.wait(2)


# --------------------------------------------------------------------------------------------------- the counting --
def count_ids(rig, table, col, prefix, expected_ids):
    """(missing, duplicated, extra) for the ids the clients were told were accepted."""
    out = rig.q(f"SELECT {col}, count() FROM {table} WHERE {col} LIKE '{prefix}-{RUN}-%' GROUP BY {col} FORMAT TSV")
    got = {}
    for ln in out.splitlines():
        k, _, v = ln.partition("\t")
        got[k] = int(v)
    missing = sorted(expected_ids - set(got))
    dups = {k: v for k, v in got.items() if v > 1}
    extra = sorted(set(got) - expected_ids)
    return missing, dups, extra


def wait_for_all(rig, client, expected_files, secs=600):
    end = time.time() + secs
    while time.time() < end:
        n = int(rig.q(f"SELECT count() FROM otel_logs WHERE Body LIKE 'F-{RUN}-%'").strip() or 0)
        a = int(rig.q(f"SELECT count() FROM krateo_audit WHERE LogAttributes['test.id'] LIKE 'A-{RUN}-%' OR LogAttributes['test.id'] LIKE 'FL-{RUN}-%'").strip() or 0)
        if n >= expected_files and a >= len(client.accepted["audit"]) + len(client.accepted["flood"]):
            time.sleep(20)  # a duplicate would arrive late: look again
            return
        time.sleep(10)


def verify(rig, client, files_expected, flood_files=0, event_attr=True):
    wait_for_all(rig, client, files_expected + flood_files)
    # file lines: the trickle (F) and the flood file (FF)
    exp_f = {f"F-{RUN}-{i}" for i in range(1, client.file_n + 1)}
    out = rig.q(f"SELECT Body, count() FROM otel_logs WHERE Body LIKE 'F-{RUN}-%' GROUP BY Body FORMAT TSV")
    got = {l.split("\t")[0]: int(l.split("\t")[1]) for l in out.splitlines() if "\t" in l}
    miss, dups = sorted(exp_f - set(got)), {k: v for k, v in got.items() if v > 1}
    check(len(exp_f) >= 30 and not miss and not dups and len(got) == len(exp_f), f"file log lines: {len(exp_f)} written, {len(got)} stored, {len(miss)} missing, {len(dups)} twice {miss[:3]} {list(dups)[:3]}")
    nw = int(rig.q(f"SELECT count() FROM otel_logs WHERE Body LIKE 'FW-{RUN}-%' AND length(Body) > 16000").strip() or 0)
    uw = int(rig.q(f"SELECT uniqExact(Body) FROM otel_logs WHERE Body LIKE 'FW-{RUN}-%' AND length(Body) > 16000").strip() or 0)
    check(client.wide_n > 0 and nw == client.wide_n and uw == client.wide_n, f"the 16 kB file lines: {client.wide_n} written, {nw} stored whole, {uw} different")
    if client.zline:
        # every q written (2 MiB) must be stored: in the first piece (after its prefix) and in the pieces the cut leaves, which start with q
        qn = int(rig.q(f"SELECT sum(countSubstrings(Body, 'q')) FROM otel_logs WHERE Body LIKE 'FZ-{RUN}-%' OR match(Body, '^q+$')").strip() or 0)
        check(qn == 2097152, f"the 2 MiB file line is cut, not dropped: {qn} of 2097152 characters stored")
    fe = rig.q(f"SELECT count(), uniqExact(LogAttributes['test.id']) FROM otel_logs WHERE LogAttributes['test.id'] LIKE 'FE-{RUN}-%'").strip().split("\t")
    if len(fe) == 2 and client.accepted["floodevt"]:
        miss = len(client.accepted["floodevt"]) - int(fe[1])
        check(miss == 0, f"the event records that rode along with the flood: {len(client.accepted['floodevt'])} accepted, {miss} missing")
        ad = rig.q("SELECT count() - uniqExact(LogAttributes['test.id']) FROM krateo_audit").strip() or "0"
        print(f"     DUPLICATES (a figure, no pass or fail): otel_logs holds {int(fe[0]) - int(fe[1])} extra rows of {fe[1]} event records that rode along with "
              f"refused flood requests; krateo_audit holds {ad} extra rows", flush=True)
    if flood_files:
        n = int(rig.q(f"SELECT count() FROM otel_logs WHERE Body LIKE 'FF-{RUN}-%'").strip() or 0)
        u = int(rig.q(f"SELECT uniqExact(Body) FROM otel_logs WHERE Body LIKE 'FF-{RUN}-%'").strip() or 0)
        check(n == flood_files and u == flood_files, f"the flood file: {flood_files} lines written, {n} stored, {u} different")
    for kind, table, col, prefix in (("audit", "krateo_audit", "LogAttributes['test.id']", "A"), ("flood", "krateo_audit", "LogAttributes['test.id']", "FL"),
                                     ("event", "otel_logs", "LogAttributes['test.id']", "E"), ("metric", "otel_metrics_gauge", "Attributes['test.id']", "M"),
                                     ("trace", "otel_traces", "SpanAttributes['test.id']", "T")):
        # A pass over zero records proves nothing: each kind must have had a minimum accepted (flood: at least one request from each of the 6 clients).
        floor = {"flood": 6 * 1500 if flood_files else 0, "floodevt": 6 if flood_files else 0, "audit": 30, "event": 3, "metric": 30, "trace": 30}[kind]
        check(len(client.accepted[kind]) >= floor, f"{kind}: at least {floor} accepted for the count to mean anything ({len(client.accepted[kind])})")
        miss, dups, extra = count_ids(rig, table, col, prefix, client.accepted[kind])
        check(not miss and not dups and not extra,
              f"{kind}: {len(client.accepted[kind])} accepted, {len(miss)} missing, {len(dups)} stored twice, {len(extra)} not accepted but stored {miss[:2]} {list(dups)[:2]}")
    if not event_attr:  # records that went through a collector before 0.1.64 (no transform/event-name) have no such attribute
        return
    ev_attr = rig.q(f"SELECT count() FROM otel_logs WHERE LogAttributes['test.id'] LIKE 'E-{RUN}-%' AND LogAttributes['event.name'] = 'audit'").strip()
    check(ev_attr == str(len(client.accepted["event"])) and client.accepted["event"], f"every event record (event_name audit, no attribute) is in otel_logs with the attribute event.name ({ev_attr} of {len(client.accepted['event'])})")
    in_audit = rig.q(f"SELECT count() FROM krateo_audit WHERE LogAttributes['test.id'] LIKE 'E-{RUN}-%'").strip()
    check(in_audit == "0", f"no event record reached krateo_audit through its event name alone ({in_audit})")


def relay_from(root, chart):
    r = sh("helm", "template", "t", str(root / "charts" / chart))
    if r.returncode != 0:
        raise SystemExit(f"helm template {chart} (base) failed: {r.stderr[-300:]}")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}))
    img = next(d["spec"]["template"]["spec"]["containers"][0]["image"] for d in docs if d["kind"] in ("Deployment", "DaemonSet"))
    return yaml.safe_load(cm["data"]["relay"]), img


def old_collector_config(oldroot, endpoint):
    """The collector of the BASE revision (before this change): its own exporters with create_schema true, its batch processor, no transform/event-name."""
    ds, image = relay_from(oldroot, "otel-collector-daemonset")
    ts, _ = relay_from(oldroot, "otel-collector-tailsampling")
    ex = {n: copy.deepcopy(ds["exporters"][n]) for n in ("clickhouse", "clickhouse/audit", "clickhouse/metrics")}
    ex["clickhouse/traces"] = copy.deepcopy(ts["exporters"]["clickhouse"])
    for e in ex.values():
        e["endpoint"] = endpoint
        e["username"], e["password"] = "default", ""
    procs = {"memory_limiter": copy.deepcopy(ds["processors"]["memory_limiter"]), "batch": copy.deepcopy(ds["processors"]["batch"]),
             "filter/audit-only": copy.deepcopy(ds["processors"]["filter/audit-only"]),
             "filter/events-only": {"error_mode": "ignore", "logs": {"log_record": ['attributes["test.kind"] != "evt"']}}}
    cfg = {"extensions": {"file_storage": {"directory": "/var/lib/otelcol"}, "health_check": {"endpoint": "0.0.0.0:13133"}},
           "receivers": {"filelog": copy.deepcopy(ds["receivers"]["filelog"]), "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
           "processors": procs, "exporters": ex,
           "service": {"extensions": ["health_check", "file_storage"],
                       "telemetry": {"metrics": {"readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                       "pipelines": {
                           "logs": {"receivers": ["filelog"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse"]},
                           "logs/events": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/events-only", "batch"], "exporters": ["clickhouse"]},
                           "logs/audit": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/audit-only", "batch"], "exporters": ["clickhouse/audit"]},
                           "metrics": {"receivers": ["otlp"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse/metrics"]},
                           "traces": {"receivers": ["otlp"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse/traces"]}}}}
    return cfg, image


def schema_snapshot(rig):
    return (rig.q("SELECT name, engine, create_table_query FROM system.tables WHERE database = 'default' ORDER BY name"),
            rig.q("SELECT table, name, type FROM system.columns WHERE database = 'default' ORDER BY table, position"))


def phase_twostep():
    """The order installer takes: krateo-observability 0.1.122 first, the collectors later (a day apart), never both in one step."""
    print("--- 5. the two steps: 0.1.122's tables with the BASE collectors, then the new collectors, then back")
    rig = Rig("two")
    stop = threading.Event()
    try:
        base_sha = os.environ.get("BASE_SHA") or BASE_SHA
        oldroot = pathlib.Path(tempfile.mkdtemp(prefix="cswc-base-"))
        sh("sh", "-c", f"git -C {ROOT} archive {base_sha} charts/otel-collector-daemonset charts/otel-collector-tailsampling | tar -x -C {oldroot}")
        if not (oldroot / "charts/otel-collector-daemonset/Chart.yaml").exists():
            return check(False, f"the base revision {base_sha} could not be unpacked")
        print(f"     base collectors from {base_sha[:12]} (daemonset {sh('grep', '^version', str(oldroot / 'charts/otel-collector-daemonset/Chart.yaml')).stdout.strip()})", flush=True)
        if not check(rig.start_ch(), "an empty ClickHouse started"):
            return
        rc, log = chart_schema.make_tables(rig.ch, ROOT)
        check(rc == 0, "step 1: krateo-observability's schema Job (this revision) made the tables")
        s0 = schema_snapshot(rig)
        endpoint = f"tcp://{rig.alias}:9000"
        client = Client(rig)
        n = [0]

        def trickle(secs):
            end = time.time() + secs
            while time.time() < end:
                n[0] += 1
                client.trickle_once(n[0])
                time.sleep(1)

        def start(cfg_image, label):
            cfg, image = cfg_image
            sh("docker", "rm", "-f", rig.col)
            r = rig.start_collector(cfg, image)
            ok = r.returncode == 0
            for _ in range(60):
                if ok and rig.ready():
                    break
                time.sleep(1)
            check(ok and rig.ready() and rig.status()[0] == "running", f"{label}: the collector is ready ({rig.status()})")

        start(old_collector_config(oldroot, endpoint), "step 1, base collector (create_schema true) after the new tables")
        trickle(60)
        check(schema_snapshot(rig) == s0, "the base collector created nothing different: tables, engines, create statements and columns are the same as the Job left them")
        sh("docker", "restart", rig.col)
        for _ in range(60):
            if rig.ready():
                break
            time.sleep(1)
        check(rig.ready() and rig.status()[0] == "running", "the base collector survives a restart")
        trickle(30)
        verify(rig, client, client.file_n, event_attr=False)
        # step 2: the change to the new collector with ClickHouse up, the clients going on
        start(collector_config(False, endpoint), "step 2, new collector (create_schema false), ClickHouse up")
        trickle(60)
        verify(rig, client, client.file_n, event_attr=False)
        check(schema_snapshot(rig) == s0, "after the new collector the tables are still exactly the Job's")
        # the way back: the base collector with 0.1.122's tables still there
        start(old_collector_config(oldroot, endpoint), "way back: the base collector again, tables of this revision still there")
        trickle(60)
        verify(rig, client, client.file_n, event_attr=False)
        check(schema_snapshot(rig) == s0, "after the way back the tables are still exactly the Job's")
        print(rig.logs(10))
    finally:
        stop.set()
        rig.close()


def phase_control():
    print("--- 0. control: create_schema true and no ClickHouse: the collector exits")
    rig = Rig("ctl")
    try:
        cfg, image = collector_config(True, "tcp://nonexistent-clickhouse:9000")
        r = rig.start_collector(cfg, image)
        if r.returncode != 0:
            return check(False, f"the collector container started ({r.stderr[-300:]})")
        for _ in range(60):
            st = rig.status()
            if st[0] == "exited":
                break
            time.sleep(1)
        check(st[0] == "exited" and st[1] != "0", f"with create_schema true the collector exits without ClickHouse (status {st})")
    finally:
        rig.close()


def phase_outage():
    print(f"--- 1. outage: the collector starts with no ClickHouse and waits {OUTAGE_S} s")
    rig = Rig("out")
    stop = threading.Event()
    try:
        cfg, image = collector_config(False, f"tcp://{rig.alias}:9000")
        r = rig.start_collector(cfg, image)
        if r.returncode != 0 and not check(False, f"the collector container started ({r.stderr[-300:]})"):
            return
        ready = False
        for _ in range(60):
            if rig.ready():
                ready = True
                break
            time.sleep(1)
        check(ready and rig.status()[0] == "running", f"the collector is ready with no ClickHouse ({rig.status()})")
        if not ready:
            print(rig.logs())
            return
        client = Client(rig)
        peak = [0.0]
        mem = threading.Thread(target=sample_memory, args=(rig, stop, peak), daemon=True)
        mem.start()
        t0 = time.time()
        n = 0
        box = {"flood_threads": [], "flood_file": 0}

        def schedule():
            """Independent of the trickle: while the audit queue is full the trickle's own call waits for room, so nothing it would start can depend on it."""
            def at(secs):
                time.sleep(max(0, t0 + secs - time.time()))
            at(min(120, OUTAGE_S / 3))
            box["flood_threads"] = client.flood(min(60, OUTAGE_S / 4))
            at(min(200, OUTAGE_S / 2))
            box["flood_file"] = client.file_flood()
            at(OUTAGE_S)
            # What counts is what the collector said while it was away: the snapshot is taken right before ClickHouse starts.
            box["counters"], box["outcomes"] = rig.counters(), dict(client.outcomes)
            box["statuses"], box["refused_records"] = dict(client.statuses), client.refused_log_records
            box["status"] = rig.status()
            box["ch"] = rig.start_ch()
            if box["ch"]:
                box["rc"], box["log"] = chart_schema.make_tables(rig.ch, ROOT)
        sched = threading.Thread(target=schedule, daemon=True)
        sched.start()
        while time.time() - t0 < OUTAGE_S:
            n += 1
            client.trickle_once(n)  # waits (and sends again) while the queue is full, as an SDK does
            time.sleep(max(0, n - (time.time() - t0)))
        sched.join()
        flood_threads, flood_file = box["flood_threads"], box["flood_file"]
        c, oc, stt = box["counters"], box["outcomes"], box["statuses"]
        print(f"     during the outage: {oc} statuses {stt}; the collector's counters {c}", flush=True)
        st = box["status"]
        check(st[0] == "running" and st[3] == "0", f"the collector ran through the outage without a restart ({st})")
        check(oc["timeout"] == 0, f"no client call hung or timed out ({oc['timeout']} timeouts, {oc['refused']} refusals)")
        check(oc["refused"] > 0, f"the flood reached the limit: {oc['refused']} requests were refused (otherwise the queue was never full and this proves nothing)")
        check(set(stt) <= {200, 503, 429}, f"every refusal is one a sender repeats (503 or 429): statuses {stt}")
        enq = csum(c, "otelcol_exporter_enqueue_failed_log_records", 'exporter="clickhouse/audit"')
        rr = csum(c, "otelcol_receiver_refused_log_records")
        check(enq == 0 or rr >= enq,
              f"every log record the audit queue could not take was answered with a refusal: enqueue_failed {enq:.0f}, refused at the receiver {rr:.0f}")
        check(box["refused_records"] >= enq,
              f"no refused record is unaccounted: the clients saw {box['refused_records']} records refused, the audit queue failed {enq:.0f}")
        check(box.get("ch"), "ClickHouse started")
        check(box.get("rc") == 0, f"the chart's schema Job made the tables ({(box.get('log') or '').strip().splitlines()[-1:] if box.get('rc') else 'ok'})")
        [t.join(timeout=600) for t in flood_threads]
        check(client.outcomes["gave_up"] == 0, f"no client gave up ({client.outcomes['gave_up']})")
        for k in range(60):  # a minute more of trickle after ClickHouse is back
            n += 1
            client.trickle_once(n)
            time.sleep(1)
        stop.set()
        mem.join()
        st = rig.status()
        check(peak[0] < 512 and st[2] == "false", f"memory peak {peak[0]:.0f} MiB of 512, not OOM-killed ({st})")
        verify(rig, client, client.file_n, flood_file)
        print(rig.logs(15))
    finally:
        stop.set()
        rig.close()


def phase_install():
    print(f"--- 2. new installation: ClickHouse is empty, the collector first, the schema Job {INSTALL_S} s later")
    rig = Rig("new")
    stop = threading.Event()
    try:
        if not check(rig.start_ch(), "an empty ClickHouse started"):
            return
        cfg, image = collector_config(False, f"tcp://{rig.alias}:9000")
        r = rig.start_collector(cfg, image)
        if r.returncode != 0 and not check(False, f"the collector container started ({r.stderr[-300:]})"):
            return
        for _ in range(60):
            if rig.ready():
                break
            time.sleep(1)
        check(rig.ready(), "the collector is ready while its tables do not exist")
        client = Client(rig)
        t0 = time.time()
        n = 0
        applied = False
        while time.time() - t0 < INSTALL_S + 60:
            n += 1
            client.trickle_once(n)
            if not applied and time.time() - t0 > INSTALL_S:
                rc, log = chart_schema.make_tables(rig.ch, ROOT)
                check(rc == 0, f"the chart's schema Job made the tables ({log.strip().splitlines()[-1:] if rc else 'ok'})")
                applied = True
            time.sleep(max(0, n - (time.time() - t0)))
        st = rig.status()
        check(st[0] == "running" and st[3] == "0", f"the collector never restarted ({st})")
        verify(rig, client, client.file_n)
    finally:
        stop.set()
        rig.close()


def phase_validate_deployment():
    print("--- 3. the cluster collector's image accepts the chart's configuration (core v0.118.0 queue keys)")
    relay, image = relay_of("otel-collector-deployment")
    # The k8sobjects receivers list the resource kinds while the file is validated ("resource compositiondefinitions not found") and a container
    # here has no API server, so they and the pipelines that read them are taken out, and said so. This image has only the receivers k8s_cluster
    # and k8sobjects (no otlp), so nothing stands in for them: the logs pipelines go, the metrics pipeline (k8s_cluster) stays. What this phase proves is
    # the exporters', processors' and queue keys of that core: every declared exporter is still unmarshalled, used or not.
    relay = copy.deepcopy(relay)
    dropped = [r for r in relay.get("receivers", {}) if r.startswith("k8sobjects")]
    for r in dropped:
        del relay["receivers"][r]
    gone = [n for n, p in relay["service"]["pipelines"].items() if any(r in dropped for r in p["receivers"])]
    for n in gone:
        del relay["service"]["pipelines"][n]
    print(f"     NOT VALIDATED HERE: the receivers {', '.join(dropped) or 'none'} and the pipelines {', '.join(gone) or 'none'} (they need a real API server); the rest of the chart's configuration is", flush=True)
    check(bool(relay["service"]["pipelines"]) and any(n for n in relay["exporters"] if n.startswith("clickhouse")), "the reduced configuration still has a pipeline and the ClickHouse exporters")
    work = pathlib.Path(tempfile.mkdtemp(prefix="cswc-val-"))
    os.chmod(work, 0o755)
    (work / "otel.yaml").write_text(yaml.safe_dump(relay, sort_keys=False))
    os.chmod(work / "otel.yaml", 0o644)
    try:
        pull = sh("docker", "pull", image)
        if pull.returncode != 0:
            print(f"NOT PROVEN: {image} could not be pulled here ({pull.stderr.strip()[-200:]})")
            return
        # The k8sobjects receiver loads an in-cluster client config while the file is validated: a made-up service host and port, and a token
        # file in the place the client reads it from. Nothing connects; validate only reads the configuration.
        sa = work / "sa"
        sa.mkdir()
        (sa / "token").write_text("not-a-real-token")
        (sa / "ca.crt").write_text("")
        for f in (sa, sa / "token", sa / "ca.crt"):
            os.chmod(f, 0o755 if f.is_dir() else 0o644)
        envs = ["-e", "CH_USERNAME=u", "-e", "CH_PASSWORD=p", "-e", "MY_POD_IP=0.0.0.0", "-e", "K8S_NODE_NAME=n", "-e", "K8S_NODE_IP=10.0.0.1",
                "-e", "KUBERNETES_SERVICE_HOST=10.96.0.1", "-e", "KUBERNETES_SERVICE_PORT=443",
                "-v", f"{sa}:/var/run/secrets/kubernetes.io/serviceaccount:ro"]
        r = sh("docker", "run", "--rm", *envs, "-v", f"{work}/otel.yaml:/cfg/otel.yaml:ro", image, "validate", "--config=/cfg/otel.yaml")
        check(r.returncode == 0, f"{image} validates the chart's rendered configuration ({(r.stdout + r.stderr).strip()[-300:] if r.returncode else 'ok'})")
        bad = copy.deepcopy(relay)
        bad["exporters"]["clickhouse"]["sending_queue"]["sizer"] = "bytes"
        (work / "bad.yaml").write_text(yaml.safe_dump(bad, sort_keys=False))
        os.chmod(work / "bad.yaml", 0o644)
        r = sh("docker", "run", "--rm", *envs, "-v", f"{work}/bad.yaml:/cfg/otel.yaml:ro", image, "validate", "--config=/cfg/otel.yaml")
        check(r.returncode != 0, "(control) the same image refuses a byte sizer: the chart's batch-counted queue is the only form it takes")
        # The switch config.clickhouseTls on this image: its exporter (v0.118.0) reads TLS from the address only and refuses a tls key at start
        # ("has invalid keys: tls"), so the chart writes :9440?secure=true and no tls block; the CA reaches it through SSL_CERT_FILE in the pod.
        vf = work / "tls-values.yaml"
        vf.write_text(yaml.safe_dump({"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}},
            "extraVolumes": [{"name": "clickhouse-ca", "configMap": {"name": "internal-ca"}}]}}))   # the chart's default lists carry the rest; a list set here replaces them
        tls_relay, tls_image = relay_of("otel-collector-deployment", "-f", str(vf))
        check(tls_image == image, "the switch does not change the image")
        tls_relay = copy.deepcopy(tls_relay)
        for r_ in [r for r in tls_relay.get("receivers", {}) if r.startswith("k8sobjects")]:
            del tls_relay["receivers"][r_]
        for n_ in [n for n, p_ in tls_relay["service"]["pipelines"].items() if any(r.startswith("k8sobjects") for r in p_["receivers"])]:
            del tls_relay["service"]["pipelines"][n_]
        check(all("tls" not in e and ":9440?" in e["endpoint"] and "secure=true" in e["endpoint"] for n, e in tls_relay["exporters"].items() if n.startswith("clickhouse")),
              "with the switch on, every ClickHouse exporter is on :9440 with secure=true and has no tls key")
        (work / "tls.yaml").write_text(yaml.safe_dump(tls_relay, sort_keys=False))
        os.chmod(work / "tls.yaml", 0o644)
        r = sh("docker", "run", "--rm", *envs, "-v", f"{work}/tls.yaml:/cfg/otel.yaml:ro", image, "validate", "--config=/cfg/otel.yaml")
        check(r.returncode == 0, f"{image} validates the chart's configuration with config.clickhouseTls on ({(r.stdout + r.stderr).strip()[-300:] if r.returncode else 'ok'})")
        old_form = copy.deepcopy(tls_relay)
        old_form["exporters"]["clickhouse"]["tls"] = {"ca_file": "/etc/clickhouse-ca/ca.crt"}
        (work / "oldform.yaml").write_text(yaml.safe_dump(old_form, sort_keys=False))
        os.chmod(work / "oldform.yaml", 0o644)
        r = sh("docker", "run", "--rm", *envs, "-v", f"{work}/oldform.yaml:/cfg/otel.yaml:ro", image, "validate", "--config=/cfg/otel.yaml")
        check(r.returncode != 0 and "tls" in (r.stdout + r.stderr), "(control) the same image refuses a tls key on its ClickHouse exporter: the reason the switch writes the address form here")
    finally:
        for p in sorted(work.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        work.rmdir()


def phase_poison():
    print("--- 4. one batch that ClickHouse keeps refusing must not stop the others (the exporter batches; 10 workers export, read in exporterhelper v0.158.0)")
    rig = Rig("poi")
    try:
        if not check(rig.start_ch(), "ClickHouse started"):
            return
        rc, log = chart_schema.make_tables(rig.ch, ROOT)
        check(rc == 0, "the chart's schema Job made the tables")
        # A constraint the poison record violates: the insert of any block that holds it fails, as a bad value would.
        rig.q("ALTER TABLE krateo_audit ADD CONSTRAINT nopoison CHECK NOT (LogAttributes['poison'] = '1')")
        cfg, image = collector_config(False, f"tcp://{rig.alias}:9000")
        r = rig.start_collector(cfg, image)
        if r.returncode != 0 and not check(False, f"the collector container started ({r.stderr[-300:]})"):
            return
        for _ in range(60):
            if rig.ready():
                break
            time.sleep(1)
        client = Client(rig)
        sent_at = {}
        t0 = time.time()
        poison_at = 10
        for n in range(1, 91):
            if n == poison_at:
                client.send("/v1/logs", logs_body([(f"P-{RUN}-poison", {"event.name": "audit", "poison": "1"}, None)], "aud"))
            rid = f"A-{RUN}-g{n}"
            if client.send("/v1/logs", logs_body([(rid, {"event.name": "audit"}, None)], "aud")):
                sent_at[n] = time.time() - t0
            time.sleep(max(0, n - (time.time() - t0)))
        time.sleep(30)
        got = {l for l in rig.q(f"SELECT LogAttributes['test.id'] FROM krateo_audit WHERE LogAttributes['test.id'] LIKE 'A-{RUN}-g%'").split()}
        late = [n for n in sent_at if n >= poison_at + 8]
        stuck_late = [n for n in late if f"A-{RUN}-g{n}" not in got]
        near = [n for n in sent_at if poison_at - 1 <= n < poison_at + 8]
        stuck_near = [n for n in near if f"A-{RUN}-g{n}" not in got]
        check(not stuck_late and len(late) > 50, f"records sent 8 s or more after the poison arrive ({len(late) - len(stuck_late)} of {len(late)}; stuck {stuck_late[:5]})")
        pc = rig.q(f"SELECT count() FROM krateo_audit WHERE LogAttributes['test.id'] = 'P-{RUN}-poison'").strip()
        print(f"     records sent within the batch window of the poison record (a batch that holds it is retried as a whole): {len(near) - len(stuck_near)} of {len(near)} stored, "
              f"{len(stuck_near)} held with it; the poison record itself stored: {'yes' if pc != '0' else 'no'}", flush=True)
        st = rig.status()
        check(st[0] == "running" and st[3] == "0", f"the collector kept running ({st})")
    finally:
        rig.close()


def main():
    which = [a for a in sys.argv[1:] if a.startswith("--only=")]
    phases = ["control", "outage", "install", "validate", "poison", "twostep"]
    only = which[0].split("=", 1)[1].split(",") if which else phases
    if not set(only) <= set(phases):
        raise SystemExit(f"--only names a phase that does not exist: {only} (there are {phases})")
    try:
        _phases(only)
    finally:
        HALT.set()
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


def _phases(only):
    if "control" in only:
        phase_control()
    if "validate" in only:
        phase_validate_deployment()
    if "outage" in only:
        phase_outage()
    if "install" in only:
        phase_install()
    if "poison" in only:
        phase_poison()
    if "twostep" in only:
        phase_twostep()


if __name__ == "__main__":
    sys.exit(main())
