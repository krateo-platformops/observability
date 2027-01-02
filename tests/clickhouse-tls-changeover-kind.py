#!/usr/bin/env python3
"""The whole change-over to TLS on ClickHouse as ONE run: certificates, Keeper, ClickHouse with both ports, a collector moved to TLS, the plain
ports closed, and the way back, with audit records flowing through the real audit collector all the time.

What it builds, in a kind cluster that runs Cilium:
  cert-manager + a private CA ClusterIssuer; the ClickHouse operator of this repo (charts/clickhouse-operator); the objects of
  charts/krateo-observability rendered by `helm template` (Secrets, ClickHouseCluster, KeeperCluster, the server Certificates, the schema Job);
  the audit collector of charts/otel-collector-daemonset (auditCollector.enabled, two copies); a sender that posts numbered audit records
  over OTLP/HTTP all the time and RETRIES a refused request (it counts how often and how long).
Then, in the order of the plan, each step with its own checks:
  1. certificates: the chart's Certificates become Ready and carry every name a client uses (bare, short, .svc, pod wildcard, localhost);
  2. Keeper offers TLS, ClickHouse gets the CA bundle (does ClickHouse still reach Keeper?);
  3. ClickHouse offers both ports (a roll under load: how long is it away, and what does the collector do);
  4. the client matrix: how clickhouse-client (what the eight Jobs use) takes the CA: none, --config-file, SSL_CERT_FILE, SSL_CERT_DIR, a
     config.d file; which names it accepts. Each next to its positive control. NOT asserted: the name check of clickhouse-client (printed);
  5. a collector with a WRONG CA (control: it must fail loudly in its own log), then the audit collector moved to TLS (new endpoint, CA mount);
  6. proof: system.query_log.is_secure shows no plain query of the collector's user after the move;
  7. required: the plain ports close (a roll under load); a plain client is refused, TLS keeps working, audit keeps arriving;
  8. the way back: required off, then the collector back on plain.
At the end every number the sender sent must be in krateo_audit exactly once. Figures per step are printed (RESULT lines) for the plan.

Not covered: the other clients of ClickHouse; the client charts have docker tests of their own (tests/clickhouse-client-tls-docker.py).
Run on a disposable machine, never the Mac:  bash run.sh   (it creates the Cilium kind cluster, then runs this file)
  python3 tests/clickhouse-tls-changeover-kind.py [repo-root] [--context kind-cil] [--results DIR] [--keep]
Needs docker, kind, kubectl, helm, openssl, python3 with PyYAML. Exit 0 = all checks passed.
"""
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml

args = [a for a in sys.argv[1:] if not a.startswith("--")]
ROOT = pathlib.Path(args[0] if args else pathlib.Path(__file__).resolve().parents[1]).resolve()


def opt(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


CTX = opt("--context", os.environ.get("CONTEXT", "kind-cil"))
RESULTS = pathlib.Path(opt("--results", tempfile.mkdtemp(prefix="chtls-")))
RESULTS.mkdir(parents=True, exist_ok=True)
NS, REL, AUD = "krateo-system", "krateo-observability", "audit-tls"
CH_POD, KP_POD = "krateo-clickstack-clickhouse-clickhouse-0-0-0", "krateo-clickstack-keeper-keeper-0-0"
H = "krateo-clickstack-clickhouse-clickhouse-headless"
CH_IMAGE = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.3.7")
# cert-manager 1.21.1 is what the wrapped chart cert-manager 0.10.0 (installer pin) contains (its Chart.yaml appVersion at tag 0.10.0).
CM_VERSION = os.environ.get("CERT_MANAGER_VERSION", "v1.21.1")
ISSUER, ROOT_SECRET = "krateo-private-ca", "krateo-root-ca-key-pair"
PY_IMAGE = "python:3.12-alpine"
CA_CM = "krateo-internal-ca"
TLS = "clickstack.clickhouse.cluster.spec.settings.tls"
KTLS = "clickstack.clickhouse.keeper.spec.settings.tls"
FAILS = []
T_BEGIN = time.time()
STEP_LOG = []


def log(msg):
    print(msg, flush=True)
    with open(RESULTS / "run.log", "a") as f:
        f.write(msg + "\n")


STOP_AT_FIRST = [False]  # step 0 stops at its first FAIL: nothing built on a broken set-up means anything


def check(ok, msg):
    log(("PASS " if ok else "FAIL ") + msg)
    if not ok:
        FAILS.append(msg)
        if STOP_AT_FIRST[0]:
            STOP_AT_FIRST[0] = False
            raise SystemExit("stopped at the first FAIL of step 0: " + msg)
    return ok


def result(msg):
    log("     RESULT " + msg)
    STEP_LOG.append(msg)


def step(msg):
    log(f"--- [{int(time.time() - T_BEGIN):5d}s] {msg}")


EMPTY = tempfile.mkdtemp(prefix="tls-cwd-")  # every command runs here: helm takes a folder of the working directory that has the chart's name instead of the repository


def run(*a, input_=None, check_=True, timeout=None):
    r = subprocess.run(list(a), input=input_, capture_output=True, text=True, timeout=timeout, cwd=EMPTY)
    if check_ and r.returncode:
        keep = lambda t: "\n".join(l for l in t.splitlines() if "serverside-applied" not in l and "server-side applied" not in l)
        raise SystemExit(f"FAIL {' '.join(a[:9])} rc={r.returncode}\n{keep(r.stdout)[-1500:]}\n{keep(r.stderr)[-2500:]}")
    return r


def k(*a, ns=NS, **kw):
    return run("kubectl", "--context", CTX, "-n", ns, *a, **kw)


def helm(*a, **kw):
    return run("helm", "--kube-context", CTX, *a, **kw)


def wait(what, fn, timeout=300, every=3):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001 - polling
            last = e
        time.sleep(every)
    check(False, f"timed out waiting for {what}" + (f" ({last})" if last else ""))
    return None


# ----------------------------------------------------------------------------------------------------- chart objects
BASE_SETS = ["defaultAlerts.enabled=false", "global.clickhouseDefaultUser.closed=true"]
CR_KINDS = {"ClickHouseCluster", "KeeperCluster", "Certificate"}
FIRST_KINDS = {"Secret", "ConfigMap", "ServiceAccount", "Role", "RoleBinding"} | CR_KINDS


def render(sets):
    cmd = ["helm", "template", REL, str(ROOT / "charts/krateo-observability"), "-n", NS]
    for s in BASE_SETS + sets:
        cmd += ["--set", s]
    r = run(*cmd)
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def apply_by_namespace(docs, server_side=True):
    """Apply per namespace (objects without one go to NS; the chart also renders objects of another namespace, e.g. krateo-dashboards): a kubectl apply with
    -n refuses an object whose own namespace differs. The namespace is created first."""
    groups = {}
    for d in docs:
        groups.setdefault(d.get("metadata", {}).get("namespace") or NS, []).append(d)
    for ns in sorted(groups):
        if ns != NS:
            k("create", "ns", ns, check_=False)
        flags = ["--server-side", "--force-conflicts"] if server_side else []
        k("apply", *flags, "-f", "-", input_=yaml.safe_dump_all(groups[ns]), ns=ns)


def apply(docs, label):
    # Repeatable: a render invents new passwords, so a Secret that already exists is never applied again.
    if label == "first":
        docs = [d for d in docs if not (d["kind"] == "Secret" and k("get", "secret", d["metadata"]["name"], check_=False,
                                                                     ns=d["metadata"].get("namespace") or NS).returncode == 0)]
    text = yaml.safe_dump_all(docs)
    (RESULTS / f"applied-{label}.yaml").write_text(re.sub(r"(password[^:]*|key|token)(: ).*", r"\1\2<masked>", text, flags=re.I))
    apply_by_namespace(docs)


def tls_sets(cert=False, keeper=False, ch_ca=False, ch=False, required=False):
    s = []
    if cert:
        s += ["clickhouseTls.certificate.enabled=true", f"clickhouseTls.certificate.issuerRef.name={ISSUER}",
              f"{TLS}.serverCertSecret.name=ch-tls", f"{KTLS}.serverCertSecret.name=kp-tls"]
    if keeper or ch:
        # The renders here are helm template (no cluster to look up in); the Certificates were applied and Ready before this step, which is what the value says.
        s += ["clickhouseTls.serverSecretsExist=true"]
    if keeper:
        s += [f"{KTLS}.enabled=true"]
    if ch_ca or ch:
        s += [f"{TLS}.caBundle.name=ch-tls", f"{TLS}.caBundle.key=ca.crt"]
    if ch:
        s += [f"{TLS}.enabled=true"]
    if required:
        s += [f"{TLS}.required=true"]
    return s


def roll_crs(sets, label):
    """Apply only the custom resources and Certificates of a render (never the Secrets again: a render invents new passwords)."""
    docs = [d for d in render(sets) if d["kind"] in CR_KINDS]
    apply(docs, label)


# ---------------------------------------------------------------------------------------------------------- queries
def secret(name, key="password", ns=NS):
    v = k("get", "secret", name, "-o", f"jsonpath={{.data.{key}}}", ns=ns).stdout
    return base64.b64decode(v).decode()


def chq(sql, user="default", pw=None, secure=None, host="127.0.0.1", fmt="TSVRaw", timeout=60):
    """SQL through clickhouse-client inside the ClickHouse pod. secure None: plain 9000 first, then 9440 with the CA (after `required`)."""
    pw = pw if pw is not None else DEFAULT_PW[0]
    for sec in ([secure] if secure is not None else [False, True]):
        flags = ["--config-file", "/tmp/tls-client.xml", "--secure", "--port", "9440"] if sec else []
        r = k("exec", "-i", CH_POD, "-c", "clickhouse-server", "--", "clickhouse-client", "--user", user, "--password", pw, "--host", "localhost" if sec else host,
              "--format", fmt, "--multiquery", *flags, input_=sql, check_=False, timeout=timeout)
        if r.returncode == 0:
            return r.stdout.strip()
        if sec or secure is not None:
            return None
    return None


def install_client_ca():
    """The CA for in-pod clickhouse-client (the pod's own client reads /tmp, which is writable)."""
    ca = k("get", "secret", ROOT_SECRET, "-o", "jsonpath={.data.ca\\.crt}", ns="cert-manager").stdout
    ca = base64.b64decode(ca).decode() if ca else ""
    if not ca:
        ca = base64.b64decode(k("get", "secret", ROOT_SECRET, "-o", "jsonpath={.data.tls\\.crt}", ns="cert-manager").stdout).decode()
    cfg = "<clickhouse><openSSL><client><caConfig>/tmp/tls-ca.crt</caConfig></client></openSSL></clickhouse>"
    k("exec", "-i", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c", f"cat > /tmp/tls-ca.crt && printf '%s' '{cfg}' > /tmp/tls-client.xml",
      input_=ca, check_=False)
    return ca


def pod_uid(pod):
    r = k("get", "pod", pod, "-o", "jsonpath={.metadata.uid}", check_=False)
    return r.stdout.strip()


def pod_ready(pod):
    r = k("get", "pod", pod, "-o", "jsonpath={.status.conditions[?(@.type=='Ready')].status}", check_=False)
    return r.stdout.strip() == "True"


def roll_wait(pod, uid_before, what, timeout=900):
    """Wait until `pod` is a different pod (new uid) and Ready; returns the seconds ClickHouse took, from the first moment it was not Ready."""
    t0 = time.time()
    down = [None]

    def done():
        u, ready = pod_uid(pod), pod_ready(pod)
        if not ready and down[0] is None:
            down[0] = time.time()
        return bool(u) and u != uid_before and ready
    wait(f"{what}: a new {pod}, Ready", done, timeout=timeout, every=2)
    secs = int(time.time() - (down[0] or t0))
    time.sleep(10)
    return secs


# ------------------------------------------------------------------------------------------------------------ sender
SENDER = """
import json, sys, time, urllib.request
url, rate = sys.argv[1], float(sys.argv[2])
i = sent = retried = 0
longest = 0.0
t_end = time.time() + float(sys.argv[3])
tag = sys.argv[4]
last = time.time()
while time.time() < t_end:
    i += 1
    rec = {"timeUnixNano": str(time.time_ns()), "body": {"stringValue": "tls-%s-%d" % (tag, i)},
           "attributes": [{"key": "event.name", "value": {"stringValue": "audit"}}]}
    body = json.dumps({"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "audit-tls"}}]},
                       "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [rec]}]}]}).encode()
    t1 = time.time()
    while True:
        try:
            urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=5).read()
            break
        except Exception as e:
            retried += 1
            time.sleep(0.5)
            if time.time() - t1 > 900:
                print("GAVE UP", i, flush=True); sys.exit(2)
    longest = max(longest, time.time() - t1)
    sent = i
    if time.time() - last > 10:
        print("STATE sent=%d retried=%d longest_wait=%.1f" % (sent, retried, longest), flush=True)
        last = time.time()
    time.sleep(1.0 / rate)
print("FINAL sent=%d retried=%d longest_wait=%.1f" % (sent, retried, longest), flush=True)
"""


def sender_state():
    out = k("logs", "sender", check_=False).stdout.strip().splitlines()
    for line in reversed(out):
        m = re.match(r"(STATE|FINAL) sent=(\d+) retried=(\d+) longest_wait=([\d.]+)", line)
        if m:
            return int(m.group(2)), int(m.group(3)), float(m.group(4)), m.group(1) == "FINAL"
    return 0, 0, 0.0, False


RUN_TAG = [""]  # the running sender's own number series: a sender started later (a run from a later step) never meets an older one's rows
LAST_SENT = [0]


def rows():
    r = chq(f"SELECT count(), uniqExact(Body) FROM default.krateo_audit WHERE Body LIKE 'tls-{RUN_TAG[0]}-%' ", fmt="TSV")
    try:
        a, b = r.split()
        return int(a), int(b)
    except Exception:  # noqa: BLE001
        return -1, -1


def figures(label):
    s, retried, longest, _ = sender_state()
    n, d = rows()
    result(f"{label}: sender sent {s}, retried {retried} times, longest single wait {longest:.1f}s; krateo_audit rows {n}, distinct {d}")
    # A step without a sender that still sends proves nothing: the figure must have grown since the last one.
    check(s > LAST_SENT[0], f"{label}: the sender is sending (sent {s}, at the last figure {LAST_SENT[0]})")
    LAST_SENT[0] = max(LAST_SENT[0], s)


# ---------------------------------------------------------------------------------------------------- the phases
DEFAULT_PW = [""]


def setup():
    step("setup: cert-manager, the private CA, the operator, the chart's objects (TLS off), the schema Job")
    # Step 0 repeated on a living cluster starts from empty namespaces: a new render invents new passwords, which would not match the ones already in
    # ClickHouse's own state. The chart's namespaces are deleted (waiting), cert-manager and the operator stay.
    k("delete", "ns", NS, "krateo-dashboards", "tls-wrong", "--ignore-not-found", "--wait=true", "--timeout=300s", check_=False)
    helm("upgrade", "--install", "cert-manager", "cert-manager", "--repo", "https://charts.jetstack.io", "--version", CM_VERSION,
         "-n", "cert-manager", "--create-namespace", "--set", "crds.enabled=true", "--wait", "--timeout", "10m")
    # The same objects as cert-manager-issuers 0.18.0 (templates/clusterissuers.yaml): bootstrap self-signed issuer, the root CA Certificate
    # (10 years, ECDSA 256, rotationPolicy Never, Secret krateo-root-ca-key-pair) and the CA ClusterIssuer the platform names krateo-private-ca.
    issuers = """
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: {name: krateo-selfsigned-bootstrap}
spec: {selfSigned: {}}
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata: {name: krateo-root-ca, namespace: cert-manager}
spec:
  isCA: true
  commonName: krateo-root-ca
  secretName: krateo-root-ca-key-pair
  duration: 87600h
  renewBefore: 8760h
  privateKey: {algorithm: ECDSA, size: 256, rotationPolicy: Never}
  issuerRef: {name: krateo-selfsigned-bootstrap, kind: ClusterIssuer, group: cert-manager.io}
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata: {name: krateo-private-ca}
spec: {ca: {secretName: krateo-root-ca-key-pair}}
"""
    k("apply", "-f", "-", input_=issuers, ns="cert-manager")
    wait("the CA ClusterIssuer is Ready", lambda: k("get", "clusterissuer", ISSUER, "-o", "jsonpath={.status.conditions[0].status}", ns="cert-manager").stdout == "True", 180)
    ca = base64.b64decode(k("get", "secret", ROOT_SECRET, "-o", "jsonpath={.data.tls\\.crt}", ns="cert-manager").stdout).decode()
    k("create", "ns", NS, check_=False)
    k("apply", "-f", "-", input_=yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": CA_CM}, "data": {"ca.crt": ca}}))
    helm("upgrade", "--install", "ch-operator", str(ROOT / "charts/clickhouse-operator"), "-n", "clickhouse-operator", "--create-namespace", "--set", f"operator.controller.watchNamespaces={{clickhouse-operator,{NS}}}", "--wait", "--timeout", "10m")
    docs = [d for d in render([]) if d["kind"] in FIRST_KINDS]
    apply(docs, "first")
    wait("ClickHouse and Keeper pods Ready", lambda: pod_ready(CH_POD) and pod_ready(KP_POD), 900, 5)
    DEFAULT_PW[0] = secret("clickhouse-default-password")
    check(chq("SELECT 1", fmt="TSV") == "1", "ClickHouse answers on the plain port")
    schema = [d for d in render([]) if d["kind"] == "Job" and "clickhouse-schema" in d["metadata"]["name"]]
    check(len(schema) == 1, "the chart renders the schema Job")
    apply_by_namespace(schema, server_side=False)
    wait("the schema Job completes", lambda: k("get", "job", schema[0]["metadata"]["name"], "-o", "jsonpath={.status.succeeded}").stdout == "1", 900, 5)
    n = chq("SELECT count() FROM system.tables WHERE database='default' AND name IN ('otel_logs','otel_traces','krateo_audit')", fmt="TSV")
    check(n == "3", f"the schema Job made the collector tables ({n} of 3 checked)")


def assert_exporters_uniform(label):
    """Every ClickHouse exporter of the collector config the release was made from is on the same side: all plain (9000) or all encrypted (9440, secure=true).
    One left behind would break the day the plain port closes (the audit collector's own ordinary-logs exporter was missed once)."""
    r = run("helm", "template", AUD, str(ROOT / "charts/otel-collector-daemonset"), "-n", NS, "-f", str(RESULTS / f"values-{label}.yaml"), check_=False)
    got = {}
    for d in (yaml.safe_load_all(r.stdout) if r.returncode == 0 else []):
        if not d or d.get("kind") != "ConfigMap":
            continue
        for key, text in (d.get("data") or {}).items():
            try:
                cfg = yaml.safe_load(text)
            except Exception:
                continue
            for n, e in ((cfg or {}).get("exporters") or {}).items() if isinstance(cfg, dict) else []:
                if n == "clickhouse" or n.startswith("clickhouse/"):
                    got[(d["metadata"]["name"], n)] = str((e or {}).get("endpoint", ""))
    sides = {("9440" in ep and "secure=true" in ep) for ep in got.values()}
    names = sorted({n for _, n in got})
    check(len(got) >= 3 and len(sides) == 1,
          f"{label}: every ClickHouse exporter of the collector is on the same side ({len(got)} found, {names}; encrypted: {sorted(sides)})")


def collector(extra_values, label, wait_ready=True):
    vals = {"opentelemetry-collector": {"nodeSelector": {"none": "none"}}, "auditCollector": {"enabled": True}}
    for kk, vv in extra_values.items():
        vals[kk] = vv
    (RESULTS / f"values-{label}.yaml").write_text(yaml.safe_dump(vals))
    helm("upgrade", "--install", AUD, str(ROOT / "charts/otel-collector-daemonset"), "-n", NS, "-f", str(RESULTS / f"values-{label}.yaml"), "--timeout", "10m")
    if wait_ready:
        k("rollout", "status", f"deploy/{AUD}-audit", "--timeout=300s", check_=False)
    assert_exporters_uniform(label)


def clickhouse_exporters():
    """EVERY ClickHouse exporter of the collector chart, read from its own values (the names start with "clickhouse"): clickhouse (logs, traces), clickhouse/metrics
    and clickhouse/audit at the time of writing. A fourth one added to the chart is moved by this test too, never forgotten."""
    v = yaml.safe_load((ROOT / "charts/otel-collector-daemonset/values.yaml").read_text())
    names = sorted(n for n in v["opentelemetry-collector"]["config"]["exporters"] if n == "clickhouse" or n.startswith("clickhouse/"))
    if "clickhouse/audit" not in names:
        raise SystemExit(f"the collector chart has no clickhouse/audit exporter any more: {names}")
    return names


def tls_collector_values(ca_cm=CA_CM):
    """The chart's OWN switch (config.clickhouseTls): every ClickHouse exporter moves together to 9440 with secure=true and the CA file, the CA comes from the
    ConfigMap, which the chart mounts into the audit collector; the node agent's pod needs the same volume by the chart's own guard (it asks for it).
    The endpoints are the plain ones of this lab's service; the chart does the rest."""
    ep = f"tcp://{H}.{NS}.svc:9000"
    exp = {n: {"endpoint": ep} for n in clickhouse_exporters()}
    return {"opentelemetry-collector": {"nodeSelector": {"none": "none"},
                                        "config": {"exporters": exp, "clickhouseTls": {"enabled": True, "caConfigMap": {"name": ca_cm, "key": "ca.crt"}}},
                                        "extraVolumes": [{"name": "clickhouse-ca", "configMap": {"name": ca_cm}}],
                                        "extraVolumeMounts": [{"name": "clickhouse-ca", "mountPath": "/etc/clickhouse-ca", "readOnly": True}]}}


def start_sender(seconds):
    k("delete", "pod", "sender", "--ignore-not-found", "--wait=true", check_=False)
    url = f"http://{AUD}-audit.{NS}.svc:4318/v1/logs"
    RUN_TAG[0] = str(int(time.time()))
    LAST_SENT[0] = 0
    manifest = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "sender"}, "spec": {"restartPolicy": "Never", "containers": [
        {"name": "s", "image": PY_IMAGE, "args": ["python3", "-c", SENDER, url, "10", str(seconds), RUN_TAG[0]]}]}}
    k("apply", "-f", "-", input_=yaml.safe_dump(manifest))
    wait("the sender runs", lambda: k("get", "pod", "sender", "-o", "jsonpath={.status.phase}").stdout in ("Running", "Succeeded"), 180)


def client_pod():
    manifest = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "tls-client"}, "spec": {
        "containers": [{"name": "c", "image": CH_IMAGE, "command": ["sleep", "7200"],
                        "volumeMounts": [{"name": "ca", "mountPath": "/ca", "readOnly": True}]}],
        "volumes": [{"name": "ca", "configMap": {"name": CA_CM}}]}}
    k("apply", "-f", "-", input_=yaml.safe_dump(manifest))
    wait("the client pod runs", lambda: k("get", "pod", "tls-client", "-o", "jsonpath={.status.phase}").stdout == "Running", 240)


def cc(argv_extra, env=None, host=H, port="9440", user="otelcollector", pw=None):
    """clickhouse-client in the client pod, as the Jobs run it. (rc, stdout, stderr)."""
    pw = pw if pw is not None else OTEL_PW[0]
    envs = [f"{a}={b}" for a, b in (env or {}).items()]
    r = k("exec", "tls-client", "--", "env", *envs, "clickhouse-client", "--host", host, "--port", port, "--user", user, "--password", pw,
          "-q", "SELECT currentUser()", *argv_extra, check_=False, timeout=60)
    return r.returncode, r.stdout.strip(), (r.stderr.strip()[-200:])


OTEL_PW = [""]


ST = {}


def s0():
    setup()
    OTEL_PW[0] = secret("otel-clickhouse-credentials")
    collector({}, "plain")
    start_sender(int(os.environ.get("SENDER_SECONDS", "7200")))
    time.sleep(60)
    figures("0 baseline, all plain")
    n, d = rows()
    check(n > 100 and n == d, f"0. audit records arrive through the audit collector on the plain port ({n} rows, {d} distinct)")
    client_pod()


def s1():
    step("1. the chart's Certificates (tls.enabled still false): Ready, with every name a client uses")
    uid_before = pod_uid(CH_POD)
    roll_crs(tls_sets(cert=True), "certs")
    ok = wait("Secrets ch-tls and kp-tls exist", lambda: k("get", "secret", "ch-tls", "kp-tls", check_=False).returncode == 0, 240)
    check(bool(ok), "cert-manager issued both Secrets (ch-tls, kp-tls)")
    names_ok = True
    for sec, want in (("ch-tls", [H, f"{H}.{NS}", f"{H}.{NS}.svc", f"{H}.{NS}.svc.cluster.local", f"*.{H}.{NS}.svc", "localhost"]),
                      ("kp-tls", ["krateo-clickstack-keeper-keeper-headless", "localhost"])):
        crt = base64.b64decode(k("get", "secret", sec, "-o", "jsonpath={.data.tls\\.crt}", check_=False).stdout or "").decode()
        san = run("openssl", "x509", "-noout", "-ext", "subjectAltName", input_=crt, check_=False).stdout if crt else ""
        for w in want:
            if f"DNS:{w}" not in san:
                names_ok = False
                check(False, f"1. the certificate in {sec} carries the name {w}")
        result(f"1. {sec} SAN: {san.strip().replace(chr(10), ' ')[:400]}")
    check(names_ok, "1. both certificates carry the names the clients use")
    time.sleep(60)
    result(f"1. naming the Secrets with tls.enabled unset: the ClickHouse pod {'WAS REPLACED' if pod_uid(CH_POD) != uid_before else 'was not replaced'}")
    install_client_ca()
    figures("1 certificates")


def s2():
    step("2. Keeper offers TLS, ClickHouse gets the CA bundle (ClickHouse is told in the same change, the chart refuses otherwise)")
    uid_ch, uid_kp = pod_uid(CH_POD), pod_uid(KP_POD)
    t = time.time()
    roll_crs(tls_sets(cert=True, keeper=True, ch_ca=True), "keeper")
    s_kp = roll_wait(KP_POD, uid_kp, "Keeper", 600)
    result(f"2. Keeper rolled in {s_kp}s")
    time.sleep(40)
    zk = chq("SELECT count() FROM system.zookeeper WHERE path = '/'", fmt="TSV")
    check(zk is not None and zk.isdigit() and int(zk) > 0, f"2. ClickHouse reaches Keeper after Keeper switched ({zk})")
    result(f"2. ClickHouse pod {'was' if pod_uid(CH_POD) != uid_ch else 'was NOT'} replaced by the Keeper step; {int(time.time() - t)}s in all")
    keeper_handshake()
    figures("2 keeper")
    install_client_ca()


KP_HEADLESS = "krateo-clickstack-keeper-keeper-headless"
PROBE = (
    "import socket, ssl, sys\n"
    "host, name = sys.argv[1], sys.argv[2]\n"
    "ctx = ssl.create_default_context(cafile='/ca/ca.crt')\n"
    "try:\n"
    "    t = ctx.wrap_socket(socket.create_connection((host, 2281), timeout=10), server_hostname=name)\n"
    "    print('OK', t.version())\n"
    "except ssl.SSLCertVerificationError as e:\n"
    "    print('NAMEERR', e.verify_message)\n"
    "except Exception as e:\n"
    "    print('ERR', type(e).__name__, str(e)[:120])\n")


def keeper_handshake():
    """A TLS handshake with name verification against Keeper's secure port (2281), by the headless name and by the Keeper pod's own DNS name,
    from a pod in the namespace with the test CA; a wrong name must be refused as the control. Also what ClickHouse itself connects to."""
    manifest = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "tls-probe"}, "spec": {
        "containers": [{"name": "c", "image": PY_IMAGE, "command": ["sleep", "3600"],
                        "volumeMounts": [{"name": "ca", "mountPath": "/ca", "readOnly": True}]}],
        "volumes": [{"name": "ca", "configMap": {"name": CA_CM}}]}}
    k("apply", "-f", "-", input_=yaml.safe_dump(manifest))
    wait("the probe pod runs", lambda: k("get", "pod", "tls-probe", "-o", "jsonpath={.status.phase}").stdout == "Running", 240)
    pod_dns = f"{KP_POD}.{KP_HEADLESS}.{NS}.svc.cluster.local"
    crt = base64.b64decode(k("get", "secret", "kp-tls", "-o", "jsonpath={.data.tls\\.crt}", check_=False).stdout or "").decode()
    san = run("openssl", "x509", "-noout", "-ext", "subjectAltName", input_=crt, check_=False).stdout if crt else ""
    def probe(host, name):
        r = k("exec", "tls-probe", "--", "python3", "-c", PROBE, host, name, check_=False, timeout=60)
        return (r.stdout.strip() or r.stderr.strip()[-160:])
    for label, host, name in (("the headless name", KP_HEADLESS, KP_HEADLESS),
                              ("the headless name, full form", f"{KP_HEADLESS}.{NS}.svc.cluster.local", f"{KP_HEADLESS}.{NS}.svc.cluster.local"),
                              ("the Keeper pod's own DNS name", pod_dns, pod_dns)):
        out = probe(host, name)
        result(f"2. handshake with Keeper :2281, {label} ({name}): {out}")
        if host == KP_HEADLESS:
            check(out.startswith("OK"), f"2. TLS handshake with Keeper's secure port by {label} succeeds with the name checked ({out})")
        else:
            # printed, not asserted: whether this name resolves and which names the operator's Keeper config uses is what the run finds out
            result(f"2. ({label}: {'handshake ok' if out.startswith('OK') else 'NOT ok, read the line above'})")
    wrong = probe(KP_HEADLESS, "wrong-name.example")
    result(f"2. control, the same connection with a name the certificate does not carry: {wrong}")
    check(wrong.startswith("NAMEERR"), f"2. control: a wrong name is refused as a name error ({wrong})")
    zc = chq("SELECT host, port, index, is_expired FROM system.zookeeper_connection", fmt="TSV")
    result(f"2. what ClickHouse connects to (system.zookeeper_connection: host, port, index, is_expired): {zc}")
    check(zc is not None and "\t2281\t" in zc, f"2. ClickHouse's own connection to Keeper is on the secure port 2281 ({zc})")
    result(f"2. certificate of Keeper (kp-tls) carries: {san.strip().replace(chr(10), ' ')[:400]}")


def s3():
    step("3. ClickHouse offers both ports (a roll under audit load)")
    uid_ch = pod_uid(CH_POD)
    t3 = time.time()
    roll_crs(tls_sets(cert=True, keeper=True, ch=True), "both")
    s_ch = roll_wait(CH_POD, uid_ch, "ClickHouse with TLS enabled", 900)
    result(f"3. ClickHouse was not Ready for {s_ch}s (the roll for `enabled`)")
    install_client_ca()
    time.sleep(30)
    figures("3 both ports")
    open_ports = {p: (k("exec", CH_POD, "-c", "clickhouse-server", "--", "bash", "-c", f"exec 3<>/dev/tcp/127.0.0.1/{p}", check_=False).returncode == 0)
                  for p in (9000, 8123, 9440, 8443)}
    check(all(open_ports.values()), f"3. all four ports are open ({open_ports})")
    n, d = rows()
    check(n == d, f"3. no audit record twice so far ({n} rows, {d} distinct)")


def s4():
    step("4. clickhouse-client, as the Jobs run it: how it takes the CA (each next to its control)")
    rc, out, err = cc(["--secure"])
    r_none = rc != 0
    result(f"4. --secure, no CA given: rc {rc} ({err[-120:] or out})")
    check(r_none, "4. a client with TLS on and no CA is refused (the private CA is not in the system roots)")
    cfg = "<clickhouse><openSSL><client><caConfig>/ca/ca.crt</caConfig></client></openSSL></clickhouse>"
    k("exec", "-i", "tls-client", "--", "sh", "-c", f"cat > /tmp/client.xml && true", input_=cfg, check_=False)
    results = {}
    results["config-file"] = cc(["--secure", "--config-file", "/tmp/client.xml"])
    results["SSL_CERT_FILE"] = cc(["--secure"], env={"SSL_CERT_FILE": "/ca/ca.crt"})
    results["SSL_CERT_DIR"] = cc(["--secure"], env={"SSL_CERT_DIR": "/ca"})
    results["port 9440 without --secure flag (client's own rule)"] = cc([], env={"SSL_CERT_FILE": "/ca/ca.crt"})
    for name, (rc, out, err) in results.items():
        result(f"4. {name}: rc {rc} ({(out or err)[-110:]})")
    works = [n for n, (rc, out, err) in results.items() if rc == 0 and out == "otelcollector"]
    check(bool(works), f"4. at least one way gives a Job the CA ({works})")
    check("config-file" in works, "4. the client config file with caConfig works (the snippet the eight Jobs can share)")
    # names, with the working method
    for host in (H, f"{H}.{NS}", f"{H}.{NS}.svc", f"{H}.{NS}.svc.cluster.local", f"{CH_POD}.{H}.{NS}.svc", "127.0.0.1"):
        rc, out, err = cc(["--secure", "--config-file", "/tmp/client.xml"], host=host)
        result(f"4. host {host}: rc {rc} ({(out or err)[-100:]})")
        if host != "127.0.0.1":
            check(rc == 0, f"4. the certificate serves the name {host}")
    # a wrong CA, as control against the working config
    wrong = ST["wrong"] = run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "/dev/null",
                "-subj", "/CN=wrong", "-days", "1", check_=False).stdout
    k("exec", "-i", "tls-client", "--", "sh", "-c", "cat > /tmp/wrong.crt", input_=wrong or "x", check_=False)
    k("exec", "tls-client", "--", "sh", "-c", "printf '%s' '<clickhouse><openSSL><client><caConfig>/tmp/wrong.crt</caConfig></client></openSSL></clickhouse>' > /tmp/wrong.xml", check_=False)
    rc, out, err = cc(["--secure", "--config-file", "/tmp/wrong.xml"])
    check(rc != 0, f"4. a wrong CA is refused (rc {rc}, {err[-100:]})")
    rc, out, err = cc([], port="9000")
    check(rc == 0 and out == "otelcollector", f"4. the plain port still answers beside TLS (rc {rc})")


def s5():
    step("5. a collector with a WRONG CA (control), then the audit collector moved to TLS")
    wrong = ST.get("wrong") or run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "/dev/null", "-subj", "/CN=wrong", "-days", "1", check_=False).stdout
    # The control lives in a namespace of its own (own release name, own Secret and ConfigMap copies), so nothing of the real collector is shared.
    CN = "tls-wrong"
    k("create", "ns", CN, ns=NS, check_=False)
    k("apply", "-f", "-", ns=CN, input_=yaml.safe_dump_all([
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "wrong-ca"}, "data": {"ca.crt": wrong or "x"}},
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "otel-clickhouse-credentials"},
         "stringData": {"username": "otelcollector", "password": OTEL_PW[0]}}]))
    wv = tls_collector_values("wrong-ca")
    (RESULTS / "values-wrong.yaml").write_text(yaml.safe_dump({**wv, "auditCollector": {"enabled": True, "replicas": 2}, "priorityClass": {"create": False}}))
    hr = helm("upgrade", "--install", "wrongca", str(ROOT / "charts/otel-collector-daemonset"), "-n", CN, "-f", str(RESULTS / "values-wrong.yaml"),
              "--timeout", "5m", check_=False)
    check(hr.returncode == 0, "5. the wrong-CA control collector installs" + ("" if hr.returncode == 0 else ": " + hr.stderr.strip()[-300:]))
    if hr.returncode == 0:
        time.sleep(90)
        wl = k("logs", "deploy/wrongca-audit", "--tail=300", ns=CN, check_=False).stdout
        (RESULTS / "wrong-ca-collector.log").write_text(wl[-30000:])
        result("5. the wrong-CA collector's log: " + ("; ".join(sorted({m for m in re.findall(r"(x509[^\"\n]{0,80}|certificate[^\"\n]{0,60}|tls[^\"\n]{0,60})", wl, re.I)})[:3]) or "(no TLS error line)"))
        check(bool(re.search(r"x509|certificate|tls", wl, re.I)), "5. control: a collector with a wrong CA says so in its own log")
        helm("uninstall", "wrongca", "-n", CN, check_=False)
    k("delete", "ns", CN, "--wait=false", ns=NS, check_=False)
    t5 = time.time()
    collector(tls_collector_values(), "tls")
    time.sleep(60)
    lg = k("logs", f"deploy/{AUD}-audit", "--tail=200", check_=False).stdout
    check(not re.search(r"x509|certificate verify|tls: ", lg, re.I), "5. the audit collector on TLS logs no certificate error")
    figures("5 collector on TLS")
    ST["t_tls"] = t_tls = chq("SELECT now()", fmt="TSV")


def s6():
    step("6. system.query_log.is_secure: who still uses the plain port")
    t_tls = ST.get("t_tls") or chq("SELECT now() - INTERVAL 10 MINUTE", fmt="TSV")
    time.sleep(90)
    chq("SYSTEM FLUSH LOGS", fmt="TSV")
    since = f"event_time > toDateTime('{t_tls}') + 30"
    q = (f"SELECT user, is_secure, count() FROM system.query_log WHERE type = 'QueryFinish' AND {since} GROUP BY user, is_secure ORDER BY user, is_secure ")
    rows_q = chq(q, fmt="TSV") or ""
    result("6. queries since the collector moved, by user and is_secure: " + rows_q.replace("\n", " | "))
    # The plain queries of the collector's user, told apart by query_kind, whether the client named itself, where they came from and whether the insert was asynchronous
    # (a flush of asynchronous inserts is the SERVER's own work, a query with no connection of a client behind it: it is not a client on the plain port).
    d = chq(f"SELECT query_kind, client_name != '' AS named, toString(initial_address) AS addr, Settings['async_insert'] AS async_ins, count() FROM system.query_log "
            f"WHERE type = 'QueryFinish' AND user = 'otelcollector' AND is_secure = 0 AND {since} GROUP BY query_kind, named, addr, async_ins ORDER BY count() DESC", fmt="TSV") or ""
    result("6. plain queries of otelcollector by (query_kind, named client, initial_address, async_insert setting, count): " + d.replace("\n", " | "))
    af = chq(f"SELECT count() FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'AsyncInsertFlush' AND {since}", fmt="TSV")
    result(f"6. queries of kind AsyncInsertFlush in the same time: {af}")
    plain_rows = [l.split("\t") for l in d.splitlines()]
    # exactly this kind is left out: the server's flush, with no named client behind it. Anything else plain from this user is a client still on the plain port.
    plain_clients = [r for r in plain_rows if not (r[0] == "AsyncInsertFlush" and r[1] == "0")]
    secure_otel = [l for l in rows_q.splitlines() if l.split("\t")[0] == "otelcollector" and l.split("\t")[1] == "1"]
    check(not plain_clients and bool(secure_otel), f"6. the collector's login sends only encrypted queries since it moved, apart from the server's own flush of asynchronous inserts (plain clients {plain_clients}, secure rows {len(secure_otel)})")


def s7():
    step("7. required: the plain ports close (a roll under load)")
    uid_ch = pod_uid(CH_POD)
    roll_crs(tls_sets(cert=True, keeper=True, ch=True, required=True), "required")
    s_req = roll_wait(CH_POD, uid_ch, "ClickHouse with required", 900)
    result(f"7. ClickHouse was not Ready for {s_req}s (the roll for `required`)")
    install_client_ca()
    time.sleep(30)
    plain = cc([], port="9000")
    check(plain[0] != 0, f"7. a plain client on 9000 is refused (rc {plain[0]}, {plain[2][-100:]})")
    sec = cc(["--secure", "--config-file", "/tmp/client.xml"])
    check(sec[0] == 0 and sec[1] == "otelcollector", f"7. a TLS client with the CA still works (rc {sec[0]}, {sec[1] or sec[2]})")
    ports = {p: (k("exec", CH_POD, "-c", "clickhouse-server", "--", "bash", "-c", f"exec 3<>/dev/tcp/127.0.0.1/{p}", check_=False).returncode == 0)
             for p in (9000, 8123, 9440, 8443)}
    check(not ports[9000] and not ports[8123] and ports[9440] and ports[8443], f"7. 9000 and 8123 closed, 9440 and 8443 open ({ports})")
    time.sleep(60)
    figures("7 required")


def s8():
    step("8. the way back: required off, plain ports return; the collector back on plain")
    uid_ch = pod_uid(CH_POD)
    roll_crs(tls_sets(cert=True, keeper=True, ch=True), "back-required")
    s_back = roll_wait(CH_POD, uid_ch, "ClickHouse, required off", 900)
    result(f"8. ClickHouse was not Ready for {s_back}s (the roll back from `required`)")
    install_client_ca()
    plain = cc([], port="9000")
    check(plain[0] == 0 and plain[1] == "otelcollector", f"8. the plain port answers again (rc {plain[0]})")
    collector({}, "plain-again")
    time.sleep(60)
    figures("8 back")

    # ---- end


def s9():
    step("end: every number the sender sent is in krateo_audit exactly once")
    s, retried, longest, _ = sender_state()
    k("delete", "pod", "sender", "--wait=false", check_=False)
    time.sleep(90)
    n, d = rows()
    result(f"END sender had sent {s} at its last report (retried {retried}, longest wait {longest:.1f}s); krateo_audit rows {n}, distinct {d}")
    check(n == d, f"no record twice ({n} rows, {d} distinct)")
    check(s > 0 and d >= s, f"every record the sender had reported accepted is stored ({d} stored, {s} reported)")
    # A count can hide a hole (a missing number behind the ones after the last report): the numbers must be CONTIGUOUS, 1 to the highest, nothing missing.
    r = chq(f"SELECT min(n), max(n), uniqExact(n) FROM (SELECT toUInt64OrZero(extract(Body, '-([0-9]+)$')) AS n FROM default.krateo_audit WHERE Body LIKE 'tls-{RUN_TAG[0]}-%') FORMAT TSV", fmt="TSV")
    try:
        lo, hi, dist = (int(x) for x in r.split())
    except Exception:  # noqa: BLE001
        lo = hi = dist = -1
    result(f"END numbers stored: lowest {lo}, highest {hi}, different {dist}; holes {hi - lo + 1 - dist if dist >= 0 else 'unknown'}")
    check(dist > 0 and lo == 1 and hi - lo + 1 == dist, f"the stored numbers are contiguous, nothing missing between 1 and the highest (lowest {lo}, highest {hi}, {dist} different)")


def load_state():
    """State of a run that continues from a later step: passwords, the CA in the client pod, the client config of tls-client."""
    DEFAULT_PW[0] = secret("clickhouse-default-password")
    OTEL_PW[0] = secret("otel-clickhouse-credentials")
    install_client_ca()
    cfg = "<clickhouse><openSSL><client><caConfig>/ca/ca.crt</caConfig></client></openSSL></clickhouse>"
    k("exec", "-i", "tls-client", "--", "sh", "-c", "cat > /tmp/client.xml", input_=cfg, check_=False)


STEPS = [("0", s0), ("1", s1), ("2", s2), ("3", s3), ("4", s4), ("5", s5), ("6", s6), ("7", s7), ("8", s8), ("9", s9)]


def phases(start="0"):
    names = [n for n, _ in STEPS]
    if start not in names:
        raise SystemExit(f"no step {start}: {names}")
    if start != "0":
        load_state()
        start_sender(int(os.environ.get("SENDER_SECONDS", "7200")))  # no sender runs when a run starts from a later step: a green step without load proves nothing
        time.sleep(30)
    failed_at = None
    for n, fn in STEPS[names.index(start):]:
        t = time.time()
        before = len(FAILS)
        log(f"=== step {n} starts at {int(time.time() - T_BEGIN)}s")
        STOP_AT_FIRST[0] = n == "0"
        try:
            fn()
        except SystemExit as e:
            STOP_AT_FIRST[0] = False
            check(False, f"step {n} aborted: {str(e)[:600]}")
        STOP_AT_FIRST[0] = False
        log(f"=== step {n} took {int(time.time() - t)}s; {len(FAILS) - before} new failures; {int(time.time() - T_BEGIN)}s since the start")
        if len(FAILS) > before and failed_at is None:
            failed_at = n
            (RESULTS / "failed-step").write_text(n)
        if len(FAILS) > before and n in ("0",):
            break  # nothing after a broken set-up means anything


def collect():
    for what in ("pods", "events"):
        (RESULTS / f"{what}.txt").write_text(k("get", what, "-o", "wide", check_=False).stdout)
    for name, sel in (("ch", CH_POD), ("keeper", KP_POD)):
        (RESULTS / f"{name}.log").write_text(k("logs", sel, "--tail=400", check_=False).stdout[-60000:])
    (RESULTS / "audit-collector.log").write_text(k("logs", f"deploy/{AUD}-audit", "--tail=400", check_=False).stdout[-60000:])
    (RESULTS / "sender.log").write_text(k("logs", "sender", check_=False).stdout[-20000:])


def main():
    try:
        phases(opt("--from", "0"))
    finally:
        try:
            collect()
        except Exception as e:  # noqa: BLE001
            log(f"collect failed: {e}")
    log(f"\n{len(FAILS)} failed, results in {RESULTS}")
    for f in FAILS:
        log("  FAIL " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
