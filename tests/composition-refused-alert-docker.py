#!/usr/bin/env python3
"""sre-krateo-composition-refused: a composition whose chart is refused, and the same composition left out of the observe-failure alert.

The line, from core-provider's composition controller (its contract: the message and the keys): Info `composition refused` with kind, apiVersion,
namespace, name, reason, generation and traceId, once per pass that fails because the chart cannot be rendered. No message is on it.

1. Render. High, core, containerLogs, threshold 1 above 15m, no groupBy; the texts fit HyperDX and say what OK means; the reason list is the same in
   the where, in sre-krateo-composition-observe-failure's where and in the runbook's query.
2. Run, in a throwaway ClickHouse with otel_logs made by the chart's own CREATE statement. The alert FIRES when its where counts at least its
   threshold in the last 15 minutes (`above` is count >= threshold).
     fires      each of the three reasons over 8 minutes; passes every 60 seconds and every 3 minutes; any service name
     silent     one refusal with its quick retries (6 lines in half a minute); 4 and a half minutes of refusals; the two reasons that are not counted and
                one nobody lists; the words in another field, a longer message, a line that is not JSON, another telemetry.source; two short refusals of two
                compositions, of one name in two namespaces and of one name in two kinds
     the clock  a refusal of 40 minutes looked at every minute: silent up to minute 4, firing from 6 to 54, silent from 56 (15 minutes after the last line)
3. One fault, one alert. The error lines of a refused composition count in the observe-failure alert no more, those of any other still do (another name,
   namespace or kind; a reason that is not counted; a refusal line older than 20 minutes; no refusal line at all). With the refused alert switched off, the same rows open the
   observe-failure alert; with container logs off it reads the events, and these open it.
4. The runbook's query lists every refused composition with its newest reason, and shows a trace id only when it has 32 hex characters.
5. Counter-tests: the where with one term changed gives the other answer on the same rows.

Run: python3 tests/composition-refused-alert-docker.py [repo-root]       (needs Docker and Helm)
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

REFUSED = "sre-krateo-composition-refused"
OBSERVE = "sre-krateo-composition-observe-failure"
RECONCILE = "sre-krateo-composition-reconcile-error"
COUNTED = ("TemplateRefused", "ValuesSchemaViolation", "InspectorRejected")
NOT_COUNTED = ("InspectorUnavailable", "UnservedKind", "AReasonNobodyLists")
REASON_LIST = "('TemplateRefused', 'ValuesSchemaViolation', 'InspectorRejected')"
TRACE = "0af7651916cd43dd8448eb211c80319c"
CONTROLLER = "widgets-v1-controller"


def ago(minutes):
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)


def refusal(minutes, name="comp-a", namespace="team-a", kind="Widget", reason="TemplateRefused", service="widgets-v1-controller", source="", trace="k3x9q", **over):
    """One `composition refused` line, `minutes` ago, as the composition controller writes it."""
    ts = ago(minutes)
    body = {"time": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "level": "INFO", "msg": "composition refused", "traceId": trace, "kind": kind,
            "apiVersion": "composition.example.invalid/v1-0-0", "name": name, "namespace": namespace, "queuedAt": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reason": reason, "generation": 3}
    body.update(over)
    r = da.log_row(ts, body, service, source)
    r["ResourceAttributes"]["k8s.container.name"] = CONTROLLER   # the container's name does not follow the release's name
    r["LogAttributes"] = {"log.file.path": f"/var/log/pods/{da.NS}_{CONTROLLER}-7d9f-x_11111111-2222-3333-4444-555555555555/{CONTROLLER}/0.log"}
    return r


def passes(first, last, every=1.0, **kw):
    """Lines from `first` minutes ago to `last` minutes ago, one per `every` minutes."""
    out, m = [], first
    while m >= last - 1e-9:
        out.append(refusal(m, **kw))
        m -= every
    return out


def burst(minutes, n=6, **kw):
    """One refusal: the pass and its quick retries, n lines within half a minute."""
    return [refusal(minutes - 0.5 * k / (n - 1), **kw) for k in range(n)]


def event(minutes, name="comp-a", namespace="team-a", kind="Widget"):
    body = {"type": "ADDED", "object": {"reason": "CannotObserveExternalResource", "type": "Warning", "message": "the chart was refused",
                                        "involvedObject": {"kind": kind, "namespace": namespace, "name": name}}}
    r = da.log_row(ago(minutes), body, "", "k8s-events")
    r["ResourceAttributes"] = {"telemetry.source": "k8s-events"}
    return r


def events(n=5, **kw):
    return [event(0.5 + k, **kw) for k in range(n)]


def failures(name="comp-a", namespace="team-a", kind="Widget"):
    """The controller's own error line of the same passes: five over 6 minutes, enough for the observe-failure alert."""
    return [refusal(0.5 + 1.5 * k, name=name, namespace=namespace, kind=kind, msg="Cannot observe external resource", level="ERROR", reason="", err="the chart was refused") for k in range(5)]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    for n in (REFUSED, OBSERVE, RECONCILE):
        da.check(n in alerts, f"{n} renders with the default values")
    if not all(n in alerts for n in (REFUSED, OBSERVE, RECONCILE)):
        sys.exit(1)
    a, where, obs, rec = alerts[REFUSED], alerts[REFUSED]["where"], alerts[OBSERVE]["where"], alerts[RECONCILE]["where"]
    for k, v in {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "High",
                 "evidenceWhere": "ResourceAttributes['telemetry.source'] = ''"}.items():
        da.check(a.get(k) == v, f"{REFUSED}: spec.{k} = {a.get(k)!r}, want {v!r}")
    da.check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "source", "maintenancePolicy")), f"{REFUSED}: a plain count of log rows, held back by a maintenance window")
    desc, rb = a.get("description", ""), a.get("runbook", "")
    da.check(0 < len(rb) <= 3072 and len(desc) + 2 + len(rb) <= 4096 and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb),
             f"{REFUSED}: the runbook is set and HyperDX takes it ({len(rb)} characters, {len(desc) + 2 + len(rb)} with the description)")
    da.check("ends 15 minutes after the last refusal line" in desc and "OK means only that no refusal was logged" in desc and "can still be refused" in desc,
             f"{REFUSED}: the description says when it ends and that OK is not proof")
    da.check(where.count(REASON_LIST) == 2 and obs.count(REASON_LIST) == 1 and rb.count(REASON_LIST) == 1,
             "the reason list is the same in both terms of the where, in the observe-failure where and in the runbook's query")
    da.check(all(r + ":" in rb for r in COUNTED), "the runbook has a step for each reason")
    obs_rb = alerts[OBSERVE].get("runbook", "")
    da.check(len(alerts[OBSERVE]["description"]) + 2 + len(obs_rb) <= 4096 and REFUSED in alerts[OBSERVE]["description"], f"{OBSERVE}: its description names {REFUSED}, and still fits")
    thr, obs_thr = a["threshold"], alerts[OBSERVE]["threshold"]

    with da.DB(root) as db:
        # otel_logs as the chart's schema Job makes it, not a copy: the statement without its TTL (the rows are dated from now) and without its
        # deduplication window (the same rows are loaded again for a counter-test, and must be stored again)
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))
        da.check("idx_lower_body" in da.ch(db.port, "SHOW CREATE TABLE otel_logs"), "otel_logs is made by the chart's own statement (with its text index)")

        def load(rows):
            """A silence must not come from rows that were not stored."""
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")

        def fires(label, rows, want, w=where, limit=thr):
            load(rows)
            n = db.count(w)
            da.check((n >= limit) == want, f"{label}: {n} rows, {'fires' if n >= limit else 'silent'}, want {'fires' if want else 'silent'}")
            return n

        # fires
        for r in COUNTED:
            fires(f"{r} for 8 minutes, a pass every 60 s", passes(8.2, 0.2, reason=r), True)
        fires("refused for 7 minutes, a pass every 3 minutes", passes(7.2, 0.2, 3), True)
        fires("one refusal with its quick retries, then a pass every 60 s for 6 minutes", burst(6.5) + passes(5.5, 0.5), True)
        fires("5 and a half minutes", passes(5.7, 0.2, 0.5), True)
        fires("any service name", passes(8.2, 0.2, service="a-hashed-name-7f9c"), True)
        n = fires("one composition refused for 8 minutes, another one once", passes(8.2, 0.2) + burst(3, name="comp-b"), True)
        da.check(n == 9, f"only the rows of the composition that is held refused count: {n}, want 9")

        # silent
        fires("no row at all", [], False)
        fires("one refusal with its quick retries (6 lines in half a minute)", burst(3), False)
        fires("4 and a half minutes", passes(4.7, 0.2, 0.5), False)
        for r in NOT_COUNTED:
            fires(f"reason {r} for 8 minutes", passes(8.2, 0.2, reason=r), False)
        fires("a longer message", passes(8.2, 0.2, msg="composition refused: the chart"), False)
        fires("the words in another field", passes(8.2, 0.2, msg="reconcile ended", err="composition refused"), False)
        fires("a line that quotes the whole line", passes(8.2, 0.2, msg="seen", line=json.dumps({"msg": "composition refused", "reason": "TemplateRefused"})), False)
        plain = passes(8.2, 0.2)
        for r in plain:
            r["Body"] = "INFO composition refused reason=TemplateRefused kind=Widget namespace=team-a name=comp-a"
        fires("a line that is not JSON", plain, False)
        fires("the same line under another telemetry.source", passes(8.2, 0.2, source="k8s-events"), False)
        two = burst(8) + burst(2, name="comp-b")
        fires("two compositions, each refused once, 6 minutes apart", two, False)
        two_ns = burst(8) + burst(2, namespace="team-b")
        fires("one name in two namespaces, each refused once", two_ns, False)
        fires("one name in two kinds, each refused once", burst(8) + burst(2, kind="Gadget"), False)

        # the clock: refused from minute 0 to minute 40, looked at every minute; the rows move, the database's now() does not
        for every in (1, 3):
            stamps = [m for m in range(0, 41, every)]
            last, wrong, first_fire = stamps[-1], [], None
            for e in range(0, last + 21):
                load([refusal(e - m + 0.05) for m in stamps if m <= e])
                on = db.count(where) >= thr
                if on and first_fire is None:
                    first_fire = e
                want = None
                if e <= 4 or e >= last + 16:
                    want = False
                elif (6 if every == 1 else 7) <= e <= last + 14:
                    want = True
                if want is not None and on != want:
                    wrong.append((e, "fires" if on else "silent"))
            da.check(not wrong, f"a refusal of {last} minutes with a pass every {every} minute(s): silent up to minute 4, held until 14 minutes after the last line, silent from 16 on "
                     f"(first at minute {first_fire}; wrong: {wrong})")

        # one fault, one alert
        def both(label, rows, want_refused, want_observe):
            load(rows)
            r, o, c = db.count(where), db.count(obs), db.count(rec)
            da.check((r >= thr) == want_refused and (o >= obs_thr) == want_observe and c == 0,
                     f"{label}: {REFUSED} {r} rows (want {'fires' if want_refused else 'silent'}), {OBSERVE} {o} (want {'fires' if want_observe else 'silent'}), {RECONCILE} {c} (want 0)")

        held = passes(8.2, 0.2)
        both("a refused composition, its refusal lines and its error lines", held + failures(), True, False)
        both("the error lines alone (a core-provider that writes no refusal line)", failures(), False, True)
        both("error lines of another composition", held + failures(name="comp-b"), True, True)
        both("error lines of the same name in another namespace", held + failures(namespace="team-b"), True, True)
        both("error lines of the same name of another kind", held + failures(kind="Gadget"), True, True)
        both("chart-inspector gives no answer: the error lines count", passes(8.2, 0.2, reason="InspectorUnavailable") + failures(), False, True)
        both("a refusal line 19 minutes old still leaves its composition out", burst(19) + failures(), False, False)
        both("a refusal line 21 minutes old does not", burst(21.5) + failures(), False, True)
        both("the events are not read where container logs are collected", events(), False, False)
        # with the refused alert switched off the same rows count in the observe-failure alert, so somebody hears of the composition
        for how, args in (("disabled by name", ("--set-json", f'defaultAlerts.disabled=["{REFUSED}"]')), ("containerLogs false", ("--set", "defaultAlerts.containerLogs=false"))):
            other = da.render(root, *args)
            da.check(REFUSED not in other, f"{how}: {REFUSED} does not render")
            rows = events() if how == "containerLogs false" else failures()
            fires(f"{how}: a refused composition opens {OBSERVE}", held + rows, True, other[OBSERVE]["where"], other[OBSERVE]["threshold"])
        load(held + failures() + failures(name="comp-b"))
        names = da.ch(db.port, f"SELECT DISTINCT JSONExtractString(Body, 'name') FROM otel_logs WHERE {obs}").split()
        da.check(names == ["comp-b"], f"beside a refused composition only the other one's error lines count: {names}")

        # the runbook's query
        m = re.search(r"(SELECT .*? ORDER BY last_line DESC)\. ", rb)
        da.check(m is not None, "the runbook carries a ready-to-paste query")
        if m:
            load(passes(9, 3, reason="ValuesSchemaViolation") + [refusal(1, reason="TemplateRefused", trace=TRACE)]
                 + burst(4, name="comp-b", namespace="team-b", kind="Gadget", trace="short1") + burst(12, name="comp-c", trace=TRACE + "0")
                 + passes(8, 1, name="comp-d", reason="InspectorUnavailable"))
            out = [json.loads(x) for x in da.ch(db.port, m.group(1) + " FORMAT JSONEachRow").strip().split("\n") if x]
            got = [(r["kind"], r["namespace"], r["name"], r["reason"], int(r["refusals"]), r["trace_id"]) for r in out]
            want = [("Widget", "team-a", "comp-a", "TemplateRefused", 8, TRACE), ("Gadget", "team-b", "comp-b", "TemplateRefused", 6, ""), ("Widget", "team-a", "comp-c", "TemplateRefused", 6, "")]
            da.check(got == want, f"the query lists every refused composition, its newest reason, and a trace id only with 32 hex characters: {got}")

        # counter-tests
        def changed(old, new, w=where):
            x = w.replace(old, new)
            da.check(x != w, f"the where holds {old!r}")
            return x

        fires("counter-test: without the 5 minutes one refusal fires", burst(3), True, changed("INTERVAL 300 SECOND", "INTERVAL 0 SECOND"))
        fires("counter-test: with another message in the where the refused composition is silent", held, False, changed("'composition refused'", "'composition rejected'"))
        fires("counter-test: without TemplateRefused in the list it is silent", held, False, changed("'TemplateRefused', ", ""))
        fires("counter-test: with InspectorUnavailable in the list that reason fires", passes(8.2, 0.2, reason="InspectorUnavailable"), True,
              changed("'InspectorRejected')", "'InspectorRejected', 'InspectorUnavailable')"))
        fires("counter-test: without the name in the key two compositions refused once fire", two, True, changed("JSONExtractString(Body, 'name')", "''"))
        fires("counter-test: without the namespace in the key one name in two namespaces fires", two_ns, True, changed("JSONExtractString(Body, 'namespace')", "''"))
        load(held + failures())
        cut = re.sub(r" AND \(JSONExtractString\(Body, 'kind'\), JSONExtractString\(Body, 'namespace'\), JSONExtractString\(Body, 'name'\), extract\([^)]*, '[^']*'\)\) NOT IN .*$", "", obs)
        da.check(cut != obs and db.count(cut) == 5 and db.count(obs) == 0,
                 f"counter-test: the observe-failure where without its new term counts the refused composition's {db.count(cut)} error lines, with it {db.count(obs)}")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
