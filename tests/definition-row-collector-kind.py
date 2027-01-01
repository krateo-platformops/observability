#!/usr/bin/env python3
"""A CompositionDefinition row through the collector the chart ships, then the alert's where over it.

sre-krateo-definition-waiting-for-controller reads status.scaleToZero.waitingSince from the row that otel-collector-deployment writes for each
CompositionDefinition. That row is trimmed by transform/definitions, and a trim that drops the key makes the alert silent and healthy-looking
(0.1.128 found exactly that). Only the whole way shows it: a real object, the build's own collector (ghcr.io/krateo-platformops/otel-collector, it has
the k8sobjects receiver and no otlp one), the rows in ClickHouse, the alert's where over them.

In a kind cluster, beside a ClickHouse made like the chart's own (the schema Job's script makes the tables), with the CRD of CompositionDefinition
(any fields kept). Two definitions are made BEFORE the collector starts:
  - "waits": status.scaleToZero {waitingSince 15 minutes old, and another key core-provider might add later}
  - "plain": no scaleToZero block (every definition of a cluster that does not use scale to zero)
Expected:
  1. the chart installed with its defaults is Ready, and its pull writes a row of each definition (telemetry.source k8s-objects);
  2. the row of "waits" has status.scaleToZero.waitingSince and no other key under scaleToZero; "plain" has no scaleToZero key and still carries its
     conditions and observedGeneration;
  3. AFTER THE FIRST PULL the collector's log has no warn or error line naming transform/definitions or a failed statement (the guard for a missing
     block is what this shows: without the `where`, every pull logs one for "plain");
  4. the alert's own where (rendered from the chart, krateo-observability) counts exactly the row of "waits" in the last 15 minutes;
  5. only then a third definition, "odd", is made: scaleToZero is a text, not an object. After the next pull its row still has its conditions (an error
     line is allowed there and its number is printed), and the where still counts exactly "waits";
  6. CONTROL, so a pass is not an alert that reads something else: the same where over the same rows with status.scaleToZero cut out (what the 0.3.37
     trim wrote) counts none.
  7. THE POD READINGS sre-audit-export-failing relies on (0.1.130). Beside the definitions, two Deployments and a Job of a tiny image are made. In
     ClickHouse the gauge k8s.pod.phase arrives from this collector (the cluster collector's k8s_cluster receiver) with k8s.namespace.name and
     k8s.pod.name, value 2 (Running), a point at least every 60 seconds for a running pod and for a Job pod, and a DELETED pod has no point
     any more 2 minutes after it is gone while the other pod still has some. Then the alert's own where, with its 15 minutes shortened to 2 (the
     only change), is run over a failure line of each pod: the deleted pod's line no longer holds the alert, the running pod's line does, and
     with no pod name in the line it holds. This is the place where a collector update that drops the metric shows.
Not covered: core-provider itself (the block is made by hand, in the shape of 2.13.193).

Where it runs: the normal run (about 12 minutes) is a job of .github/workflows/kind-suites.yaml. Two counter-checks are run by hand on a machine, not there: the same run with the collector chart
trimming status as 0.3.37 did (no scaleToZero kept), and with the `where body["status"]["scaleToZero"] != nil` guard taken out of the trim; each must turn the run red, for the reasons rows 2 and 3 name.
Run: python3 tests/definition-row-collector-kind.py [repo-root] [--keep]     Needs docker, kind, kubectl, helm. Exit 0 = passed.
"""
import datetime as dt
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

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import docker_guard  # every docker call gets a time limit and every image a few tries
import chart_schema
from vendored import require as require_vendored

DEPL_CHART, OBS_CHART, DEPL = "charts/otel-collector-deployment", "charts/krateo-observability", "depl"
NS, CLUSTER = "krateo-system", "defrow-" + uuid.uuid4().hex[:6]
HOST = "krateo-clickstack-clickhouse-clickhouse-headless"
ALERT = "sre-krateo-definition-waiting-for-controller"
EXPORT_ALERT = "sre-audit-export-failing"
BUSY = os.environ.get("BUSYBOX_IMAGE") or "busybox:1.37.0"
FAILS = []
WORK = pathlib.Path(tempfile.mkdtemp(prefix="defrow-kind-"))
KC = str(WORK / "kubeconfig")
CRD = """apiVersion: apiextensions.k8s.io/v1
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
    v = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())
    c = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    return f"{c.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{c['tag']}"


def manifests(pw):
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
---
apiVersion: v1
kind: Service
metadata: {{name: {HOST}}}
spec: {{selector: {{app: ch}}, ports: [{{name: native, port: 9000}}]}}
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
          image: {{CH_IMAGE}}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: otel_writer}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: otel-clickhouse-credentials, key: password}}}}}}
          readinessProbe: {{tcpSocket: {{port: 9000}}, periodSeconds: 2}}
"""


def definition(name, status):
    return json.dumps({"apiVersion": "core.krateo.io/v1alpha1", "kind": "CompositionDefinition", "metadata": {"name": name, "namespace": NS, "generation": 1},
                       "status": status})


def alert_where(root, alert=ALERT):
    out = sh("helm", "template", "x", str(root / OBS_CHART), "-n", NS)
    for d in yaml.safe_load_all(out):
        if d and d.get("kind") == "Alert" and d["metadata"]["name"] == alert:
            return d["spec"]["where"]
    raise SystemExit(f"the chart renders no Alert {alert}")


def names(where):
    out = ch(f"SELECT JSONExtractString(Body, 'metadata', 'name') FROM default.otel_logs WHERE ({where}) AND Timestamp >= now() - INTERVAL 15 MINUTE ORDER BY 1")
    return [x for x in out.split("\n") if x]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    require_vendored(str(root / DEPL_CHART))
    require_vendored(str(root / OBS_CHART))
    where = alert_where(root)
    export_where = alert_where(root, EXPORT_ALERT)
    ch_image = os.environ.get("CLICKHOUSE_IMAGE") or shipped_server_image(root)
    dimg = re.search(r'image:\s*"?([^"\s]+)"?', sh("helm", "template", DEPL, str(root / DEPL_CHART), "-n", NS)).group(1)
    for i in (ch_image, dimg, BUSY):
        if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode:
            docker_guard.pull_image(i)
    print(f"collector image {dimg}; ClickHouse {ch_image}", flush=True)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s",
           *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        for n, i in enumerate((ch_image, dimg, BUSY)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        kc("apply", "-f", "-", input=manifests(secrets.token_hex(12)).replace("{CH_IMAGE}", ch_image))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        rc_, log_ = chart_schema.make_tables_kube(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"], root, "otel_writer")
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:]})")
        kc("apply", "-f", "-", input=CRD)
        kc("wait", "--for=condition=Established", "crd/compositiondefinitions.core.krateo.io", "--timeout=60s")
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ready = [{"type": "Ready", "status": "True", "reason": "ScaledToZero", "lastTransitionTime": since}]
        kc("apply", "-f", "-", input=definition("waits", {"observedGeneration": 1, "conditions": ready, "scaleToZero": {"waitingSince": since, "somethingLater": "x-not-stored"}}))
        kc("apply", "-f", "-", input=definition("plain", {"observedGeneration": 1, "conditions": ready}))

        helm("install", DEPL, str(root / DEPL_CHART))
        dname = kc("get", "deploy", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "name").strip()
        try:
            kc("rollout", "status", dname, "--timeout=240s")
            up = True
        except SystemExit as e:
            up = False
            print(str(e)[-600:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=60", check=False))
        check(up, f"{DEPL}: the collector ({dimg}) with its default values is Ready")

        q = "SELECT count() FROM default.otel_logs WHERE ResourceAttributes['telemetry.source'] = 'k8s-objects' AND LogAttributes['k8s.resource.name'] = 'compositiondefinitions'"

        def wait_rows(n, what):
            got = 0
            for _ in range(180):   # a pull is every 5 minutes; the first may come at the start or after one interval
                try:
                    got = int(ch(q) or 0)
                except SystemExit:
                    got = 0
                if got >= n:
                    break
                time.sleep(5)
            return got

        def latest_rows():
            rows = {}
            for line in ch("SELECT Body FROM default.otel_logs WHERE ResourceAttributes['telemetry.source'] = 'k8s-objects' AND LogAttributes['k8s.resource.name'] = 'compositiondefinitions' ORDER BY Timestamp FORMAT TSVRaw").split("\n"):
                if line.strip():
                    b = json.loads(line)
                    rows[b["metadata"]["name"]] = b
            return rows

        def collector_log():
            return kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=5000", check=False).split("\n")

        got = wait_rows(2, "first pull")
        check(got >= 2, f"the pull wrote a row of each of the 2 definitions ({got} rows)")
        rows = latest_rows()
        print("rows:", json.dumps(rows)[:900], flush=True)
        w, p = rows.get("waits", {}), rows.get("plain", {})
        stz = (w.get("status") or {}).get("scaleToZero")
        check(isinstance(stz, dict) and stz.get("waitingSince") == since and list(stz) == ["waitingSince"],
              f"the row of 'waits' has status.scaleToZero.waitingSince and no other key under it ({stz})")
        check("scaleToZero" not in (p.get("status") or {}) and (p.get("status") or {}).get("conditions") and (p.get("status") or {}).get("observedGeneration") == 1,
              "the row of 'plain' has no scaleToZero key and still carries its conditions and observedGeneration")
        check(set(w.get("metadata", {})) <= {"name", "namespace", "generation"}, "the metadata is trimmed as before (name, namespace, generation)")
        lvl = re.compile(r"(\t|\"level\":\")(warn|error)\b", re.I)
        bad = [l for l in collector_log() if "failed to execute statement" in l.lower() or (lvl.search(l) and "transform/definitions" in l)]
        check(not bad, f"after the first pull the collector's log has no warn or error line naming transform/definitions or a failed statement ({len(bad)}): {[b[:200] for b in bad[:2]]}")
        # an event made now, so that an event row must come whatever the cluster does by itself
        kc("apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "Event", "metadata": {"name": "made-up", "namespace": NS}, "type": "Normal", "reason": "MadeUp", "message": "made-up event",
                                                 "involvedObject": {"kind": "Pod", "name": "made-up", "namespace": NS}, "firstTimestamp": since, "lastTimestamp": since}))
        kinds = {}
        for _ in range(36):
            kinds = {}
            for line in ch("SELECT ResourceAttributes['telemetry.source'] AS s, ScopeName AS scope, LogAttributes['log.file.path'] AS file, ResourceAttributes['krateo.identity.unverified'] AS mark, count() AS n "
                           "FROM default.otel_logs WHERE s LIKE 'k8s-%' GROUP BY ALL FORMAT JSONEachRow").split("\n"):
                if line.strip():
                    r = json.loads(line)
                    kinds.setdefault(r["s"], []).append((r["scope"], r["file"], r["mark"]))
            if {"k8s-events", "k8s-objects"} <= set(kinds):
                break
            time.sleep(5)
        check(kinds == {"k8s-events": [("", "", "")], "k8s-objects": [("", "", "")]},
              f"event rows and object rows are both there, and each has no scope name, no log file and no mark of an unverified sender, which %API_ROW% in the alerts relies on ({kinds})")
        n = names(where)
        check(n == ["waits"], f"the alert's where over the collector's rows counts exactly the definition that waits: {n}")

        # a scaleToZero that is a text: only now, so the log above was judged without it
        kc("apply", "-f", "-", input=definition("odd", {"observedGeneration": 1, "conditions": ready, "scaleToZero": "not-an-object"}))
        for _ in range(180):
            try:
                if int(ch("SELECT count() FROM default.otel_logs WHERE ResourceAttributes['telemetry.source'] = 'k8s-objects' AND JSONExtractString(Body, 'metadata', 'name') = 'odd'") or 0):
                    break
            except SystemExit:
                pass
            time.sleep(5)
        rows = latest_rows()
        o = rows.get("odd", {})
        check(bool((o.get("status") or {}).get("conditions")), f"after the next pull the row of 'odd' (scaleToZero a text) still carries its conditions ({(o.get('status') or {}).get('scaleToZero')!r})")
        errs = [l for l in collector_log() if "failed to execute statement" in l.lower() or lvl.search(l)]
        print(f"error or warn lines in the collector's log after the text case: {len(errs)} (allowed there)", flush=True)
        n = names(where)
        check(n == ["waits"], f"the where still counts exactly the definition that waits, with the text case in the table: {n}")
        # CONTROL: the rows as the collector of 0.3.37 wrote them (no scaleToZero under status)
        ch("CREATE TABLE default.otel_logs_old AS default.otel_logs")
        ch(r"""INSERT INTO default.otel_logs_old SELECT * REPLACE (replaceRegexpOne(Body, ',?"scaleToZero":\\{[^}]*\\}', '') AS Body) FROM default.otel_logs""")
        old = ch(f"SELECT count() FROM default.otel_logs_old WHERE ({where.replace('otel_logs', 'default.otel_logs_old')}) AND Timestamp >= now() - INTERVAL 15 MINUTE")
        has = ch(r"""SELECT countIf(position(Body, '"scaleToZero":{') > 0) FROM default.otel_logs_old""")
        check(old == "0" and has == "0", f"CONTROL: over the same rows without status.scaleToZero (the 0.3.37 trim) the where counts {old} and {has} rows still carry the key")

        # 7. the pod readings (k8s.pod.phase) of the cluster collector, and the export alert's proof of a gone pod over them
        kc("create", "deployment", "phase-keep", "--image", BUSY, "--", "sleep", "3600")
        kc("create", "deployment", "phase-gone", "--image", BUSY, "--", "sleep", "3600")
        kc("create", "job", "phase-job", "--image", BUSY, "--", "sleep", "3600")
        for d in ("phase-keep", "phase-gone"):
            kc("rollout", "status", f"deploy/{d}", "--timeout=180s")
        pod_of = lambda label: kc("get", "pod", "-l", label, "-o", "jsonpath={.items[0].metadata.name}").strip()
        keep, gone, jobpod = pod_of("app=phase-keep"), pod_of("app=phase-gone"), pod_of("job-name=phase-job")

        def points(pod, extra=""):
            out = ch(f"SELECT toUnixTimestamp(toDateTime(TimeUnix)) FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.pod.phase' AND ResourceAttributes['k8s.namespace.name'] = '{NS}' "
                     f"AND ResourceAttributes['k8s.pod.name'] = '{pod}' {extra} ORDER BY 1")
            return [int(x) for x in out.split("\n") if x]

        for _ in range(100):   # about 3 minutes of readings (one every 30 s) for the running pods
            try:
                if len(points(keep)) >= 7 and len(points(gone)) >= 7 and points(jobpod):
                    break
            except SystemExit:
                pass
            time.sleep(5)
        pk, pg, pj = points(keep), points(gone), points(jobpod)
        check(len(pk) >= 7 and len(pg) >= 7, f"k8s.pod.phase arrives with k8s.namespace.name and k8s.pod.name: {len(pk)} and {len(pg)} points of the two running pods")
        gaps = [b - a for a, b in zip(pk, pk[1:])]
        check(bool(gaps) and max(gaps) <= 60, f"a running pod has a point at least every 60 s (longest gap {max(gaps) if gaps else None} s over {len(pk)} points; the table keeps whole seconds)")
        vals = ch(f"SELECT groupUniqArray(Value) FROM default.otel_metrics_gauge WHERE MetricName = 'k8s.pod.phase' AND ResourceAttributes['k8s.pod.name'] IN ('{keep}', '{gone}')")
        check(vals == "[2]", f"a running pod reads 2 (Running): {vals}")
        check(len(pj) >= 1, f"a Job pod has k8s.pod.phase points too ({len(pj)}): the readiness filter drops k8s.container.ready for it, not this metric")
        kc("delete", "deployment", "phase-gone", "--wait=true", "--cascade=foreground")
        kc("wait", "--for=delete", f"pod/{gone}", "--timeout=180s")
        t_del = int(ch("SELECT toUnixTimestamp(now())"))
        print(f"pod {gone} gone at {t_del}; waiting 2 minutes and a little for the collector and the batch", flush=True)
        time.sleep(190)
        late_gone, late_keep = points(gone, f"AND toUnixTimestamp(toDateTime(TimeUnix)) > {t_del + 120}"), points(keep, f"AND toUnixTimestamp(toDateTime(TimeUnix)) > {t_del + 120}")
        last = max(points(gone))
        check(not late_gone, f"a deleted pod has no point any more 2 minutes after it is gone ({len(late_gone)}; its last point was {last - t_del} s from the deletion)")
        check(bool(late_keep), f"CONTROL: the running pod still has points in that window ({len(late_keep)}), so the collector did not just stop")
        # the alert's where, its 15 minutes shortened to 2 for the test: a failure line 10 minutes old of each pod
        short = export_where.replace("INTERVAL 900 SECOND", "INTERVAL 120 SECOND")
        check(short.count("INTERVAL 120 SECOND") == 2 and short != export_where, "the where's two 15-minute bounds are the only thing shortened")

        def fires_for(pod):
            row = json.dumps({"level": "ERROR", "msg": "audit records are not reaching the OTLP endpoint", "endpoint": "x", "error": "x", "since": "x"})
            ch("TRUNCATE TABLE default.otel_logs")   # only the probe's line is read by the where from here on
            ch(f"INSERT INTO default.otel_logs (Timestamp, ServiceName, Body, ResourceAttributes) VALUES (now64(9) - toIntervalMinute(10), 'phase-probe', '{row}', "
               f"map('k8s.namespace.name', '{NS}', 'k8s.pod.name', '{pod}', 'telemetry.source', ''))")
            return int(ch(f"SELECT count() FROM default.otel_logs WHERE ServiceName = 'phase-probe' AND ({short})")) > 0

        check(not fires_for(gone), "the where over the failure line of the DELETED pod: the alert does not hold (the pod is proven gone by the readings)")
        check(fires_for(keep), "the where over the failure line of the RUNNING pod: the alert holds")
        check(fires_for(""), "the where over a failure line with no pod name: the alert holds")
    finally:
        print(f"{len(FAILS)} failure(s)")
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
