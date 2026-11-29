#!/usr/bin/env python3
"""One alert per cause: sre-krateo-composition-reconcile-error leaves out the CompositionDefinition
controller's "Reconciler error" lines for a definition whose Ready is failed-class, and counts all else.

core-provider requeues a CompositionDefinition it refused for a failed Ready reason with error backoff,
about 1.4 lines a minute per definition, so one failing definition opened this alert and
sre-krateo-definition-not-ready. The where leaves out a line whose controllerKind is CompositionDefinition
and whose (namespace, name) has, at its latest k8s-objects pull in 35 minutes, a Ready (status, reason)
in the failed list (hack/check-cd-ready-reasons.py holds that list to core-provider's registry).

Rows are shaped as read from krateo-057 on 2026-11-29: ServiceName `installer`, JSON Body with msg
"Reconciler error", controllerKind, namespace, name and err; the pulls as tests/definition-alerts-docker.py
writes them. Each case is its own table state, dated from now(). The reconcile-error alert FIRES when
its where counts at least its threshold (3, `above`) rows in the last 15 minutes.

Every case that expects silence first shows, with the exclusion cut out of the where, that the same rows
DO count at least the threshold: zero rows cannot pass (MIN is the number of lines inserted).

  fires-not          a failed-class Ready (each of the six at 2.13.136) on the definition: reconcile-error
                     silent, definition-not-ready fires, on the same rows
  one definition     failed definition's lines beside another definition's lines: only the other's counted
  negative controls  a composition controller's line (same namespace and name as a failed definition, and a
                     plain one), a CompositionDefinition failing with Creating, Deleting, NotObserved,
                     Available, or a pair the registry does not list, one with no pull, one whose pulls
                     are older than 35 minutes, one in another namespace, and one that has recovered (its
                     latest pull healthy): all still fire reconcile-error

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


def line(ts, name, kind="CompositionDefinition", ns=da.NS, service="installer", err="observe failed: x"):
    """One core-provider "Reconciler error" line, as the collector writes it."""
    body = {"level": "ERROR", "msg": "Reconciler error", "service": "core-provider", "controllerKind": kind,
            "namespace": ns, "name": name, "err": err}
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service, "SeverityText": "ERROR",
            "Body": json.dumps(body), "ResourceAttributes": {}, "LogAttributes": {}}


def lines(now, name, n=MIN, **kw):
    return [line(now - dt.timedelta(seconds=20 + 40 * k), name, **kw) for k in range(n)]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    spec_r, spec_n = alerts.get(RECONCILE), alerts.get(da.NOT_READY)
    da.check(spec_r is not None and spec_n is not None, f"{RECONCILE} and {da.NOT_READY} render")
    if spec_r is None or spec_n is None:
        sys.exit(1)
    where, nr = spec_r["where"], spec_n["where"]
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
    da.check("controllerKind" not in old and "Reconciler error" in old, "the where without the exclusion is the old alert")
    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        fresh = da.pulls(now, 10)          # 3 pulls, the latest 2.5 minutes ago

        def case(rows, label, fires, nr_fires=None, n_lines=MIN, controls=True):
            db.load(rows)
            base_n, n = db.count(old), db.count(where)
            da.check(base_n >= thr, f"{label}: the old where counts {base_n} rows (a dated MIN of {n_lines} lines, at least {thr})")
            da.check((n >= thr) == fires, f"{label}: {n} rows, {'fires' if n >= thr else 'does not fire'}"
                     + ("" if (n >= thr) == fires else f", want {'fires' if fires else 'silent'}"))
            if nr_fires is not None:
                m = db.count(nr)
                da.check((m >= 1) == nr_fires, f"{label}: definition-not-ready {m} rows, {'fires' if m else 'silent'}"
                         + ("" if (m >= 1) == nr_fires else f", want {'fires' if nr_fires else 'silent'}"))
            return n

        def pulled(name, status, reason, ts=fresh, ns=da.NS):
            return [da.row(t, name, da.ready(status, reason)) for t in ts] if ns == da.NS else \
                   [dict(da.row(t, name, da.ready(status, reason)), Body=json.dumps({"metadata": {"name": name, "namespace": ns, "generation": 1},
                                                                                    "status": {"conditions": da.ready(status, reason), "observedGeneration": 1}})) for t in ts]

        # fires-not: the six failed reasons
        for r in da.FAILED_AT_2_13_136:
            case(lines(now, "b3-smoke-a") + pulled("b3-smoke-a", "False", r), f"failed Ready {r}: reconcile-error", False, nr_fires=True)
        # the live shape, ValuesSchemaMissing, with the long err text
        long_err = ("observe failed: chart https://example.invalid/ (x) 3.14.0 has no values.schema.json at its root; "
                    "core-provider needs one to type the composition CRD: file does not exist")
        case([line(now - dt.timedelta(seconds=20 + 40 * k), "b3-smoke-a", err=long_err) for k in range(MIN)] + pulled("b3-smoke-a", "False", "ValuesSchemaMissing"),
             "the live line (ValuesSchemaMissing, long err)", False, nr_fires=True)
        # one definition's failed lines beside another's
        mixed = lines(now, "failing") + lines(now, "other") + pulled("failing", "False", "ValuesSchemaMissing") + pulled("other", "False", "Creating")
        db.load(mixed)
        n_all, n = db.count(old), db.count(where)
        names = ch_names(db, where)
        da.check(n_all == 2 * MIN and n == MIN and names == ["other"],
                 f"a failed and a Creating definition together: {n_all} lines before, {n} after, counted names {names}")

        # negative controls: all still fire
        case(lines(now, "b3-smoke-a", kind="Composition", service="some-composition-controller") + pulled("b3-smoke-a", "False", "ValuesSchemaMissing"),
             "a composition controller's line, same namespace and name as a failed definition", True, nr_fires=True)
        case(lines(now, "comp-1", kind="Composition", service="some-composition-controller"), "a composition controller's line, no definition", True)
        case(lines(now, "b3-smoke-a", kind="CompositionDefinition", service="some-other-controller") + pulled("b3-smoke-a", "False", "ValuesSchemaMissing"),
             "a CompositionDefinition-kind line by another controller still names the failed definition: left out too", False, nr_fires=True)
        for status, r in (("False", "Creating"), ("False", "Deleting"), ("Unknown", "NotObserved"), ("True", "Available"),
                          ("True", "ScaledToZero"), ("False", "SomeReasonAddedIn2_14"), ("Unknown", "SomeReasonAddedIn2_14"),
                          ("Unknown", "ValuesSchemaMissing"), ("True", "Unavailable")):
            case(lines(now, "plain-def") + pulled("plain-def", status, r), f"a definition with Ready={status} {r} (not a failed pair)", True)
        case(lines(now, "plain-def"), "a definition with no pull at all", True)
        case(lines(now, "plain-def") + pulled("plain-def", "False", "ValuesSchemaMissing", ts=[now - dt.timedelta(minutes=40 + 5 * k) for k in range(3)]),
             "a definition whose failed pulls are all older than 35 minutes", True)
        case(lines(now, "plain-def") + pulled("plain-def", "False", "ValuesSchemaMissing", ns="other-ns"), "a failed definition of the same name in another namespace", True)
        case(lines(now, "plain-def", ns="other-ns") + pulled("plain-def", "False", "ValuesSchemaMissing"), "a line for the same name in another namespace", True)
        recovered = pulled("plain-def", "False", "ValuesSchemaMissing", ts=[now - dt.timedelta(minutes=12.5), now - dt.timedelta(minutes=7.5)]) \
            + pulled("plain-def", "True", "Available", ts=[now - dt.timedelta(minutes=2.5)])
        case(lines(now, "plain-def") + recovered, "a definition failed earlier whose latest pull is Ready=True", True)
        failing_now = pulled("plain-def", "True", "Available", ts=[now - dt.timedelta(minutes=12.5), now - dt.timedelta(minutes=7.5)]) \
            + pulled("plain-def", "False", "ValuesSchemaMissing", ts=[now - dt.timedelta(minutes=2.5)])
        case(lines(now, "plain-def") + failing_now, "a definition healthy earlier whose latest pull is failed", False, nr_fires=True)
        # the other exclusions of the alert are unchanged
        case(lines(now, "plain-def") + [line(now - dt.timedelta(seconds=5), "x", err="context canceled", kind="Composition")] * 3,
             "controller-runtime's own retries are still not counted, the rest are", True)
        db.load([line(now - dt.timedelta(seconds=20 + k), f"c{k}", kind="Composition", err="context canceled") for k in range(MIN)])
        da.check(db.count(where) == 0, "context canceled lines still do not count")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


def ch_names(db, where):
    out = da.ch(db.port, f"SELECT DISTINCT JSONExtractString(Body, 'name') FROM otel_logs WHERE ({where}) AND Timestamp >= now() - {da.WINDOW}")
    return sorted(out.split())


if __name__ == "__main__":
    main()
