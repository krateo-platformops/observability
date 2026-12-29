#!/usr/bin/env python3
"""sre-llm-usage-not-accepted and sre-llm-usage-record-refused, over the lines krateo-llm-usage-writer 0.4.0 writes.

The lines (docs/llm-usage-writer.md): `usage accepted` and `usage not accepted`, one per part of a pass (`current`, `older`; an older line names its block by
`window_start`), and `usage record refused`. A pass runs every 5 minutes in a new pod.

1. Render. High and Medium, core, containerLogs, no groupBy; the texts fit HyperDX and say "at least one record" and that OK is not proof.
2. Run, in a throwaway ClickHouse with otel_logs made by the chart's own CREATE statement. `above` is count >= threshold; each where is a gate, so the rows
   counted are any log rows of the window and one ordinary row is always there.
     the clock       a disturbance of 60 minutes looked at every minute: silent before minute 30, firing until the first accepted pass
     current/older   one part's accepted lines do not end the other's failure; one block that keeps failing among blocks that are accepted fires at its second turn
     silent          short failures, failures with an accepted line between them, two namespaces that each fail briefly, other lines, another component
     a refused record  one line in 24 hours fires, however many; an older one does not
3. The runbooks' queries return the lines with their reasons and name no owner.
4. Counter-tests: a where with one term changed gives the other answer on the same rows.

Run: python3 tests/llm-usage-alerts-docker.py [repo-root]       (needs Docker and Helm)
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

NOT_ACCEPTED, REFUSED = "sre-llm-usage-not-accepted", "sre-llm-usage-record-refused"
BLOCKS = [f"2026-12-20T{h:02d}:00:00Z" for h in range(0, 24, 2)] + [f"2026-12-21T{h:02d}:00:00Z" for h in range(0, 10, 2)]   # 17 blocks, one per pass in turn


def line(minutes, msg, part="current", ns="krateo-system", component="krateo-llm-usage-writer", service="krateo-llm-usage-writer", source="", **over):
    """One line of the writer, `minutes` ago, as its script writes it; the pod is another one for every pass."""
    ts = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes)
    body = {"time": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "level": "info" if msg == "usage accepted" else "error", "msg": msg, "component": component, "part": part}
    if msg == "usage accepted":
        body.update(window_start="2026-12-21T10:00:00Z", window_end="2026-12-21T10:30:00Z", records=12, requests=1, refused=0)
    elif msg == "usage not accepted":
        body.update(window_start="2026-12-21T10:00:00Z", window_end="2026-12-21T10:30:00Z", http_status=503, reason="no answer or a server error", records=12, accepted=0)
    elif msg == "usage record refused":
        body.update(window_start="2026-12-21T10:00:00Z", metric="llm_cost_usd", http_status=400, reason="record not valid")
    body.update(over)
    r = da.log_row(ts, body, service, source)
    r["ResourceAttributes"] = {"telemetry.source": source, "k8s.namespace.name": ns, "k8s.pod.name": f"krateo-llm-usage-writer-{int(ts.timestamp()) // 300}-x", "k8s.container.name": "writer"}
    return r


def bad(minutes, part="current", **kw):
    return line(minutes, "usage not accepted", part, **kw)


def good(minutes, part="current", **kw):
    return line(minutes, "usage accepted", part, **kw)


def every(first, last, make, step=5, **kw):
    """`make` for each pass from `first` minutes ago to `last` minutes ago."""
    out, m = [], first
    while m >= last - 1e-9:
        out.append(make(m, **kw))
        m -= step
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    for n in (NOT_ACCEPTED, REFUSED):
        da.check(n in alerts, f"{n} renders with the default values")
    if not all(n in alerts for n in (NOT_ACCEPTED, REFUSED)):
        sys.exit(1)
    for n, sev in ((NOT_ACCEPTED, "High"), (REFUSED, "Medium")):
        a = alerts[n]
        for k, v in {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": sev}.items():
            da.check(a.get(k) == v, f"{n}: spec.{k} = {a.get(k)!r}, want {v!r}")
        da.check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "maintenancePolicy")), f"{n}: a plain count of log rows, held back by a maintenance window")
        d, r = a.get("description", ""), a.get("runbook", "")
        da.check(0 < len(r) <= 3072 and len(d) + 2 + len(r) <= 4096 and "{{" not in r and "%" not in r, f"{n}: HyperDX takes the texts ({len(r)} characters, {len(d) + 2 + len(r)} with the description)")
    da.check("At least one usage record" in alerts[REFUSED]["description"] and "the number of lines is not the number of records" in alerts[REFUSED]["description"], f"{REFUSED}: the description does not count lines as records")
    da.check("it does not report a ClickHouse outage" in alerts[NOT_ACCEPTED]["description"], f"{NOT_ACCEPTED}: the description says what it cannot report")
    rb = alerts[NOT_ACCEPTED]["runbook"]
    da.check(all(x in rb for x in ("account refused", "no answer or a server error", "no time left", "every record refused", "too many records refused", "request refused", "sums not readable", "clickhouse:")), f"{NOT_ACCEPTED}: the runbook has a step for each reason")
    da.check("list of writers" in rb and "record.source" in rb, f"{NOT_ACCEPTED}: the runbook names both causes of a 403")
    da.check("sre-job-failed can be open beside this alert because of the same record" in alerts[REFUSED]["runbook"], f"{REFUSED}: the runbook says that a failed Job can come from the same record")
    where, where_rec, thr = alerts[NOT_ACCEPTED]["where"], alerts[REFUSED]["where"], 1

    with da.DB(root) as db:
        # otel_logs as the chart's schema Job makes it, without its TTL and without its deduplication window (the same rows are loaded again)
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))

        def fires(label, rows, want, w=where):
            rows = rows + [line(0.1, "pass start")]
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")
            n = db.count(w)
            da.check((n >= thr) == want, f"{label}: {n} rows, {'fires' if n >= thr else 'silent'}, want {'fires' if want else 'silent'}")

        # fires
        fail35 = every(35.5, 0.5, bad)
        fires("the current windows fail for 35 minutes", fail35, True)
        fires("the same after an accepted pass", [good(40.5)] + fail35, True)
        fires("the older part fails at every pass, each time another block, while the current windows go through",
              [r for i, m in enumerate(range(35, -1, -5)) for r in (good(m + 0.5), bad(m + 0.4, "older", window_start=BLOCKS[i]))], True)
        # One block that keeps failing: 17 blocks in turn, one pass each; block 3 fails at both its turns, the others are accepted.
        turns = [(m, BLOCKS[i % 17]) for i, m in enumerate(range(170, -1, -5))]
        one_block = [r for m, b in turns for r in (good(m + 0.5), (bad if b == BLOCKS[3] else good)(m + 0.4, "older", window_start=b))]
        fires("one block fails at its two turns, 85 minutes apart, among blocks that are accepted", one_block, True)
        first_turn = [r for r in one_block if not ("not accepted" in r["Body"] and r is not next(x for x in one_block if "not accepted" in x["Body"]))]
        fires("the same block after its first turn only", first_turn, False)
        fixed = one_block + [good(0.2, "older", window_start=BLOCKS[3], records=0, requests=0)]   # showback has all of it: nothing had to be sent
        fires("the same block, accepted at last", fixed, False)
        fires("the initContainer's line (no window) for 35 minutes", every(35.5, 0.5, lambda m: line(m, "usage not accepted", window_start="", http_status=0, reason="clickhouse")), True)

        # silent
        fires("no line of the writer", [], False)
        fires("failures for 25 minutes", every(25.5, 0.5, bad), False)
        fires("failures for 60 minutes, then one accepted pass", every(65, 5, bad) + [good(0.5)], False)
        broken = every(55, 0, bad) + [good(27.5)]
        fires("failures with one accepted pass in the middle, less than 30 minutes on each side", broken, False)
        two_ns = every(55, 30, bad, ns="team-a") + every(25, 0, bad, ns="team-b")
        fires("two namespaces, each for 25 minutes, one after the other", two_ns, False)
        both_parts = every(55, 30, bad) + [good(28)] + [bad(m, "older", window_start=BLOCKS[i]) for i, m in enumerate(range(25, -1, -5))]
        fires("first the current part for 25 minutes, then the older part for 25", both_parts, False)
        fires("the accepted part does not end the other's failure", fail35 + every(35, 0, good, part="older"), True)
        fires("another component's line with the same words", every(35.5, 0.5, bad, component="another"), False)
        fires("the lines of catching up that are no result", [line(m, x, "older") for m in range(35, -1, -5) for x in ("older windows compared", "catch-up is off: showback does not let this account read its sums")], False)
        fires("the words in another field", every(35.5, 0.5, lambda m: line(m, "pass ended", note="usage not accepted")), False)
        fires("the line under another telemetry.source", every(35.5, 0.5, bad, source="k8s-events"), False)
        fires("failures that ended 3 hours ago", every(230, 181, bad), False)

        # the clock: failing passes from minute 0 to 60, accepted from 65 on; looked at every minute
        wrong, first = [], None
        for e in range(0, 80):
            rows = [(bad if m <= 60 else good)(e - m + 0.05) for m in range(0, 80, 5) if m <= e] + [line(0.1, "pass start")]
            db.load(rows)
            on = db.count(where) >= thr
            if on and first is None:
                first = e
            if on != (30 <= e < 65):
                wrong.append((e, on))
        da.check(not wrong, f"a disturbance of 60 minutes: silent before minute 30, firing until the accepted pass of minute 65 (first at minute {first}; wrong: {wrong})")

        # a refused record
        fires("one refused record", [line(5, "usage record refused")], True, where_rec)
        fires("the same record at every turn of a day", every(1400, 5, lambda m: line(m, "usage record refused", "older"), step=85), True, where_rec)
        fires("a refused record 25 hours ago", [line(1500, "usage record refused")], False, where_rec)
        fires("no refused record, accepted and failing passes only", fail35 + [good(1)], False, where_rec)
        fires("the words in another line", [line(5, "usage record refused by nobody")], False, where_rec)
        fires("another component", [line(5, "usage record refused", component="another")], False, where_rec)
        fires("a refused record does not count as usage that is not accepted", every(35, 0, lambda m: line(m, "usage record refused")), False)

        # the runbooks' queries
        def ask(name, end):
            m = re.search(r"(SELECT .*? " + end + r") \. ", alerts[name]["runbook"])
            if not m:
                raise SystemExit(f"FAIL {name}: the runbook carries no query")
            return [json.loads(x) for x in da.ch(db.port, m.group(1) + " FORMAT JSONEachRow").strip().split("\n") if x]

        db.load(fail35 + [good(50)] + [bad(m, "older", reason="account refused", http_status=403, window_start=BLOCKS[2]) for m in (90, 4)] + [line(3, "pass start")])
        got = [(r["part"], r["line"], r["reason"], int(r["http_status"]), int(r["lines"])) for r in ask(NOT_ACCEPTED, "LIMIT 50")]
        da.check(got == [("current", "usage not accepted", "no answer or a server error", 503, 8), ("older", "usage not accepted", "account refused", 403, 2), ("current", "usage accepted", "", 0, 1)],
                 f"{NOT_ACCEPTED}: the query lists part, reason, status and the last accepted line: {got}")
        db.load([line(m, "usage record refused", "older") for m in (100, 15)] + [line(5, "usage record refused", window_start="2026-12-21T11:00:00Z", http_status=413, reason="record too large")])
        got = [(r["window_start"], r["http_status"], r["reason"], int(r["lines"])) for r in ask(REFUSED, "LIMIT 100")]
        da.check([(a, int(b), c, d) for a, b, c, d in got] == [("2026-12-21T10:00:00Z", 400, "record not valid", 2), ("2026-12-21T11:00:00Z", 413, "record too large", 1)], f"{REFUSED}: the query lists one row per window and reason: {got}")

        # counter-tests
        def changed(old, new, w=where):
            da.check(w.count(old) >= 1, f"the where holds {old[:70]!r}")
            return w.replace(old, new)
        fires("counter-test: without the 30 minutes a short failure fires", every(25.5, 0.5, bad), True, changed("INTERVAL 1800 SECOND", "INTERVAL 0 SECOND"))
        fires("counter-test: without the accepted lines an ended failure fires", every(65, 5, bad) + [good(0.5)], True, changed("t -> t > accepted_at", "t -> 1"))
        fires("counter-test: without the block as a key the one bad block is hidden", one_block, False, changed(", concat('older ', JSONExtractString(Body, 'window_start'))", ""))
        fires("counter-test: without the common older key failing blocks are silent", [r for i, m in enumerate(range(35, -1, -5)) for r in (good(m + 0.5), bad(m + 0.4, "older", window_start=BLOCKS[i]))], False,
              changed("['older', concat(", "[concat("))
        fires("counter-test: without the part the accepted older lines hide the current failure", fail35 + every(35, 0, good, part="older"), False,
              changed("if(JSONExtractString(Body, 'part') = 'older', ['older', concat('older ', JSONExtractString(Body, 'window_start'))], ['current'])", "['all']"))
        fires("counter-test: without the namespace two short failures fire", two_ns, True, changed("ResourceAttributes['k8s.namespace.name'] AS namespace", "'' AS namespace"))
        fires("counter-test: with a look-back of one hour the one bad block is silent", one_block, False, changed("INTERVAL 10800 SECOND", "INTERVAL 3600 SECOND"))
        fires("counter-test: without the component another program's line fires", every(35.5, 0.5, bad, component="another"), True, changed(" AND JSONExtractString(Body, 'component') = 'krateo-llm-usage-writer'", ""))
        fires("counter-test: with a look-back of 26 hours the record of 25 hours ago fires", [line(1500, "usage record refused")], True, changed("INTERVAL 86400 SECOND", "INTERVAL 93600 SECOND", where_rec))
        fires("counter-test: with another message a refused record is silent", [line(5, "usage record refused")], False, changed("'usage record refused'", "'usage record rejected'", where_rec))
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
