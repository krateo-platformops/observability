#!/usr/bin/env python3
"""The queries in the runbooks run on ClickHouse 26.10.

An alert's description and runbook carry the queries a person copies. This test takes EVERY one of them from the RENDERED Alerts of krateo-observability (every tier
and every gate on), krateo-audit-worm, krateo-store-backup and krateo-page-monitor, and runs it on the pinned server with the chart's own tables and views, made by the
schema Job's own script. The certificate and Postgres backup alerts are krateo-observability's.

  1. Extraction. A query starts at SELECT or WITH and ends at a full stop before a space, at a semicolon, at a closing bracket it did not open, or at the end; a remark in
     brackets behind it ("needs a login that may read system") is not part of it. A SELECT that no query covers is red, so is a chart with fewer queries than expected.
     A placeholder in quotes ('<the authn namespace>') gets a value; one that is left over is red. SYSTEM ... VIEW and ALTER TABLE statements are run too, after the queries.
  2. Every query and statement is accepted by the server. The tables hold a few rows of each kind, so that a fault that needs a row shows.
  3. The three queries that name when a counter rose (krateo_collector_records_lost, krateo_collector_audit_records_lost, krateo.audit.queue.not_sent): over planted
     readings they give exactly the expected rows, with both times: a rise, a series without an earlier reading (from 0, and with no 0 at all), a restarted pod; a series
     without a rise, and one that rose more than 24 hours ago and stays level, give no row. Without a reading at the old value the column shows 1970, and the runbook says so.
     The query of sre-audit-page-check-stopped names exactly the days that differ, over days given in the query itself.
  4. Control: the text these runbooks had before is refused with code 184 (an aggregate inside an aggregate), and the extraction finds a query in a made-up text.

Every query is run and every refusal is listed; the test does not stop at the first.
Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/runbook-queries-docker.py [repo-root] [--also FILE.sql]     --also: one more query for krateo.audit.queue.not_sent, held to the same rows as the runbook's
Exit 0 = every expectation held.
"""
import importlib.util
import json
import pathlib
import re
import subprocess
import sys
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

NS = "krateo-system"
MAIN = "charts/krateo-observability"
# chart: (helm arguments, how many queries its texts hold at least)
OTHERS = {
    "charts/krateo-audit-worm": (["-f", "ci/signed-export-values.yaml", "--set", "export.verify.enabled=true", "--set", "export.verify.credentials.existingSecret.name=reader-keys",
                                  "--set", "compare.enabled=true"], 0),
    "charts/krateo-store-backup": (["-f", "ci/default-values.yaml"], 1),
    "charts/krateo-page-monitor": (["-f", "ci/default-values.yaml", "--set", "alerting.enabled=true"], 0),
}
MAIN_LEAST = 50
COUNTERS = {"sre-collector-losing-data": "krateo_collector_records_lost", "sre-collector-audit-records-lost": "krateo_collector_audit_records_lost",
            "sre-audit-queue-not-sent": "krateo.audit.queue.not_sent"}
PAGE = "sre-audit-page-check-stopped"
# the runbook query of sre-audit-queue-not-sent as it was up to 0.1.136
BEFORE_0137 = ("SELECT ServiceName AS service, ResourceAttributes['k8s.namespace.name'] AS namespace, ResourceAttributes['k8s.pod.name'] AS pod, Attributes['reason'] AS reason, "
               "cityHash64(ResourceAttributes, Attributes) AS series, StartTimeUnix AS counter_started, maxIf(Value, TimeUnix <= now() - INTERVAL 86400 SECOND) AS before, max(Value) AS now_value, "
               "now_value - before AS not_sent, maxIf(TimeUnix, Value <= before) AS last_reading_at_old_value, minIf(TimeUnix, Value > before) AS first_reading_at_new_value FROM otel_metrics_sum "
               "WHERE MetricName = 'krateo.audit.queue.not_sent' AND TimeUnix > now() - INTERVAL 172800 SECOND GROUP BY service, namespace, pod, reason, series, counter_started "
               "HAVING now_value > before ORDER BY not_sent DESC")
START = re.compile(r"\b(?:SELECT|WITH)\b")
STATEMENT = re.compile(r"\bSYSTEM (?:STOP|START|REFRESH) VIEW (?!was\b)[a-z][\w.]*|\bALTER TABLE [a-z][\w.]* [^,;]*?(?=[,;]|\.\s|$)")
REMARK = re.compile(r"\s+\([a-z]+(?: [a-z]+){2,}[^()]*\)$")
PLACEHOLDER = re.compile(r"'<([^<>']+)>'")
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    FAILS += not ok
    return ok


def end_of(text, i):
    """Where the query that starts at i ends."""
    depth, quote, j = 0, None, i
    quoted = i > 0 and text[i - 1] == '"'
    while j < len(text):
        c = text[j]
        if quote:
            if c == "\\":
                j += 2
                continue
            if c == quote:
                quote = None
        elif c in "'`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return j
        elif depth == 0 and (c == ";" or (c == '"' and quoted) or (c == "." and (j + 1 == len(text) or text[j + 1].isspace()))):
            return j
        j += 1
    return j


def queries(text):
    """([query], [statement], how many SELECTs no query covers)"""
    out, spans, i = [], [], 0
    while (m := START.search(text, i)):
        if m[0] == "WITH" and not re.match(r"WITH\s[^.;]*\bSELECT\b", text[m.start():]):
            i = m.end()
            continue
        e = end_of(text, m.start())
        out.append(REMARK.sub("", text[m.start():e].rstrip()))
        spans.append((m.start(), e))
        i = max(e, m.end())
    missed = sum(1 for m in re.finditer(r"\bSELECT\b", text) if not any(a <= m.start() < b for a, b in spans))
    rest = "".join(c if not any(a <= k < b for a, b in spans) else " " for k, c in enumerate(text))
    return out, [m[0].strip() for m in STATEMENT.finditer(rest)], missed


def fill(sql):
    """The placeholders in quotes get a value: a day where a day is asked for, else a word."""
    return PLACEHOLDER.sub(lambda m: "'2026-01-01'" if m[1] == "day" else "'krateo-system'" if "namespace" in m[1] else "'made-up'", sql)


def alerts_of(docs):
    return {d["metadata"]["name"]: d["spec"] for d in docs if d and d.get("kind") == "Alert"}


def render(root, chart, args):
    args = [str(root / chart / a) if a.startswith("ci/") else a for a in args]
    r = subprocess.run(["helm", "template", "x", str(root / chart), "-n", NS, *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"FAIL {chart} does not render: {r.stderr[-800:]}")
    return list(yaml.safe_load_all(r.stdout))


def run(srv, sql, fmt="TSV"):
    """(accepted, output or 'Code: N. ...')"""
    p = subprocess.run(["docker", "exec", srv.name, "clickhouse-client", "--user", "default", "--password=", "--session_timezone=UTC", "--format", fmt, "-q", sql], capture_output=True, text=True)
    if p.returncode == 0:
        return True, p.stdout
    m = re.search(r"Code: \d+.*", p.stderr, re.S)
    return False, re.sub(r"\s+", " ", m[0] if m else p.stderr)[:420]


def put(srv, table, rows):
    p = subprocess.run(["docker", "exec", "-i", srv.name, "clickhouse-client", "--user", "default", "--password=", "-q", f"INSERT INTO default.{table} FORMAT JSONEachRow"],
                       input="\n".join(json.dumps(r) for r in rows) + "\n", capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"FAIL rows for {table} refused: {p.stderr[-500:]}")


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + ".000000000"


def some_rows(now):
    """A few rows of each kind, so that a function that fails on a row's text is met."""
    res = {"k8s.namespace.name": NS, "k8s.pod.name": "pod-0", "telemetry.source": ""}
    lines = ["a line that is no JSON", json.dumps({"level": "info", "msg": "a line", "message": "a line", "time": "not a time", "count": "x"}), "{}", ""]
    logs = [{"Timestamp": stamp(now - 60), "ServiceName": "made-up", "Body": b, "ResourceAttributes": res, "LogAttributes": {}} for b in lines]
    for source in ("k8s-events", "k8s-objects"):
        logs.append({"Timestamp": stamp(now - 60), "ServiceName": "", "ResourceAttributes": {**res, "telemetry.source": source}, "LogAttributes": {"k8s.resource.name": "compositiondefinitions"},
                     "Body": json.dumps({"type": "ADDED", "object": {"reason": "Made", "message": "made up", "involvedObject": {"kind": "Pod", "namespace": NS, "name": "p"}},
                                         "metadata": {"name": "d", "namespace": NS, "generation": 1}, "status": {"conditions": [{"type": "Ready", "status": "False", "reason": "Made", "lastTransitionTime": "not a time"}]}})})
    metric = {"ResourceAttributes": res, "ServiceName": "made-up", "Attributes": {"stat": "records"}, "StartTimeUnix": stamp(now - 600), "TimeUnix": stamp(now - 60), "MetricName": "made_up", "Value": 1}
    span = {"Timestamp": stamp(now - 60), "TraceId": "0" * 31 + "1", "SpanId": "0" * 15 + "1", "SpanName": "made-up", "ServiceName": "made-up", "ResourceAttributes": res, "SpanAttributes": {"http.route": "/"}}
    return {"otel_logs": logs, "otel_metrics_sum": [metric], "otel_metrics_gauge": [metric], "otel_traces": [span]}


MIN, HOUR = 60, 3600
# pod: [(the counter's start, [(age of the reading in seconds, value)])]; the comparison is with the last value that is older than 24 hours
SERIES = {
    "rise": [(40 * HOUR, [(30 * HOUR, 3), (25 * HOUR, 3), (23 * HOUR, 3), (2 * HOUR, 3), (1 * HOUR, 8), (30 * MIN, 8)])],
    "from-zero": [(5 * HOUR, [(4 * HOUR, 0), (3 * HOUR, 2), (2 * HOUR, 2)])],
    "no-zero": [(4 * HOUR, [(3 * HOUR, 7), (1 * HOUR, 7)])],
    "restarted": [(40 * HOUR, [(30 * HOUR, 9), (11 * HOUR, 9)]), (10 * HOUR, [(9 * HOUR, 0), (8 * HOUR, 1), (7 * HOUR, 1)])],
    "no-rise": [(40 * HOUR, [(30 * HOUR, 4), (1 * HOUR, 4)])],
    "rose-earlier": [(47 * HOUR, [(46 * HOUR, 1), (30 * HOUR, 6), (25 * HOUR, 6), (23 * HOUR, 6), (1 * HOUR, 6)])],
}
# pod: (before, now, the rise, age of the last reading at the old value or None, age of the first reading at the new one), worked out by hand from SERIES
WANT = {"rise": (3, 8, 5, 2 * HOUR, 1 * HOUR), "from-zero": (0, 2, 2, 4 * HOUR, 3 * HOUR), "no-zero": (0, 7, 7, None, 3 * HOUR), "restarted": (0, 1, 1, 9 * HOUR, 8 * HOUR)}


def plant_counter(srv, metric, now):
    rows = []
    for pod, runs in SERIES.items():
        for start, readings in runs:
            for age, value in readings:
                rows.append({"ResourceAttributes": {"k8s.namespace.name": NS, "k8s.pod.name": pod}, "ServiceName": "made-up", "Attributes": {"reason": "queue_full", "exporter": "clickhouse"},
                             "StartTimeUnix": stamp(now - start), "TimeUnix": stamp(now - age), "MetricName": metric, "Value": value})
    put(srv, "otel_metrics_sum", rows)


def moment(text):
    """A time as (seconds, nanoseconds): the server writes the fraction or leaves it out, by the column's type."""
    base, _, fraction = text.partition(".")
    return time.strptime(base, "%Y-%m-%d %H:%M:%S")[:6], int((fraction + "0" * 9)[:9])


def judge_days(srv, sql):
    """The query that names the days on which the audit log and the page's table differ, over days given in the query itself: no row is written."""
    for table, days in (("krateo_audit", "20, 20, 21, 21, 21, 23"), ("krateo_audit_page_data", "20, 20, 21, 22, 23")):
        part = f"FROM {table} GROUP BY"
        if not check(sql.count(part) == 1, f"{PAGE}: the query reads {table} once"):
            return
        sql = sql.replace(part, f"FROM (SELECT toDateTime('2026-01-01 12:00:00') + toIntervalDay(arrayJoin([{days}]) - 1) AS Timestamp) GROUP BY")
    ok, out = run(srv, sql)
    got = sorted(out.strip().splitlines()) if ok else out
    want = ["2026-01-21\t3\t1", "2026-01-22\t0\t1"]
    check(got == want, f"{PAGE}: the query names the two days that differ, with both counts, and no other: {got}{'' if got == want else ', want ' + str(want)}")


def judge_counter(srv, label, sql, now):
    ok, out = run(srv, sql, "JSONEachRow")
    if not check(ok, f"{label}: the query about the rise is accepted{'' if ok else ': ' + out}"):
        return
    got = {}
    for line in out.splitlines():
        r = json.loads(line)
        rise = r.get("lost", r.get("not_sent"))
        got.setdefault(r["pod"], []).append((float(r.get("before", r.get("value_before"))), float(r["now_value"]), float(rise), moment(r["last_reading_at_old_value"]), moment(r["first_reading_at_new_value"])))
    for pod, (before, value, rise, old, new) in WANT.items():
        want = [(float(before), float(value), float(rise), moment(stamp(now - old) if old else "1970-01-01 00:00:00"), moment(stamp(now - new)))]
        check(got.get(pod) == want, f"{label}: {pod}: {got.get(pod)}{'' if got.get(pod) == want else ', want ' + str(want)}")
    check("no-rise" not in got, f"{label}: a series without a rise gives no row")
    check("rose-earlier" not in got, f"{label}: a series that rose more than 24 hours ago and stays level gives no row")
    check(set(got) <= set(SERIES), f"{label}: rows for no other pod ({sorted(set(got) - set(SERIES))})")


def main():
    argv, also = sys.argv[1:], None
    if "--also" in argv:
        k = argv.index("--also")
        also = pathlib.Path(argv[k + 1]).read_text().strip()
        del argv[k:k + 2]
    root = pathlib.Path(argv[0] if argv else ".").resolve()
    spec = importlib.util.spec_from_file_location("billing_views_docker", HERE / "billing-views-docker.py")
    B = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(B)

    values = yaml.safe_load((root / MAIN / "values.yaml").read_text())["defaultAlerts"]
    gates = [x for g in sorted(values["gates"]) for x in ("--set", f"defaultAlerts.gates.{g}=true")]
    every = ["--set", "global.clickhouseDefaultUser.closed=false", "--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true",
             "--set", "defaultAlerts.certificateProbe.expected=true", *gates]
    docs = B.render(root, *every)
    main_alerts = alerts_of(docs)
    # the rules that stand in where container logs are not collected render only there, so their texts come from that render
    stand_in = {a["name"] for a in values["alerts"] if a.get("gate") == "withoutContainerLogs"}
    main_alerts.update({n: a for n, a in alerts_of(B.render(root, *every, "--set", "defaultAlerts.containerLogs=false")).items() if n in stand_in})
    missing = sorted({a["name"] for a in values["alerts"]} - set(main_alerts))
    check(not missing, f"krateo-observability: all {len(values['alerts'])} alerts render with every gate on (missing: {missing})")

    # a chart with an Alert of its own that this test does not know would publish its queries unrun
    with_alerts = {"charts/" + f.relative_to(root / "charts").parts[0] for f in (root / "charts").glob("*/templates/**/*") if f.is_file() and re.search(r"^\s*kind: Alert\s*$", f.read_text(), re.M)}
    check(with_alerts == {MAIN, *OTHERS}, f"every chart with an Alert is in this test (charts with one: {sorted(with_alerts)})")

    found, statements = [], []   # (chart, alert, field, number in the field, sql)
    for chart, alerts, least in [(MAIN, main_alerts, MAIN_LEAST)] + [(c, alerts_of(render(root, c, a)), n) for c, (a, n) in OTHERS.items()]:
        check(bool(alerts), f"{chart}: {len(alerts)} alerts render")
        before = len(found)
        for name, a in sorted(alerts.items()):
            for field in ("description", "runbook"):
                qs, sts, missed = queries(a.get(field) or "")
                found += [(chart.split("/")[1], name, field, k, fill(s)) for k, s in enumerate(qs, 1)]
                statements += [(chart.split("/")[1], name, field, k, fill(s)) for k, s in enumerate(sts, 1)]
                if missed:
                    check(False, f"{name}.{field}: {missed} SELECT outside every query found")
        check(len(found) - before >= least, f"{chart}: {len(found) - before} queries in its alerts' texts, at least {least}")
    if not check(bool(found), f"{len(found)} queries and {len(statements)} statements to run"):
        sys.exit(1)
    for chart, name, field, k, sql in found + statements:
        left = re.findall(r"<[A-Za-z][^<>=']*>|%[A-Z_]{3,}%|\{\{", sql)
        if left:
            check(False, f"{name}.{field} {k}: placeholders left over {left}")
    sample = "1. Look: SELECT a, 'x. y' FROM t WHERE f(b) = '<the authn namespace>' (needs a login that may read system). 2. Then SYSTEM STOP VIEW v, ALTER TABLE t DROP PARTITION '<day>', and see."
    qs, sts, missed = queries(sample)
    check(([fill(q) for q in qs], [fill(s) for s in sts], missed) == (["SELECT a, 'x. y' FROM t WHERE f(b) = 'krateo-system'"], ["SYSTEM STOP VIEW v", "ALTER TABLE t DROP PARTITION '2026-01-01'"], 0),
          f"control: a made-up text gives its query and its two statements ({qs}, {sts}, {missed})")

    srv, _ = B.start(next(x for x in docs if x["kind"] == "ClickHouseCluster"))
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            sys.exit(1)
        check(run(srv, "SELECT version()")[1].startswith("26.10."), f"the server is {run(srv, 'SELECT version()')[1].strip()}")
        srv.load_schema(B.schema_cm(docs))
        rc, log = srv.apply()
        check(rc == 0, f"the schema Job's script made the tables ({(log.strip().splitlines() or ['no output'])[-1][-160:]})")
        now = int(time.time())
        for table, rows in some_rows(now).items():
            put(srv, table, rows)

        refused = []
        for kind, items in (("query", found), ("statement", statements)):
            for chart, name, field, k, sql in items:
                ok, out = run(srv, sql)
                if not ok:
                    refused.append(name)
                    print(f"REFUSED {chart} {name}.{field} {kind} {k}: {out}\n        {sql[:300]}", flush=True)
                check(ok, f"{name}.{field} {kind} {k} runs")
        print(f"     {len(found)} queries and {len(statements)} statements were run, {len(refused)} refused: {sorted(set(refused))}", flush=True)

        ok, out = run(srv, BEFORE_0137)
        check(not ok and out.startswith("Code: 184."), f"control: the text before 0.1.137 is refused with code 184 ({out[:200]})")
        for alert, metric in COUNTERS.items():
            plant_counter(srv, metric, now)
            mine = [q for _, name, field, _, q in found if name == alert and field == "runbook" and f"'{metric}'" in q]
            if check(len(mine) == 1, f"{alert}: one query of its runbook reads {metric} ({len(mine)})"):
                judge_counter(srv, alert, mine[0], now)
        days = [q for _, name, field, _, q in found if name == PAGE and field == "runbook" and "krateo_audit_page_data" in q]
        if check(len(days) == 1, f"{PAGE}: one query of its runbook compares the days ({len(days)})"):
            judge_days(srv, days[0])
        if also:
            judge_counter(srv, "the query given with --also", also, now)
        for alert in COUNTERS:
            a = main_alerts[alert]
            r, d = len(a["runbook"]), len(a["description"])
            check("1970: no earlier reading" in a["runbook"], f"{alert}: the runbook says what 1970 means")
            check(r <= 3072 and d + 2 + r <= 4096, f"{alert}: HyperDX takes the texts (runbook {r} of 3072, together {d + 2 + r} of 4096)")
    finally:
        subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
    print(f"{'FAILED' if FAILS else 'OK'}: {FAILS} failed check(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
