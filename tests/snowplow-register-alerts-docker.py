#!/usr/bin/env python3
"""sre-snowplow-register-filling and sre-snowplow-register-full: snowplow's register of dependencies, per pod.

The signal: the gauge snowplow_deps, one series per value of the point attribute `stat`: records (held now), max_records (the limit), dropped_cap
(dependencies that found no room, counted since the process started, 0 from the start). The rows are made up in the shape the collector stores.
Both alerts are log alerts with a gate over otel_metrics_gauge, evaluated as HyperDX does: the log rows of the last 15 minutes, counted while the gate holds.

1. Render. Core, Medium and High, a person analyses them, no maintenance policy of their own; the texts fit HyperDX and say what OK means.
2. filling. Fires: above 80 percent for 15 minutes, with any limit, beside an empty pod, 12 readings. Silent: exactly 80 percent, a peak, 11 readings,
   no limit or a limit of 0, no reading of the register, another metric, no metric, old readings.
3. full. Fires: one dependency without room, beside a healthy pod, the only reading 14 minutes ago. Silent: 0, no metric, a pod that is gone, another stat.
4. Both are on while the register is full.
5. A restart with a higher limit, minute by minute: when the old pod lets go of each alert, in a new pod and in the same pod; and a new limit that is too low as well.
6. The runbook's query names each pod with its newest values.
7. Counter-tests: a condition with one term changed gives the other answer on the same rows.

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

FILLING, FULL = "sre-snowplow-register-filling", "sre-snowplow-register-full"
METRIC = "snowplow_deps"
QUARTER = range(15)  # one reading a minute, the newest 20 seconds old


def pod(name="snowplow-a", ages=QUARTER, records=900, limit=1000, dropped=0, namespace="krateo-system", metric=METRIC):
    """One pod's readings at the given ages in minutes. None leaves a stat out, as an older snowplow or a part of a reading would."""
    return [(name, namespace, metric, stat, value, age) for age in ages for stat, value in (("records", records), ("max_records", limit), ("dropped_cap", dropped))
            if value is not None]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, _, text = sr.render(root)
    check = da.check
    for n in (FILLING, FULL):
        check(n in alerts, f"{n} renders with the default values")
    if not (FILLING in alerts and FULL in alerts):
        sys.exit(1)
    labels = {d["metadata"]["name"]: d["metadata"]["labels"] for d in yaml.safe_load_all(text) if d and d.get("kind") == "Alert"}
    for n, severity in ((FILLING, "Medium"), (FULL, "High")):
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
        check("env.DEPS_MAX_RECORDS" in rb and "more memory" in rb and "restart" in rb, f"{n}: the runbook names the setting, the restart and the memory")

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
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
