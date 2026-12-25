#!/usr/bin/env python3
"""otel-collector-deployment over TLS to ClickHouse, with the image the chart ships, counted.

That image (ghcr.io/krateo-platformops/otel-collector, exporter v0.118.0) reads TLS from the endpoint only and refuses a `tls` key at start, and
it has no otlp receiver, so the docker test that feeds the other collectors cannot feed it. It reads Kubernetes Events, so here the Events are the load.

In a kind cluster, beside a ClickHouse that offers 9440 (native, TLS) next to its plain port, with a certificate of a test CA:
  1. the chart installed with config.clickhouseTls on (the endpoint becomes :9440?secure=true, no tls key, SSL_CERT_FILE in the pod) is Ready;
  2. N Events are created; N different messages are in otel_logs, counted in the server;
  3. in system.query_log the inserts of the collector's driver (clickhouse-go) all came in encrypted (is_secure = 1) and none unencrypted;
  4. CONTROL: the same chart with another CA in the ConfigMap: N more Events and none of them arrives; the pod's log says the certificate is signed by
     an unknown authority (so the switch, and not a plain port left open, is what the rows depend on).
Not covered: the server's name check with a wrong name (the certificate carries the Service's name; clickhouse-go dials that name).

Run: python3 tests/collector-deployment-tls-kind.py [repo-root] [--keep]     Needs docker, kind, kubectl, helm, openssl. Exit 0 = passed.
"""
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid

import chart_schema
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

DEPL_CHART, DEPL = "charts/otel-collector-deployment", "depl"
NS, CLUSTER = "krateo-system", "dtls-" + uuid.uuid4().hex[:6]
HOST = "krateo-clickstack-clickhouse-clickhouse-headless"
N = 30
FAILS = []
WORK = pathlib.Path(tempfile.mkdtemp(prefix="depl-tls-kind-"))
KC = str(WORK / "kubeconfig")
DEPL_CRD = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: compositiondefinitions.core.krateo.io}
spec:
  group: core.krateo.io
  names: {kind: CompositionDefinition, listKind: CompositionDefinitionList, plural: compositiondefinitions, singular: compositiondefinition}
  scope: Namespaced
  versions:
    - name: v1alpha1
      served: true
      storage: true
      schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
"""


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def sh(*a, check=True, input=None, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def helm(*a, **kw):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, *a, **kw)


def ch(q):
    return kc("exec", "deploy/ch", "--", "sh", "-c", 'clickhouse-client -u otel_writer --password="$CLICKHOUSE_PASSWORD" -q "$1"', "x", q).strip()


def shipped_server_image(root):
    import yaml
    v = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())
    c = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    return f"{c.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{c['tag']}"  # values.yaml holds the tag; the repository is the operator's default


def pki():
    d = WORK / "pki"
    d.mkdir()
    ssl = lambda *a: sh("openssl", *a)
    for name in ("ca", "wrong"):
        ssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(d / f"{name}.key"), "-out", str(d / f"{name}.crt"),
            "-days", "2", "-subj", f"/CN=test-{name}-ca")
    ssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(d / "server.key"), "-out", str(d / "server.csr"), "-subj", "/CN=clickhouse")
    (d / "san.cnf").write_text(f"subjectAltName=DNS:{HOST},DNS:{HOST}.{NS},DNS:{HOST}.{NS}.svc,DNS:localhost\nextendedKeyUsage=serverAuth\n")
    ssl("x509", "-req", "-in", str(d / "server.csr"), "-CA", str(d / "ca.crt"), "-CAkey", str(d / "ca.key"), "-CAcreateserial", "-out", str(d / "server.crt"), "-days", "2",
        "-extfile", str(d / "san.cnf"))
    return d


def manifests(pw):
    tls_xml = ("<clickhouse><tcp_port_secure>9440</tcp_port_secure><https_port>8443</https_port>"
               "<openSSL><server><certificateFile>/pki/tls.crt</certificateFile><privateKeyFile>/pki/tls.key</privateKeyFile><verificationMode>none</verificationMode>"
               "<loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions></server></openSSL></clickhouse>")
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
---
apiVersion: v1
kind: ConfigMap
metadata: {{name: ch-tls-config}}
data: {{"tls.xml": '{tls_xml}'}}
---
apiVersion: v1
kind: Service
metadata: {{name: {HOST}}}
spec: {{selector: {{app: ch}}, ports: [{{name: native, port: 9000}}, {{name: secure, port: 9440}}]}}
---
apiVersion: v1
kind: Service
metadata: {{name: otel-collector-tailsampling-opentelemetry-collector}}
spec: {{clusterIP: None, selector: {{app: ch}}, ports: [{{port: 4317}}]}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {{name: ch}}
spec:
  selector: {{matchLabels: {{app: ch}}}}
  template:
    metadata: {{labels: {{app: ch}}}}
    spec:
      securityContext: {{fsGroup: 101}}
      containers:
        - name: ch
          image: {{CH_IMAGE}}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: otel_writer}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: otel-clickhouse-credentials, key: password}}}}}}
          volumeMounts:
            - {{name: pki, mountPath: /pki, readOnly: true}}
            - {{name: cfg, mountPath: /etc/clickhouse-server/config.d/tls.xml, subPath: tls.xml, readOnly: true}}
          readinessProbe: {{tcpSocket: {{port: 9440}}, periodSeconds: 2}}
      volumes:
        - {{name: pki, secret: {{secretName: ch-tls, defaultMode: 0440}}}}
        - {{name: cfg, configMap: {{name: ch-tls-config}}}}
"""


def collector_values(ca_cm):
    return json.dumps({"opentelemetry-collector": {
        "config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": ca_cm}}},
        # the chart's own default lists carry the login, SSL_CERT_FILE and the CA mount; a list set here would REPLACE them. Only the volume's ConfigMap name differs from the default.
        "extraVolumes": [{"name": "clickhouse-ca", "configMap": {"name": ca_cm}}]}})


def events(tag, n):
    for i in range(n):
        kc("create", "-f", "-", input=json.dumps({
            "apiVersion": "v1", "kind": "Event", "metadata": {"name": f"{tag}-{i}", "namespace": NS},
            "involvedObject": {"kind": "Pod", "name": f"{tag}-{i}", "namespace": NS}, "reason": "CountedTls", "type": "Warning",
            "message": f"counted-{tag}-{i}"}))


def counted(tag):
    try:
        return int(ch(f"SELECT uniqExact(JSONExtractString(Body, 'object', 'message')) FROM default.otel_logs WHERE position(Body, 'counted-{tag}-') > 0"))
    except SystemExit:
        return 0


def main():
    root = pathlib.Path([a for a in sys.argv[1:] if not a.startswith("--")][0] if [a for a in sys.argv[1:] if not a.startswith("--")] else ".").resolve()
    require_vendored(str(root / DEPL_CHART))
    global CH_IMAGE
    CH_IMAGE = os.environ.get("CLICKHOUSE_IMAGE") or shipped_server_image(root)
    dimg = re.search(r'image:\s*"?([^"\s]+)"?', sh("helm", "template", DEPL, str(root / DEPL_CHART), "-n", NS)).group(1)
    for i in (CH_IMAGE, dimg):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    print(f"collector image {dimg}; ClickHouse {CH_IMAGE}", flush=True)
    d = pki()
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s", *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        for n, i in enumerate((CH_IMAGE, dimg)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        kc("create", "secret", "generic", "ch-tls", f"--from-file=tls.crt={d / 'server.crt'}", f"--from-file=tls.key={d / 'server.key'}", f"--from-file=ca.crt={d / 'ca.crt'}")
        kc("create", "configmap", "internal-ca", f"--from-file=ca.crt={d / 'ca.crt'}")
        kc("create", "configmap", "wrong-ca", f"--from-file=ca.crt={d / 'wrong.crt'}")
        pw = secrets.token_hex(12)
        kc("apply", "-f", "-", input=manifests(pw).replace("{CH_IMAGE}", CH_IMAGE))
        try:
            kc("rollout", "status", "deploy/ch", "--timeout=180s")
        except SystemExit:
            print(kc("logs", "deploy/ch", "--tail=60", check=False))
            print(kc("exec", "deploy/ch", "--", "sh", "-c", "tail -n 20 /var/log/clickhouse-server/clickhouse-server.err.log; ls -ln /pki", check=False))
            raise
        rc_, log_ = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "-i", "deploy/ch", "--"], root, "otel_writer")
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:]})")
        kc("apply", "-f", "-", input=DEPL_CRD)

        # 1. the chart's own switch, right CA
        helm("install", DEPL, str(root / DEPL_CHART), "-f", "-", input=collector_values("internal-ca"))
        dname = kc("get", "deploy", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "name").strip()
        try:
            kc("rollout", "status", dname, "--timeout=240s")
            ready = True
        except SystemExit as e:
            ready = False
            print(str(e)[-600:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=60", check=False))
        check(ready, f"{DEPL}: the collector ({dimg}) with config.clickhouseTls on is Ready")
        import yaml
        cms = json.loads(kc("get", "configmap", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "json"))["items"]
        relay = yaml.safe_load(next(c["data"]["relay"] for c in cms if "relay" in (c.get("data") or {})))
        exps = [e for n, e in relay["exporters"].items() if n.startswith("clickhouse")]
        check(exps and all(":9440?" in e["endpoint"] and "secure=true" in e["endpoint"] and "tls" not in e for e in exps),
              "its rendered config has the 9440 endpoint with secure=true and no tls key on every ClickHouse exporter")
        time.sleep(15)
        events("right", N)
        got = 0
        for _ in range(60):
            got = counted("right")
            if got >= N:
                break
            time.sleep(3)
        check(got == N, f"{N} Events created over the encrypted port: {got} different messages are in otel_logs")
        ch("SYSTEM FLUSH LOGS")
        enc = int(ch("SELECT count() FROM system.query_log WHERE type = 'QueryFinish' AND user = 'otel_writer' AND client_name LIKE 'clickhouse-go%' AND is_secure = 1 AND query_kind = 'Insert'") or 0)
        plain = int(ch("SELECT count() FROM system.query_log WHERE type = 'QueryFinish' AND user = 'otel_writer' AND client_name LIKE 'clickhouse-go%' AND is_secure = 0 AND query_kind = 'Insert'") or 0)
        check(enc >= 1 and plain == 0, f"the collector's inserts: {enc} encrypted, {plain} unencrypted (want some and none)")

        # 4. control: another CA
        helm("upgrade", DEPL, str(root / DEPL_CHART), "-f", "-", input=collector_values("wrong-ca"))
        kc("rollout", "status", dname, "--timeout=240s")
        time.sleep(15)
        events("wrong", N)
        time.sleep(90)
        none = counted("wrong")
        logs = kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=300", check=False)
        check(none == 0, f"CONTROL (another CA): none of {N} further Events arrives ({none})")
        check("unknown authority" in logs or "x509" in logs, "CONTROL: the collector's log names the certificate that no CA vouches for")
    finally:
        print(f"{len(FAILS)} failure(s)")
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
