#!/usr/bin/env python3
"""sre-job-failed: the events of a Job that failed, a Job that ran past its deadline (activeDeadlineSeconds) and a Job that its
podFailurePolicy ended included.

The Job controller writes one Warning event with the reason DeadlineExceeded on a Job it stops at its deadline. The kubelet writes the same reason on a
POD with a deadline of its own, and any controller may use the word on its own object, so that reason counts only on an object of kind Job. The cluster
collector watches the core `events` (otel-collector-deployment, k8sobjects), so the object is Body.object.involvedObject, not `regarding`.
PodFailurePolicy is the reason the Job controller writes, once and as a Warning on the Job, when a rule with the action FailJob matches a failed pod.

1. Render. A plain count of event rows with no groupBy (one alert, so one incident for all rows of a window), and a text that says what it counts.
2. Run, in a throwaway ClickHouse with otel_logs made by the chart's own CREATE statement. `above` is count >= threshold. The silent rows are the row
   that fires with ONE field changed.
3. The clause of defaultAlerts.foreignWorkloads applies to every reason, DeadlineExceeded and PodFailurePolicy included.
4. The runbook's query names every failed Job with fixed fields only, counts the rows the alert counts, and leaves a listed platform's Jobs out.
5. Counter-tests: the where (or the query) with one term changed gives the other answer on the same rows.

Run: python3 tests/job-failed-alert-docker.py [repo-root]       (needs Docker and Helm)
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

ALERT = "sre-job-failed"
DEADLINE = "Job was active longer than specified deadline"
# the text of k8s.io/kubernetes pkg/controller/job/pod_failure_policy.go for a rule on an exit code
RULE = "Container main for pod team-a/nightly-1-x7k2p failed with exit code 42 matching FailJob rule at index 0"
NO_ACCOUNT = 'Error creating: pods "nightly-1-" is forbidden: error looking up service account team-a/runner: serviceaccount "runner" not found'


def event(reason="DeadlineExceeded", kind="Job", message=DEADLINE, name="nightly-1", namespace="team-a", minutes=1.0, etype="ADDED", source="k8s-events",
          field="involvedObject", component="job-controller"):
    """One Kubernetes event, `minutes` ago, as the cluster collector stores it."""
    ts = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)
    body = {"type": etype, "object": {"kind": "Event", "apiVersion": "v1", "reason": reason, "type": "Warning", "message": message, "count": 1,
                                      field: {"kind": kind, "namespace": namespace, "name": name, "uid": "11111111-2222-3333-4444-555555555555"},
                                      "source": {"component": component}}}
    r = da.log_row(ts, body, "", source)
    r["ResourceAttributes"] = {"telemetry.source": source}
    return r


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    da.check(ALERT in alerts, f"{ALERT} renders with the default values")
    if ALERT not in alerts:
        sys.exit(1)
    a, where = alerts[ALERT], alerts[ALERT]["where"]
    for k, v in {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "Medium"}.items():
        da.check(a.get(k) == v, f"{ALERT}: spec.{k} = {a.get(k)!r}, want {v!r}")
    da.check(not any(k in a for k in ("groupBy", "metricRef", "aggregation")), f"{ALERT}: a plain count of rows with no group, so one alert whatever the number of rows")
    desc = a.get("description", "")
    da.check("ran past its deadline" in desc and "podFailurePolicy" in desc and "counts the events of all Jobs together" in desc and len(desc) + 2 + len(a.get("runbook", "")) <= 4096,
             f"{ALERT}: the description names the deadline, the podFailurePolicy and what is counted, and fits ({len(desc)} characters)")
    thr = a["threshold"]

    with da.DB(root) as db:
        # otel_logs as the chart's schema Job makes it, without its TTL and without its deduplication window (the same rows are loaded again)
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))

        def count(rows, want, label, w=where):
            """`want` is the number of rows the where counts; a silence must not come from rows that were not stored."""
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")
            n = db.count(w)
            da.check(n == want, f"{label}: {n} of {len(rows)} rows counted, want {want} ({'fires' if want >= thr else 'silent'})")

        no_account = {"reason": "FailedCreate", "message": NO_ACCOUNT}
        by_rule = {"reason": "PodFailurePolicy", "message": RULE}

        # fires
        count([event()], 1, "a Job past its deadline")
        count([event("BackoffLimitExceeded", message="Job has reached the specified backoff limit")], 1, "a Job past its backoff limit")
        count([event("JobFailed", message="failed")], 1, "a Job with the reason JobFailed")
        count([event(**no_account)], 1, "a Job whose pods cannot be created, the ServiceAccount is missing (FailedCreate)")
        count([event(**by_rule)], 1, "a Job that a rule of its podFailurePolicy ended (exit code 42)")
        count([event(etype="MODIFIED")], 1, "the deadline event, repeated (MODIFIED)")
        # several events of one Job are rows of the one alert (no groupBy, above)
        count([event(minutes=3, **no_account), event(minutes=2, etype="MODIFIED", **no_account), event()], 3, "one Job with three events: three rows of one alert")

        # silent: the first row with one field changed
        count([], 0, "no row at all")
        count([event(kind="Pod")], 0, "DeadlineExceeded on a Pod")
        count([event(kind="Widget")], 0, "DeadlineExceeded on a composition")
        count([event(kind="CompositionDefinition")], 0, "DeadlineExceeded on a CompositionDefinition")
        count([event(kind="JobTemplate")], 0, "DeadlineExceeded on a kind that only begins with Job")
        for k in ("Pod", "Widget", "JobTemplate"):
            count([event(kind=k, **by_rule)], 0, f"PodFailurePolicy on a {k}")
        count([event(etype="DELETED", **by_rule)], 0, "the removal of the PodFailurePolicy event")
        count([event("Completed", message=RULE)], 0, "another reason with the same message")
        count([event("ProgressDeadlineExceeded")], 0, "another reason that ends with the same word")
        count([event("Completed")], 0, "a Job that completed")
        count([event("SuccessfulCreate")], 0, "a Job that created its pod, with the same message")
        count([event(etype="DELETED")], 0, "the event's removal (DELETED)")
        count([event(source="")], 0, "the same row under another telemetry.source")
        count([event(field="regarding")], 0, "the object under `regarding`, a form the collector does not store")
        count([event(minutes=16)], 0, "the event of 16 minutes ago")

        # foreignWorkloads: the clause binds to the whole reason term
        listed = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps([{"namespace": "tenant-.+", "name": ".+-x-.+-x-.+"}]))[ALERT]["where"]
        synced = {"namespace": "tenant-a", "name": "nightly-1-x-default-x-a"}
        for label, kw in (("DeadlineExceeded", {}), ("PodFailurePolicy", by_rule), ("FailedCreate", no_account)):
            count([event(**kw, **synced)], 0, f"{label} on a Job of a listed platform", listed)
            count([event(**kw)], 1, f"{label} on a Job of ours, with the same list", listed)
        count([event(**synced)], 1, "the listed platform's Job without the list")

        # the runbook's query
        def query_of(spec):
            m = re.search(r"(SELECT .*? LIMIT 100)\. ", spec.get("runbook", ""))
            if not m:
                raise SystemExit(f"FAIL {ALERT}: the runbook carries no query")
            return m.group(1)

        def ask(q):
            return [json.loads(x) for x in da.ch(db.port, q + " FORMAT JSONEachRow").strip().split("\n") if x]

        rb, query = a["runbook"], query_of(a)
        da.check("%" not in rb and "{{" not in rb and len(rb) <= 3072 and len(desc) + 2 + len(rb) <= 4096, f"the runbook has no token left and fits ({len(rb)} characters, {len(desc) + 2 + len(rb)} with the description)")
        two = [event(minutes=5, **no_account), event(minutes=2, etype="MODIFIED", **no_account), event(name="weekly-7", namespace="team-b", minutes=1)]
        silent = [event(kind="Pod", name="a-pod"), event("Completed", name="done-1"), event(etype="DELETED", name="gone-1"), event(source="", name="other-1")]
        theirs = [event(**synced), event(**no_account, **synced)]
        names = [("Job", "team-b", "weekly-7", "DeadlineExceeded", 1), ("Job", "team-a", "nightly-1", "FailedCreate", 2)]
        foreign = [("Job", "tenant-a", synced["name"], "DeadlineExceeded", 1), ("Job", "tenant-a", synced["name"], "FailedCreate", 1)]

        def shape(out):
            return [(r["kind"], r["namespace"], r["name"], r["reason"], int(r["events"])) for r in out]

        count(two + silent, 3, "two Jobs fail in one window: one alert")
        out = ask(query)
        da.check(shape(out) == names, f"the query names both Jobs, the newest first: {shape(out)}")
        da.check(all(list(r) == ["kind", "namespace", "name", "reason", "first_seen", "last_seen", "time_is", "events"] for r in out) and "serviceaccount" not in json.dumps(out) and DEADLINE not in json.dumps(out),
                 "the query returns fixed fields only, no message text")
        span = [(dt.datetime.fromisoformat(r["last_seen"]) - dt.datetime.fromisoformat(r["first_seen"])).total_seconds() for r in out]
        da.check(len(span) == 2 and span[0] == 0 and 178 <= span[1] <= 182, f"first and last time are those of the Job's own events: {span} seconds apart")
        count([event(**by_rule), event(kind="Pod", name="a-pod", **by_rule)], 1, "a Job ended by a rule, and the same reason on a Pod")
        da.check(shape(ask(query)) == [("Job", "team-a", "nightly-1", "PodFailurePolicy", 1)], "the query names the Job that a rule ended, and only that")
        da.check("PodFailurePolicy: " in rb, "the runbook says what to do for PodFailurePolicy")
        listed_spec = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps([{"namespace": "tenant-.+", "name": ".+-x-.+-x-.+"}]))[ALERT]
        listed_query = query_of(listed_spec)
        count(two + silent + theirs, 3, "the same with a listed platform's Job", listed)
        da.check(shape(ask(listed_query)) == names, "with the list, the query leaves the listed platform's Job out and names ours")
        da.check(sorted(shape(ask(query))) == sorted(names + foreign), "without the list, the query names it too")
        # escapes and exceptName reach the query as they reach the where
        tricky = [{"namespace": "tenant-.+", "name": ".+-x-.+-x-.+", "exceptName": ".+-x-krateo-system-x-.+"}, {"namespace": "ns", "name": "a\\.b"}, {"namespace": "ns", "name": "it's"}]
        spec3 = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps(tricky))[ALERT]
        da.check(len(spec3["runbook"]) <= 3072 and len(spec3["description"]) + 2 + len(spec3["runbook"]) <= 4096, f"three entries still fit ({len(spec3['description']) + 2 + len(spec3['runbook'])} characters)")
        rows = theirs + [event(namespace="tenant-a", name="sync-1-x-krateo-system-x-a"), event(namespace="ns", name="a.b"), event(namespace="ns", name="axb"), event(namespace="ns", name="it's")]
        count(rows, 2, "three entries, one with exceptName, a backslash and a quote", spec3["where"])
        da.check(sorted(r["name"] for r in ask(query_of(spec3))) == ["axb", "sync-1-x-krateo-system-x-a"], "the query keeps the same two objects")

        # a list too long for the text: the query goes without the exclusion and says so, the alert keeps it
        NOTE = "The list can also show Jobs that this alert leaves out."

        def sized(extra):
            """One entry for tenant-a's synced names, its pattern longer by `extra` characters that match nothing."""
            return da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps([{"namespace": "tenant-.+", "name": ".+-x-.+-x-.+|" + "z" * extra}]))[ALERT]

        room = 3072 - len(sized(1)["runbook"]) + 1
        under, over = sized(room), sized(room + 1)
        da.check(len(under["runbook"]) == 3072 and NOTE not in under["runbook"] and "AND NOT (namespace" in under["runbook"], f"a runbook of exactly 3072 characters keeps the exclusion ({len(under['runbook'])})")
        da.check(NOTE in over["runbook"] and "AND NOT (" not in over["runbook"] and "%" not in over["runbook"], "one character more: the query goes without it and the runbook says so")
        da.check(over["where"] == under["where"].replace("z" * room, "z" * (room + 1)), "one character more: the where is the same clause")
        many = [{"namespace": f"tenant-{i:03d}", "name": ".+-x-.+-x-.+", "exceptName": ".+-x-(krateo-system|kyverno|cert-manager)-x-.+"} for i in range(200)]
        long_list = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps(many))[ALERT]
        theirs_200 = [event(namespace="tenant-199", name=synced["name"])]
        for label, s, foreign_rows in (("at the limit", under, theirs), ("one character over", over, theirs), ("200 entries", long_list, theirs_200)):
            da.check(len(s["runbook"]) <= 3072 and len(s["description"]) + 2 + len(s["runbook"]) <= 4096, f"{label}: both limits are kept ({len(s['runbook'])}, {len(s['description']) + 2 + len(s['runbook'])})")
            count(two + foreign_rows, 3, f"{label}: the alert leaves the listed platform's Job out", s["where"])
            shown = {r["name"] for r in ask(query_of(s))}
            da.check(shown == {"nightly-1", "weekly-7"} | (set() if s is under else {synced["name"]}), f"{label}: the query lists {sorted(shown)}")
        da.check(NOTE in long_list["runbook"] and "one of the 200 entries" in long_list["description"], "200 entries: the runbook has the sentence and the description the number")
        da.check(NOTE not in rb and NOTE not in listed_spec["runbook"], "the sentence is there only when the exclusion is not")

        # counter-tests
        load_two = two + silent + theirs
        count(load_two, 5, "every failed row, ours and the listed platform's, without the list")
        cut = re.sub(r" AND NOT \(.*\) GROUP BY", " GROUP BY", listed_query)
        da.check(cut != listed_query and sorted(shape(ask(cut))) == sorted(names + foreign), "counter-test: the query without its clause names the listed platform's Job")
        nameless = query.replace("GROUP BY kind, namespace, name, reason", "GROUP BY kind, namespace, reason").replace("JSONExtractString(Body, 'object', 'involvedObject', 'name') AS name", "'' AS name").replace("namespace, name, reason LIMIT", "namespace, reason LIMIT")
        da.check(not {"nightly-1", "weekly-7"} & {r["name"] for r in ask(nameless)}, "counter-test: the query without the name names no Job")
        def changed(old, new):
            da.check(where.count(old) == 1, f"the where holds {old!r} once")
            return where.replace(old, new)

        kind = " AND JSONExtractString(Body, 'object', 'involvedObject', 'kind') = 'Job'"
        count([event(kind="Pod")], 1, "counter-test: without the kind the Pod's event counts", changed(kind, ""))
        count([event()], 0, "counter-test: with another kind the Job's event does not", changed("'kind') = 'Job'", "'kind') = 'Pod'"))
        count([event()], 0, "counter-test: with another reason the Job's event does not", changed("'DeadlineExceeded'", "'DeadlineExceede'"))
        without = changed(", 'PodFailurePolicy'", "")
        count([event(**by_rule)], 0, "counter-test: without PodFailurePolicy the Job that a rule ended is silent", without)
        count([event()], 1, "the same condition still counts the deadline", without)
        count([event(kind="Pod", **by_rule)], 1, "counter-test: without the kind PodFailurePolicy on a Pod counts", changed(kind, ""))
        count([event(**no_account)], 0, "counter-test: without FailedCreate the missing ServiceAccount is silent", changed(", 'FailedCreate'", ""))
        count([event(etype="DELETED")], 1, "counter-test: without the type the removal counts", changed("JSONExtractString(Body, 'type') != 'DELETED' AND ", ""))
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
