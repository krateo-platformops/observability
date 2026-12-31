#!/usr/bin/env python3
"""sre-pod-oomkilled: a container that was stopped at its memory limit and started again, from its metrics (krateo-observability 0.1.139).

Kubernetes writes no event for such a stop. otel-collector-deployment 0.3.41 puts the reason of a container's last end on its points; the alert's condition compares it with the restarts.
The readings are made up, one every 30 seconds for each container, in the shape tests/container-end-reason-kind.py saw from a real cluster. The condition runs as HyperDX runs it: the log rows of the
alert's window, counted while the condition holds.

1. Render. The same condition with and without container logs; the texts fit HyperDX, name the collector's version and what is not seen.
2. Fires: a single stop, for about 30 minutes; one after another kind of restart; a pod that is gone a few minutes after it.
3. Silent: a container that never ended or ended with an error; a reason that only stays on the metric; an error after an old stop; a StatefulSet's new pod; a sidecar beside an old stop;
   no reason stored (an older collector); a stop before the first reading.
4. The events count as before, each row once, whatever the metrics hold.
5. defaultAlerts.foreignWorkloads leaves out the containers of the pods it matches, and no other.
6. The runbook's two queries name what the condition saw.
7. Counter-tests: the condition with one term changed gives the other answer on the same rows.

Not covered: a real container, HyperDX, alert-provider.
Run: python3 tests/container-memory-limit-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

ALERT = "sre-pod-oomkilled"
KEY = "k8s.container.status.last_terminated_reason"
METRIC = "k8s.container.restarts"
OOM, ERROR = "OOMKilled", "Error"
LIST = [{"namespace": "tenant-.+", "name": ".+-x-.+-x-.+", "exceptName": ".+-x-(krateo-system|kyverno)-x-.+"}]


def container(pod="web-1", ends=(), before=0, reason="", first=2400, last=10, namespace="team-a", uid=None, name="app", metric=METRIC):
    """One container's readings, `first` to `last` seconds ago. ends: (seconds ago, reason) for each stop with a restart; before and reason: what stood there at the first reading."""
    rows = []
    for age in range(first, last - 1, -30):
        past = [r for at, r in ends if at >= age]
        rows.append((namespace, pod, uid or f"uid-{namespace}-{pod}", name, past[-1] if past else reason, before + len(past), age, metric))
    return rows


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check = da.check
    alert = da.render(root)[ALERT]
    where, text, runbook = alert["where"], alert["description"], alert["runbook"]
    print("== 1. render")
    check(da.render(root, "--set", "defaultAlerts.containerLogs=false")[ALERT] == alert, "the same alert where container logs are not collected")
    check((alert["severity"], alert["threshold"], alert["thresholdType"], alert["interval"]) == ("High", 1, "above", "5m"), "High, one row, 5 minutes, as before")
    check(len(runbook) <= 3072 and len(text) + 2 + len(runbook) <= 4096 and not re.search(r"(^|\s)@[A-Za-z]|\{\{|%[A-Z_]+%", text + runbook + where), f"HyperDX takes the texts ({len(text) + 2 + len(runbook)} characters) and no token is left")
    check("0.3.41 or later" in text and "Not seen: " in text and "OK says only" in text, "the description names the collector's version, what is not seen, and what OK means")

    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        ordinary = [da.log_row(now - dt.timedelta(seconds=30 + i), {"msg": "an ordinary line"}, "any") for i in range(3)]

        def readings(rows):
            """All rows with one statement and one clock reading. A silence must not come from rows that were not stored."""
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
            t = time.time_ns()
            if rows:
                da.ch(db.port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', '{ns}', 'k8s.pod.name', '{pod}', 'k8s.pod.uid', '{uid}', 'k8s.container.name', '{c}'" + (f", '{KEY}', '{reason}'" if reason else "") +
                    f"), '', map('none', ''), toDateTime64('2026-01-01 00:00:00', 9), fromUnixTimestamp64Nano({t - age * 10**9}), '{metric}', {value})" for ns, pod, uid, c, reason, value, age, metric in rows))
            stored = int(da.ch(db.port, "SELECT count() FROM otel_metrics_gauge"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} readings were sent and {stored} are stored")

        def case(label, rows, want, condition=where):
            readings(rows)
            n = db.count(condition)
            check(n == (len(ordinary) if want else 0), f"{label}: want {'fires' if want else 'silent'} ({n} of {len(ordinary)} log rows count)")

        db.load(ordinary)
        single, stays = container(ends=[(120, OOM)]), container(before=1, reason=OOM)
        stateful = container("db-0", before=3, reason=OOM, last=300, uid="old") + container("db-0", first=280, uid="new")
        sidecar = container(before=7, reason=OOM) + container(name="proxy")
        after = container(before=1, reason=OOM, ends=[(120, ERROR)])

        print("== 2. fires")
        case("a single stop two minutes ago", single, True)
        case("beside containers that never ended", single + container("web-2") + container("web-3", namespace="team-b"), True)
        case("28 minutes after it", container(ends=[(1680, OOM)]), True)
        case("an error 20 minutes ago, then a stop", container(ends=[(1200, ERROR), (120, OOM)]), True)
        case("a second stop days after the first", container(before=1, reason=OOM, ends=[(120, OOM)]), True)
        case("the pod is gone 2 minutes after its stop, 8 minutes ago", container(ends=[(600, OOM)], last=480), True)
        # the restart waits 5 minutes: the reason stands there before the count rises
        waiting = [(ns, p, u, c, OOM if age <= 420 else "", 1 if age <= 120 else 0, age, m) for ns, p, u, c, _, _, age, m in container()]
        case("a restart that waited 5 minutes", waiting, True)

        print("== 3. silent")
        case("no readings", [], False)
        case("a container that never ended", container(), False)
        case("a container that ended with an error", container(ends=[(120, ERROR)]), False)
        case("a stop long ago: the reason stays, nothing new", stays, False)
        case("32 minutes after a stop", container(ends=[(1920, OOM)]), False)
        case("an error after an old stop", after, False)
        case("a StatefulSet's new pod after an old stop of the pod with the same name", stateful, False)
        case("a sidecar beside a container with an old stop", sidecar, False)
        case("no reason is stored: an older collector", container(ends=[(120, "")]), False)
        case("the stop came before the first reading (not seen, as the description says)", container(before=1, reason=OOM, first=300), False)
        case("the same readings under another name", container(ends=[(120, OOM)], metric="k8s.container.other"), False)
        case("the pod is gone since 16 minutes", container(ends=[(1080, OOM)], last=960), False)

        print("== 7. counter-tests")

        def changed(old, new, condition=where):
            check(condition.count(old) == 1, f"the condition holds {old!r} once")
            return condition.replace(old, new)

        case("without the rise of the restarts, the old stop fires", stays, True, changed("> min(Value)", "> 0"))
        case("without the pod uid, the StatefulSet's new pod fires", stateful, True, changed("ResourceAttributes['k8s.pod.uid'], ", ""))
        case("without the container, the sidecar fires", sidecar, True, changed(", ResourceAttributes['k8s.container.name'] HAVING", " HAVING"))
        case("without the reason, the error fires", container(ends=[(120, ERROR)]), True, changed(f"ResourceAttributes['{KEY}'] = '{OOM}' AND ", ""))
        case("with another word for the reason, the stop is silent", single, False, changed(f"'{OOM}'", "'made-up'"))
        case("with a window of 60 minutes, the stop of 32 minutes ago fires", container(ends=[(1920, OOM)]), True, changed("INTERVAL 1800 SECOND", "INTERVAL 3600 SECOND"))

        print("== 5. pods of a customer's platform")
        with_list = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps(LIST))[ALERT]
        listed = with_list["where"]
        check(with_list["description"].startswith(text) and "readings of a pod's containers whose namespace and name" in with_list["description"], "the description says that containers are left out too")
        theirs = container("shop-0-x-default-x-a", ends=[(120, OOM)], namespace="tenant-a")
        ours = container("agent-x-krateo-system-x-a", ends=[(120, OOM)], namespace="tenant-a")
        plane = container("a-0", ends=[(120, OOM)], namespace="tenant-a")
        case("their pod is left out", theirs, False, listed)
        case("without the list it fires", theirs, True)
        case("a program of ours in their platform (exceptName) fires", ours + theirs, True, listed)
        case("the control plane in the same namespace fires", plane + theirs, True, listed)
        case("the same name in another namespace fires", container("shop-0-x-default-x-a", ends=[(120, OOM)]), True, listed)
        case("our own pod fires", single + theirs, True, listed)
        inner = re.search(r"INTERVAL 1800 SECOND( AND NOT \(namespace != '' .*?) GROUP BY namespace", listed)
        check(inner is not None, "the query on the metrics carries the clause on its own names")
        if inner:
            case("counter-test: without that clause their pod fires", theirs, True, changed(inner[1], "", listed))

        print("== 4. the events")

        def event(reason, message, kind="Node", name="node-1", namespace=None):
            seen = (now - dt.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            who = {"kind": kind, "name": name, **({"namespace": namespace} if namespace else {})}
            return da.log_row(now - dt.timedelta(seconds=60), {"type": "ADDED", "object": {"type": "Warning", "reason": reason, "message": message, "count": 1, "firstTimestamp": seen, "lastTimestamp": seen,
                                                                                          "involvedObject": who}}, "", "k8s-events")

        node = event("SystemOOM", "System OOM encountered, victim process: java, pid: 4242")
        for label, rows, want in (("no readings", [], 1), ("a container with an old stop", stays, 1), ("a container that was just stopped: every row counts", single, 4)):
            readings(rows)
            db.load([*ordinary, node])
            n = db.count(where)
            check(n == want, f"the node's event beside 3 other rows, {label}: {n} count, want {want}")
        readings(single)
        db.load([])
        check(db.count(where) == 0, "with no log row at all it counts none")

        print("== 6. the runbook's queries")
        found = re.findall(r"SELECT .*? LIMIT 100(?=\. )", runbook)
        check(len(found) == 2, f"the runbook holds two queries ({len(found)})")
        if len(found) == 2:
            db.load([*ordinary, node])
            readings(single + container("web-old", before=1, reason=OOM) + stateful + container("web-9", ends=[(900, OOM), (300, OOM)], namespace="team-b") + container("err", ends=[(120, ERROR)]))
            events, containers = ([json.loads(x) for x in da.ch(db.port, q + " FORMAT JSONEachRow").splitlines()] for q in found)
            check([(r["node"], r["reason"]) for r in events] == [("node-1", "SystemOOM")], f"query 1 names the node: {events}")
            got = [(r["namespace"], r["pod"], r["container"], r["restarts_before"], r["restarts_now"]) for r in containers]
            check(got == [("team-b", "web-9", "app", 0, 2), ("team-a", "web-1", "app", 0, 1)], f"query 2 names the stopped containers, most restarts first: {got}")
            readings(stays + stateful)
            check(da.ch(db.port, found[1]).strip() == "", "query 2 is empty when nothing was stopped in the last hour")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
