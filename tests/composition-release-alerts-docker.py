#!/usr/bin/env python3
"""sre-krateo-composition-release-lost and sre-krateo-composition-objects-shared: what core-provider's composition controllers report about Helm releases.

The signals, from the controller's documentation (its contract: reasons, types, the component, the metric's name and attributes; never a text):
  event `ReleaseLost`, Warning or Normal, on the CompositionDefinition, with the composition as the related object. Warning: objects are left to look at.
  gauge `composition_shared_objects`, point attributes `owner` (exists, gone, unknown, unread) and `service.instance.id` (the controller's Deployment).
  event `ObjectsShared`, Warning, on the composition: only the runbook of the second alert reads it.

1. Render. Both are core and Medium; the texts fit HyperDX and say what OK means; the metric alert's Metric is rendered.
2. release-lost in a throwaway ClickHouse, otel_logs made by the chart's own CREATE statement. Every case has an ordinary row of the last minute beside
   its events, and only the events count: alert-provider reads the counted rows as the incident's records, so they must be the event and nothing else.
     fires   one Warning event now and 14 minutes ago; with another text; two events
     silent  no event; a Normal event, also one about objects that could not be looked at again; an event of 16 minutes ago; the DELETED copy of an expired event; the reason of another component; another
             reason; the reason only in the message; the same row under another telemetry.source
3. objects-shared over gauge rows. A gauge is read as each series' last reading in an interval (DB.value of session-relay-alerts-docker.py), per
   controller, and the alert fires when two 15-minute windows in a row are at the threshold.
     fires   one object for 32 minutes; the same beside a controller that reads 0
     ends    the reading goes back to 0, or the series disappears (the controller stopped): both looked at minute by minute
     silent  no point; 0; 10 minutes only; owner gone, unknown and unread; two controllers with one window each
4. The runbooks' queries list the compositions with the newest text.
5. Counter-tests: the condition with one term changed gives the other answer on the same rows.

Run: python3 tests/composition-release-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import chart_schema  # noqa: E402


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


da = module("defalerts", "definition-alerts-docker.py")
sr = module("relayalerts", "session-relay-alerts-docker.py")

LOST = "sre-krateo-composition-release-lost"
SHARED = "sre-krateo-composition-objects-shared"
METRIC = "composition_shared_objects"
CONTROLLER = "composition-dynamic-controller"
COUNTER = "composition_teardown_without_release_objects_total"
# the text for the counter's result `unchecked`: an earlier pass was finished with these objects and released the rights to read them
UNCHECKED = "1 object(s) could not be looked at again, because this composition's rights are released already"


def event(minutes, name="comp-a", namespace="team-a", reason="ReleaseLost", etype="Warning", component=CONTROLLER, change="ADDED",
          message="2 object(s) stay", source="k8s-events", on_composition=False, seen=None):
    """Read by the collector `minutes` ago. seen: the event's own time in minutes ago (None: the same); False: it carries no time at all."""
    ts = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)
    composition = {"kind": "Widget", "apiVersion": "composition.example.invalid/v1-0-0", "namespace": namespace, "name": name}
    definition = {"kind": "CompositionDefinition", "apiVersion": "core.krateo.io/v1alpha1", "namespace": "definitions", "name": "widgets"}
    obj = {"kind": "Event", "apiVersion": "v1", "reason": reason, "type": etype, "message": message, "action": "Delete", "reportingComponent": component,
           "involvedObject": composition if on_composition else definition}
    if not on_composition:
        obj["related"] = composition
    if seen is not False:
        obj["lastTimestamp"] = (ts if seen is None else ts + dt.timedelta(minutes=minutes - seen)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = da.log_row(ts, {"type": change, "object": obj}, "", source)
    r["ResourceAttributes"] = {"telemetry.source": source}
    return r


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, metrics, text = sr.render(root)
    check = da.check
    for n in (LOST, SHARED):
        check(n in alerts, f"{n} renders with the default values")
    if not (LOST in alerts and SHARED in alerts):
        sys.exit(1)
    lost, shared = alerts[LOST], alerts[SHARED]
    where = lost["where"]
    for n, a, want in ((LOST, lost, {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "Medium"}),
                       (SHARED, shared, {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "Medium", "aggregation": "max", "consecutiveWindows": 2,
                                         "groupBy": ["service.instance.id"], "labels": {"owner": "exists"}, "metricRef": {"name": "composition-shared-objects"}})):
        for k, v in want.items():
            check(a.get(k) == v, f"{n}: spec.{k} = {a.get(k)!r}, want {v!r}")
        desc, rb = a.get("description", ""), a.get("runbook", "")
        check(0 < len(rb) <= 3072 and len(desc) + 2 + len(rb) <= 4096 and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb),
              f"{n}: the runbook is set and HyperDX takes it ({len(rb)} characters, {len(desc) + 2 + len(rb)} with the description)")
        check("it is silent" in desc or "the alert is silent" in desc, f"{n}: the description says when it is silent")
    check(not any(k in lost for k in ("groupBy", "metricRef", "aggregation")) and lost.get("maintenancePolicy") == "Ignore", f"{LOST}: a count of log rows that a maintenance window does not hold back")
    check("SELECT" not in where and "otel_logs" not in where, f"{LOST}: the where matches the event's own row and is no look-back gate")
    label = [d for d in yaml.safe_load_all(text) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == LOST][0]["metadata"]["labels"]
    check(label.get("observability.krateo.io/analysis") == "human", f"{LOST}: a person analyses it, so the open incident takes every further event")
    check("does not mean that the objects are cleaned up" in lost["description"] and "until a person closes it" in lost["description"], f"{LOST}: the description says that OK is not proof")
    m = metrics.get("composition-shared-objects") or {}
    check(m.get("metricName") == METRIC and m.get("type") == "gauge", f"the Metric composition-shared-objects is the gauge {METRIC}")

    check(COUNTER not in text, f"no rendered alert or Metric reads the counter {COUNTER}, so none of its results fires one")

    with da.DB(root) as db:
        # otel_logs as the chart's schema Job makes it, without its TTL and its deduplication window (the same rows are loaded again for a counter-test)
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))
        check("idx_lower_body" in da.ch(db.port, "SHOW CREATE TABLE otel_logs"), "otel_logs is made by the chart's own statement (with its text index)")

        def load(rows):
            """Always with an ordinary row of the last minute, which must never count. A silence must not come from rows that were not stored."""
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            rows = rows + [da.log_row(now - dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")]
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")

        def fires(label, rows, want, w=where, exact=True):
            load(rows)
            n = db.count(w)
            check((n >= lost["threshold"]) == want, f"{LOST}: {label}: {n} rows, want {'fires' if want else 'silent'}")
            if want and exact:
                check(n == len(rows), f"{LOST}: {label}: only the events count ({n} of {len(rows)})")

        def changed(old, new):
            x = where.replace(old, new)
            check(x != where, f"the where holds {old!r}")
            return x

        fires("one Warning event now", [event(1)], True)
        fires("one Warning event 14 minutes ago", [event(14)], True)
        fires("two compositions", [event(1), event(2, name="comp-b")], True)
        fires("any text", [event(1, message="")], True)
        old, normal, gone = [event(16)], [event(1, etype="Normal")], [event(1, change="DELETED")]
        other, reason = [event(1, component="another-controller")], [event(1, reason="ReleaseKept")]
        quoted = [event(1, reason="ReleaseKept", message="ReleaseLost")]
        fires("no event", [], False)
        fires("a Normal event", normal, False)
        fires("a Normal event about objects that could not be looked at again (unchecked)", [event(1, etype="Normal", message=UNCHECKED)], False)
        fires("a Warning event about such objects and others that stay", [event(1, message="2 object(s) stay. " + UNCHECKED)], True)
        fires("an event 16 minutes ago", old, False)
        fires("the DELETED copy of an expired event", gone, False)
        fires("the reason of another component", other, False)
        fires("another reason", reason, False)
        fires("the reason only in the message", quoted, False)
        fires("the same row under another telemetry.source", [event(1, source="k8s-objects")], False)
        fires("counter-test: without the type a Normal event fires", normal, True, changed(" AND JSONExtractString(Body, 'object', 'type') = 'Warning'", ""))
        fires("counter-test: without the DELETED term the copy fires", gone, True, changed(" AND JSONExtractString(Body, 'type') != 'DELETED'", ""))
        fires("counter-test: without the component another program's event fires", other, True, changed(f" AND JSONExtractString(Body, 'object', 'reportingComponent') = '{CONTROLLER}'", ""))
        fires("counter-test: without the reason the quoted one fires", quoted, True, changed(" AND JSONExtractString(Body, 'object', 'reason') = 'ReleaseLost'", ""))
        load(old)
        check(db.count(where, windowed=False) == 1, f"{LOST}: counter-test: without the 15 minutes the old event counts")

        def query(alert, rows):
            found = re.search(r"(SELECT .*? LIMIT 100)\. ", alert["runbook"])
            check(found is not None, "the runbook carries a ready-to-paste query")
            load(rows)
            return [json.loads(x) for x in da.ch(db.port, found.group(1) + " FORMAT JSONEachRow").strip().split("\n") if x] if found else []

        def times(name, alert, s):
            """The time shown is the event's own; without one it is when the row was read, and the answer says so. The newest text goes by the same time."""
            own, read = "of the event", "when it was read"
            for label, rows, text, ago, what in (
                    ("with their own time", [event(50, message="older", **s), event(10, message="newest", **s)], "newest", 10, own),
                    ("an old event read again after a newer one", [event(10, message="newest", **s), event(1, message="read again", seen=300, **s)], "newest", 10, own),
                    ("without a time", [event(50, message="older", seen=False, **s), event(10, message="newest", seen=False, **s)], "newest", 10, read),
                    ("the newer one without a time", [event(50, message="older", **s), event(10, message="newest", seen=False, **s)], "newest", 10, read),
                    ("the older one without a time", [event(50, message="older", seen=False, **s), event(10, message="newest", **s)], "newest", 10, own),
                    ("one event read late", [event(1, message="late", seen=300, **s)], "late", 300, own)):
                got = query(alert, rows)
                far = [abs((dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.datetime.strptime(x["last_event"], "%Y-%m-%d %H:%M:%S")).total_seconds() - ago * 60) for x in got if x["last_event"]]
                check(len(got) == 1 and len(far) == 1 and far[0] < 30 and (got[0]["message"], got[0]["time_is"]) == (text, what), f"{name}: the query, events {label}: want {text!r}, {ago} minutes ago, {what!r}: {got}")
            old = re.sub(r"argMax\((JSONExtractString\(Body, 'object', 'message'\)), seen\)", r"argMax(\1, Timestamp)", alert["runbook"])
            check(old != alert["runbook"] and query({"runbook": old}, [event(10, message="newest", **s), event(1, message="read again", seen=300, **s)])[0]["message"] == "read again",
                  f"{name}: counter-test: chosen by the stored time, the old event read again gives the text")

        got = query(lost, [event(50, message="first"), event(10, message="newest"), event(30, name="comp-b", namespace="team-b"), event(5, name="comp-c", etype="Normal"), event(10200, name="comp-d")])
        check([(r["kind"], r["namespace"], r["name"], r["definition_namespace"], r["definition"], r["message"]) for r in got]
              == [("Widget", "team-a", "comp-a", "definitions", "widgets", "newest"), ("Widget", "team-b", "comp-b", "definitions", "widgets", "2 object(s) stay")],
              f"{LOST}: the query lists each composition with its newest text: {got}")
        times(LOST, lost, {})
        s = dict(reason="ObjectsShared", on_composition=True)
        times(SHARED, shared, s)
        got = query(shared, [event(9000, message="first", **s), event(60, message="newest", **s), event(3000, name="comp-b", **s), event(5, name="comp-c")])
        check([(r["kind"], r["namespace"], r["name"], r["message"]) for r in got] == [("Widget", "team-a", "comp-a", "newest"), ("Widget", "team-a", "comp-b", "2 object(s) stay")],
              f"{SHARED}: the query lists each composition with its newest text: {got}")

    with sr.DB() as db:
        def gauge(since=1980, upto=0, value=1, owner="exists", controller="widgets-v1-controller"):
            """A reading every 60 seconds, from `since` to `upto` seconds ago."""
            return [(age, value, owner, controller) for age in range(since, max(upto, 1) - 1, -60)]

        def shared_fires(label, rows, want, labels=None, group=None):
            sr.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
            if rows:
                sr.ch(db.port, "INSERT INTO otel_metrics_gauge (MetricName, TimeUnix, StartTimeUnix, Value, ResourceAttributes, Attributes) VALUES " + ",".join(
                    f"('{METRIC}', now64(9) - {age}, toDateTime64('2026-01-01 00:00:00', 9), {v}, map('service.name', '{CONTROLLER}'), map('owner', '{o}', 'service.instance.id', '{c}'))"
                    for age, v, o, c in rows))
            stored = int(sr.ch(db.port, "SELECT count() FROM otel_metrics_gauge"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} readings were sent and {stored} are stored")
            v = db.value("otel_metrics_gauge", METRIC, shared["labels"] if labels is None else labels, shared["aggregation"], 15, group or shared["groupBy"], shared["consecutiveWindows"])
            check((v >= shared["threshold"]) == want, f"{SHARED}: {label}: {v}, want {'fires' if want else 'silent'}")

        shared_fires("one object for 33 minutes", gauge(), True)
        shared_fires("the same beside a controller that reads 0", gauge() + gauge(value=0, controller="gadgets-v1-controller"), True)
        shared_fires("no point", [], False)
        shared_fires("0", gauge(value=0), False)
        shared_fires("10 minutes only", gauge(since=1980, upto=660, value=0) + gauge(since=600), False)
        # the end, minute by minute: the state lasted long enough to fire, then the reading is 0, or the series stops (the controller stopped)
        for how, after in (("back to 0", True), ("the series disappears", False)):
            for ago, want in ((0, True), (1, not after), (10, not after), (13, not after), (17, False), (30, False), (45, False)):
                rows = gauge(since=(ago + 45) * 60, upto=ago * 60 + 60 if ago else 0) + (gauge(since=ago * 60, value=0) if after and ago else [])
                shared_fires(f"{how} {ago} minutes ago", rows, want)
        for owner in ("gone", "unknown", "unread"):
            shared_fires(f"owner {owner}", gauge(owner=owner, value=3) + gauge(value=0), False)
        halves = gauge(upto=1020) + gauge(since=840, controller="gadgets-v1-controller")
        shared_fires("two controllers with one window each", halves, False)
        # counter-tests
        shared_fires("counter-test: with owner gone in the label that reading fires", gauge(owner="gone", value=3), True, {"owner": "gone"})
        # one group for all: the group's attribute is one that no point has
        shared_fires("counter-test: without the group the two halves fire", halves, True, None, ["no.such.attribute"])
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
