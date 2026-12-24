#!/usr/bin/env python3
"""The collectors start without ClickHouse, wait for it, and deliver everything exactly once (otel-collector-daemonset 0.1.64 and siblings).

The ClickHouse exporters of the collector charts run with create_schema false: the tables come from krateo-observability's schema Job. This test runs
the REAL contrib 0.158.0 collector with the chart's own exporters, memory limiter and batch processor (unchanged but for the endpoint, the login and
the file paths), the chart's own file log receiver and the chart's own processor transform/event-name, against a real ClickHouse 26.10.3.7.

  0. CONTROL. The same collector with create_schema true exits when ClickHouse is not there (the failure this change removes).
  1. OUTAGE. The collector starts with NO ClickHouse (its name does not resolve, as in the DNS timeout that restarted a collector). It is ready, and stays
     running. For OUTAGE_S seconds (default 420, longer than the 300 s the exporters used to retry) a steady trickle (one file log line, one OTLP audit
     record, one metric point and one span a second) and, from the second minute, a flood (OTLP audit records in large requests from several clients, then a
     file with 100000 lines) go in. The clients behave like an SDK: a refusal or a timeout is sent again, an accepted request is never sent again. Then
     ClickHouse starts and the chart's schema Job (its own script) makes the tables. EVERY id the clients had accepted, file lines included, must be in its
     table exactly once; the audit table must hold none of the event records (a record whose event_name is "audit" and has no attribute stays in otel_logs,
     where transform/event-name gives it the attribute event.name). During the flood the collector's memory (docker stats) stays under its limit, it is
     never OOM-killed, and no client call times out (the memory limiter refuses first: a hanging call is what makes a sender send again).
  2. NEW INSTALLATION. ClickHouse is up but EMPTY; the collector starts first; the Job runs INSTALL_S seconds later (default 360, longer than 300 s).
     Same trickle, same exact counts.
  3. The cluster collector's image (core v0.118.0, a different exporter): `validate` accepts the chart's configuration (queue keys of that core).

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

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".").resolve()
sys.path.insert(0, str(ROOT / "tests"))
import chart_schema  # noqa: E402

CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
OUTAGE_S = int(os.environ.get("OUTAGE_S", "420"))
INSTALL_S = int(os.environ.get("INSTALL_S", "360"))
RUN = uuid.uuid4().hex[:8]
PID = os.getpid()
failures = []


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
    """The chart's exporters, memory limiter, batch processor, file log receiver and transform/event-name; our pipelines around them."""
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
    procs = {"memory_limiter": copy.deepcopy(ds["processors"]["memory_limiter"]), "batch": copy.deepcopy(ds["processors"]["batch"]),
             "filter/audit-only": copy.deepcopy(ds["processors"]["filter/audit-only"]),
             "transform/event-name": copy.deepcopy(ds["processors"]["transform/event-name"]),
             # only the event records enter otel_logs from OTLP here, so the audit records of the trickle do not
             "filter/events-only": {"error_mode": "ignore", "logs": {"log_record": ['attributes["test.kind"] != "evt"']}}}
    cfg = {
        "extensions": {"file_storage": {"directory": "/var/lib/otelcol"}, "health_check": {"endpoint": "0.0.0.0:13133"}},
        "receivers": {"filelog": fl, "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": procs,
        "exporters": ex,
        "service": {
            "extensions": ["health_check", "file_storage"],
            "telemetry": {"metrics": {"readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
            "pipelines": {
                "logs": {"receivers": ["filelog"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse"]},
                "logs/events": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/events-only", "transform/event-name", "batch"], "exporters": ["clickhouse"]},
                "logs/audit": {"receivers": ["otlp"], "processors": ["memory_limiter", "filter/audit-only", "batch"], "exporters": ["clickhouse/audit"]},
                "metrics": {"receivers": ["otlp"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse/metrics"]},
                "traces": {"receivers": ["otlp"], "processors": ["memory_limiter", "batch"], "exporters": ["clickhouse/traces"]},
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
        self.port = free_port()
        self.health = free_port()
        self.metrics_port = free_port()
        cmd = ["docker", "run", "-d", "--name", name or self.col, "--network", self.net, "--memory", "512m", "--memory-swap", "512m", "--cpus", "0.5",
               "-p", f"127.0.0.1:{self.port}:4318", "-p", f"127.0.0.1:{self.health}:13133", "-p", f"127.0.0.1:{self.metrics_port}:8888",
               "-v", f"{self.work}/otel.yaml:/cfg/otel.yaml:ro", "-v", f"{self.work}/logs:/var/log/pods", "-v", f"{self.work}/state:/var/lib/otelcol",
               image, "--config=/cfg/otel.yaml"]
        return sh(*cmd)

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
                    if ln.startswith(("otelcol_receiver_refused", "otelcol_exporter_send_failed", "otelcol_exporter_enqueue_failed")):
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


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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
              "attributes": [kv("test.id", rid), kv("test.kind", kind)] + [kv(k, v) for k, v in attrs.items() if not k.startswith("_")]}
        if ev:
            lr["eventName"] = ev
        out.append(lr)
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", f"cswc-{RUN}")]}, "scopeLogs": [{"scope": {"name": "cswc"}, "logRecords": out}]}]}


class Client:
    """Like an SDK exporter: an accepted request is never sent again; a refusal or a timeout is sent again after a pause, up to TRIES times."""
    TRIES = 400

    def __init__(self, rig):
        self.rig, self.lock = rig, threading.Lock()
        self.accepted = {"audit": set(), "event": set(), "metric": set(), "trace": set(), "flood": set()}
        self.outcomes = {"ok": 0, "refused": 0, "timeout": 0, "gave_up": 0}
        self.file_n = 0

    def send(self, path, body, timeout=15):
        for _ in range(self.TRIES):
            st = post(self.rig.port, path, body, timeout)
            with self.lock:
                self.outcomes["ok" if st == 200 else "timeout" if st == "timeout" else "refused"] += 1
            if st == 200:
                return True
            time.sleep(1)
        with self.lock:
            self.outcomes["gave_up"] += 1
        return False

    def trickle_once(self, n):
        rid = lambda p: f"{p}-{RUN}-{n}"
        if self.send("/v1/logs", logs_body([(rid("A"), {"event.name": "audit"}, None)], "aud")):
            with self.lock:
                self.accepted["audit"].add(rid("A"))
        if n % 10 == 0:  # an event record: event_name "audit" and NO attribute
            if self.send("/v1/logs", logs_body([(rid("E"), {}, "audit")], "evt")):
                with self.lock:
                    self.accepted["event"].add(rid("E"))
        now = time.time_ns()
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
        with self.lock:
            self.file_n = max(self.file_n, n)

    def flood(self, seconds, threads=6, per_request=1500, body_bytes=2000):
        end = time.time() + seconds
        counter = [0]

        def worker(t):
            seq = 0
            while time.time() < end:
                recs = [(f"FL-{RUN}-{t}-{seq}-{i}", {"event.name": "audit", "_body": "x" * body_bytes}, None) for i in range(per_request)]
                if self.send("/v1/logs", logs_body(recs, "flood"), timeout=15):
                    with self.lock:
                        self.accepted["flood"].update(r[0] for r in recs)
                seq += 1
                counter[0] += 1
        ts = [threading.Thread(target=worker, args=(t,)) for t in range(threads)]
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


def verify(rig, client, files_expected, flood_files=0):
    wait_for_all(rig, client, files_expected + flood_files)
    # file lines: the trickle (F) and the flood file (FF)
    exp_f = {f"F-{RUN}-{i}" for i in range(1, client.file_n + 1)}
    out = rig.q(f"SELECT Body, count() FROM otel_logs WHERE Body LIKE 'F-{RUN}-%' GROUP BY Body FORMAT TSV")
    got = {l.split("\t")[0]: int(l.split("\t")[1]) for l in out.splitlines() if "\t" in l}
    miss, dups = sorted(exp_f - set(got)), {k: v for k, v in got.items() if v > 1}
    check(not miss and not dups and len(got) == len(exp_f), f"file log lines: {len(exp_f)} written, {len(got)} stored, {len(miss)} missing, {len(dups)} twice {miss[:3]} {list(dups)[:3]}")
    if flood_files:
        n = int(rig.q(f"SELECT count() FROM otel_logs WHERE Body LIKE 'FF-{RUN}-%'").strip() or 0)
        u = int(rig.q(f"SELECT uniqExact(Body) FROM otel_logs WHERE Body LIKE 'FF-{RUN}-%'").strip() or 0)
        check(n == flood_files and u == flood_files, f"the flood file: {flood_files} lines written, {n} stored, {u} different")
    for kind, table, col, prefix in (("audit", "krateo_audit", "LogAttributes['test.id']", "A"), ("flood", "krateo_audit", "LogAttributes['test.id']", "FL"),
                                     ("event", "otel_logs", "LogAttributes['test.id']", "E"), ("metric", "otel_metrics_gauge", "Attributes['test.id']", "M"),
                                     ("trace", "otel_traces", "SpanAttributes['test.id']", "T")):
        miss, dups, extra = count_ids(rig, table, col, prefix, client.accepted[kind])
        check(not miss and not dups and not extra,
              f"{kind}: {len(client.accepted[kind])} accepted, {len(miss)} missing, {len(dups)} stored twice, {len(extra)} not accepted but stored {miss[:2]} {list(dups)[:2]}")
    ev_attr = rig.q(f"SELECT count() FROM otel_logs WHERE LogAttributes['test.id'] LIKE 'E-{RUN}-%' AND LogAttributes['event.name'] = 'audit'").strip()
    check(ev_attr == str(len(client.accepted["event"])) and client.accepted["event"], f"every event record (event_name audit, no attribute) is in otel_logs with the attribute event.name ({ev_attr} of {len(client.accepted['event'])})")
    in_audit = rig.q(f"SELECT count() FROM krateo_audit WHERE LogAttributes['test.id'] LIKE 'E-{RUN}-%'").strip()
    check(in_audit == "0", f"no event record reached krateo_audit through its event name alone ({in_audit})")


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
        mem = threading.Thread(target=sample_memory, args=(rig, stop, peak))
        mem.start()
        t0 = time.time()
        n = 0
        flood_threads, flood_file = [], 0
        while time.time() - t0 < OUTAGE_S:
            n += 1
            client.trickle_once(n)
            el = time.time() - t0
            if not flood_threads and el > min(120, OUTAGE_S / 3):
                flood_threads = client.flood(min(60, OUTAGE_S / 4))
            if not flood_file and el > min(200, OUTAGE_S / 2):
                flood_file = client.file_flood()
            time.sleep(max(0, n - (time.time() - t0)))
        [t.join(timeout=OUTAGE_S) for t in flood_threads]
        print(f"     during the outage: {client.outcomes}; the collector's counters {rig.counters()}", flush=True)
        st = rig.status()
        check(st[0] == "running" and st[3] == "0", f"the collector ran through the outage without a restart ({st})")
        check(client.outcomes["timeout"] == 0, f"no client call hung or timed out: the memory limiter refused first ({client.outcomes['timeout']} timeouts, {client.outcomes['refused']} refusals)")
        check(client.outcomes["gave_up"] == 0, f"no client gave up ({client.outcomes['gave_up']})")
        check(rig.start_ch(), "ClickHouse started")
        rc, log = chart_schema.make_tables(rig.ch, ROOT)
        check(rc == 0, f"the chart's schema Job made the tables ({log.strip().splitlines()[-1:] if rc else 'ok'})")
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
    finally:
        for p in sorted(work.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        work.rmdir()


def main():
    which = [a for a in sys.argv[1:] if a.startswith("--only=")]
    only = which[0].split("=", 1)[1].split(",") if which else ["control", "outage", "install", "validate"]
    if "control" in only:
        phase_control()
    if "validate" in only:
        phase_validate_deployment()
    if "outage" in only:
        phase_outage()
    if "install" in only:
        phase_install()
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
