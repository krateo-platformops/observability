#!/usr/bin/env python3
"""The limit of krateo_audit (docs/audit-retention.md): the schema Job's line about it, and the alert that reads the line.

A table that exists keeps the expiry it was made with. The schema Job says when that is another one than global.otelRetention.auditDays, in one of four
words, and changes nothing. sre-audit-retention-too-short fires for `too short` and `not as expected`, also about krateo_security_logs.

  1. Render: the step is there with the audit page and gone without it; the alert is there with container logs and gone without them.
  2. The Job's own script, with the rendered users, on the pinned ClickHouse, over made-up empty tables of 365, 730, 732 and 800 days, 24 months, a second rule
     and no expiry: the word, the length of the line, and the table's definition before and after. 732 is the control: no line. A CronJob run that is
     not the first of the day writes no line and says in its last one that something is not as expected.
  3. The alert over the lines that part 2 returned: each word; 48 and 50 hours old; another container, another namespace, OTLP, a text that quotes the
     line; and the line of the table for security logs.

No row is written to krateo_audit or to a table of the sealed copy, and nobody signs in to those.
Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/audit-retention-docker.py [repo-root]     Exit 0 = every check passed, 1 = at least one did not.
"""
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import hyperdx_lines  # noqa: E402

ALERT, STEP = "sre-audit-retention-too-short", "expiry-krateo_audit"
TABLE, SECURITY = "default.krateo_audit", "krateo_security.krateo_security_logs"
JOB = "krateo-observability-clickhouse-schema"
BASE = "toDateTime(Timestamp) + "
DAYS = lambda n: f"{BASE}toIntervalDay({n})"
# what the table is made with -> the word in the line (None: no line)
CASES = (("365 days", DAYS(365), "too short"), ("730 days", DAYS(730), "too short"), ("control: 732 days", DAYS(732), None), ("800 days", DAYS(800), "too long"),
         ("24 months", BASE + "toIntervalMonth(24)", "not as expected"),
         ("732 days and a second, shorter rule", f"{DAYS(732)}, {DAYS(30)} WHERE ServiceName = 'made-up'", "not as expected"), ("no expiry", "", "missing"))
ENDS = {"too short": "see docs/audit-retention.md", "not as expected": "see docs/audit-retention.md", "too long": "that deletes records.", "missing": "No record is deleted by age."}
FIRES = ("too short", "not as expected")

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def load(root, name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), str(root / "tests" / f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def the_line(B, root):
    """Part 1's step and part 2. Returns {word: the line the script wrote}."""
    docs = B.render(root, "--set", "global.clickhouseDefaultUser.closed=false")
    cm = B.schema_cm(docs)
    names = lambda c: [re.sub(r"^\d+-", "", s["name"]) for s in B.steps_of(c)]
    check(names(cm).count(STEP) == 1, "the step is in the schema with the default values")
    check(STEP not in names(B.schema_cm(B.render(root, "--set", "auditPage.enabled=false"))), "without the audit page there is no such step")
    create = next(s["query"] for s in B.steps_of(cm) if s["name"].endswith("-table-krateo_audit"))
    ttl = re.search(r"\n\s*TTL ([^\n]+)", create)
    if not check(ttl is not None and ttl[1].strip() == DAYS(732), f"the chart makes the table with {DAYS(732)} ({ttl and ttl[1]})"):
        return {}
    lines = {}
    srv, files = B.start(next(x for x in docs if x["kind"] == "ClickHouseCluster"))
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            return {}
        made = lambda: srv.s("SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'krateo_audit'")
        srv.load_schema(cm)
        for i, (label, expr, word) in enumerate(CASES):
            if i == 0:     # a table that was there before the chart's first run, as an older release made it
                ok, out = srv.cli(create.replace(ttl[0], f"\n    TTL {expr}"))
            else:
                ok, out = srv.cli(f"ALTER TABLE {TABLE} MODIFY TTL {expr}" if expr else f"ALTER TABLE {TABLE} REMOVE TTL")
            if not check(ok, f"{label}: the made-up table is there {out if not ok else ''}"):
                continue
            before = made()
            rc, log = srv.apply()
            got = [l for l in log.splitlines() if "schema: WARN" in l]
            check(rc == 0 and made() == before != "", f"{label}: the run ends without an error and the table's definition is the same as before (rc {rc})")
            if word is None:
                check(got == [], f"{label}: no line ({got})")
                continue
            begins = f"schema: WARN table {TABLE}: expiry {word}: found: "
            check(len(got) == 1 and got[0].startswith(begins) and got[0].endswith(ENDS[word]) and ", expected: 732 days (" in got[0] and len(got[0]) < 800
                  and "ALTER" not in got[0], f"{label}: one whole line that says {word}, and holds no statement ({got})")
            if got:
                lines[word] = got[0]
            if i == 0:
                for what, seconds, seen in (("the first CronJob run of a day", 86400, True), ("a later one", 0, False)):
                    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob", "SCHEMA_WARN_SECONDS": str(seconds)})
                    last = (log.strip().splitlines() or [""])[-1]
                    check(rc == 0 and ("schema: WARN" in log) == seen and ("not as expected 1 (named once a day)" in last) != seen, f"{what} {'writes the line' if seen else 'only counts it'} ({last})")
        check(srv.s(f"SELECT count() FROM {TABLE}") == "0", "no row was written to the table")
    finally:
        if failures:
            subprocess.run(["docker", "logs", "--tail", "60", srv.name])
        subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
        for p in files[1:]:
            pathlib.Path(p).unlink(missing_ok=True)
        try:
            os.rmdir(files[0])
        except OSError:
            pass
    return lines


def the_alert(root, lines):
    L = load(root, "alert-line-source-docker")
    da = L.da
    check(ALERT not in da.render(root, "--set", "defaultAlerts.containerLogs=false"), "without container logs the alert does not render")
    for off in ("schemaApplier.enabled=false", "clickstack.clickhouse.enabled=false"):
        check(ALERT not in da.render(root, "--set", off), f"with {off} no schema Job writes the line, and the alert does not render")
    a = da.render(root).get(ALERT) or {}
    if not check(a.get("severity") == "Medium" and a.get("thresholdType") == "above" and a.get("threshold") == 1 and a.get("maintenancePolicy") == "Ignore",
                 f"the alert renders with the default values, Medium, from one on, and no maintenance window holds it back ({a.get('severity')})"):
        return
    where = a["where"]
    make = lambda minutes, text, **kw: [L.line(minutes, JOB, text, **{"container": "apply", **kw})]
    with da.DB(root) as db:
        da.ch(db.port, "DROP TABLE otel_logs SYNC")       # rows of more than two days ago must stay
        da.ch(db.port, re.sub(r"\nTTL [^\n]*", "", db.ddl))

        def expect(label, rows, want, w=where):
            db.load(L.ordinary() + rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            got = db.count(w) >= a["threshold"]
            check(got == want and stored == len(L.ordinary()) + len(rows), f"{label}: {'red' if got else 'off'}, want {'red' if want else 'off'}")

        expect("no line", [], False)
        for word in ENDS:
            if check(word in lines, f"part 2 returned a line that says {word}"):
                expect(f"the line {word}", make(60, lines[word]), word in FIRES)
            expect(f"the security table's line {word}", make(60, f"schema: WARN table {SECURITY}: expiry {word}: found: made up"), word in FIRES)
        text = lines.get("too short", "")
        expect("48 hours old", make(48 * 60, text), True)
        expect("50 hours old", make(50 * 60, text), False)
        expect("from another container", make(60, text, container="web"), False)
        other = L.moved(make(60, text), "team-a")
        expect("from the schema Job of another namespace", other, False)
        named = f" AND ResourceAttributes['k8s.namespace.name'] = '{da.NS}'"
        if check(where.count(named) == 1, "the alert names the namespace of the release"):
            expect("control: the same, without the namespace", other, True, where.replace(named, ""))
        expect("sent over OTLP", L.changed(make(60, text), scope="example/library"), False)
        expect("a line about another table", make(60, "schema: WARN table cmp.health_records: expiry found: none"), False)
        for label, quote in (("HyperDX's own log of the query", hyperdx_lines.received(where)), ("a text that holds the line", json.dumps({"msg": "seen: " + text})), ("a line that goes on with it", "note: " + text)):
            expect(label, make(60, quote), False)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    the_alert(root, the_line(load(root, "billing-views-docker"), root))
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
