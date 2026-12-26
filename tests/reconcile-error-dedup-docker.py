#!/usr/bin/env python3
"""One alert per cause: sre-krateo-composition-reconcile-error leaves out the CompositionDefinition
controller's "Reconciler error" lines that core-provider logged as refused, and counts all else.

core-provider requeues a CompositionDefinition it refused for a failed Ready reason with error backoff,
about 1.4 lines a minute per definition, so one failing definition opened this alert and
sre-krateo-definition-not-ready. From core-provider 2.13.146 each such reconcile also logs ONE Info line,
`definition refused` (verdict failed, reconcileID = the value on controller-runtime's "Reconciler error"
line of that reconcile; contract docs/internals/engine-log-lines.md). The where leaves out a
CompositionDefinition-controller error line whose reconcileID is on such a refusal line in the last 20
minutes. 0.1.64 joined the definition to its latest 5-minute pull instead, which missed the entry case:
this file runs that old clause on the same rows to show it.

Rows are shaped as read from a production cluster on 2026-11-29 for the error line (ServiceName `installer`, JSON Body
with msg "Reconciler error", controllerKind, namespace, name, err) and as the contract documents for the
refusal line (no live line was available to read; the observe-only case is the 2.13.153 row of the contract). reconcileID is a top-level Body key on both. Each
case is its own table state, dated from now(). The alert FIRES when its where counts at least its threshold
(3, `above`) rows in the last 15 minutes. MIN is the number of error lines per case.

Every case that expects silence first shows, with the exclusion cut out of the where, that the same rows
DO count at least the threshold: zero rows cannot pass.

  excluded           a CD error line with a refusal line of the same reconcileID, for each of the six failed
                     reasons core-provider 2.13.153 logs, the observe-only CreateWithheldByPolicy among them, and in the live shape (long err); with the refusal and the
                     error in the same minute and NO definitions pull at all (the entry case the old join
                     missed: the old clause counts it, the new one does not)
  counted            a refusal line of a DIFFERENT reconcileID; no refusal line (converging or transient
                     error); a composition controller's line even with a matching reconcileID; a refusal that
                     is not verdict failed, from another service, or older than 20 minutes; empty reconcileIDs
  mixed              refused and transient errors together: only the transient ones are counted

Run: python3 tests/reconcile-error-dedup-docker.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

RECONCILE = "sre-krateo-composition-reconcile-error"
CUT = " AND NOT (JSONExtractString(Body, 'controllerKind') = 'CompositionDefinition' AND "
MIN = 5      # "Reconciler error" lines per case, over the alert's threshold of 3
# The exclusion of 0.1.64 to 0.1.67 (a join on the latest 5-minute definitions pull), kept to show it counts
# the entry case. Its failed list is the registry's at 2.13.136.
OLD_JOIN = (" AND NOT (JSONExtractString(Body, 'controllerKind') = 'CompositionDefinition' AND (JSONExtractString(Body, 'namespace'), "
            "JSONExtractString(Body, 'name')) IN (SELECT ns, nm FROM (SELECT JSONExtractString(Body, 'metadata', 'namespace') AS ns, "
            "JSONExtractString(Body, 'metadata', 'name') AS nm, argMax(arrayFirst(c -> JSONExtractString(c, 'type') = 'Ready', "
            "JSONExtractArrayRaw(Body, 'status', 'conditions')), Timestamp) AS r FROM otel_logs WHERE "
            "ResourceAttributes['telemetry.source'] = 'k8s-objects' AND LogAttributes['k8s.resource.name'] = 'compositiondefinitions' "
            "AND Timestamp >= now() - INTERVAL 35 MINUTE GROUP BY ns, nm) WHERE (JSONExtractString(r, 'status'), "
            "JSONExtractString(r, 'reason')) IN (('False', 'Unavailable'), ('False', 'RemoteChartUnreachable'), "
            "('False', 'SchemaDefaultContradiction'), ('False', 'ValuesSchemaMissing'), ('False', 'DerivedNameTooLong'), "
            "('False', 'CreateWithheldByPolicy'))))")
FAILED_LOGGED = ("Unavailable", "RemoteChartUnreachable", "SchemaDefaultContradiction", "ValuesSchemaMissing", "DerivedNameTooLong",
                 "CreateWithheldByPolicy")


def ts_str(ts):
    return ts.strftime("%Y-%m-%d %H:%M:%S.%f")


def line(ts, name, kind="CompositionDefinition", ns=da.NS, service="installer", err="observe failed: *errors.errorString (its text is not shown here)", rid=""):
    """One core-provider "Reconciler error" line, as the collector writes it."""
    body = {"level": "ERROR", "msg": "Reconciler error", "service": "core-provider", "controllerKind": kind,
            "namespace": ns, "name": name, "err": err, "reconcileID": rid}
    return {"Timestamp": ts_str(ts), "ServiceName": service, "SeverityText": "ERROR",
            "Body": json.dumps(body), "ResourceAttributes": {}, "LogAttributes": {}}


def refused(ts, name, rid, reason="ValuesSchemaMissing", verdict="failed", ns=da.NS, service="installer"):
    """One `definition refused` line, as docs/internals/engine-log-lines.md documents it."""
    body = {"level": "INFO", "msg": "definition refused", "service": "core-provider", "controller": "compositiondefinition",
            "reason": reason, "verdict": verdict, "namespace": ns, "name": name, "reconcileID": rid, "generation": 1}
    return {"Timestamp": ts_str(ts), "ServiceName": service, "SeverityText": "INFO",
            "Body": json.dumps(body), "ResourceAttributes": {}, "LogAttributes": {}}


def lines(now, name, n=MIN, tag="r", **kw):
    """n error lines, one reconcileID each (<tag>-<k>)."""
    return [line(now - dt.timedelta(seconds=20 + 40 * k), name, rid=f"{tag}-{k}", **kw) for k in range(n)]


def refusals(now, name, n=MIN, tag="r", skip=(), **kw):
    """The refusal lines of lines(now, name, n, tag): one second before each error line."""
    return [refused(now - dt.timedelta(seconds=21 + 40 * k), name, f"{tag}-{k}", **kw) for k in range(n) if k not in skip]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    spec_r = alerts.get(RECONCILE)
    da.check(spec_r is not None, f"{RECONCILE} renders")
    if spec_r is None:
        sys.exit(1)
    where = spec_r["where"]
    thr = spec_r["threshold"]
    da.check(thr == 3 and spec_r["thresholdType"] == "above" and spec_r["interval"] == "15m",
             f"{RECONCILE}: threshold {thr} above 15m, as before")
    da.check(where.count(CUT) == 1, "the where holds the CompositionDefinition exclusion once")
    # The where with the exclusion cut out is the alert as it was: the exclusion is one self-closing
    # AND NOT (...) term, so find its end by parenthesis depth.
    start = where.index(CUT) + len(" AND ")
    depth, end = 0, start
    for i in range(start + len("NOT "), len(where)):
        depth += where[i] == "("
        depth -= where[i] == ")"
        if depth == 0:
            end = i + 1
            break
    old = where[:start - len(" AND ")] + where[end:]
    old_join = old + OLD_JOIN
    da.check("controllerKind" not in old and "Reconciler error" in old, "the where without the exclusion is the alert before any exclusion")
    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

        def case(rows, label, fires, n_lines=MIN):
            db.load(rows)
            base_n, n = db.count(old), db.count(where)
            da.check(base_n >= thr, f"{label}: without the exclusion the where counts {base_n} rows (a dated MIN of {n_lines} lines, at least {thr})")
            da.check((n >= thr) == fires, f"{label}: {n} rows, {'fires' if n >= thr else 'does not fire'}"
                     + ("" if (n >= thr) == fires else f", want {'fires' if fires else 'silent'}"))
            return n

        # excluded: each failed reason core-provider logs
        for r in FAILED_LOGGED:
            case(lines(now, "b3-smoke-a") + refusals(now, "b3-smoke-a", reason=r), f"refused for {r}", False)
        # the 2.13.153 observe-only line, in the exact shape of docs/internals/engine-log-lines.md at that tag
        # (msg, keys and values as for any refusal; reason CreateWithheldByPolicy, verdict failed), and the
        # provider-runtime error text it pairs with (the join does not read it). Excluded by the reconcileID join, with no text match.
        obs_err = "observe failed: external resource does not exist"
        case([line(now - dt.timedelta(seconds=20 + 40 * k), "obs-def", err=obs_err, rid=f"o-{k}") for k in range(MIN)]
             + [refused(now - dt.timedelta(seconds=21 + 40 * k), "obs-def", f"o-{k}", reason="CreateWithheldByPolicy") for k in range(MIN)],
             "an observe-only CreateWithheldByPolicy reconcile with its refusal line", False)
        # control: the same window also holds errors that were not refused. They still fire, and only they are counted.
        db.load([line(now - dt.timedelta(seconds=20 + 40 * k), "obs-def", err=obs_err, rid=f"o-{k}") for k in range(MIN)]
                + [refused(now - dt.timedelta(seconds=21 + 40 * k), "obs-def", f"o-{k}", reason="CreateWithheldByPolicy") for k in range(MIN)]
                + lines(now, "transient-def", tag="t"))
        n, names = db.count(where), ch_names(db, where)
        da.check(n == MIN and n >= thr and names == ["transient-def"],
                 f"observe-only refusals beside non-refused errors: {n} rows counted, names {names}, still fires")
        # the live shape of the error line, a long err text with the words controllers put in front of it
        long_err = ("observe failed: the chart's values do not satisfy its values.schema.json; details are not shown here; "
                    "chart template failed at made-up/templates/widget.yaml:12; its text is not shown here")
        case([line(now - dt.timedelta(seconds=20 + 40 * k), "b3-smoke-a", err=long_err, rid=f"r-{k}") for k in range(MIN)]
             + refusals(now, "b3-smoke-a"), "the live line (long err) with its refusal", False)
        # the entry case: refusal and error in the same minute, before any definitions pull exists
        same_min = now.replace(second=30, microsecond=0)
        if same_min > now:
            same_min -= dt.timedelta(minutes=1)
        entry = [line(same_min - dt.timedelta(milliseconds=100 * k), "fresh-def", rid=f"e-{k}") for k in range(MIN)] \
            + [refused(same_min - dt.timedelta(milliseconds=100 * k + 50), "fresh-def", f"e-{k}") for k in range(MIN)]
        db.load(entry)
        n_old, n_new = db.count(old_join), db.count(where)
        da.check(n_old >= thr and n_new == 0,
                 f"the entry case (refusal and error in the same minute, no pull): the 0.1.64 join counts {n_old} rows, the reconcileID exclusion {n_new}")
        # partial: only some reconciles refused: the others are counted
        db.load(lines(now, "d") + refusals(now, "d", skip=(0, 1)))
        n = db.count(where)
        da.check(n == 2, f"two of {MIN} error lines without a refusal are counted: {n}")
        # one definition's refused lines beside another's transient errors
        db.load(lines(now, "failing", tag="f") + refusals(now, "failing", tag="f") + lines(now, "other", tag="o"))
        names = ch_names(db, where)
        n_all, n = db.count(old), db.count(where)
        da.check(n_all == 2 * MIN and n == MIN and names == ["other"],
                 f"refused and transient errors together: {n_all} lines before, {n} after, counted names {names}")

        # counted
        case(lines(now, "d", tag="r") + refusals(now, "d", tag="other"),
             "a refusal line of a different reconcileID", True)
        case(lines(now, "d"), "no refusal line (a converging or transient error)", True)
        case(lines(now, "d", kind="Composition", service="some-composition-controller") + refusals(now, "d"),
             "a composition controller's line, even with a matching reconcileID", True)
        case(lines(now, "d") + refusals(now, "d", verdict="converging"), "a refusal line whose verdict is not failed", True)
        case(lines(now, "d") + refusals(now, "d", service="some-other-service"), "a refusal line from another service", True)
        old_ref = [refused(now - dt.timedelta(minutes=21 + k), "d", f"r-{k}") for k in range(MIN)]
        case(lines(now, "d") + old_ref, "refusal lines older than 20 minutes", True)
        case([line(now - dt.timedelta(seconds=20 + 40 * k), "d", rid="") for k in range(MIN)]
             + [refused(now - dt.timedelta(seconds=21 + 40 * k), "d", "") for k in range(MIN)],
             "empty reconcileIDs never match", True)
        # the other exclusions of the alert are unchanged
        case(lines(now, "plain-def") + [line(now - dt.timedelta(seconds=5), "x", err="context canceled", kind="Composition")] * 3,
             "controller-runtime's own retries are still not counted, the rest are", True)
        db.load([line(now - dt.timedelta(seconds=20 + k), f"c{k}", kind="Composition", err="context canceled") for k in range(MIN)])
        da.check(db.count(where) == 0, "context canceled lines still do not count")

        # The where with the two phrase exclusions cut out, and with them as 0.1.100 had them (JSON keys only).
        phr = "positionCaseInsensitive(if(isValidJSON(Body), concat(JSONExtractString(Body, 'err'), JSONExtractString(Body, 'error')), Body), '%s') = 0"
        da.check(all(f" AND {phr % t}" in old for t in ("context canceled", "the object has been modified")),
                 "the where holds both phrase exclusions, JSON keys for a JSON Body and the whole Body otherwise")
        noexc, v100 = old, old
        for t in ("context canceled", "the object has been modified"):
            noexc = noexc.replace(f" AND {phr % t}", "")
            v100 = v100.replace(phr % t, phr.replace("if(isValidJSON(Body), ", "").replace(", Body)", "") % t, 1)
        da.check(noexc != old and v100 != old, "the cut and the 0.1.100 forms differ from the where")

        # console-format lines (the syncer of a tenant child cluster (vcluster): zap console, tab-separated, JSON at the end)
        def console(ts, err, pod="p"):
            tail = json.dumps({"component": "vcluster", "controller": "pod", "namespace": "krateo-system", "name": pod,
                               "reconcileID": f"c-{pod}", "error": err})
            body = "\t".join([ts.strftime("%Y-%m-%d %H:%M:%S"), "ERROR", "controller/controller.go:494", "Reconciler error", tail])
            return {"Timestamp": ts_str(ts), "ServiceName": "tenant-a", "SeverityText": "ERROR", "Body": body,
                    "ResourceAttributes": {}, "LogAttributes": {"container": "syncer"}}
        conflict = ('sync: patch host object: update object status: Operation cannot be fulfilled on pods "p": the object has been modified; '
                    'please apply your changes to the latest version and try again')
        rows = [console(now - dt.timedelta(seconds=20 + k), conflict, f"p{k}") for k in range(MIN)]
        db.load(rows)
        base_n, n, n100 = db.count(noexc), db.count(where), db.count(v100)
        da.check(base_n >= thr and n100 >= thr and n == 0,
                 f"console-format conflict lines: {base_n} rows without the exclusions, {n100} with 0.1.100's, {n} with the new, want 0")
        db.load([console(now - dt.timedelta(seconds=20 + k), "sync: " + "Context Canceled", f"p{k}") for k in range(MIN)])
        da.check(db.count(where) == 0, "console-format context canceled lines do not count")
        # positive control: a console Reconciler error that is neither still counts, the syncer is not excluded as a whole
        db.load([console(now - dt.timedelta(seconds=20 + k), "sync: create host object: pods is forbidden: quota exceeded", f"p{k}")
                 for k in range(MIN)])
        n = db.count(where)
        da.check(n == MIN and n >= thr, f"console-format non-conflict Reconciler errors still count: {n}")
        # mixed: only the non-conflict console lines are counted
        db.load(rows + [console(now - dt.timedelta(seconds=30 + k), "sync: boom", f"q{k}") for k in range(MIN)])
        n = db.count(where)
        da.check(n == MIN, f"console conflicts beside console non-conflicts: {n} counted, want {MIN}")
        # a JSON-format conflict line is still excluded, in err and in error
        jl = [line(now - dt.timedelta(seconds=20 + k), f"j{k}", kind="Composition", err=conflict) for k in range(MIN)]
        db.load(jl)
        da.check(db.count(noexc) >= thr and db.count(v100) == 0 and db.count(where) == 0, "JSON-format conflict lines (err) still do not count")
        jl = []
        for k in range(MIN):
            r = line(now - dt.timedelta(seconds=20 + k), f"j{k}", kind="Composition")
            b = json.loads(r["Body"]); b.pop("err"); b["error"] = conflict; r["Body"] = json.dumps(b)
            jl.append(r)
        db.load(jl)
        da.check(db.count(noexc) >= thr and db.count(v100) == 0 and db.count(where) == 0, "JSON-format conflict lines (error) still do not count")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


def ch_names(db, where):
    out = da.ch(db.port, f"SELECT DISTINCT JSONExtractString(Body, 'name') FROM otel_logs WHERE ({where}) AND Timestamp >= now() - {da.WINDOW}")
    return sorted(out.split())


if __name__ == "__main__":
    main()
