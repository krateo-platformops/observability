#!/usr/bin/env python3
"""krateo-otlp-receiver and otel-collector-export of this checkout, connected as docs/otlp-receiver.md says, on a real cluster.

The export has two destinations, both this receiver: one over OTLP/HTTP, one over OTLP/gRPC. So every record must be counted once for each transport.
Made-up data only; certificate and token are made here. Asserted:
  1. rule off (the control): a pod without the export's label, and one of another namespace, open 4317, 4318 and 8888;
  2. rule on: the same pods open nothing; a pod with the export's label in its namespace opens 4317 and 4318, not 8888; the named reader opens 8888 only;
  3. no token and a wrong one are refused and count nothing, over HTTP (401) and over gRPC; the right one is accepted and counts one, over each; without
     TLS nothing is accepted on either port, also with the right token;
     the Secret in another form: with "Bearer " in front neither the word "Bearer" nor the token is accepted, with a line break at the end nothing is;
     with an empty value and with 31 characters the pod does not become Ready and answers nobody; a changed token counts after a restart, and not before;
  4. without sender.egressPolicy nothing arrives from the export, with it what waited arrives; then known numbers of logs, audit records, metrics and traces, sent to the export, are counted exactly, for each transport;
  5. the word in those records, in its attributes and in a request that is not valid, is not in the receiver's log; the totals are;
  6. the receiver is away for two minutes while data is sent: afterwards its new counters show exactly that data;
  7. store on: the same word is in the file on the volume (the control for 5: it did arrive), and still not in the log;
  8. outside: the same program with the chart's own configuration runs as a container on this machine, beside the cluster, with an address, a CA and a
     token of its own. The export is switched to it by values: the difference, which is printed, holds only the address, the CA, the names of the
     Secrets and the allowed address range. A log record, a metric and a trace, each with a mark of its own, arrive there and not at the
     receiver in the cluster. Before that the same without the allowed range: with Cilium no connection is opened and nothing arrives; kind's own plugin
     applies a policy a moment after a pod's start, so there only a connection from that moment may carry something, and after the receiver outside was restarted
     (every connection cut) nothing arrives on either. What waited arrives once the range is allowed, each record once over each transport.
     Then back by values, and three new marks arrive in the cluster and not outside.
     "Outside" is outside the cluster on the same machine: the data does not cross the internet;
  9. uninstall: the objects, the volume and the policy in the export's namespace are gone, and the export's own policy is still there.
Printed as MEASURED, not judged: how long the data took after the receiver was back, and the memory it used.

CNI=kindnet (default, kind's own; it applies NetworkPolicy) or CNI=cilium with CILIUM_SETUP_DIR, a folder with a setup.sh that creates a kind cluster of that name with Cilium.
Run: python3 tests/otlp-receiver-kind.py [repo-root] [--keep]    Needs docker, kind, kubectl, helm, openssl. Own kubeconfig, never the caller's. Exit 0 = passed."""
import collections
import datetime
import difflib
import importlib.util
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

_spec = importlib.util.spec_from_file_location("identity_kind", pathlib.Path(__file__).resolve().parent / "export-identity-kind.py")
K = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(K)  # its cluster helpers: kubectl and the images
check, sh, kc = K.check, K.sh, K.kc
CLUSTER, KC, WORK, PY, IMG = K.CLUSTER, K.KC, K.WORK, K.PY, K.IMG
TELEMETRYGEN = "ghcr.io/open-telemetry/opentelemetry-collector-contrib/telemetrygen:v0.167.0"
CNI = os.environ.get("CNI", "kindnet")
PLATFORM, NS, OTHER = "krateo-system", "receiver", "other"
NAME = "krateo-otlp-receiver"
HOST = f"{NAME}.{NS}.svc"
WORD = "unmistakable-" + uuid.uuid4().hex[:10]
TOKEN = secrets.token_hex(24)
EXPORT_LABEL = {"app.kubernetes.io/name": "otel-collector-export"}
# name -> (namespace, labels). Each pod holds the CA and can speak to the receiver by address.
PODS = {"labelled": (PLATFORM, EXPORT_LABEL), "unlabelled": (PLATFORM, {"app": "unlabelled"}), "elsewhere": (OTHER, EXPORT_LABEL), "reader": (NS, {"app": "reader"})}
OUT, OUT_NET = CLUSTER + "-outside", CLUSTER + "-outside-net"  # the receiver outside, and the container that holds its address and reads for the test
OUT_TOKEN = secrets.token_hex(24)
KINDS = ("log_records", "metric_points", "spans")
AT_START = 10  # seconds after a container's start in which a network plugin may not have applied its policy yet

CONNECT = """
import json, socket, sys
out = {}
for host, port in json.loads(sys.argv[1]):
    out[str(port)] = "closed"
    for _ in range(3):  # closed only when every try says so
        try:
            socket.create_connection((host, port), timeout=4).close()
            out[str(port)] = "open"
            break
        except OSError:
            pass
print(json.dumps(out))
"""
POST = """
import http.client, ssl, sys, urllib.error, urllib.request
host, token, body, scheme = sys.argv[1], sys.argv[2], sys.argv[3], (sys.argv[4:] or ["https"])[0]
h = {"Content-Type": "application/json"}
if token:
    h["Authorization"] = "Bearer " + token
try:
    r = urllib.request.urlopen(urllib.request.Request(f"{scheme}://{host}:4318/v1/logs", body.encode(), h), timeout=10, context=ssl.create_default_context(cafile="/ca/ca.crt"))
    print(r.status)
except urllib.error.HTTPError as e:
    print(e.code)
except (OSError, http.client.HTTPException) as e:
    print("no answer")
"""
READ = "import os; f = '/data/telemetry.json'; print(open(f).read() if os.path.exists(f) else '')"  # the file begins with the first record
# Every connection to the receiver outside, with the time it was first seen and the time it was gone. Runs in the container that holds its address.
WATCH = """
import json, time
known = set()
with open("/data/connections.jsonl", "a", buffering=1) as out:
    while True:
        now = set()
        for f in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in open(f).readlines()[1:]:
                c = line.split()
                port = int(c[1].rsplit(":", 1)[1], 16)
                if c[3] == "01" and port in (4317, 4318):  # 01: established
                    now.add((port, c[2]))
        for what, which in (("opened", now - known), ("closed", known - now)):
            for port, peer in which:
                out.write(json.dumps({"t": time.time(), "port": port, "peer": peer, "what": what}) + "\\n")
        known = now
        time.sleep(0.05)
"""
GET = "import sys, urllib.request; print(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())"


def helm(ns, *a, **kw):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def apply(doc, ns):
    kc("apply", "-f", "-", ns=ns, input=json.dumps(doc))


def until(fn, seconds, pause=3):
    end = time.time() + seconds
    while True:
        got = fn()
        if got or time.time() > end:
            return got
        time.sleep(pause)


def certificate(prefix, san):
    """A CA and a server certificate for one address: <prefix>-ca.crt, <prefix>-tls.crt and <prefix>-tls.key."""
    def ssl(*a):
        sh("openssl", *a, cwd=WORK)
    (WORK / "san.cnf").write_text(f"subjectAltName={san}\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
    ca, tls = f"{prefix}-ca", f"{prefix}-tls"
    ssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={ca}", "-keyout", f"{ca}.key", "-out", f"{ca}.crt", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=receiver", "-keyout", f"{tls}.key", "-out", f"{tls}.csr")
    ssl("x509", "-req", "-in", f"{tls}.csr", "-CA", f"{ca}.crt", "-CAkey", f"{ca}.key", "-CAcreateserial", "-days", "2", "-extfile", "san.cnf", "-out", f"{tls}.crt")


def secret(name, ns, data, kind="Opaque"):
    apply({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "type": kind, "stringData": data}, ns)


def receiver_pod():
    pods = [p for p in json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/name={NAME}", "-o", "json", ns=NS))["items"] if not p["metadata"].get("deletionTimestamp")]
    return pods[0] if len(pods) == 1 else None


def install_receiver(root, values):
    (WORK / "receiver.yaml").write_text(yaml.safe_dump(values))
    helm(NS, "upgrade", "--install", "r", str(root / "charts" / NAME), "-f", str(WORK / "receiver.yaml"))
    kc("rollout", "status", f"deploy/{NAME}", "--timeout=300s", ns=NS)
    time.sleep(15)  # the network plugin takes a policy over after a moment


def counters():
    """(kind, transport) -> records accepted, and ("audit", ""); zero when the series does not exist yet."""
    return counted(kc("exec", "reader", "--", "python3", "-c", GET, f"http://{receiver_pod()['status']['podIP']}:8888/metrics", ns=NS))


def counted(text):
    got = {(k, t): 0 for k in KINDS for t in ("http", "grpc")}
    got["audit", ""] = 0
    for line in text.splitlines():
        m = re.match(r"(otelcol_\w+?)(?:_total)?\{(.*)\} (\S+)$", line)
        if not m:
            continue
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m[2]))
        if m[1].startswith("otelcol_receiver_accepted_") and labels.get("receiver") == "otlp":
            got[m[1][len("otelcol_receiver_accepted_"):], labels["transport"]] += int(float(m[3]))
        elif m[1] == "otelcol_processor_filter_logs_filtered" and labels.get("filter") == "filter/audit":
            got["audit", ""] += int(float(m[3]))
    return got


def post(token, body, scheme="https"):
    return kc("exec", "labelled", "--", "python3", "-c", POST, HOST, token, body, scheme, ns=PLATFORM).strip()


def grpc(address, token, tls=True):
    """One log record over gRPC, straight to the receiver, from a pod with the export's label. Returns what the sender said."""
    name = "grpc-" + uuid.uuid4().hex[:6]
    args = ["logs", "--otlp-endpoint", f"{HOST}:4317", "--workers", "1", "--logs", "1", *(["--ca-cert", "/ca/ca.crt"] if tls else ["--otlp-insecure"])]
    if token:
        args += ["--otlp-header", f'authorization="Bearer {token}"']
    # no resolver: the name is in hostAliases, and gRPC's second lookup (TXT) gets its refusal at once
    apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": EXPORT_LABEL}, "spec": {
        "restartPolicy": "Never", "hostAliases": [{"ip": address, "hostnames": [HOST]}], "dnsPolicy": "None", "dnsConfig": {"nameservers": ["127.0.0.1"]},
        "volumes": [{"name": "ca", "secret": {"secretName": "ca"}}], "terminationGracePeriodSeconds": 1,
        "containers": [{"name": "g", "image": TELEMETRYGEN, "imagePullPolicy": "IfNotPresent", "args": args, "volumeMounts": [{"name": "ca", "mountPath": "/ca"}]}]}}, PLATFORM)
    until(lambda: kc("get", "pod", name, "-o", "jsonpath={.status.phase}", ns=PLATFORM).strip() in ("Succeeded", "Failed"), 90)
    said = kc("logs", name, ns=PLATFORM, check=False)
    kc("delete", "pod", name, ns=PLATFORM)
    return said


def restart_with(token, starts=True):
    """The Secret holds `token`, and the receiver's pod is a new one. starts=False: wait until the collector has ended instead; returns the new pod and its log."""
    secret("otlp-receiver-token", NS, {"token": token})
    kc("delete", "pod", "-l", f"app.kubernetes.io/name={NAME}", ns=NS)
    if starts:
        until(receiver_pod, 60)
        kc("rollout", "status", f"deploy/{NAME}", "--timeout=180s", ns=NS)
        time.sleep(15)
        return None, ""

    def ended():
        p = receiver_pod()
        s = (p or {}).get("status", {}).get("containerStatuses") or [{}]
        return p if s[0].get("restartCount") or "terminated" in s[0].get("state", {}) else None
    p = until(ended, 120)
    if not p:
        return None, ""
    name = p["metadata"]["name"]
    return receiver_pod(), kc("logs", name, "--previous", ns=NS, check=False) + kc("logs", name, ns=NS, check=False)


def record(text):
    return json.dumps({"resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": {"stringValue": text}}]}]}]})


def send(jobs):
    """One telemetrygen pod for each of {name: (kind, port of the export, further arguments)}; all must hand their records over."""
    tag = uuid.uuid4().hex[:6]
    for name, (kind, port, extra) in jobs.items():
        args = [kind, "--otlp-endpoint", f"krateo-otel-export.{PLATFORM}.svc:{port}", "--otlp-insecure", "--workers", "1", "--rate", "50", "--service", "made-up",
                "--otlp-attributes", 'k8s.namespace.name="team-a"', *extra]
        apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": f"gen-{name}-{tag}"}, "spec": {"restartPolicy": "Never", "containers": [
            {"name": "g", "image": TELEMETRYGEN, "imagePullPolicy": "IfNotPresent", "args": args}]}}, PLATFORM)
    for name in jobs:
        pod = f"gen-{name}-{tag}"
        phase = until(lambda: (lambda x: x if x in ("Succeeded", "Failed") else "")(kc("get", "pod", pod, "-o", "jsonpath={.status.phase}", ns=PLATFORM).strip()), 180)
        if phase != "Succeeded":
            check(False, f"{pod} handed its records to the export ({phase or 'not finished'}: {kc('logs', pod, ns=PLATFORM, check=False)[-300:]})")


def generate(n):
    """Send n logs, n + 1 audit records, n + 2 data points and n + 3 traces to the export. What must arrive, for each transport (audit: for both)."""
    word = ["--otlp-attributes", f'word="{WORD}"']
    send({"logs": ("logs", 4317, ["--logs", str(n), "--body", WORD, *word]),
          "audit": ("logs", 4319, ["--logs", str(n + 1), "--body", WORD, "--telemetry-attributes", 'event.name="audit"', *word]),
          "metrics": ("metrics", 4317, ["--metrics", str(n + 2), *word]),
          "traces": ("traces", 4317, ["--traces", str(n + 3), "--child-spans", "1", *word])})
    want = {("log_records", t): 2 * n + 1 for t in ("http", "grpc")}
    want.update({("metric_points", t): n + 2 for t in ("http", "grpc")})
    want.update({("spans", t): 2 * (n + 3) for t in ("http", "grpc")})  # one span and one child
    want["audit", ""] = 2 * (n + 1)
    return want


def plant():
    """One log record, one data point and one trace, each with a mark of its own."""
    marks = {k: f"planted-{k}-{uuid.uuid4().hex[:10]}" for k in ("log", "metric", "trace")}
    send({"log": ("logs", 4317, ["--logs", "1", "--body", marks["log"]]),
          "metric": ("metrics", 4317, ["--metrics", "1", "--telemetry-attributes", f'mark="{marks["metric"]}"']),
          "trace": ("traces", 4317, ["--traces", "1", "--child-spans", "1", "--telemetry-attributes", f'mark="{marks["trace"]}"'])})
    return marks


def install_export(root, values):
    (WORK / "export.yaml").write_text(yaml.safe_dump(values))
    helm(PLATFORM, "upgrade", "--install", "e", str(root / "charts/otel-collector-export"), "-f", str(WORK / "export.yaml"))
    kc("rollout", "status", "deploy/krateo-otel-export", "--timeout=300s")
    until(lambda: len(json.loads(kc("get", "pods", "-l", "app.kubernetes.io/instance=e", "-o", "json"))["items"]) == 1, 120)  # the one before is gone, with what it held
    time.sleep(15)


def leaves(x, at=""):
    """{path: value} of a values file; networkPolicy.egress is one value."""
    if at == "networkPolicy.egress" or not isinstance(x, (dict, list)):
        return {at: x}
    out = {}
    for k, v in (x.items() if isinstance(x, dict) else enumerate(x)):
        out.update(leaves(v, f"{at}[{k}]" if isinstance(x, list) else f"{at}.{k}".lstrip(".")))
    return out


def outside_exec(*a):
    return sh("docker", "exec", OUT_NET, "python3", "-c", *a)


def start_outside(root):
    """The receiver as a container on the network the cluster's nodes are on. Returns its address. Its configuration is the chart's own, with the files on."""
    sh("docker", "run", "-d", "--name", OUT_NET, "--network", "kind", "-v", f"{WORK}/outside:/data", "-v", f"{WORK}:/ca:ro", PY, "sleep", "100000")
    ip = sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", OUT_NET).strip()
    certificate("outside", f"IP:{ip}")
    docs = yaml.safe_load_all(sh("helm", "template", "r", str(root / "charts" / NAME), "-n", NS, "-f", str(root / "charts" / NAME / "ci/store-values.yaml")))
    (WORK / "outside.yaml").write_text(next(d for d in docs if d and d["kind"] == "ConfigMap")["data"]["relay"])
    mounts = {"outside.yaml": "/conf/relay.yaml", "outside-tls.crt": "/etc/otlp-receiver/tls/tls.crt", "outside-tls.key": "/etc/otlp-receiver/tls/tls.key"}
    for f in mounts:
        (WORK / f).chmod(0o644)  # the collector is user 10001
    sh("docker", "run", "-d", "--name", OUT, "--network", f"container:{OUT_NET}", "--read-only", "--user", "10001:10001", "-v", f"{WORK}/outside:/data", "-e", f"OTLP_RECEIVER_TOKEN={OUT_TOKEN}",
       *[x for f, to in mounts.items() for x in ("-v", f"{WORK}/{f}:{to}:ro")], IMG, "--config=/conf/relay.yaml")
    up = until(lambda: "Everything is ready" in (lambda r: r.stdout + r.stderr)(subprocess.run(["docker", "logs", OUT], capture_output=True, text=True)), 60)
    check(bool(up), f"the receiver outside runs, at {ip}")
    return ip


def outside_counters():
    return counted(outside_exec(GET, "http://127.0.0.1:8888/metrics"))


def connections():
    """What WATCH wrote: every connection that was opened, as (time, port, still open)."""
    opened, over = {}, []
    for line in (WORK / "outside/connections.jsonl").read_text().splitlines():
        c = json.loads(line)
        key = (c["port"], c["peer"])
        if c["what"] == "opened":
            opened[key] = c["t"]
        else:
            over.append((opened.pop(key), c["port"], False))
    return sorted(over + [(t, k[0], True) for k, t in opened.items()])


def restart_outside():
    """The receiver outside ends and starts again: every connection to it is cut, and its counters begin at zero."""
    sh("docker", "restart", "-t", "10", OUT)
    def answers():
        r = subprocess.run(["docker", "exec", OUT_NET, "python3", "-c", GET, "http://127.0.0.1:8888/metrics"], capture_output=True, text=True)
        return r.returncode == 0
    check(bool(until(answers, 60)), "the receiver outside was restarted: every connection to it was cut")


def export_start():
    """When the container of the export's only pod started."""
    pod = json.loads(kc("get", "pods", "-l", "app.kubernetes.io/instance=e", "-o", "json"))["items"]
    return datetime.datetime.fromisoformat(pod[0]["status"]["containerStatuses"][0]["state"]["running"]["startedAt"].replace("Z", "+00:00")).timestamp()


def planted_in(text):
    """{mark: number of records with it} in a receiver's file."""
    return collections.Counter(re.findall(r"planted-(?:log|metric|trace)-[0-9a-f]{10}", text))


def arrives(label, before, want, seconds):
    """The counters rise by exactly `want`, and stay there."""
    goal = {k: before[k] + v for k, v in want.items()}
    t0 = time.time()
    until(lambda: all(counters()[k] >= v for k, v in goal.items()), seconds)
    took = time.time() - t0
    time.sleep(20)  # longer than the export's batch time: something sent twice would show
    got = counters()
    bad = {k: (got[k] - before[k], want[k]) for k in want if got[k] != goal[k]}
    check(not bad, f"{label}: counted exactly {sorted(want.items())}" + (f"; (got, wanted) {bad}" if bad else ""))
    return took


def log():
    return kc("logs", f"deploy/{NAME}", "--tail=-1", ns=NS)


def opens(label, ip, want):
    for pod, ports in want.items():
        got = json.loads(kc("exec", pod, "--", "python3", "-c", CONNECT, json.dumps([[ip, p] for p in (4317, 4318, 8888)]), ns=PODS[pod][0]))
        have = sorted(int(p) for p, s in got.items() if s == "open")
        check(have == sorted(ports), f"{label}: {pod} opens {sorted(ports) or 'nothing'}" + ("" if have == sorted(ports) else f" (it opened {have})"))


def fetch(images):
    for i in images:
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            docker_guard.pull_image(i)


def create_cluster(images):
    """A cluster with the network plugin of CNI, the images in it, and the three namespaces."""
    if CNI == "cilium":
        sh("bash", str(pathlib.Path(os.environ["CILIUM_SETUP_DIR"], "setup.sh")), CLUSTER, env=dict(os.environ, KUBECONFIG=KC))
    else:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "180s")
    for n, i in enumerate(images):
        tar = str(WORK / f"image-{n}.tar")
        plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
        sh("docker", "save", "--platform", plat, "-o", tar, i)
        sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
    ds = kc("get", "ds", "-o", "name", ns="kube-system")
    check(CNI in ds, f"the network plugin that runs is {CNI} ({ds.split()})")
    for n in (PLATFORM, NS, OTHER):
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", n)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    if CNI not in ("kindnet", "cilium"):
        raise SystemExit("CNI is kindnet or cilium")
    images = (IMG, PY, TELEMETRYGEN)
    fetch(images)
    try:
        create_cluster(images)
        certificate("inside", f"DNS:{HOST}")
        ca = (WORK / "inside-ca.crt").read_text()
        secret("otlp-receiver-tls", NS, {"tls.crt": (WORK / "inside-tls.crt").read_text(), "tls.key": (WORK / "inside-tls.key").read_text()}, "kubernetes.io/tls")
        secret("otlp-receiver-token", NS, {"token": TOKEN})
        secret("otlp-receiver-access", PLATFORM, {"authorization": "Bearer " + TOKEN, "ca.crt": ca})

        print("--- 1. the receiver, rule off", flush=True)
        values = {"tls": {"existingSecret": {"name": "otlp-receiver-tls"}}, "auth": {"existingSecret": {"name": "otlp-receiver-token"}},
                  "metrics": {"allowFrom": [{"podSelector": {"matchLabels": {"app": "reader"}}}]}}
        install_receiver(root, {**values, "networkPolicy": {"enabled": False}})
        address = kc("get", "svc", NAME, "-o", "jsonpath={.spec.clusterIP}", ns=NS).strip()
        for name, (ns, labels) in PODS.items():
            secret("ca", ns, {"ca.crt": ca})
            # hostAliases: the policy for the export's pods also selects the pod `labelled`, which then has no DNS
            apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": labels}, "spec": {
                "hostAliases": [{"ip": address, "hostnames": [HOST]}], "terminationGracePeriodSeconds": 1, "volumes": [{"name": "ca", "secret": {"secretName": "ca"}}],
                "containers": [{"name": "c", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "100000"], "volumeMounts": [{"name": "ca", "mountPath": "/ca"}]}]}}, ns)
            kc("wait", "--for=condition=Ready", f"pod/{name}", "--timeout=180s", ns=ns)
        opens("rule off", receiver_pod()["status"]["podIP"], {p: [4317, 4318, 8888] for p in PODS})

        print("--- 2. rule on", flush=True)
        values["sender"] = {"egressPolicy": True}
        install_receiver(root, values)
        opens("rule on", receiver_pod()["status"]["podIP"], {"labelled": [4317, 4318], "unlabelled": [], "elsewhere": [], "reader": [8888]})

        print("--- 3. the token", flush=True)
        zero = counters()
        check(post("", record(WORD)) == "401", "no token: refused (401)")
        check(post("wrong-" + TOKEN[6:], record(WORD)) == "401", "a wrong token: refused (401)")
        check(counters() == zero, "neither is counted")
        check(post(TOKEN, record(WORD)) == "200", "the right token: accepted")
        check(counters() == {**zero, ("log_records", "http"): zero["log_records", "http"] + 1}, "and counted once")
        code = post(TOKEN, '{"resourceLogs": "' + WORD + '"}')
        check(code == "400", f"a request that is not valid: refused ({code})")

        zero = counters()
        no = "(?i)unauthenticated|missing or empty authorization|does not match expected"
        for label, token in (("no token", ""), ("a wrong token", "wrong-" + TOKEN[6:])):
            said = grpc(address, token)
            check(bool(re.search(no, said)) and counters() == zero, f"gRPC, {label}: refused and not counted")
            if not re.search(no, said):
                print(said[-1500:], flush=True)
        grpc(address, TOKEN)
        check(counters() == {**zero, ("log_records", "grpc"): zero["log_records", "grpc"] + 1}, "gRPC, the right token: accepted and counted once")
        zero = counters()
        code = post(TOKEN, record(WORD), "http")
        check(code != "200" and counters() == zero, f"HTTP without TLS, the right token: not accepted ({code})")
        grpc(address, TOKEN, tls=False)
        check(counters() == zero, "gRPC without TLS, the right token: not accepted")

        print("--- 3b. the Secret in another form", flush=True)
        restart_with("Bearer " + TOKEN)
        zero = counters()
        got = [post(t, record(WORD)) for t in ("Bearer", "", TOKEN)]
        check(got == ["401"] * 3 and counters() == zero, f'the value "Bearer <token>": the word "Bearer" is refused, no token and the token too ({got})')
        restart_with(TOKEN + "\n")
        zero = counters()
        got = [post(t, record(WORD)) for t in ("Bearer", "", TOKEN)]
        check(got == ["401"] * 3 and counters() == zero, f"the value with a line break at the end: nobody is let in ({got})")
        for label, token in (("an empty value", ""), ("15 characters", TOKEN[:15]), ("31 characters", TOKEN[:31])):
            pod, text = restart_with(token, starts=False)
            ready = [c["status"] for c in (pod or {}).get("status", {}).get("conditions", []) if c["type"] == "Ready"]
            check(pod is not None and ready == ["False"], f"{label}: the collector ends and the pod is not Ready {ready}")
            check("the_token_needs_32_characters" in text and not (token and token in text), f"{label}: the log names the reason, and not the value")
            got = [post(t, record(WORD)) for t in (token, "Bearer")]
            check(got == ["no answer"] * 2, f"{label}: nobody gets an answer ({got})")
        restart_with(TOKEN[:32])
        check(post(TOKEN[:32], record(WORD)) == "200", "32 characters: starts, and that token is accepted (the control)")
        secret("otlp-receiver-token", NS, {"token": TOKEN})
        time.sleep(90)  # longer than the kubelet takes to renew a mounted Secret
        check([post(t, record(WORD)) for t in (TOKEN[:32], TOKEN)] == ["200", "401"], "a changed token without a restart: the old one is still the right one")
        restart_with(TOKEN)
        check([post(t, record(WORD)) for t in (TOKEN[:32], TOKEN)] == ["401", "200"], "after the restart: the new one, and the old one is refused")

        print("--- 4. through the export", flush=True)
        def export_values(host, access):
            common = {"headers": [{"name": "Authorization", "secretKeyRef": {"name": access, "key": "authorization"}}],
                      "tls": {"caSecretRef": {"name": access, "key": "ca.crt"}}, "signals": ["logs", "metrics", "traces", "audit"]}
            return json.loads(json.dumps({  # no shared parts: the printed file stays plain
                "destinations": [{"name": "over-http", "protocol": "http", "endpoint": f"https://{host}:4318", **common}, {"name": "over-grpc", "protocol": "grpc", "endpoint": f"{host}:4317", **common}],
                "scope": {"namespaces": ["team-a"]}, "delivery": {"retryMaxElapsedTime": "900s"}, "networkPolicy": {"egress": []}}))
        inside = export_values(HOST, "otlp-receiver-access")
        install_receiver(root, {**values, "sender": {"egressPolicy": False}})
        install_export(root, inside)
        before = counters()
        plant()
        time.sleep(45)
        check(counters() == before, "without sender.egressPolicy nothing arrives from the export")
        install_receiver(root, values)
        one_each = {(k, t): 2 if k == "spans" else 1 for k in KINDS for t in ("http", "grpc")}
        arrives("with it, what waited", before, {**one_each, ("audit", ""): 0}, 300)
        before = counters()
        arrives("through the export", before, generate(40), 120)

        print("--- 5. the log", flush=True)
        total = counters()["log_records", "http"]
        line = re.compile(rf"otelcol_receiver_accepted_log_records(_total)?\{{transport=http\}} {total}\b")
        check(bool(until(lambda: line.search(log()), 150, 10)), f"the totals are in the log within two minutes ({total} log records over http)")
        audit = counters()["audit", ""]
        check(audit > 0 and bool(until(lambda: re.search(rf"audit_records\S* {audit}\b", log()), 150, 10)), f"the audit records have a total of their own, and it is the counted one ({audit})")
        check(bool(re.search(r"otelcol_process_uptime\w*(\{\})? [\d.]+", log())), "and the age of the counters is next to them")
        text = log()
        check(len(text.splitlines()) > 5 and WORD not in text, "the word is not in the log")
        check(TOKEN not in text, "the token is not in the log")
        if WORD in text or not line.search(text):
            print(text[-3000:], flush=True)

        print("--- 6. away for two minutes", flush=True)
        kc("scale", f"deploy/{NAME}", "--replicas=0", ns=NS)
        check(bool(until(lambda: not json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/name={NAME}", "-o", "json", ns=NS))["items"], 120)), "the receiver is gone")
        t0 = time.time()
        want = generate(25)
        time.sleep(max(0, 120 - (time.time() - t0)))
        kc("scale", f"deploy/{NAME}", "--replicas=1", ns=NS)
        kc("rollout", "status", f"deploy/{NAME}", "--timeout=180s", ns=NS)
        took = arrives("after two minutes away", {k: 0 for k in want}, want, 420)
        print(f"MEASURED {CNI} | all of it was there {took:.0f} s after the receiver was Ready", flush=True)
        check(WORD not in log(), "the word is not in the log")

        print("--- 7. store on", flush=True)
        install_receiver(root, {**values, "store": {"enabled": True}})
        arrives("store on", counters(), generate(10), 240)
        check(WORD not in log(), "the word is not in the log")
        node = receiver_pod()["spec"]["nodeName"]
        apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "files"}, "spec": {"nodeName": node, "terminationGracePeriodSeconds": 1, "securityContext": {"runAsUser": 10001, "runAsGroup": 10001},
               "volumes": [{"name": "d", "persistentVolumeClaim": {"claimName": NAME}}],
               "containers": [{"name": "c", "image": PY, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "100000"], "volumeMounts": [{"name": "d", "mountPath": "/data"}]}]}}, NS)
        kc("wait", "--for=condition=Ready", "pod/files", "--timeout=180s", ns=NS)
        def in_cluster():
            return kc("exec", "files", "--", "python3", "-c", READ, ns=NS)
        kept = in_cluster()
        check(WORD in kept and all(k in kept for k in ("resourceLogs", "resourceMetrics", "resourceSpans")), "the word is in the file, and so are all three kinds")

        print("--- 8. outside the cluster, on this machine", flush=True)
        (WORK / "outside").mkdir()
        (WORK / "outside").chmod(0o777)
        ip = start_outside(root)
        for label, token in (("without a token", ""), ("with the token of the other receiver", TOKEN)):
            code = outside_exec(POST.replace("/ca/ca.crt", "/ca/outside-ca.crt"), ip, token, record(WORD)).strip()
            check(code == "401", f"the receiver outside refuses a request {label} ({code})")
        secret("outside-access", PLATFORM, {"authorization": "Bearer " + OUT_TOKEN, "ca.crt": (WORK / "outside-ca.crt").read_text()})
        outside = export_values(ip, "outside-access")
        outside["networkPolicy"]["egress"] = [{"cidr": f"{ip}/32", "ports": [4317, 4318]}]
        for line_ in difflib.unified_diff(yaml.safe_dump(inside).splitlines(), yaml.safe_dump(outside).splitlines(), "export-to-the-cluster.yaml", "export-to-outside.yaml", lineterm=""):
            print("DIFF " + line_, flush=True)
        one, two = leaves(inside), leaves(outside)
        changed = {k for k in {**one, **two} if one.get(k) != two.get(k)}
        may = {"networkPolicy.egress"} | {f"destinations[{i}].{k}" for i in (0, 1) for k in ("endpoint", "headers[0].secretKeyRef.name", "tls.caSecretRef.name")}
        check(changed == may, f"the values differ in the address, the CA, the Secret's name and the allowed range, and in nothing else {sorted(changed ^ may) or ''}")
        still = counters()
        sh("docker", "exec", "-d", OUT_NET, "python3", "-c", WATCH)
        check(bool(until(lambda: (WORK / "outside/connections.jsonl").exists(), 20)), "the connections to the receiver outside are recorded")
        outside_exec(f"import socket, time; c = socket.create_connection(({ip!r}, 4318)); time.sleep(1); c.close(); time.sleep(1)")
        check(len(connections()) == 1 and not connections()[0][2], "and a connection of this test is in that record, opened and closed (the control)")
        install_export(root, {**outside, "networkPolicy": {"egress": []}})
        began = export_start()
        opens("without the allowed address range, a new connection", ip, {"labelled": []})
        marks = plant()
        time.sleep(45)
        early = sorted(k for k, m in marks.items() if m in outside_exec(READ))
        opened = [(round(t - began, 1), port) for t, port, _ in connections()[1:]]
        print(f"MEASURED {CNI} | connections of the blocked export, (seconds after its container started, port): {opened}; what arrived over them: {early}", flush=True)
        if CNI == "cilium":  # applies a policy from the pod's first packet
            check(not early and not opened, "without the allowed address range no connection is opened and nothing arrives outside")
        else:  # kind's own plugin applies it a moment after the pod's start, and leaves a connection alone that is open by then
            check(all(after < AT_START for after, _ in opened), f"without the allowed address range no connection is opened later than {AT_START} s after the export's start")
            check(bool(opened) or not early, "and what arrived came over one from before that")
        restart_outside()
        blocked = {**{("first " + k): m for k, m in marks.items()}, **plant()}
        time.sleep(45)
        text = outside_exec(READ)
        late = sorted(k for k, m in blocked.items() if m in text and k not in {"first " + e for e in early})
        check(not late and not any(outside_counters().values()), f"once its connections are cut, nothing arrives outside on any plugin {late or ''}")
        check(not [c for c in connections() if c[2]], "and no connection is open")
        check(counters() == still, "nor in the cluster")
        install_export(root, outside)
        # Only the policy changed, so the export's pod is the same one, and it still holds what it could not hand over. That comes first, and is counted by its marks.
        once = {"log": 2, "metric": 2, "trace": 4}  # records with a mark when each arrives once over each transport; a trace has two spans
        def times(which):
            seen = planted_in(outside_exec(READ))
            return {m: (seen[m], once[m.split("-")[1]]) for m in which.values()}
        until(lambda: all(n >= w for n, w in times(blocked).values()), 300)
        time.sleep(20)
        waited = times(blocked)
        check(all(n == w for n, w in waited.values()), "with the allowed address range, what waited arrives outside, each record once over each transport"
              + ("" if all(n == w for n, w in waited.values()) else f" (mark: (got, wanted) {waited})"))
        base, lines = outside_counters(), len(outside_exec(READ).splitlines())
        marks = plant()
        there = until(lambda: (lambda t: t if all(m in t for m in marks.values()) else "")(outside_exec(READ)), 120) or outside_exec(READ)
        time.sleep(20)
        here = in_cluster()
        for k, m in marks.items():
            check(m in there and m not in here, f"the planted {k} is at the receiver outside, and not at the one in the cluster ({m})")
        got = {k: v - base[k] for k, v in outside_counters().items()}
        want = {**one_each, ("audit", ""): 0}
        check(got == want, "outside: exactly the planted ones are counted, over http and over grpc" + ("" if got == want else f" (got {got})"))
        again = times({**{"waited " + k: m for k, m in blocked.items()}, **marks})
        check(all(n == w for n, w in again.values()), "and no mark is there more than once over each transport" + ("" if all(n == w for n, w in again.values()) else f" (mark: (got, wanted) {again})"))
        if got != want or any(n != w for n, w in again.values()):
            for line_ in outside_exec(READ).splitlines()[lines:]:
                print("ARRIVED since the base: " + (", ".join(sorted(set(re.findall(r"planted-\w+-[0-9a-f]+", line_)))) or line_[:600]), flush=True)
        check(counters() == still, "the counters in the cluster did not move")
        install_export(root, inside)
        marks = plant()
        here = until(lambda: (lambda t: t if all(m in t for m in marks.values()) else "")(in_cluster()), 120) or in_cluster()
        time.sleep(20)
        there = outside_exec(READ)
        check(all(m in here for m in marks.values()), "back by the first values: three new marks are at the receiver in the cluster")
        check(not any(m in there for m in marks.values()), "and not outside")
        restarts = [s["restartCount"] for s in receiver_pod()["status"]["containerStatuses"]]
        check(restarts == [0], f"the receiver was not restarted by the cluster ({restarts})")
        used = re.search(r"otelcol_process_memory_rss\w*\{.*\} (\S+)", kc("exec", "reader", "--", "python3", "-c", GET, f"http://{receiver_pod()['status']['podIP']}:8888/metrics", ns=NS))
        print(f"MEASURED {CNI} | resident memory {float(used[1]) / 2**20:.0f} MiB" if used else "MEASURED no memory counter", flush=True)
        refused = sorted(set(re.findall(r"otelcol_receiver_(?:refused|failed)_\w+\{transport=\w+\} \S+", log())))
        print(f"MEASURED {CNI} | refused or failed in the totals: {refused or 'no such line'}", flush=True)

        print("--- 9. uninstall", flush=True)
        kinds = "deploy,pods,svc,cm,pvc,networkpolicy,secret,sa"
        mine = ("-l", "app.kubernetes.io/instance=r", "-o", "name")
        with_it = set(kc("get", "networkpolicy", "-o", "name").split())
        ours = kc("get", kinds, *mine, ns=NS).split()
        check(f"networkpolicy.networking.k8s.io/{NAME}-sender" in with_it and len(ours) >= 6, f"before: the policy in the export's namespace, and {len(ours)} objects in its own (the control)")
        volume = kc("get", "pvc", NAME, "-o", "jsonpath={.spec.volumeName}", ns=NS).strip()
        check(bool(volume) and volume in kc("get", "pv", "-o", "name"), "before: the volume is there")
        kc("delete", "pod", "files", ns=NS)
        helm(NS, "uninstall", "r", "--wait", "--timeout", "180s")
        until(lambda: not kc("get", kinds, *mine, ns=NS).split() and volume not in kc("get", "pv", "-o", "name"), 180)
        left = kc("get", kinds, *mine, ns=NS).split() + kc("get", kinds, *mine, ns=PLATFORM).split()
        check(not left, f"nothing of the release is left, here and in the export's namespace {left or ''}")
        after = set(kc("get", "networkpolicy", "-o", "name").split())
        check(with_it - after == {f"networkpolicy.networking.k8s.io/{NAME}-sender"} and len(after) >= 1, f"in the export's namespace only the receiver's policy went {sorted(after)}")
        check(volume not in kc("get", "pv", "-o", "name"), "the volume is gone (its StorageClass has reclaimPolicy Delete)")
    finally:
        if K.FAILS:
            print(kc("get", "pods", "-A", "-o", "wide", check=False)[-3000:], flush=True)
            for ns, d in ((NS, NAME), (PLATFORM, "krateo-otel-export")):
                print(kc("logs", f"deploy/{d}", "--tail=25", ns=ns, check=False)[-4000:], flush=True)
            print("".join(subprocess.run(["docker", "logs", "--tail", "25", OUT], capture_output=True, text=True).stderr)[-4000:], flush=True)
        if "--keep" not in sys.argv:
            sh("docker", "rm", "-f", OUT, OUT_NET, check=False)
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print(f"{len(K.FAILS)} failed")
    return 1 if K.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
