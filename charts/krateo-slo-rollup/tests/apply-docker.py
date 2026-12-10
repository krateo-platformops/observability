#!/usr/bin/env python3
"""The rendered apply.sh, as the slo_rollup user, against a real ClickHouse: how much DDL each run sends.

In a DatabaseReplicated database (the operator's `default`) every DDL statement, even CREATE ... IF NOT
EXISTS on an existing object, is queued in the Keeper DDL log, so a CronJob that re-asserts its schema
every 15 minutes grows the log for ever. The run on a complete schema must send none; the first run on
an empty database must still create the table and the view. The count comes from the server's own
system.query_log (query_kind = 'Create'). The grants are read from krateo-observability's values, so
this also shows the user can see its objects in system.tables.

Run: python3 charts/krateo-slo-rollup/tests/apply-docker.py [repo-root]
Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[3]).resolve()
CHART, OBS = ROOT / "charts/krateo-slo-rollup", ROOT / "charts/krateo-observability"
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS_VALUES = yaml.safe_load((OBS / "values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
CLIENT = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
SERVER = "clickhouse/clickhouse-server:" + OBS_VALUES["containerTemplate"]["image"]["tag"]
USER = OBS_VALUES["settings"]["extraUsersConfig"]["users"]["slo_rollup"]
PROFILES = OBS_VALUES["settings"]["extraUsersConfig"]["profiles"]
SOURCES = (CHART / "tests/otel-metrics-tables.sql").read_text()
fails = 0


def sh(*a, check=True, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, **k)


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:600]}", flush=True)


net, srv = "sloap-" + uuid.uuid4().hex[:8], "sloap-srv-" + uuid.uuid4().hex[:8]
with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    tmp.chmod(0o755)
    out = sh("helm", "template", "t", str(CHART)).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    for n, body in next(d for d in docs if d["kind"] == "ConfigMap")["data"].items():
        (tmp / n).write_text(body)
        (tmp / n).chmod(0o644)
    (tmp / "users.yaml").write_text(yaml.safe_dump({
        "profiles": {p: PROFILES[p] for p in {USER["profile"]} if p in PROFILES},
        "users": {"admin": {"password": "admin", "profile": "default", "quota": "default", "access_management": 1},
                  "slo_rollup": {"password": "rollup", "profile": USER["profile"], "grants": USER["grants"]}}}))
    (tmp / "users.yaml").chmod(0o644)
    try:
        sh("docker", "network", "create", net)
        sh("docker", "run", "-d", "--name", srv, "--network", net, "-v", f"{tmp}/users.yaml:/etc/clickhouse-server/users.d/t.yaml:ro", SERVER)

        def ch(q, user="admin", pw="admin"):
            r = sh("docker", "exec", srv, "clickhouse-client", "--user", user, "--password", pw, "-q", q, check=False)
            return r.stdout.strip() if r.returncode == 0 else "ERR " + r.stderr[:200]

        def apply():
            r = sh("docker", "run", "--rm", "--network", net, "-v", f"{tmp}:/scripts:ro", "--entrypoint", "sh", "-e", f"CH_HOST={srv}", "-e", "CH_PORT=9000",
                   "-e", "CH_DB=default", "-e", "CH_USER=slo_rollup", "-e", "CH_PASSWORD=rollup", CLIENT, "/scripts/apply.sh", check=False)
            return r.returncode, r.stdout + r.stderr

        def creates():
            ch("SYSTEM FLUSH LOGS")
            return ch("SELECT count() FROM system.query_log WHERE user = 'slo_rollup' AND type = 'QueryFinish' AND query_kind = 'Create'")

        for _ in range(90):
            if ch("SELECT 1") == "1":
                break
            time.sleep(1)
        print(f"server {SERVER}, client {CLIENT}")
        # CONTROL: with no source tables, nothing is created, so the Job fails without DDL.
        rc, o = apply()
        check(rc != 0 and "does not exist yet" in o and creates() == "0", "CONTROL no source tables: the Job fails, no DDL sent", (rc, o[-300:], creates()))
        for stmt in [s for s in re.split(r";\s*\n", SOURCES) if s.strip()]:
            r = ch(stmt)
            check(not r.startswith("ERR"), "source table created", r)
        rc, o = apply()
        check(rc == 0, "first run creates the table and the view", o[-400:])
        check(ch("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND name LIKE 'krateo_slo_daily%'")
              == "krateo_slo_daily,krateo_slo_daily_mv", "both objects exist")
        check(creates() == "2", "CONTROL the first run sent exactly the 2 CREATEs (table, view): the counter does see DDL", creates())
        for i in range(3):
            rc, o = apply()
            check(rc == 0 and "creating" not in o, f"run {i + 2} on a complete schema succeeds and creates nothing", (rc, o[-300:]))
        check(creates() == "2", "three runs on a complete schema sent no DDL (still 2 CREATEs in the query log)", creates())
        # A view missing from a complete schema is created again, and only it.
        ch("DROP VIEW krateo_slo_daily_mv")
        rc, o = apply()
        check(rc == 0 and "creating krateo_slo_daily_mv" in o and "creating krateo_slo_daily\n" not in o and creates() == "3",
              "CONTROL a dropped view is created again, as one CREATE", (rc, o[-300:], creates()))
    finally:
        sh("docker", "rm", "-f", srv, check=False)
        sh("docker", "network", "rm", net, check=False)
print(f"{fails} failed")
sys.exit(1 if fails else 0)
