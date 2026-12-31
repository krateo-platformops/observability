#!/usr/bin/env python3
"""Child mode runs where the baseline Pod Security Standard is enforced; the daemonset does not (0.1.39).

A vcluster child's syncer enforces `policies.podSecurityStandard: baseline`, which refuses hostPath
volumes and hostPorts. `helm template` can show the child render has none (tests/collector-child-render.py);
only an API server shows the pod is admitted, becomes Ready and does its job there.

In a kind cluster, in a namespace labelled pod-security.kubernetes.io/enforce=baseline, beside a real
ClickHouse (the version the chart family pins):
  1. the chart installed with tests/fixtures/collector-child-values.yaml (mode deployment) becomes
     Ready, and the live pod has no hostPath volume and no hostPort;
  2. the <release>-local Service has an endpoint (its selector matches the Deployment's pod), which is
     what the apps' OTLP exporters dial;
  3. ClickHouse has table krateo_audit, which only this chart's clickhouse/audit exporter creates:
     the audit card of a child needs it;
  4. no pod of the Deployment was refused.
  6. (otel-collector-deployment 0.3.33) the Krateo build's own collector, the one image the docker login test cannot feed (it has only the
     receivers k8sobjects and k8s_cluster), installed beside it with the same generated Secret: it writes rows read by the k8s_cluster receiver
     into otel_metrics_gauge, and after the Secret's password is changed (a password ClickHouse does not hold) its pod rolls by the fingerprint and
     the new pod's log holds ClickHouse's refusal of its login. An Event quoting a URL with userinfo and token= arrives masked and its secret is in
     no row (0.3.33). The wrong-password control of the login test, here on a real cluster.
  5. (0.1.57) the pod template carries checksum/clickhouse-credentials, the fingerprint of the Secret's password: a second
     reconcile with the same Secret changes nothing, a changed password changes it and rolls the Deployment.
CONTROL, so a pass is not a namespace that enforces nothing: the chart installed with its defaults
(the daemonset) in the same namespace creates no pod, and the DaemonSet's events carry the API
server's refusal, naming the baseline standard and hostPath.

  7. (0.1.73) a pod of another namespace sends a record that names other pods: the row carries the names of the pod that sent it.
Not covered: vcluster itself (its syncer, DNS, fake nodes). Run once on a real child after the pin.

Run: python3 tests/collector-child-pss-kind.py [repo-root] [--keep]
Needs docker, kind, kubectl, helm. Uses its own kubeconfig; never the caller's. Exit 0 = passed.
"""
import base64
import hashlib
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
from vendored import require as require_vendored
import chart_schema
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-daemonset"
CHILD_VALUES = "tests/fixtures/collector-child-values.yaml"
DEPL_CHART, DEPL = "charts/otel-collector-deployment", "depl"
# A stand-in CRD: the deployment collector's k8sobjects/definitions receiver pulls compositiondefinitions, which a kind cluster has not.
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
# Rows only the k8s_cluster receiver writes (the child collector has no such receiver), so a row counted is the deployment collector's.
K8S_CLUSTER_ROWS = "SELECT count() FROM default.otel_metrics_gauge WHERE ScopeName LIKE '%k8sclusterreceiver%'"
NS, REL, CTRL, CLUSTER = "krateo-system", "child", "control", "child-" + uuid.uuid4().hex[:6]
CH = os.environ.get("CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.3.7")
IMG = "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0"
FAILS = []
WORK = pathlib.Path(tempfile.mkdtemp(prefix="child-pss-kind-"))
KC = str(WORK / "kubeconfig")
# The enforcement the control must show. A refusal that names something else is not the proof.
REFUSAL = re.compile(r'violates PodSecurity "baseline:[^"]*".*hostPath', re.S)


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def sh(*a, check=True, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def helm(*a, **kw):
    return sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, *a, **kw)


def manifests(pw):
    # A ClickHouse the chart's exporters can reach by the name they are configured with, and a
    # stand-in for the tail sampler's headless Service, which the traces exporter resolves at start.
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
---
apiVersion: v1
kind: Service
metadata: {{name: krateo-clickstack-clickhouse-clickhouse-headless}}
spec: {{selector: {{app: ch}}, ports: [{{port: 9000}}]}}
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
      containers:
        - name: ch
          image: {CH}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: otel_writer}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: otel-clickhouse-credentials, key: password}}}}}}
          readinessProbe: {{tcpSocket: {{port: 9000}}, periodSeconds: 2}}
"""


def ch(q):
    return kc("exec", "deploy/ch", "--", "sh", "-c", 'clickhouse-client -u otel_writer --password="$CLICKHOUSE_PASSWORD" -q "$1"', "x", q).strip()


def k8s_rows():
    """Rows of the k8s_cluster receiver; 0 while the table does not exist yet (the exporter makes it at its start)."""
    try:
        return int(ch(K8S_CLUSTER_ROWS))
    except SystemExit:
        return 0


def collector_pods():
    items = json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/instance={REL}", "-o", "json"))["items"]
    return [p for p in items if p["metadata"]["labels"].get("component") == "standalone-collector"]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    require_vendored(str(root / CHART))
    # Both of the chart's own pull-ables, then only one platform each into kind: `kind load
    # docker-image` imports every platform an index names, and fails on those never pulled.
    dimg = re.search(r'image:\s*"?([^"\s]+)"?', sh("helm", "template", DEPL, str(root / DEPL_CHART), "-n", NS)).group(1)
    for i in (IMG, CH, dimg):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            sh("docker", "pull", "-q", i)
    try:
        node = os.environ.get("KIND_NODE_IMAGE")
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s", *(["--image", node] if node else []))
        for n, i in enumerate((IMG, CH, dimg)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        # The standard a vcluster child enforces. latest, as a child's syncer asks for the current one.
        kc("label", "ns", NS, "pod-security.kubernetes.io/enforce=baseline", "pod-security.kubernetes.io/enforce-version=latest",
           ns="default")
        labels = kc("get", "ns", NS, "-o", "jsonpath={.metadata.labels}", ns="default")
        check("pod-security.kubernetes.io/enforce" in labels and "baseline" in labels, f"namespace {NS} enforces baseline ({labels})")
        # The ClickHouse must itself be admitted: it is not under test, and a refusal here would read as the chart's.
        pw = secrets.token_hex(12)
        kc("apply", "-f", "-", input=manifests(pw))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        # The collectors create no table (0.1.64): the chart's own schema Job makes them, as it does on a platform. otel_writer is this server's one user.
        rc_, log_ = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:]})")

        # 1-4. The child.
        helm("install", REL, str(root / CHART), "-f", str(root / CHILD_VALUES))
        try:
            kc("rollout", "status", f"deploy/{REL}-opentelemetry-collector", "--timeout=240s")
            ready = True
        except SystemExit as e:
            ready = False
            print(str(e)[-800:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={REL}", "--tail=60", check=False))
            print(kc("get", "events", "--sort-by=.lastTimestamp", check=False)[-3000:])
        pods = collector_pods()
        check(ready and len(pods) == 1 and all(c["ready"] for c in pods[0]["status"]["containerStatuses"]),
              f"child mode under baseline: the collector pod is admitted and Ready ({len(pods)} pod)")
        if pods:
            spec = pods[0]["spec"]
            check(not any("hostPath" in v for v in spec.get("volumes") or [])
                  and not any(p.get("hostPort") for c in spec["containers"] for p in c.get("ports") or [])
                  and not spec.get("hostNetwork"), "the live pod spec has no hostPath, hostPort or hostNetwork")
        events = kc("get", "events", "--field-selector", "reason=FailedCreate", "-o", "json")
        refused = [e["message"] for e in json.loads(events)["items"] if REL in e["involvedObject"]["name"]]
        check(not refused, f"no pod of the child was refused ({refused[:1]})")
        eps = json.loads(kc("get", "endpoints", f"{REL}-local", "-o", "json"))
        addrs = [a for s in eps.get("subsets") or [] for a in s.get("addresses") or []]
        check(len(addrs) >= 1, f"the {REL}-local Service has {len(addrs)} endpoint(s): the apps' OTLP exporters have a target")
        tables = ch("SHOW TABLES FROM default").split()
        check("krateo_audit" in tables, f"the clickhouse/audit exporter created krateo_audit in the child's ClickHouse ({sorted(tables)})")

        # 7. (0.1.73) Who sent a row is read from the connection: a pod of another namespace sends one record through the -local Service and names
        # this namespace, another pod and another pod's address in its resource. The row carries the pod's own names, and no mark.
        claimed = {"service.name": "made-up-app", "k8s.namespace.name": NS, "k8s.pod.name": "made-up-pod", "k8s.pod.ip": addrs[0]["ip"] if addrs else "10.0.0.1",
                   "telemetry.source": "made-up-source"}
        # Several tries, one row each: a pod's very first record can arrive before the collector has seen the pod.
        rec_ = json.dumps({"resourceLogs": [{"resource": {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in claimed.items()]},
                                             "scopeLogs": [{"logRecords": [{"timeUnixNano": "TIME", "body": {"stringValue": "pushed TRY"}}]}]}]})
        # The ClickHouse image is in the cluster already; bash speaks HTTP by itself.
        send = ("sleep 20; for n in 1 2 3 4 5 6; do sed -e \"s/TRY/$n/\" -e \"s/TIME/$(date +%s)000000000/\" /cfg/record.json > /tmp/r.json; "
                f"exec 3<>/dev/tcp/{REL}-local.{NS}.svc/4318; printf 'POST /v1/logs HTTP/1.1\\r\\nHost: c\\r\\nContent-Type: application/json\\r\\nConnection: close\\r\\nContent-Length: %s\\r\\n\\r\\n' "
                "$(wc -c < /tmp/r.json) >&3; cat /tmp/r.json >&3; head -1 <&3; exec 3>&-; sleep 5; done; sleep 600")
        kc("create", "ns", "sender-ns", ns="default")
        kc("apply", "-f", "-", ns="sender-ns", input=json.dumps({"apiVersion": "v1", "kind": "List", "items": [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "record"}, "data": {"record.json": rec_}},
            {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "sender"}, "spec": {
                "containers": [{"name": "s", "image": CH, "imagePullPolicy": "IfNotPresent", "command": ["bash", "-c", send], "volumeMounts": [{"name": "c", "mountPath": "/cfg"}]}],
                "volumes": [{"name": "c", "configMap": {"name": "record"}}]}}]}))
        q = ("SELECT Body, ResourceAttributes['k8s.namespace.name'] AS ns, ResourceAttributes['k8s.pod.name'] AS pod, ResourceAttributes['k8s.pod.ip'] AS ip, "
             "ResourceAttributes['telemetry.source'] AS src, ResourceAttributes['krateo.identity.unverified'] AS mark, ScopeName AS scope "
             "FROM default.otel_logs WHERE startsWith(Body, 'pushed ') ORDER BY Body FORMAT JSONEachRow")
        got = []
        for _ in range(40):
            got = [json.loads(x) for x in ch(q).splitlines() if x]
            if len(got) >= 6:
                break
            time.sleep(3)
        if len(got) < 6:
            print(kc("logs", "sender", ns="sender-ns", check=False)[-1500:])
        want = {"ns": "sender-ns", "pod": "sender", "ip": "", "src": "", "mark": "", "scope": "otlp"}
        check(len(got) == 6 and {k: v for k, v in got[-1].items() if k != "Body"} == want, f"a pushed row carries the names of the pod that sent it ({len(got)} rows, the last {got[-1:]})")
        check(all(g["mark"] == "true" or g["ns"] == "sender-ns" for g in got), "a row whose sender is not known yet carries the mark krateo.identity.unverified")

        # Control: the daemonset, in the same namespace.
        helm("install", CTRL, str(root / CHART))
        msg, ds_ready = "", None
        for _ in range(60):
            ev = json.loads(kc("get", "events", "--field-selector", "reason=FailedCreate", "-o", "json"))["items"]
            msg = next((e["message"] for e in ev if CTRL in e["involvedObject"]["name"] and REFUSAL.search(e["message"])), "")
            if msg:
                break
            time.sleep(2)
        ds = json.loads(kc("get", "ds", "-l", f"app.kubernetes.io/instance={CTRL}", "-o", "json"))["items"]
        ds_ready = sum(d["status"].get("numberReady", 0) + d["status"].get("currentNumberScheduled", 0) for d in ds)
        check(len(ds) == 1 and ds_ready == 0, f"CONTROL: the daemonset has no pod under baseline ({len(ds)} DaemonSet, {ds_ready} scheduled or ready)")
        check(bool(msg), f"CONTROL: the API server refuses it, naming the baseline standard and hostPath ({msg[:200] or 'no such event'})")

        # 6. The deployment collector, with its own image, the same generated Secret and the real ClickHouse.
        kc("apply", "-f", "-", input=DEPL_CRD)
        before_rows = k8s_rows()
        helm("install", DEPL, str(root / DEPL_CHART))
        dname = kc("get", "deploy", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "name").strip()
        try:
            kc("rollout", "status", dname, "--timeout=240s")
            dready = True
        except SystemExit as e:
            dready = False
            print(str(e)[-800:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=80", check=False))
        check(dready, f"{DEPL}: the deployment collector ({dimg}) is Ready under baseline")
        rows = before_rows
        for _ in range(60):
            rows = k8s_rows()
            if rows > before_rows:
                break
            time.sleep(3)
        check(rows > before_rows, f"{DEPL}: its k8s_cluster receiver's rows are in otel_metrics_gauge with the generated login ({before_rows} -> {rows})")
        time.sleep(40)
        more = k8s_rows()
        check(more > rows, f"{DEPL}: and they keep coming ({rows} -> {more})")
        dlogs = kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=400", check=False)
        check("Authentication failed" not in dlogs and "code: 516" not in dlogs, f"{DEPL}: no authentication failure in its log with the right password")

        # The fingerprint reads the Secret AND the key the CH_PASSWORD entry names: a Secret whose password sits under another key name is fingerprinted too (a server-side
        # dry run renders with `lookup` against this cluster and creates nothing). CONTROL: the same Secret read under a key it lacks stays "unset".
        rn_pw = secrets.token_hex(12)
        kc("create", "secret", "generic", "renamed-ch-credentials", "--from-literal=user=otel_writer", f"--from-literal=pw={rn_pw}")
        rn_uid = kc("get", "secret", "renamed-ch-credentials", "-o", "jsonpath={.metadata.uid}").strip()

        def renamed_annotation(key):
            vals = WORK / f"renamed-{key}.yaml"
            vals.write_text(json.dumps({"opentelemetry-collector": {"extraEnvs": [
                {"name": "CH_USERNAME", "valueFrom": {"secretKeyRef": {"name": "renamed-ch-credentials", "key": "user"}}},
                {"name": "CH_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "renamed-ch-credentials", "key": key}}}]}}))
            out = helm("install", "rn-" + key, str(root / DEPL_CHART), "-f", str(vals), "--dry-run=server")
            m = re.findall(r"checksum/clickhouse-credentials:\s*['\"]?([0-9a-f]+|unset)['\"]?", out)
            return m[0] if m else None
        want_rn = hashlib.sha256(f"otel-credentials:{rn_uid}:{base64.b64encode(rn_pw.encode()).decode()}".encode()).hexdigest()[:16]
        got_rn, got_missing = renamed_annotation("pw"), renamed_annotation("password")
        check(got_rn == want_rn, f"{DEPL}: with the password under another key name the fingerprint is that key's value, not unset ({got_rn}; want {want_rn})")
        check(got_missing == "unset", f"CONTROL: a key the Secret lacks leaves the fingerprint unset ({got_missing})")

        # The masking (0.3.33) on the real image: an Event whose message quotes a URL with userinfo and a credential-named query parameter, as a failed pull or a
        # webhook call does, with a word in front of the URL and one behind it. The k8sobjects receiver watches events. FIRST the stored body is printed (after the
        # generated secret is shown to be absent from it), so an assertion on its exact form is written against what is really stored.
        mark, leak = "mask-" + secrets.token_hex(4), "pw" + secrets.token_hex(8)
        kc("create", "-f", "-", input=json.dumps({
            "apiVersion": "v1", "kind": "Event", "metadata": {"name": mark, "namespace": NS},
            "involvedObject": {"kind": "Pod", "name": mark, "namespace": NS}, "reason": "MaskTest", "type": "Warning",
            "message": f"before-{mark} Get \"https://user:{leak}@masked.example/path?token={leak}&a=1\": dial tcp: lookup masked.example: no such host after-{mark}"}))
        seen = 0
        for _ in range(40):
            try:
                seen = int(ch(f"SELECT count() FROM default.otel_logs WHERE position(Body, '{mark}') > 0"))
            except SystemExit:
                seen = 0
            if seen:
                break
            time.sleep(3)
        leaked = int(ch(f"SELECT count() FROM default.otel_logs WHERE position(Body, '{leak}') > 0 OR position(toString(LogAttributes), '{leak}') > 0 "
                        f"OR position(toString(ResourceAttributes), '{leak}') > 0"))
        check(seen >= 1 and leaked == 0, f"{DEPL}: the generated secret is in no otel_logs row ({seen} row(s) carry the Event, {leaked} carry the secret)")
        # The stored body is the Event as JSON (read as raw bytes here: no escaping to undo). The collector's JSON writes `&` as \u0026 and a quote inside the
        # message as \", and leaves `<` and `>` alone; what is asserted is the WHOLE message, so the text before and after the URL, the host and the path are
        # shown complete, and exactly the userinfo and the token's value are replaced (two <REDACTED>, none elsewhere in the row).
        body = ch(f"SELECT Body FROM default.otel_logs WHERE position(Body, '{mark}') > 0 LIMIT 1 FORMAT RawBLOB") if seen and not leaked else ""
        msg = json.loads(body)["object"]["message"] if body.startswith("{") else ""
        exact = f'before-{mark} Get "https://<REDACTED>@masked.example/path?token=<REDACTED>&a=1": dial tcp: lookup masked.example: no such host after-{mark}'
        check(msg == exact and body.count("<REDACTED>") == 2 and '\\u0026a=1' in body,
              f"{DEPL}: the Event's message is stored whole, with only the userinfo and the token's value replaced (got {msg[:200]!r})")

        # 0.1.57: the pod template carries a fingerprint of the Secret behind the login, so a changed password rolls the pods. Last, because
        # the new password is one ClickHouse does not hold and the pod will not be well after it.
        dep = f"deploy/{REL}-opentelemetry-collector"

        def fingerprint():
            d = json.loads(kc("get", dep, "-o", "json"))
            return d["spec"]["template"]["metadata"]["annotations"].get("checksum/clickhouse-credentials"), d["metadata"]["generation"]

        uid = kc("get", "secret", "otel-clickhouse-credentials", "-o", "jsonpath={.metadata.uid}").strip()

        def expect(password):
            b64 = base64.b64encode(password.encode()).decode()
            return hashlib.sha256(f"otel-credentials:{uid}:{b64}".encode()).hexdigest()[:16]
        fp0, gen0 = fingerprint()
        check(fp0 == expect(pw), f"the child's pod template carries the fingerprint of the Secret's password ({fp0}; want {expect(pw)})")
        check(fp0 != "unset" and pw not in fp0 and hashlib.sha256(f"otel-credentials:{base64.b64encode(pw.encode()).decode()}".encode()).hexdigest()[:16] != fp0,
              "the fingerprint is not the placeholder, does not carry the password, and is NOT the bare hash of it (the uid is mixed in)")
        helm("upgrade", REL, str(root / CHART), "-f", str(root / CHILD_VALUES))
        fp1, gen1 = fingerprint()
        check(fp1 == fp0 and gen1 == gen0, f"a second reconcile with the same Secret changes nothing (fingerprint {fp1}, generation {gen0} -> {gen1})")
        pw2 = secrets.token_hex(12)
        kc("patch", "secret", "otel-clickhouse-credentials", "-p", json.dumps({"stringData": {"password": pw2}}))
        helm("upgrade", REL, str(root / CHART), "-f", str(root / CHILD_VALUES))
        fp2, gen2 = fingerprint()
        check(fp2 == expect(pw2) and fp2 != fp0 and gen2 > gen1, f"a changed password changes the fingerprint and rolls the Deployment ({fp0} -> {fp2}, generation {gen1} -> {gen2})")
        helm("upgrade", REL, str(root / CHART), "-f", str(root / CHILD_VALUES))
        # The deployment collector under the same wrong password: its fingerprint moves, its pod rolls, ClickHouse refuses its login (516)
        # and no row is written any more.
        dfp = lambda: json.loads(kc("get", dname, "-o", "json"))["spec"]["template"]["metadata"]["annotations"].get("checksum/clickhouse-credentials")
        dfp0 = dfp()
        helm("upgrade", DEPL, str(root / DEPL_CHART))
        dfp1 = dfp()
        check(dfp1 == expect(pw2) and dfp0 == expect(pw), f"{DEPL}: its fingerprint follows the Secret ({dfp0} -> {dfp1})")
        # The new pod is the one created last. With the wrong password it may crash at start (its exporters create their tables there), and the old
        # pod stays until a new one is Ready, so the proof is the NEW pod's own log, current or previous container, not the row count.
        refused_login, newest = "", ""
        for _ in range(60):
            pods = sorted(json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "json"))["items"],
                          key=lambda p: p["metadata"]["creationTimestamp"])
            newest = pods[-1]["metadata"]["name"] if pods else ""
            if newest:
                refused_login = kc("logs", newest, check=False) + kc("logs", newest, "--previous", check=False)
            if "Authentication failed" in refused_login or "code: 516" in refused_login:
                break
            time.sleep(4)
        check(len(pods) >= 1 and dfp() == dfp1 and newest != "" and ("Authentication failed" in refused_login or "code: 516" in refused_login),
              f"{DEPL}: the pod the new fingerprint rolled ({newest}) is refused by ClickHouse with the wrong password (authentication failure in its log)")
        fp3, gen3 = fingerprint()
        check(fp3 == fp2 and gen3 == gen2, f"and a reconcile after that changes nothing again ({fp3}, generation {gen3})")
    finally:
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
            for f in WORK.iterdir():
                f.unlink()
            WORK.rmdir()
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
