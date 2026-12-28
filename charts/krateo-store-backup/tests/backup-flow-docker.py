#!/usr/bin/env python3
"""krateo-store-backup, the whole flow, against a real ClickHouse server and a real S3 server (MinIO).

The chart's own scripts run as its CronJob runs them (three containers sharing /work, the CronJob's environment, the
pod's read-only root and unprivileged user), as a ClickHouse user that holds only the grants the README states.

  1. a full backup of a set that holds a database (an Atomic one, with a materialized view, a view and a dictionary) and a
     table of another database: the run line, metadata.json, the object layout, the counts
  2. more rows, then an incremental: its base is the FULL; a second incremental's base is still the FULL, not the first one
  3. a table written while a backup runs: exact=false, and what a restore may hold
  4. RESTORE into a scratch database: counts equal metadata.json; the dictionary works; the materialized view does not fire
     on the restored data, and what it points to in the scratch database is measured
  5. RESTORE into an empty target (the original database dropped), from the incremental alone; a second restore on top
     doubles the rows

Failures and the grants are in backup-failures-docker.py.

Run: python3 charts/krateo-store-backup/tests/backup-flow-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"], tables=["otherdb.t1"])
SET = {"name": "audit", "databases": ["appdb"], "tables": ["otherdb.t1"], "schedule": "0 * * * *", "mode": "incremental",
       "fullEvery": "7d", "retentionDays": 30}


def prefix(chain, bid=None):
    return f"pre/audit/{chain}/" + (f"{bid}/" if bid else "")


def url(chain, bid):
    return f"{L.endpoint}/{lab.BUCKET}/{prefix(chain, bid)}".rstrip("/")


def meta(chain, bid):
    return json.loads(L.get(prefix(chain, bid) + "metadata.json"))


def restore_sql(head, chain, bid, settings=""):
    return f"{head} FROM S3('{url(chain, bid)}', '{L.root_key}', '{L.root_secret}')" + (f" SETTINGS {settings}" if settings else "")


try:
    L.start()
    print(f"server {lab.SERVER}, clients {lab.CLIENT} and {lab.S3CLI}, store {lab.MINIO.split('@')[0]}", flush=True)
    for q in ["CREATE DATABASE appdb", "CREATE DATABASE otherdb", "CREATE DATABASE ignored",
              "CREATE TABLE appdb.events (ts DateTime, k UInt32, v String) ENGINE = MergeTree ORDER BY ts",
              "CREATE TABLE appdb.daily (d Date, c UInt64) ENGINE = SummingMergeTree ORDER BY d",
              "CREATE MATERIALIZED VIEW appdb.daily_mv TO appdb.daily AS SELECT toDate(ts) AS d, count() AS c FROM appdb.events GROUP BY d",
              "CREATE VIEW appdb.v AS SELECT k FROM appdb.events",
              "CREATE DICTIONARY appdb.dict (k UInt32, v String DEFAULT 'n3') PRIMARY KEY k SOURCE(NULL()) LAYOUT(FLAT()) LIFETIME(0)",       # no credential in it: one that has one is refused (backup-failures)
              "CREATE TABLE appdb.names (k UInt32, v String) ENGINE = MergeTree ORDER BY k",
              "INSERT INTO appdb.names SELECT number, concat('n', toString(number)) FROM numbers(10)",
              "CREATE TABLE otherdb.t1 (a UInt64) ENGINE = MergeTree ORDER BY a",
              "CREATE TABLE otherdb.xtarget (a UInt64) ENGINE = MergeTree ORDER BY a",
              "CREATE MATERIALIZED VIEW appdb.cross_mv TO otherdb.xtarget AS SELECT toUInt64(k) AS a FROM appdb.events",
              "CREATE TABLE ignored.t (a UInt64) ENGINE = MergeTree ORDER BY a",
              "INSERT INTO ignored.t SELECT number FROM numbers(5)",
              "INSERT INTO otherdb.t1 SELECT number FROM numbers(300)",
              "INSERT INTO appdb.events SELECT now(), number, 'a' FROM numbers(1000)"]:
        L.ch(q)
    ok(L.ch("SELECT engine FROM system.databases WHERE name = 'appdb'") == "Atomic", "CONTROL appdb is an Atomic database")
    docs = L.render(L.sets_values([SET]))
    ok(L.ch("SHOW GRANTS FOR backup_user").count("\n") >= 1, "the backup user holds the README's grants", L.ch("SHOW GRANTS FOR backup_user"))

    # 1. the first run is a full backup
    rc, outs, line = L.run(docs, "audit")
    ok(rc == 0 and line and line["result"] == "success", "run 1 succeeds", outs[-1][2][-500:] + str(outs))
    ok(set(line) == {"event", "set", "result", "reason", "kind", "backup_id", "rows", "bytes", "duration_seconds", "store_retries"}
       and line["kind"] == "full" and line["set"] == "audit" and line["reason"] == "" and line["bytes"] > 0,
       "the run line has exactly the documented fields", line)
    full_id = line["backup_id"]
    ok(f"pre/audit/{full_id}/{full_id}/metadata.json" in L.keys("pre/audit/"), "layout: <prefix>/<set>/<chain>/<backup>/metadata.json, the first chain's id is its full's")
    m1 = meta(full_id, full_id)
    ok(m1["set"] == "audit" and m1["chain"] == full_id and m1["id"] == full_id and m1["kind"] == "full" and m1["base"] is None
       and m1["clickhouse_version"].startswith("26.10") and m1["size_bytes"] == line["bytes"] and m1["start_time"] <= m1["end_time"],
       "metadata.json: set, chain, id, kind, times, ClickHouse version, size", m1)
    ok({t: (v["rows_before"], v["rows_after"], v["exact"]) for t, v in m1["tables"].items()} == {
        "appdb.daily": (1, 1, False), "appdb.events": (1000, 1000, True), "appdb.names": (10, 10, True), "otherdb.t1": (300, 300, True)}
       and m1["tables"]["appdb.daily"]["merges_rows"] is True and m1["tables"]["appdb.daily"]["final_exact"] is True and m1["rows"] == 1311,
       "metadata.json: per-table counts of the MergeTree tables of the set (the view, the dictionary and the unlisted database are not counted)", m1["tables"])
    # The materialized view has not run yet (rows were inserted before it... it was created first, so daily holds counts)
    ok(L.ch("SELECT sum(c) FROM appdb.daily") == "1000", "CONTROL the materialized view fed the target table", L.ch("SELECT sum(c) FROM appdb.daily"))

    # 2. more rows, then an incremental whose base is the full only
    L.ch("INSERT INTO appdb.events SELECT now(), number, 'b' FROM numbers(500)")
    rc, outs, line2 = L.run(docs, "audit")
    ok(rc == 0 and line2["result"] == "success" and line2["kind"] == "incremental", "run 2 is an incremental", line2)
    inc1 = line2["backup_id"]
    m2 = meta(full_id, inc1)
    ok(m2["chain"] == full_id and m2["base"] == full_id and m2["kind"] == "incremental", "the incremental belongs to the full's chain, base = the full", m2)
    L.ch("INSERT INTO appdb.events SELECT now(), number, 'c' FROM numbers(250)")
    rc, outs, line3 = L.run(docs, "audit")
    inc2 = line3["backup_id"]
    m3 = meta(full_id, inc2)
    ok(rc == 0 and line3["kind"] == "incremental" and m3["base"] == full_id and m3["base"] != inc1,
       "the second incremental's base is still the FULL, not the first incremental", m3)
    ok(len({k.split("/")[2] for k in L.keys("pre/audit/")}) == 1, "one chain: a full and its incrementals")
    ok(m3["tables"]["appdb.events"]["rows_after"] == 1750, "the incremental counts the table as it is now", m3["tables"])

    # 3. a table written while the backup runs
    def writer(stage, name, proc):
        if stage != "backup":
            return
        # Written for as long as the stage runs, so that some rows land between its count before and its count after.
        while proc.poll() is None:
            L.ch("INSERT INTO appdb.events SELECT now(), number, 'live' FROM numbers(7)")
    rc, outs, line4 = L.run(docs, "audit", env_extra={"POLL_SECONDS": "9"}, watch=writer)
    inc3 = line4["backup_id"]
    m4 = meta(full_id, inc3)
    ev = m4["tables"]["appdb.events"]
    ok(rc == 0 and ev["exact"] is False and ev["rows_after"] > ev["rows_before"] and m4["tables"]["otherdb.t1"]["exact"] is True,
       "a table written during the backup has exact=false and the two counts differ; an idle table stays exact", m4["tables"])

    # 4. RESTORE into a scratch database
    L.ch("CREATE DATABASE scratch")
    r = L.ch(restore_sql("RESTORE DATABASE appdb AS scratch", full_id, inc3), check=False)
    ok(not r.startswith("ERR"), "RESTORE DATABASE appdb AS scratch FROM the incremental works as one statement", r)
    n = int(L.ch("SELECT count() FROM scratch.events"))
    ok(ev["rows_before"] <= n <= ev["rows_after"], f"the restored count ({n}) is within the bracket [{ev['rows_before']}, {ev['rows_after']}] of the table written during the backup", n)
    ok(L.ch("SELECT count() FROM scratch.names") == "10" and L.ch("SELECT count() FROM otherdb.t1") == "300", "idle tables restore with counts equal to metadata.json")
    ok(L.ch("SELECT dictGet('scratch.dict', 'v', toUInt32(3))", check=False) in ("n3",), "the dictionary restored and answers", L.ch("SELECT dictGet('scratch.dict', 'v', toUInt32(3))", check=False))
    ok(L.ch("SELECT name FROM system.tables WHERE database = 'scratch' AND name IN ('daily_mv', 'v') ORDER BY name") == "daily_mv\nv", "the materialized view and the view restored")
    live_daily = L.ch("SELECT sum(c) FROM appdb.daily")
    # A backup is not one instant (README): the target table is taken at another moment than the events, so while rows are being written the two may differ.
    # Its sum lies in the range of events written during the backup. If the view had fired on the restored events, they would be counted twice.
    def once(total):
        return ev["rows_before"] <= total <= ev["rows_after"]
    daily = int(L.ch("SELECT sum(c) FROM scratch.daily"))
    ok(once(daily), f"the materialized view did not fire on the restored rows: scratch.daily counts {daily} events, within [{ev['rows_before']}, {ev['rows_after']}]", (daily, n))
    L.ch("INSERT INTO scratch.daily SELECT toDate(ts) AS d, count() AS c FROM scratch.events GROUP BY d")  # what the view would have written
    twice = int(L.ch("SELECT sum(c) FROM scratch.daily"))
    ok(twice == daily + n and not once(twice), f"CONTROL the restored events counted a second time ({twice}) are refused", (daily, n, twice))
    # The backup before, taken while nothing was written: here the two are equal, to the row.
    L.ch("CREATE DATABASE quiet")
    r = L.ch(restore_sql("RESTORE DATABASE appdb AS quiet", full_id, inc2), check=False)
    pair = (L.ch("SELECT count() FROM quiet.events", check=False), L.ch("SELECT sum(c) FROM quiet.daily", check=False))
    ok(not r.startswith("ERR") and pair == ("1750", "1750"), "a backup taken while nothing was written restores with the view's target equal to the events", (r, pair))
    L.ch("DROP DATABASE quiet SYNC")
    mv_def = L.ch("SHOW CREATE TABLE scratch.daily_mv FORMAT TSVRaw")
    points_at_scratch = "scratch.daily" in mv_def and "appdb.daily" not in mv_def.split("AS SELECT")[0]
    print(f"INFO  the restored view in the scratch database reads: {mv_def.splitlines()[0][:160]}", flush=True)
    before_live = L.ch("SELECT sum(c) FROM appdb.daily")
    L.ch("INSERT INTO scratch.events SELECT now(), 1, 'x' FROM numbers(40)")
    after_live = L.ch("SELECT sum(c) FROM appdb.daily")
    ok(points_at_scratch == (before_live == after_live),
       "MEASURED: an insert into the scratch events reaches " + ("the scratch daily only" if before_live == after_live else "the LIVE appdb.daily"), (before_live, after_live, mv_def[:300]))
    # A materialized view whose TO table is in ANOTHER database: restored AS scratch, does it still point at the live one?
    cross = L.ch("SHOW CREATE TABLE scratch.cross_mv FORMAT TSVRaw").splitlines()[0]
    live_before = L.ch("SELECT count() FROM otherdb.xtarget")
    L.ch("INSERT INTO scratch.events SELECT now(), 2, 'y' FROM numbers(25)")
    live_after = L.ch("SELECT count() FROM otherdb.xtarget")
    print(f"INFO  a restored view whose TO table is in another database reads: {cross[:140]}", flush=True)
    ok(int(live_after) == int(live_before) + 25, "MEASURED (the hazard the README warns of): a restored view whose TO table is in another database still points at the LIVE table, "
       "so an insert into the scratch events lands there", (live_before, live_after, cross))
    # 5. into an empty target, from the incremental alone; a second restore appends
    ok(int(L.ch("SELECT count() FROM appdb.events")) >= ev["rows_after"], "CONTROL the live table before the drop has at least the recorded rows_after", L.ch("SELECT count() FROM appdb.events"))
    L.ch("DROP DATABASE appdb SYNC")
    L.ch(restore_sql("RESTORE DATABASE appdb", full_id, inc3))
    n2 = int(L.ch("SELECT count() FROM appdb.events"))
    ok(ev["rows_before"] <= n2 <= ev["rows_after"] and L.ch("SELECT count() FROM appdb.names") == "10", "restore into an empty target: one RESTORE gives the full state, within the bracket", n2)
    L.ch(restore_sql("RESTORE TABLE appdb.names", full_id, inc3, "allow_non_empty_tables = 1"))
    ok(L.ch("SELECT count() FROM appdb.names") == "20", "a second restore on top DOUBLES the rows (allow_non_empty_tables appends)", L.ch("SELECT count() FROM appdb.names"))
    L.ch("TRUNCATE TABLE appdb.names")
    L.ch(restore_sql("RESTORE TABLE appdb.names", full_id, inc3, "allow_non_empty_tables = 1"))

finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
