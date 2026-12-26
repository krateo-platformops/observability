#!/usr/bin/env python3
"""The four session relay alerts (0.1.105), rendered and run on ClickHouse over recorded relay metric rows.

  sre-session-relay-metering-dropped      increase of relay.metering.dropped (a cumulative sum) over 15m, >= 1
  sre-session-relay-creditstate-missing   max of relay.creditstate.missing over 15m, >= 1
  sre-session-relay-creditstate-corrupt   max of relay.creditstate.corrupt_entries over 15m, >= 1
  sre-session-relay-creditstate-unhealthy min of relay.creditstate.unhealthy per pod over 5m, >= 1, two windows in a row

A gauge's value in one interval is each SERIES' last reading in it (HyperDX 2.46.0, renderChartConfig.ts, the gauge
branch: last_value(Value) per AttributesHash and bucket); min or max then combine the series of one group. So a
reading that is not the last of its interval is never seen, and consecutiveWindows counts intervals.

1. Render. Each Alert is core tier, `above` 1 over its interval, names a rendered Metric whose metricName and type are
   the relay's, and selects the relay by the label service.name, whose value comes from the ONE chart value
   defaultAlerts.sessionRelay.serviceName (default krateo-llm-relay; a second render with another value moves all
   four, and nothing else in the render holds the old name).

2. Run. A throwaway ClickHouse of the version a production cluster runs, with the columns of otel_metrics_sum and
   otel_metrics_gauge a metric alert reads. The rows are shaped like the relay's export: a point every 60 s, the
   counter cumulative (temporality 2). The selection is alert-provider's LabelsWhere, built from the RENDERED
   labels: (Attributes[k] = v OR ResourceAttributes[k] = v). A gauge alert compares, per group, the min or max over
   the series of each series' last point in each of its last `consecutiveWindows` intervals (the group fires when
   every one of those windows is >= the threshold); the counter alert compares HyperDX's `increase`, which alert-provider passes straight through
   (rules.go MetricSelect, aggFn increase) and HyperDX 2.46.0 computes in packages/common-utils/src/core/
   renderChartConfig.ts, the Sum branch (about lines 2220-2300): the Rate of a row is
   greatest(Value - lagInFrame(toNullable(Value), 1, NULL) OVER (PARTITION BY AttributesHash ORDER BY TimeUnix), 0)
   with AttributesHash = cityHash64(ScopeAttributes, ResourceAttributes, Attributes), and the bucket's increase is
   the sum of Rate. The first row of a series in range has no predecessor, so its Rate is 0; a lower value (a
   reset) is clamped to 0, NOT counted as its own value. The source WHERE reaches back one bucket window, so the
   point just before the window is read (modelled as 2 minutes before it). The query below is that SQL. An alert
   FIRES when the value is >= the threshold (HyperDX's `above`); a window with no points reads 0. This models
   alert-provider's and HyperDX's evaluation; it does not run them.

   Known blind spot (docs/alerts.md): drops recorded before a counter series' first exported point after a
   (re)start are not seen, because that point has no predecessor (a new series) or is below the old value (a reset).
   The relay therefore exports dropped = 0 at start, and the case that closes the blind spot is a first point 0 and
   then a rise.

   counter  fires    a rise inside the window; a rise after a restart whose first point is 0 (a new start time or
                     not); a rise on a replacement pod whose first point is 0; a rise in one of two replicas
            quiet    a flat counter with a large cumulative value; a rise 20 minutes ago; no points; a restart to 0
                     (value 500 to 0, same start time and a new start time); a pod replaced (old series stops, new
                     starts at 0); the blind spot: a restart straight to 2, and a replacement pod whose first point
                     is already 4; the same rise under another service.name (the decoy), alone and next to a flat relay
   gauge    fires    a 1 (or a count of 2) at any point of the window, even if the last point is 0
            quiet    all 0; a 1 that left the window; no points; the same 1 under another service.name

5. sre-session-relay-silent (defaultAlerts.sessionRelay.enabled, off by default): a `below 1` count of the relay's
   heartbeat log rows (service, scope krateo.llm.relay, LogAttributes event.name = relay.heartbeat) in otel_logs
   over 15m, the shape of sre-alert-provider-stalled. Not rendered when the switch is off (default); rendered with
   the service name of the chart value when on. Run on ClickHouse over otel_logs from tests/fixtures/otel_logs.sql:
   quiet while heartbeats flow, from one replica or two; quiet right after a pod replacement (old replica's
   heartbeats stop, the new one's start); fires when they stop for 15 minutes, and with no rows at all (enabled
   means a relay is expected); a decoy service's heartbeats and the relay's own rows without event.name do not
   count.

Run: python3 tests/session-relay-alerts-docker.py [repo-root]
Needs docker and helm. Exit 0 = every expectation held, 1 = at least one did not.
"""
import json
import math
import pathlib
import socket
import subprocess
import sys
import re
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
CHART = "charts/krateo-observability"
DEFAULT_SERVICE = "krateo-llm-relay"
OTHER_SERVICE = "relay-under-another-name"
EXPORT = 60  # seconds between the relay's exports
WANT = {
    "sre-session-relay-metering-dropped": ("relay-metering-dropped", "relay.metering.dropped", "sum", "increase"),
    "sre-session-relay-creditstate-missing": ("relay-creditstate-missing", "relay.creditstate.missing", "gauge", "max"),
    "sre-session-relay-creditstate-corrupt": ("relay-creditstate-corrupt-entries", "relay.creditstate.corrupt_entries", "gauge", "max"),
    "sre-session-relay-creditstate-unhealthy": ("relay-creditstate-unhealthy", "relay.creditstate.unhealthy", "gauge", "min"),
}
COLS = ("MetricName String, TimeUnix DateTime64(9), StartTimeUnix DateTime64(9), Value Float64, "
        "ResourceAttributes Map(LowCardinality(String), String), Attributes Map(LowCardinality(String), String), "
        "ScopeAttributes Map(LowCardinality(String), String), "
        "ScopeName String")
DDL = {
    "otel_metrics_gauge": f"CREATE TABLE otel_metrics_gauge ({COLS}) ENGINE = MergeTree ORDER BY (MetricName, TimeUnix)",
    "otel_metrics_sum": f"CREATE TABLE otel_metrics_sum ({COLS}, AggregationTemporality Int32, IsMonotonic Bool) "
                        "ENGINE = MergeTree ORDER BY (MetricName, TimeUnix)",
}
LOGS_DDL = "tests/fixtures/otel_logs.sql"
SILENT = "sre-session-relay-silent"
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root, *sets):
    chart = root / CHART
    require_vendored(str(chart))
    cmd = ["helm", "template", "x", str(chart), "-n", "krateo-system"]
    for s in sets:
        cmd += ["--set", s]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    alerts = {d["metadata"]["name"]: d["spec"] for d in docs if d.get("kind") == "Alert"}
    metrics = {d["metadata"]["name"]: d["spec"] for d in docs if d.get("kind") == "Metric"}
    return alerts, metrics, out


def sql_string(s):
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def labels_where(labels):
    """alert-provider's LabelsWhere."""
    terms = []
    for k in sorted(labels):
        key, value = sql_string(k), sql_string(labels[k])
        terms.append(f"(Attributes[{key}] = {value} OR ResourceAttributes[{key}] = {value})")
    return " AND ".join(terms)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        raise RuntimeError(e.read().decode()[:600])


class DB:
    def __init__(self):
        self.port = free_port()
        self.name = f"session-relay-alerts-test-{self.port}"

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
        for ddl in DDL.values():
            ch(self.port, ddl)
        return self

    def __exit__(self, *a):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def load(self, table, rows):
        """rows: (metric, age_seconds, value, service, instance, start_age_seconds)."""
        for t in DDL:
            ch(self.port, f"TRUNCATE TABLE {t}")
        vals = []
        base_ns = time.time_ns()  # one literal per series: now64() would differ per row and split every series
        for metric, age, value, service, instance, start_age in rows:
            res = f"map('service.name', '{service}', 'service.instance.id', '{instance}', 'k8s.pod.name', '{instance}')"
            extra = ", 2, true" if table == "otel_metrics_sum" else ""
            vals.append(f"('{metric}', now64(9) - {age}, fromUnixTimestamp64Nano(toInt64({base_ns - start_age * 10**9})), {value}, {res}, map(), map(), 'krateo.llm.relay'{extra})")
        if vals:
            ch(self.port, f"INSERT INTO {table} VALUES {','.join(vals)}")

    def load_logs(self, root, rows=None):
        """rows: (age_seconds, service, scope, event_name or None)."""
        import re as _re
        ddl = _re.sub(r"\nTTL [^\n]*", "", (root / LOGS_DDL).read_text())
        ch(self.port, "DROP TABLE IF EXISTS otel_logs")
        ch(self.port, ddl)
        vals = []
        for age, service, scope, event in rows or []:
            la = f"map('event.name', '{event}')" if event else "map()"
            vals.append(f"(now64(9) - {age}, '{service}', '{scope}', '', {la}, map('service.name', '{service}'))")
        if vals:
            ch(self.port, "INSERT INTO otel_logs (Timestamp, ServiceName, ScopeName, Body, LogAttributes, ResourceAttributes) "
                          f"VALUES {','.join(vals)}")

    def rows(self, where, minutes):
        return int(ch(self.port, f"SELECT count() FROM otel_logs WHERE ({where}) "
                                 f"AND Timestamp >= now64(9) - INTERVAL {minutes} MINUTE").strip())

    def value(self, table, metric_name, labels, agg, minutes, group=None, windows=1):
        """The value the alert compares, or 0 for a window with no points (HyperDX reads an empty window as 0).

        A gauge (min or max): in each of the last `windows` intervals of `minutes`, each series' LAST point; min or max over
        the series of a group (a gauge grouped by the pod: alert-provider's groupExpr, the point's attribute, else the
        resource's; no groupBy is one group). A group's value is its weakest window (it fires only when every window is
        >= the threshold; a window with no point of the group is no data, so the group does not count), and the alert's
        value is the highest group's."""
        where = f"MetricName = '{metric_name}' AND {labels_where(labels)}"
        if agg in ("min", "max"):
            if group:
                key = sql_string(group[0])
                gexpr = (f"if(notEmpty(arrayElement(Attributes, {key})), arrayElement(Attributes, {key}), "
                         f"arrayElement(ResourceAttributes, {key}))")
            else:
                gexpr = "''"
            out = ch(self.port, f"SELECT {gexpr}, cityHash64(ScopeAttributes, ResourceAttributes, Attributes), "
                                f"(toUnixTimestamp64Nano(now64(9)) - toUnixTimestamp64Nano(TimeUnix)) / 1e9, Value "
                                f"FROM {table} WHERE {where} AND TimeUnix >= now64(9) - INTERVAL {windows * minutes} MINUTE "
                                f"FORMAT JSONCompact")
            width = minutes * 60
            last = {}  # (group, series, window) -> (age, value) of the newest point
            for g, series, age, v in json.loads(out)["data"]:
                # window 0 is (0, width], window 1 (width, 2 width], ...; the points are placed on whole minutes before the
                # query runs, so a few seconds of drift are allowed at a boundary
                w = max(0, math.ceil((float(age) - 5) / width) - 1)
                k = (g, series, w)
                if k not in last or float(age) < last[k][0]:
                    last[k] = (float(age), float(v))
            combine = min if agg == "min" else max
            best = 0.0
            for g in {k[0] for k in last}:
                per_window = []
                for w in range(windows):
                    vals = [v for (gg, _, ww), (_, v) in last.items() if gg == g and ww == w]
                    if not vals:
                        break
                    per_window.append(combine(vals))
                else:
                    best = max(best, min(per_window))
            return best
        # increase: HyperDX 2.46.0 renderChartConfig.ts, Sum branch (about lines 2220-2300), as the 2 queries it
        # builds: Rate per row over the series (AttributesHash), then the sum of Rate over the window. A reset is
        # clamped to 0 by greatest(); the first row of a series has a NULL lag, so greatest(NULL, 0) = 0.
        out = ch(self.port, f"""
            SELECT sum(Rate) FROM (
              SELECT TimeUnix,
                     greatest(Value - lagInFrame(toNullable(Value), 1, NULL) OVER (
                         PARTITION BY cityHash64(ScopeAttributes, ResourceAttributes, Attributes) ORDER BY TimeUnix), 0) AS Rate
              FROM {table}
              WHERE {where} AND TimeUnix >= now64(9) - INTERVAL {minutes} MINUTE - INTERVAL 2 MINUTE
            ) WHERE TimeUnix >= now64(9) - INTERVAL {minutes} MINUTE FORMAT JSONCompact""")
        v = json.loads(out)["data"][0][0]
        return float(v) if v is not None else 0.0


def points(metric, minutes, value_at, service=DEFAULT_SERVICE, instance="pod-a", start_age=86400, upto=0, since=None):
    """A point every EXPORT seconds over the last `minutes` + 3 (so the window has a predecessor), oldest first;
    value_at(age_seconds); `upto` drops the points newer than that age (a series that stopped), `since` the
    points older than it (a series that started)."""
    n = (minutes + 3) * 60 // EXPORT
    top = n * EXPORT if since is None else since
    return [(metric, age, value_at(age), service, instance, start_age(age) if callable(start_age) else start_age)
            for age in range(top, max(upto, 1) - 1, -EXPORT)]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, metrics, text = render(root)

    # 1. the render
    specs = {}
    for name, (mref, mname, mtype, agg) in WANT.items():
        spec = alerts.get(name)
        check(spec is not None, f"{name} renders with the default values")
        if spec is None:
            raise SystemExit(1)
        specs[name] = spec
        m = metrics.get(spec.get("metricRef", {}).get("name"))
        check(m is not None and spec["metricRef"]["name"] == mref and m.get("metricName") == mname and m.get("type") == mtype,
              f"{name}: metricRef {mref!r} is a {mtype} Metric of {mname}")
        want_interval = "5m" if name.endswith("unhealthy") else "15m"
        for k, v in {"aggregation": agg, "thresholdType": "above", "threshold": 1, "interval": want_interval}.items():
            check(spec.get(k) == v, f"{name}: spec.{k} = {spec.get(k)!r}, want {v!r}")
        check(spec.get("labels") == {"service.name": DEFAULT_SERVICE},
              f"{name}: labels = {spec.get('labels')!r}, want the default service name only")
        want_windows = 2 if name.endswith("unhealthy") else None
        check(spec.get("consecutiveWindows") == want_windows,
              f"{name}: consecutiveWindows = {spec.get('consecutiveWindows')!r}, want {want_windows!r}")
        if mtype == "gauge":
            text = spec.get("description", "") + " " + spec.get("runbook", "")
            check("last reading" in spec.get("description", "") and not re.search(r"\b(lowest|highest|whole window)\b", text),
                  f"{name}: the text says what a gauge alert reads (the last reading) and never claims the lowest or highest")
        check(bool(spec.get("runbook")) and "{{" not in spec["runbook"], f"{name}: has a runbook HyperDX accepts")
    check(len(alerts) == 64 and len(metrics) == 12, f"the default render has 64 Alerts and 12 Metrics ({len(alerts)}, {len(metrics)})")

    alerts2, _, text2 = render(root, f"defaultAlerts.sessionRelay.serviceName={OTHER_SERVICE}")
    check(all(alerts2[n].get("labels") == {"service.name": OTHER_SERVICE} for n in WANT),
          "one chart value moves the service name of all four alerts")
    check(DEFAULT_SERVICE not in text2 or all(DEFAULT_SERVICE not in str(alerts2[n]) for n in WANT),
          "the old service name is in none of the four after the value changes")
    check("%SESSION_RELAY_SERVICE%" not in text and "%SESSION_RELAY_SERVICE%" not in text2, "the token never reaches the render")

    # 1b. the silence alert: gated, and rendered from the same service-name value
    check(SILENT not in alerts, f"{SILENT} is not rendered by default (defaultAlerts.sessionRelay.enabled is false)")
    on, _, _ = render(root, "defaultAlerts.sessionRelay.enabled=true")
    added = sorted(set(on) - set(alerts))
    check(SILENT in on and SILENT in added and set(alerts) <= set(on) and len(on) == len(alerts) + len(added),
          f"{SILENT} renders with the switch on, and the switch only adds Alerts to the {len(alerts)} of the default render ({len(on)}: {added})")
    silent = on[SILENT]
    for k, v in {"thresholdType": "below", "threshold": 1, "interval": "15m"}.items():
        check(silent.get(k) == v, f"{SILENT}: spec.{k} = {silent.get(k)!r}, want {v!r}")
    check(not any(k in silent for k in ("groupBy", "metricRef", "aggregation", "source", "consecutiveWindows")),
          f"{SILENT}: a plain count of log rows across replicas (no groupBy, metricRef, aggregation, source)")
    check(silent.get("where") == f"ServiceName = '{DEFAULT_SERVICE}' AND ScopeName = 'krateo.llm.relay' AND "
                                 "LogAttributes['event.name'] = 'relay.heartbeat'", f"{SILENT}: the where pins service, scope and event")
    rb = silent.get("runbook", "")
    check(bool(rb) and "{{" not in rb and len(silent["description"]) + 2 + len(rb) <= 4096, f"{SILENT}: runbook is set and HyperDX-safe")
    on2, _, _ = render(root, "defaultAlerts.sessionRelay.enabled=true", f"defaultAlerts.sessionRelay.serviceName={OTHER_SERVICE}")
    check(f"ServiceName = '{OTHER_SERVICE}'" in on2[SILENT]["where"] and "%SESSION_RELAY_SERVICE%" not in on2[SILENT]["where"],
          f"{SILENT}: the one chart value moves its where too")

    # 2. the run
    minutes = 15
    with DB() as db:
        def run(name, rows, want, label, windows=None):
            _, mname, mtype, agg = WANT[name]
            table = "otel_metrics_sum" if mtype == "sum" else "otel_metrics_gauge"
            db.load(table, rows)
            spec = specs[name]
            v = db.value(table, mname, spec["labels"], agg, int(spec["interval"].rstrip("m")), spec.get("groupBy"),
                         windows or spec.get("consecutiveWindows") or 1)
            got = v >= spec["threshold"]
            check(got == want, f"{name}: {label}: value {v:g}, {'fires' if got else 'does not fire'}, want {'fire' if want else 'no fire'}")

        D = "sre-session-relay-metering-dropped"
        M = WANT[D][1]
        cum = lambda base, rise_age, step=2: (lambda age: base + (step if age <= rise_age else 0))

        # counter: fires
        run(D, points(M, minutes, cum(10, 5 * 60)), True, "the counter rose 5 minutes ago")
        run(D, points(M, minutes, lambda age: 10 + (1 if age <= 60 else 0)), True, "the counter rose by 1 at the last export")
        run(D, points(M, minutes, lambda age: 10 + (1 if age <= 840 else 0)), True,
            "the counter rose at the first point of the window (its predecessor is read)")
        run(D, points(M, minutes, lambda age: 500 if age > 300 else (0 if age > 180 else 3)), True,
            "restart (500 to 0, same start time; the first point is 0), then 3 drops: the increase after the reset fires")
        run(D, points(M, minutes, lambda age: 500 if age > 300 else (0 if age > 180 else 3),
                      start_age=lambda age: 86400 if age > 300 else 300), True,
            "restart with a new start time (the same series), first point 0, then 3 drops")
        rows = points(M, minutes, lambda age: 7, instance="pod-a") + points(M, minutes, cum(0, 240), instance="pod-b")
        run(D, rows, True, "two replicas, one flat and one rising")
        rows = points(M, minutes, lambda age: 7, instance="pod-a", upto=420) + \
            points(M, 6, lambda age: 0 if age > 120 else 4, instance="pod-b", start_age=420, since=420)
        run(D, rows, True, "pod replaced (old series stops), the new pod's counter rises from 0 to 4")

        # counter: quiet
        run(D, points(M, minutes, lambda age: 500 if age > 300 else 2), False,
            "blind spot: restart straight to 2 (a reset is clamped to 0, the 2 dropped before the first point is not seen)")
        rows = points(M, minutes, lambda age: 7, instance="pod-a", upto=420) + \
            points(M, 6, lambda age: 4, instance="pod-b", start_age=420, since=420)
        run(D, rows, False, "blind spot: a replacement pod's first point is already 4 (a new series has no predecessor)")
        run(D, points(M, minutes, lambda age: 123456), False, "a flat counter at a large cumulative value")
        run(D, points(M, minutes, cum(10, 20 * 60)), False, "the counter rose 20 minutes ago, flat since")
        run(D, [], False, "no points (an install with no relay)")
        run(D, points(M, minutes, lambda age: 500 if age > 300 else 0), False, "restart (500 to 0, same start time), flat at 0 after")
        run(D, points(M, minutes, lambda age: 500 if age > 300 else 0, start_age=lambda age: 86400 if age > 300 else 300),
            False, "restart (500 to 0) with a new start time, flat at 0 after")
        rows = points(M, minutes, lambda age: 7, instance="pod-a", upto=420) + \
            points(M, 6, lambda age: 0, instance="pod-b", start_age=420, since=420)
        run(D, rows, False, "pod replaced: the old series stops at 7, the new one starts at 0 and stays there")
        run(D, points(M, minutes, cum(10, 5 * 60), service=OTHER_SERVICE), False, "decoy: another service's rising counter, alone")
        rows = points(M, minutes, lambda age: 10) + points(M, minutes, cum(10, 5 * 60), service=OTHER_SERVICE)
        run(D, rows, False, "decoy: another service's rising counter next to a flat relay")
        rows = points("relay.metering.other", minutes, cum(10, 5 * 60))
        run(D, rows, False, "control: another metric of the relay does not count")
        # control: the same decoy under the other service name fires that service's alert
        db.load("otel_metrics_sum", points(M, minutes, cum(10, 5 * 60), service=OTHER_SERVICE))
        v = db.value("otel_metrics_sum", M, {"service.name": OTHER_SERVICE}, "increase", minutes)
        check(v >= 1, f"control: the decoy fixture is not a quiet series (it rises by {v:g} under its own name)")

        # gauges
        for name in ("sre-session-relay-creditstate-missing", "sre-session-relay-creditstate-corrupt"):
            G = WANT[name][1]
            high = 2 if name.endswith("corrupt") else 1
            run(name, points(G, minutes, lambda age: 0), False, "all 0")
            run(name, points(G, minutes, lambda age: high if age <= 300 else 0), True, f"{high} for the last 5 minutes")
            run(name, points(G, minutes, lambda age: high if age <= 60 else 0), True,
                f"a {high} at the last reading only: the last reading counts")
            run(name, points(G, minutes, lambda age: high if 300 < age <= 360 else 0), False,
                f"a single {high} inside the window, the last reading 0: not seen (a gauge is its last reading per interval)")
            run(name, points(G, minutes, lambda age: high if age > minutes * 60 + 60 else 0), False,
                f"a {high} that left the window")
            run(name, [], False, "no points (an install with no relay)")
            run(name, points(G, minutes, lambda age: high, service=OTHER_SERVICE), False, f"decoy: {high} under another service name")
            rows = points(G, minutes, lambda age: 0) + points(G, minutes, lambda age: high, service=OTHER_SERVICE)
            run(name, rows, False, f"decoy: {high} under another service name next to a healthy relay")
            run(name, points(G, minutes, lambda age: high, instance="pod-b") + points(G, minutes, lambda age: 0, instance="pod-a"),
                True, f"one of two replicas reports {high}")

        # unhealthy: the last reading of each of two 5-minute windows in a row, per pod. The relay reports 1 from start
        # until its first credit-state read (seconds), then 0 or 1 by health.
        U = "sre-session-relay-creditstate-unhealthy"
        G = WANT[U][1]
        check(specs[U].get("groupBy") == ["k8s.pod.name"], f"{U}: groupBy = {specs[U].get('groupBy')!r}, want ['k8s.pod.name']")

        def pts(pod, ages, value_at, service=DEFAULT_SERVICE):
            return [(G, age, value_at(age), service, pod, 86400) for age in ages]

        every = lambda step, top: range(top, 0, -step)
        run(U, pts("pod-a", every(10, 240), lambda age: 1 if age >= 230 else 0), False,
            "startup blip: 1 for 10 s (two exports), then 0 for the rest of the window")
        run(U, pts("pod-a", every(60, 480), lambda age: 1), True, "1 held for 8 minutes on one pod (the last reading of both windows)")
        run(U, pts("pod-a", every(60, 480), lambda age: 1) + pts("pod-b", every(60, 480), lambda age: 0), True,
            "1 held for 8 minutes on one pod while another pod is 0 (the healthy one does not mask)")
        run(U, pts("pod-a", every(60, 480), lambda age: 1 if age == 60 else 0), False,
            "a startup blip that is the last reading of the newest window only: one window is not enough")
        run(U, pts("pod-a", every(60, 480), lambda age: 1 if age == 60 else 0), True,
            "control: the same blip under ONE window fires, so the fixture is an artefact and not a quiet series", windows=1)
        run(U, pts("pod-a", every(60, 300), lambda age: 1), False, "1 held for 5 minutes only: the second window has no point of the pod")
        run(U, pts("pod-a", every(60, 480), lambda age: 1 if age > 120 else 0), False, "1 for 3 minutes then 0")
        run(U, pts("pod-a", every(60, 480), lambda age: 0 if age == 180 else 1), True,
            "a 0 inside the window, then 1: not seen (min is over series, each at its last reading), so it fires")
        run(U, pts("pod-a", every(60, 480), lambda age: 1, service=OTHER_SERVICE), False, "decoy: 1 held under another service name")
        run(U, pts("pod-a", every(60, 480), lambda age: 0) + pts("pod-a", every(60, 480), lambda age: 1, service=OTHER_SERVICE), False,
            "decoy: 1 held under another service name next to a healthy relay")
        run(U, pts("pod-a", every(60, 480), lambda age: 0), False, "all 0")
        run(U, [], False, "no points (an install with no relay)")
        run(U, pts("pod-old", every(60, 480), lambda age: 1 if age > 300 else 0) + pts("pod-new", every(10, 120), lambda age: 1 if age >= 110 else 0),
            False, "a rollout: the old pod's 1 left the window and the new pod's startup blip is followed by 0")

        # the silence alert: a below-1 count of heartbeat rows in the last 15 minutes
        SC = "krateo.llm.relay"
        HB = "relay.heartbeat"
        beats = lambda service=DEFAULT_SERVICE, upto=0, since=1080, event=HB: [
            (age, service, SC, event) for age in range(since, max(upto, 1) - 1, -60)]

        def silent_run(label, rows, want):
            db.load_logs(root, rows)
            n = db.rows(silent["where"], 15)
            got = n < silent["threshold"]
            check(got == want, f"{SILENT}: {label}: {n} heartbeat rows, {'fires' if got else 'does not fire'}, want {'fire' if want else 'no fire'}")

        silent_run("heartbeats every minute from one replica", beats(), False)
        silent_run("heartbeats from two replicas", beats() + beats(), False)
        silent_run("a pod replaced: the old replica's heartbeats stop 5 minutes ago, the new one's start",
                   beats(upto=300) + beats(since=300), False)
        silent_run("one replica of two went quiet (the other still beats)", beats(upto=1000) + beats(), False)
        silent_run("the last heartbeat 14 minutes ago", beats(upto=840), False)
        silent_run("heartbeats stopped 16 minutes ago", beats(since=1500, upto=960), True)
        silent_run("no rows at all while enabled (a relay is expected)", [], True)
        silent_run("decoy: another service's heartbeats alone", beats(service=OTHER_SERVICE), True)
        silent_run("decoy: another service's heartbeats next to a stopped relay",
                   beats(since=1500, upto=960) + beats(service=OTHER_SERVICE), True)
        silent_run("the relay's own rows without event.name (billing records) do not count",
                   [(age, DEFAULT_SERVICE, SC, None) for age in range(900, 0, -60)], True)
        silent_run("the heartbeat event from another scope does not count",
                   [(age, DEFAULT_SERVICE, "another.scope", HB) for age in range(900, 0, -60)], True)
        silent_run("control: the same rows with the heartbeat event and scope count",
                   [(age, DEFAULT_SERVICE, SC, HB) for age in range(900, 0, -60)], False)

    print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failing check(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
