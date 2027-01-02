#!/usr/bin/env python3
"""Five alerts of krateo-observability 0.1.147, run as rendered in ClickHouse.

  sre-kyverno-requests-dropped          a line of Kyverno in 24 hours that says the number of its update requests exceeds its threshold
  sre-kyverno-queue-long                every reading of kyverno_updaterequest_total in 15 minutes at least defaultAlerts.kyverno.queueAtLeast
  sre-control-plane-rollback-repeated   more than 3 lines "rolling back release" of a virtual cluster's control plane in 10 minutes, per namespace (off by default)
  sre-usage-not-written                 at least 10 failed writes of the usage collector in 30 minutes, per tenant (off by default)
  sre-usage-window-lost                 one line of the usage collector in 24 hours that says a window of usage is given up (off by default, the same switch)

1. Render. The first two with the default values, the other three only with their switch; severity, interval, threshold, no groupBy and no metricRef; HyperDX takes the texts.
2. Run, in a throwaway ClickHouse, over both forms of otel_logs: the one the chart makes (ordered by Timestamp) and the older one (ordered by TimestampTime). An alert FIRES when its
   where counts at least `threshold` rows in the last interval. All five are gates, so the rows counted are any log rows, and ordinary rows are always there.
     at the threshold it fires, one below it is silent; the same text from another program, another namespace, a copied pod or over OTLP is silent; lines older than the time looked at
     do not count; two namespaces or two tenants just below the threshold are silent; with one of them at it, the runbook's query names that one only, and no text of a line
     the queue: two copies that report 60 each are not 120; one reading below the limit keeps it silent; no reading, or too few, keep it silent (the limit its text names)
3. Lines with colour codes, tabs and JSON (tests/fixtures: made-up values). Kyverno's, the control plane's and "post failed" follow real ones; the two about a window given up follow the program's source. The chart's own `logs` pipeline stores them, in the pinned collector
   image, from log files as the kubelet writes them: the colour codes are taken out, tabs and JSON stay, namespace, pod and container come from the file's path. k8sattributes needs a cluster and is left
   out; the pods' labels are added here. Each alert fires on them, also where the codes were left in. No row that an alert about a tenant counts, and no answer of a runbook's query, is a line of that program.
4. Planted: a where with one thing wrong gives the other answer on the same rows, so a case above would be red.

Run: python3 tests/kyverno-and-tenant-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import platform
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import chart_schema  # noqa: E402
import line_source  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)
spec = importlib.util.spec_from_file_location("scripts", HERE / "script-output-docker.py")
so = importlib.util.module_from_spec(spec)
spec.loader.exec_module(so)  # the chart's log pipeline over log files as the kubelet writes them

DROPPED, LONG, ROLLBACK, USAGE, LOST = "sre-kyverno-requests-dropped", "sre-kyverno-queue-long", "sre-control-plane-rollback-repeated", "sre-usage-not-written", "sre-usage-window-lost"
GATES = ("--set", "defaultAlerts.gates.controlPlaneRollback=true", "--set", "defaultAlerts.gates.usageNotWritten=true")
WANT = {DROPPED: ("High", "5m"), LONG: ("Medium", "5m"), ROLLBACK: ("Medium", "5m"), USAGE: ("High", "5m"), LOST: ("High", "5m")}
THRESHOLD_LINE = "the number of updaterequests exceeds the threshold"
ROLLBACK_LINE = "rolling back release"
USAGE_LINE = "post failed; retried next poll"
REFUSED_LINE, LATE_LINE = "showback refused the window; not retried", "window dropped after the late limit"
SECRET = "made-up-text-of-a-line"   # stands in every line, and may stand in no answer


def ago(minutes):
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)


def line(minutes, body, ns, pod, container, scope="", **labels):
    """One line of a container's log file as the node collector stores it, `minutes` ago."""
    r = da.log_row(ago(minutes), body, pod.rsplit("-", 2)[0])
    r["ResourceAttributes"] = {"telemetry.source": "", "k8s.namespace.name": ns, "k8s.pod.name": pod, "k8s.container.name": container, **labels}
    r["LogAttributes"] = {"log.file.path": f"/var/log/pods/{ns}_{pod}_11111111-2222-3333-4444-555555555555/{container}/0.log"}
    r["ScopeName"] = scope
    return r


def ordinary():
    return [line(m, {"level": "info", "msg": "listening"}, "krateo-system", "svc-7d9f-x", "svc") for m in range(0, 40, 2)]


def kyverno(minutes, text=THRESHOLD_LINE, ns="kyverno", pod="kyverno-background-controller-7d9f-x", container="controller", **kw):
    return line(minutes, f"{ago(minutes).isoformat()}Z ERR background/made-up.go:1 > {text} name={SECRET}", ns, pod, container, **kw)


def rollback(minutes, ns="tenant-a", text=ROLLBACK_LINE, pod="a-0", container="syncer", **kw):
    return line(minutes, f"{ago(minutes).isoformat()}Z\tINFO\tdeploy/made-up.go:1\t{text}\t{{\"release\": \"{SECRET}\"}}", ns, pod, container, **kw)


def usage(minutes, tenant="alpha", container="child-reader", ns="krateo-system", scope="", labels=None, **over):
    body = {"time": ago(minutes).isoformat() + "Z", "level": "ERROR", "msg": USAGE_LINE, "logger": "child-reader", "tenant": tenant, "err": SECRET, **over}
    return line(minutes, {k: v for k, v in body.items() if v is not None}, ns, "cmp-usage-collector-7d9f-x", container, scope, **(labels or {}))


# the programs' own lines: case -> (fixture, which of its lines, namespace, pod, container, the pod's labels)
CHILD_READER = ("krateo-system", "cmp-usage-collector-child-reader-7d9f8c6b5-abcde", "child-reader", {"app.kubernetes.io/name": "cmp-usage-collector", "app.kubernetes.io/component": "child-reader"})
PROGRAMS = {
    "admission": ("kyverno-queue-full-lines.txt", slice(0, 2), "kyverno", "kyverno-admission-controller-5c9d8f7b6-abcde", "kyverno", {"app.kubernetes.io/component": "admission-controller"}),
    "background": ("kyverno-queue-full-lines.txt", slice(2, 3), "kyverno", "kyverno-background-controller-6b7c8d9f5-abcde", "controller", {"app.kubernetes.io/component": "background-controller"}),
    "control-plane": ("control-plane-rollback-lines.txt", slice(0, 8), "tenant-a", "example-platform-6b7c8d9f5-abcde", "syncer", {"app": "vcluster", "release": "example-platform"}),
    "usage": ("usage-collector-lines.jsonl", slice(0, 3), *CHILD_READER),
}


def written(case):
    fixture, part = PROGRAMS[case][:2]
    return (HERE / "fixtures" / fixture).read_bytes().decode().rstrip("\n").split("\n")[part]


def collected(root):
    """{case: its lines as rows, as the chart's collector stores them}; the time is set by the case that uses a row."""
    relay, image = so.gw.daemonset(root)
    todo = [(case, so.folder(ns, pod, container, i), "stderr", written(case)) for i, (case, (_, _, ns, pod, container, _)) in enumerate(PROGRAMS.items())]
    got, raw, log = so.run(image, so.agent_config(relay, relay["processors"]["transform"]), todo, so.PATH)
    da.check(not so.errors(log) and set(got) == set(PROGRAMS), f"the collector ran the chart's pipeline without an error, and every file arrived ({sorted(got)}) {so.errors(log)[:1]}")
    da.check(set(so.gw.file_scopes(raw)) == {("", "")}, "a line from a file has no scope")
    out = {}
    for case, (_, _, ns, pod, container, labels) in PROGRAMS.items():
        recs, sent = got.get(case) or [], written(case)
        da.check([lr["body"].get("stringValue") for _, lr in recs] == [re.sub("\x1b\\[[0-9;]*m", "", x) for x in sent], f"{case}: {len(sent)} line(s), a row each, stored as written without the colour codes")
        da.check(all((res.get("k8s.namespace.name"), res.get("k8s.pod.name"), res.get("k8s.container.name")) == (ns, pod, container) and "telemetry.source" not in res for res, _ in recs),
                 f"{case}: namespace, pod and container come from the file's path")
        da.check([lr.get("severityText", "") for _, lr in recs] == [json.loads(x)["level"] if x.startswith("{") else "" for x in sent], f"{case}: a JSON line has its level, a plain one none")
        out[case] = []
        for res, lr in recs:
            r = da.log_row(ago(0), lr["body"]["stringValue"], pod.rsplit("-", 2)[0])
            r.update({"SeverityText": lr.get("severityText", ""), "ResourceAttributes": {**{k: str(v) for k, v in res.items()}, **labels}, "LogAttributes": {k: str(v) for k, v in lr["attributes"].items()}, "ScopeName": ""})
            out[case].append(r)
    return out


def at(minutes, row, **body):
    """That row, `minutes` ago; body: fields of its JSON line with another value."""
    r = {**row, "Timestamp": ago(minutes).strftime("%Y-%m-%d %H:%M:%S.%f")}
    if body:
        r["Body"] = json.dumps({**json.loads(row["Body"]), **body}, separators=(",", ":"))
    return r


def spread(n, first, last, make, **kw):
    """n lines, evenly from `first` to `last` minutes ago."""
    return [make(first - (first - last) * i / max(n - 1, 1), **kw) for i in range(n)]


def main():
    if platform.system() == "Darwin":
        sys.exit("this test needs a Linux machine with Docker")
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    default, alerts = da.render(root), da.render(root, *GATES)
    da.check(DROPPED in default and LONG in default, "the two alerts about Kyverno render with the default values")
    da.check(not {ROLLBACK, USAGE, LOST} & set(default), "the other three do not")
    da.check(set(alerts) - set(default) == {ROLLBACK, USAGE, LOST}, f"their switches add these three and nothing else ({sorted(set(alerts) ^ set(default))})")
    if not set(WANT) <= set(alerts):
        sys.exit(1)
    for n, (severity, interval) in WANT.items():
        a = alerts[n]
        for k, v in {"threshold": 1, "thresholdType": "above", "interval": interval, "severity": severity}.items():
            da.check(a.get(k) == v, f"{n}: spec.{k} = {a.get(k)!r}, want {v!r}")
        da.check(not any(k in a for k in ("groupBy", "metricRef", "aggregation")), f"{n}: a count of log rows")
        d, r = a.get("description", ""), a.get("runbook", "")
        da.check(0 < len(r) <= 3072 and len(d) + 2 + len(r) <= 4096 and "{{" not in r and "%" not in a["where"] + d + r, f"{n}: HyperDX takes the texts ({len(d) + 2 + len(r)} characters), no token is left")
        da.check("OK" in d or "silent" in d, f"{n}: the description names its limit")
    da.check("when the program itself is gone it writes no line" in alerts[USAGE]["description"] and "when the program itself is gone it writes no line" in alerts[LOST]["description"] and "without readings it is silent" in alerts[LONG]["description"], "the two limits that a pod alert has to cover are named")

    def changed(name, old, new):
        w = alerts[name]["where"]
        if old not in w:
            raise SystemExit(f"FAIL {name}: the where does not hold {old}")
        return w.replace(old, new)

    tokens = line_source.tokens(root)
    real = collected(root)
    if [len(real[c]) for c in PROGRAMS] != [2, 1, 8, 3]:
        sys.exit(1)
    coloured = {c: [{**r, "Body": x} for r, x in zip(real[c], written(c))] for c in ("admission", "background", "control-plane")}

    with da.DB(root) as db:
        chart_ddl = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        chart_ddl = re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", chart_ddl).rstrip().rstrip(";")
        older = re.sub(r"\nTTL [^\n]*", "", db.ddl)
        da.check("ORDER BY (ServiceName, TimestampTime" in older and "ORDER BY (ServiceName, TimestampTime" not in chart_ddl, "the two forms of otel_logs are two")

        def readings(rows):
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
            if rows:
                da.ch(db.port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value, Flags) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', '{ns}', 'k8s.pod.name', '{pod}'), 'kyverno-background-controller', map('resource_namespace', 'kyverno'), toDateTime64(0, 9), now64(9) - toIntervalMillisecond({int(m * 60000)}), '{metric}', {v}, {flags[0] if flags else 0})"
                    for m, pod, v, ns, metric, *flags in rows))

        def fires(name, label, rows, want, where=None, gauge=()):
            rows = ordinary() + rows
            readings(list(gauge))
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")
            minutes = int(alerts[name]["interval"].rstrip("m"))
            n = int(da.ch(db.port, f"SELECT count() FROM otel_logs WHERE ({where or alerts[name]['where']}) AND Timestamp >= now() - INTERVAL {minutes} MINUTE"))
            got = n >= alerts[name]["threshold"]
            da.check(got == want, f"[{form}] {name}: {label}: {'fires' if got else 'silent'}, want {'fires' if want else 'silent'}")

        def shows(name, label, want=0, where=None):
            """How many of the rows the alert counts are lines of a control plane or of the usage collector."""
            n = int(da.ch(db.port, f"SELECT count() FROM otel_logs WHERE ({where or alerts[name]['where']}) AND Timestamp >= now() - INTERVAL 5 MINUTE AND "
                                   f"(position(Body, '{SECRET}') > 0 OR ResourceAttributes['k8s.container.name'] IN ('syncer', 'child-reader'))"))
            da.check((n > 0) == bool(want), f"[{form}] {name}: {label}: {n} of the rows it counts are the program's own, want {'some' if want else 'none'}")

        def ask(name):
            m = re.search(r"(SELECT .*? LIMIT \d+) \.", alerts[name]["runbook"])
            if not m:
                raise SystemExit(f"FAIL {name}: the runbook carries no query")
            text = da.ch(db.port, m[1].replace("<the Kyverno namespace>", "kyverno") + " FORMAT JSONEachRow")
            da.check(SECRET not in text, f"[{form}] {name}: the runbook's query shows no text of a line")
            return [json.loads(x) for x in text.splitlines() if x]

        for form, ddl in (("the chart's table", chart_ddl), ("the older table", older)):
            da.ch(db.port, "DROP TABLE otel_logs SYNC")
            da.ch(db.port, ddl)

            # 0. the lines the programs write, as the collector stores them, and with the colour codes left in
            stored = "the program's own lines as stored"
            n, where = DROPPED, alerts[DROPPED]["where"]
            for kind, rows in (("as stored", real), ("with the colour codes", coloured)):
                for case in ("admission", "background"):
                    for i, r in enumerate(rows[case]):
                        fires(n, f"the program's own lines {kind}, {case} {i + 1}", [at(2, r)], True)
                        fires(n, f"planted: one word changed, {case} {i + 1} {kind}", [at(2, r)], False, changed(n, "'the number of updaterequests exceeds the threshold'", "'the count of updaterequests exceeds the threshold'"))
                        fires(n, f"planted: a field instead of the sentence, {case} {i + 1} {kind}", [at(2, r)], False, changed(n, "'the number of updaterequests exceeds the threshold'", "'threshold=1000'"))
            fires(n, "planted: a field with the right number, the colour codes left in", [at(2, coloured["admission"][0])], False, changed(n, "'the number of updaterequests exceeds the threshold'", "'threshold=250'"))
            fires(n, "planted: the admission controller only, a line of the background controller", [at(2, {**real["background"][0], "ResourceAttributes": {k: v for k, v in real["background"][0]["ResourceAttributes"].items() if "/" not in k}})], False,
                  changed(n, tokens["%OWN_KYVERNO%"], "ResourceAttributes['k8s.container.name'] = 'kyverno'"))
            n = ROLLBACK
            for kind, rows in (("as stored", real), ("with the colour codes", coloured)):
                lines = [at(9.5 - 1.2 * i, r) for i, r in enumerate(rows["control-plane"])]   # a pair each time: the reason, then the line about the roll-back
                fires(n, f"the program's own lines {kind}", lines, True)
                got = ask(n)
                da.check([(r["namespace"], int(r["lines"])) for r in got] == [("tenant-a", 4)], f"[{form}] {n}: the query counts the line about the roll-back only, not the one before it: {got}")
                shows(n, f"the lines {kind}")
                shows(n, f"planted: without the last condition, the lines {kind}", 1, changed(n, " AND " + tokens["%OTHER_ROWS%"], ""))
                fires(n, f"planted: one word changed {kind}", lines, False, changed(n, "'rolling back release'", "'rolling back releases'"))
                fires(n, f"planted: only lines of level ERROR {kind}", lines, False, changed(n, "positionCaseInsensitive(Body, 'rolling back release') > 0", "positionCaseInsensitive(Body, 'rolling back release') > 0 AND position(Body, 'ERROR') > 0"))
                fires(n, f"only the lines before it {kind}", lines[::2] * 2, False)
            failed, refused, late = real["usage"]
            n, lines = USAGE, [at(29.5 - 3.2 * i, failed) for i in range(10)]
            fires(n, stored, lines, True)
            got = ask(n)
            da.check([(r["tenant"], int(r["lines"])) for r in got] == [("tenant-a", 10)], f"[{form}] {n}: the query names the tenant: {got}")
            shows(n, stored)
            shows(n, "planted: without the last condition", 1, changed(n, " AND " + tokens["%OTHER_ROWS%"], ""))
            fires(n, "planted: the field component, which the lines do not have", lines, False, changed(n, "JSONExtractString(Body, 'logger')", "JSONExtractString(Body, 'component')"))
            fires(n, "planted: one word changed", lines, False, changed(n, "'post failed; retried next poll'", "'post failed; retried next time'"))
            n = LOST
            for label, r in (("refused", refused), ("too late", late)):
                fires(n, f"{stored}, {label}", [at(2, r)], True)
                shows(n, label)
                shows(n, f"planted: without the last condition, {label}", 1, changed(n, " AND " + tokens["%OTHER_ROWS%"], ""))
                fires(n, f"planted: the field component, {label}", [at(2, r)], False, changed(n, "JSONExtractString(Body, 'logger')", "JSONExtractString(Body, 'component')"))
            fires(n, "planted: one word changed, refused", [at(2, refused)], False, changed(n, "'showback refused the window; not retried'", "'showback refused the window; not repeated'"))
            fires(n, "planted: one word changed, too late", [at(2, late)], False, changed(n, "'window dropped after the late limit'", "'window dropped after the last limit'"))
            fires(n, "both lines, two tenants", [at(2, refused), at(3, late)], True)
            got = ask(n)
            da.check(sorted((r["tenant"], r["what"], int(r["lines"])) for r in got) == [("tenant-a", REFUSED_LINE, 1), ("tenant-b", LATE_LINE, 1)] and set(got[0]) == {"tenant", "what", "lines", "first_line", "last_line"},
                     f"[{form}] {n}: the query names both tenants and which line it was: {got}")

            # 1. the line of Kyverno
            n = DROPPED
            fires(n, "no line", [], False)
            fires(n, "one line", [kyverno(2)], True)
            got = ask(n)
            da.check(len(got) == 1 and got[0]["pod"] == "kyverno-background-controller-7d9f-x" and int(got[0]["lines"]) == 1, f"[{form}] {n}: the query names the pod: {got}")
            fires(n, "one line of the admission controller, as JSON", [line(2, {"level": "error", "msg": THRESHOLD_LINE, "count": 1000}, "kyverno", "kyverno-admission-controller-7d9f-x", "kyverno")], True)
            fires(n, "a container of another name with Kyverno's label", [kyverno(2, container="main", **{"app.kubernetes.io/component": "background-controller"})], True)
            fires(n, "the background controller without a label, another release name", [kyverno(2, pod="policies-background-controller-7d9f-x")], True)
            fires(n, "another of Kyverno's controllers", [kyverno(2, pod="kyverno-cleanup-controller-7d9f-x", **{"app.kubernetes.io/component": "cleanup-controller"})], False)
            fires(n, "a line that was stored late, 6 minutes old", [kyverno(6)], True)
            fires(n, "a line 23 hours old", [kyverno(23 * 60)], True)
            fires(n, "a line 25 hours old", [kyverno(25 * 60)], False)
            fires(n, "planted: a shorter time", [kyverno(60)], False, changed(n, "INTERVAL 86400 SECOND", "INTERVAL 900 SECOND"))
            fires(n, "another line of Kyverno with some of the words", [kyverno(2, "the number of policies exceeds the threshold")], False)
            fires(n, "another program in the same namespace", [kyverno(2, pod="reporter-7d9f-x", container="reporter")], False)
            fires(n, "the same program in another namespace", [kyverno(2, ns="tenant-a", pod="kyverno-background-controller-7d9f-x-kyverno-x-a")], False)
            fires(n, "the same line sent over OTLP", [kyverno(2, scope="example/library")], False)
            fires(n, "planted: without the program", [kyverno(2, pod="reporter-7d9f-x", container="reporter")], True, changed(n, " AND " + tokens["%OWN_KYVERNO%"], ""))
            fires(n, "planted: without the namespace", [kyverno(2, ns="tenant-a", pod="kyverno-background-controller-7d9f-x-kyverno-x-a")], True, changed(n, " = 'kyverno' AND", " != '' AND"))
            other = da.render(root, "--set", "defaultAlerts.kyverno.namespace=policies")[n]["where"]
            fires(n, "defaultAlerts.kyverno.namespace names another one: its line", [kyverno(2, ns="policies")], True, other)
            fires(n, "the same, a line of the old one", [kyverno(2)], False, other)

            # 2. the queue
            n = LONG

            def copy(value, pod="kyverno-background-controller-a", first=14.5, last=0.5, ns="kyverno", metric="kyverno_updaterequest_total", dip=None):
                """A reading a minute from `first` to `last` minutes ago; dip: (which reading, value)."""
                out = [[first - i, pod, value, ns, metric] for i in range(int(round(first - last)) + 1)]
                if dip:
                    out[dip[0]][2] = dip[1]
                return out
            two = copy(60) + copy(60, "kyverno-background-controller-b")
            dip = copy(150, dip=(7, 99))
            fires(n, "no reading at all (the limit its text names)", [], False)
            fires(n, "100 in every reading of 15 minutes", [], True, gauge=copy(100))
            fires(n, "99", [], False, gauge=copy(99))
            fires(n, "two copies that report 60 each are not 120", [], False, gauge=two)
            fires(n, "two copies that report 150 each", [], True, gauge=copy(150) + copy(150, "kyverno-background-controller-b"))
            got = ask(n)
            da.check(len(got) >= 14 and all(float(r["least"]) == float(r["most"]) == 150 and int(r["copies"]) == 2 for r in got), f"[{form}] {n}: the query shows each minute, both copies, nothing added up ({len(got)} rows)")
            fires(n, "one reading of 99 among readings of 150", [], False, gauge=dip)
            fires(n, "11 readings of 150", [], False, gauge=copy(150, first=10.5))
            fires(n, "12 readings of 150, the fewest that are enough", [], True, gauge=copy(150, first=11.5))
            fires(n, "planted: 13 wanted", [], False, changed(n, "minutes >= 12", "minutes >= 13"), gauge=copy(150, first=11.5))
            ended = copy(150, first=14.5, last=8.5) + [[7.9, "kyverno-background-controller-a", 0, "kyverno", "kyverno_updaterequest_total", 1]] + copy(150, "kyverno-background-controller-b", first=7.5)
            fires(n, "the controller's pod was replaced: the point that marks the end of its series (value 0) is no reading", [], True, gauge=ended)
            fires(n, "such points alone, 15 of them", [], False, gauge=[[*x[:2], 150, *x[3:], 1] for x in copy(150)])
            fires(n, "readings of 150 that ended 16 minutes ago", [], False, gauge=copy(150, first=45.5, last=16.5))
            fires(n, "150 in another namespace", [], False, gauge=copy(150, ns="tenant-a"))
            fires(n, "150 in another metric", [], False, gauge=copy(150, metric="kyverno_policy_changes"))
            gate = alerts[n]["where"]
            per_minute = changed(n, "min(Value) AS least FROM otel_metrics_gauge", "min(total) AS least FROM (SELECT TimeUnix, sum(Value) OVER (PARTITION BY toStartOfMinute(TimeUnix)) AS total, MetricName, ResourceAttributes, Flags FROM otel_metrics_gauge)")
            fires(n, "planted: the copies added up", [], True, per_minute, gauge=two)
            fires(n, "planted: the last reading instead of the lowest", [], True, changed(n, "min(Value)", "argMax(Value, TimeUnix)"), gauge=dip)
            fires(n, "planted: the end of a series counted as a reading", [], False, changed(n, " AND bitAnd(Flags, 1) = 0", ""), gauge=ended)
            fires(n, "planted: without the number of readings", [], True, changed(n, "minutes >= 12 AND ", ""), gauge=copy(150, first=10.5))
            fires(n, "planted: above instead of at least", [], False, changed(n, "least >= 100", "least > 100"), gauge=copy(100))
            lower = da.render(root, "--set", "defaultAlerts.kyverno.queueAtLeast=50")[n]["where"]
            da.check(lower == gate.replace(">= 100", ">= 50") and lower != gate, f"{n}: queueAtLeast changes that number and nothing else")
            fires(n, "with queueAtLeast 50 the two copies of 60", [], True, lower, gauge=two)

            # 3. the control plane
            n = ROLLBACK
            four, three = spread(4, 9.5, 0.5, rollback), spread(3, 9.5, 0.5, rollback)
            fires(n, "no line", [], False)
            fires(n, "4 lines in 10 minutes", four, True)
            fires(n, "3 lines", three, False)
            fires(n, "the text with a capital letter", spread(4, 9.5, 0.5, rollback, text="Rolling back release"), True)
            both = three + spread(3, 9, 1, rollback, ns="tenant-b", pod="b-0")
            fires(n, "two namespaces with 3 lines each", both, False)
            fires(n, "one namespace with 4 lines, another with 3", four + both[3:], True)
            got = ask(n)
            da.check([(r["namespace"], int(r["lines"])) for r in got] == [("tenant-a", 4)] and set(got[0]) == {"namespace", "lines", "first_line", "last_line"}, f"[{form}] {n}: the query names that namespace only, and nothing but its name and times: {got}")
            fires(n, "3 lines now and 3 that are older than 10 minutes", three + spread(3, 14, 10.5, rollback), False)
            fires(n, "another program in the namespace", spread(4, 9.5, 0.5, rollback, pod="web-7d9f-x", container="web"), False)
            fires(n, "a pod copied from the virtual cluster with a container of the same name", spread(4, 9.5, 0.5, rollback, pod="web-0-x-default-x-a"), False)
            fires(n, "the same lines sent over OTLP", spread(4, 9.5, 0.5, rollback, scope="example/library"), False)
            fires(n, "another line with some of the words", spread(8, 9.5, 0.5, rollback, text="release installed, rolling update back to normal"), False)
            fires(n, "planted: all namespaces together", both, True, changed(n, "SELECT extract(LogAttributes['log.file.path'], '^/var/log/pods/([^_/]+)_') AS namespace", "SELECT 'all' AS namespace"))
            fires(n, "planted: 3 is enough", three, True, changed(n, "count() >= 4", "count() >= 3"))
            fires(n, "planted: without the time", three + spread(3, 14, 10.5, rollback), True, changed(n, "INTERVAL 600 SECOND", "INTERVAL 3600 SECOND"))
            fires(n, "planted: without the name of a copied pod", spread(4, 9.5, 0.5, rollback, pod="web-0-x-default-x-a"), True,
                  changed(n, " AND NOT match(LogAttributes['log.file.path'], '^/var/log/pods/[^_/]+_[^_/]+-x-[^_/]+-x-[^_/]+_')", ""))

            # 4. usage
            n = USAGE
            ten, nine = spread(10, 29.5, 0.5, usage), spread(9, 29.5, 0.5, usage)
            fires(n, "no line", [], False)
            fires(n, "10 lines of one tenant in 30 minutes", ten, True)
            fires(n, "9 lines", nine, False)
            pair = nine + spread(9, 29, 1, usage, tenant="beta")
            fires(n, "two tenants with 9 lines each", pair, False)
            fires(n, "one tenant with 10 lines, another with 9", ten + pair[9:], True)
            got = ask(n)
            da.check([(r["tenant"], int(r["lines"])) for r in got] == [("alpha", 10)] and set(got[0]) == {"tenant", "lines", "first_line", "last_line"}, f"[{form}] {n}: the query names that tenant only: {got}")
            fires(n, "10 lines without a tenant", spread(10, 29.5, 0.5, usage, tenant=None), True)
            fires(n, "9 lines now and 9 that are older than 30 minutes", nine + spread(9, 45, 30.5, usage), False)
            fires(n, "a container of another name with the chart's label", spread(10, 29.5, 0.5, usage, container="main", labels={"app.kubernetes.io/name": "cmp-usage-collector"}), True)
            for label, kw in (("another program", {"container": "web"}), ("another logger", {"logger": "child-reader-2"}), ("no logger, a field component", {"logger": None, "component": "child-reader"}), ("another level", {"level": "WARN"}),
                              ("a longer message", {"msg": USAGE_LINE + " again"}), ("the message in another field", {"msg": "made up", "note": USAGE_LINE}), ("sent over OTLP", {"scope": "example/library"})):
                fires(n, f"the same lines, {label}", spread(10, 29.5, 0.5, usage, **kw), False)
            fires(n, "planted: all tenants together", pair, True, changed(n, "SELECT JSONExtractString(Body, 'tenant') AS tenant", "SELECT 'all' AS tenant"))
            fires(n, "planted: 11 wanted", ten, False, changed(n, "count() >= 10", "count() >= 11"))
            fires(n, "planted: without the level", spread(10, 29.5, 0.5, usage, level="WARN"), True, changed(n, " AND JSONExtractString(Body, 'level') = 'ERROR'", ""))
            fires(n, "planted: without the logger", spread(10, 29.5, 0.5, usage, logger="child-reader-2"), True, changed(n, " AND JSONExtractString(Body, 'logger') = 'child-reader'", ""))
            fires(n, "planted: a longer time", nine + spread(9, 45, 30.5, usage), True, changed(n, "INTERVAL 1800 SECOND", "INTERVAL 3600 SECOND"))
            fires(n, "the lines of the other alerts do not count here", four + spread(10, 29.5, 0.5, usage, msg=LATE_LINE), False)

            # 5. usage that is lost
            n = LOST
            fires(n, "no line", [], False)
            for text in (REFUSED_LINE, LATE_LINE):
                fires(n, f"one line: {text}", [usage(2, msg=text)], True)
                fires(n, "the same, stored late, 60 minutes old", [usage(60, msg=text)], True)
                fires(n, "the same, 23 hours old", [usage(23 * 60, msg=text)], True)
                fires(n, "the same, 25 hours old", [usage(25 * 60, msg=text)], False)
                fires(n, "the same, another level", [usage(2, msg=text, level="WARN")], True)
                fires(n, "the same, without a tenant", [usage(2, msg=text, tenant=None)], True)
                fires(n, "the same, a container of another name with the chart's label", [usage(2, msg=text, container="main", labels={"app.kubernetes.io/name": "cmp-usage-collector"})], True)
                for label, kw in (("another program", {"container": "web"}), ("another logger", {"logger": "child-reader-2"}), ("a longer message", {"msg": text + " again"}),
                                  ("the message in another field", {"msg": "window made up", "note": text}), ("sent over OTLP", {"scope": "example/library"})):
                    fires(n, f"the same, {label}", [usage(2, **{"msg": text, **kw})], False)
            fires(n, "writes that are tried again", ten, False)
            fires(n, "planted: a shorter time", [usage(60, msg=LATE_LINE)], False, changed(n, "INTERVAL 86400 SECOND", "INTERVAL 900 SECOND"))
            fires(n, "planted: without the logger", [usage(2, msg=LATE_LINE, logger="child-reader-2")], True, changed(n, " AND JSONExtractString(Body, 'logger') = 'child-reader'", ""))

            # 6. no alert is shown with a line of a control plane or of the usage collector, whichever of them is at work at that moment
            both = [rollback(2, ns="tenant-b", pod="b-0"), usage(3), usage(1, container="main", labels={"app.kubernetes.io/name": "cmp-usage-collector"})]
            for n, rows, gauge in ((DROPPED, [at(2, real["admission"][0])], ()), (LONG, [], copy(150)), (ROLLBACK, four, ()), (USAGE, ten, ()), (LOST, [at(2, refused)], ())):
                fires(n, "beside lines of both programs", rows + both, True, gauge=gauge)
                shows(n, "beside lines of both programs")
                shows(n, "planted: without the last condition, beside lines of both programs", 1, changed(n, " AND " + tokens["%OTHER_ROWS%"], ""))
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
