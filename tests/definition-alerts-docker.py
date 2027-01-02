#!/usr/bin/env python3
"""The three CompositionDefinition alerts: the rendered Alerts, and their where run in ClickHouse.

  sre-krateo-definition-not-ready          a Ready whose status is not True and whose (status, reason) is
                                           not a converging or unevaluated pair: any row in a 15m window
  sre-krateo-definition-stuck-converging   generation != observedGeneration on the same definition in
                                           at least 6 of the last 35 minutes' pulls, and equal in none

otel-collector-deployment reads every CompositionDefinition every 5 minutes (k8sobjects/definitions)
and writes one otel_logs row each, telemetry.source = 'k8s-objects', Body the object trimmed to
metadata.name, namespace, generation and status.observedGeneration, conditions.

1. Render. charts/krateo-observability's Alerts: where, threshold, thresholdType, interval, no groupBy
   or metricRef (alert-provider refuses groupBy on a log alert), a runbook HyperDX takes.

2. Run. A throwaway ClickHouse of the version a production cluster runs, otel_logs from a production cluster's own DDL
   (tests/fixtures/otel_logs.sql), synthetic rows shaped like the receiver's, dated from now() because
   the stuck alert reads now(). Each case is its own table state. An alert FIRES when the rendered
   where counts at least `threshold` rows in the last 15 minutes: `above` is count >= threshold
   (HyperDX checkAlerts doesExceedThreshold), the window is the alert's interval.

   not Ready
     (a) a Ready=False ValuesSchemaMissing row fires; so does each of the six reasons failed at
         core-provider 2.13.136; one pull alone (1 row) fires, as do two and three
     (b) a Ready=False or Unknown reason no table lists fires; so does a listed reason under another
         status (Creating Unknown, Available False); a Ready=True with a reason no table lists does not
     (c) the pairs Creating and Deleting (False) and NotObserved (Unknown), and Available, ScaledToZero
         and UpdateWithheldByPolicy (True), do not
     (d) a Ready=True row does not, with other conditions False beside it
     controls  the same failed Ready under telemetry.source 'k8s-events' and '', and another resource,
               do not fire
   stuck
     (e) 30 minutes of generation != observedGeneration fires, 10 minutes does not; 30 minutes with a
         missed pull fires; equal at the latest pull does not; a rolling set of definitions each
         unequal for one pull does not; no observedGeneration does not; one definition's stuck rows
         do not carry another's
   converging too long (sre-krateo-definition-converging-too-long; bounds from
         defaultAlerts.definitionConvergenceBounds: Creating 30m, Deleting 120m, NotObserved 15m)
     (f) Creating since 31 minutes fires, since 29 and 10 do not; Deleting since 121 fires, since 119
         and 10 do not; NotObserved (Unknown) since 16 fires, since 5 does not
         a wrong status for the reason, a healthy reason, a failed reason and another source do not
         never both: Creating for 40 minutes with generation = observedGeneration is this alert's and
         not the stuck alert's; with generation lagging for 30 minutes it is the stuck alert's and not
         this one's
         one place: raising Creating's bound in the values changes that term of the where and no other
   paused (0.1.93)
     (p) for each of the three alerts: Synced False ReconcilePaused beside a failed Ready, a lagging generation held
         30 minutes, or Creating past its bound does not fire; the same with Ready Unknown ReconcilePaused
         (core-provider 2.13.164) does not; the identical rows without the pause condition fire (control); a
         Synced False with another reason, Synced True ReconcilePaused, Ready False ReconcilePaused and
         ReconcileGracefullyPaused are not witnesses; unpause: 30 minutes of paused unequal rows then 1 unpaused
         unequal row does not fire the stuck alert, and 6 unpaused ones do
   waiting for its controller (0.1.128: sre-krateo-definition-waiting-for-controller, status.scaleToZero.waitingSince of
         core-provider 2.13.193; the newest reading of a definition, at most 11 minutes old, with the wait more than
         10 minutes before the reading, and a Ready that sre-krateo-definition-not-ready does not fire on)
     (r) each half against its control: waiting for 12 minutes under Ready True ScaledToZero fires, 8 minutes does not (the age half);
         the same 12 minutes under Ready False ControllerNotRunning does not fire this one and fires the not-ready alert (the Ready
         half, never both: for every reason of the table exactly one of the two alerts, or neither, fires); a missing key, an empty
         string, text that is not whole-second UTC RFC 3339, a value after the reading and an empty scaleToZero object do not fire;
         the newest reading wins (an older waiting row under a newer row without the wait does not fire; an older row without it under
         a newer waiting row fires); a reading 13 minutes old does not fire (a pull that stopped, a definition deleted since) and one
         6 minutes old does; several definitions with one waiting fire and the others do not mask it; a paused definition does not fire;
         another source and another resource do not; the same waiting row without the key's pull (the old collector) is silent;
         the failed-Ready term is byte for byte the not-ready alert's; the runbook's first query runs and names the definition
   leak  every other Alert's where (both tiers), over the rows of 79 definitions (some failed), counts 0
         (but the ones that count every row, `where: ''`)
   runbooks  both runbooks' first query runs and names the definition
   snowplow err (the extended sre-rbac-denied-burst and sre-upstream-timeouts, which also read snowplow's
         error-log shape: `err` an OBJECT {status, reason, msg_sha256, service_accounts} for an apiserver
         Status, a string for its own faults)
     (g) an object with status 403 fires the first and not the second; 504 and 429 fire the second and not
         the first; the own-fault string "context deadline exceeded" is not the object arm's but the
         timeouts' text arm still counts it; an object with status 200 or 404, a non-snowplow line with the
         same object, an old-key line, a top-level status and another telemetry.source fire neither; with the
         object arm removed the 403, 504 and 429 lines fire nothing (the arm is what counts them)

   snowplow work_origin (0.1.75: sre-rbac-denied-burst counts denied USER requests only)
     (i) (a) customer 403s count in the rbac rule, with sa_dial absent, false or true; (b)(c) 403s from refresher,
         cohort-seed and the other background origins count in no rule, with sa_dial absent, false or true (they are
         snowplow's per-identity re-check denials, by design); (e) other statuses count in neither (504 and 429 stay
         the timeouts rule's); (f) control: the 0.1.74 where counted the background rows

   snowplow err.deny_by (0.1.76: the extended sre-snowplow-credential-refused, snowplow's own credential refused)
     (j) deny_by apiserver with status 403 or 401 from refresher, cohort-seed and prewarm-reseed counts; deny_by
         snowplow, a missing deny_by (a pre-1.12.91 line), work_origin customer with deny_by apiserver (it counts in
         the rbac rule instead: both are asserted), other statuses, another service and another telemetry.source do
         not (no other rule counts the background lines); the threshold is above 1 (>=: one line); the runbook query runs and
         prints no error text

   maintenance window left open (0.1.121: sre-maintenance-window-open-too-long, read from krateo_maintenance_windows)
     (m) an open window started 30 hours ago fires, one started 2 hours ago does not; a window with its end in the
         past, a deleted one (the latest row of a uid wins) and one whose latest row has an end do not; an end still
         ahead of a window that started 30 hours ago fires (it is active past the limit); a window planned for the
         future does not; a window declared late (started 30 hours ago, no end) fires; two windows, one old, fires;
         no windows, and no container-log row at all, do not; the hours are a value (48: 30 hours does not fire, 50 does);
         the render is gated on maintenanceSync and the schema applier, and the value has a minimum of 1

   composition observe failures (0.1.74: sre-krateo-composition-observe-failure took the
         CannotObserveExternalResource arm out of sre-krateo-composition-reconcile-error, which never matched it:
         the arm sat in a clause that requires telemetry.source = '', and every such row carries 'k8s-events')
     (h) 4 events for one object fire the new Alert (more than its threshold of 3); 3 do not; the same events under
         telemetry.source '' , type DELETED, or another reason do not; the reconcile-error Alert counts none of the
         events, and still counts a "Reconciler error" line exactly as before; the old where (with the arm) counted
         no k8s-events row either (control); the runbook's query names the object

Run: python3 tests/definition-alerts-docker.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import line_source  # noqa: E402

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
SCHEMA = "charts/krateo-observability/files/clickhouse-schema.yaml"
MAINT = "sre-maintenance-window-open-too-long"
CHART = "charts/krateo-observability"
EVENTS = "sre-kubernetes-events-missing"
NOT_READY = "sre-krateo-definition-not-ready"
STUCK = "sre-krateo-definition-stuck-converging"
TOO_LONG = "sre-krateo-definition-converging-too-long"
WAITING = "sre-krateo-definition-waiting-for-controller"
NS = "krateo-system"
WINDOW = "INTERVAL 15 MINUTE"
# 2026-11-28: the render with the extended tier has 30 log Alerts other than these three;
# fewer means the render lost its alerts and the leak case examined nothing.
MIN_LEAK_ALERTS = 24
FAILED_AT_2_13_136 = ("Unavailable", "RemoteChartUnreachable", "SchemaDefaultContradiction",
                      "ValuesSchemaMissing", "DerivedNameTooLong", "CreateWithheldByPolicy")
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root, *extra):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", NS, *extra],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert"]
    return {d["metadata"]["name"]: d["spec"] for d in docs}


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    # without data the statement goes in the body: ClickHouse refuses a field of the address longer than 128 KiB, and an INSERT with its rows can be longer
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"session_timezone": "UTC", **({"query": sql} if data is not None else {})})
    req = urllib.request.Request(url, data=(sql if data is None else data).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode()[:600])


def cond(ctype, status, reason, message=""):
    c = {"type": ctype, "status": status, "reason": reason, "lastTransitionTime": "2026-11-28T10:00:00Z"}
    if message:
        c["message"] = message
    return c


def row(ts, name, conditions, generation=1, observed=1, source="k8s-objects", resource="compositiondefinitions", scale_to_zero=None):
    """What the receiver and its transform write for one CompositionDefinition at one pull."""
    status = {"conditions": conditions}
    if observed is not None:
        status["observedGeneration"] = observed
    if scale_to_zero is not None:
        status["scaleToZero"] = scale_to_zero
    res = {"k8s.namespace.name": NS}
    if source is not None:
        res["telemetry.source"] = source
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": "", "SeverityText": "",
            "Body": json.dumps({"metadata": {"name": name, "namespace": NS, "generation": generation}, "status": status}),
            "ResourceAttributes": res, "LogAttributes": {"k8s.resource.name": resource}}


def ready(status, reason):
    return [cond("Ready", status, reason), cond("Synced", "True", "ReconcileSuccess")]


def ready_since(status, reason, now, minutes):
    """Ready in `reason` since `minutes` before now, by the condition's own lastTransitionTime."""
    c = cond("Ready", status, reason)
    c["lastTransitionTime"] = (now - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [c, cond("Synced", "True", "ReconcileSuccess")]


# Snowplow's error-log shape (krateo-platformops/snowplow, go/snowplow/docs/architecture/observability.md,
# "err" section, and internal/redact/upstream_err_1684_test.go, internal/cache/stage_error_sink_upstream_1688_test.go).
# The first line is the document's own sample, verbatim. The status/reason/digest of the others follow the
# same four-field group; the own-fault string is the document's `"err":"context deadline exceeded"`.
SNOWPLOW_403 = ('{"time":"2026-12-01T09:14:07.512+01:00","level":"WARN","msg":"debug.authz.unavailable",'
                '"reason":"review_unavailable","path":"/debug/vars","err":{"status":403,"reason":"Forbidden",'
                '"msg_sha256":"3f7a91c04b2e","service_accounts":"system:serviceaccount:krateo-system:snowplow"}}')
RBAC, TIMEOUTS = "sre-rbac-denied-burst", "sre-upstream-timeouts"
# 0.1.74's arm counted every snowplow 403 object; 0.1.75's counts only a real user's (work_origin customer).
OBJECT_ARM_RBAC_074 = ("(ServiceName = 'snowplow' AND JSONType(Body, 'err') = 'Object' "
                       "AND JSONExtractInt(Body, 'err', 'status') = 403)")
OBJECT_ARM_RBAC = ("(ServiceName = 'snowplow' AND JSONType(Body, 'err') = 'Object' "
                   "AND JSONExtractInt(Body, 'err', 'status') = 403 AND JSONExtractString(Body, 'work_origin') = 'customer')")
OBJECT_ARM_TIMEOUTS = ("(ServiceName = 'snowplow' AND JSONType(Body, 'err') = 'Object' "
                       "AND JSONExtractInt(Body, 'err', 'status') IN (504, 429))")


def snowplow_status(status, reason, **top):
    """SNOWPLOW_403 with the group's status and reason replaced (same keys, same order)."""
    line = json.loads(SNOWPLOW_403)
    line["err"] = {"status": status, "reason": reason, "msg_sha256": "3f7a91c04b2e",
                   "service_accounts": "system:serviceaccount:krateo-system:snowplow"}
    return {**line, **top}


def snowplow_line(origin, status=403, sa_dial=None, reason="Forbidden"):
    """A snowplow failure line as it is written: work_origin stamped at the driver's root, sa_dial a JSON boolean
    that is absent unless snowplow dialled with its own service account. The error text is never on the line, only
    a msg_sha256."""
    line = {"time": "2026-12-01T09:14:07.512+01:00", "level": "WARN", "msg": "restaction failed", "work_origin": origin,
            "traceId": "4bf92f3577b34da6a3ce929d0e0e4736", "name": "widgets", "restaction_namespace": "krateo-system",
            "restaction_name": "widgets-list", "host": "snowplow.krateo-system.svc", "path": "/call", "dispatch": "list"}
    if sa_dial is not None:
        line["sa_dial"] = sa_dial
    line["err"] = {"status": status, "reason": reason, "msg_sha256": "3f7a91c04b2e"}
    return line


def log_row(ts, body, service="snowplow", source=""):
    """A container line as filelog writes it: the JSON line in Body, the Deployment as ServiceName."""
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service,
            "SeverityText": "", "Body": body if isinstance(body, str) else json.dumps(body),
            "ResourceAttributes": {"telemetry.source": source, "k8s.deployment.name": service,
                                   "k8s.namespace.name": NS, "service.name": service,
                                   **({} if source else {"k8s.container.name": line_source.container(service)})},
            "LogAttributes": {}}


def pulls(now, minutes, every=5, skip=()):
    """Pull instants over the last `minutes`, 5 minutes apart, the latest 2.5 minutes ago."""
    out, k = [], 0
    while k * every <= minutes:
        if k not in skip:
            out.append(now - dt.timedelta(minutes=2.5 + every * k))
        k += 1
    return out


class DB:
    def __init__(self, root):
        self.root = root
        self.ddl = (root / DDL).read_text()
        self.port = free_port()
        self.name = f"definition-alerts-test-{self.port}"

    def __enter__(self):
        subprocess.run(["docker", "run", "-d", "--name", self.name, "-p", f"127.0.0.1:{self.port}:8123",
                        "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
        for _ in range(90):
            try:
                if ch(self.port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            raise SystemExit("ClickHouse never answered")
        ch(self.port, self.ddl)
        # a log alert's where may read another table (the collector loss alerts read otel_metrics_sum, the queue alert otel_metrics_gauge): empty ones, so they count 0
        ch(self.port, "CREATE TABLE otel_metrics_sum (ResourceAttributes Map(LowCardinality(String), String), ScopeName String, ServiceName LowCardinality(String), "
                      "Attributes Map(LowCardinality(String), String), StartTimeUnix DateTime64(9), TimeUnix DateTime64(9), MetricName String, Value Float64) "
                      "ENGINE = MergeTree ORDER BY (ServiceName, MetricName, TimeUnix)")
        # the queue alert reads the gauge table the same way
        ch(self.port, "CREATE TABLE otel_metrics_gauge (ResourceAttributes Map(LowCardinality(String), String), ServiceName LowCardinality(String), "
                      "Attributes Map(LowCardinality(String), String), StartTimeUnix DateTime64(9), TimeUnix DateTime64(9), MetricName String, Value Float64, Flags UInt32) "
                      "ENGINE = MergeTree ORDER BY (ServiceName, MetricName, TimeUnix)")
        # the maintenance alert reads krateo_maintenance_windows and the page alerts read page_check_3: each table's own DDL from the chart's schema file, empty
        for step in yaml.safe_load((self.root / SCHEMA).read_text()):
            if step.get("name") in ("table-krateo_maintenance_windows", "table-page_check_3"):   # page_check_3: the three page alerts read it
                ch(self.port, step["query"])
        return self

    def __exit__(self, *a):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def load(self, rows):
        ch(self.port, "TRUNCATE TABLE otel_logs")
        for i in range(0, len(rows), 20000):
            ch(self.port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows[i:i + 20000]))

    def windows(self, rows):
        ch(self.port, "TRUNCATE TABLE krateo_maintenance_windows")
        if rows:
            ch(self.port, "INSERT INTO krateo_maintenance_windows FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))

    def count(self, where, windowed=True):
        extra = f" AND Timestamp >= now() - {WINDOW}" if windowed else ""
        return int(ch(self.port, f"SELECT count() FROM otel_logs WHERE ({where}){extra}").strip())


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = render(root)
    everything = render(root, "--set", "defaultAlerts.extended=true")   # the leak case reads both tiers
    specs = {n: alerts.get(n) for n in (NOT_READY, STUCK, TOO_LONG, WAITING)}
    for n, want in ((NOT_READY, {"threshold": 1, "thresholdType": "above", "interval": "15m"}),
                    (STUCK, {"threshold": 1, "thresholdType": "above", "interval": "15m"}),
                    (TOO_LONG, {"threshold": 1, "thresholdType": "above", "interval": "15m"}),
                    (WAITING, {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "High"})):
        spec = specs[n]
        check(spec is not None, f"{n} renders with the default values")
        if spec is None:
            continue
        for k, v in want.items():
            check(spec.get(k) == v, f"{n}: spec.{k} = {spec.get(k)!r}, want {v!r}")
        check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "source")),
              f"{n}: a log count (no groupBy, metricRef, aggregation or source)")
        rb = spec.get("runbook", "")
        check(bool(rb) and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb)
              and len(spec.get("description", "")) + 2 + len(rb) <= 4096, f"{n}: runbook is set and HyperDX-safe ({len(rb)} characters)")
        check("telemetry.source'] = 'k8s-objects'" in spec["where"] and "k8s-events" not in spec["where"],
              f"{n}: selects its rows by telemetry.source = 'k8s-objects'")
    if not all(specs.values()):
        print(f"\n{FAILS} failure(s)")
        sys.exit(1)
    nr, st, tl = specs[NOT_READY]["where"], specs[STUCK]["where"], specs[TOO_LONG]["where"]
    # One place: the bound is a value, and the where follows it, one term only.
    moved = render(root, "--set", "defaultAlerts.definitionConvergenceBounds.Creating.minutes=45")[TOO_LONG]["where"]
    check(tl.count("INTERVAL 30 MINUTE") == 1 and moved == tl.replace("INTERVAL 30 MINUTE", "INTERVAL 45 MINUTE"),
          "(f) the Creating bound is a value: 30 to 45 changes that term of the where and no other")
    check(all(f"= '{r}' AND" in tl for r in ("Creating", "Deleting", "NotObserved")) and "INTERVAL 120 MINUTE" in tl
          and "INTERVAL 15 MINUTE" in tl, "(f) the where has a term for Creating, Deleting and NotObserved at 30, 120 and 15 minutes")
    thr = specs[NOT_READY]["threshold"]
    with DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        three = pulls(now, 10)            # 3 pulls in the last 12.5 minutes
        check(len(three) == 3, f"3 pulls in 10 minutes ({len(three)})")

        def fires_nr(rows, label, want, name=NOT_READY):
            db.load(rows)
            n = db.count(nr)
            check((n >= thr) == want, f"{label}: {n} rows, {'fires' if n >= thr else 'does not fire'}"
                  + ("" if (n >= thr) == want else f", want {'fires' if want else 'silent'}"))

        # (a) the six failed reasons, one definition, three pulls
        for r in FAILED_AT_2_13_136:
            fires_nr([row(t, "alpha", ready("False", r)) for t in three], f"(a) Ready=False {r}, 3 pulls", True)
        fires_nr([row(three[0], "alpha", ready("False", "ValuesSchemaMissing"))], "(a) ValuesSchemaMissing, 1 pull only", True)
        fires_nr([row(t, "alpha", ready("False", "ValuesSchemaMissing")) for t in three[:2]], "(a) ValuesSchemaMissing, 2 pulls", True)
        fires_nr([row(three[0], "alpha", ready("False", "Unavailable")), row(three[0], "beta", ready("False", "Unavailable"))],
                 "(a) two definitions failed at one pull", True)
        fires_nr([row(three[0], "alpha", ready("False", "Unavailable"))], "(a) Unavailable, 1 pull only", True)
        # (b) an unrecognised reason
        fires_nr([row(t, "alpha", ready("False", "SomeReasonAddedIn2_14")) for t in three], "(b) Ready=False, a reason no table lists", True)
        fires_nr([row(t, "alpha", ready("Unknown", "SomeReasonAddedIn2_14")) for t in three], "(b) Ready=Unknown, a reason no table lists", True)
        fires_nr([row(t, "alpha", ready("True", "SomeReasonAddedIn2_14")) for t in three], "(b) Ready=True, a reason no table lists", False)
        fires_nr([row(t, "alpha", ready("Unknown", "Creating")) for t in three], "(b) Creating under status Unknown (a pair the table does not list)", True)
        fires_nr([row(t, "alpha", ready("False", "Available")) for t in three], "(b) Available under status False (a pair the table does not list)", True)
        # (c) not failing
        for status, r in (("False", "Creating"), ("False", "Deleting"), ("Unknown", "NotObserved"),
                          ("True", "Available"), ("True", "ScaledToZero"), ("True", "UpdateWithheldByPolicy")):
            fires_nr([row(t, "alpha", ready(status, r)) for t in three], f"(c) Ready={status} {r}, 3 pulls", False)
        # (d) Ready=True with the other conditions failed
        beside = [cond("Ready", "True", "Available"), cond("Synced", "False", "ReconcileError"),
                  cond("SchemaFullyEnforced", "False", "ConstraintsNotEnforced"), cond("ControllerActive", "False", "Unavailable")]
        fires_nr([row(t, "alpha", beside) for t in three], "(d) Ready=True beside Synced, SchemaFullyEnforced and ControllerActive False", False)
        # controls
        failed = ready("False", "ValuesSchemaMissing")
        fires_nr([row(t, "alpha", failed, source="k8s-events") for t in three], "control: the failed Ready under telemetry.source 'k8s-events'", False)
        fires_nr([row(t, "alpha", failed, source="") for t in three], "control: the failed Ready under telemetry.source ''", False)
        fires_nr([row(t, "alpha", failed, source=None) for t in three], "control: the failed Ready with no telemetry.source", False)
        fires_nr([row(t, "alpha", failed, resource="events") for t in three], "control: another k8s.resource.name", False)
        fires_nr([row(now - dt.timedelta(minutes=40 + 5 * k), "alpha", failed) for k in range(3)],
                 "a failed Ready more than 15 minutes ago is outside the window", False)

        # (e) stuck
        def stuck_case(rows, label, want):
            db.load(rows)
            n = db.count(st)
            check((n >= 1) == want, f"{label}: {n} rows, {'fires' if n else 'does not fire'}"
                  + ("" if (n >= 1) == want else f", want {'fires' if want else 'silent'}"))

        ok = ready("True", "Available")
        unequal = lambda ts, name="alpha": row(ts, name, ok, generation=3, observed=2)
        stuck_case([unequal(t) for t in pulls(now, 30)], "(e) generation 3 != observed 2 for 30 minutes (7 pulls)", True)
        stuck_case([unequal(t) for t in pulls(now, 10)], "(e) the same for 10 minutes (3 pulls)", False)
        stuck_case([unequal(t) for t in pulls(now, 25)], "(e) the same for 25 minutes (6 pulls)", True)
        stuck_case([unequal(t) for t in pulls(now, 20)], "(e) the same for 20 minutes (5 pulls)", False)
        stuck_case([unequal(t) for t in pulls(now, 30, skip=(3,))], "(e) 30 minutes with one pull missed", True)
        stuck_case([unequal(t) for t in pulls(now, 30, skip=(2, 3))], "(e) 30 minutes with two pulls missed", False)
        ts = pulls(now, 30)
        stuck_case([unequal(t) for t in ts[1:]] + [row(ts[0], "alpha", ok, generation=3, observed=3)],
                   "(e) 30 minutes unequal, equal at the latest pull (recovered)", False)
        stuck_case([row(t, "alpha", ok, generation=3, observed=3 if t == ts[4] else 2) for t in ts],
                   "(e) 30 minutes unequal with one equal pull in the middle", False)
        rolling = [unequal(t, f"roll-{i}") for i, t in enumerate(pulls(now, 30)) if True]
        stuck_case(rolling, "(e) seven definitions each unequal for one pull, one after another", False)
        stuck_case([row(t, "alpha", ok, generation=3, observed=None) for t in pulls(now, 30)], "(e) no status.observedGeneration at all: not assessable", False)
        ts30 = pulls(now, 30)
        stuck_case([unequal(t) if k not in (0, 1) else row(t, "alpha", ok, generation=3, observed=None) for k, t in enumerate(ts30)],
                   "(e) 5 pulls unequal and the 2 latest with no observedGeneration: absent rows count as neither", False)
        stuck_case([unequal(t) if k != 0 else row(t, "alpha", ok, generation=3, observed=None) for k, t in enumerate(ts30)],
                   "(e) 6 pulls unequal and the latest with no observedGeneration: one absent pull is tolerated like a missed one", True)
        stuck_case([row(t, "alpha", ok, generation=3, observed=None) if k < 6 else unequal(t) for k, t in enumerate(ts30)]
                   + [row(ts30[0], "beta", ok, generation=1, observed=None)],
                   "(e) absent in 6 of 7 pulls, another definition with none", False)
        stuck_case([row(t, "alpha", ok, generation=1, observed=1) for t in pulls(now, 30)], "(e) generation = observedGeneration", False)
        stuck_case([unequal(t, "alpha") for t in pulls(now, 10)] + [row(t, "beta", ok) for t in pulls(now, 30)],
                   "(e) one definition unequal for 10 minutes beside one equal for 30", False)
        mixed = [unequal(t, "alpha") for t in pulls(now, 30)] + [unequal(t, "beta") for t in pulls(now, 10)]
        db.load(mixed)
        names = ch(db.port, f"SELECT DISTINCT JSONExtractString(Body, 'metadata', 'name') FROM otel_logs WHERE ({st}) AND Timestamp >= now() - {WINDOW}").split()
        check(names == ["alpha"], f"(e) alpha unequal for 30 minutes and beta for 10: only {names} counted")
        stuck_case([unequal(t, "alpha") for t in pulls(now, 30)] , "(e) a Ready=True definition stuck behind its generation", True)
        stuck_case([row(t, "alpha", ready("False", "Creating"), generation=2, observed=1) for t in pulls(now, 30)], "(e) stuck while Creating", True)
        stuck_case([row(t, "alpha", ready("False", "Creating"), generation=2, observed=1, source="k8s-events") for t in pulls(now, 30)], "control: stuck rows under 'k8s-events'", False)

        # (f) converging too long
        def tl_case(rows, label, want, window_where=tl):
            db.load(rows)
            n = db.count(window_where)
            check((n >= 1) == want, f"{label}: {n} rows, {'fires' if n else 'does not fire'}"
                  + ("" if (n >= 1) == want else f", want {'fires' if want else 'silent'}"))

        def held(status, reason, minutes, **kw):
            return [row(t, "alpha", ready_since(status, reason, now, minutes), **kw) for t in pulls(now, 10)]

        for status, reason, over, under in (("False", "Creating", 31, 10), ("False", "Deleting", 121, 10),
                                            ("Unknown", "NotObserved", 16, 5)):
            tl_case(held(status, reason, over), f"(f) Ready={status} {reason} since {over} minutes", True)
            tl_case(held(status, reason, under), f"(f) Ready={status} {reason} since {under} minutes", False)
        tl_case(held("False", "Creating", 29), "(f) Creating since 29 minutes (bound 30)", False)
        tl_case(held("False", "Deleting", 119), "(f) Deleting since 119 minutes (bound 120)", False)
        tl_case(held("Unknown", "NotObserved", 14), "(f) NotObserved since 14 minutes (bound 15)", False)
        tl_case(held("True", "Creating", 300), "(f) Creating with status True, long", False)
        tl_case(held("Unknown", "Creating", 300), "(f) Creating with status Unknown, long", False)
        tl_case(held("False", "NotObserved", 300), "(f) NotObserved with status False, long", False)
        tl_case(held("True", "Available", 5000), "(f) Ready=True Available since 5000 minutes", False)
        tl_case(held("False", "ValuesSchemaMissing", 5000), "(f) a failed reason since 5000 minutes (the not-Ready alert's)", False)
        tl_case(held("False", "Creating", 300, source="k8s-events"), "(f) control: Creating since 300 minutes under 'k8s-events'", False)
        tl_case([row(t, "alpha", [dict(cond("Ready", "False", "Creating"), lastTransitionTime="not a time")]) for t in pulls(now, 10)],
                "(f) an unparseable lastTransitionTime", False)
        # Never both: the same definition, Creating 40 minutes.
        agree = [row(t, "alpha", ready_since("False", "Creating", now, 40), generation=2, observed=2) for t in pulls(now, 30)]
        db.load(agree)
        a, b = db.count(tl), db.count(st)
        check(a >= 1 and b == 0, f"(f) Creating 40 minutes, generation = observedGeneration: converging-too-long {a} rows, stuck {b}")
        lag = [row(t, "alpha", ready_since("False", "Creating", now, 40), generation=3, observed=2) for t in pulls(now, 30)]
        db.load(lag)
        a, b = db.count(tl), db.count(st)
        check(a == 0 and b >= 1, f"(f) Creating 40 minutes, generation lagging for 30: converging-too-long {a} rows, stuck {b}")
        # Neither pair fires on one definition's rows twice over: every case above, and the other
        # alerts, count a definition's row in one alert only.
        db.load(agree)
        check(db.count(nr) == 0, "(f) the not-Ready alert does not count a Creating definition either")

        # (p) paused (0.1.93): a paused definition pages nothing from the three alerts. The witness is a
        # condition (Synced, False, ReconcilePaused) (provider-runtime's reconciler, every paused pass on every
        # version, Ready as it was) or (Ready, Unknown, ReconcilePaused) (provider-runtime v1.31.0+, from
        # core-provider 2.13.164, spec change pending), exactly those two triples.
        def paused_now(ready_conds):          # Ready as it was, Synced False ReconcilePaused
            return ready_conds[:1] + [cond("Synced", "False", "ReconcilePaused")]

        def paused_164(since=None):           # 2.13.164+: Ready Unknown ReconcilePaused (a spec change is pending)
            c = cond("Ready", "Unknown", "ReconcilePaused")
            if since is not None:
                c["lastTransitionTime"] = (now - dt.timedelta(minutes=since)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return [c, cond("Synced", "False", "ReconcilePaused")]

        def verdict(rows, alert_where, label, want):
            db.load(rows)
            n = db.count(alert_where)
            check((n >= 1) == want, f"(p) {label}: {n} rows, {'fires' if n else 'does not fire'}"
                  + ("" if (n >= 1) == want else f", want {'fires' if want else 'silent'}"))

        failed_ready = ready("False", "ValuesSchemaMissing")
        # not Ready
        verdict([row(t, "alpha", paused_now(failed_ready)) for t in three], nr, "not-Ready: failed Ready, Synced False ReconcilePaused", False)
        verdict([row(t, "alpha", paused_164()) for t in three], nr, "not-Ready: Ready Unknown ReconcilePaused (2.13.164)", False)
        verdict([row(t, "alpha", failed_ready) for t in three], nr, "not-Ready control: the same failed Ready without the pause condition", True)
        verdict([row(t, "alpha", [cond("Ready", "Unknown", "SomethingElse"), cond("Synced", "False", "ReconcilePaused")]) for t in three], nr,
                "not-Ready: an unlisted Ready Unknown beside the Synced witness is still paused", False)
        verdict([row(t, "alpha", [cond("Ready", "Unknown", "SomethingElse")]) for t in three], nr, "not-Ready control: Ready Unknown with another reason fires", True)
        verdict([row(t, "alpha", failed_ready[:1] + [cond("Synced", "False", "ReconcileError")]) for t in three], nr, "not-Ready: Synced False with another reason is not a pause", True)
        verdict([row(t, "alpha", failed_ready[:1] + [cond("Synced", "True", "ReconcilePaused")]) for t in three], nr, "not-Ready: Synced True ReconcilePaused is not a pause", True)
        verdict([row(t, "alpha", [cond("Ready", "False", "ReconcilePaused"), cond("Synced", "True", "ReconcileSuccess")]) for t in three], nr, "not-Ready: Ready False ReconcilePaused is not the witness", True)
        verdict([row(t, "alpha", failed_ready[:1] + [cond("Synced", "False", "ReconcileGracefullyPaused")]) for t in three], nr, "not-Ready: ReconcileGracefullyPaused is not a definition witness", True)
        verdict([row(t, "alpha", paused_now(failed_ready)) for t in three] + [row(t, "beta", failed_ready) for t in three], nr, "not-Ready: a paused definition beside an unpaused failed one", True)
        # stuck
        verdict([row(t, "alpha", paused_now(failed_ready), generation=3, observed=2) for t in pulls(now, 30)], st, "stuck: generation != observedGeneration for 30 minutes, Synced False ReconcilePaused", False)
        verdict([row(t, "alpha", paused_164(), generation=3, observed=2) for t in pulls(now, 30)], st, "stuck: the same with Ready Unknown ReconcilePaused (2.13.164)", False)
        verdict([row(t, "alpha", failed_ready, generation=3, observed=2) for t in pulls(now, 30)], st, "stuck control: the identical rows without the pause condition", True)
        ts = pulls(now, 30)
        verdict([row(t, "alpha", paused_now(ok), generation=3, observed=2) for t in ts[1:]] + [row(ts[0], "alpha", ok, generation=3, observed=2)], st,
                "stuck unpause: 30 minutes paused unequal, then 1 unpaused unequal pull", False)
        verdict([row(t, "alpha", paused_164(), generation=3, observed=2) for t in ts[1:]] + [row(ts[0], "alpha", ok, generation=3, observed=2)], st,
                "stuck unpause: the same paused with the 2.13.164 witness", False)
        verdict([row(t, "alpha", paused_now(ok), generation=3, observed=2) for t in ts[6:]] + [row(t, "alpha", ok, generation=3, observed=2) for t in ts[:6]], st,
                "stuck unpause control: 6 unpaused unequal pulls (25 minutes) after the pause fire", True)
        verdict([row(t, "alpha", paused_now(ok), generation=3, observed=2) for t in ts] + [row(t, "beta", ok, generation=3, observed=2) for t in ts], st,
                "stuck: a paused definition beside an unpaused one, the unpaused one fires", True)
        db.load([row(t, "alpha", paused_now(ok), generation=3, observed=2) for t in ts] + [row(t, "beta", ok, generation=3, observed=2) for t in ts])
        names = ch(db.port, f"SELECT DISTINCT JSONExtractString(Body, 'metadata', 'name') FROM otel_logs WHERE ({st}) AND Timestamp >= now() - {WINDOW}").split()
        check(names == ["beta"], f"(p) stuck: only the unpaused definition is counted ({names})")
        # converging too long
        verdict([row(t, "alpha", paused_now(ready_since("False", "Creating", now, 40))) for t in pulls(now, 10)], tl, "converging: Creating since 40 minutes, Synced False ReconcilePaused", False)
        verdict([row(t, "alpha", paused_164(40)) for t in pulls(now, 10)], tl, "converging: Ready Unknown ReconcilePaused since 40 minutes (2.13.164)", False)
        verdict([row(t, "alpha", ready_since("Unknown", "NotObserved", now, 40)[:1] + [cond("Ready", "Unknown", "ReconcilePaused")]) for t in pulls(now, 10)], tl,
                "converging: NotObserved since 40 minutes beside a Ready Unknown ReconcilePaused (the second triple alone silences)", False)
        verdict([row(t, "alpha", ready_since("False", "Creating", now, 40)) for t in pulls(now, 10)], tl, "converging control: the identical Creating rows without the pause condition", True)
        verdict([row(t, "alpha", ready_since("Unknown", "NotObserved", now, 40)) for t in pulls(now, 10)], tl, "converging control: NotObserved since 40 minutes without the pause condition", True)
        verdict([row(t, "alpha", paused_now(ready_since("False", "Deleting", now, 200))) for t in pulls(now, 10)], tl, "converging: Deleting since 200 minutes, paused", False)

        # (r) waiting for its controller: each half of the condition against its control
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)   # fresh: the cases above took a while and these read now()
        ww = specs[WAITING]["where"]
        iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        t0 = now - dt.timedelta(minutes=2.5)        # the newest pull
        wthr = specs[WAITING]["threshold"]

        def wait_row(t, minutes, conds=None, name="alpha", **kw):
            """A reading at t whose waitingSince is `minutes` before that reading."""
            return row(t, name, conds if conds is not None else ready("True", "ScaledToZero"),
                       scale_to_zero={"waitingSince": iso(t - dt.timedelta(minutes=minutes))}, **kw)

        def wfires(label, rows, want, where=None):
            db.load(rows)
            n = db.count(where or ww)
            check((n >= wthr) == want, f"(r) {label}: {n} rows, {'fires' if n >= wthr else 'does not fire'}"
                  + ("" if (n >= wthr) == want else f", want {'fires' if want else 'silent'}"))

        # the age half, and its control
        wfires("waiting 12 minutes before the reading, Ready True ScaledToZero", [wait_row(t0, 12)], True)
        wfires("waiting 9 minutes before the reading", [wait_row(t0, 9)], False)
        wfires("waiting for 2 hours", [wait_row(t0, 120)], True)
        W = now - dt.timedelta(minutes=14)
        wfires("the wait began 14 minutes ago: the newest reading is 11.5 minutes in, the one before 6.5",
               [row(t, "alpha", ready("True", "ScaledToZero"), scale_to_zero={"waitingSince": iso(W)}) for t in (t0, t0 - dt.timedelta(minutes=5))], True)
        wfires("the wait began 9 minutes ago (the newest reading is 6.5 minutes in)",
               [row(t0, "alpha", ready("True", "ScaledToZero"), scale_to_zero={"waitingSince": iso(now - dt.timedelta(minutes=9))})], False)
        # the Ready half, and its control: never both, for every reason
        nrw = specs[NOT_READY]["where"]
        pairs = [("False", r) for r in FAILED_AT_2_13_136 + ("ControllerNotRunning", "ControllerRolloutFailed", "ScaledToZeroUndeclared",
                                                              "ChartUnreadable", "ServedVersionRefused")] \
            + [("False", "SomeReasonAddedIn2_14"), ("Unknown", "SomeReasonAddedIn2_14"), ("Unknown", "Creating"), ("False", "Available")] \
            + [("True", r) for r in ("Available", "ScaledToZero", "UpdateWithheldByPolicy", "SomeReasonAddedIn2_14")] \
            + [("False", "Creating"), ("False", "Deleting"), ("Unknown", "NotObserved")]
        both, neither, only_nr, only_ww = [], [], 0, 0
        for status, reason in pairs:
            db.load([wait_row(t0, 12, ready(status, reason))])
            a, b = db.count(nrw) >= 1, db.count(ww) >= 1
            if a and b:
                both.append((status, reason))
            elif not a and not b:
                neither.append((status, reason))
            only_nr += a and not b
            only_ww += b and not a
        check(not both and not neither, f"(r) {len(pairs)} Ready pairs with a 12-minute wait: never in both alerts, always in one (both {both}, neither {neither})")
        check(only_nr > 0 and only_ww > 0, f"(r) both sides were exercised: {only_nr} pairs are the not-ready alert's, {only_ww} this one's")
        wfires("Ready False ControllerNotRunning, waiting 12 minutes: not this alert's", [wait_row(t0, 12, ready("False", "ControllerNotRunning"))], False)
        db.load([wait_row(t0, 12, ready("False", "ControllerNotRunning"))])
        check(db.count(nrw) >= 1, "(r) control: the same row fires the not-ready alert")
        wfires("no Ready condition at all, waiting 12 minutes", [wait_row(t0, 12, [cond("Synced", "True", "ReconcileSuccess")])], True)
        marker = "arrayExists(c -> JSONExtractString(c, 'type') = 'Ready' AND JSONExtractString(c, 'status') != 'True'"
        term = nrw[nrw.index(marker):]
        check("NOT " + term in ww, "(r) the failed-Ready term is byte for byte the not-ready alert's, negated")
        # the field: missing, unreadable, future
        good = iso(t0 - dt.timedelta(minutes=30))
        for label, stz in (("no scaleToZero key (the collector before 0.3.38 trims it away)", None), ("an empty scaleToZero object", {}),
                           ("an empty waitingSince", {"waitingSince": ""}), ("waitingSince null", {"waitingSince": None}),
                           ("waitingSince a number", {"waitingSince": 1766574000}), ("waitingSince that is not a date", {"waitingSince": "since a while"}),
                           ("waitingSince with a zone offset instead of Z", {"waitingSince": good[:-1] + "+01:00"}),
                           ("waitingSince with fractions of a second", {"waitingSince": good[:-1] + ".123Z"}),
                           ("waitingSince a date without a time", {"waitingSince": good[:10]}),
                           ("waitingSince 5 minutes AFTER the reading", {"waitingSince": iso(t0 + dt.timedelta(minutes=5))}),
                           ("waitingSince 1 second after the reading", {"waitingSince": iso(t0 + dt.timedelta(seconds=1))}),
                           ("waitingSince a day after the reading", {"waitingSince": iso(t0 + dt.timedelta(days=1))})):
            wfires(label, [row(t0, "alpha", ready("True", "ScaledToZero"), scale_to_zero=stz)], False)
        wfires("control: the same row with a readable waitingSince 30 minutes old", [row(t0, "alpha", ready("True", "ScaledToZero"), scale_to_zero={"waitingSince": good})], True)
        wfires("another key under scaleToZero, no waitingSince", [row(t0, "alpha", ready("True", "ScaledToZero"), scale_to_zero={"since": good})], False)
        # the newest reading, a stale reading, a deleted definition
        older = t0 - dt.timedelta(minutes=5)
        wfires("an older waiting row, then a newer row without the wait (the wait ended)", [wait_row(older, 30), row(t0, "alpha", ready("True", "ScaledToZero"))], False)
        wfires("an older row without the wait, then a newer waiting row", [row(older, "alpha", ready("True", "ScaledToZero")), wait_row(t0, 30)], True)
        wfires("an older waiting row, then a newer row with an empty scaleToZero", [wait_row(older, 30), row(t0, "alpha", ready("True", "ScaledToZero"), scale_to_zero={})], False)
        wfires("a waiting reading 13 minutes old and nothing newer (the pull stopped, or the definition was deleted since)",
               [wait_row(now - dt.timedelta(minutes=13), 30)], False)
        wfires("a waiting reading 9.5 minutes old (one missed pull is tolerated)", [wait_row(now - dt.timedelta(minutes=9.5), 30)], True)
        wfires("control: a waiting reading 6 minutes old", [wait_row(now - dt.timedelta(minutes=6), 30)], True)
        wfires("a waiting reading 13 minutes old, the other definition read at the newest pull",
               [wait_row(now - dt.timedelta(minutes=13), 30, name="gone"), row(t0, "alpha", ready("True", "ScaledToZero"))], False)
        # several definitions, one waiting
        many = []
        for t in pulls(now, 20):
            for i in range(20):
                many.append(wait_row(t, 40, name=f"def-{i:02d}") if i == 3 else row(t, f"def-{i:02d}", ready("True", "ScaledToZero")))
        db.load(many)
        n = db.count(ww)
        check(n == 1, f"(r) 20 definitions over 5 pulls, one waiting: one row counts, the newest reading of that definition ({n})")
        # a definition whose newest reading is the wait, among others that wait less than 10 minutes
        wfires("two definitions: one waiting 40 minutes, one 4 minutes", [wait_row(t0, 40, name="a"), wait_row(t0, 4, name="b")], True)
        db.load([wait_row(t0, 40, name="a"), wait_row(t0, 4, name="b"), wait_row(t0, 90, name="c")])
        check(db.count(ww) == 2, f"(r) two definitions of three have waited more than 10 minutes: {db.count(ww)} rows")
        # a paused definition
        paused_c = [cond("Ready", "True", "ScaledToZero"), cond("Synced", "False", "ReconcilePaused")]
        wfires("paused (Synced False ReconcilePaused), waiting 30 minutes", [wait_row(t0, 30, paused_c)], False)
        wfires("paused (Ready Unknown ReconcilePaused), waiting 30 minutes", [wait_row(t0, 30, [cond("Ready", "Unknown", "ReconcilePaused"), cond("Synced", "True", "ReconcileSuccess")])], False)
        wfires("control: the same conditions without the pause", [wait_row(t0, 30, [cond("Ready", "True", "ScaledToZero"), cond("Synced", "True", "ReconcileSuccess")])], True)
        # other sources
        wfires("the same row tagged k8s-events", [wait_row(t0, 30, source="k8s-events")], False)
        wfires("the same row with no source", [wait_row(t0, 30, source="")], False)
        wfires("the same row of another resource", [wait_row(t0, 30, resource="pods")], False)
        # the runbook's first query
        db.load([wait_row(t, 40) for t in pulls(now, 30)])
        q = re.search(r"SELECT .*? GROUP BY namespace, definition", specs[WAITING]["runbook"]).group(0)
        out = ch(db.port, q + " FORMAT TSV").split("\t")
        check(out[0] == NS and out[1] == "alpha" and out[2].endswith("Z"), f"(r) the runbook query names the definition and since when: {out[:3]}")
        check("message" not in q.lower() and "10 to 15 minutes" in specs[WAITING]["runbook"], "(r) the runbook selects no message and says the earliest opening")

        # leak: the rows of 79 definitions, some failed and some stuck, against every other log Alert
        rows = []
        for t in pulls(now, 30):
            for i in range(79):
                kind = ready("False", "ValuesSchemaMissing") if i < 3 else ready_since("False", "Creating", now, 180) if i == 7 else ok
                rows.append(row(t, f"def-{i:02d}", kind, generation=2 if i == 5 else 1, observed=1))
        db.load(rows)
        check(db.count(nr) > 0 and db.count(st) > 0 and db.count(tl) > 0, f"79 definitions x 7 pulls: all three alerts count rows ({db.count(nr)}, {db.count(st)}, {db.count(tl)})")
        others = {n: s for n, s in everything.items() if n not in specs and s.get("where") and "metricRef" not in s and not s.get("source")}
        check(len(others) >= MIN_LEAK_ALERTS, f"{len(others)} other log Alerts examined, at least {MIN_LEAK_ALERTS}")
        leaks = {}
        for n, s in sorted(others.items()):
            try:
                c = db.count(s["where"], windowed=False)
            except Exception as e:
                c = f"error {e}"
            if c != 0:
                leaks[n] = c
        check(not leaks, f"no other log Alert counts a definition row ({len(rows)} rows): {leaks or 'all 0'}")
        # The control: the same rows tagged as events are counted by the events alerts, so the leak
        # case above would have shown a leak had the rows carried 'k8s-events'.
        db.load([dict(r, ResourceAttributes={**r["ResourceAttributes"], "telemetry.source": "k8s-events"}) for r in rows])
        # sre-kubernetes-events-missing counts any event only where the maintenance-window sync does not run: that form is the one that can show it.
        any_event = {EVENTS: render(root, "--set", "defaultAlerts.extended=true", "--set", "maintenanceSync.enabled=false")[EVENTS]}
        leaked = sorted(n for n, s in {**others, **any_event}.items() if db.count(s["where"], windowed=False) > 0)
        check(EVENTS in others and EVENTS in leaked,
              f"control: the same rows tagged 'k8s-events' are counted by {leaked}")
        db.load(rows)

        # sre-kubernetes-warning-burst leaves out two kept-on-delete reasons by exact name
        burst = everything["sre-kubernetes-warning-burst"]["where"]

        def event(reason, etype="Warning", kind="MODIFIED"):
            return {"Timestamp": now.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": "", "SeverityText": "",
                    "Body": json.dumps({"type": kind, "object": {"type": etype, "reason": reason, "message": "m"}}),
                    "ResourceAttributes": {"telemetry.source": "k8s-events"}, "LogAttributes": {}}
        for reason, want in (("FailedMount", 1), ("DeleteNotDeclared", 0), ("KeptExistenceUnanswerable", 0),
                             ("DeleteNotDeclaredX", 1)):
            db.load([event(reason)])
            got = db.count(burst)
            check(got == want, f"warning-burst counts {got} of a Warning with reason {reason}, want {want}")
        db.load([event("DeleteNotDeclared", "Normal"), event("FailedMount", "Normal")])
        check(db.count(burst) == 0, "warning-burst does not count a Normal event")
        db.load([event("FailedMount"), event("DeleteNotDeclared"), event("KeptExistenceUnanswerable")] * 4)
        check(db.count(burst) == 4, f"warning-burst counts only the FailedMount of a mixed batch ({db.count(burst)} of 12 rows, want 4)")
        db.load(rows)

        # runbooks
        db.load([row(t, "alpha", ready("False", "ValuesSchemaMissing")) for t in pulls(now, 30)])
        q = re.search(r"SELECT .*? GROUP BY namespace, definition, reason", specs[NOT_READY]["runbook"]).group(0)
        out = ch(db.port, q + " FORMAT TSV").split()
        check(out[:2] == [NS, "alpha"] and "ValuesSchemaMissing" in out, f"not-Ready runbook query names the definition and reason: {out}")
        db.load([unequal(t, "alpha") for t in pulls(now, 30)])
        q = re.search(r"SELECT .*? HAVING generation != observed", specs[STUCK]["runbook"]).group(0)
        out = ch(db.port, q + " FORMAT TSV").split()
        check(out[:2] == [NS, "alpha"] and out[2:4] == ["3", "2"], f"stuck runbook query names the definition, generation and observed: {out}")

        # (h) composition observe failures: the new Alert, and the reconcile-error Alert without the arm
        OBS, REC = "sre-krateo-composition-observe-failure", "sre-krateo-composition-reconcile-error"
        # the event form, which renders where container logs are not collected; the form that reads the error lines: tests/error-line-alerts-docker.py
        obs_spec, rec_spec = render(root, "--set", "defaultAlerts.containerLogs=false").get(OBS), alerts.get(REC)
        check(obs_spec is not None and rec_spec is not None, f"(h) {OBS} and {REC} render in the default tier")
        if obs_spec is not None and rec_spec is not None:
            ow, rw = obs_spec["where"], rec_spec["where"]
            check(obs_spec["threshold"] == 3 and obs_spec["thresholdType"] == "above" and obs_spec["interval"] == "15m"
                  and not any(k in obs_spec for k in ("groupBy", "metricRef", "aggregation", "source")),
                  f"(h) {OBS}: threshold 3 above 15m, a log count (a log alert takes no groupBy)")
            rbk = obs_spec.get("runbook", "")
            check(bool(rbk) and "{{" not in rbk and not re.search(r"(^|\s)@[A-Za-z]", rbk)
                  and len(obs_spec.get("description", "")) + 2 + len(rbk) <= 4096, f"(h) {OBS}: runbook is set and HyperDX-safe ({len(rbk)} characters)")
            check("CannotObserveExternalResource" not in rw, "(h) the reconcile-error where holds no CannotObserveExternalResource")
            check(rw.startswith("positionCaseInsensitive(Body, 'Reconciler error') > 0 AND "), "(h) the reconcile-error where starts with the Reconciler error arm alone")
            # The where as 0.1.73 had it: the arm ORed in front.
            old_where = ("(positionCaseInsensitive(Body, 'Reconciler error') > 0 OR JSONExtractString(Body, 'object', 'reason') = "
                         "'CannotObserveExternalResource') AND " + rw.split(" AND ", 1)[1])

            def event(ts, reason="CannotObserveExternalResource", name="comp-a", etype="ADDED", source="k8s-events", kind="Widget"):
                body = {"type": etype, "object": {"reason": reason, "type": "Warning", "message": "403 Forbidden, widgets",
                                                  "involvedObject": {"kind": kind, "namespace": NS, "name": name}}}
                r = log_row(ts, body, "", source)
                r["ResourceAttributes"] = {"telemetry.source": source}
                return r

            def evs(n, **kw):
                return [event(now - dt.timedelta(seconds=30 + 20 * i), **kw) for i in range(n)]

            def obs_case(label, rows, want_obs):
                """The new rule counts more than its threshold (or does not); reconcile-error counts none of these rows."""
                db.load(rows)
                o, r = db.count(ow), db.count(rw)
                check((o > obs_spec["threshold"]) == want_obs and r == 0,
                      f"(h) {label}: {OBS} {o} rows (fires: {o > obs_spec['threshold']}, want {want_obs}), {REC} {r} (want 0)")

            obs_case("(a)(e) 5 CannotObserveExternalResource events for one object", evs(5), True)
            db.load(evs(3))
            check(db.count(ow) == 3 and not db.count(ow) > obs_spec["threshold"], "(h) 3 events are at the threshold, not above it")
            obs_case("(b)(e) the same 5 events under telemetry.source ''", evs(5, source=""), False)
            obs_case("(c) 5 events of type DELETED", evs(5, etype="DELETED"), False)
            obs_case("(d) 5 events with another reason (CannotCreateExternalResource)", evs(5, reason="CannotCreateExternalResource"), False)
            obs_case("(d) 5 events with reason BackOff", evs(5, reason="BackOff"), False)
            obs_case("(a)(e) 40 events, two objects", evs(20) + evs(20, name="comp-b", kind="Gadget"), True)
            # (f) the Reconciler-error arm counts exactly as before
            rec_lines = [log_row(now - dt.timedelta(seconds=20 + 10 * i),
                                 {"level": "error", "msg": "Reconciler error", "controller": "compositiondefinition",
                                  "controllerKind": "CompositionDefinition", "namespace": NS, "name": "x%d" % i,
                                  "error": "boom"}, "core-provider") for i in range(5)]
            db.load(rec_lines)
            check(db.count(rw) == 5 and db.count(old_where) == 5 and db.count(ow) == 0,
                  f"(h)(f) 5 Reconciler error lines: reconcile-error {db.count(rw)}, the old where {db.count(old_where)}, the new rule {db.count(ow)}")
            mixed = rec_lines + evs(5)
            db.load(mixed)
            check(db.count(rw) == 5 and db.count(ow) == 5, "(h)(f) lines and events together: each rule counts its own 5")
            # control: the old where never matched a k8s-events row
            db.load(evs(30))
            check(db.count(old_where) == 0 and db.count(rw) == 0 and db.count(ow) == 30,
                  f"(h) control: 30 k8s-events rows, the 0.1.73 where counted {db.count(old_where)} (the arm never matched), the new rule {db.count(ow)}")
            # runbook
            db.load(evs(5) + evs(2, name="comp-b", kind="Gadget"))
            q = re.search(r"SELECT .*? ORDER BY events DESC", rbk).group(0)
            out = [l.split("\t") for l in ch(db.port, q + " FORMAT TSV").strip().splitlines()]
            check(out == [["Widget", NS, "comp-a", "5"], ["Gadget", NS, "comp-b", "2"]], f"(h) the runbook query names each object and its count: {out}")

        # (g) snowplow's err object (extended tier)
        rb, to = everything[RBAC]["where"], everything[TIMEOUTS]["where"]
        check(rb.endswith(" OR " + OBJECT_ARM_RBAC + ")") and to.endswith(" OR " + OBJECT_ARM_TIMEOUTS + ")"),
              "(g) each where ends with its snowplow object arm, ORed with the text match")
        rb_074 = rb.replace(OBJECT_ARM_RBAC, OBJECT_ARM_RBAC_074)     # the rule as 0.1.74 rendered it
        rb_old = rb.replace(" OR " + OBJECT_ARM_RBAC, "")
        to_old = to.replace(" OR " + OBJECT_ARM_TIMEOUTS, "")
        check(rb_old != rb and to_old != to, "(g) the text-only wheres are the rendered ones without the arm")

        def err_case(label, body, want_rb, want_to, service="snowplow", source=""):
            db.load([log_row(now - dt.timedelta(minutes=1), body, service, source)])
            got_rb, got_to = db.count(rb), db.count(to)
            check((got_rb >= 1) == want_rb and (got_to >= 1) == want_to,
                  f"(g) {label}: rbac {got_rb}, timeouts {got_to}, want {int(want_rb)} and {int(want_to)} (1 = counted)")

        # The document's own sample carries no work_origin (it predates the key): it is no user's request.
        err_case("snowplow's sample line, err.status 403, no work_origin: not a user's request", SNOWPLOW_403, False, False)
        err_case("err.status 504 (GatewayTimeout)", snowplow_status(504, "GatewayTimeout"), False, True)
        err_case("err.status 429 (TooManyRequests)", snowplow_status(429, "TooManyRequests"), False, True)
        err_case("an own fault: err is the string 'context deadline exceeded' (text arm of timeouts)",
                 {"time": "2026-12-01T09:14:07.512+01:00", "level": "ERROR", "msg": "api call response failure",
                  "err": "context deadline exceeded"}, False, True)
        err_case("an own fault with another string ('dial tcp: connection refused')",
                 {"level": "ERROR", "msg": "api call response failure", "err": "dial tcp: connection refused"}, False, True)
        err_case("an own fault, a string that says nothing the text arms read",
                 {"level": "WARN", "msg": "stage error", "err": "the request ended before every item was dispatched"}, False, False)
        for st, rs in ((200, "OK"), (404, "NotFound"), (401, "Unauthorized"), (500, "InternalError")):
            err_case(f"control: err.status {st} is neither", snowplow_status(st, rs), False, False)
        err_case("control: err.status 403 with an empty reason still counts", snowplow_status(403, "", work_origin="customer"), True, False)
        for st, rs in ((403, "Forbidden"), (504, "GatewayTimeout"), (429, "TooManyRequests")):
            err_case(f"control: a non-snowplow line with the err object, status {st}",
                     snowplow_status(st, rs, work_origin="customer", sa_dial=True), False, False, service="some-other-service")
        err_case("control: snowplow's object under telemetry.source 'k8s-events'", snowplow_line("customer", sa_dial=True), False, False, source="k8s-events")
        err_case("control: status 403 at the top level of the line, no err (the shape snowplow no longer writes)",
                 {"level": "WARN", "msg": "x", "status": 403, "reason": "Forbidden"}, False, False)
        err_case("control: the object under the old key `error`, not `err`",
                 {"level": "WARN", "msg": "x", "error": {"status": 403, "reason": "Forbidden"}}, False, False)
        err_case("control: a plain-text line that is not JSON", "level=warn msg=x status 403", False, False)
        # other services keep the text arm
        err_case("control: another service's text match still counts ('permission denied' / 'i/o timeout')",
                 {"level": "ERROR", "msg": "write failed: permission denied; read: i/o timeout"}, True, True, service="some-other-service")
        # negative control of the arms: without them the object lines count nothing
        for label, body, which in (("403", SNOWPLOW_403, rb_old), ("504", snowplow_status(504, "GatewayTimeout"), to_old),
                                   ("429", snowplow_status(429, "TooManyRequests"), to_old)):
            db.load([log_row(now - dt.timedelta(minutes=1), body)])
            check(db.count(which) == 0, f"(g) negative control: the {label} object line is not counted by the text arm alone")
        # (i) 0.1.75: work_origin. Only work_origin 'customer' is a real user's request; every other origin is snowplow's own
        # background work, whose 403s are its per-identity re-check denying an identity that lacks access, by design. sa_dial
        # records the endpoint the call went through, not who refused, so nothing here keys on it. Real line shapes.
        keys = ["time", "level", "msg", "work_origin", "traceId", "name", "restaction_namespace", "restaction_name", "host",
                "path", "dispatch", "sa_dial", "err"]
        sample = snowplow_line("refresher", sa_dial=True)
        check(list(sample) == keys and sample["err"] == {"status": 403, "reason": "Forbidden", "msg_sha256": "3f7a91c04b2e"},
              "(i) the test's line has the keys a snowplow failure line carries")
        rb_spec = everything[RBAC]
        from_values = {a["name"]: a for a in yaml.safe_load((root / CHART / "values.yaml").read_text())["defaultAlerts"]["alerts"]}
        check("sre-snowplow-sa-denied" not in from_values and "sre-snowplow-sa-denied" not in everything,
              "(i) no alert keys on sa_dial: there is no separate snowplow service-account alert")
        check(from_values[RBAC].get("tier") == "extended" and from_values[RBAC].get("signal") == "containerLogs"
              and rb_spec["threshold"] == 20 and rb_spec["thresholdType"] == "above" and rb_spec["interval"] == "15m",
              f"(i) {RBAC}: tier, signal, threshold (above 20) and interval (15m) unchanged")
        check("sa_dial" not in rb and "sa_dial" not in to, "(i) neither where reads sa_dial")
        check("USER" in rb_spec["description"] and "work_origin" in rb_spec["description"], "(i) the rbac rule's description says it counts denied USER requests, and why")
        check("denied" in rb_spec["displayName"].lower() and "user" in rb_spec["displayName"].lower(), "(i) the rbac rule's displayName speaks of denied users")
        check(rb_074 != rb and rb_074.endswith(" OR " + OBJECT_ARM_RBAC_074 + ")"), "(i) the 0.1.74 where is the rendered one without the work_origin term")
        # (a) customer 403s count in the rbac rule, whatever sa_dial says
        for sd in (None, False, True):
            err_case(f"(a) customer 403, sa_dial {sd}", snowplow_line("customer", sa_dial=sd), True, False)
        db.load([log_row(now - dt.timedelta(seconds=i), snowplow_line("customer")) for i in range(21)])
        check(db.count(rb) == 21 and db.count(rb) > rb_spec["threshold"],
              f"(i)(a) 21 customer 403s: rbac {db.count(rb)} (above its threshold of {rb_spec['threshold']})")
        # (b)(c) background 403s, sa_dial absent, false or TRUE: no rule
        for origin in ("refresher", "cohort-seed", "background", "prewarm-path", "prewarm-engine-boot", "unknown"):
            for sd in (None, False, True):
                err_case(f"(b) {origin} 403, sa_dial {sd}", snowplow_line(origin, sa_dial=sd), False, False)
        err_case("(b) a 403 with no work_origin key and no sa_dial", {"level": "WARN", "msg": "x", "err": {"status": 403, "reason": "Forbidden", "msg_sha256": "3f7a91c04b2e"}}, False, False)
        # (e) other statuses: neither (504 and 429 stay the timeouts rule's)
        for st, rs in ((200, "OK"), (401, "Unauthorized"), (404, "NotFound"), (500, "InternalError")):
            for origin, sa in (("customer", True), ("refresher", True), ("customer", None)):
                err_case(f"(e) {origin} status {st}, sa_dial {sa}", snowplow_line(origin, st, sa, rs), False, False)
        for st, rs in ((504, "GatewayTimeout"), (429, "TooManyRequests")):
            err_case(f"(e) refresher status {st}: timeouts only", snowplow_line("refresher", st, True, rs), False, True)
        err_case("(e) a customer 403 from another service", snowplow_line("customer"), False, False, service="some-other-service")
        err_case("(e) a customer 403 under another telemetry.source", snowplow_line("customer"), False, False, source="k8s-events")
        # (f) control: 0.1.74's where counted the background rows
        db.load([log_row(now - dt.timedelta(minutes=1), snowplow_line(o, sa_dial=sd)) for o in ("refresher", "cohort-seed", "background")
                 for sd in (None, False, True)])
        check(db.count(rb_074) == 9 and db.count(rb) == 0,
              f"(i)(f) control: 9 background 403s: the 0.1.74 where counted {db.count(rb_074)}, the 0.1.75 where {db.count(rb)}")
        db.load([log_row(now - dt.timedelta(minutes=1), snowplow_line("customer", sa_dial=sd)) for sd in (None, False, True)])
        check(db.count(rb_074) == 3 and db.count(rb) == 3, f"(i)(f) control: customer 403s are counted by both wheres ({db.count(rb_074)}, {db.count(rb)})")
        # a flood of ordinary snowplow lines, no error among them, counts nothing
        db.load([log_row(now - dt.timedelta(seconds=i), {"level": "INFO", "msg": "api call response", "status": 200}) for i in range(200)])
        check(db.count(rb) == 0 and db.count(to) == 0, "(g) 200 ordinary snowplow lines count nothing")
        # (j) 0.1.76: err.deny_by. "snowplow" is its by-design per-identity re-check; "apiserver" is the Kubernetes API's
        # refusal. A real 1.12.91 line carries deny_by last inside err; a pre-1.12.91 line has no deny_by.
        CR = "sre-snowplow-credential-refused"
        cr_spec = everything[CR]
        cr = cr_spec["where"]
        check(from_values[CR].get("tier") == "extended" and from_values[CR].get("signal") == "containerLogs"
              and cr_spec["threshold"] == 1 and cr_spec["thresholdType"] == "above" and cr_spec["interval"] == "15m",
              f"(j) {CR}: extended, containerLogs, above 1 in 15m (above is >=; 0 is refused by alert-provider as true for every window)")
        check(CR not in alerts, f"(j) {CR} is not in the default (core) render")
        want_where = ("ServiceName = 'snowplow' AND ScopeName = '' AND ResourceAttributes['krateo.identity.unverified'] = '' AND Timestamp <= now() + INTERVAL 5 MINUTE AND "
                      "((JSONType(Body, 'err') = 'Object' AND JSONExtractInt(Body, 'err', 'status') IN (401, 403) "
                      "AND JSONExtractString(Body, 'err', 'deny_by') = 'apiserver' AND JSONExtractString(Body, 'msg') != 'prewarm.engine.seed.expected_deny') "
                      "OR (JSONExtractString(Body, 'msg') = 'prewarm.seed_loopback_token_unavailable' AND (startsWith(JSONExtractString(Body, 'err'), 'authn returned 401: ') "
                      "OR startsWith(JSONExtractString(Body, 'err'), 'authn returned 403: ')))) AND JSONExtractString(Body, 'work_origin') != 'customer'")
        check(cr == want_where, f"(j) the where is the one specified ({cr[:80]}...)")
        check("snowplow" in cr_spec["description"] and "deny_by" in cr_spec["description"], "(j) the description says what it means and names the owner")

        def deny_line(origin, status=403, deny_by="apiserver", reason=None):
            line = snowplow_line(origin, status, True, reason or {401: "Unauthorized", 403: "Forbidden"}.get(status, "InternalError"))
            if deny_by is not None:
                line["err"]["deny_by"] = deny_by
            return line

        ex = deny_line("refresher")
        check(ex["err"] == {"status": 403, "reason": "Forbidden", "msg_sha256": "3f7a91c04b2e", "deny_by": "apiserver"} and ex["dispatch"] == "list",
              "(j) the test's line has the shape of a 1.12.91 line (deny_by inside err)")

        def cr_case(label, body, want, want_rb=None, service="snowplow", source=""):
            db.load([log_row(now - dt.timedelta(minutes=1), body, service, source)])
            got, got_rb = db.count(cr), db.count(rb)
            ok = (got >= 1) == want and (want_rb is None or (got_rb >= 1) == want_rb)
            check(ok, f"(j) {label}: {CR} {got}, rbac {got_rb}, want {int(want)}" + ("" if want_rb is None else f" and {int(want_rb)}") + " (1 = counted)")

        for origin in ("refresher", "cohort-seed", "prewarm-reseed"):
            for st in (403, 401):
                cr_case(f"{origin} {st} deny_by apiserver", deny_line(origin, st), True, False)
            cr_case(f"{origin} 403 deny_by snowplow (by design)", deny_line(origin, 403, "snowplow"), False, False)
            cr_case(f"{origin} 403 with no deny_by (a pre-1.12.91 line)", deny_line(origin, 403, None), False, False)
        # customer: the rbac rule's, not this one's
        cr_case("customer 403 deny_by apiserver counts in the rbac rule, not here", deny_line("customer"), False, True)
        cr_case("customer 401 deny_by apiserver is neither", deny_line("customer", 401), False, False)
        cr_case("customer 403 deny_by snowplow counts in the rbac rule only", deny_line("customer", 403, "snowplow"), False, True)
        for st in (200, 404, 500, 504, 429):
            cr_case(f"refresher status {st} deny_by apiserver", deny_line("refresher", st), False)
        cr_case("a refresher deny_by apiserver line from another service", deny_line("refresher"), False, service="some-other-service")
        cr_case("a refresher deny_by apiserver line with err a string", {"level": "WARN", "msg": "x", "work_origin": "refresher", "err": "forbidden"}, False)
        # 0.1.120: what snowplow's code writes. (a) the expected refusal of the prewarm seed: err is a group, 401 or 403, deny_by apiserver, and it is
        # NORMAL; (b) authn refused snowplow's service account: err is TEXT beginning "authn returned 401: " / "authn returned 403: ", work_origin unknown.
        def seed_line(msg, err, origin="prewarm-engine-boot"):
            return {"level": "WARN", "msg": msg, "work_origin": origin, "err": err}

        expected_deny = seed_line("prewarm.engine.seed.expected_deny", {"status": 403, "reason": "Forbidden", "msg_sha256": "3f7a91c04b2e", "deny_by": "apiserver"})
        cr_case("the normal prewarm seed refusal (err a group, deny_by apiserver, message expected_deny) does not count", expected_deny, False)
        cr_case("the same group, another message, counts", {**expected_deny, "msg": "prewarm.engine.seed.failed"}, True)
        for code in (401, 403):
            cr_case(f"authn refused the service account: err text 'authn returned {code}: ...', work_origin unknown", seed_line(
                "prewarm.seed_loopback_token_unavailable", f"authn returned {code}: token rejected", "unknown"), True)
        cr_case("authn text, a customer origin: not counted", seed_line("prewarm.seed_loopback_token_unavailable", "authn returned 401: x", "customer"), False)
        for label, text in (("the word 'answered'", "authn answered 401: x"), ("a 500", "authn returned 500: x"), ("capital A", "Authn returned 401: x"),
                            ("no colon and space", "authn returned 401"), ("text in front", "error: authn returned 401: x"), ("empty", "")):
            cr_case(f"a changed beginning of the authn text ({label}) is not counted, so a rename shows up in review",
                    seed_line("prewarm.seed_loopback_token_unavailable", text, "unknown"), False)
        cr_case("the authn text under another message is not counted", seed_line("prewarm.something_else", "authn returned 401: x", "unknown"), False)
        cr_case("the authn message with err as a group is not counted", seed_line("prewarm.seed_loopback_token_unavailable", {"status": 401}, "unknown"), False)
        cr_case("the authn text from another service is not counted", seed_line("prewarm.seed_loopback_token_unavailable", "authn returned 401: x", "unknown"), False, service="some-other-service")
        # threshold above 1 (>=, so one line is enough), and a flood of by-design denials is not
        db.load([log_row(now - dt.timedelta(minutes=1), deny_line("refresher"))])
        check(db.count(cr) == 1 and db.count(cr) >= cr_spec["threshold"], "(j) one apiserver refusal reaches the threshold of 1 (above is >=)")
        db.load([log_row(now - dt.timedelta(seconds=i), deny_line(o, 403, "snowplow")) for i in range(60) for o in ("refresher", "cohort-seed", "prewarm-reseed")])
        check(db.count(cr) == 0, "(j) 180 by-design deny_by snowplow denials count 0")
        # negative control: without the deny_by term the by-design denials would count
        cr_loose = cr.replace(" AND JSONExtractString(Body, 'err', 'deny_by') = 'apiserver'", "")
        check(cr_loose != cr and db.count(cr_loose) == 180, f"(j) control: without the deny_by term the where counts the by-design lines ({db.count(cr_loose)})")
        cr_nonorigin = cr.replace(" AND JSONExtractString(Body, 'work_origin') != 'customer'", "")
        db.load([log_row(now - dt.timedelta(minutes=1), deny_line("customer"))])
        check(cr_nonorigin != cr and db.count(cr_nonorigin) == 1 and db.count(cr) == 0, "(j) control: without the origin term a customer line would count")
        # runbook: runs, groups by origin, status and the line's restaction namespace, name and path, and prints no error text
        rbk = cr_spec.get("runbook", "")
        check(bool(rbk) and "{{" not in rbk and not re.search(r"(^|\s)@[A-Za-z]", rbk)
              and len(cr_spec.get("description", "")) + 2 + len(rbk) <= 4096, f"(j) runbook is set and HyperDX-safe ({len(rbk)} characters)")
        db.load([log_row(now - dt.timedelta(minutes=1), deny_line("refresher")) for _ in range(3)]
                + [log_row(now - dt.timedelta(minutes=1), {**deny_line("prewarm-reseed", 401), "restaction_name": "other-list"})]
                + [log_row(now - dt.timedelta(minutes=1), deny_line("refresher", 403, "snowplow"))])
        q = re.search(r"SELECT .*? ORDER BY lines DESC", rbk).group(0)
        out = [l.split("\t") for l in ch(db.port, q + " FORMAT TSV").strip().splitlines()]
        check(out == [["restaction failed", "refresher", "403", "", "krateo-system", "widgets-list", "/call", "3"],
                      ["restaction failed", "prewarm-reseed", "401", "", "krateo-system", "other-list", "/call", "1"]],
              f"(j) the runbook query names message, origin, status, restaction namespace, name and path, and counts: {out}")
        # 0.1.120: the authn text shows only its first 20 characters, in its own column, and the message is a column
        db.load([log_row(now - dt.timedelta(minutes=1), seed_line("prewarm.seed_loopback_token_unavailable",
                                                                 "authn returned 403: a long text that must not be printed whole", "unknown"))])
        out2 = [l.split("\t") for l in ch(db.port, q + " FORMAT TSV").strip().splitlines()]
        check(len(out2) == 1 and out2[0][0] == "prewarm.seed_loopback_token_unavailable" and out2[0][3] == "authn returned 403: "
              and "must not be printed" not in "".join(out2[0]),
              f"(j) the runbook names the authn message and prints the first 20 characters of its text only: {out2}")
        check("msg_sha256" in rbk and not re.search(r"JSONExtractString\(Body, 'error'", rbk) and "'msg_sha256'" not in q
              and "substring(JSONExtractString(Body, 'err'), 1, 20)" in rbk,
              "(j) the runbook selects no error text beyond the first 20 characters of the authn text (the other lines carry only msg_sha256)")

        # (m) a maintenance window left open (0.1.121): sre-maintenance-window-open-too-long reads krateo_maintenance_windows
        mw = alerts.get(MAINT)
        check(mw is not None, f"{MAINT} renders with the default values")
        if mw is not None:
            check(mw.get("maintenancePolicy") == "Ignore" and mw.get("severity") == "Medium" and mw.get("interval") == "1h"
                  and mw.get("thresholdType") == "above" and mw.get("threshold") == 1,
                  f"(m) {MAINT}: Medium, Ignore, 1h, above 1")
            check("%MAINTENANCE_OPEN_MAX_HOURS%" not in mw["where"] and "INTERVAL 24 HOUR" in mw["where"],
                  "(m) the where carries the default 24 hours")
            mrb = mw.get("runbook", "")
            check(bool(mrb) and "{{" not in mrb and not re.search(r"(^|\s)@[A-Za-z]", mrb)
                  and len(mw.get("description", "")) + 2 + len(mrb) <= 4096, "(m) the runbook is set and HyperDX-safe")
            check("maintenancewindow" in mrb.lower() and "openMaxHours" in mrb,
                  "(m) the runbook says how to set the end and names the value")
            fmt = "%Y-%m-%d %H:%M:%S.%f"

            def win(uid, start_h, end_h=None, deleted=0, synced_h=0.0, late=0):
                at = lambda h: (now - dt.timedelta(hours=h)).strftime(fmt)[:-3]
                return {"name": f"w-{uid}", "uid": uid, "start": at(start_h), "end": None if end_h is None else at(end_h),
                        "settle_seconds": 600, "reason": "test", "declared_at": at(start_h), "declared_late": late,
                        "deleted": deleted, "synced_at": at(synced_h)}

            logs = [log_row(now - dt.timedelta(minutes=5), "line", service="x") for _ in range(3)]
            mwhere = mw["where"]

            def mfires(label, windows, want, where=mwhere, rows=None):
                db.load(logs if rows is None else rows)
                db.windows(windows)
                n = db.count(where)
                check((n >= mw["threshold"]) == want, f"(m) {label}: {n} rows, {'fires' if n >= mw['threshold'] else 'does not fire'}"
                      + ("" if (n >= mw["threshold"]) == want else f", want {'fires' if want else 'silent'}"))

            mfires("open since 30 hours", [win("a", 30)], True)
            mfires("open since 2 hours", [win("a", 2)], False)
            mfires("started 30 hours ago, ended 6 hours ago", [win("a", 30, end_h=6)], False)
            mfires("open since 30 hours, then deleted (the latest row of the uid wins)", [win("a", 30, synced_h=30), win("a", 30, deleted=1, synced_h=1)], False)
            mfires("open since 30 hours, then its end was set 1 hour ago", [win("a", 30, synced_h=30), win("a", 30, end_h=1, synced_h=1)], False)
            mfires("an older row closed, a later row of the same uid open again", [win("a", 30, end_h=6, synced_h=6), win("a", 30, synced_h=1)], True)
            mfires("started 30 hours ago, its end still 2 hours ahead", [win("a", 30, end_h=-2)], True)
            mfires("planned for the future, not started (3 hours ahead, no end)", [win("a", -3)], False)
            mfires("planned for the future with an end", [win("a", -3, end_h=-5)], False)
            mfires("declared late: started 30 hours ago, no end", [win("a", 30, late=1)], True)
            mfires("two windows, a fresh one and an old open one", [win("a", 1), win("b", 40)], True)
            mfires("two old windows, both closed", [win("a", 40, end_h=30), win("b", 50, end_h=45)], False)
            mfires("no window", [], False)
            mfires("an old open window and no container-log row (the telemetry.source of a row is not empty)",
                   [win("a", 30)], False, rows=[log_row(now - dt.timedelta(minutes=5), "line", service="x", source="k8s-events")])
            m48 = render(root, "--set", "defaultAlerts.maintenanceWindows.openMaxHours=48")[MAINT]["where"]
            check("INTERVAL 48 HOUR" in m48 and m48 == mwhere.replace("INTERVAL 24 HOUR", "INTERVAL 48 HOUR"),
                  "(m) the hours are a value: 48 changes that term of the where and no other")
            mfires("48 hours: open since 30 hours", [win("a", 30)], False, where=m48)
            mfires("48 hours: open since 50 hours", [win("a", 50)], True, where=m48)
            # the render is gated on what the table needs, and the value has a minimum of 1
            check(MAINT not in render(root, "--set", "maintenanceSync.enabled=false"), "(m) not rendered with maintenanceSync.enabled=false")
            check(MAINT not in render(root, "--set", "schemaApplier.enabled=false"), "(m) not rendered with schemaApplier.enabled=false")
            check(MAINT not in render(root, "--set", "clickstack.clickhouse.enabled=false"), "(m) not rendered with clickstack.clickhouse.enabled=false")
            check(MAINT not in render(root, "--set", "defaultAlerts.containerLogs=false"), "(m) not rendered with defaultAlerts.containerLogs=false (no container-log rows to count)")
            try:
                render(root, "--set", "defaultAlerts.maintenanceWindows.openMaxHours=0")
                check(False, "(m) openMaxHours=0 is refused by the schema")
            except subprocess.CalledProcessError:
                check(True, "(m) openMaxHours=0 is refused by the schema")
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
