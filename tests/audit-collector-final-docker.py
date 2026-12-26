#!/usr/bin/env python3
"""The audit collector's memory with the queue on DISK, as the chart ships it (otel-collector-daemonset 0.1.65: auditCollector.queue.disk.memory: limit 1Gi,
goMemLimit 800MiB, the memory limiter every 100 ms). The pod's limit, GOMEMLIMIT and limiter are READ FROM THE RENDER, not typed here.

Variants: disk-final (the chart's defaults) and the MUTANT disk (the chart with the memory block set back to what it was: limit 512Mi, no GOMEMLIMIT, limiter 1s).
Sections (SECTION=1,2,3,4,5; default all):
  1 REPEAT   7.5 MB x 20, 7.5 MB x 40 and 4 MB x 40 simultaneous requests, 5 times each (a fresh collector each time). Goal: nobody dies (no OOM, still running), every answer is
             200, 503 or 429, a small request is accepted within 10 s afterwards. The mutant runs 7.5 MB x 40, a load the final variant runs too: it is expected to die.
  2 AWAY     ClickHouse away, a sender keeps sending 1 MB records (they repeat when refused, so the queue grows) until the queue is about 40 % full; then 20 x 7.5 MB at once;
             then on until the queue is full (refusals 503/429, not death); then ClickHouse comes back: every accepted record is stored, exactly those (difference 0, extra 0).
             The queue is 128 MiB here (queueBytes 134217728) to fill in minutes.
  3 RESTART  the queue (512 MiB, the default) filled to about 90 % with ClickHouse away; the collector is stopped and started again, ClickHouse still away, then ClickHouse comes
             back and the queue drains: peak memory of the new container (cgroup memory.peak) must stay under its limit, no OOM, every accepted record stored.
  4 GRPC     20 x 7.5 MB at once over gRPC (a python sender in a container); the same goal as 1. Which protocol senders use: see the design note (snowplow's OTLP exporter and the gateway).
  5 ORDINARY 3 minutes of ordinary load (records of 100 kB from 4 senders, each at most 40 a second): the peak memory, the limiter's values at this limit, and whether the limiter refused anything
             (otelcol_processor_refused_log_records, which must be 0).
Short form by default (CI); LONG=1 runs everything below with 5 rounds. Run: SECTION=1 VARIANT=disk-final python3 tests/audit-collector-final-docker.py [repo-root]    Needs docker, helm, PyYAML, cgroup v2, network for pip (section 4)."""
import importlib.util
import os
import pathlib
import re
import sys
import threading
import time
import urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

here = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("load", here / "audit-collector-load-docker.py")
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)
adq = load.adq
sh, check, post, body, NETERR = adq.sh, adq.check, adq.post, adq.body, adq.NETERR

# SHORT (the default, what CI runs): section 1 with the mutant up to 3 rounds of 7.5 MB x 40 (stops at its first death) and the final 2 rounds each of 7.5 MB x 20 and x 40, and section 3 once.
# LONG=1 (machines): every section, every case, 5 rounds. SECTION=... picks sections in either form.
LONG = os.environ.get("LONG") == "1"
SECTIONS = [s for s in os.environ.get("SECTION", "1,2,3,4,5,6,7" if LONG else "1,3").split(",") if s]
ROUNDS_FINAL = 5 if LONG else 2
ROUNDS_MUTANT = 3  # at most. Measured on GitHub's runners on 2026-12-24: at 7.5 MB x 40 the mutant died in 16 of 16 rounds, at x 20 only in 4 of 16; the final variant in 0 of 10 at each
MUTANT_SETS = ("--set", "auditCollector.queue.disk.memory.limit=512Mi", "--set", "auditCollector.queue.disk.memory.goMemLimit=", "--set", "auditCollector.queue.disk.memory.limiterCheckInterval=1s")
RELAY0 = adq.render(True)[0]


def mut_grpc(cfg):
    load.add_pprof(cfg)
    g = dict(RELAY0["receivers"]["otlp"]["protocols"]["grpc"])
    g["endpoint"] = "0.0.0.0:4317"
    cfg["receivers"]["otlp"]["protocols"]["grpc"] = g


def make_stack(name, tag, extra=(), mut=load.add_pprof):
    sets = (MUTANT_SETS if name == "disk" else ()) + tuple(extra)
    st = adq.Stack(tag + re.sub(r"[^a-z0-9]", "", name), True, extra=sets, mut=mut)
    print(f"     STACK {name}: container limit {st.mem}, env {st.env}, memory_limiter {st.relay['processors']['memory_limiter']}", flush=True)
    return st


class Mon:
    """Samples the container's cgroup memory while it runs: the highest sample and, at the end, memory.peak."""

    def __init__(self, st):
        c = st.cols[0]
        cid = sh("docker", "inspect", "-f", "{{.Id}}", c["name"]).stdout.strip()
        self.cg, self.max, self.stat, self.peak, self.stop_f = load.cgroup_dir(cid), 0, {}, None, False
        self.th = threading.Thread(target=self.run, daemon=True)
        self.th.start()

    def run(self):
        while not self.stop_f and self.cg:
            cur = load.readint(self.cg + "/memory.current")
            if cur is not None and cur > self.max:
                self.max, self.stat = cur, load.memstat(self.cg)
            pk = load.readint(self.cg + "/memory.peak")
            if pk is not None:
                self.peak = pk
            time.sleep(0.15)

    def end(self):
        self.stop_f = True
        self.th.join(timeout=3)
        return max(self.peak or 0, self.max)


def state(st):
    ins = sh("docker", "inspect", "-f", "{{.State.OOMKilled}} {{.State.ExitCode}} {{.RestartCount}} {{.State.Running}}", st.cols[0]["name"]).stdout.split()
    return ins[0] == "true", ins[1], ins[3] == "true"


def small_ok(st, within=10):
    t0 = time.time()
    while time.time() - t0 < within:
        if post(st.cols[0]["port"], body([f"P-{adq.RUN}-{time.time_ns()}"]), timeout=5) == 200:
            return round(time.time() - t0, 1)
        time.sleep(0.5)
    return None


def limit_bytes(st):
    n, u = re.match(r"(\d+)([mg])", st.mem).groups()
    return int(n) * (1048576 if u == "m" else 1073741824)


def burst(st, conc, size_bytes, tag, sender=None):
    """conc simultaneous requests; their ids join the sender's accepted set when one is given."""
    c = st.cols[0]
    bar, res, lock = threading.Barrier(conc), [], threading.Lock()

    def one(i):
        rid = f"{sender.prefix if sender else 'B'}-{adq.RUN}-{tag}-{i}"
        data = body([rid], size_bytes)
        if sender:
            with sender.lock:
                sender.created.add(rid)
        bar.wait()
        code = post(c["port"], data, timeout=120)
        with lock:
            res.append(code)
        if code == 200 and sender:
            with sender.lock:
                sender.accepted.add(rid)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(conc)]
    [t.start() for t in ts]
    [t.join(timeout=200) for t in ts]
    kinds = {}
    for k in res:
        kinds[k] = kinds.get(k, 0) + 1
    return kinds


def queue_fill(st):
    """(used bytes, capacity) of the audit exporter's queue, from the collector's own gauge."""
    used = cap = 0
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{st.cols[0]['metrics']}/metrics", timeout=5) as r:
            for ln in r.read().decode().rpartition("\n")[0].splitlines():
                if 'exporter="clickhouse/audit"' in ln:
                    if ln.startswith("otelcol_exporter_queue_size"):
                        used = float(ln.split()[-1])
                    elif ln.startswith("otelcol_exporter_queue_capacity"):
                        cap = float(ln.split()[-1])
    except Exception:  # noqa: BLE001
        pass
    return used, cap


def sec1(name):
    mutant = name == "disk"
    st = make_stack(name, "f1")
    try:
        if not st.start_ch():
            return
        cases = [(7.5, 40)] if mutant else [(7.5, 20), (7.5, 40)] + ([(4, 40)] if LONG else [])
        died = 0
        for size, conc in cases:
            for rep in range(1, (ROUNDS_MUTANT if mutant else ROUNDS_FINAL) + 1):
                if not load.reset(st):
                    check(False, f"{name}: the collector did not start")
                    return
                mon = Mon(st)
                kinds = burst(st, conc, int(size * 1_000_000), f"{size}-{conc}-{rep}")
                time.sleep(1)
                oom, exitc, running = state(st)
                back = small_ok(st) if running else None
                peak = mon.end()
                ok = running and not oom and back is not None
                bad = [k for k in kinds if k not in (200, 503, 429)]
                died += 0 if ok else 1
                print(f"     REPEAT {name} {size} MB x {conc} #{rep}: answers {dict((str(k), v) for k, v in kinds.items())}; peak {peak // 1048576} MiB of {limit_bytes(st) // 1048576}; OOM {oom} exit {exitc}; small request accepted after {back} s", flush=True)
                if not mutant:
                    check(ok, f"{name} {size} MB x {conc} #{rep}: nobody dies, a small request is accepted within 10 s (OOM {oom}, running {running}, back {back})")
                    check(not bad, f"{name} {size} MB x {conc} #{rep}: every answer is 200, 503 or 429 ({bad})")
                if mutant and died:
                    break  # the fault was produced: the test can see it
        if mutant:
            check(died >= 1, f"{name}: the MUTANT (the memory block set back) dies within {ROUNDS_MUTANT} rounds of 40 x 7.5 MB, stopping at the first death" + (f" (it died in round {rep})" if died else f": ALL {ROUNDS_MUTANT} rounds survived, the fault could no longer be produced, so this test proves nothing about the remedy"))
    finally:
        st.close()


def sec2(name):
    st = make_stack(name, "f2", extra=("--set", "auditCollector.queue.disk.queueBytes=134217728"))
    try:
        if not st.start_ch() or not load.reset(st):
            return
        mon = Mon(st)
        st.ch_down()
        sd = adq.Sender(st, rate=40, size=1_000_000, prefix="L", clients=4)
        sd.start()
        t0 = time.time()
        while time.time() - t0 < 300:
            used, cap = queue_fill(st)
            if cap and used >= 0.4 * cap:
                break
            time.sleep(1)
        used, cap = queue_fill(st)
        print(f"     AWAY before the burst: queue {used / 1048576:.0f} of {cap / 1048576:.0f} MiB", flush=True)
        kinds = burst(st, 20, 7_500_000, "burst", sender=sd)
        print(f"     AWAY the burst of 20 x 7.5 MB: answers {dict((str(k), v) for k, v in kinds.items())}", flush=True)
        t0 = time.time()
        while time.time() - t0 < 300:
            used, cap = queue_fill(st)
            full = sd.statuses.get(503, 0) + sd.statuses.get(429, 0)
            if cap and used >= 0.9 * cap and full > 20:
                break
            time.sleep(2)
        used, cap = queue_fill(st)
        oom, exitc, running = state(st)
        print(f"     AWAY the queue is {used / 1048576:.0f} of {cap / 1048576:.0f} MiB; refusals {dict((str(k), v) for k, v in sd.statuses.items() if k != 200)}; OOM {oom} running {running}", flush=True)
        check(running and not oom, f"{name} AWAY: the collector with a full queue is alive (refusals instead of death): OOM {oom}, running {running}")
        odd = sorted(str(k) for k in sd.statuses if k not in (200, 503, 429, *NETERR))
        check(not odd, f"{name} AWAY: every answer is 200, 503 or 429 ({odd})")
        st.ch_up()
        time.sleep(30)
        sd.abandon = True
        sd.stop()
        adq.settle(st, sd, secs=300)
        f = adq.figures(st, sd, "AWAY")
        peak = mon.end()
        print(f"     AWAY peak memory {peak // 1048576} MiB of {limit_bytes(st) // 1048576}", flush=True)
        check(f["diff"] == 0, f"{name} AWAY: every accepted record is stored (difference {f['diff']} {f['diff_ids']})")
        check(f["extra"] == 0, f"{name} AWAY: only accepted records are stored, nothing else (extra {f['extra']})")
    finally:
        st.close()


def sec3(name):
    st = make_stack(name, "f3")
    try:
        if not st.start_ch() or not load.reset(st):
            return
        st.ch_down()
        sd = adq.Sender(st, rate=1000, size=1_000_000, prefix="R", clients=6)
        sd.start()
        t0 = time.time()
        while time.time() - t0 < 600:
            used, cap = queue_fill(st)
            if cap and used >= 0.9 * cap:
                break
            time.sleep(2)
        used, cap = queue_fill(st)
        print(f"     RESTART the queue before the stop: {used / 1048576:.0f} of {cap / 1048576:.0f} MiB, accepted {len(sd.accepted)}", flush=True)
        sd.abandon = True
        sd.stop()
        sh("docker", "stop", "-t", "30", st.cols[0]["name"])
        print("     RESTART " + st.volume_files(0).replace("\n", "\n        "), flush=True)
        ok = st.start(0)
        mon = Mon(st)
        check(ok, f"{name} RESTART: the collector starts again with a full queue on its volume, ClickHouse still away")
        time.sleep(20)
        used2, cap2 = queue_fill(st)
        print(f"     RESTART after the start: queue {used2 / 1048576:.0f} of {cap2 / 1048576:.0f} MiB, memory now {(mon.max) // 1048576} MiB", flush=True)
        st.ch_up()
        end = time.time() + 600
        while time.time() < end:
            u, _ = queue_fill(st)
            if u == 0 and time.time() - end + 600 > 30:
                break
            time.sleep(3)
        adq.settle(st, sd, secs=300)
        oom, exitc, running = state(st)
        peak = mon.end()
        print(f"     RESTART peak memory of the new container (start, reading the queue, draining): {peak // 1048576} MiB of {limit_bytes(st) // 1048576} (highest sample: anon {mon.stat.get('anon', 0) // 1048576}, file {mon.stat.get('file', 0) // 1048576}, mapped {mon.stat.get('file_mapped', 0) // 1048576}, dirty {mon.stat.get('file_dirty', 0) // 1048576})", flush=True)
        check(running and not oom, f"{name} RESTART: no OOM while reading the queue back and draining (OOM {oom}, running {running})")
        check(peak < 0.9 * limit_bytes(st), f"{name} RESTART: the peak stays under 90 % of the limit ({peak // 1048576} of {limit_bytes(st) // 1048576} MiB)")
        f = adq.figures(st, sd, "RESTART")
        check(f["diff"] == 0 and f["extra"] == 0, f"{name} RESTART: every accepted record stored, exactly those (difference {f['diff']}, extra {f['extra']})")
    finally:
        st.close()


GRPC_BURST = r"""
import sys, threading, grpc
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as p, logs_service_pb2_grpc as g
from opentelemetry.proto.logs.v1 import logs_pb2 as l
from opentelemetry.proto.common.v1 import common_pb2 as c
target, n, size = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
rec = l.LogRecord(time_unix_nano=1700000000000000000, severity_number=9, body=c.AnyValue(string_value="x" * size))
req = p.ExportLogsServiceRequest(resource_logs=[l.ResourceLogs(scope_logs=[l.ScopeLogs(log_records=[rec])])])
bar, out, lock = threading.Barrier(n), {}, threading.Lock()
def one():
    ch = grpc.insecure_channel(target, options=[("grpc.max_send_message_length", 40 << 20)])
    bar.wait()
    try:
        g.LogsServiceStub(ch).Export(req, timeout=120); k = "OK"
    except grpc.RpcError as e:
        k = e.code().name
    with lock:
        out[k] = out.get(k, 0) + 1
ts = [threading.Thread(target=one) for _ in range(n)]
[t.start() for t in ts]; [t.join() for t in ts]
print("GRPC-ANSWERS", out)
"""


def sec4(name):
    st = make_stack(name, "f4", mut=mut_grpc)
    work = pathlib.Path(st.work)
    (work / "burst.py").write_text(GRPC_BURST)
    (work / "burst.py").chmod(0o644)
    pip = work / "pip"
    pip.mkdir()
    pip.chmod(0o777)
    try:
        if not st.start_ch():
            return
        sh("docker", "pull", "python:3.12-slim")
        sh("docker", "run", "--rm", "-v", f"{pip}:/pip", "python:3.12-slim", "pip", "install", "-q", "--target", "/pip", "grpcio", "opentelemetry-proto")
        for rep in range(1, 4):
            if not load.reset(st):
                check(False, f"{name}: the collector did not start")
                return
            mon = Mon(st)
            r = sh("docker", "run", "--rm", "--network", st.net, "-v", f"{work}/burst.py:/s/burst.py:ro", "-v", f"{pip}:/pip", "-e", "PYTHONPATH=/pip", "python:3.12-slim", "python", "/s/burst.py", f"{st.cols[0]['name']}:4317", "20", "7500000")
            m = re.search(r"GRPC-ANSWERS (.*)", r.stdout)
            time.sleep(1)
            oom, exitc, running = state(st)
            back = small_ok(st) if running else None
            peak = mon.end()
            print(f"     GRPC {name} 7.5 MB x 20 #{rep}: answers {m.group(1) if m else 'none: ' + r.stderr[-200:]}; peak {peak // 1048576} MiB of {limit_bytes(st) // 1048576}; OOM {oom} exit {exitc}; small request accepted after {back} s", flush=True)
            if name != "disk":
                ans = eval(m.group(1)) if m else {}
                check(running and not oom and back is not None, f"{name} GRPC #{rep}: nobody dies, a small request is accepted within 10 s (OOM {oom}, back {back})")
                check(bool(ans) and all(k in ("OK", "RESOURCE_EXHAUSTED", "UNAVAILABLE") for k in ans), f"{name} GRPC #{rep}: every answer is OK, RESOURCE_EXHAUSTED or UNAVAILABLE ({ans})")
    finally:
        st.close()


def sec5(name):
    st = make_stack(name, "f5")
    try:
        if not st.start_ch() or not load.reset(st):
            return
        lim = limit_bytes(st)
        ml = st.relay["processors"]["memory_limiter"]
        hard = lim * ml["limit_percentage"] // 100
        soft = hard - lim * ml["spike_limit_percentage"] // 100
        print(f"     ORDINARY the limiter at {lim // 1048576} MiB: check every {ml['check_interval']}, limit {ml['limit_percentage']} % = {hard // 1048576} MiB (refuses and forces GC above it), spike {ml['spike_limit_percentage']} % = {lim * ml['spike_limit_percentage'] // 100 // 1048576} MiB, so it starts refusing at about {soft // 1048576} MiB", flush=True)
        mon = Mon(st)
        sd = adq.Sender(st, rate=40, size=100_000, prefix="O", clients=4)
        sd.start()
        time.sleep(180)
        sd.abandon = True
        sd.stop()
        adq.settle(st, sd, secs=120)
        peak = mon.end()
        refused = None
        with urllib.request.urlopen(f"http://127.0.0.1:{st.cols[0]['metrics']}/metrics", timeout=5) as r:
            rows = [ln for ln in r.read().decode().rpartition("\n")[0].splitlines() if ln.startswith("otelcol_processor_refused_log_records")]
        refused = sum(float(ln.split()[-1]) for ln in rows)
        f = adq.figures(st, sd, "ORDINARY")
        print(f"     ORDINARY peak memory {peak // 1048576} MiB (highest sample: anon {mon.stat.get('anon', 0) // 1048576}, file {mon.stat.get('file', 0) // 1048576}); records refused by the limiter: {refused:g} ({rows[:2]})", flush=True)
        check(refused == 0, f"{name} ORDINARY: the memory limiter refused nothing in ordinary operation ({refused:g})")
        check(peak < soft, f"{name} ORDINARY: the peak ({peak // 1048576} MiB) is under the limiter's soft limit ({soft // 1048576} MiB)")
        check(f["diff"] == 0, f"{name} ORDINARY: no difference ({f['diff']})")
    finally:
        st.close()


def queue_files(st):
    """The queue directory on the volume: one line per file, (name, apparent bytes, allocated KiB)."""
    c = st.cols[0]
    r = sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "cd /v/queue 2>/dev/null && for f in *; do [ -f \"$f\" ] && echo \"$f $(stat -c %s \"$f\") $(du -k \"$f\" | cut -f1)\"; done")
    out = []
    for ln in r.stdout.splitlines():
        a = ln.split()
        if len(a) == 3 and a[1].isdigit() and a[2].isdigit():
            out.append((a[0], int(a[1]), int(a[2])))
    return out


def statuses_text(*senders):
    tot = {}
    for sd in senders:
        for k, v in sd.statuses.items():
            tot[k] = tot.get(k, 0) + v
    return {str(k): v for k, v in sorted(tot.items(), key=lambda kv: str(kv[0]))}


CHURN_MIN = float(os.environ.get("CHURN_MIN", "20"))
QUEUE_BYTES = 536870912  # the shipped queueBytes; the file limit is 3 x this


def sec6(name):
    """CHURN: the SHIPPED values (queue 512 MiB, file limit 3 x). ClickHouse is slowed (its CPU cut) so the queue sits at its limit for CHURN_MIN minutes while it is
    read and written all the time, small and large records mixed. The queue's files are measured every 10 s: the highest size against 3 x the queue. Then
    ClickHouse is released; the difference (accepted minus stored) must be 0. If the highest file size is above 2.5 x the queue the factor 3 needs to go up."""
    st = make_stack(name, "f6")
    try:
        if not st.start_ch() or not load.reset(st):
            return
        mon = Mon(st)
        sh("docker", "update", "--cpus", "0.1", st.ch)
        big = adq.Sender(st, rate=20, size=1_000_000, prefix="Cb", clients=2)
        small = adq.Sender(st, rate=100, size=0, prefix="Cs", clients=2)
        big.start()
        small.start()
        t0 = time.time()
        hi, hi_alloc, at_limit, samples = 0, 0, 0, 0
        while time.time() - t0 < CHURN_MIN * 60:
            time.sleep(10)
            used, cap = queue_fill(st)
            files = queue_files(st)
            samples += 1
            if cap and used >= 0.9 * cap:
                at_limit += 1
            for _n, ap, kib in files:
                hi, hi_alloc = max(hi, ap), max(hi_alloc, kib * 1024)
            if samples % 6 == 0:
                print(f"     CHURN t={int(time.time() - t0)} s: queue {used / 1048576:.0f} of {cap / 1048576:.0f} MiB; files {[(n, ap // 1048576, kib // 1024) for n, ap, kib in files]} MiB (apparent, allocated); answers {statuses_text(big, small)}", flush=True)
        oom, exitc, running = state(st)
        ratio, ratio_alloc = hi / QUEUE_BYTES, hi_alloc / QUEUE_BYTES
        print(f"     CHURN highest file size over {samples} samples: {hi / 1048576:.0f} MiB apparent = {ratio:.2f} x the queue, {hi_alloc / 1048576:.0f} MiB allocated = {ratio_alloc:.2f} x (the limit is 3.00 x); the queue was at 90 % or more in {at_limit} of {samples} samples", flush=True)
        check(running and not oom, f"{name} CHURN: the collector is alive after {CHURN_MIN:g} minutes at the queue limit (OOM {oom})")
        check(at_limit >= 0.8 * samples, f"{name} CHURN: the queue really sat at its limit ({at_limit} of {samples} samples at 90 % or more)")
        odd = sorted(str(k) for k in set(big.statuses) | set(small.statuses) if k not in (200, 503, 429, *NETERR))
        check(not odd, f"{name} CHURN: every answer is 200, 503 or 429 or no connection ({odd})")
        check(statuses_text(big, small).get("503", 0) > 0, f"{name} CHURN: requests were refused with 503 at the limit ({statuses_text(big, small)})")
        check(max(ratio, ratio_alloc) <= 2.5, f"{name} CHURN: the highest file size is {max(ratio, ratio_alloc):.2f} x the queue, at most 2.5 x (above that the factor 3 needs to go up: tell the owner)")
        sh("docker", "update", "--cpus", "64", st.ch)
        for sd in (big, small):
            sd.abandon = True
            sd.stop()
        for sd in (big, small):
            adq.settle(st, sd, secs=600)
        fb, fs = adq.figures(st, big, "CHURN big"), adq.figures(st, small, "CHURN small")
        print(f"     CHURN peak memory {mon.end() // 1048576} MiB of {limit_bytes(st) // 1048576}", flush=True)
        check(fb["diff"] == 0 and fs["diff"] == 0 and fb["extra"] == 0 and fs["extra"] == 0, f"{name} CHURN: difference 0 after ClickHouse is back (big {fb['diff']}, small {fs['diff']}, extra {fb['extra'] + fs['extra']})")
    finally:
        st.close()


def sec7(name):
    """VOLUME: the volume fills from outside while the collector works (a 6 GiB ext4 on a loop device; a file is written from outside until 1 MiB is free).
    REPORTED, not asserted: what the collector answers, what its log says, whether it stays ready, the difference after the file is removed and ClickHouse is back."""
    if sh("sh", "-c", "command -v losetup mkfs.ext4 >/dev/null && sudo -n true; echo $?").stdout.strip() != "0":
        return check(False, "VOLUME: NOT MEASURED, losetup / mkfs.ext4 / sudo are not there")
    import tempfile
    base = pathlib.Path(tempfile.mkdtemp(prefix="adq-vol-"))
    img, mnt = base / "v.img", base / "m"
    mnt.mkdir()

    def sudo(*a):
        return sh("sudo", "-n", *a)
    sh("truncate", "-s", "6G", str(img))
    sudo("mkfs.ext4", "-q", "-F", str(img))
    loop = sudo("losetup", "-f", "--show", str(img)).stdout.strip()
    ok = bool(loop) and sudo("mount", loop, str(mnt)).returncode == 0
    if not ok:
        sudo("losetup", "-d", loop)
        return check(False, "VOLUME: the file system could not be mounted")
    sudo("chown", "0:10001", str(mnt))
    sudo("chmod", "2775", str(mnt))
    st = make_stack(name, "f7")
    st.cols[0]["vol"] = str(mnt)
    try:
        if not st.start_ch() or not st.start(0):
            return check(False, "VOLUME: the collector did not start")
        sh("docker", "update", "--cpus", "0.1", st.ch)
        big = adq.Sender(st, rate=20, size=1_000_000, prefix="Vb", clients=2)
        small = adq.Sender(st, rate=100, size=0, prefix="Vs", clients=2)
        big.start()
        small.start()
        t0 = time.time()
        while time.time() - t0 < 600:
            used, cap = queue_fill(st)
            if cap and used >= 0.4 * cap:
                break
            time.sleep(2)
        free_kib = int(sh("sh", "-c", f"df -k --output=avail {mnt} | tail -1").stdout.strip() or 0)
        fill_kib = max(0, free_kib - 1024)
        r = sudo("fallocate", "-l", f"{fill_kib}K", str(mnt / "filler"))
        free_after = sh("sh", "-c", f"df -k --output=avail {mnt} | tail -1").stdout.strip()
        print(f"     VOLUME filled from outside: {fill_kib // 1024} MiB written (rc {r.returncode}), free now {free_after} KiB; queue was {used / 1048576:.0f} of {cap / 1048576:.0f} MiB", flush=True)
        check(r.returncode == 0, "VOLUME: the volume could be filled to the last MiB")
        before = statuses_text(big, small)
        t1 = time.time()
        while time.time() - t1 < 300:
            time.sleep(10)
            print(f"     VOLUME t={int(time.time() - t1)} s: ready {st.ready(0)}; queue {queue_fill(st)[0] / 1048576:.0f} MiB; answers {statuses_text(big, small)}", flush=True)
        oom, exitc, running = state(st)
        log = st.logs(0, 4000)
        bad = [l[:300] for l in log.splitlines() if any(w in l.lower() for w in ("no space", "enospc", "error", "failed", "panic", "fatal"))]
        print(f"     VOLUME after 5 minutes: running {running}, ready {st.ready(0)}, OOM {oom}, exit {exitc}; answers before the fill {before}, now {statuses_text(big, small)}", flush=True)
        print(f"     VOLUME the log: {len(bad)} lines with an error word; the first and the last 5:\n        " + "\n        ".join(bad[:1] + bad[-5:]), flush=True)
        sudo("rm", "-f", str(mnt / "filler"))
        sh("docker", "update", "--cpus", "64", st.ch)
        time.sleep(30)
        print(f"     VOLUME the filler is removed; ready {st.ready(0)}; answers {statuses_text(big, small)}", flush=True)
        for sd in (big, small):
            sd.abandon = True
            sd.stop()
        for sd in (big, small):
            adq.settle(st, sd, secs=600)
        fb, fs = adq.figures(st, big, "VOLUME big"), adq.figures(st, small, "VOLUME small")
        print(f"     VOLUME difference after the file is removed and ClickHouse is back: big {fb['diff']} (ids {fb['diff_ids']}), small {fs['diff']} (ids {fs['diff_ids']}), extra {fb['extra'] + fs['extra']} (reported, not asserted)", flush=True)
    finally:
        st.close()
        sudo("umount", "-l", str(mnt))
        sudo("losetup", "-d", loop)


def main():
    if sh("docker", "version").returncode:
        raise SystemExit("docker is needed")
    names = [v for v in os.environ.get("VARIANT", "disk-final,disk").split(",") if v]
    ran = 0
    for name in names:
        for s in SECTIONS:
            if name == "disk" and s not in ("1",):
                continue  # the mutant is only the control of section 1
            ran += 1
            print(f"--- section {s} {name}", flush=True)
            {"1": sec1, "2": sec2, "3": sec3, "4": sec4, "5": sec5, "6": sec6, "7": sec7}[s](name)
    adq.check(ran > 0, f"SECTION and VARIANT choose at least one section ({ran} ran)")
    print(f"{'FAIL' if adq.failures else 'PASS'}: {len(adq.failures)} failures", flush=True)
    sys.exit(1 if adq.failures else 0)


if __name__ == "__main__":
    main()
