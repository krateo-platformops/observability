#!/usr/bin/env python3
"""The tenant shipper's rendered config, run in the pinned collector image (otel-collector-daemonset 0.1.41).

The chart is rendered (tenantShipper on) and the rendered ConfigMap runs as rendered, in the image
and with the container securityContext the DaemonSet carries (root, no capabilities, read-only root
filesystem, no privilege escalation), over a fake /var/log/pods tree. Docker cannot give it an API
server, so two things differ from a cluster, each declared here and nowhere else:
  * `k8sattributes/tenant` becomes a `transform` that sets vcluster.pod.name and vcluster.namespace
    from a table keyed by pod uid, and plants hostile extras on every mapped pod: a resource
    attribute vcluster.loft.sh/token-sentinel and k8s.node.name, which the allowlist must
    drop. The real annotation extraction is held by the render test (exactly two annotations, no
    key_regex) and, with a real syncer, by the kind suite.
  * the clickhouse exporter becomes a file exporter in the routing part (part 1). In part 2 it stays
    the real clickhouse exporter, against a real ClickHouse, only its endpoint changing.
Pods: tenant-a (two mapped pods and one the syncer did not make), tenant-b, a DECOY namespace
tenant-ab, and a host-only namespace. The stub maps tenant-b, tenant-ab and the host-only pods too,
so their absence from tenant-a's output is the glob's doing and nothing else's.

Part 1, routing (file exporter):
  1. isolation: shipper A's rows are tenant-a's two pods and nothing else. Positive control: the same
     pipeline with a wide glob carries tenant-b, the decoy and the host-only pod, so the harness can see them.
  2. the glob boundary: tenant-a_ does not match tenant-ab (the decoy has lines, none arrive).
  3. names: k8s.pod.name and k8s.namespace.name are the virtual ones, host.pod.name is the host pod's.
  4. stripped: the resource keys are inside the allowlist, no log.file.path, k8s.node.name, k8s.pod.uid
     or vcluster.* helper key, and the hostile log attribute is gone. Set differences are printed.
  5. the token sentinel appears nowhere in the output bytes. Control: without transform/tenant-names
     the same sentinel reaches the output.
  6. a pod with no mapping (the control-plane stand-in) yields no row. Control: without filter/unmapped it does.
  7. the agent's redaction still applies: an eyJ... line is <REDACTED-JWT>.
  8. two shippers on one node (same /var/log/pods, separate checkpoint directories) are both exact.
     Negative control: two on the SAME directory are not clean; what happens is printed.
  9. a restart with the checkpoint kept loses and duplicates nothing, while lines keep being written.
 10. `otelcol-contrib validate` accepts the unmodified rendered config.
Part 2, the real exporter against ClickHouse 26.10.3.7 (the version a production cluster runs):
 11. the user is chlog-writer with INSERT on otel_logs and nothing else; rows arrive through the real
     exporter, and the server's query log shows no access-denied for it.
 12. the persistent queue: ClickHouse is stopped while lines are written, the shipper is stopped, then
     ClickHouse and the shipper start again: no line is missing. Control: with an in-memory queue the
     same run loses lines, so the run can see a loss.

Run: python3 tests/tenant-shipper-docker.py [repo-root]
Needs docker and helm, with the images already present (nothing is pulled), and PyYAML.
Exit 0 = every check passed.
"""
import base64
import copy
import json
import pathlib
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

CHART = "charts/otel-collector-daemonset"
HELPER = "python:3.12-alpine"
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
SENTINEL = "SENTINEL-TOKEN-do-not-ship-9f3a"
def _b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


# Built at run time from random parts, so no token-shaped literal is committed.
JWT = ".".join([_b64({"alg": "HS256"}), _b64({"sub": secrets.token_hex(8), "marker": "tship-" + secrets.token_hex(4)}),
                base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")])
ALLOWED = {"k8s.pod.name", "k8s.namespace.name", "k8s.container.name", "k8s.container.restart_count", "host.pod.name"}

# name: (host namespace, host pod, uid, (virtual pod, virtual namespace) or None)
PODS = {
    "pa1": ("tenant-a", "pa1", "11111111-aaaa-4aaa-8aaa-000000000001", ("vp-a1", "vns-a")),
    "pa2": ("tenant-a", "pa2", "11111111-aaaa-4aaa-8aaa-000000000002", ("vp-a2", "vns-a")),
    "pa3": ("tenant-a", "pa3", "11111111-aaaa-4aaa-8aaa-000000000003", None),
    "pb1": ("tenant-b", "pb1", "22222222-bbbb-4bbb-8bbb-000000000001", ("vp-b1", "vns-b")),
    "pab1": ("tenant-ab", "pab1", "33333333-cccc-4ccc-8ccc-000000000001", ("vp-ab1", "vns-ab")),
    "host1": ("krateo-system", "host1", "44444444-dddd-4ddd-8ddd-000000000001", ("vp-h1", "vns-h")),
}
LINES = 200

FAILS, CLEAN = [], []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)
    return cond


def sh(*args, check=True, **kw):
    r = subprocess.run(list(args), capture_output=True, text=True, **kw)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(args[:6])}... rc={r.returncode}\n{r.stdout[-800:]}{r.stderr[-800:]}")
    return r


# --- the render ----------------------------------------------------------------------------------

def render(root, tenant_ns, child, composition="0a1b2c3d-1111-2222-3333-444455556666"):
    require_vendored(str(root / CHART))
    values = {"hostAgent": {"enabled": False},
              "global": {"compositionId": composition},
              "tenantShipper": {"enabled": True, "name": f"{child}-ship", "tenantNamespace": tenant_ns, "childName": child,
                                "endpoint": f"{child}-clickhouse.{tenant_ns}.svc:9000", "secretName": f"{child}-chlog-writer"}}
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    try:
        out = sh("helm", "template", "ship", str(root / CHART), "-n", "krateo-tenant-logs", "-f", f.name).stdout
    finally:
        pathlib.Path(f.name).unlink()
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return ottl_text.load(cm["data"]["relay"]), cm["data"]["relay"], ds["spec"]["template"]["spec"]


def stub_statements(mapping, hostile=True):
    st = []
    for name, (ns, pod, uid, virt) in PODS.items():
        if not virt or name not in mapping:
            continue
        cond = f'attributes["k8s.pod.uid"] == "{uid}"'
        st.append(f'set(attributes["vcluster.pod.name"], "{virt[0]}") where {cond}')
        st.append(f'set(attributes["vcluster.namespace"], "{virt[1]}") where {cond}')
        if hostile:
            st.append(f'set(attributes["vcluster.loft.sh/token-sentinel"], "{SENTINEL}") where {cond}')
            st.append(f'set(attributes["k8s.node.name"], "node-1") where {cond}')
    return st


def routing_config(relay, glob=None, mapping=None, no_names=False, no_filter=False, ckpt=True):
    """The rendered config with the two declared changes."""
    cfg = copy.deepcopy(relay)
    pipe = cfg["service"]["pipelines"]["logs"]
    procs = []
    for p in pipe["processors"]:
        if p == "k8sattributes/tenant":
            cfg["processors"]["transform/stub"] = {"error_mode": "ignore", "log_statements": [
                {"context": "resource", "statements": stub_statements(mapping or set(PODS))}]}
            procs.append("transform/stub")
        elif p == "transform/tenant-names" and no_names:
            continue
        elif p == "filter/unmapped" and no_filter:
            continue
        else:
            procs.append(p)
    pipe["processors"] = procs
    pipe["exporters"] = ["file"]
    cfg["exporters"] = {"file": {"path": "/out/logs.jsonl", "append": True, "flush_interval": "200ms"}}
    if glob:
        cfg["receivers"]["filelog"]["include"] = [glob]
    if not ckpt:
        cfg["receivers"]["filelog"].pop("storage", None)
    return cfg


# --- containers ----------------------------------------------------------------------------------

WRITER = """
import os, sys, time, datetime, json
mode, count, rate = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
pods = json.loads(sys.argv[4])
files = {}
for tag, (ns, pod, uid) in pods.items():
    d = f"/pods/{ns}_{pod}_{uid}/app"
    os.makedirs(d, exist_ok=True)
    files[tag] = open(d + "/0.log", "a", buffering=1)
def line(tag, n):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")
    body = json.dumps({"tag": tag, "n": n})
    files[tag].write(f"{ts} stdout F {body}\\n")
n = 0
while n < count and not os.path.exists("/ctl/stop"):
    n += 1
    for tag in files:
        line(tag, n)
    if rate:
        time.sleep(rate)
open("/ctl/last", "w").write(str(n))
"""

JWT_LINE = """
import os, datetime, json, sys
ns, pod, uid, jwt = sys.argv[1:5]
d = f"/pods/{ns}_{pod}_{uid}/app"
os.makedirs(d, exist_ok=True)
ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")
open(d + "/0.log", "a").write(ts + " stdout F " + json.dumps({"tag": "jwt", "n": 0, "note": "token " + jwt}) + "\\n")
"""


class Env:
    """A set of docker volumes (pods, ctl) shared by several shippers, each with its own checkpoint and out."""

    def __init__(self, image, sc):
        self.id = "tship-" + uuid.uuid4().hex[:8]
        self.image, self.sc = image, sc
        self.vols = {}
        self.shippers = {}
        CLEAN.append(self)
        for v in ("pods", "ctl"):
            self.vol(v)
        self.helper("import os;[os.chmod(p,0o755) for p in ('/pods','/ctl')]")

    def vol(self, key):
        name = f"{self.id}-{key}"
        if key not in self.vols:
            sh("docker", "volume", "create", name)
            self.vols[key] = name
        return self.vols[key]

    def helper(self, code, *argv, mounts=(), stdin=None, detach=None):
        m = [x for k in ("pods", "ctl") for x in ("-v", f"{self.vols[k]}:/{k}")]
        m += [x for k, p in mounts for x in ("-v", f"{self.vol(k)}:{p}")]
        base = ["docker", "run", "--pull=missing"]
        base += ["-d", "--name", f"{self.id}-{detach}"] if detach else ["--rm", "-i"]
        return sh(*base, *m, HELPER, "python3", "-c", code, *argv, input=stdin).stdout

    def write_lines(self, pods, count, rate=0, detach=None):
        spec = {t: [PODS[t][0], PODS[t][1], PODS[t][2]] for t in pods}
        return self.helper(WRITER, "n", str(count), str(rate), json.dumps(spec), detach=detach)

    def start(self, name, cfg, ckpt="ckpt", out=None, user=True, extra_env=(), network=None):
        out = out or f"out-{name}"
        for k in (ckpt, out, f"conf-{name}"):
            self.vol(k)
        self.helper("import os;os.chmod('/o',0o755);os.chmod('/c',0o755)", mounts=[(out, "/o"), (ckpt, "/c")])
        self.helper("open('/conf/relay.yaml','w').write(__import__('sys').stdin.read())", mounts=[(f"conf-{name}", "/conf")],
                    stdin=ottl_text.dump(cfg))
        sc, args = self.sc, []
        if "runAsUser" in sc:
            args += ["--user", f"{sc['runAsUser']}:{sc.get('runAsGroup', 0)}"]
        args += [x for c in sc.get("capabilities", {}).get("drop", []) for x in ("--cap-drop", c)]
        if sc.get("readOnlyRootFilesystem"):
            args.append("--read-only")
        if sc.get("allowPrivilegeEscalation") is False:
            args += ["--security-opt", "no-new-privileges"]
        for e in extra_env:
            args += ["-e", e]
        if network:
            args += ["--network", network]
        cname = f"{self.id}-{name}"
        sh("docker", "rm", "-f", cname, check=False)
        sh("docker", "run", "-d", "--name", cname, *args, "-e", "MY_POD_IP=127.0.0.1",
           "-v", f"{self.vols['pods']}:/var/log/pods:ro", "-v", f"{self.vols[ckpt]}:/var/lib/otelcol",
           "-v", f"{self.vols[out]}:/out", "-v", f"{self.vols[f'conf-{name}']}:/conf:ro",
           self.image, "--config", "/conf/relay.yaml")
        self.shippers[name] = (cname, out)
        return cname

    def logs(self, name):
        r = sh("docker", "logs", self.shippers[name][0], check=False)
        return r.stdout + r.stderr

    def running(self, name):
        return sh("docker", "inspect", "-f", "{{.State.Running}}", self.shippers[name][0], check=False).stdout.strip() == "true"

    def ready(self, name, times=1):
        for _ in range(60):
            if self.logs(name).count("Everything is ready") >= times:
                return True
            if not self.running(name):
                return False
            time.sleep(0.5)
        return False

    def stop(self, name, how="stop"):
        sh("docker", how, *(["-t", "30"] if how == "stop" else []), self.shippers[name][0])

    def begin(self, name):
        sh("docker", "start", self.shippers[name][0])

    def records(self, name):
        """[(resource attributes, log attributes, body)] from the shipper's file exporter, plus the raw bytes."""
        out = self.shippers[name][1]
        raw = self.helper("import sys,os\nif os.path.exists('/o/logs.jsonl'): sys.stdout.write(open('/o/logs.jsonl').read())",
                          mounts=[(out, "/o")])
        recs = []
        for line in raw.rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
            for rl in json.loads(line).get("resourceLogs", []):
                res = {a["key"]: next(iter(a["value"].values())) for a in rl.get("resource", {}).get("attributes", [])}
                for sl in rl.get("scopeLogs", []):
                    for rec in sl.get("logRecords", []):
                        att = {a["key"]: next(iter(a["value"].values())) for a in rec.get("attributes", [])}
                        recs.append((res, att, rec["body"].get("stringValue", "")))
        return recs, raw

    def settle(self, name, quiet=20, limit=150):
        prev, since, end = -1, time.monotonic(), time.monotonic() + limit
        while time.monotonic() < end and time.monotonic() - since < quiet:
            n = len(self.records(name)[0])
            if n != prev:
                prev, since = n, time.monotonic()
            time.sleep(2)
        return prev

    def close(self):
        for n, (c, _) in self.shippers.items():
            sh("docker", "rm", "-f", c, check=False)
        sh("docker", "rm", "-f", f"{self.id}-w", check=False)
        for v in self.vols.values():
            sh("docker", "volume", "rm", "-f", v, check=False)


def parse(body):
    try:
        b = json.loads(body)
        return b if isinstance(b, dict) else {}
    except ValueError:
        return {}


def tags(recs):
    out = {}
    for res, att, body in recs:
        b = parse(body)
        if "tag" in b:
            out.setdefault(b["tag"], []).append(b.get("n"))
    return out


def exact(seen, n):
    return sorted(seen) == list(range(1, n + 1))


# --- part 1 --------------------------------------------------------------------------------------

def part1(root, image, sc, relay_a, relay_b, raw_a, pod_spec):
    env = Env(image, sc)
    glob_a = relay_a["receivers"]["filelog"]["include"][0]
    check(glob_a == "/var/log/pods/tenant-a_*/*/*.log" and relay_b["receivers"]["filelog"]["include"][0] == "/var/log/pods/tenant-b_*/*/*.log",
          f"rendered globs: {glob_a} and {relay_b['receivers']['filelog']['include'][0]}")
    env.write_lines(list(PODS), LINES)
    env.helper(JWT_LINE, *PODS["pa1"][:3], JWT)
    # Shippers A and B on one node: the same /var/log/pods, separate checkpoint directories and outputs.
    env.start("a", routing_config(relay_a), ckpt="ckpt-a")
    env.start("b", routing_config(relay_b), ckpt="ckpt-b")
    env.start("wide", routing_config(relay_a, glob="/var/log/pods/*/*/*.log"), ckpt="ckpt-w")
    env.start("nonames", routing_config(relay_a, no_names=True, no_filter=True), ckpt="ckpt-n")
    for n in ("a", "b", "wide", "nonames"):
        if not check(env.ready(n), f"shipper {n} started ({'ready' if env.running(n) else env.logs(n)[-400:]})"):
            return env
    sizes = {n: env.settle(n) for n in ("a", "b", "wide", "nonames")}
    print(f"INFO rows: {sizes}")
    a, raw = env.records("a")
    ta = tags(a)
    # 1, 2
    check(set(ta) == {"pa1", "pa2", "jwt"} and not ({"pb1", "pab1", "host1", "pa3"} & set(ta)),
          f"1. A carries tenant-a's two pods and the redaction line, nothing else ({ {k: len(v) for k, v in ta.items()} })")
    check(exact(ta.get("pa1", []), LINES) and exact(ta.get("pa2", []), LINES),
          f"1. A has every line of both pods exactly once ({len(ta.get('pa1', []))}, {len(ta.get('pa2', []))} rows)")
    tw = tags(env.records("wide")[0])
    check({"pb1", "pab1", "host1"} <= set(tw), f"1. CONTROL the wide glob sees tenant-b, the decoy and the host-only pod ({sorted(tw)})")
    check("pab1" in tw and "pab1" not in ta and len(tw.get("pab1", [])) == LINES,
          f"2. the decoy tenant-ab has {len(tw.get('pab1', []))} lines on the node and none reach tenant-a_'s shipper")
    tb = tags(env.records("b")[0])
    check(set(tb) == {"pb1"} and exact(tb["pb1"], LINES), f"1. B carries tenant-b's pod only ({ {k: len(v) for k, v in tb.items()} })")
    # 3
    names = {(parse(body).get("tag"), res.get("k8s.pod.name"), res.get("k8s.namespace.name"), res.get("host.pod.name"))
             for res, att, body in a if parse(body).get("tag") in ("pa1", "pa2")}
    check(names == {("pa1", "vp-a1", "vns-a", "pa1"), ("pa2", "vp-a2", "vns-a", "pa2")},
          f"3. virtual pod and namespace names, host pod name kept ({sorted(names)})")
    # 4
    keys = set().union(*[set(res) for res, _, _ in a])
    extra = sorted(keys - ALLOWED)
    print(f"INFO resource keys out: {sorted(keys)}; outside the allowlist: {extra}")
    check(not extra, "4. every resource key is inside the allowlist")
    ctl_keys = set().union(*[set(res) for res, _, _ in env.records("nonames")[0]])
    check({"k8s.node.name", "k8s.pod.uid", "vcluster.pod.name"} <= ctl_keys,
          f"4. CONTROL without transform/tenant-names the node name, pod uid and helper keys are in the output ({sorted(ctl_keys - ALLOWED)})")
    logkeys = set().union(*[set(att) for _, att, _ in a])
    print(f"INFO log attribute keys out: {sorted(logkeys)}")
    check(not ({"log.file.path"} & logkeys) and not [k for k in keys | logkeys if k.startswith("vcluster") or k in ("k8s.node.name", "k8s.pod.uid", "log.file.path")],
          "4. no log.file.path, k8s.node.name, k8s.pod.uid or vcluster.* key anywhere")
    check(logkeys <= {"log.iostream", "logtag"}, f"4. log attributes are the container parser's own and nothing more ({sorted(logkeys)})")
    # 5
    n_rows = len(env.records("nonames")[0])
    check(SENTINEL.encode() not in raw.encode(), f"5. the token sentinel is in none of A's {len(raw)} output bytes")
    check(SENTINEL in env.records("nonames")[1], "5. CONTROL without transform/tenant-names the sentinel reaches the output")
    # 6
    check("pa3" not in ta, "6. the pod the syncer did not make yields no row")
    check("pa3" in tags(env.records("nonames")[0]), f"6. CONTROL without filter/unmapped it does ({n_rows} rows)")
    # 7
    jwt = [b for _, _, b in a if parse(b).get("tag") == "jwt"]
    check(len(jwt) == 1 and "<REDACTED-JWT>" in jwt[0] and JWT[:12] not in jwt[0] and JWT[:12] not in raw,
          f"7. the JWT line is redacted ({jwt[0][:90] if jwt else 'no row'})")
    # 8: same checkpoint directory for two shippers
    env.start("dup1", routing_config(relay_a), ckpt="ckpt-same", out="out-dup1")
    env.start("dup2", routing_config(relay_a), ckpt="ckpt-same", out="out-dup2")
    time.sleep(2)
    ok1, ok2 = env.ready("dup1"), env.ready("dup2")
    time.sleep(30)
    dup_a, dup_b = tags(env.records("dup1")[0]), tags(env.records("dup2")[0])
    msg = env.logs("dup2")[-300:].replace("\n", " ")
    clean = all(exact(d.get("pa1", []), LINES) and exact(d.get("pa2", []), LINES) for d in (dup_a, dup_b))
    print(f"INFO same checkpoint dir: dup1 ready={ok1} rows={sum(map(len, dup_a.values()))}; dup2 ready={ok2} running={env.running('dup2')} rows={sum(map(len, dup_b.values()))}; dup2 log tail: {msg}")
    check(not clean, "8. CONTROL two shippers on ONE checkpoint directory are not both clean (the reason the directory is per shipper)")
    check(exact(ta["pa1"], LINES) and exact(tb["pb1"], LINES), "8. two shippers on one node with separate directories are both exact")
    return env


def part1_restart(env, relay_a):
    """9. A restart with the checkpoint kept, while lines keep being written."""
    e = Env(env.image, env.sc)
    e.start("r", routing_config(relay_a), ckpt="ckpt-r")
    check(e.ready("r"), "9. shipper started")
    e.write_lines(["pa1", "pa2"], 1000000, 0.01, detach="w")
    time.sleep(6)
    e.stop("r")
    time.sleep(6)
    e.begin("r")
    check(e.ready("r", 2), "9. shipper ready again after the restart")
    time.sleep(6)
    e.helper("open('/ctl/stop','w')")
    sh("docker", "wait", f"{e.id}-w")
    last = int(e.helper("print(open('/ctl/last').read())").strip())
    e.settle("r")
    t = tags(e.records("r")[0])
    for p in ("pa1", "pa2"):
        seen = t.get(p, [])
        missing, dups = sorted(set(range(1, last + 1)) - set(seen)), len(seen) - len(set(seen))
        check(not missing and not dups and last > 500, f"9. {p}: {last} lines written across a restart, {len(missing)} missing, {dups} duplicated")


# --- part 2 --------------------------------------------------------------------------------------

def ch_exec(name, sql, stdin=None, user=None, password=None):
    cmd = ["docker", "exec", *(["-i"] if stdin is not None else []), name, "clickhouse-client"]
    if user:
        cmd += ["--user", user, f"--password={password}"]  # one argument: a urlsafe password may start with "-"
    cmd += ["-q", sql]
    return sh(*cmd, check=False, input=stdin)


def part2(root, image, sc, relay_a):
    net = f"tship-net-{uuid.uuid4().hex[:6]}"
    sh("docker", "network", "create", net)
    chname = f"tship-ch-{uuid.uuid4().hex[:6]}"
    pw = secrets.token_urlsafe(24)
    envs = []
    try:
        sh("docker", "run", "-d", "--name", chname, "--network", net, CH_IMAGE)
        for _ in range(90):
            if ch_exec(chname, "SELECT 1").stdout.strip() == "1":
                break
            time.sleep(1)
        else:
            return check(False, "ClickHouse answered")
        ddl = (pathlib.Path(root) / "tests/fixtures/otel_logs.sql").read_text()
        r = ch_exec(chname, ddl)
        check(r.returncode == 0, f"(setup) otel_logs from tests/fixtures/otel_logs.sql ({r.stderr.strip()[:120] or 'ok'})")
        r = ch_exec(chname, f"CREATE USER `chlog-writer` IDENTIFIED WITH sha256_password BY '{pw}'")
        r2 = ch_exec(chname, "GRANT INSERT ON default.otel_logs TO `chlog-writer`")
        check(r.returncode == 0 and r2.returncode == 0, "(setup) chlog-writer with INSERT on default.otel_logs")
        r = ch_exec(chname, (pathlib.Path(root) / "tests/fixtures/krateo_audit.sql").read_text())
        check(r.returncode == 0, f"(setup) krateo_audit from tests/fixtures/krateo_audit.sql, so a refusal is access denied and not an unknown table ({r.stderr.strip()[:100] or 'ok'})")
        grants = ch_exec(chname, "SHOW GRANTS FOR `chlog-writer`").stdout.strip()
        check(grants == "GRANT INSERT ON default.otel_logs TO `chlog-writer`", f"11. SHOW GRANTS is exactly INSERT on otel_logs ({grants})")
        for sql, what in (("SELECT count() FROM default.otel_logs", "SELECT"), ("CREATE TABLE default.x (a UInt8) ENGINE = Memory", "CREATE TABLE"),
                          ("INSERT INTO default.krateo_audit (Body) VALUES ('x')", "INSERT into another table")):
            r = ch_exec(chname, sql, user="chlog-writer", password=pw)
            check(r.returncode != 0 and "Code: 497" in r.stderr, f"11. the user is refused {what} with 497, access denied" + ("" if "Code: 497" in r.stderr else f" [{r.stderr.strip()[:160]}]"))

        def real_config(queue_storage=True):
            cfg = routing_config(relay_a)
            cfg["exporters"] = copy.deepcopy(relay_a["exporters"])
            cfg["service"]["pipelines"]["logs"]["exporters"] = ["clickhouse"]
            cfg["exporters"]["clickhouse"]["endpoint"] = f"tcp://{chname}:9000"
            if not queue_storage:
                cfg["exporters"]["clickhouse"]["sending_queue"].pop("storage")
            return cfg

        def count(tag):
            r = ch_exec(chname, f"SELECT JSONExtractUInt(Body, 'n') FROM default.otel_logs WHERE JSONExtractString(Body, 'tag') = '{tag}' FORMAT TSV")
            return [int(x) for x in r.stdout.split()]

        def wait_ch():
            for _ in range(90):
                if ch_exec(chname, "SELECT 1").stdout.strip() == "1":
                    return True
                time.sleep(1)
            return False

        def run(queue_storage):
            """100 lines with ClickHouse up; then ClickHouse stopped while pa2 is written, the shipper stopped,
            both started again. Returns (lines written while ClickHouse was down, the missing ones, duplicates)."""
            kind = "persistent" if queue_storage else "in-memory"
            ch_exec(chname, "TRUNCATE TABLE default.otel_logs")
            e = Env(image, sc)
            envs.append(e)
            e.write_lines(["pa1"], 100)
            e.start("q", real_config(queue_storage), ckpt="ckpt-q", extra_env=[f"CH_PASSWORD={pw}"], network=net)
            check(e.ready("q"), f"12. shipper ({kind} queue) started")
            end = time.monotonic() + 90
            while time.monotonic() < end and len(count("pa1")) < 100:
                time.sleep(2)
            first = len(count("pa1"))
            check(first == 100, f"12. {kind}: through the real exporter, 100 of 100 lines arrive with ClickHouse up ({first})")
            sh("docker", "stop", "-t", "30", chname)
            e.write_lines(["pa2"], 1000000, 0.02, detach="w")
            time.sleep(25)
            e.helper("open('/ctl/stop','w')")
            sh("docker", "wait", f"{e.id}-w")
            last = int(e.helper("print(open('/ctl/last').read())").strip())
            time.sleep(12)
            e.stop("q")
            sh("docker", "start", chname)
            check(wait_ch(), f"12. {kind}: ClickHouse answered again")
            e.begin("q")
            e.ready("q", 2)
            prev, since, end = -1, time.monotonic(), time.monotonic() + 240
            while time.monotonic() - since < 30 and time.monotonic() < end:
                n = len(count("pa2"))
                if n != prev:
                    prev, since = n, time.monotonic()
                time.sleep(3)
            seen = count("pa2")
            return last, sorted(set(range(1, last + 1)) - set(seen)), len(seen) - len(set(seen))

        last, missing, dups = run(True)
        print(f"INFO persistent queue: {last} lines written while ClickHouse was down, {len(missing)} missing, {dups} duplicated")
        check(last > 400 and not missing, f"12. persistent queue: ClickHouse down while {last} lines were written, shipper restarted: {len(missing)} missing ({dups} duplicated)")
        ch_exec(chname, "SYSTEM FLUSH LOGS")
        # The probes above ran as chlog-writer through clickhouse-client and were refused on purpose; the exporter's
        # own statements are the ones from any other client.
        who = ch_exec(chname, "SELECT client_name, type, query_kind, exception_code, count() FROM system.query_log WHERE user = 'chlog-writer' "
                              "AND type != 'QueryStart' GROUP BY ALL ORDER BY ALL FORMAT TSV").stdout.strip().replace("\t", " | ")
        print(f"INFO query log for chlog-writer, by client:\n{who}")
        mine = "client_name != 'ClickHouse client'"
        failed = ch_exec(chname, f"SELECT count() FROM system.query_log WHERE user = 'chlog-writer' AND type != 'QueryStart' AND type != 'QueryFinish' AND {mine}").stdout.strip()
        ok_inserts = ch_exec(chname, f"SELECT count() FROM system.query_log WHERE user = 'chlog-writer' AND type = 'QueryFinish' AND query_kind = 'Insert' AND {mine}").stdout.strip()
        # What the exporter does besides inserting: the server runs the async inserts' flushes itself, and the exporter
        # describes its table. Anything else (a SELECT, a CREATE) from it would be a statement the grant must not allow.
        kinds = "('Insert', 'AsyncInsertFlush', 'Describe')"
        other = ch_exec(chname, f"SELECT count() FROM system.query_log WHERE user = 'chlog-writer' AND type = 'QueryFinish' AND query_kind NOT IN {kinds} AND {mine}").stdout.strip()
        described = ch_exec(chname, f"SELECT any(substring(query, 1, 60)) FROM system.query_log WHERE user = 'chlog-writer' AND query_kind = 'Describe' AND {mine}").stdout.strip()
        print(f"INFO the exporter's one non-insert statement: {described}")
        check(failed == "0" and int(ok_inserts or 0) > 0 and other == "0" and described.upper().startswith("DESC TABLE") and "otel_logs" in described,
              f"11. the real exporter worked as chlog-writer with INSERT alone: {ok_inserts} finished inserts and a DESC TABLE of otel_logs, "
              f"{failed} failed, {other} other statements")
        last, missing, dups = run(False)
        print(f"INFO in-memory queue: {last} lines written while ClickHouse was down, {len(missing)} missing, {dups} duplicated")
        check(last > 400 and len(missing) > 0, f"12. CONTROL an in-memory queue loses lines in the same run ({len(missing)} of {last} missing)")
    finally:
        for e in envs:
            e.close()
        sh("docker", "rm", "-f", chname, check=False)
        sh("docker", "network", "rm", net, check=False)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay_a, raw_a, pod = render(root, "tenant-a", "ca")
    relay_b, _, _ = render(root, "tenant-b", "cb")
    ctr = pod["containers"][0]
    image, sc = ctr["image"], ctr["securityContext"]
    check(image == "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0", f"image {image}")
    check(sc.get("runAsUser") == 0 and sc.get("capabilities") == {"drop": ["ALL"]} and sc.get("readOnlyRootFilesystem") is True
          and sc.get("allowPrivilegeEscalation") is False, "rendered: root with no capabilities, read-only root, no escalation")
    # 10: validate the unmodified rendered config.
    # The image runs as a non-root uid: the directory and file must be readable by it.
    work = pathlib.Path(tempfile.mkdtemp(prefix="tship-validate-"))
    work.chmod(0o755)
    (work / "relay.yaml").write_text(raw_a)
    (work / "relay.yaml").chmod(0o644)
    try:
        r = sh("docker", "run", "--rm", "--tmpfs", "/var/lib/otelcol", "-v", f"{work}:/conf:ro", "-e", "MY_POD_IP=127.0.0.1",
               "-e", "CH_PASSWORD=x", image, "validate", "--config=/conf/relay.yaml", check=False)
    finally:
        (work / "relay.yaml").unlink()
        work.rmdir()
    check(r.returncode == 0, f"10. otelcol-contrib validate accepts the unmodified rendered config ({(r.stderr or r.stdout).strip()[-200:] or 'ok'})")
    try:
        env = part1(root, image, sc, relay_a, relay_b, raw_a, pod)
        part1_restart(env, relay_a)
        part2(root, image, sc, relay_a)
    finally:
        for c in CLEAN:
            c.close()
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
