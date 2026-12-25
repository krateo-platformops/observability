#!/usr/bin/env python3
"""sre-postgres-backup-bad and sre-postgres-backup-check-silent: the rendered Alerts, and their where run in ClickHouse.

The krateo-postgres-backup-check chart logs one line per CloudNativePG database an hour (event krateo.postgres.backup.check, a
result) and one run line (event krateo.postgres.backup.run, result success | kinds_not_served | unknown).

1. Render. Both ship OFF (defaultAlerts.gates.postgresBackupCheck): without the check the silent one would fire for ever. Switched
   on: bad is High, above 1, every 1h; silent is Medium, below 1, every 15m, a count of rows behind a 3 h look-back gate.
2. Run. A throwaway ClickHouse, otel_logs from a production cluster's own DDL, one row per case.
   bad must count      a check line of every bad result (stale, never, last_failed, archiving_failed, not_configured, unknown) and a run
                       line with result unknown
   bad must NOT count  ok, young, excluded; a run line success or kinds_not_served; the same line from another service; the same words as text
   silent              quiet (rows count) with a success or kinds_not_served run line in the last 3 h; fires (no rows) with only an
                       unknown run line, only check lines, a success line from another service, or with the clock moved 4 h on.

Run: python3 tests/postgres-backup-alerts-docker.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
CHART = "charts/krateo-observability"
NS = "krateo-system"
SVC = "krateo-postgres-backup-check"
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def line(result, event="krateo.postgres.backup.check", **kw):
    return json.dumps({"event": event, "namespace": "team-a", "cluster": "db", "source": "plugin", "result": result, **kw})


def run(result):
    return json.dumps({"event": "krateo.postgres.backup.run", "result": result, "checked": 3, "bad": 0, "excluded": 0, "young": 0})


# (case id, ServiceName, Body, must count for the bad alert)
CASES = [
    ("bad-stale", SVC, line("stale", limit_hours=26, age_hours=30.1), True),
    ("bad-never", SVC, line("never"), True),
    ("bad-last-failed", SVC, line("last_failed"), True),
    ("bad-archiving", SVC, line("archiving_failed"), True),
    ("bad-not-configured", SVC, line("not_configured", source="none"), True),
    ("bad-unknown", SVC, line("unknown", detail="object_store_not_found"), True),
    ("run-unknown", SVC, run("unknown"), True),
    ("ok", SVC, line("ok"), False),
    ("young", SVC, line("young"), False),
    ("excluded", SVC, line("excluded", reason="throwaway"), False),
    ("run-success", SVC, run("success"), False),
    ("run-kinds-not-served", SVC, run("kinds_not_served"), False),
    ("other-service", "payments-api", line("stale"), False),
    ("same-words-in-text", "payments-api", "krateo.postgres.backup.check result stale", False),
]


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    base = ["helm", "template", "x", str(chart), "-n", NS]
    off = subprocess.run(base, check=True, capture_output=True, text=True).stdout
    check(not any(d and d.get("kind") == "Alert" and d["metadata"]["name"].startswith("sre-postgres-backup") for d in yaml.safe_load_all(off)),
          "neither alert renders with the default values (the gate is off)")
    on = subprocess.run(base + ["--set", "defaultAlerts.gates.postgresBackupCheck=true"], check=True, capture_output=True, text=True).stdout
    specs = {}
    for name, sev, ttype, interval in (("sre-postgres-backup-bad", "High", "above", "1h"), ("sre-postgres-backup-check-silent", "Medium", "below", "15m")):
        docs = [d for d in yaml.safe_load_all(on) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == name]
        check(len(docs) == 1, f"{name} renders once with the gate on ({len(docs)})")
        if not docs:
            continue
        spec = docs[0]["spec"]
        for k, want in (("severity", sev), ("threshold", 1), ("thresholdType", ttype), ("interval", interval)):
            check(spec.get(k) == want, f"{name}: spec.{k} = {spec.get(k)!r}, want {want!r}")
        check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation")), f"{name}: a plain count of log rows (an alert on a metric opens no incident)")
        if name.endswith("silent"):
            check(f"ResourceAttributes['k8s.namespace.name'] = '{NS}'" in spec["where"], f"{name}: counts only the release's namespace ({NS}) by default")
        check(len(spec.get("description", "")) + len(spec.get("runbook", "")) <= 4000, f"{name}: description and runbook fit what HyperDX sends")
        check("{{" not in spec.get("runbook", "") + spec.get("description", ""), f"{name}: no Handlebars opening in the text")
        specs[name] = spec
    return specs if len(specs) == 2 else None


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def insert(port, rows):
    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))


def row(ts, service, body, case, ns=NS):
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service, "Body": body, "SeverityText": "",
            "ResourceAttributes": {"k8s.namespace.name": ns, "service.name": service, "telemetry.source": ""}, "LogAttributes": {"case": case}}


def count(port, where):
    return int(ch(port, f"SELECT count() FROM otel_logs WHERE ({where})").strip())


def replay(root, specs):
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    port = free_port()
    name = f"postgres-backup-alerts-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE],
                   check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if ch(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            check(False, "ClickHouse never answered")
            return
        ch(port, ddl)
        ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30)
        insert(port, [row(ts + dt.timedelta(seconds=i), svc, body, cid) for i, (cid, svc, body, _) in enumerate(CASES)])
        bad = specs["sre-postgres-backup-bad"]["where"]
        got = {k: int(n) for k, n in (l.split("\t") for l in ch(port, f"SELECT LogAttributes['case'], count() FROM otel_logs WHERE ({bad}) GROUP BY 1 FORMAT TSV").split("\n") if l)}
        for cid, _, _, must in CASES:
            check((got.get(cid, 0) > 0) == must, f"bad: {cid} {'counts' if got.get(cid) else 'does not count'}, {'must count' if must else 'must NOT count'}")
        # the runbook's query runs, and its numbers are numbers (JSONExtractString gives '' for them)
        rb = specs["sre-postgres-backup-bad"].get("runbook", "")
        m = re.search(r"SELECT .*? ORDER BY Timestamp DESC", rb)
        check(m is not None, "bad: the runbook holds a query")
        if m:
            out = ch(port, m.group(0).replace("INTERVAL 2 HOUR", "INTERVAL 1 DAY") + " FORMAT TSV")
            rows = [l.split("\t") for l in out.split("\n") if l]
            check(len(rows) == 6, f"bad: the runbook query returns the six bad check lines: {len(rows)}")
            stale = [r for r in rows if r[3] == "stale"]
            check(bool(stale) and stale[0][6] == "26" and stale[0][5] == "30.1", f"bad: the runbook query shows age_hours and limit_hours as numbers: {stale}")
            check(all(len(r) == 9 for r in rows), "bad: the runbook query names the pod's namespace as its last column")
        silent = specs["sre-postgres-backup-check-silent"]["where"]
        total = len(CASES)
        # the cases hold a run line with success and one with kinds_not_served, 30 minutes old: the gate is true, every row counts
        n = count(port, silent)
        check(n == total, f"silent: with a success run line 30 minutes old every row counts (quiet): {n}, want {total}")
        n = count(port, silent.replace("now()", "now() + INTERVAL 4 HOUR"))
        check(n == 0, f"silent: with the clock 4 hours on no row counts (fires): {n}")
        ch(port, "TRUNCATE TABLE otel_logs")
        only_bad = [("run-unknown", SVC, run("unknown")), ("check-only", SVC, line("ok")), ("other-service-success", "payments-api", run("success"))]
        insert(port, [row(ts + dt.timedelta(seconds=i), s, b, c) for i, (c, s, b) in enumerate(only_bad)])
        n = count(port, silent)
        check(n == 0, f"silent: only an unknown run line, a check line and a success line of another service: no row counts (fires): {n}")
        ch(port, "TRUNCATE TABLE otel_logs")
        # a copy of a customer platform's pod writes the same service name from ANOTHER namespace: it must not keep our alert green
        insert(port, [row(ts, SVC, run("success"), "customer-success", ns="tenant-x-krateo-system-x-vc"), row(ts, SVC, run("kinds_not_served"), "customer-kns", ns="tenant-y")])
        n = count(port, silent)
        check(n == 0, f"silent: run lines of another namespace only (a customer platform's copy): no row counts (fires): {n}")
        insert(port, [row(ts, SVC, run("success"), "ours")])
        n = count(port, silent)
        check(n == 3, f"silent: our own namespace's success line makes every row count again (quiet): {n}, want 3")
        # the bad alert has no such limit: a customer's database is meant to reach us
        n = count(port, bad)
        check(n == 0, f"bad: the success lines count none: {n}")
        insert(port, [row(ts, SVC, line("stale"), "customer-stale", ns="tenant-x-krateo-system-x-vc")])
        n = count(port, bad)
        check(n == 1, f"bad: a stale line from a customer platform's copy counts: {n}")
        ch(port, "TRUNCATE TABLE otel_logs")
        insert(port, [row(ts, SVC, run("kinds_not_served"), "kns")])
        n = count(port, silent)
        check(n == 1, f"silent: a platform with no databases answers kinds_not_served and stays quiet: {n}")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    specs = render(root)
    if specs:
        replay(root, specs)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
