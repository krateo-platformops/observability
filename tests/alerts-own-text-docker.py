#!/usr/bin/env python3
"""No rendered log alert opens on a log line that only quotes its own query.

HyperDX writes the whole query of an alert into its own log at each check, ClickHouse writes the query of a failed one into its log, and
alert-provider and an agent repeat an alert's text. The node agent stores those lines in otel_logs like any other, so a where that searches the text
of a line can find itself. For EVERY Alert that krateo-observability (all gates on), krateo-audit-worm, krateo-store-backup and krateo-page-monitor render, whose where reads Body, the where runs as HyperDX runs it, first over three
ordinary lines and then over the same lines and the quoting ones: what was off must stay off. hack/check-alert-own-text.py reads the same from the text.

Control: sre-audit-queue-not-sent with a search in the whole text instead of the program's own message must be found red here.

Run: python3 tests/alerts-own-text-docker.py [repo-root]     Needs docker and helm. Exit 0 = every expectation held.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`

import hyperdx_lines  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

ALL = ["--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.sessionRelay.enabled=true", "--set", "defaultAlerts.gates.gatewayRejectsMetric=true",
       "--set", "defaultAlerts.gates.gatewayWarningsMetric=true", "--set", "defaultAlerts.gates.postgresBackupCheck=true", "--set", "defaultAlerts.gates.certificateAuthorities=true",
       "--set", "defaultAlerts.gates.authnRunningLine=true", "--set", "defaultAlerts.gates.authnCertificateTimeouts=true", "--set", "defaultAlerts.gates.nightlyReview=true", "--set", "defaultAlerts.gates.controlPlaneRollback=true", "--set", "defaultAlerts.gates.usageNotWritten=true"]
# the other charts of this repository that render alerts over container logs, with everything that adds an alert switched on, and how many alerts read Body at least
OTHERS = {
    "charts/krateo-audit-worm": (["-f", "ci/signed-export-values.yaml", "--set", "export.verify.enabled=true", "--set", "export.verify.credentials.existingSecret.name=reader-keys",
                                  "--set", "compare.enabled=true"], 18),
    "charts/krateo-store-backup": (["-f", "ci/default-values.yaml"], 2),
    "charts/krateo-page-monitor": (["-f", "ci/default-values.yaml", "--set", "alerting.enabled=true"], 1),
}
QUEUE = "sre-audit-queue-not-sent"
LINE = "audit queue: records could not be sent before shutdown"


def quotes(name, a, where):
    """(service, line): what the programs that log a query, or talk about an alert, write about this one."""
    text = f"{a.get('description', '')}\n\n{a.get('runbook', '')}"
    return [
        ("krateo-clickstack", hyperdx_lines.received(where)),
        ("krateo-clickstack", hyperdx_lines.received(where, 3)),
        ("krateo-clickstack", json.dumps({"level": 50, "alertId": "x", "error": {"message": "failed", "query": "SELECT count() FROM otel_logs WHERE " + where}, "msg": "Alert query failed"})),
        ("krateo-clickstack-clickhouse-clickhouse", "2026.12.24 10:00:00.123456 [ 77 ] {0f} <Error> executeQuery: Code: 60. DB::Exception: Unknown table. (UNKNOWN_TABLE) "
                                                    "(in query: SELECT count() FROM otel_logs WHERE (" + where + "))"),
        ("krateo-alert-provider", json.dumps({"level": "info", "msg": f"[incident] alert {name}: no comparison verdict ({text})"})),
        ("autopilot", json.dumps({"level": "INFO", "message": f"The alert {name}: {text}"})),
        ("autopilot", f"The alert {name}: {where}"),
    ]


def render_other(root, chart, args):
    args = [str(root / chart / a) if a.startswith("ci/") else a for a in args]
    r = subprocess.run(["helm", "template", "x", str(root / chart), "-n", da.NS, *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"FAIL {chart} does not render: {r.stderr[-800:]}")
    return {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(r.stdout) if d and d.get("kind") == "Alert"}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root, *ALL)
    readers = {n: a for n, a in alerts.items() if re.search(r"\bBody\b", a.get("where") or "")}
    da.check(len(readers) >= 30, f"{len(readers)} of {len(alerts)} rendered alerts read Body")
    da.check(QUEUE in readers, f"{QUEUE} is one of them")
    for chart, (args, least) in OTHERS.items():
        got = {f"{chart.split('/')[1]}: {n}": a for n, a in render_other(root, chart, args).items() if re.search(r"\bBody\b", a.get("where") or "")}
        da.check(len(got) >= least, f"{chart}: {len(got)} of its alerts read Body, at least {least}")
        readers.update(got)
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda m: now - dt.timedelta(minutes=m)
    with da.DB(root) as db:
        plain = [da.log_row(ago(m), {"level": "info", "msg": "listening"}, "svc") for m in (1, 2, 3)]

        def two(name, a, where):
            """(rows counted over the ordinary lines, rows counted with the quoting lines beside them)"""
            db.load(plain)
            before = db.count(where)
            more = [da.log_row(ago(m), line, service) for m in (1, 6, 12) for service, line in quotes(name, a, where)]
            db.load(plain + more)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(plain) + len(more):
                raise SystemExit(f"FAIL {name}: {len(plain) + len(more)} rows were sent and {stored} are stored")
            return before, db.count(where)

        judged = 0
        for name, a in sorted(readers.items()):
            before, after = two(name, a, a["where"])
            if before:   # its condition holds over an ordinary store (it counts every row): the quoting lines cannot show anything
                print(f"     {name}: counts {before} of the ordinary lines, not judged")
                continue
            judged += 1
            # above its threshold such a line would open the alert; below it, the line would keep an alert quiet that should open
            da.check(after == 0, f"{name}: the lines that quote it count {after}, want 0")
        da.check(judged >= 45, f"{judged} alerts were judged")

        where = readers[QUEUE]["where"]
        form = re.search(r"AND (\(JSONExtractString\(Body, 'msg'\) = '" + re.escape(LINE) + r"' OR .*?\)'\)\)) AND Timestamp", where)
        da.check(form is not None, "control: the queue alert's condition on the program's own message is found")
        if form:
            before, after = two(QUEUE, readers[QUEUE], where.replace(form[1], f"position(Body, '{LINE}') > 0"))
            da.check(before == 0 and after > 0, f"control: with a search in the whole text the same lines turn it red ({before}, then {after})")
    print(f"{'FAILED' if da.FAILS else 'OK'}: {da.FAILS} failed check(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
