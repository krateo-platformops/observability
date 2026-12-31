#!/usr/bin/env python3
"""Eleven alerts on Kubernetes events count an event only when it was last seen shortly before the collector read it.

An event that is written again long after it was last seen (a control plane that starts and copies its events) reaches the collector as a new row with
an old time in it. The condition %SEEN_LATELY% (templates/default-alerts.yaml) compares the newest of series.lastObservedTime, lastTimestamp and
eventTime with the row's Timestamp, which is the moment the collector READ the event: at most 900 seconds, or no readable time at all.

1. Render. Exactly these eleven alerts carry the condition, once each, and no token is left in any condition.
2. Run, in a throwaway ClickHouse with otel_logs made by the chart's own CREATE statement, for each of the eleven:
   an old event written again is silent, a fresh one fires, one without a time fires, one that was read or stored late after an outage fires.
3. Counter-tests: the condition taken out, or changed in one place, gives the other answer on the same rows.
4. Four alerts read an event that is written once about a state that lasts. They do not carry the condition, and a row that arrives late counts there.
5. The runbooks that list events show the event's own time.

Run: python3 tests/event-seen-lately-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import chart_schema  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

LIMIT = 900
# reason, message, kind and count of an event that the alert is about; the image pull alert needs an event that has failed for 180 seconds
CARRY = {
    "sre-pod-crashloop": ("BackOff", "Back-off restarting failed container app in pod p-1_team-a(uid)", "Pod"),
    "sre-pod-oomkilled": ("SystemOOM", "System OOM encountered, victim process: app, pid: 1", "Node"),
    "sre-image-pull-failure": ("BackOff", 'Back-off pulling image "registry.example/app:1"', "Pod"),
    "sre-pod-evicted": ("Evicted", "The node was low on resource: memory.", "Pod"),
    "sre-probe-failing": ("Unhealthy", "Liveness probe failed: HTTP probe failed with statuscode: 500", "Pod"),
    "sre-job-failed": ("BackoffLimitExceeded", "Job has reached the specified backoff limit", "Job"),
    "sre-pod-unschedulable": ("FailedScheduling", "0/3 nodes are available: 3 Insufficient cpu.", "Pod"),
    "sre-pod-sandbox-failure": ("FailedCreatePodSandBox", "Failed to create pod sandbox: rpc error", "Pod"),
    "sre-pvc-provisioning-failure": ("ProvisioningFailed", "storageclass not found", "PersistentVolumeClaim"),
    "sre-loadbalancer-failure": ("SyncLoadBalancerFailed", "Error syncing load balancer", "Service"),
    "sre-kubernetes-warning-burst": ("FailedScheduling", "0/3 nodes are available", "Pod"),
}
# written once, when a state changes that can last
ONCE = {
    "sre-node-not-ready": ("NodeNotReady", "Node worker-1 status is now: NodeNotReady", "Node"),
    "sre-node-resource-pressure": ("NodeHasDiskPressure", "Node worker-1 status is now: NodeHasDiskPressure", "Node"),
    "sre-node-preempted": ("TerminationScheduled", "made up", "Node"),
    "sre-volume-resize-issue": ("FileSystemResizeRequired", "Require file system resize of volume on node", "PersistentVolumeClaim"),
}
MARK = "NOT BETWEEN 1 AND toUnixTimestamp(Timestamp) - 901"


def iso(t, micro=False):
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if micro else "%Y-%m-%dT%H:%M:%SZ")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check = da.check
    alerts = da.render(root, "--set", "defaultAlerts.extended=true")
    missing = [n for n in CARRY if n not in alerts]
    check(not missing, f"the eleven alerts render ({missing})")
    if missing:
        sys.exit(1)
    have = {n: a.get("where", "").count(MARK) for n, a in alerts.items() if MARK in a.get("where", "")}
    check(have == {n: 1 for n in CARRY}, f"exactly the eleven carry the condition, once each: {have}")
    left = sorted(n for n, a in alerts.items() if re.search(r"%[A-Z_]+%", a.get("where", "") + a.get("runbook", "")))
    check(not left, f"no token is left in a condition or a runbook ({left})")
    clause = re.search(r"arrayMax\(arrayMap\(t -> .*? NOT BETWEEN 1 AND toUnixTimestamp\(Timestamp\) - 901", alerts["sre-pod-evicted"]["where"]).group(0)

    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, microsecond=0) - dt.timedelta(minutes=1)

    def event(alert, age=5.0, read=now, form="core", etype="MODIFIED", **times):
        """One row: read by the collector at `read`, its event last seen `age` seconds before that. `times` replaces single time fields."""
        reason, message, kind = {**CARRY, **ONCE}[alert]
        last, first = read - dt.timedelta(seconds=age), read - dt.timedelta(seconds=age + 600)
        obj = {"kind": "Event", "apiVersion": "v1", "type": "Warning", "reason": reason, "message": message, "count": 7,
               "involvedObject": {"kind": kind, "namespace": "team-a", "name": "p-1"}}
        if form == "core":
            obj.update(firstTimestamp=iso(first), lastTimestamp=iso(last), eventTime=None)
        elif form == "series":       # events.k8s.io, repeated: the first time in eventTime, the last in the series
            obj.update(firstTimestamp=None, lastTimestamp=None, eventTime=iso(first, True), series={"count": 7, "lastObservedTime": iso(last, True)})
        elif form == "single":       # events.k8s.io, seen once
            obj.update(firstTimestamp=None, lastTimestamp=None, eventTime=iso(last, True))
        obj.update(times)
        r = da.log_row(read, {"type": etype, "object": obj}, "", "k8s-events")
        r["ResourceAttributes"] = {"telemetry.source": "k8s-events"}
        return r

    with da.DB(root) as db:
        # otel_logs as the chart's schema Job makes it, without its TTL and without its deduplication window (the same rows are loaded again)
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))

        def fires(name, row, want, label, where=None):
            """As many copies as the threshold asks for, so silence is the condition's answer and not a count that is too small."""
            thr = alerts[name]["threshold"]
            db.load([row] * thr)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != thr:
                raise SystemExit(f"FAIL {thr} rows were sent and {stored} are stored")
            n = db.count(where or alerts[name]["where"], windowed=False)
            check(n == (thr if want else 0), f"{name}: {label}: {n} of {thr} rows counted ({'fires' if want else 'silent'} wanted)")

        for name, a in alerts.items():
            if name not in CARRY:
                continue
            ev = lambda *x, **kw: event(name, *x, **kw)
            old = 50 * 60
            for form in ("core", "series", "single"):
                # the image pull alert reads firstTimestamp and lastTimestamp for its 180 seconds and counts a row without them
                fires(name, ev(form=form), True, f"{form}: seen 5 seconds before it was read")
                fires(name, ev(old, form=form), False, f"{form}: an event last seen 50 minutes ago is written again")
                fires(name, ev(old, form=form, etype="ADDED"), False, f"{form}: the same, stored as a new event")
            # the bound
            fires(name, ev(LIMIT), True, "seen 900 seconds before")
            fires(name, ev(LIMIT + 1), False, "seen 901 seconds before")
            # no time that can be read: never silent
            none = {"firstTimestamp": None, "lastTimestamp": None, "eventTime": None}
            fires(name, ev(**none), True, "no time at all")
            fires(name, ev(firstTimestamp="", lastTimestamp="", eventTime="", series={"count": 2, "lastObservedTime": ""}), True, "empty times")
            fires(name, ev(firstTimestamp="soon", lastTimestamp="not a time", eventTime="garbage"), True, "times that cannot be read")
            for ahead, label in ((120, "2 minutes"), (3600, "an hour"), (86400 * 30, "30 days")):
                fires(name, ev(-ahead), True, f"a time {label} ahead (the writer's clock runs fast)")
            fires(name, ev(16 * 60), False, "the writer's clock is 16 minutes slow: a new event is silent (docs/alerts.md says so)")
            # the newest time decides, whichever field has it
            fires(name, ev(old, series={"count": 9, "lastObservedTime": iso(now, True)}), True, "an old lastTimestamp beside a fresh series")
            fires(name, ev(5, series={"count": 9, "lastObservedTime": iso(now - dt.timedelta(seconds=old), True)}), True, "a fresh lastTimestamp beside an old series")
            fires(name, ev(old, eventTime="garbage"), False, "an old lastTimestamp beside an unreadable eventTime")
            # after an outage
            fires(name, ev(12 * 60), True, "read 12 minutes late: the watch caught up and the writer had to try again")
            fires(name, ev(read=now - dt.timedelta(hours=5)), True, "read in time and stored 5 hours later (ClickHouse was away)")
            fires(name, ev(old, read=now - dt.timedelta(hours=5)), False, "the same, but an old event written again")

            # counter-tests
            where = a["where"]
            check(where.count(" AND " + clause) == 1, f"{name}: the condition stands in it once")
            without = where.replace(" AND " + clause, "")
            fires(name, ev(old), True, "counter-test: without the condition the old event fires", without)

            def changed(x, y):
                assert clause.count(x) == 1, x
                return where.replace(clause, clause.replace(x, y))

            fires(name, ev(**none), False, "counter-test: a bound from 0 on silences an event without a time", changed("BETWEEN 1 AND", "BETWEEN 0 AND"))
            fires(name, ev(-3600), False, "counter-test: a condition that asks for a time near the row's, on both sides, loses the event dated ahead",
                  where.replace(clause, "(" + clause + " AND " + clause.split(" NOT BETWEEN")[0] + " <= toUnixTimestamp(Timestamp) + 901)"))
            fires(name, ev(read=now - dt.timedelta(hours=5)), False, "counter-test: compared with the present, a row that is stored late is not counted",
                  changed("toUnixTimestamp(Timestamp)", "toUnixTimestamp(now())"))
            fires(name, ev(12 * 60), False, "counter-test: with 360 seconds the row read 12 minutes late is not counted", changed("- 901", "- 361"))
            fires(name, ev(old, form="single"), True, "counter-test: without eventTime an old event seen once fires", changed(", JSONExtractString(Body, 'object', 'eventTime')", ""))
            fires(name, ev(old), True, "counter-test: without lastTimestamp the old event fires", changed("JSONExtractString(Body, 'object', 'lastTimestamp'), ", ""))
            fires(name, ev(form="series", eventTime=iso(now - dt.timedelta(seconds=old), True)), False, "counter-test: without the series a long one that goes on is not counted",
                  changed("JSONExtractString(Body, 'object', 'series', 'lastObservedTime'), ", ""))
            fires(name, ev(form="series", eventTime=iso(now - dt.timedelta(seconds=old), True)), True, "the same event with the condition as it is")

        # one event about a state that lasts: the row that arrives late is the only sign
        for name in ONCE:
            check(name in alerts and "lastObservedTime" not in alerts[name]["where"], f"{name}: it does not carry the condition")
            fires(name, event(name, 20 * 60), True, "its one event, written 20 minutes late")

        # a pod that waits for hours. The scheduler writes with client-go's tools/events: a row at the first failed try, a row with a series at the second,
        # then the same event every 30 minutes with the time of its last try (at most about 12 minutes before)
        name, began = "sre-pod-unschedulable", now - dt.timedelta(hours=5)
        for label, read, last in (("the first try, the start of the wait", began, None), ("the second try", began + dt.timedelta(minutes=5), began + dt.timedelta(minutes=5)),
                                  ("30 minutes on", began + dt.timedelta(minutes=30), began + dt.timedelta(minutes=25)),
                                  ("after 5 hours, last try 5 minutes before", now, now - dt.timedelta(minutes=5)),
                                  ("after 5 hours, last try 12 minutes before", now, now - dt.timedelta(minutes=12))):
            series = {"series": {"count": 9, "lastObservedTime": iso(last, True)}} if last else {}
            row = event(name, read=read, etype="MODIFIED" if last else "ADDED", firstTimestamp=None, lastTimestamp=None, eventTime=iso(began, True), **series)
            fires(name, row, True, f"a pod that waits for hours: {label}")
        where = alerts[name]["where"]
        fires(name, row, False, "counter-test: judged by the beginning of the wait, the row after 5 hours is not counted",
              where.replace("JSONExtractString(Body, 'object', 'series', 'lastObservedTime'), ", ""))
        gone = event(name, read=now, firstTimestamp=None, lastTimestamp=None, eventTime=iso(began, True), series={"count": 9, "lastObservedTime": iso(now - dt.timedelta(hours=2), True)})
        fires(name, gone, False, "a pod that stopped waiting 2 hours ago, its event written again")

        # the runbooks: the event's own time, not the stored one
        def ask(q):
            return [json.loads(x) for x in da.ch(db.port, q + " FORMAT JSONEachRow").strip().split("\n") if x]

        query = re.search(r"(SELECT .*? LIMIT 100)\. ", alerts["sre-job-failed"]["runbook"]).group(1)
        for form in ("core", "single"):
            db.load([event("sre-job-failed", 50 * 60, form=form)])
            rows = ask(query)
            want = (now - dt.timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S")
            check(len(rows) == 1 and rows[0]["last_seen"] == want, f"sre-job-failed, {form}: the query shows the event's last time {want}: {rows}")
            check([x["time_is"] for x in rows] == ["of the event"], f"sre-job-failed, {form}: and says that it is the event's")
        db.load([event("sre-job-failed", firstTimestamp=None, lastTimestamp=None)])
        rows = ask(query)
        check(len(rows) == 1 and rows[0]["last_seen"] == now.strftime("%Y-%m-%d %H:%M:%S"), f"sre-job-failed: without a time the query shows when the row was read: {rows}")
        check([x["time_is"] for x in rows] == ["when it was read"], "sre-job-failed: and says so")

        no_lines = da.render(root, "--set", "defaultAlerts.containerLogs=false")
        for name, reason, comp in (("sre-krateo-composition-release-lost", "ReleaseLost", "composition-dynamic-controller"),
                                   ("sre-krateo-composition-objects-shared", "ObjectsShared", "composition-dynamic-controller"),
                                   ("sre-krateo-provider-connection-failure", "CannotConnectToProvider", "some-provider")):
            a = no_lines[name]
            check(len(a["runbook"]) <= 3072 and len(a["description"]) + 2 + len(a["runbook"]) <= 4096, f"{name}: the texts fit ({len(a['runbook'])}, {len(a['description']) + 2 + len(a['runbook'])})")
            q = re.search(r"(SELECT .*? LIMIT 100)\. ", a["runbook"]).group(1)
            for form in ("core", "series", "single", "none"):
                r = event("sre-job-failed", 50 * 60, form=form, **({"firstTimestamp": None, "lastTimestamp": None, "eventTime": None} if form == "none" else {}))
                body = json.loads(r["Body"])
                body["object"].update(reason=reason, reportingComponent=comp, related={"kind": "Widget", "namespace": "team-a", "name": "w"})
                r["Body"] = json.dumps(body)
                db.load([r])
                rows = ask(q)
                at = lambda t: t.strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
                want = (at(now), "when it was read") if form == "none" else (at(now - dt.timedelta(minutes=50)), "of the event")
                check([(x["last_event"], x["time_is"]) for x in rows] == [want], f"{name}, {form}: last_event and what it is, want {want}: {rows}")
                if reason == "ReleaseLost":
                    first = at(now - dt.timedelta(minutes=60)) if form == "series" else want[0]
                    check([x["first_event"] for x in rows] == [first], f"{name}, {form}: first_event, want {first}: {rows}")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
