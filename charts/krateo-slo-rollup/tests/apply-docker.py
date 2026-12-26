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
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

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

        def apply(scripts=None):
            r = sh("docker", "run", "--rm", "--network", net, "-v", f"{scripts or tmp}:/scripts:ro", "--entrypoint", "sh", "-e", f"CH_HOST={srv}", "-e", "CH_PORT=9000",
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

        # ---- 0.1.9: in_maintenance. Everything below runs as the shipped user, against objects the 0.1.8 chart made.
        WIN = ("CREATE TABLE IF NOT EXISTS default.krateo_maintenance_windows (`name` String, `uid` String, `start` DateTime64(3, 'UTC'), `end` Nullable(DateTime64(3, 'UTC')), "
               "`settle_seconds` UInt32, `reason` String, `declared_at` DateTime64(3, 'UTC'), `declared_late` Bool, `deleted` Bool, `synced_at` DateTime64(3, 'UTC')) "
               "ENGINE = ReplacingMergeTree(synced_at) ORDER BY uid")
        YD = "toStartOfDay(now('UTC')) - INTERVAL 1 DAY"
        # yesterday 09:00 (10 calls), 10:00 (7 calls, an error) and 12:00 (5 calls); the same three times as histogram points
        SUM_INS = ("INSERT INTO otel_metrics_sum (ServiceName, MetricName, Attributes, TimeUnix, StartTimeUnix, Value, AggregationTemporality, IsMonotonic) "
                   "SELECT 'snowplow', 'traces.span.metrics.calls', map('span.name', 'GET', 'http.route', '/r', 'krateo.sli.error', e), " + YD + " + INTERVAL h HOUR, "
                   + YD + " + INTERVAL h HOUR, v, 1, true FROM VALUES('h UInt8, v Float64, e String', (9, 10, 'false'), (10, 7, 'true'), (12, 5, 'false'))")
        HIST_INS = ("INSERT INTO otel_metrics_histogram (ServiceName, MetricName, Attributes, TimeUnix, StartTimeUnix, Count, Sum, BucketCounts, ExplicitBounds, AggregationTemporality) "
                    "SELECT 'snowplow', 'traces.span.metrics.duration', map('span.name', 'GET', 'http.route', '/r', 'krateo.sli.error', 'false'), " + YD + " + INTERVAL h HOUR, "
                    + YD + " + INTERVAL h HOUR, arraySum(bc), 1, bc, [25, 100], 1 FROM VALUES('h UInt8, bc Array(UInt64)', (9, [1, 2, 3]), (10, [4, 5, 6]), (12, [7, 8, 9]))")
        ROWS = ("SELECT sli_error, in_maintenance, calls, bucket_counts FROM krateo_slo_daily FINAL WHERE day = toDate(now('UTC') - INTERVAL 1 DAY) "
                "AND calls + arraySum(bucket_counts) > 0 ORDER BY ALL FORMAT TSV")
        BY_FLAG = "SELECT in_maintenance, sum(calls), sum(arraySum(bucket_counts)) FROM krateo_slo_daily FINAL GROUP BY in_maintenance ORDER BY in_maintenance FORMAT TSV"

        def refresh():
            """(the refresh finished without error, the view's exception, the errors of the two commands)."""
            w = ch("SYSTEM REFRESH VIEW krateo_slo_daily_mv")
            w2 = ch("SYSTEM WAIT VIEW krateo_slo_daily_mv")
            r = ch("SELECT exception FROM system.view_refreshes WHERE view = 'krateo_slo_daily_mv' FORMAT TSV")
            return (not w.startswith("ERR") and not w2.startswith("ERR") and r == ""), r, w + w2

        def ddl_count():
            ch("SYSTEM FLUSH LOGS")
            return ch("SELECT count() FROM system.query_log WHERE user = 'slo_rollup' AND type = 'QueryFinish' AND query_kind IN ('Create', 'Alter', 'Drop')")

        def view_has(token):
            return ch(f"SELECT position(create_table_query, '{token}') > 0 FROM system.tables WHERE database = 'default' AND name = 'krateo_slo_daily_mv'")

        # A. a 0.1.8 install: its table and its view, with rows in the table, no window table.
        ch("DROP VIEW krateo_slo_daily_mv")
        ch("DROP TABLE krateo_slo_daily")
        r = sh("docker", "exec", "-i", srv, "clickhouse-client", "--user", "admin", "--password", "admin", "--multiquery", input=(CHART / "tests/schema-0.1.8.sql").read_text(), check=False)
        check(r.returncode == 0, "SETUP the 0.1.8 table and view", r.stderr[:300])
        check(ch("SELECT count() FROM system.columns WHERE database = 'default' AND table = 'krateo_slo_daily' AND name = 'in_maintenance'") == "0", "SETUP the 0.1.8 table has no in_maintenance")
        ch("INSERT INTO krateo_slo_daily (day, service, span_name, route, sli_error, bounds, calls, bucket_counts, computed_at) VALUES "
           "(today() - 20, 'snowplow', 'GET', '/r', false, [], 100, [], now() - 3600), (today() - 20, 'snowplow', 'GET', '/r', true, [], 4, [], now() - 3600), "
           "(today() - 20, 'snowplow', 'GET', '/r', false, [25, 100], 0, [5, 6, 7], now() - 3600), (today() - 21, 'krateo-frontend', 'krateo.page.load', '', false, [], 9, [], now() - 3600)")
        before = ch("SELECT sum(calls), sum(arraySum(bucket_counts)), count() FROM krateo_slo_daily FINAL FORMAT TSV")
        check(before == "113\t18\t4", "SETUP four 0.1.8 rows", before)
        rc, o = apply()
        check(rc == 0 and "migrated krateo_slo_daily: added in_maintenance" in o, "0.1.8 -> 0.1.9: one run migrates the table in place and exits 0", (rc, o[-400:]))
        check(ch("SELECT type, default_kind, default_expression FROM system.columns WHERE database = 'default' AND table = 'krateo_slo_daily' AND name = 'in_maintenance' FORMAT TSV") == "Bool",
              "the column is Bool, with the type's default (false)")
        check(ch("SELECT sorting_key FROM system.tables WHERE database = 'default' AND name = 'krateo_slo_daily'") == "day, service, span_name, route, sli_error, bounds, in_maintenance",
              "the sorting key has in_maintenance appended, last")
        after = ch("SELECT sum(calls), sum(arraySum(bucket_counts)), count() FROM krateo_slo_daily FINAL FORMAT TSV")
        check(after == before and ch("SELECT countIf(in_maintenance) FROM krateo_slo_daily") == "0", "no row lost; rows written before the migration read in_maintenance = false", (before, after))
        check("WARN: maintenance window table default.krateo_maintenance_windows does not exist" in o and "replacing krateo_slo_daily_mv: old -> plain" in o
              and view_has("synced_at") == "0" and view_has("in_maintenance") == "1",
              "no window table: a WARN, and the 0.1.8 view is replaced by the plain one (it does not read the window table)", o[-500:])
        ok, res, err = refresh()
        check(ok, "the plain view refreshes with the window table absent", (res, err))
        n1 = ddl_count()
        rc, o = apply()
        check(rc == 0 and "migrated" not in o and "replacing" not in o and "creating" not in o and ddl_count() == n1,
              "running it again is a no-op: nothing reported as changed, no DDL sent (create, alter or drop)", (rc, o[-300:], n1, ddl_count()))
        # B. the window table appears: the next run switches to the maintenance view; the one after is a no-op.
        ch(WIN)
        rc, o = apply()
        check(rc == 0 and "replacing krateo_slo_daily_mv: plain -> maintenance" in o and view_has("synced_at") == "1" and "WARN" not in o,
              "the window table appears: the next run replaces the view by the maintenance one", (rc, o[-300:]))
        n2 = ddl_count()
        rc, o = apply()
        check(rc == 0 and "replacing" not in o and "WARN" not in o and ddl_count() == n2, "again a no-op", (rc, o[-300:]))
        # C. what the view writes: BOTH values of the flag for every key (a zero row for the one with no points), so that no row of an earlier
        # refresh survives a change of the windows. FINAL keeps the newest row of each key, so the day's total is the sum of the rows.
        ch("TRUNCATE TABLE krateo_slo_daily")
        ch(SUM_INS)
        ch(HIST_INS)
        ok, res, err = refresh()
        check(ok, "the maintenance view refreshes over an empty window table", (res, err))
        got = ch(ROWS)
        check(got == "false\tfalse\t0\t[12,15,18]\nfalse\tfalse\t15\t[]\ntrue\tfalse\t7\t[]", "no window: the day's rows are those of the sources, none in maintenance", got)
        check(ch("SELECT count() FROM krateo_slo_daily FINAL WHERE in_maintenance AND calls = 0 AND arraySum(bucket_counts) = 0") == "3",
              "no window: each of the 3 keys also has its in_maintenance row, with zeros (histogram: zeros of the same length)")
        ch(f"INSERT INTO default.krateo_maintenance_windows VALUES ('w', 'u1', {YD} + INTERVAL 10 HOUR, {YD} + INTERVAL 11 HOUR, 0, 'x', now(), 0, 0, now())")
        ok, res, err = refresh()
        check(ok, "the maintenance view refreshes with a window", (res, err))
        got = ch(ROWS)
        check(got == "false\tfalse\t0\t[8,10,12]\nfalse\tfalse\t15\t[]\nfalse\ttrue\t0\t[4,5,6]\ntrue\ttrue\t7\t[]", "window 10:00-11:00: the 10:00 point (exactly its start) is in maintenance, the 09:00 and 12:00 ones are not", got)
        tot = ch(BY_FLAG)
        check(tot == "false\t15\t30\ntrue\t7\t15" and ch("SELECT sum(calls) FROM krateo_slo_daily FINAL") == "22",
              "FINAL over both flags is still the day's total (22 calls): the 7 errors moved from one flag to the other, they were not added (the original 30d-1 stays right)", tot)
        # D. the window deleted: the next refresh puts every point back, the flagged rows are replaced by zero rows.
        ch(f"INSERT INTO default.krateo_maintenance_windows VALUES ('w', 'u1', {YD} + INTERVAL 10 HOUR, {YD} + INTERVAL 11 HOUR, 0, 'x', now(), 0, 1, now() + 1)")
        ok, res, err = refresh()
        tot = ch(BY_FLAG)
        check(ok and tot == "false\t22\t45\ntrue\t0\t0", "the window deleted: nothing is in maintenance any more, the flagged rows were replaced", (tot, res, err))
        # E. an open window; then the window table is dropped under a maintenance view: the next run falls back and the refresh works.
        ch(f"INSERT INTO default.krateo_maintenance_windows VALUES ('w2', 'u2', {YD} + INTERVAL 9 HOUR, NULL, 0, 'x', now(), 0, 0, now() + 2)")
        ok, res, err = refresh()
        tot = ch(BY_FLAG)
        check(ok and tot == "false\t0\t0\ntrue\t22\t45", "an open window from 09:00 (inclusive): every point from then on is in maintenance", (tot, res, err))
        ch("DROP TABLE default.krateo_maintenance_windows")
        rc, o = apply()
        check(rc == 0 and "WARN" in o and "replacing krateo_slo_daily_mv: maintenance -> plain" in o and view_has("synced_at") == "0",
              "the window table dropped: a WARN, the view falls back to the plain one, the Job exits 0", (rc, o[-300:]))
        ok, res, err = refresh()
        tot = ch(BY_FLAG)
        check(ok and tot == "false\t22\t45\ntrue\t0\t0", "the plain view refreshes, and the day is whole again (the old flagged rows were replaced)", (tot, res, err))
        # F. maintenanceTable set to "": the plain view, no WARN, even though the table exists.
        ch(WIN)
        rc, o = apply()
        check(rc == 0 and "plain -> maintenance" in o, "SETUP the window table is back: the maintenance view again", (rc, o[-200:]))
        off = tmp / "off"
        off.mkdir()
        for n, body in next(d for d in yaml.safe_load_all(sh("helm", "template", "t", str(CHART), "--set", "maintenanceTable=").stdout) if d and d["kind"] == "ConfigMap")["data"].items():
            (off / n).write_text(body)
            (off / n).chmod(0o644)
        off.chmod(0o755)
        check(not (off / "view-maintenance.sql").exists(), "maintenanceTable empty: the chart renders no maintenance view")
        rc, o = apply(off)
        check(rc == 0 and "WARN" not in o and "maintenance -> plain" in o and view_has("synced_at") == "0", "maintenanceTable empty: the view is the plain one, with no WARN", (rc, o[-300:]))
    finally:
        sh("docker", "rm", "-f", srv, check=False)
        sh("docker", "network", "rm", net, check=False)
print(f"{fails} failed")
sys.exit(1 if fails else 0)
