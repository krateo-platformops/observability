#!/usr/bin/env python3
"""sre-platform-part-down (0.1.142), rendered and run on ClickHouse over made-up readings of k8s.deployment.available.

The rule of every part: the last reading of each of ten 1-minute windows in a row is below 1. HyperDX reads a gauge as each series' last value in a window, takes the
aggregation over the series, and counts a window without a reading as no data, which restarts the count. The query below does the same with the rendered labels, metric,
aggregation, threshold, interval and windows.

  fires      no available pod for 10 minutes, whether the pods run unready or there are none
  stays OK   one of two replicas available (a lost node); an update that keeps an old pod; a restart of 4 minutes; one good minute in between; a minute without a reading;
             a part that is not installed; a Deployment that was deleted (its readings end); another part, or another namespace, that is down
  limits     two clusters in one store: a healthy part of one hides the other's, and a rule with the cluster's name among its labels does not (docs/alerts.md says both)
  controls   the same rule read over one window fires on the restart, with threshold 2 it fires when one of two replicas is lost, and without the labels it misses the part
             that is down beside a healthy one: so the rows can tell a right rule from a wrong one

Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/platform-part-down-docker.py [repo-root]
"""
import importlib.util
import json
import math
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

spec = importlib.util.spec_from_file_location("session_relay", HERE / "session-relay-alerts-docker.py")
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)

PART = "sre-platform-part-down"
METRIC = "k8s.deployment.available"
NS = "krateo-system"
EVERY = 30  # seconds between two readings
check = sr.check


def readings(deployment, value_at, minutes=14, namespace=NS, until=0, uid="1", cluster=None):
    """One reading every 30 s, oldest first, none newer than `until` seconds; value_at(age in seconds), None = no reading."""
    ages = [a for a in range(minutes * 60 + 10, 0, -EVERY) if a >= until]
    return [(namespace, deployment, uid, a, value_at(a), cluster) for a in ages if value_at(a) is not None]


def load(db, rows):
    sr.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
    values = [f"('{METRIC}', now64(9) - {age}, now64(9), {v}, map('k8s.namespace.name', '{ns}', 'k8s.deployment.name', '{dep}', 'k8s.deployment.uid', '{uid}'"
              + (f", 'k8s.cluster.name', '{cluster}'" if cluster else "") + "), map(), map(), '')" for ns, dep, uid, age, v, cluster in rows]
    if values:
        sr.ch(db.port, f"INSERT INTO otel_metrics_gauge VALUES {','.join(values)}")


def fires(db, rule, metric):
    """Whether the rule fires on the stored rows."""
    width, windows = int(rule["interval"].rstrip("m")) * 60, rule.get("consecutiveWindows", 1)
    labels = f" AND {sr.labels_where(rule['labels'])}" if rule.get("labels") else ""
    out = sr.ch(db.port, f"SELECT toString(cityHash64(ResourceAttributes, Attributes)), (toUnixTimestamp64Nano(now64(9)) - toUnixTimestamp64Nano(TimeUnix)) / 1e9, Value FROM otel_metrics_gauge "
                         f"WHERE MetricName = {sr.sql_string(metric)}{labels} AND TimeUnix >= now64(9) - INTERVAL {windows * width} SECOND FORMAT JSONCompact")
    last = {}  # (window, series) -> (age, value) of its newest reading
    for series, age, v in json.loads(out)["data"]:
        k = (max(0, math.ceil((float(age) - 5) / width) - 1), series)   # a few seconds of drift at a boundary are allowed
        if k not in last or float(age) < last[k][0]:
            last[k] = (float(age), float(v))
    combine = {"max": max, "min": min}[rule["aggregation"]]
    per_window = [[v for (w, _), (_, v) in last.items() if w == n] for n in range(windows)]
    return all(vals and combine(vals) < rule["threshold"] for vals in per_window)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, metrics, _ = sr.render(root)
    rules = {n[len(PART) + 1:]: a for n, a in alerts.items() if n.startswith(PART + "-")}
    check({"sign-in", "portal", "gateway"} <= set(rules), f"the default render has a rule per part ({sorted(rules)})")
    named = {(metrics.get(r["metricRef"]["name"]) or {}).get("metricName") for r in rules.values()}
    check(named == {METRIC}, f"each reads {METRIC} ({named})")
    check(all(r["thresholdType"] == "below" and "groupBy" not in r for r in rules.values()), "each compares below, over one series per part")
    with sr.DB() as db:
        for part, rule in sorted(rules.items()):
            dep = rule["labels"]["k8s.deployment.name"]
            load(db, readings(dep, lambda age: 0))
            check(fires(db, rule, METRIC), f"{part}: no pod of {dep} available for 10 minutes fires")
            load(db, readings(dep, lambda age: 1))
            check(not fires(db, rule, METRIC), f"{part}: one available pod is quiet")
        rule, dep = rules["sign-in"], rules["sign-in"]["labels"]["k8s.deployment.name"]
        restart = readings(dep, lambda age: 0 if age <= 240 else 1)
        lost = readings(dep, lambda age: 1 if age <= 700 else 2)
        beside = readings(dep, lambda age: 0) + readings("another", lambda age: 1, uid="2")
        for label, rows, want in (
                ("a lost node takes one of two replicas", lost, False),
                ("an update that keeps an old pod until the new one is ready", readings(dep, lambda age: 1 if age % 120 else 2), False),
                ("a restart, 4 minutes without a pod", restart, False),
                ("down for 10 minutes and more, but for one good minute", readings(dep, lambda age: 1 if 300 <= age < 360 else 0), False),
                ("down, with one minute without a reading", readings(dep, lambda age: None if 300 <= age < 360 else 0), False),
                ("not installed: no reading at all", [], False),
                ("deleted 2 minutes ago after it was down", readings(dep, lambda age: 0, until=120), False),
                ("another Deployment is down", readings(dep, lambda age: 1) + readings("another", lambda age: 0, uid="2"), False),
                ("the same name in another namespace is down", readings(dep, lambda age: 1) + readings(dep, lambda age: 0, namespace="elsewhere", uid="2"), False),
                ("down, while the same name in another namespace is healthy", readings(dep, lambda age: 0) + readings(dep, lambda age: 1, namespace="elsewhere", uid="2"), True),
                ("down, beside a healthy Deployment", beside, True)):
            load(db, rows)
            got = fires(db, rule, METRIC)
            check(got == want, f"{label}: {'fires' if got else 'quiet'}, want {'fires' if want else 'quiet'}")
        for label, wrong, rows, right in (
                ("over one window it fires on a restart", {**rule, "consecutiveWindows": 1}, restart, False),
                ("with threshold 2 it fires when one of two replicas is lost", {**rule, "threshold": 2}, lost, False),
                ("without the labels a healthy Deployment hides the part that is down", {**rule, "labels": {}}, beside, True)):
            load(db, rows)
            check(fires(db, rule, METRIC) == right and fires(db, wrong, METRIC) != right, f"control: {label}, the rendered rule does not")
        load(db, readings(dep, lambda age: 0, cluster="one") + readings(dep, lambda age: 1, uid="2", cluster="two"))
        named = {c: {**rule, "labels": {**rule["labels"], "k8s.cluster.name": c}} for c in ("one", "two")}
        check(not fires(db, rule, METRIC), "two clusters in one store: the healthy part of one hides the other's")
        check(fires(db, named["one"], METRIC) and not fires(db, named["two"], METRIC), "two clusters in one store: with the cluster's name among the labels only the one that is down fires")
    print(f"\n{'FAILED' if sr.FAILS else 'passed'}: {sr.FAILS} failing check(s)")
    return 1 if sr.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
