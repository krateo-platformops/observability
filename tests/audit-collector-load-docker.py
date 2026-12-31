#!/usr/bin/env python3
"""Many large requests at once against the audit collector (otel-collector-daemonset 0.1.65): who dies, how much memory, and what stops it.

Measured: 20 senders at once, each one request of 7.5 MB, kill the collector with the queue on DISK (container exit 137, OOMKilled);
with the memory queue it stays alive and refuses the rest with 503. Every request here holds ONE large record; many small records in a request need more memory. One after the other, all 40 requests of that size are accepted.

The same render as audit-disk-queue-docker.py (the chart's own exporter, queue, memory limiter, receiver limits), many variants:
  memq         the memory queue with the memory limit and GOMEMLIMIT the chart renders (control: does not die)
  disk         the disk queue as shipped (the MUTANT: without any remedy; must die at 20 x 7.5 MB, or the test did not reproduce the fault)
  disk-gomem   disk, GOMEMLIMIT=400MiB in the same 512m container
  disk-1g      disk, container limit 1g, GOMEMLIMIT=800MiB
  disk-4mib    disk, max_request_body_size 4 MiB (a request over it is answered 400 at once)
  disk-lim     disk, the memory limiter checks every 100ms and starts lower (limit 60 %, spike 20 %)
For each variant: sizes 7.5, 4 and 1 MB x 2, 4, 8, 12, 20 senders at once (one request each, all released together). Per run: accepted, refused (503/429), no answer
(reset / timeout), the peak memory of the container (cgroup memory.peak, and the sample with the highest use: anon, file, mapped, dirty), whether it was
OOM-killed, and whether it accepts a small request afterwards. One heap profile (pprof, heap?debug=1: top allocation sites) at the first run that passes 250 MiB.
GOAL of a remedy: at every point nobody dies, every answer other than 200 is 503 or 429 (400 only for a request over the 4 MiB limit), and after the load a small
request is accepted. Run: VARIANT=disk python3 tests/audit-collector-load-docker.py [repo-root]   (VARIANT=a,b,c; default all)  Needs docker, helm, PyYAML, cgroup v2."""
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

spec = importlib.util.spec_from_file_location("adq", pathlib.Path(__file__).resolve().parent / "audit-disk-queue-docker.py")
adq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adq)
sh, post, body, check, NETERR = adq.sh, adq.post, adq.body, adq.check, adq.NETERR

SIZES = [float(x) for x in os.environ.get("SIZES", "7.5,4,1").split(",")]
CONC = [int(x) for x in os.environ.get("CONC", "2,4,8,12,20").split(",")]
VARIANTS = {}  # name -> (disk, mem, env, mut, kind)


def add_pprof(cfg):
    cfg["extensions"]["pprof"] = {"endpoint": "0.0.0.0:1777"}
    cfg["service"]["extensions"] = list(cfg["extensions"])


def mut_4mib(cfg):
    add_pprof(cfg)
    cfg["receivers"]["otlp"]["protocols"]["http"]["max_request_body_size"] = 4 * 1024 * 1024


def mut_lim(cfg):
    add_pprof(cfg)
    cfg["processors"]["memory_limiter"].update({"check_interval": "100ms", "limit_percentage": 60, "spike_limit_percentage": 20})


VARIANTS["memq"] = (False, None, None, add_pprof, "control")  # None: the memory limit and GOMEMLIMIT as the chart renders them
VARIANTS["disk"] = (True, "512m", [], add_pprof, "mutant")
VARIANTS["disk-gomem"] = (True, "512m", ["GOMEMLIMIT=400MiB"], add_pprof, "remedy")
VARIANTS["disk-1g"] = (True, "1g", ["GOMEMLIMIT=800MiB"], add_pprof, "remedy")
VARIANTS["disk-4mib"] = (True, "512m", [], mut_4mib, "remedy")
VARIANTS["disk-lim"] = (True, "512m", [], mut_lim, "remedy")


def cgroup_dir(cid):
    for p in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope", f"/sys/fs/cgroup/docker/{cid}"):
        if os.path.isdir(p):
            return p
    return None


def readint(path):
    try:
        return int(open(path).read().strip())
    except Exception:  # noqa: BLE001
        return None


def memstat(d):
    out = {}
    try:
        for ln in open(d + "/memory.stat"):
            k, v = ln.split()
            out[k] = int(v)
    except Exception:  # noqa: BLE001
        pass
    return out


def heap_top(port):
    """Top allocation sites of the heap profile (inuse_space), as text lines, and the MemStats HeapInuse / Sys."""
    try:
        txt = urllib.request.urlopen(f"http://127.0.0.1:{port}/debug/pprof/heap?debug=1", timeout=5).read().decode()
    except Exception as e:  # noqa: BLE001
        return [f"(no heap profile: {type(e).__name__})"]
    sites = []
    blocks = re.split(r"\n(?=\d+: \d+ \[)", txt)
    for b in blocks:
        m = re.match(r"(\d+): (\d+) \[(\d+): (\d+)\]", b)
        if not m:
            continue
        frames = re.findall(r"#\t0x[0-9a-f]+\t([^\t+]+)", b)
        sites.append((int(m.group(2)), ">".join(f.split("/")[-1] for f in frames[:3])))
    sites.sort(reverse=True)
    ms = {k: v for k, v in re.findall(r"# (HeapInuse|HeapAlloc|Sys|StackInuse|HeapReleased) = (\d+)", txt)}
    return [f"MemStats {ms}"] + [f"{n / 1048576:7.1f} MiB  {name}" for n, name in sites[:7]]


def reset(st):
    """A fresh container (and a fresh empty volume for the disk variants)."""
    c = st.cols[0]
    sh("docker", "rm", "-f", c["name"])
    if st.disk:
        sh("docker", "volume", "rm", "-f", c["vol"])
        sh("docker", "volume", "create", c["vol"])
        sh("docker", "run", "--rm", "-v", f"{c['vol']}:/v", "busybox", "sh", "-c", "chown 0:10001 /v && chmod 2775 /v")
    return st.start(0)


def run_one(st, size_mb, conc, want_heap):
    c = st.cols[0]
    cid = sh("docker", "inspect", "-f", "{{.Id}}", c["name"]).stdout.strip()
    cg = cgroup_dir(cid)
    samp = {"max": 0, "stat": {}, "peak": None, "heap": None, "stop": False}

    def sampler():
        while not samp["stop"]:
            if cg:
                cur = readint(cg + "/memory.current")
                if cur is not None:
                    if cur > samp["max"]:
                        samp["max"], samp["stat"] = cur, memstat(cg)
                    if want_heap and samp["heap"] is None and cur > 250 * 1048576:
                        samp["heap"] = heap_top(c["pprof"])
                pk = readint(cg + "/memory.peak")
                if pk is not None:
                    samp["peak"] = pk
            time.sleep(0.15)
    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    size = int(size_mb * 1_000_000)
    bar = threading.Barrier(conc)
    res, lock = [], threading.Lock()

    def one(i):
        data = body([f"LOAD-{adq.RUN}-{size_mb}-{conc}-{i}"], size)
        bar.wait()
        t0 = time.time()
        code = post(c["port"], data, timeout=120)
        with lock:
            res.append((code, round(time.time() - t0, 1)))
    ts = [threading.Thread(target=one, args=(i,)) for i in range(conc)]
    [t.start() for t in ts]
    [t.join(timeout=200) for t in ts]
    time.sleep(1)
    samp["stop"] = True
    th.join(timeout=3)
    ins = sh("docker", "inspect", "-f", "{{.State.OOMKilled}} {{.State.ExitCode}} {{.RestartCount}} {{.State.Running}}", c["name"]).stdout.split()
    oom, exitc, running = ins[0] == "true", ins[1], ins[3] == "true"
    # after the load: does it accept a small request?
    back = None
    if running:
        t0 = time.time()
        while time.time() - t0 < 60:
            if post(c["port"], body([f"LOADP-{adq.RUN}-{time.time_ns()}"]), timeout=5) == 200:
                back = round(time.time() - t0, 1)
                break
            time.sleep(1)
    kinds = {}
    for code, _ in res:
        kinds[code] = kinds.get(code, 0) + 1
    return dict(res=res, kinds=kinds, oom=oom, exit=exitc, running=running, back=back, peak=samp["peak"] or samp["max"], stat=samp["stat"], heap=samp["heap"], seen=samp["max"])


def mib(n):
    return f"{n / 1048576:.0f}" if n else "?"


def variant(name):
    disk, mem, env, mut, kind = VARIANTS[name]
    print(f"--- {name} ({kind}: disk={disk}, container {mem}, env {env})", flush=True)
    st = adq.Stack("ld" + re.sub(r"[^a-z0-9]", "", name), disk, mut=mut)
    if mem:
        st.mem, st.env = mem, env
    print(f"     STACK {name}: container limit {st.mem}, env {st.env}", flush=True)
    table = {}
    try:
        if not st.start_ch():
            return
        heap_done = False
        for size in SIZES:
            died_at = None
            for conc in CONC:
                if died_at:
                    print(f"     LOAD {name} {size} MB x {conc}: not run (it died at {died_at})", flush=True)
                    continue
                if not reset(st):
                    check(False, f"{name}: the collector did not start")
                    return
                r = run_one(st, size, conc, want_heap=not heap_done and size >= 7)
                if r["heap"]:
                    heap_done = True
                    print(f"     HEAP {name} at {size} MB x {conc} (first run above 250 MiB):", flush=True)
                    for ln in r["heap"]:
                        print("        " + ln, flush=True)
                s = r["stat"]
                print(f"     LOAD {name} {size} MB x {conc}: answers {dict((str(k), v) for k, v in r['kinds'].items())}, slowest {max((x[1] for x in r['res']), default=0)} s; "
                      f"peak {mib(r['peak'])} MiB (highest sample {mib(r['seen'])}: anon {mib(s.get('anon'))}, file {mib(s.get('file'))}, mapped {mib(s.get('file_mapped'))}, dirty {mib(s.get('file_dirty'))}); "
                      f"OOM {r['oom']} exit {r['exit']} running {r['running']}; accepts a small request again after {r['back']} s", flush=True)
                ok_codes = (200, 503, 429) + ((400,) if name == "disk-4mib" and size > 4.2 else ())
                bad = [k for k in r["kinds"] if k not in ok_codes]
                survived = r["running"] and not r["oom"] and r["back"] is not None
                table[(size, conc)] = (survived and not bad)
                if not survived:
                    died_at = conc
                if kind != "mutant":
                    check(survived, f"{name} {size} MB x {conc}: nobody dies and a small request is accepted afterwards (OOM {r['oom']}, running {r['running']}, back {r['back']})")
                    check(not bad, f"{name} {size} MB x {conc}: every answer is 200, 503 or 429{' (or 400 over 4 MiB)' if name == 'disk-4mib' else ''} ({bad})")
        if kind == "mutant":
            check(not table.get((7.5, 20), True) if (7.5 in SIZES and 20 in CONC) else True, f"{name}: the MUTANT (no remedy) does not survive 20 x 7.5 MB, so this test reproduces the fault")
        print(f"     SUMMARY {name}: " + ", ".join(f"{s}MB x{c}={'ok' if v else 'FAIL'}" for (s, c), v in sorted(table.items())), flush=True)
    finally:
        st.close()


def main():
    if sh("docker", "version").returncode:
        raise SystemExit("docker is needed")
    want = [v for v in os.environ.get("VARIANT", "").split(",") if v] or list(VARIANTS)
    for name in want:
        variant(name)
    print(f"{'FAIL' if adq.failures else 'PASS'}: {len(adq.failures)} failures", flush=True)
    sys.exit(1 if adq.failures else 0)


if __name__ == "__main__":
    main()
