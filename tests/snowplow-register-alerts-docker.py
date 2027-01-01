#!/usr/bin/env python3
"""sre-snowplow-register-filling, sre-snowplow-register-full and sre-snowplow-memory-full: snowplow's register of dependencies and its store of answers, per pod.

The signal: the gauge snowplow_deps, one series per value of the point attribute `stat`: records (held now), max_records (the limit), dropped_cap
(dependencies that found no room, counted since the process started, 0 from the start). The rows are made up in the shape the collector stores.
From snowplow 1.12.104 on the register has no limit of its own: dropped_cap is always 0, max_records is 0 unless a limit is set, and the pod also reports register_records
(gauge snowplow_resolved_cache). A full store evicts whole answers and writes the line cache.memory.full.
All are log alerts with a gate over otel_metrics_gauge (the third over otel_logs and otel_metrics_sum), evaluated as HyperDX does: the log rows of the last 15 minutes, counted while the gate holds.

1. Render. Core, Medium and High, a person analyses them, no maintenance policy of their own; the texts fit HyperDX and say what OK means.
2. filling. Fires: above 80 percent for 15 minutes, with any limit, beside an empty pod, 12 readings. Silent: exactly 80 percent, a peak, 11 readings,
   no limit or a limit of 0, no reading of the register, another metric, no metric, old readings.
3. full. Fires: one dependency without room, beside a healthy pod, the only reading 14 minutes ago. Silent: 0, no metric, a pod that is gone, another stat.
4. Both are on while the register is full.
5. A restart with a higher limit, minute by minute: when the old pod lets go of each alert, in a new pod and in the same pod; and a new limit that is too low as well.
6. The runbook's query names each pod with its newest values.
7. Counter-tests: a condition with one term changed gives the other answer on the same rows.
8. snowplow 1.12.104: the first two stay silent, with and without a limit, also beside a pod of 1.12.103 that fires; an update from the one to the other.
9. memory-full. Fires: 3 lines in 45 minutes and 10 answers in use evicted, not stored or built again. Silent: a full store nobody misses, 2 lines, old lines,
   snowplow 1.12.103 (no line), a count that stands still or rose 50 minutes ago, a restart, two pods with half each, another message. The counter has one series per handler,
   cause and caller_class, all sent from the start, as snowplow does. Its counter-tests and its runbook's queries.

Run: python3 tests/snowplow-register-alerts-docker.py [repo-root]       (needs Docker and Helm)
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

FILLING, FULL, MEMORY = "sre-snowplow-register-filling", "sre-snowplow-register-full", "sre-snowplow-memory-full"
COLD, SERVED = "snowplow_customer_serves_cold_total", "snowplow_customer_serves_total"
# Read in the source of snowplow 1.12.104: the closed values of the counter's attributes, and the fields of the line cache.memory.full.
SERIES = [(handler, caller) for handler in ("restactions", "widgets") for caller in ("browser", "machine", "unknown")]
LINE_FIELDS = {"msg", "subsystem", "entries", "max_entries", "body_bytes", "register_bytes", "max_bytes", "register_records", "limits", "evicted", "evicted_watched", "not_stored", "effect", "hint"}
METRIC = "snowplow_deps"
QUARTER = range(15)  # one reading a minute, the newest 20 seconds old


def pod(name="snowplow-a", ages=QUARTER, records=900, limit=1000, dropped=0, namespace="krateo-system", metric=METRIC):
    """One pod's readings at the given ages in minutes. None leaves a stat out, as an older snowplow or a part of a reading would."""
    return [(name, namespace, metric, stat, value, age) for age in ages for stat, value in (("records", records), ("max_records", limit), ("dropped_cap", dropped))
            if value is not None]



def later(name="snowplow-a", ages=QUARTER, records=900, limit=0, namespace="krateo-system"):
    """One pod of snowplow 1.12.104: nothing is ever dropped, and the store reports what the register holds."""
    return pod(name, ages, records, limit, 0, namespace) + [(name, namespace, "snowplow_resolved_cache", "register_records", records, age) for age in ages]


def full(minutes, name="snowplow-a", namespace="krateo-system", watched=0, refused=0, evicted=500, msg="cache.memory.full", source="", limits="RESOLVED_CACHE_MAX_BYTES", **more):
    """The line of one check of the store that found it full."""
    r = da.log_row(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes), {
        "level": "WARN", "msg": msg, "subsystem": "cache", "entries": 100, "max_entries": 1000, "body_bytes": 700, "register_bytes": 300, "max_bytes": 1000, "register_records": 50,
        "limits": limits, "evicted": evicted, "evicted_watched": watched, "not_stored": refused, **more}, "snowplow", source)
    r["ResourceAttributes"].update({"k8s.pod.name": name, "k8s.namespace.name": namespace})
    return r


def cold(rise, name="snowplow-a", base=0, ages=range(0, 40, 4), cause="evicted_memory", start="2026-01-01 00:00:00", namespace="krateo-system", since=5, metric=COLD):
    """The counter of answers built while a request waited, all six series of one cause, a reading every 4 minutes. One of them stands at `base` and rose by `rise` `since` minutes ago; the others stand at 0."""
    return [(name, namespace, metric, cause, handler, caller, (base + (rise if age <= since else 0)) if (handler, caller) == ("widgets", "browser") else 0, age, start)
            for age in ages for handler, caller in SERIES]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, _, text = sr.render(root)
    check = da.check
    for n in (FILLING, FULL, MEMORY):
        check(n in alerts, f"{n} renders with the default values")
    if not (FILLING in alerts and FULL in alerts and MEMORY in alerts):
        sys.exit(1)
    labels = {d["metadata"]["name"]: d["metadata"]["labels"] for d in yaml.safe_load_all(text) if d and d.get("kind") == "Alert"}
    for n, severity in ((FILLING, "Medium"), (FULL, "High"), (MEMORY, "Medium")):
        a = alerts[n]
        for k, v in {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": severity}.items():
            check(a.get(k) == v, f"{n}: spec.{k} = {a.get(k)!r}, want {v!r}")
        check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "ratio")), f"{n}: a log alert, so it opens an incident")
        check(a.get("maintenancePolicy") != "Ignore", f"{n}: a maintenance window holds it back")
        check(labels[n].get("observability.krateo.io/analysis") == "human", f"{n}: a person analyses it")
        desc, rb = a.get("description", ""), a.get("runbook", "")
        check(0 < len(rb) <= 3072 and len(desc) + 2 + len(rb) <= 4096 and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb),
              f"{n}: the runbook is set and HyperDX takes it ({len(rb)} characters, {len(desc) + 2 + len(rb)} with the description)")
        check("it is silent" in desc and "it is not proof" in desc, f"{n}: the description says when it is silent and that OK is not proof")
        if n == MEMORY:
            check(all(x in rb for x in ("RESOLVED_CACHE_MAX_BYTES", "RESOLVED_CACHE_MAX_ENTRIES", "DEPS_MAX_RECORDS", "memory limit", "restart")), f"{n}: the runbook names the settings, the restart and the memory")
            check("1.12.104" in desc, f"{n}: the description names the version it needs")
            continue
        check("env.DEPS_MAX_RECORDS" in rb and "more memory" in rb and "restart" in rb, f"{n}: the runbook names the setting, the restart and the memory")
        check("1.12.104" in rb and MEMORY in rb and "1.12.103" in desc, f"{n}: the texts say for which versions it is, and what takes its place")

    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        db.load([da.log_row(now - dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")])

        def load(rows):
            """All rows with one statement and one clock reading. A silence must not come from rows that were not stored."""
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
            t = time.time_ns()
            if rows:
                da.ch(db.port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', '{ns}', 'k8s.pod.name', '{name}'), 'snowplow', map('stat', '{stat}'), toDateTime64('2026-01-01 00:00:00', 9), "
                    f"fromUnixTimestamp64Nano({t - int((age * 60 + 20) * 10**9)}), '{metric}', {value})" for name, ns, metric, stat, value, age in rows))
            stored = int(da.ch(db.port, "SELECT count() FROM otel_metrics_gauge"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} readings were sent and {stored} are stored")

        def on(n, where=None):
            return db.count(where or alerts[n]["where"]) >= alerts[n]["threshold"]

        def case(n, label, rows, want, where=None):
            load(rows)
            check(on(n, where) == want, f"{n}: {label}: want {'fires' if want else 'silent'}")

        def changed(n, old, new):
            x = alerts[n]["where"].replace(old, new)
            check(x != alerts[n]["where"], f"{n}: the where holds {old!r}")
            return x

        thin, peak = pod(ages=range(11)), pod(ages=range(8)) + pod(ages=range(8, 15), records=300)
        beside = pod(records=950) + pod("snowplow-b", records=0)
        twins = pod(records=950) + pod(records=100, limit=10000, namespace="team-a")
        big = pod(records=900000, limit=2000000)
        case(FILLING, "90 percent for 15 minutes", pod(), True)
        case(FILLING, "81 percent", pod(records=810), True)
        case(FILLING, "exactly 80 percent", pod(records=800), False)
        case(FILLING, "90 percent of a small limit", pod(records=90, limit=100), True)
        case(FILLING, "45 percent of a large limit", big, False)
        case(FILLING, "a full pod beside an empty pod", beside, True)
        case(FILLING, "two pods of one name in two namespaces, one full", twins, True)
        case(FILLING, "a peak of 8 minutes", peak, False)
        case(FILLING, "one low reading among 15", pod(ages=[a for a in QUARTER if a != 7]) + pod(ages=[7], records=100), False)
        case(FILLING, "11 readings only", thin, False)
        case(FILLING, "12 readings", pod(ages=range(12)), True)
        case(FILLING, "no limit reported", pod(limit=None), False)
        case(FILLING, "a limit of 0", pod(limit=0), False)
        case(FILLING, "an empty register and a limit of 0", pod(records=0, limit=0), False)
        case(FILLING, "a pod with a limit of 0 beside one at 90 percent", pod("snowplow-b", limit=0) + pod(), True)
        case(FILLING, "no reading of the register", pod(records=None), False)
        case(FILLING, "one minute without a reading of the register", pod(ages=[a for a in QUARTER if a != 7]) + pod(ages=[7], records=None), True)
        case(FILLING, "the same readings under another metric", pod(metric="snowplow_other"), False)
        case(FILLING, "no metric", [], False)
        case(FILLING, "readings of 16 to 40 minutes ago", pod(ages=range(16, 40)), False)

        gone = pod(dropped=5, ages=range(16, 40))
        again = pod(ages=range(5, 15), records=1000, dropped=5) + pod(ages=range(5), records=10)
        case(FULL, "one dependency without room", pod(records=1000, dropped=1), True)
        case(FULL, "the register has room again, the count stays", pod(records=500, dropped=1), True)
        case(FULL, "beside a healthy pod", pod(records=1000, dropped=5) + pod("snowplow-b", records=10), True)
        case(FULL, "two pods of one name in two namespaces, the healthy one read last", pod(dropped=5, ages=range(1, 15)) + pod(namespace="team-a"), True)
        case(FULL, "one reading, 14 minutes ago", pod(dropped=5, ages=[14]), True)
        case(FULL, "0", pod(records=1000), False)
        case(FULL, "no metric", [], False)
        case(FULL, "0, with no limit reported", pod(limit=None), False)
        case(FULL, "0, with a limit of 0", pod(limit=0), False)
        case(FULL, "another metric", pod(dropped=5, metric="snowplow_other"), False)
        case(FULL, "no dropped_cap", pod(dropped=None), False)
        case(FULL, "a pod gone for 16 minutes", gone, False)
        case(FULL, "a restart in the same pod", again, False)

        load(pod(records=1000, dropped=5))
        check(on(FILLING) and on(FULL), "both are on while the register is full")

        # the restart with a higher limit: the old pod's last reading is `m` minutes and 20 seconds old, the new pod reads since then and fills to half of its limit
        for m in range(0, 20):
            old = pod(ages=range(m, m + 30), records=1000, dropped=5)
            load(old + pod("snowplow-new", ages=range(m), records=1000, limit=2000))
            check(on(FILLING) == (m <= 3), f"restart {m} minutes ago, a new pod: {FILLING} is {'on' if m <= 3 else 'off'}")
            check(on(FULL) == (m <= 14), f"restart {m} minutes ago, a new pod: {FULL} is {'on' if m <= 14 else 'off'}")
        for m in (1, 2, 5, 14):
            load(pod(ages=range(m, m + 30), records=1000, dropped=5) + pod(ages=range(m), records=300, limit=2000))
            check(not on(FILLING) and not on(FULL), f"restart {m} minutes ago in the same pod: both are off")
        load(pod(ages=range(30, 60), records=1000, dropped=5) + pod("snowplow-new", ages=range(30), records=2000, limit=2000, dropped=1))
        check(on(FILLING) and on(FULL), "a new limit that is too low as well: both are on for the new pod")

        for label, limit in (("no limit", None), ("a limit of 0", 0)):
            load(pod(ages=range(15, 45), records=1000, dropped=5) + pod("snowplow-new", ages=QUARTER, records=5000, limit=limit))
            check(not on(FILLING) and not on(FULL), f"restart 15 minutes ago into a pod with {label}: both are off")

        # the runbooks' query
        for n in (FILLING, FULL):
            found = re.search(r"(SELECT .*? LIMIT 100)\. ", alerts[n]["runbook"])
            check(found is not None, f"{n}: the runbook carries a ready-to-paste query")
            if not found:
                continue
            load(pod(ages=range(1, 15), records=700, dropped=1) + pod(ages=[0], records=1000, dropped=7) + pod("snowplow-b", records=100, limit=2000)
                 + [("snowplow-a", "krateo-system", "snowplow_resolved_cache", "untracked_incomplete_resident", 3, 0)] + pod("snowplow-old", dropped=9, ages=range(20, 30)))
            got = [json.loads(x) for x in da.ch(db.port, found.group(1) + " FORMAT JSONEachRow").strip().split("\n") if x]
            check([(r["namespace"], r["pod"], r["used"], r["capacity"], r["share"], r["not_recorded"], r["parts_affected"]) for r in got]
                  == [("krateo-system", "snowplow-a", 1000, 1000, 1, 7, 3), ("krateo-system", "snowplow-b", 100, 2000, 0.05, 0, 0)],
                  f"{n}: the query lists each pod that reports, with its newest values: {got}")
            load(pod(records=500, limit=0) + pod("snowplow-b", records=500, limit=None) + pod("snowplow-c", records=500))
            got = [json.loads(x) for x in da.ch(db.port, found.group(1) + " FORMAT JSONEachRow").strip().split("\n") if x]
            check(sorted((r["pod"], r["used"], r["capacity"], r["share"]) for r in got if r["pod"] != "snowplow-c") == [("snowplow-a", 500, 0, None), ("snowplow-b", 500, 0, None)]
                  and len(got) == 3 and got[0]["pod"] == "snowplow-c" and got[0]["share"] == 0.5, f"{n}: the query answers without a limit too, with an empty share: {got}")

        # counter-tests
        case(FILLING, "counter-test: with a fixed limit the large register fires", big, True, changed(FILLING, "min(used / capacity) > 0.8", "min(used) > 800"))
        case(FILLING, "counter-test: without the pod the full one is hidden", beside, False,
             changed(FILLING, "GROUP BY namespace, pod HAVING count() >= 12 AND min(", "HAVING count() >= 12 AND avg("))
        case(FILLING, "counter-test: without the namespace the full one is hidden", twins, False, changed(FILLING, "GROUP BY namespace, pod", "GROUP BY pod").replace("ResourceAttributes['k8s.namespace.name'] AS namespace, ", ""))
        case(FILLING, "counter-test: without the 12 readings the thin series fires", thin, True, changed(FILLING, "count() >= 12", "count() >= 1"))
        case(FILLING, "counter-test: with the highest reading the peak fires", peak, True, changed(FILLING, "min(used / capacity)", "max(used / capacity)"))
        case(FILLING, "counter-test: without the term for the limit a limit of 0 fires", pod(limit=0), True, changed(FILLING, "HAVING capacity > 0 AND ", "HAVING "))
        case(FULL, "counter-test: with the highest count the restarted pod fires", again, True, changed(FULL, "argMax(Value, TimeUnix)", "max(Value)"))
        case(FULL, "counter-test: with a day the pod that is gone fires", gone, True, changed(FULL, "INTERVAL 900 SECOND", "INTERVAL 86400 SECOND"))
        case(FULL, "counter-test: without the stat a healthy pod fires", pod(records=10), True, changed(FULL, " AND Attributes['stat'] = 'dropped_cap'", ""))

        # snowplow 1.12.104
        limited, older = later(records=950, limit=1000), pod("snowplow-old", records=900)
        entries = pod() + [("snowplow-a", "krateo-system", "snowplow_resolved_cache", "entries", 70, age) for age in QUARTER]
        same_name = pod(namespace="team-a") + later()
        apart = re.search(r" AND \(ResourceAttributes\['k8s\.namespace\.name'\], ResourceAttributes\['k8s\.pod\.name'\]\) NOT IN \(SELECT .*? SECOND\)", alerts[FILLING]["where"])
        check(apart is not None, f"{FILLING}: the where leaves out the pods that report register_records")
        apart = apart.group(0) if apart else "missing"
        for n in (FILLING, FULL):
            case(n, "1.12.104 without a limit, a large register", later(records=5000000), False)
            case(n, "1.12.104 with a limit of its own, 95 percent of it used", limited, False)
            case(n, "1.12.104 with a limit of its own, a little above it", later(records=1010, limit=1000), False)
        case(FILLING, "a pod of 1.12.103 at 90 percent beside one of 1.12.104", older + limited, True)
        case(FULL, "a pod of 1.12.103 that dropped one beside one of 1.12.104", pod("snowplow-old", dropped=1) + limited, True)
        case(FILLING, "a pod of 1.12.103 and one of 1.12.104 with the same name in another namespace", same_name, True)
        case(FILLING, "1.12.103 also reports its store, without register_records", entries, True)
        case(FILLING, "counter-test: without the term the pod of 1.12.104 with a limit fires", limited, True, changed(FILLING, apart, ""))
        case(FILLING, "counter-test: with the pod's name alone the other namespace is hidden", same_name, False,
             changed(FILLING, apart, apart.replace("(ResourceAttributes['k8s.namespace.name'], ResourceAttributes['k8s.pod.name']) NOT IN", "ResourceAttributes['k8s.pod.name'] NOT IN")
                     .replace("SELECT ResourceAttributes['k8s.namespace.name'], ", "SELECT ")))
        case(FILLING, "counter-test: with any reading of the store 1.12.103 is left out", entries, False, changed(FILLING, " AND Attributes['stat'] = 'register_records'", ""))
        for m in range(0, 20):
            load(pod("snowplow-old", ages=range(m, m + 30), records=1000, dropped=5) + later(ages=range(m), records=1000))
            check(on(FILLING) == (m <= 3) and on(FULL) == (m <= 14), f"update to 1.12.104 {m} minutes ago: filling is {'on' if m <= 3 else 'off'}, full is {'on' if m <= 14 else 'off'}")

        # the store of answers is too small
        def store(lines, counts):
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            rows = lines + [da.log_row(now - dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")]
            db.load(rows)
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_sum")
            t = time.time_ns()
            if counts:
                da.ch(db.port, "INSERT INTO otel_metrics_sum (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', '{ns}', 'k8s.pod.name', '{name}'), 'snowplow', map('handler', '{handler}', '{'cause' if metric == COLD else 'outcome'}', '{cause}', 'caller_class', '{caller}'), "
                    f"toDateTime64('{start}', 9), fromUnixTimestamp64Nano({t - int((age * 60 + 20) * 10**9)}), '{metric}', {value})" for name, ns, metric, cause, handler, caller, value, age, start in counts))
            stored = (int(da.ch(db.port, "SELECT count() FROM otel_logs")), int(da.ch(db.port, "SELECT count() FROM otel_metrics_sum")))
            if stored != (len(rows), len(counts)):
                raise SystemExit(f"FAIL {len(rows)} lines and {len(counts)} readings were sent and {stored} are stored")

        def memory(label, lines, counts, want, where=None):
            store(lines, counts)
            check(on(MEMORY, where) == want, f"{MEMORY}: {label}: want {'fires' if want else 'silent'}")

        def three(**kw):
            return [full(m, **kw) for m in (1, 6, 11)]

        unused, still = three(), cold(0, base=5000)
        two, quoted = [full(m, watched=50) for m in (1, 6)], three(watched=10, msg="Received alert metric", where=alerts[MEMORY]["where"])
        halves = [full(m, name, watched=10) for name, ages in (("snowplow-a", (1, 6)), ("snowplow-b", (2, 7))) for m in ages]
        twins = [full(m, namespace=ns, watched=10) for ns, ages in (("krateo-system", (1, 6)), ("team-a", (2, 7))) for m in ages]
        before = cold(10, since=50, ages=range(0, 60, 4))
        restart = cold(0, base=5000, ages=range(8, 40)) + cold(0, base=1, ages=range(8), start="2026-01-02 00:00:00")
        memory("10 answers of open pages evicted", [full(1, watched=10), full(6), full(11)], [], True)
        memory("9 answers of open pages evicted", [full(1, watched=9), full(6), full(11)], [], False)
        memory("10 answers not stored", [full(1), full(6, refused=10), full(11)], [], True)
        memory("10 answers built again while a request waited", unused, cold(10), True)
        memory("9 answers built again", unused, cold(9), False)
        memory("4 evicted, 3 not stored, 3 built again", [full(1, watched=4), full(6, refused=3), full(11)], cold(3), True)
        memory("lines spread over 40 minutes", [full(m, watched=5) for m in (1, 20, 40)], [], True)
        memory("one pod of two", three(watched=5), cold(0, "snowplow-b"), True)
        memory("a full store nobody misses anything of", unused, [], False)
        memory("the same, one handler and caller at 5000 and the others at 0, all standing still", unused, still, False)
        memory("the same, and answers built again 50 minutes ago", unused, before, False)
        memory("the same, and a restart in the same pod", unused, restart, False)
        memory("the same, and answers built again for another cause", unused, cold(50, cause="never_stored"), False)
        memory("2 lines", two, [], False)
        memory("lines of 46 minutes ago and older", [full(m, watched=50) for m in (46, 51, 56)], [], False)
        memory("snowplow 1.12.103: answers built again, and no line", [], cold(50), False)
        memory("two pods with 2 lines each", halves, [], False)
        memory("two pods of one name in two namespaces with 2 lines each", twins, [], False)
        memory("the lines of one pod and the count of another", unused, cold(50, "snowplow-b"), False)
        memory("the line that says there is room again", three(watched=10, msg="cache.memory.room_again"), [], False)
        memory("lines that quote the condition", quoted, [], False)
        memory("another telemetry.source", three(watched=10, source="k8s-events"), [], False)
        memory("no line and no metric", [], [], False)
        memory("counter-test: with 2 lines instead of 3 the two fire", two, [], True, changed(MEMORY, "sum(line) >= 3", "sum(line) >= 2"))
        memory("counter-test: without the answers in use the full store nobody misses fires", unused, [], True, changed(MEMORY, " AND sum(missed) >= 10", ""))
        memory("counter-test: without the lines 1.12.103 fires", [], cold(50), True, changed(MEMORY, "sum(line) >= 3 AND ", ""))
        memory("counter-test: with the count itself the one that stands still fires", unused, still, True, changed(MEMORY, "max(Value) - min(Value)", "max(Value)"))
        memory("counter-test: without the attributes the six series are taken for one, and a full store nobody misses fires", unused, still, True, changed(MEMORY, "pod, StartTimeUnix, Attributes)", "pod, StartTimeUnix)"))
        memory("counter-test: with a day for the counter alone the older rise fires", unused, before, True, changed(MEMORY, "TimeUnix > now() - INTERVAL 2700 SECOND", "TimeUnix > now() - INTERVAL 86400 SECOND"))
        memory("counter-test: without the namespace the two of one name fire", twins, [], True, changed(MEMORY, "GROUP BY namespace, pod HAVING", "GROUP BY pod HAVING").replace("(SELECT namespace, pod FROM (SELECT Res", "(SELECT pod FROM (SELECT Res"))
        for field, rows in (("evicted_watched", three(watched=10)), ("not_stored", three(refused=10))):
            memory(f"{field} alone is enough", rows, [], True)
            memory(f"counter-test: with another name for {field} it is silent", rows, [], False, changed(MEMORY, f"'{field}'", "'renamed'"))
        memory("counter-test: without the start of the process the restart fires", unused, restart, True, changed(MEMORY, "pod, StartTimeUnix, Attributes)", "pod, Attributes)"))
        memory("counter-test: without the cause the other cause fires", unused, cold(50, cause="never_stored"), True, changed(MEMORY, " AND Attributes['cause'] = 'evicted_memory'", ""))
        memory("counter-test: without the pod the two halves fire", halves, [], True, changed(MEMORY, "GROUP BY namespace, pod HAVING", "GROUP BY namespace HAVING").replace("(SELECT namespace, pod FROM (SELECT Res", "(SELECT namespace FROM (SELECT Res"))
        memory("counter-test: without the exact message the quoted ones fire", quoted, [], True, changed(MEMORY, " AND JSONExtractString(Body, 'msg') = 'cache.memory.full'", ""))
        memory("counter-test: with a day for the lines alone the old lines fire", [full(m, watched=50) for m in (46, 51, 56)], [], True, changed(MEMORY, " Timestamp > now() - INTERVAL 2700 SECOND", " Timestamp > now() - INTERVAL 86400 SECOND"))

        store([full(1, watched=4, evicted=20, limits="DEPS_MAX_RECORDS"), full(30, refused=2, evicted=5), full(3, "snowplow-b", evicted=7), full(70, "snowplow-old")], cold(12) + cold(0, "snowplow-b", base=70)
              + cold(900, cause="fresh", metric=SERVED) + cold(12, cause="cold", metric=SERVED) + cold(40, cause="never_stored"))
        rb = alerts[MEMORY]["runbook"]
        first, second = re.search(r"SELECT .*? LIMIT 100(?=\. )", rb), re.search(r"(?<=evicted answer: )SELECT .*? LIMIT 50(?=\. )", rb)
        check(first is not None and second is not None, f"{MEMORY}: the runbook carries two ready-to-paste queries")
        if first and second:
            got = [json.loads(x) for x in da.ch(db.port, first.group(0) + " FORMAT JSONEachRow").strip().split("\n") if x]
            check([(r["pod"], int(r["reports"]), r["limits"], int(r["evicted"]), int(r["evicted_watched"]), int(r["not_stored"]), int(r["body_bytes"]), int(r["register_bytes"]), int(r["max_bytes"])) for r in got]
                  == [("snowplow-a", 2, "DEPS_MAX_RECORDS", 25, 4, 2, 700, 300, 1000), ("snowplow-b", 1, "RESOLVED_CACHE_MAX_BYTES", 7, 0, 0, 700, 300, 1000)], f"{MEMORY}: the first query sums up each pod: {got}")
            got = [json.loads(x) for x in da.ch(db.port, second.group(0) + " FORMAT JSONEachRow").strip().split("\n") if x]
            check([(r["pod"], int(r["built_again"]), int(r["served"])) for r in got] == [("snowplow-a", 12, 912), ("snowplow-b", 0, 0)], f"{MEMORY}: the second query counts what was built again, beside all answers: {got}")
            named = set(re.findall(r"JSONExtract\w+\(Body, '(\w+)'\)", alerts[MEMORY]["where"] + rb))
            check({"msg", "evicted_watched", "not_stored"} <= named <= LINE_FIELDS, f"{MEMORY}: every field it reads is one that snowplow writes: {sorted(named - LINE_FIELDS)}")
            check("below 10" in rb and "no new report" not in rb, f"{MEMORY}: the incident ends with the answers in use, not with the line")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
