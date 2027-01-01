#!/usr/bin/env python3
"""sre-snowplow-object-not-refreshed, sre-snowplow-api-server-unreachable and sre-snowplow-watch-quiet: what snowplow reports about the copies it answers from.

The signals: snowplow's Warn line `cache.store.repair_unsupported` (gvr, keys); the counters snowplow_informer_watch (attribute `stat`: confirm_retained_unknown_total,
watch_errors_total), cumulative from the start of the process; the gauge snowplow_informer_servable (attribute `state`: registered, and from snowplow 1.12.104 on watch_quiet).
The rows are made up. All are log alerts. The second and the third hold a gate over the metrics tables: the log rows of the window count while the gate holds.

1. Render. Core, High and Medium, a person analyses them; the texts fit HyperDX and say what OK means.
2. object-not-refreshed. Fires: one line now or 14 minutes ago, any kind, any service name. Silent: no line, an old one, another message, a quoted one, another source.
3. api-server-unreachable. Fires: 10 minutes without a usable answer, by either counter or by both together, one pod of two.
   Silent: 9 minutes, a stutter, a few kinds only, a high count that stands still, a restart of the pod, two pods with half the time each, no metric.
4. The end of an outage, minute by minute.
5. The runbooks' queries.
6. Counter-tests: a condition with one term changed gives the other answer on the same rows.
7. watch-quiet. Fires: one kind or all of them for 15 minutes, one pod of two, many kinds without an error. Silent: a short silence, 11 readings, snowplow 1.12.103
   (no such state), a pod that is gone. An outage of the API server fires the second alert only, and a silence that goes on after it fires this one as soon as the second is off.
   Its counter-tests and its runbook's queries; a kind whose first list fails shows there.

Run: python3 tests/snowplow-refresh-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


da = module("defalerts", "definition-alerts-docker.py")
sr = module("relayalerts", "session-relay-alerts-docker.py")

OBJECT, CUT, QUIET = "sre-snowplow-object-not-refreshed", "sre-snowplow-api-server-unreachable", "sre-snowplow-watch-quiet"
MSG = "cache.store.repair_unsupported"
ASKED, WATCH = "confirm_retained_unknown_total", "watch_errors_total"
KINDS = 40
# The states of the gauge as snowplow 1.12.104 sends them, all seven with every export, read in its source.
STATES = {"registered", "synced", "servable", "watch_broken", "confirmed", "watch_quiet", "secrets_watch_broken"}
OLD_START, NEW_START = "2026-01-01 00:00:00", "2026-01-02 00:00:00"


def line(minutes, msg=MSG, gvr="example.invalid/v1, Resource=widgets", keys=1, service="snowplow", source="", pod="snowplow-a", **more):
    ts = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)
    r = da.log_row(ts, {"level": "WARN", "msg": msg, "subsystem": "cache", "gvr": gvr, "keys": keys, **more}, service, source)
    r["ResourceAttributes"]["k8s.pod.name"] = pod
    return r


def pod(name="snowplow-a", asked=0, watch=0, bad=range(0), ages=range(30), base=0, kinds=KINDS, start=OLD_START):
    """One pod's readings, one a minute, the newest 20 seconds old. In each minute of `bad` (minutes ago) the counters rise by `asked` and `watch`."""
    rows = []
    for stat, step in ((ASKED, asked), (WATCH, watch)):
        value = base
        for age in sorted(ages, reverse=True):
            value += step if age in bad else 0
            rows.append(("sum", name, "snowplow_informer_watch", "stat", stat, value, age, start))
    if kinds is not None:
        rows += [("gauge", name, "snowplow_informer_servable", "state", state, n, age, start) for age in ages for state, n in (("registered", kinds), ("watch_broken", 0))]
    return rows



def silent(quiet=1, name="snowplow-a", ages=range(15), kinds=KINDS, unread=0):
    """The kinds one pod of snowplow 1.12.104 hears nothing about, one reading a minute; `unread` kinds have no first list yet. quiet None leaves that state out, kinds None all others."""
    others = {} if kinds is None else {"registered": kinds, "synced": kinds - unread, "servable": kinds - unread, "watch_broken": 2, "confirmed": kinds, "secrets_watch_broken": 0}
    states = {**others, **({} if quiet is None else {"watch_quiet": quiet})}
    return [("gauge", name, "snowplow_informer_servable", "state", state, n, age, OLD_START) for age in ages for state, n in states.items()]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, _, text = sr.render(root)
    check = da.check
    for n in (OBJECT, CUT, QUIET):
        check(n in alerts, f"{n} renders with the default values")
    if not (OBJECT in alerts and CUT in alerts and QUIET in alerts):
        sys.exit(1)
    labels = {d["metadata"]["name"]: d["metadata"]["labels"] for d in yaml.safe_load_all(text) if d and d.get("kind") == "Alert"}
    for n, severity, interval, ignore in ((OBJECT, "High", "15m", True), (CUT, "Medium", "5m", False), (QUIET, "Medium", "15m", False)):
        a = alerts[n]
        for k, v in {"threshold": 1, "thresholdType": "above", "interval": interval, "severity": severity}.items():
            check(a.get(k) == v, f"{n}: spec.{k} = {a.get(k)!r}, want {v!r}")
        check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "ratio")), f"{n}: a log alert, so it opens an incident")
        check((a.get("maintenancePolicy") == "Ignore") == ignore, f"{n}: a maintenance window {'does not hold' if ignore else 'holds'} it back")
        check(labels[n].get("observability.krateo.io/analysis") == "human", f"{n}: a person analyses it")
        desc, rb = a.get("description", ""), a.get("runbook", "")
        check(0 < len(rb) <= 3072 and len(desc) + 2 + len(rb) <= 4096 and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb),
              f"{n}: the runbook is set and HyperDX takes it ({len(rb)} characters, {len(desc) + 2 + len(rb)} with the description)")
        check("it is silent" in desc and ("OK is not proof" in desc or "it is not proof" in desc), f"{n}: the description says when it is silent and that OK is not proof")
    check("rollout restart" in alerts[OBJECT]["runbook"], f"{OBJECT}: the runbook names the restart")

    with da.DB(root) as db:
        def logs(rows):
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            rows = rows + [da.log_row(now - dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")]
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")

        def changed(n, old, new):
            x = alerts[n]["where"].replace(old, new)
            check(x != alerts[n]["where"], f"{n}: the where holds {old!r}")
            return x

        def reported(label, rows, want, where=None):
            logs(rows)
            n = db.count(where or alerts[OBJECT]["where"])
            check(n == (len(rows) if want else 0), f"{OBJECT}: {label}: {n} rows, want {'all ' + str(len(rows)) if want else 'none'}")

        other = [line(1, msg="cache.store.swap.requested")]
        quoted = [line(1, msg="Received alert metric", where=alerts[OBJECT]["where"])]
        events = [line(1, source="k8s-events")]
        reported("one line now", [line(1)], True)
        reported("one line 14 minutes ago", [line(14)], True)
        reported("two kinds", [line(1), line(2, gvr="example.invalid/v1, Resource=gadgets", keys=7)], True)
        reported("under another service name", [line(1, service="another-release")], True)
        reported("no line", [], False)
        reported("a line of 16 minutes ago", [line(16)], False)
        reported("another message", other, False)
        reported("a line that quotes the condition", quoted, False)
        reported("the words in another field", [line(1, msg="seen", hint=MSG)], False)
        reported("another telemetry.source", events, False)
        exact = f" AND JSONExtractString(Body, 'msg') = '{MSG}'"
        reported("counter-test: without the exact message the quoted one fires", quoted, True, changed(OBJECT, exact, ""))
        reported("counter-test: without the source the event fires", events, True, changed(OBJECT, "ResourceAttributes['telemetry.source'] = '' AND ", ""))

        def load(rows):
            """All rows of a table with one statement, and one clock reading for both. A silence must not come from rows that were not stored. A pod's name can carry its namespace: ns/pod."""
            t = time.time_ns()
            for table in ("sum", "gauge"):
                mine = [r for r in rows if r[0] == table]
                da.ch(db.port, f"TRUNCATE TABLE otel_metrics_{table}")
                if mine:
                    da.ch(db.port, f"INSERT INTO otel_metrics_{table} (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                        f"(map('k8s.namespace.name', '{name.rpartition('/')[0] or 'krateo-system'}', 'k8s.pod.name', '{name.rpartition('/')[2]}'), 'snowplow', map('{key}', '{stat}'), toDateTime64('{start}', 9), "
                        f"fromUnixTimestamp64Nano({t - int((age * 60 + 20) * 10**9)}), '{metric}', {value})" for _, name, metric, key, stat, value, age, start in mine))
                stored = int(da.ch(db.port, f"SELECT count() FROM otel_metrics_{table}"))
                if stored != len(mine):
                    raise SystemExit(f"FAIL {len(mine)} readings were sent and {stored} are stored")

        def cut(label, rows, want, where=None):
            load(rows)
            on = db.count(where or alerts[CUT]["where"]) >= alerts[CUT]["threshold"]
            check(on == want, f"{CUT}: {label}: want {'fires' if want else 'silent'}")

        logs([])
        refused = dict(asked=2 * KINDS)
        for minutes in (1, 3, 5, 9, 10, 12, 15, 25):
            cut(f"every question unanswered for {minutes} minutes", pod(bad=range(minutes), **refused), minutes >= 10)
        broken, halves = pod(bad=range(25), watch=KINDS), pod(bad=range(25), asked=5, watch=5)
        few, still = pod(bad=range(25), asked=6, watch=3), pod(base=5000)
        nine = pod(bad=range(9), **refused)
        cut("only the subscriptions fail (packets without an answer)", broken, True)
        cut("both counters together reach a quarter of the kinds", halves, True)
        cut("a few kinds fail for 25 minutes", few, False)
        cut("one pod of two", pod(bad=range(25), **refused) + pod("snowplow-b"), True)
        cut("two pods with 7 different minutes each", pod(bad=range(7), **refused) + pod("snowplow-b", bad=range(7, 14), **refused), False)
        cut("a quiet snowplow", pod(), False)
        cut("a high count that stands still", still, False)
        cut("a restart in the same pod, the counters begin at 0 again", pod(base=5000, ages=range(8, 30)) + pod(ages=range(8), start=NEW_START), False)
        cut("a restart into a new pod", pod(base=5000, ages=range(8, 30)) + pod("snowplow-new", ages=range(8)), False)
        cut("a restart, and the first reading of the new process is already high", pod(ages=range(8, 30)) + pod(base=5000, ages=range(8), start=NEW_START), False)
        cut("no number of kinds", pod(bad=range(25), kinds=None, **refused), False)
        cut("no kind registered", pod(bad=range(25), kinds=0, **refused), False)
        cut("no metric", [], False)
        cut("an outage that ended with the pod 17 minutes ago", pod(bad=range(17, 40), ages=range(17, 40), **refused), False)
        for ago in range(0, 16):
            cut(f"the API server answers again since {ago} minutes, after an outage of 30", pod(bad=range(ago, ago + 30), ages=range(ago + 31), **refused), ago <= 5)

        cut("counter-test: with 9 minutes instead of 10 the shorter outage fires", nine, True, changed(CUT, "HAVING count() >= 10", "HAVING count() >= 9"))
        cut("counter-test: without the last reading the count that stands still fires", still, True, re.sub(r" - lagInFrame\(.*? ASC\)", "", alerts[CUT]["where"]))
        cut("counter-test: with a tenth of the kinds the few fire", few, True, changed(CUT, "kinds / 4", "kinds / 10"))
        cut("counter-test: without the subscriptions the packets without an answer are not seen", broken, False, changed(CUT, ", 'watch_errors_total')", ")"))
        cut("counter-test: without the questions the refused connection is not seen", pod(bad=range(25), **refused), False, changed(CUT, "('confirm_retained_unknown_total', ", "("))

        # a kind snowplow hears nothing about
        def hushed(label, rows, want, where=None):
            load(rows)
            on = db.count(where or alerts[QUIET]["where"]) >= alerts[QUIET]["threshold"]
            check(on == want, f"{QUIET}: {label}: want {'fires' if want else 'silent'}")

        eleven, many = silent(ages=range(11)), silent(KINDS)
        broke = silent(ages=[a for a in range(15) if a != 7]) + silent(0, ages=[7])
        gap = silent(ages=[a for a in range(15) if a != 7]) + silent(None, ages=[7])
        beside, twins = silent() + silent(0, "snowplow-b"), silent() + silent(0, "team-a/snowplow-a")
        away = pod(bad=range(25), **refused)
        outage = away + silent(KINDS, kinds=None)
        elsewhere = pod("team-a/snowplow-a", bad=range(25), **refused) + many
        hushed("one kind for 15 minutes", silent(), True)
        hushed("a quarter of the kinds", silent(KINDS // 4), True)
        hushed("all kinds, and no counter of errors", many, True)
        hushed("all kinds, and counters of errors that stand still", pod(base=5000) + silent(KINDS, kinds=None), True)
        hushed("all kinds, and errors too slow for the other alert", pod(bad=range(25), watch=KINDS // 4 - 1) + silent(KINDS, kinds=None), True)
        hushed("12 readings", silent(ages=range(12)), True)
        hushed("one pod of two", beside, True)
        hushed("two pods of one name in two namespaces", twins, True)
        hushed("one minute without a reading of the state", gap, True)
        hushed("11 readings", eleven, False)
        hushed("heard again for one minute", broke, False)
        hushed("no kind", silent(0), False)
        hushed("no kind, and three whose first list fails", silent(0, unread=3), False)
        hushed("all kinds until 5 minutes ago, one since", silent(ages=range(5)) + silent(KINDS, ages=range(5, 30)), True)
        hushed("snowplow 1.12.103, which has no such state", pod(), False)
        hushed("no number of kinds", silent(kinds=None), True)
        hushed("a pod gone for 5 minutes", silent(ages=range(5, 30)), False)
        hushed("no metric", [], False)
        for minutes in (1, 2, 5, 14):
            hushed(f"a silence of {minutes} minutes that has just ended", silent(0, ages=[0]) + silent(ages=range(1, 1 + minutes)) + silent(0, ages=range(1 + minutes, 30)), False)

        # with the alert about the API server: one incident, and never none
        def both(label, rows, cut_on, quiet_on):
            load(rows)
            got = tuple(db.count(alerts[n]["where"]) >= alerts[n]["threshold"] for n in (CUT, QUIET))
            check(got == (cut_on, quiet_on), f"{label}: {CUT} {'fires' if cut_on else 'silent'}, {QUIET} {'fires' if quiet_on else 'silent'}: {got}")

        gate = re.fullmatch(r"\(SELECT count\(\) FROM \(SELECT 1 FROM (.*)\)\) > 0", alerts[CUT]["where"])
        check(gate is not None, f"{CUT}: the gate has the known shape")
        apart = f" AND (ResourceAttributes['k8s.namespace.name'], ResourceAttributes['k8s.pod.name']) NOT IN (SELECT namespace, pod FROM {gate.group(1) if gate else 'missing'})"
        check(apart in alerts[QUIET]["where"], f"{QUIET}: leaves out exactly the pods for which the gate of {CUT} holds")
        both("the API server is away for 25 minutes", outage, True, False)
        both("one kind fails", pod(bad=range(25), asked=2, watch=1) + silent(kinds=None), False, True)
        both("one pod without the API server, another whose subscriptions are all silent without an error", away + silent(KINDS, "snowplow-b"), True, True)
        both("a pod of the same name in another namespace is without the API server", elsewhere, True, True)
        for minutes in (5, 9, 10, 13, 14, 20):
            both(f"the API server is away since {minutes} minutes", pod(bad=range(minutes), **refused) + silent(KINDS, ages=range(minutes - 1), kinds=None), minutes >= 10, False)
        for ago in range(0, 12):
            both(f"the API server answers again since {ago} minutes and the kinds stay silent", pod(bad=range(ago, ago + 30), ages=range(ago + 31), **refused) + silent(KINDS, kinds=None), ago <= 5, ago > 5)
        for ago in range(1, 8):
            both(f"the API server answers again since {ago} minutes and the kinds are heard", pod(bad=range(ago, ago + 30), ages=range(ago + 31), **refused)
                 + silent(0, ages=range(ago), kinds=None) + silent(KINDS, ages=range(ago, 15), kinds=None), ago <= 5, False)

        hushed("counter-test: without the 12 readings the thin series fires", eleven, True, changed(QUIET, ">= 12", ">= 1"))
        hushed("counter-test: with the highest reading the interrupted silence fires", broke, True, changed(QUIET, "min(Value) > 0", "max(Value) > 0"))
        hushed("counter-test: with a limit on the share of the kinds, all kinds without an error are silent", many, False,
               changed(QUIET, "min(Value) > 0", f"min(Value) > 0 AND max(Value) / {KINDS} < 0.25"))
        hushed("counter-test: without the other alert's gate the outage opens a second incident", outage, True, changed(QUIET, apart, ""))
        hushed("counter-test: with the pod's name alone the other namespace hides it", elsewhere, False,
               changed(QUIET, apart, apart.replace("(ResourceAttributes['k8s.namespace.name'], ResourceAttributes['k8s.pod.name']) NOT IN (SELECT namespace, pod FROM", "ResourceAttributes['k8s.pod.name'] NOT IN (SELECT pod FROM")))
        hushed("counter-test: without the state a pod that hears everything is reported", [r for r in silent(0) if r[4] not in ("watch_quiet", "secrets_watch_broken")], True,
               changed(QUIET, " AND Attributes['state'] = 'watch_quiet'", ""))
        hushed("counter-test: with another name for the state it is silent", silent(), False, changed(QUIET, "'watch_quiet'", "'renamed'"))
        hushed("counter-test: without the pod the one kind is hidden", beside, False,
               changed(QUIET, "GROUP BY namespace, pod HAVING uniqExact", "GROUP BY namespace HAVING uniqExact").replace(" AS namespace, ResourceAttributes['k8s.pod.name'] AS pod FROM", " AS namespace FROM", 1))
        hushed("counter-test: without the namespace the one kind is hidden", twins, False,
               changed(QUIET, "GROUP BY namespace, pod HAVING uniqExact", "GROUP BY pod HAVING uniqExact").replace("SELECT ResourceAttributes['k8s.namespace.name'] AS namespace, ", "SELECT ", 1))
        named = {s for text in (alerts[QUIET]["where"], alerts[QUIET]["runbook"]) for part in re.findall(r"Attributes\['state'\] (?:= '\w+'|IN \([^)]*\))", text) for s in re.findall(r"'(\w+)'", part.split("]", 1)[1])}
        check({"watch_quiet", "registered", "synced"} <= named <= STATES, f"{QUIET}: every state it reads is one that snowplow sends: {sorted(named - STATES)}")
        check(all(x in alerts[QUIET]["runbook"] for x in ("quiet 0 and not_read 0", "first list fails", "restart")), f"{QUIET}: the runbook does not take a restart for a repair")

        # the runbooks' queries
        def answers(n, limit):
            found = [q for q in re.findall(r"SELECT (?:(?!SELECT ).)*? LIMIT \d+(?=\. )", alerts[n]["runbook"]) if q.endswith(f"LIMIT {limit}")]
            check(len(found) == 1, f"{n}: the runbook carries a ready-to-paste query (LIMIT {limit})")
            return [json.loads(x) for x in da.ch(db.port, found[0] + " FORMAT JSONEachRow").strip().split("\n") if x] if found else []

        logs([line(200, keys=2), line(10, keys=5), line(30, gvr="example.invalid/v1, Resource=gadgets", pod="snowplow-b"), line(3, msg="another")])
        got = answers(OBJECT, 100)
        check([(r["kind"], r["namespace"], r["pod"], int(r["reports"]), int(r["objects"])) for r in got]
              == [("example.invalid/v1, Resource=widgets", da.NS, "snowplow-a", 2, 5), ("example.invalid/v1, Resource=gadgets", da.NS, "snowplow-b", 1, 1)],
              f"{OBJECT}: the query names each kind and pod, with the newest number of objects: {got}")
        age = "snowplow_store_factory_divergence_age_seconds"
        load([("gauge", p, age, "none", "none", v, a, OLD_START) for p, v, a in (("snowplow-a", 100, 1), ("snowplow-a", 160, 0), ("snowplow-b", 50, 1), ("snowplow-b", 0, 0), ("snowplow-old", 900, 20))])
        got = answers(OBJECT, 50)
        check([(r["pod"], r["seconds"]) for r in got] == [("snowplow-a", 160), ("snowplow-b", 0)], f"{OBJECT}: the second query shows each pod's newest age: {got}")
        load(pod(bad=range(3), asked=10) + pod("snowplow-b", base=70))
        got = answers(CUT, 100)
        check((got[0]["pod"], got[0]["counter"], got[0]["failed"]) == ("snowplow-a", ASKED, 30) and len(got) == 4 and all(r["failed"] == 0 for r in got[1:]),
              f"{CUT}: the query shows how often each pod failed: {got}")
        load(silent(3, ages=range(1, 15)) + silent(1, ages=[0]) + silent(0, "snowplow-b", unread=2) + silent(9, "snowplow-old", ages=range(20, 30)))
        got = answers(QUIET, 100)
        check([(r["pod"], r["quiet"], r["kinds"], r["not_read"]) for r in got] == [("snowplow-a", 1, KINDS, 0), ("snowplow-b", 0, KINDS, 2)],
              f"{QUIET}: the first query shows each pod's newest number, and the kinds without a first list: {got}")
        logs([line(5, msg="cache.watch.quiet", types=1, quiet_now=1), line(6, msg="cache.watch.broken", err={"status": 403, "reason": "Forbidden"}), line(7, msg="cache.watch.other"), line(1500, msg="cache.watch.quiet")])
        got = answers(QUIET, 200)
        check([(r["message"], r["kind"], int(r["kinds"])) for r in got] == [("cache.watch.quiet", "example.invalid/v1, Resource=widgets", 1), ("cache.watch.broken", "example.invalid/v1, Resource=widgets", 0)]
              and "403" in got[1]["error"], f"{QUIET}: the second query names the kind and the reason: {got}")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
