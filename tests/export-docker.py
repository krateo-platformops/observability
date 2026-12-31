#!/usr/bin/env python3
"""otel-collector-export, run as rendered, against stand-in receivers that need TLS and a header credential.

The chart is rendered with `helm template` and the collector is started from the Deployment it renders: the same
image, command, arguments, read-only root filesystem and non-root user, the environment from the Secrets (the test
holds the Secrets' values), and the Secret volumes' files at the paths the chart mounts them at. The ConfigMap is used
as rendered, byte for byte. Only the network is the test's.

Everything secret is made here, at run time, and never printed or written outside the temporary directory: a CA, a
server certificate, a client certificate, and the header credential.

Stand-ins (one collector each, receiver side only, files out):
  standin-http   OTLP/HTTP over TLS; refuses (401) a request without the right Authorization header
  standin-grpc   OTLP/gRPC over TLS with a REQUIRED client certificate; refuses a call without the right header
The export collector sends to them as destinations `primary` (protocol http; logs, metrics, traces) and `second`
(protocol grpc; mutual TLS; audit only). telemetrygen sends in on 4317 and 4319, the contract ports.

  1. credentials and TLS: logs, metrics and traces arrive at `primary`, audit arrives at `second`; the stand-ins
     refuse a missing or wrong credential (direct control), and an export collector holding a WRONG credential
     delivers nothing and counts failed sends (control for the run above)
  2. scope: a record from a namespace not in scope.namespaces does not arrive; with unscoped false a record with no
     namespace does not arrive either. An in-scope record arrives in the same run (positive control), and so does a
     record with no namespace while unscoped is true
  3. audit: what is sent to 4319 arrives only at the destination that lists audit and never at the other;
     the same record sent to 4317 (the logs pipeline) never reaches it
  4. a signal no destination lists is accepted and discarded (a pipeline of its own that ends in the nop exporter: the sender
     gets no error, nothing reaches a destination; run 4c plants a word in logs that no destination lists); 4319 with no
     audit destination is still refused (connection refused: that receiver is not started)
  5. a dead destination costs the senders nothing: the sender's calls succeed for the whole run while the exporter
     queue overflows and drops (measured: the counters), so a slow or dead export endpoint cannot push back on the
     platform's collectors
  6. the collector's own metrics carry the names docs/export.md tells operators to alert on

Run: python3 tests/export-docker.py [repo-root]     (needs docker, helm, openssl and PyYAML; pulls nothing but the two
pinned images below on first use)
Exit 0 = every check passed.
"""
import json
import os
import pathlib
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-export"
# The sender is telemetrygen from the same release train as the collector the chart pins (appVersion 0.167.0).
TELEMETRYGEN = "ghcr.io/open-telemetry/opentelemetry-collector-contrib/telemetrygen:v0.167.0"
NAMESPACE = "krateo-system"

results = []
# Every metric name seen on any scrape of the export collector in this run (a failure counter exists only after its first failure).
SEEN_NAMES = set()


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    results.append(ok)
    return ok


def run(*args, check_rc=True, timeout=None):
    return subprocess.run(list(args), check=check_rc, capture_output=True, text=True, timeout=timeout)


def docker(*args, **kw):
    return run("docker", *args, **kw)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


# ---------------------------------------------------------------------------------------------- certificates
def make_pki(d):
    """A CA, one server certificate for both stand-ins, one client certificate. PEM files in d."""
    def sh(*a):
        run("openssl", *a)

    sh("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(d / "ca.key"))
    sh("req", "-new", "-x509", "-key", str(d / "ca.key"), "-subj", "/CN=export-test-ca", "-days", "2",
       "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
       "-addext", "subjectKeyIdentifier=hash",
       "-out", str(d / "ca.crt"))
    for name, san, usage in (("server", "DNS:standin-http,DNS:standin-grpc,DNS:localhost,IP:127.0.0.1", "serverAuth"),
                             ("client", "DNS:export-client", "clientAuth")):
        sh("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(d / f"{name}.key"))
        sh("req", "-new", "-key", str(d / f"{name}.key"), "-subj", f"/CN={name}", "-out", str(d / f"{name}.csr"))
        (d / f"{name}.ext").write_text(f"subjectAltName={san}\nextendedKeyUsage={usage}\nbasicConstraints=CA:FALSE\nauthorityKeyIdentifier=keyid\n")
        sh("x509", "-req", "-in", str(d / f"{name}.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(d / "ca.key"),
           "-CAcreateserial", "-days", "2", "-extfile", str(d / f"{name}.ext"), "-out", str(d / f"{name}.crt"))
    for f in d.iterdir():
        os.chmod(f, 0o644)  # test material; the container's user (10001) must read it through the bind mount


# ---------------------------------------------------------------------------------------------- the chart
def render(root, values):
    f = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    yaml.safe_dump(values, f)
    f.close()
    try:
        r = run("helm", "template", "export-test", str(root / CHART), "-n", NAMESPACE, "-f", f.name)
    finally:
        os.unlink(f.name)
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return (next(d for d in docs if d["kind"] == "ConfigMap"), next(d for d in docs if d["kind"] == "Deployment"))


def destinations(dead=False):
    """The two destinations, as a values.yaml would write them. Secret NAMES only; the values are the test's."""
    return [
        {"name": "primary", "endpoint": "https://standin-http:4318" if not dead else "https://nowhere-http:4318",
         "protocol": "http", "signals": ["logs", "metrics", "traces"],
         "headers": [{"name": "Authorization", "secretKeyRef": {"name": "export-credentials", "key": "authorization"}}],
         "tls": {"caSecretRef": {"name": "export-ca", "key": "ca.crt"}}},
        {"name": "second", "endpoint": "standin-grpc:4317" if not dead else "nowhere-grpc:4317",
         "protocol": "grpc", "signals": ["audit"],
         "headers": [{"name": "Authorization", "secretKeyRef": {"name": "export-credentials", "key": "authorization"}}],
         "tls": {"caSecretRef": {"name": "export-ca", "key": "ca.crt"},
                 "clientCertSecretRef": {"name": "export-mtls"}}},
    ]


class Export:
    """The export collector, started from the rendered Deployment."""

    def __init__(self, root, net, work, secrets, values, name):
        self.cm, self.dep = render(root, values)
        self.name = f"{net}-{name}"
        self.net = net
        self.metrics_port = free_port()
        self.health_port = free_port()
        c = self.dep["spec"]["template"]["spec"]["containers"][0]
        pod = self.dep["spec"]["template"]["spec"]
        d = pathlib.Path(tempfile.mkdtemp(prefix=f"{name}-", dir=work))
        os.chmod(d, 0o755)
        (d / "relay.yaml").write_text(self.cm["data"]["relay"])
        os.chmod(d / "relay.yaml", 0o644)
        args = ["run", "-d", "--name", self.name, "--network", net, "--network-alias", "krateo-otel-export",
                "--read-only", "--user", f"{pod['securityContext']['runAsUser']}:{pod['securityContext']['runAsGroup']}",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "-p", f"127.0.0.1:{self.metrics_port}:8888", "-p", f"127.0.0.1:{self.health_port}:13133",
                "-v", f"{d / 'relay.yaml'}:/conf/relay.yaml:ro"]
        for e in c["env"]:
            ref = (e.get("valueFrom") or {}).get("secretKeyRef")
            if ref:
                args += ["-e", f"{e['name']}={secrets[ref['name']][ref['key']].decode()}"]
            elif "value" in e:
                args += ["-e", f"{e['name']}={e['value']}"]
            else:
                args += ["-e", f"{e['name']}={ {'MY_POD_IP': '0.0.0.0', 'OTEL_K8S_NAMESPACE': NAMESPACE, 'OTEL_K8S_POD_NAME': 'export-test'}[e['name']] }"]
        mounts = {m["name"]: m["mountPath"] for m in c["volumeMounts"]}
        for v in pod["volumes"]:
            if "secret" in v:
                for item in v["secret"]["items"]:
                    f = d / f"{v['name']}-{item['path']}"
                    f.write_bytes(secrets[v["secret"]["secretName"]][item["key"]])
                    os.chmod(f, 0o644)
                    args += ["-v", f"{f}:{mounts[v['name']]}/{item['path']}:ro"]
        args += [c["image"], *c["args"]]
        docker(*args)
        self.wait_ready()

    def wait_ready(self):
        for _ in range(60):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.health_port}/", timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                pass
            time.sleep(0.5)
        print(docker("logs", self.name, check_rc=False).stderr[-2500:])
        raise SystemExit("FAIL the export collector never became ready")

    def metrics(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.metrics_port}/metrics", timeout=5) as r:
            text = r.read().decode()
        out = {}
        for line in text.splitlines():
            if line.startswith("#") or " " not in line:
                continue
            series, value = line.rsplit(" ", 1)
            out[series] = float(value)
        SEEN_NAMES.update(names(out))
        return out

    def stop(self):
        docker("rm", "-f", self.name, check_rc=False)


def diagnose(*containers):
    """On a failed positive control: what the containers say about it (their warnings and errors, no data)."""
    for c in containers:
        logs = docker("logs", c.name, check_rc=False)
        lines = [l for l in (logs.stdout + logs.stderr).splitlines() if any(w in l.lower() for w in ("error", "warn", "fail"))]
        print(f"--- {c.name}: {len(lines)} warning/error line(s); the last 6:")
        for l in lines[-6:]:
            print("    " + (l[l.index('"error"'):] if '"error"' in l else l)[:500])


def total(metrics, prefix):
    """Sum of every series whose name (before any label) is `prefix`."""
    return sum(v for k, v in metrics.items() if k.split("{")[0] == prefix)


def names(metrics):
    return {k.split("{")[0] for k in metrics}


# ---------------------------------------------------------------------------------------------- stand-ins
class StandIn:
    def __init__(self, net, work, pki, token, kind):
        self.kind = kind
        self.name = f"{net}-standin-{kind}"
        d = pathlib.Path(tempfile.mkdtemp(prefix=f"standin-{kind}-", dir=work))
        os.chmod(d, 0o755)
        self.out = d / "out"
        self.out.mkdir()
        os.chmod(self.out, 0o777)
        tls = {"cert_file": "/pki/server.crt", "key_file": "/pki/server.key"}
        if kind == "grpc":
            tls["client_ca_file"] = "/pki/ca.crt"  # mutual TLS: the export collector must present its client certificate
        proto = {"http": {"endpoint": "0.0.0.0:4318"}} if kind == "http" else {"grpc": {"endpoint": "0.0.0.0:4317"}}
        for p in proto.values():
            p["tls"] = tls
            p["auth"] = {"authenticator": "bearertokenauth"}
        cfg = {
            "extensions": {"bearertokenauth": {"scheme": "Bearer", "token": "${env:EXPECTED_TOKEN}"}},
            "receivers": {"otlp": {"protocols": proto}},
            "exporters": {"file": {"path": "/out/received.json"}},
            "service": {"extensions": ["bearertokenauth"],
                        "pipelines": {s: {"receivers": ["otlp"], "exporters": ["file"]} for s in ("logs", "metrics", "traces")}},
        }
        (d / "cfg.yaml").write_text(yaml.safe_dump(cfg))
        os.chmod(d / "cfg.yaml", 0o644)
        self.http_port = free_port()
        self.cfg, self.dir, self.pki, self.token, self.net = d / "cfg.yaml", d, pki, token, net

    def start(self, image):
        docker("run", "-d", "--name", self.name, "--network", self.net, "--network-alias", f"standin-{self.kind}",
               "-p", f"127.0.0.1:{self.http_port}:{4318 if self.kind == 'http' else 4317}",
               "-e", f"EXPECTED_TOKEN={self.token}", "-v", f"{self.cfg}:/cfg.yaml:ro", "-v", f"{self.pki}:/pki:ro",
               "-v", f"{self.out}:/out", image, "--config=/cfg.yaml")

    def stop(self):
        docker("rm", "-f", self.name, check_rc=False)

    def offset(self):
        f = self.out / "received.json"
        return f.stat().st_size if f.exists() else 0

    def arrived(self, since=0):
        """{signal: set of service.name values} of what arrived after byte offset `since`."""
        got = {"logs": set(), "metrics": set(), "traces": set()}
        f = self.out / "received.json"
        if not f.exists():
            return got
        raw = f.read_bytes()[since:]
        data = raw[: raw.rfind(b"\n") + 1].decode()  # whole lines only: the exporter may be mid-write
        for line in data.splitlines():
            if not line.strip():
                continue
            doc = json.loads(line)
            for key, sig in (("resourceLogs", "logs"), ("resourceMetrics", "metrics"), ("resourceSpans", "traces")):
                for rec in doc.get(key, []):
                    for a in rec["resource"]["attributes"]:
                        if a["key"] == "service.name":
                            got[sig].add(a["value"]["stringValue"])
        return got


def http_probe(port, ca, token_header):
    """POST an empty OTLP/JSON request straight to the OTLP/HTTP stand-in over TLS; return the HTTP status."""
    ctx = ssl.create_default_context(cafile=str(ca))
    ctx.check_hostname = False  # the test dials 127.0.0.1; the certificate names the aliases (and 127.0.0.1)
    req = urllib.request.Request(f"https://127.0.0.1:{port}/v1/logs", data=b'{"resourceLogs":[]}',
                                 headers={"Content-Type": "application/json", **token_header})
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def mtls_probe(port, pki, with_cert):
    """Open TLS to the gRPC stand-in on 127.0.0.1:port, send the HTTP/2 preface and read one byte. True = the stand-in
    answered; False = it refused the connection (no client certificate)."""
    ctx = ssl.create_default_context(cafile=str(pki / "ca.crt"))
    ctx.check_hostname = False
    ctx.set_alpn_protocols(["h2"])
    if with_cert:
        ctx.load_cert_chain(str(pki / "client.crt"), str(pki / "client.key"))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, ctx.wrap_socket(raw) as t:
            t.settimeout(5)
            t.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
            return bool(t.recv(1))
    except (ssl.SSLError, OSError):
        return False


# ---------------------------------------------------------------------------------------------- senders
def send(net, signal, port, case, namespace, audit_shape=False, count=2, extra=(), attrs=None):
    """One telemetrygen call into the export collector. The case name rides in service.name. Returns
    (exit code, seconds)."""
    args = ["run", "--rm", "--network", net, TELEMETRYGEN, signal, "--otlp-endpoint", f"krateo-otel-export:{port}",
            "--otlp-insecure", "--service", case, "--rate", "100", "--timeout", "8s"]
    args += {"logs": ["--logs", str(count)], "metrics": ["--metrics", str(count)], "traces": ["--traces", str(count)]}[signal]
    if namespace is not None:
        args += ["--otlp-attributes", f'k8s.namespace.name="{namespace}"']
    for k, v in (attrs or {}).items():
        args += ["--otlp-attributes", f'{k}="{v}"']
    if audit_shape:
        args += ["--telemetry-attributes", 'event.name="audit"']
    args += list(extra)
    t = time.time()
    r = docker(*args, check_rc=False)
    send.last_output = (r.stdout + r.stderr).lower()
    return r.returncode, time.time() - t


def wait_for(fn, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(1)
    return fn()


# ---------------------------------------------------------------------------------------------- the test
def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    work = pathlib.Path(tempfile.mkdtemp(prefix="export-docker-"))
    os.chmod(work, 0o755)
    net = f"exp-{os.getpid()}"
    pki = work / "pki"
    pki.mkdir()
    os.chmod(pki, 0o755)
    make_pki(pki)
    raw_token = os.urandom(18).hex()
    token = "Bearer " + raw_token
    secrets = {
        "export-credentials": {"authorization": token.encode()},
        "export-ca": {"ca.crt": (pki / "ca.crt").read_bytes()},
        "export-mtls": {"tls.crt": (pki / "client.crt").read_bytes(), "tls.key": (pki / "client.key").read_bytes()},
    }
    wrong = {**secrets, "export-credentials": {"authorization": ("Bearer " + os.urandom(18).hex()).encode()}}

    _, dep = render(root, {"destinations": destinations()})
    image = dep["spec"]["template"]["spec"]["containers"][0]["image"]
    docker("network", "create", net)
    created = []
    try:
        http_in = StandIn(net, work, pki, raw_token, "http")
        grpc_in = StandIn(net, work, pki, raw_token, "grpc")
        for s in (http_in, grpc_in):
            s.start(image)
            created.append(s)
        time.sleep(3)

        print("== the stand-ins' own control: they refuse a missing and a wrong credential")
        check(http_probe(http_in.http_port, pki / "ca.crt", {}) == 401, "stand-in http: no Authorization header -> 401")
        check(http_probe(http_in.http_port, pki / "ca.crt", {"Authorization": "Bearer wrong"}) == 401,
              "stand-in http: wrong credential -> 401")
        check(http_probe(http_in.http_port, pki / "ca.crt", {"Authorization": token}) == 200,
              "stand-in http: the right credential -> 200 (control: the probe can succeed)")

        check(not mtls_probe(grpc_in.http_port, pki, with_cert=False), "stand-in grpc: a client without a certificate is refused")
        check(mtls_probe(grpc_in.http_port, pki, with_cert=True), "stand-in grpc: the same client with the client certificate is answered (control)")

        base = {"destinations": destinations(), "scope": {"namespaces": ["team-a"], "unscoped": True}}
        cases = [("in", "team-a"), ("out", "team-b"), ("none", None)]

        def sweep(export, label):
            """Send every signal and case into the export collector; return the sender results."""
            codes = {}
            for sig in ("logs", "metrics", "traces"):
                for case, ns in cases:
                    codes[(sig, case)] = send(net, sig, 4317, f"{label}-{sig}-{case}", ns)
            # Audit: the same record shape on the audit port (4319) and, as a control, on the logs port (4317).
            for case, ns in cases:
                codes[("audit", case)] = send(net, "logs", 4319, f"{label}-audit-{case}", ns, audit_shape=True)
                codes[("auditshape-on-4317", case)] = send(net, "logs", 4317, f"{label}-auditshape-{case}", ns, audit_shape=True)
            return codes

        print("== runs 1-3: unscoped true. Namespaces in scope: team-a")
        exp = Export(root, net, work, secrets, base, "run1")
        created.append(exp)
        m0 = exp.metrics()
        h0, g0 = http_in.offset(), grpc_in.offset()
        codes = sweep(exp, "r1")
        check(all(rc == 0 for rc, _ in codes.values()), f"every sender call was accepted (slowest {max(t for _, t in codes.values()):.1f} s)")
        want_http = {(s, "in") for s in ("logs", "metrics", "traces")} | {(s, "none") for s in ("logs", "metrics", "traces")}
        ok = wait_for(lambda: all(f"r1-{s}-{c}" in http_in.arrived(h0)[s] for s, c in want_http)
                      and "r1-audit-in" in grpc_in.arrived(g0)["logs"], 60)
        time.sleep(7)  # past the collector's batch window: whatever was going to arrive on top has arrived
        a_http, a_grpc = http_in.arrived(h0), grpc_in.arrived(g0)
        if not ok:
            diagnose(exp, http_in, grpc_in)
        check(ok, "positive controls arrived: in-scope logs, metrics and traces at primary (http, TLS, header), in-scope audit at second (grpc, mTLS, header)")
        for s in ("logs", "metrics", "traces"):
            check(f"r1-{s}-in" in a_http[s], f"primary got the in-scope {s}")
            check(f"r1-{s}-out" not in a_http[s], f"primary did NOT get the {s} of namespace team-b")
            check(f"r1-{s}-none" in a_http[s], f"primary got the {s} with no namespace (unscoped true)")
        check("r1-audit-in" in a_grpc["logs"], "second got the in-scope audit record")
        check("r1-audit-out" not in a_grpc["logs"], "second did NOT get the audit record of namespace team-b (the scope covers audit)")
        check("r1-audit-none" in a_grpc["logs"], "second got the audit record with no namespace (unscoped true)")
        check(not any(c.startswith("r1-audit-") for c in a_http["logs"]), "primary (no audit signal) got NO audit record")
        check(not any(c.startswith("r1-auditshape-") for c in a_grpc["logs"]),
              "second (audit only) got NOTHING that was sent to 4317, even with the audit record's shape: audit is the port, not the attribute")
        check("r1-auditshape-in" in a_http["logs"], "the audit-shaped record sent to 4317 went down the logs pipeline to primary (control)")
        m1 = exp.metrics()
        check(total(m1, "otelcol_exporter_send_failed_log_records") - total(m0, "otelcol_exporter_send_failed_log_records") == 0
              and total(m1, "otelcol_exporter_sent_log_records") > 0,
              "no failed export; the exporters' sent counters moved")
        exp.stop()
        if os.environ.get("EXPORT_TEST_ONLY_RUN1"):  # a debugging aid: stop after the first run
            return 1 if not all(results) else 0

        print("== run 2: unscoped false")
        exp = Export(root, net, work, secrets, {**base, "scope": {"namespaces": ["team-a"], "unscoped": False}}, "run2")
        created.append(exp)
        h0, g0 = http_in.offset(), grpc_in.offset()
        sweep(exp, "r2")
        wait_for(lambda: all(f"r2-{s}-in" in http_in.arrived(h0)[s] for s in ("logs", "metrics", "traces"))
                 and "r2-audit-in" in grpc_in.arrived(g0)["logs"], 60)
        time.sleep(7)
        a_http, a_grpc = http_in.arrived(h0), grpc_in.arrived(g0)
        check(all(f"r2-{s}-in" in a_http[s] for s in ("logs", "metrics", "traces")) and "r2-audit-in" in a_grpc["logs"],
              "positive controls arrived in the same run (in-scope logs, metrics, traces, audit)")
        for s in ("logs", "metrics", "traces"):
            check(f"r2-{s}-none" not in a_http[s], f"primary did NOT get the {s} with no namespace (unscoped false)")
            check(f"r2-{s}-out" not in a_http[s], f"primary did NOT get the {s} of namespace team-b")
        check("r2-audit-none" not in a_grpc["logs"] and "r2-audit-out" not in a_grpc["logs"],
              "second got neither the namespaceless nor the team-b audit record")
        exp.stop()

        print("== run 7: scope patterns and exclude rules (prefix pattern, carve-out by namespace, carve-out by a label attribute)")
        LABEL = "example.com/third-party"  # a label key with a dot and a slash
        pat = {**base, "scope": {"namespaces": ["platform-system", "team-a", "platform-.*"], "unscoped": True,
                                 "exclude": [{"attribute": "k8s.namespace.name", "matches": "platform-sandbox.*"}, {"attribute": LABEL}]}}
        exp = Export(root, net, work, secrets, pat, "run7")
        created.append(exp)
        h0, g0 = http_in.offset(), grpc_in.offset()
        # (case, namespace, extra resource attributes, expected to arrive)
        pcases = [("sys", "platform-system", {}, True), ("pfx", "platform-a", {}, True), ("pfx2", "platform-b-2", {}, True),
                  ("exact", "team-a", {}, True), ("sandbox", "platform-sandbox-1", {}, False),
                  ("other", "other-ns", {}, False), ("anchor-suffix", "team-ab", {}, False), ("anchor-prefix", "xteam-a", {}, False), ("anchor-extra", "team-a-extra", {}, False),
                  ("bare", "platform", {}, False),
                  ("labelled", "platform-a", {LABEL: "yes"}, False), ("labelled-none", None, {LABEL: "yes"}, False),
                  ("none", None, {}, True),
                  ("unverified", "platform-a", {"krateo.identity.unverified": "true"}, False),
                  ("unverified-false", "platform-a", {"krateo.identity.unverified": "false"}, False),
                  ("unverified-none", None, {"krateo.identity.unverified": "true"}, False)]
        for sig in ("logs", "metrics", "traces"):
            for case, ns, attrs, _ in pcases:
                send(net, sig, 4317, f"r7-{sig}-{case}", ns, attrs=attrs)
        for case, ns, attrs, _ in pcases:
            send(net, "logs", 4319, f"r7-audit-{case}", ns, audit_shape=True, attrs=attrs)
        wait_for(lambda: all(f"r7-{s}-sys" in http_in.arrived(h0)[s] for s in ("logs", "metrics", "traces")) and "r7-audit-sys" in grpc_in.arrived(g0)["logs"], 60)
        time.sleep(7)
        a_http, a_grpc = http_in.arrived(h0), grpc_in.arrived(g0)
        for sig, got in (("logs", a_http["logs"]), ("metrics", a_http["metrics"]), ("traces", a_http["traces"]), ("audit", a_grpc["logs"])):
            for case, ns, attrs, expect in pcases:
                present = f"r7-{sig}-{case}" in got
                what = f"{sig} of {ns or 'no namespace'}" + (f" with the label" if attrs else "")
                check(present == expect, f"{case}: {what} {'arrives' if expect else 'does NOT arrive'}")
        exp.stop()

        print("== run 7b: separateUnverifiedFilter counts exactly the marked records per kind")
        unv = {**base, "separateUnverifiedFilter": True, "scope": {"namespaces": ["team-a"], "unscoped": True}}
        exp = Export(root, net, work, secrets, unv, "run7b")
        created.append(exp)
        h0, g0 = http_in.offset(), grpc_in.offset()
        M = {"krateo.identity.unverified": "true"}
        for sig in ("logs", "metrics", "traces"):
            for i in range(3):
                send(net, sig, 4317, f"r7b-{sig}-marked{i}", "team-a", attrs=M)
            send(net, sig, 4317, f"r7b-{sig}-ok", "team-a")
            send(net, sig, 4317, f"r7b-{sig}-other", "team-z")
        for i in range(2):
            send(net, "logs", 4319, f"r7b-audit-marked{i}", "team-a", audit_shape=True, attrs=M)
        send(net, "logs", 4319, "r7b-audit-ok", "team-a", audit_shape=True)
        wait_for(lambda: all(f"r7b-{s}-ok" in http_in.arrived(h0)[s] for s in ("logs", "metrics", "traces")) and "r7b-audit-ok" in grpc_in.arrived(g0)["logs"], 60)
        time.sleep(7)
        m7 = exp.metrics()
        def filt(kind, which):
            return sum(v for k, v in m7.items() if k.startswith(f"otelcol_processor_filter_{kind}_filtered") and f'filter="{which}"' in k)
        a7 = http_in.arrived(h0)
        check(not any("marked" in n for s in ("logs", "metrics", "traces") for n in a7[s]), "no marked record arrived outside")
        # each send() writes the same number of records, so the exact count is a ratio: the one send of team-z is what filter/scope counts; the marked sends are 5 (logs: 3 + 2 audit), 3 and 3
        for kind, nsends, label in (("logs", 5, "log records (3 sends on the logs port + 2 on the audit port)"), ("datapoints", 3, "metric data points"), ("spans", 3, "spans")):
            u, sc = filt(kind, "filter/unverified"), filt(kind, "filter/scope")
            check(sc > 0 and u == nsends * sc, f"filter/unverified counted exactly the marked {label}: {u:.0f} = {nsends} x {sc:.0f} (the {sc:.0f} that filter/scope counted are the one send of team-z)")
        exp.stop()

        print("== run 3: a WRONG credential in the Secret (control for run 1)")
        exp = Export(root, net, work, wrong,
                     {**base, "delivery": {"queueSize": 1000, "numConsumers": 4, "retryInitialInterval": "1s",
                                           "retryMaxInterval": "2s", "retryMaxElapsedTime": "4s"}}, "run3")
        created.append(exp)
        h0, g0 = http_in.offset(), grpc_in.offset()
        for sig in ("logs", "metrics", "traces"):
            send(net, sig, 4317, f"r3-{sig}-in", "team-a")
        send(net, "logs", 4319, "r3-audit-in", "team-a", audit_shape=True)
        wait_for(lambda: total(exp.metrics(), "otelcol_exporter_send_failed_log_records") > 0
                 and total(exp.metrics(), "otelcol_exporter_send_failed_metric_points") > 0
                 and total(exp.metrics(), "otelcol_exporter_send_failed_spans") > 0, 60)
        m = exp.metrics()
        check(not any(http_in.arrived(h0)[s] for s in ("logs", "metrics", "traces")) and not any(grpc_in.arrived(g0)[s] for s in ("logs", "metrics", "traces")),
              "with the wrong credential nothing arrived at either stand-in (the credential is what lets data in)")
        check(all(total(m, f"otelcol_exporter_send_failed_{k}") > 0 for k in ("log_records", "metric_points", "spans")),
              "and the exporter counted failed sends for logs, metrics and traces: "
              + ", ".join(f"{k}={total(m, f'otelcol_exporter_send_failed_{k}'):.0f}" for k in ("log_records", "metric_points", "spans")))
        exp.stop()

        print("== run 4: a signal nobody lists is accepted and discarded (a pipeline of its own that ends in the nop exporter)")
        only_audit = {"destinations": [destinations()[1]], "scope": base["scope"]}
        exp = Export(root, net, work, secrets, only_audit, "run4")
        created.append(exp)
        for sig in ("logs", "metrics", "traces"):
            rc, _ = send(net, sig, 4317, f"r4-{sig}", "team-a")
            check(rc == 0 and "unimplemented" not in send.last_output and "connection refused" not in send.last_output,
                  f"{sig} sent to 4317 when the only destination lists audit: accepted, not refused (exit {rc})")
        rc, _ = send(net, "logs", 4319, "r4-audit", "team-a", audit_shape=True)
        check(rc == 0, "audit sent to 4319 is accepted when a destination lists audit (control)")
        exp.stop()
        logs_only = {"destinations": [{**destinations()[0], "signals": ["logs"]}], "scope": base["scope"]}
        h4 = http_in.offset()
        exp = Export(root, net, work, secrets, logs_only, "run4b")
        created.append(exp)
        for sig in ("metrics", "traces"):
            rc, _ = send(net, sig, 4317, f"r4b-{sig}", "team-a")
            check(rc == 0 and "unimplemented" not in send.last_output,
                  f"{sig} sent to 4317 when only logs are listed: accepted, the sender gets no Unimplemented (exit {rc})")
        rc, _ = send(net, "logs", 4317, "r4b-logs", "team-a")
        check(rc == 0, "logs sent to 4317 are accepted when a destination lists logs (control)")
        ok = wait_for(lambda: "r4b-logs" in http_in.arrived(h4)["logs"], 60)
        time.sleep(7)
        a4 = http_in.arrived(h4)
        check(ok, "the listed signal (logs) arrived at the destination (control)")
        check("r4b-metrics" not in a4["metrics"] and "r4b-traces" not in a4["traces"],
              "the unlisted signals (metrics, traces) did NOT arrive at the destination")
        exp.stop()
        print("== run 4c: the shape of the 28 December test: metrics and traces listed, logs not; logs carrying a planted word never arrive")
        mt_only = {"destinations": [{**destinations()[0], "signals": ["metrics", "traces"]}], "scope": base["scope"]}
        h4c = http_in.offset()
        exp = Export(root, net, work, secrets, mt_only, "run4c")
        created.append(exp)
        m4c0 = exp.metrics()
        rc, _ = send(net, "logs", 4317, "r4c-logs", "team-a", attrs={"planted.word": "PLANTEDWORDXYZ"}, count=5)
        check(rc == 0 and "unimplemented" not in send.last_output, f"logs sent to 4317 when logs are not listed: accepted, no failure for the sender (exit {rc})")
        for sig in ("metrics", "traces"):
            rc, _ = send(net, sig, 4317, f"r4c-{sig}", "team-a")
            check(rc == 0, f"{sig} are accepted (control)")
        ok = wait_for(lambda: "r4c-metrics" in http_in.arrived(h4c)["metrics"] and "r4c-traces" in http_in.arrived(h4c)["traces"], 60)
        time.sleep(7)
        a4c = http_in.arrived(h4c)
        raw4c = (http_in.out / "received.json").read_bytes()[h4c:] if (http_in.out / "received.json").exists() else b""
        check(ok, "metrics and traces arrived at the destination (positive control)")
        check("r4c-logs" not in a4c["logs"] and b"PLANTEDWORDXYZ" not in raw4c and b"r4c-logs" not in raw4c,
              "0 log records, and not the planted word, at the destination")
        m4c1 = exp.metrics()
        acc = total(m4c1, "otelcol_receiver_accepted_log_records") - total(m4c0, "otelcol_receiver_accepted_log_records")
        check(acc >= 5, f"the collector accepted the log records (otelcol_receiver_accepted_log_records +{acc:.0f}) and discarded them")
        check(total(m4c1, "otelcol_receiver_refused_log_records") == 0, "it refused no log record")
        check(total(m4c1, "otelcol_exporter_send_failed_log_records") == 0, "no failed log send is counted")
        check(not any(k.startswith("otelcol_exporter_sent_log_records") and 'exporter="otlp_http/' in k for k in m4c1),
              "no destination exporter ever carried a log record")
        exp.stop()
        no_audit = {"destinations": [destinations()[0]], "scope": base["scope"]}
        exp = Export(root, net, work, secrets, no_audit, "run5")
        created.append(exp)
        rc, _ = send(net, "logs", 4319, "r5-audit", "team-a", audit_shape=True)
        check(rc != 0 and "connection refused" in send.last_output,
              f"audit sent to 4319 when no destination lists audit is refused (connection refused: the receiver is not started), not dropped silently (exit {rc})")
        rc, _ = send(net, "logs", 4317, "r5-logs", "team-a")
        check(rc == 0, "logs sent to 4317 are accepted when a destination lists logs (control)")
        exp.stop()

        print("== run 6: both destinations dead, a small queue: the senders still see success")
        dead = {"destinations": destinations(dead=True), "scope": base["scope"],
                "delivery": {"queueSize": 2, "numConsumers": 1, "retryInitialInterval": "5s",
                             "retryMaxInterval": "30s", "retryMaxElapsedTime": "120s"}}
        exp = Export(root, net, work, secrets, dead, "run6")
        created.append(exp)
        duration = 30
        t = time.time()
        r = docker("run", "--rm", "--network", net, TELEMETRYGEN, "logs", "--otlp-endpoint", "krateo-otel-export:4317",
                   "--otlp-insecure", "--service", "r6-dead", "--rate", "50", "--duration", f"{duration}s", "--batch=false",
                   "--otlp-attributes", 'k8s.namespace.name="team-a"', check_rc=False)
        took = time.time() - t
        sent = r.stderr.count("logs generated") + r.stdout.count("logs generated")
        time.sleep(8)  # the batch window, then the exporter's own failure
        m = exp.metrics()
        enq = total(m, "otelcol_exporter_enqueue_failed_log_records")
        qsize = max(v for k, v in m.items() if k.split("{")[0] == "otelcol_exporter_queue_size")
        qcap = max(v for k, v in m.items() if k.split("{")[0] == "otelcol_exporter_queue_capacity")
        check(r.returncode == 0, f"{duration} s of sends to a collector whose destinations are dead: the sender saw no error (exit {r.returncode}, took {took:.0f} s)")
        check(enq > 0, f"the exporter's queue overflowed and DROPPED here, not upstream: otelcol_exporter_enqueue_failed_log_records={enq:.0f}")
        check(0 <= qsize <= qcap, f"the queue stayed bounded: otelcol_exporter_queue_size={qsize:.0f} of capacity {qcap:.0f} (the largest of the per-exporter, per-signal queues)")
        refused = total(m, "otelcol_receiver_refused_log_records")
        check(refused == 0, f"the receiver refused nothing (otelcol_receiver_refused_log_records={refused:.0f}): overflow never reaches the sender")
        exp.stop()

        print("== the collector's own metrics: the names docs/export.md names")
        for n in ("otelcol_exporter_sent_log_records", "otelcol_exporter_send_failed_log_records",
                  "otelcol_exporter_enqueue_failed_log_records", "otelcol_exporter_queue_size",
                  "otelcol_exporter_queue_capacity", "otelcol_receiver_accepted_log_records",
                  "otelcol_receiver_refused_log_records", "otelcol_processor_filter_logs_filtered"):
            check(n in SEEN_NAMES, f"scraped {n}")
        print("   exporter, receiver and filter series seen on :8888:", ", ".join(sorted(
            n for n in SEEN_NAMES if n.startswith(("otelcol_exporter", "otelcol_receiver", "otelcol_processor_filter")))))
    finally:
        for c in created:
            c.stop()
        docker("network", "rm", net, check_rc=False)
        shutil.rmtree(work, ignore_errors=True)
    print(f"{sum(results)} of {len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
