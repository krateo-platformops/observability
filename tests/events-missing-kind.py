#!/usr/bin/env python3
"""sre-kubernetes-events-missing on a real cluster: the event of the maintenance-window sync's Job, from Kubernetes through the chart's own collector into ClickHouse.

A kind cluster with a ClickHouse made like the chart's own, the published collector image of otel-collector-deployment with its default values, and the CronJob
that krateo-observability renders for a release called krateo-observability in krateo-system, with
its own ServiceAccount, ClusterRole, script and image. No other program runs, so what the cluster does by itself is all there is. Not in the cluster: HyperDX. It
counts the rows of the alert's where in whole windows aligned to the clock and calls a window with fewer rows than the threshold a fault; this test does the same count
over the same rows with the where the chart renders.

  --part measure   the cluster is idle for MEASURE_MINUTES (12; for the release 65 or more), on the schedule SCHEDULE (default: the chart's own when at least 60 minutes, else every minute).
      1. every Job of the sync that existed in that time has its SuccessfulCreate event at the cluster AND in ClickHouse: the names are compared, not only the numbers;
      2. every whole window has at least one: the alert stays silent on an idle platform. The window is six runs long, as 30 minutes are on the default schedule;
      CONTROLS: the same where with another CronJob's name, with another kind and with another reason counts nothing, so 1 and 2 can be red.
  --part stopped   case 3 below.   --part cronjob   cases 4 to 6, which build on one another.   --part cases   both.
                   In all of them the sync every minute and windows of 3 minutes, so the time is shortened and nothing else:
      3. the event collector is stopped: a whole window without a row, the alert fires; the cluster goes on writing the events. Started again, it recovers;
      4. the CronJob is suspended: the alert fires although the collector works: an event made in that time is stored, which is what tells the two
         apart, and the runbook's first command says SUSPEND True;
      5. the Job starts and fails (its database password is wrong): the alert is silent, because the event is about the start;
         the suspension has ended just before, so this is also the recovery from 4;
      6. the Job cannot make its pod (a quota of no pods): the alert fires, and the runbook's second command shows FailedCreate with the reason. The quota gone, it recovers;
      CONTROL: the entry's other form (any event) stays silent in 4, so the difference between the two forms is what is shown.
  --part change    the CronJob's name. Until 0.1.137 the namespace stood in front of it. The sync's objects of both versions are two versions of a small chart, and helm
                   changes from one to the other. OLD_ROOT is a checkout whose chart renders the earlier name; without it the earlier objects are the chart's own under that name.
      7. update and way back: each time the CronJob of the other name and its Jobs are gone, exactly one CronJob is left, its first Job starts within one period and
         succeeds, and the ServiceAccount and the ClusterRole stay the objects they were;
      8. the alert stays silent: the longest time without a row it counts, from before the update until after the way back, is less than half its window;
      9. a namespace of 30 characters: the CronJob is made, its Job succeeds, and its event is one the alert of that installation counts;
      CONTROLS: Kubernetes refuses the earlier name in that namespace; the where with the name at the beginning only has a gap at the change of names.
  Without --part all of them run, one after the other, in one cluster. The workflow runs one job for each of PARTS, each with its own cluster;
  hack/check-tests-run.py fails when a part is in no job or in two. A part in which nothing was checked is a failure.

Run: python3 tests/events-missing-kind.py [repo-root] [--part measure|stopped|cronjob|change|cases] [--keep]     Needs docker, kind, kubectl, helm. Its own kubeconfig. Exit 0 = passed.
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
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit)
import chart_schema  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

DEPL_CHART, OBS_CHART, DEPL = "charts/otel-collector-deployment", "charts/krateo-observability", "depl"
NS, REL, CLUSTER = "krateo-system", "krateo-observability", "evmiss-" + uuid.uuid4().hex[:6]
HOST = "krateo-clickstack-clickhouse-clickhouse-headless"
CRON, OLD_CRON = f"{REL}-maintenance-sync", f"{NS}-{REL}-maintenance-sync"
LONG_NS = "a-namespace-with-30-characters"
SECRET = "clickhouse-maintenance-sync-credentials"
ALERT = "sre-kubernetes-events-missing"
MINUTES = int(os.environ.get("MEASURE_MINUTES", "12"))
FAST = "* * * * *"
SHORT = 180          # seconds: the window of the cases, three runs of a sync that runs every minute
FAILS = []
CHECKED = [0]        # how many checks have judged something
PARTS = ("measure", "stopped", "cronjob", "change")  # in the order one cluster runs them
ALIASES = {"cases": ("stopped", "cronjob")}
WORK = pathlib.Path(tempfile.mkdtemp(prefix="evmiss-kind-"))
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
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: maintenancewindows.observability.krateo.io}
spec:
  group: observability.krateo.io
  names: {kind: MaintenanceWindow, listKind: MaintenanceWindowList, plural: maintenancewindows, singular: maintenancewindow}
  scope: Cluster
  versions:
    - name: v1alpha1
      served: true
      storage: true
      schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
"""


def check(ok, msg):
    CHECKED[0] += 1
    print(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S} " + ("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def figure(msg):
    print(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S} FIGURE {msg}", flush=True)


def sh(*a, check=True, input=None, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input, **k)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(a[:8])} rc={r.returncode}\n{r.stdout[-600:]}{r.stderr[-900:]}")
    return r.stdout


def kc(*a, ns=NS, **kw):
    return sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", ns, *a, **kw)


def ch(q):
    """A query, tried again for a minute: one failed exec in an hour of measuring says nothing about the events."""
    for left in range(5, -1, -1):
        r = subprocess.run(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--", "sh", "-c",
                            'clickhouse-client -u otel_writer --password="$CLICKHOUSE_PASSWORD" -q "$1"', "x", q], capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.strip()
        if not left:
            raise SystemExit("ClickHouse refused: " + r.stderr[-500:])
        time.sleep(10)


# ------------------------------------------------------------------------------------------------ what the chart renders
def rendered(root, *extra, ns=NS):
    out = sh("helm", "template", REL, str(root / OBS_CHART), "-n", ns, *extra)
    return [d for d in yaml.safe_load_all(out) if d]


def alert(docs):
    return next(d["spec"] for d in docs if d["kind"] == "Alert" and d["metadata"]["name"] == ALERT)


def sync_objects(docs):
    return [d for d in docs if d["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "maintenance-sync" and d["kind"] != "Secret"]


def manifests(pw, image, sync_pw):
    return f"""
apiVersion: v1
kind: Secret
metadata: {{name: otel-clickhouse-credentials}}
stringData: {{username: otel_writer, password: "{pw}"}}
---
apiVersion: v1
kind: Secret
metadata: {{name: {SECRET}}}
stringData: {{username: maintenance_sync, password: "{sync_pw}"}}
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
          image: {image}
          imagePullPolicy: IfNotPresent
          env:
            - {{name: CLICKHOUSE_USER, value: otel_writer}}
            - {{name: CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT, value: "1"}}
            - {{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {{name: otel-clickhouse-credentials, key: password}}}}}}
          readinessProbe: {{tcpSocket: {{port: 9000}}, periodSeconds: 2}}
"""


# ------------------------------------------------------------------------------------------------ the cluster and the store
def cluster_jobs():
    return {j["metadata"]["name"]: j for j in json.loads(kc("get", "jobs", "-o", "json"))["items"] if j["metadata"]["name"].startswith(CRON + "-")}


def cluster_events():
    """{Job name: the time of its SuccessfulCreate event} as the API server has it now."""
    items = json.loads(kc("get", "events", "--field-selector", "reason=SuccessfulCreate,involvedObject.kind=Job", "-o", "json"))["items"]
    return {e["involvedObject"]["name"]: e.get("firstTimestamp") or e.get("eventTime") for e in items if e["involvedObject"]["name"].startswith(CRON + "-")}


def stored_jobs(where, since):
    out = ch(f"SELECT JSONExtractString(Body, 'object', 'involvedObject', 'name') AS n, count() FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({since}, 9) GROUP BY n FORMAT TSV")
    return {a: int(b) for a, b in (x.split("\t") for x in out.split("\n") if x)}


def windows(where, size, since, until):
    """[(start, rows)] of every whole window aligned to the clock between the two times, empty ones too."""
    first, last = -(-since // size) * size, until // size * size
    rows = {}
    for x in ch(f"SELECT intDiv(toUnixTimestamp(Timestamp), {size}) * {size} AS w, count() FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({since}, 9) GROUP BY w FORMAT TSV").split("\n"):
        if x:
            a, b = x.split("\t")
            rows[int(a)] = int(b)
    return [(w, rows.get(w, 0)) for w in range(first, last, size)]


def fires(n, spec):
    assert spec["thresholdType"] == "below"
    return n < spec["threshold"]


def window_from_now(size):
    """Waits for the next aligned window to begin and to end, and for what was sent in it to arrive. Returns its start."""
    start = (int(time.time()) // size + 1) * size
    while time.time() < start + size + 20:
        time.sleep(5)
    return start


def count_in(where, start, size):
    return int(ch(f"SELECT count() FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({start}, 9) AND Timestamp < toDateTime64({start + size}, 9)"))


# ------------------------------------------------------------------------------------------------ part 1
def measure(spec, minutes, size):
    where = spec["where"]
    for _ in range(80):   # the first Job of the sync and its event; from there on the time counts
        if stored_jobs(where, 0):
            break
        time.sleep(10)
    check(bool(stored_jobs(where, 0)), "the first event of the sync's Job is stored")
    since = int(time.time())
    jobs, events = {}, {}
    end = since + minutes * 60
    while time.time() < end:
        for name, j in cluster_jobs().items():
            jobs.setdefault(name, dt.datetime.fromisoformat(j["metadata"]["creationTimestamp"].replace("Z", "+00:00")).timestamp())
        events.update(cluster_events())
        time.sleep(20)
    until = int(time.time())
    time.sleep(60)        # what was written at the end arrives
    events.update(cluster_events())
    inside = {n for n, t in jobs.items() if since <= t < until}
    stored = stored_jobs(where, since - 5)
    figure(f"idle for {(until - since) / 60:.0f} minutes: {len(inside)} Jobs of the sync, {len(inside & set(events))} with a SuccessfulCreate event at the cluster, {len(inside & set(stored))} of these events in ClickHouse")
    figure(f"rows for each Job: {sorted(set(stored.values()))}; event rows of all kinds in that time: "
           + ch(f"SELECT count() FROM default.otel_logs WHERE ResourceAttributes['telemetry.source'] = 'k8s-events' AND Timestamp >= toDateTime64({since}, 9)")
           + "; DELETED rows of the Job's events, which the alert leaves out: "
           + ch(f"SELECT count() FROM default.otel_logs WHERE JSONExtractString(Body, 'type') = 'DELETED' AND JSONExtractString(Body, 'object', 'reason') = 'SuccessfulCreate' AND Timestamp >= toDateTime64({since}, 9)"))
    due = minutes * 60 // (size // 6)
    check(len(inside) >= due - 1, f"the sync ran as often as its schedule says ({len(inside)} Jobs, {due} due, one may lie on the edge)")
    check(inside <= set(events), f"every one of these Jobs has its event at the cluster (without: {sorted(inside - set(events))})")
    check(bool(inside) and inside <= set(stored), f"and every one of these events is in ClickHouse, compared by name (missing: {sorted(inside - set(stored))})")
    got = windows(where, size, since, until)
    check(len(got) >= 1 and not any(fires(n, spec) for _, n in got), f"the alert is silent in every whole window of {size // 60} minutes on an idle cluster: {[n for _, n in got]} rows")
    times = [since] + [int(x) for x in ch(f"SELECT DISTINCT toUnixTimestamp(Timestamp) AS t FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({since}, 9) AND Timestamp < toDateTime64({until}, 9) ORDER BY t").split("\n") if x] + [until]
    gap = max(b - a for a, b in zip(times, times[1:]))
    check(gap < size / 2, f"the longest time without such a row is {gap} s, less than half the window of {size} s, so no window wherever it begins is empty")
    for label, old, new in (("another CronJob's name", CRON + "-", CRON + "x-"), ("another kind", "= 'Job'", "= 'CronJob'"), ("another reason", "= 'SuccessfulCreate'", "= 'Created'")):
        w = where.replace(old, new)
        check(w != where and not stored_jobs(w, 0), f"CONTROL: the where with {label} counts nothing over the same rows")
    ok = [n for n, j in cluster_jobs().items() if (j.get("status") or {}).get("succeeded")]
    check(bool(ok), f"the sync itself works here, so its Jobs are the real ones ({ok})")


# ------------------------------------------------------------------------------------------------ part 2
def stopped(spec, collector):
    where = spec["where"]
    w = window_from_now(SHORT)
    check(not fires(count_in(where, w, SHORT), spec), f"before any fault: {count_in(where, w, SHORT)} rows in the window, silent")

    kc("scale", collector, "--replicas=0")
    kc("wait", "--for=delete", "pod", "-l", f"app.kubernetes.io/instance={DEPL}", "--timeout=120s", check=False)
    w = window_from_now(SHORT)
    n, there = count_in(where, w, SHORT), [t for t in cluster_events().values() if t and w <= dt.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() < w + SHORT]
    check(fires(n, spec), f"the event collector is stopped: {n} rows in the window, the alert fires")
    check(len(there) >= 2, f"while the cluster wrote {len(there)} of the Job's events in that window")
    kc("scale", collector, "--replicas=1")
    kc("rollout", "status", collector, "--timeout=240s")
    w = window_from_now(SHORT)
    n = count_in(where, w, SHORT)
    check(not fires(n, spec), f"the collector runs again: {n} rows in the next window, the alert recovers")

def cronjob_faults(spec, any_event):
    where = spec["where"]
    for _ in range(80):   # in a cluster of its own nothing ran before: the Job's events arrive first, or "no row" says nothing about the suspension
        if stored_jobs(where, 0):
            break
        time.sleep(10)
    check(bool(stored_jobs(where, 0)), "before the suspension the event of the sync's Job is stored")
    kc("patch", "cronjob", CRON, "--type=merge", "-p", '{"spec":{"suspend":true}}')
    time.sleep(30)        # the last Job's event
    start = (int(time.time()) // SHORT + 1) * SHORT
    while time.time() < start + 20:
        time.sleep(2)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kc("apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "Event", "metadata": {"name": "made-up", "namespace": NS}, "type": "Normal", "reason": "MadeUp", "message": "made-up event",
                                             "involvedObject": {"kind": "Pod", "name": "made-up", "namespace": NS}, "firstTimestamp": now, "lastTimestamp": now}))
    while time.time() < start + SHORT + 20:
        time.sleep(5)
    n, other = count_in(where, start, SHORT), count_in(any_event["where"], start, SHORT)
    check(fires(n, spec), f"the CronJob is suspended: {n} rows of the Job in the window, the alert fires although the collector works")
    check(other >= 1, f"and what tells it apart is there: {other} other event rows were stored in the same window")
    check(not fires(other, any_event), "CONTROL: the entry's other form, any event, is silent in this window")
    line = [x for x in kc("get", "cronjob", CRON).split("\n") if x.startswith(CRON)]
    head = kc("get", "cronjob", CRON).split("\n")[0]
    print(head + "\n" + "".join(line), flush=True)
    check("SUSPEND" in head and "LAST SCHEDULE" in head and line and re.search(r"\bTrue\b", line[0]), "the runbook's first command shows SUSPEND True, under the column names the runbook uses")

    kc("patch", "secret", SECRET, "--type=merge", "-p", json.dumps({"stringData": {"password": "wrong-" + secrets.token_hex(4)}}))
    kc("patch", "cronjob", CRON, "--type=merge", "-p", '{"spec":{"suspend":false}}')
    w = window_from_now(SHORT)
    n = count_in(where, w, SHORT)
    failed = [x for x, j in cluster_jobs().items() if (j.get("status") or {}).get("failed")]
    check(bool(failed), f"the sync's Jobs fail with a wrong password ({len(failed)} failed)")
    check(not fires(n, spec), f"a Job that starts and fails keeps its event: {n} rows, the alert is silent, so it has recovered from the suspension too")

    kc("apply", "-f", "-", input=json.dumps({"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "no-pods", "namespace": NS}, "spec": {"hard": {"pods": "0"}}}))
    for _ in range(30):
        if (json.loads(kc("get", "resourcequota", "no-pods", "-o", "json")).get("status") or {}).get("hard"):
            break
        time.sleep(1)
    time.sleep(15)
    w = window_from_now(SHORT)
    n = count_in(where, w, SHORT)
    check(fires(n, spec), f"the Job cannot make its pod: {n} rows in the window, the alert fires")
    seen = kc("get", "events", "--field-selector", "involvedObject.kind=Job")
    bad = [x for x in seen.split("\n") if "FailedCreate" in x and CRON in x]
    check(bool(bad) and "quota" in bad[-1], f"the runbook's second command shows FailedCreate and the reason: {bad[-1][:300] if bad else seen[-300:]}")
    kc("delete", "resourcequota", "no-pods")
    lifted = int(time.time())
    while time.time() < lifted + 900 and not count_in(where, lifted, 900):   # Kubernetes tries the waiting Job again after a pause of its own
        time.sleep(5)
    figure(f"after the quota is gone the first row comes within {int(time.time()) - lifted} s")
    w = window_from_now(SHORT)
    n = count_in(where, w, SHORT)
    check(not fires(n, spec), f"the Job can make its pod again: {n} rows in the next window, the alert recovers")


# ------------------------------------------------------------------------------------------------ part 3
def sync_cronjobs(ns=NS):
    return sorted(c["metadata"]["name"] for c in json.loads(kc("get", "cronjobs", "-l", "app.kubernetes.io/component=maintenance-sync", "-o", "json", ns=ns))["items"])


def first_job(cron, since, step, ns=NS):
    """The CronJob's first Job made after `since`: (seconds until it was made, whether it succeeded)."""
    while time.time() < since + step + 180:
        for j in json.loads(kc("get", "jobs", "-o", "json", ns=ns))["items"]:
            owner = [o["name"] for o in j["metadata"].get("ownerReferences") or []]
            made = dt.datetime.fromisoformat(j["metadata"]["creationTimestamp"].replace("Z", "+00:00")).timestamp()
            if owner == [cron] and made >= int(since) and any((j.get("status") or {}).get(x) for x in ("succeeded", "failed")):
                return made - int(since), bool(j["status"].get("succeeded"))
        time.sleep(3)
    return None, False


def longest_gap(where, since, until):
    times = [since] + [int(x) for x in ch(f"SELECT DISTINCT toUnixTimestamp(Timestamp) AS t FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({since}, 9) AND Timestamp < toDateTime64({until}, 9) ORDER BY t").split("\n") if x] + [until]
    return max(b - a for a, b in zip(times, times[1:]))


def change(root, objects, spec, schedule, step, sync_pw):
    where, size = spec["where"], 6 * step
    old_root = os.environ.get("OLD_ROOT")
    if old_root:
        old = sync_objects(rendered(pathlib.Path(old_root).resolve(), "--set-string", f"maintenanceSync.schedule={schedule}"))
    else:
        old = json.loads(json.dumps(objects))
        next(d for d in old if d["kind"] == "CronJob")["metadata"]["name"] = OLD_CRON
    names = [next(d["metadata"]["name"] for d in x if d["kind"] == "CronJob") for x in (old, objects)]
    if not check(names == [OLD_CRON, CRON], f"the two versions name the CronJob {names}"):
        return
    keep = lambda x: sorted((d["kind"], d["metadata"]["name"]) for d in x if d["kind"] != "CronJob")
    check(keep(old) == keep(objects), f"and every other object of the sync has the same name in both ({len(keep(old))})")
    charts = WORK / "change"
    for n, x in enumerate((old, objects)):
        (charts / str(n) / "templates").mkdir(parents=True)
        (charts / str(n) / "Chart.yaml").write_text(f"apiVersion: v2\nname: sync\nversion: 0.0.{n + 1}\n")
        (charts / str(n) / "objects.yaml").write_text(yaml.safe_dump_all(x))
        (charts / str(n) / "templates" / "all.yaml").write_text('{{ .Files.Get "objects.yaml" }}\n')   # as rendered: helm does not read them as templates again
    kc("delete", "--ignore-not-found", "-f", "-", input=yaml.safe_dump_all(objects))
    kc("patch", "secret", SECRET, "--type=merge", "-p", json.dumps({"stringData": {"password": sync_pw}}))

    def helm(*a):
        sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, *a)

    def kept():
        return [kc("get", kind, OLD_CRON, "-o", "jsonpath={.metadata.uid}") for kind in ("serviceaccount", "clusterrole", "clusterrolebinding", "configmap")]

    def stay(label, cron, since):
        after, good = first_job(cron, since, step)
        check(after is not None and after <= step + 15 and good, f"{label}: the first Job of {cron} starts {after} s after the command, within one period of {step} s and 15 s for the command, and succeeds ({good})")
        gone = OLD_CRON if cron == CRON else CRON
        left = None
        for _ in range(40):
            left = [j["metadata"]["name"] for j in json.loads(kc("get", "jobs", "-o", "json"))["items"] if [o["name"] for o in j["metadata"].get("ownerReferences") or []] == [gone]]
            if not left:
                break
            time.sleep(3)
        check(sync_cronjobs() == [cron] and not left, f"{label}: exactly one CronJob is left, {sync_cronjobs()}, and no Job of the other ({left})")
        until = since + 2 * step + 30      # two more periods under this name
        while time.time() < until:
            time.sleep(5)

    t = time.time()
    helm("install", "sync", str(charts / "0"))
    stay("the earlier version", OLD_CRON, t)
    uids, since = kept(), None
    for _ in range(30):                    # the first row of the earlier name is stored: from there on the time counts
        rows = ch(f"SELECT toUnixTimestamp(min(Timestamp)), count() FROM default.otel_logs WHERE ({where}) AND Timestamp >= toDateTime64({int(t)}, 9)").split("\t")
        if rows[1] != "0":
            since = int(rows[0])
            break
        time.sleep(5)
    if not check(since is not None, "the alert counts the Jobs of the earlier name"):
        return
    changes = []
    for label, n, cron in (("the update", "1", CRON), ("the way back", "0", OLD_CRON), ("the update once more", "1", CRON)):
        t = time.time()
        helm("upgrade", "sync", str(charts / n))
        changes.append((label, int(t)))
        stay(label, cron, t)
        check(kept() == uids and all(uids), f"{label}: the ServiceAccount, the ClusterRole, its binding and the ConfigMap are the same objects as before")
    until = int(time.time())
    time.sleep(45)                         # what was written at the end arrives
    gap = longest_gap(where, since, until)
    check(gap < size / 2, f"from before the update until {until - since} s later, over three changes, the longest time without a row the alert counts is {gap} s, less than half its window of {size} s: silent")
    begins = where.replace("position(JSONExtractString(Body, 'object', 'involvedObject', 'name'), ", "startsWith(JSONExtractString(Body, 'object', 'involvedObject', 'name'), ").replace(f"'{CRON}-') > 0", f"'{CRON}-')")
    check("startsWith(" in begins and longest_gap(begins, since, until) > gap, f"CONTROL: with the name at the beginning only, the longest time is {longest_gap(begins, since, until)} s, because the Jobs of the earlier name do not count")

    # a namespace of 30 characters, on the same store
    check(len(LONG_NS) == 30, f"{LONG_NS}: {len(LONG_NS)} characters")
    docs = rendered(root, "--set-string", f"maintenanceSync.schedule={schedule}", ns=LONG_NS)
    there, its_alert = sync_objects(docs), alert(docs)
    sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", LONG_NS)
    kc("apply", "-f", "-", ns=LONG_NS, input=yaml.safe_dump_all([
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": SECRET}, "stringData": {"username": "maintenance_sync", "password": sync_pw}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": HOST}, "spec": {"type": "ExternalName", "externalName": f"{HOST}.{NS}.svc.cluster.local"}}]))
    named = json.loads(json.dumps(next(d for d in there if d["kind"] == "CronJob")))
    named["metadata"]["name"] = f"{LONG_NS}-{REL}-maintenance-sync"
    r = subprocess.run(["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", LONG_NS, "create", "--dry-run=server", "-f", "-"], input=json.dumps(named), capture_output=True, text=True)
    check(r.returncode != 0 and "52" in r.stderr, f"CONTROL: Kubernetes refuses the earlier name there ({len(named['metadata']['name'])} characters): {r.stderr.strip()[-160:]}")
    t = time.time()
    kc("apply", "-f", "-", ns=LONG_NS, input=yaml.safe_dump_all(there))
    after, good = first_job(CRON, t, step, ns=LONG_NS)
    check(sync_cronjobs(LONG_NS) == [CRON] and after is not None and after <= step + 15 and good, f"in {LONG_NS}: {CRON} is made, its first Job starts after {after} s and succeeds ({good})")
    n = 0
    for _ in range(30):
        n = int(ch(f"SELECT count() FROM default.otel_logs WHERE ({its_alert['where']}) AND Timestamp >= toDateTime64({int(t)}, 9)"))
        if n:
            break
        time.sleep(3)
    check(n >= 1 and f"'{LONG_NS}'" in its_alert["where"], f"and the alert of that installation counts its event ({n})")


# ------------------------------------------------------------------------------------------------ set-up
def arguments(argv):
    """(repo root, the parts to run, keep the cluster). Anything it does not know is an error."""
    rest, roots, part, keep = list(argv), [], None, False
    while rest:
        a = rest.pop(0)
        if a == "--keep":
            keep = True
        elif a == "--part" and part is None and rest and (rest[0] in PARTS or rest[0] in ALIASES):
            part = rest.pop(0)
        elif a.startswith("-"):
            raise SystemExit(f"FAIL {' '.join([a] + rest[:1])}: --part takes one of {', '.join(PARTS + tuple(ALIASES))}, once; the other option is --keep")
        else:
            roots.append(a)
    if len(roots) > 1:
        raise SystemExit(f"FAIL one repository root, got {roots}")
    selected = PARTS if part is None else ALIASES.get(part, (part,))
    return pathlib.Path(roots[0] if roots else ".").resolve(), selected, keep


def main():
    root, selected, keep = arguments(sys.argv[1:])
    for c in (DEPL_CHART, OBS_CHART):
        require_vendored(str(root / c))
    own = yaml.safe_load((root / OBS_CHART / "values.yaml").read_text())["maintenanceSync"]["schedule"]
    schedule = os.environ.get("SCHEDULE") or (own if MINUTES >= 60 else FAST)
    step = 60 if schedule == FAST else 60 * int(re.fullmatch(r"\*/(\d+)( \*){4}", schedule)[1])
    first = FAST if set(selected) <= {"stopped", "cronjob"} else schedule
    docs = rendered(root, "--set-string", f"maintenanceSync.schedule={first}")
    spec = alert(docs)
    any_event = alert(rendered(root, "--set", "maintenanceSync.enabled=false", "--set", "defaultAlerts.extended=true"))
    check(CRON in spec["where"] and CRON not in any_event["where"], f"the alert waits for the event of {CRON}'s Job, and its other form for any event")
    objects = sync_objects(docs)
    cron = next(d for d in objects if d["kind"] == "CronJob")
    check(cron["metadata"]["name"] == CRON and cron["spec"]["schedule"] == first, f"the CronJob is the chart's own ({len(CRON)} characters, {first})")
    image = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["image"]
    dimg = re.search(r'image:\s*"?([^"\s]+)"?', sh("helm", "template", DEPL, str(root / DEPL_CHART), "-n", NS)).group(1)
    for i in (image, dimg):
        for left in range(3, -1, -1):
            if subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode == 0 or subprocess.run(["docker", "pull", "-q", i], capture_output=True).returncode == 0:
                break
            if not left:
                raise SystemExit(f"FAIL {i} could not be fetched in four tries")
            time.sleep(20)
    print(f"collector image {dimg}; ClickHouse and sync image {image}; schedule {first}; parts {', '.join(selected)}", flush=True)
    pw, sync_pw = secrets.token_hex(12), secrets.token_hex(12)
    try:
        sh("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "120s", *(["--image", os.environ["KIND_NODE_IMAGE"]] if os.environ.get("KIND_NODE_IMAGE") else []))
        for n, i in enumerate((image, dimg)):
            tar = str(WORK / f"image-{n}.tar")
            plat = sh("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", i).strip()
            sh("docker", "save", "--platform", plat, "-o", tar, i)
            sh("kind", "load", "image-archive", "--name", CLUSTER, tar)
        sh("kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "create", "ns", NS)
        kc("apply", "-f", "-", input=manifests(pw, image, sync_pw))
        kc("rollout", "status", "deploy/ch", "--timeout=180s")
        kube = ["kubectl", "--kubeconfig", KC, "--context", f"kind-{CLUSTER}", "-n", NS, "exec", "deploy/ch", "--"]
        code, log = chart_schema.make_tables_kube(kube, root, "otel_writer")
        check(code == 0, f"the schema Job's script made the collector tables ({log.strip()[-200:]})")
        schema = next(d["data"] for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
        ch(next(v for k, v in schema.items() if k.endswith("table-krateo_maintenance_windows.sql")).strip().rstrip(";"))
        ch(f"CREATE USER maintenance_sync IDENTIFIED BY '{sync_pw}'")
        ch("GRANT SELECT, INSERT ON default.krateo_maintenance_windows TO maintenance_sync")
        kc("apply", "-f", "-", input=CRD)
        kc("wait", "--for=condition=Established", "crd/compositiondefinitions.core.krateo.io", "crd/maintenancewindows.observability.krateo.io", "--timeout=60s")
        sh("helm", "--kubeconfig", KC, "--kube-context", f"kind-{CLUSTER}", "-n", NS, "install", DEPL, str(root / DEPL_CHART))
        collector = kc("get", "deploy", "-l", f"app.kubernetes.io/instance={DEPL}", "-o", "name").strip()
        kc("rollout", "status", collector, "--timeout=240s")
        kc("apply", "-f", "-", input=yaml.safe_dump_all(objects))
        run = {"measure": lambda: measure(spec, MINUTES, 6 * step), "stopped": lambda: stopped(spec, collector),
               "cronjob": lambda: cronjob_faults(spec, any_event), "change": lambda: change(root, objects, spec, first, step, sync_pw)}
        ran = []
        for name in selected:
            if name in ("stopped", "cronjob") and json.loads(kc("get", "cronjob", CRON, "-o", "json"))["spec"]["schedule"] != FAST:
                kc("patch", "cronjob", CRON, "--type=merge", "-p", json.dumps({"spec": {"schedule": FAST}}))
            before = CHECKED[0]
            run[name]()
            if CHECKED[0] > before:
                ran.append(name)
        check(bool(ran) and ran == list(selected), f"every selected part checked something: {ran} of {list(selected)}")
    finally:
        if FAILS:
            print(kc("get", "pods,jobs,cronjobs", "-o", "wide", check=False)[-3000:])
            print(kc("logs", "-l", f"app.kubernetes.io/instance={DEPL}", "--tail=40", check=False)[-4000:])
        print(f"{len(FAILS)} failure(s)", flush=True)
        if not keep:
            sh("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC, check=False)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
