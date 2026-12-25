#!/usr/bin/env python3
"""What metadata.json may be asserted against after a restore, for the engines whose row count a merge changes.

A ReplacingMergeTree with duplicates across parts, an AggregatingMergeTree, a table with an expired row TTL and a plain
MergeTree, all in one set. The test checks the recorded fields, the bound on count() FINAL, that a count that fails does not fail
the backup, the day count; then restores into an empty throwaway server whose merges were stopped BEFORE the restore, and
compares, and shows with a control what happens without the stop.
Needs docker, helm, PyYAML. Run through ~/krateo/heavy.sh.
"""
import json
import pathlib
import sys
import time
import uuid
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "full", "retentionDays": 30, "dayColumns": {"appdb.rep": "ts"}}
P = "pre/audit/"


def newest_meta(line):
    b = line["backup_id"]
    return json.loads(L.get(f"{P}{b}/{b}/metadata.json"))


try:
    L.start()
    ro_key, ro_secret, _ = L.make_user("ro", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"])
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.plain (k UInt32) ENGINE = MergeTree ORDER BY k")
    L.ch("CREATE TABLE appdb.part (ts DateTime, k UInt32) ENGINE = MergeTree PARTITION BY toDate(ts) ORDER BY k")
    L.ch("CREATE TABLE appdb.rep (k UInt32, ts DateTime) ENGINE = ReplacingMergeTree ORDER BY k")
    L.ch("CREATE TABLE appdb.agg (k UInt32, c AggregateFunction(count)) ENGINE = AggregatingMergeTree ORDER BY k")
    L.ch("CREATE TABLE appdb.ttl (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts TTL ts + INTERVAL 1 DAY")
    # nothing may merge or expire on the source while the test reads it: the numbers below are about parts, not timing
    for t in ("rep", "agg", "ttl"):
        L.ch(f"SYSTEM STOP MERGES appdb.{t}")
    L.ch("SYSTEM STOP TTL MERGES appdb.ttl")
    L.ch("INSERT INTO appdb.plain SELECT number FROM numbers(100)")
    for d in range(3):
        L.ch(f"INSERT INTO appdb.part SELECT toStartOfDay(now('UTC')) - INTERVAL {d + 2} DAY + number, number FROM numbers(30)")
    for _ in range(3):
        L.ch("INSERT INTO appdb.rep SELECT number, toStartOfDay(now('UTC')) - INTERVAL 36 HOUR FROM numbers(100)")
    for _ in range(2):
        L.ch("INSERT INTO appdb.agg SELECT number, countState() FROM numbers(40) GROUP BY number")
    L.ch("INSERT INTO appdb.ttl SELECT now() - INTERVAL 10 DAY - number, number FROM numbers(50)")
    print("INFO  source plain counts:", {t: L.ch(f"SELECT count() FROM appdb.{t}") for t in ("plain", "rep", "agg", "ttl", "part")}, flush=True)

    docs = L.render(L.sets_values([SET]))
    rc, outs, l1 = L.run(docs, "audit")
    ok(rc == 0 and l1 and l1["result"] == "success", "full backup of the four tables", (rc, l1, [o[2][-400:] for o in outs]))
    m = newest_meta(l1)
    print("INFO  metadata.json tables:", json.dumps(m["tables"], indent=1), flush=True)
    t = m["tables"]
    ok(t["appdb.plain"]["exact"] is True and t["appdb.plain"]["merges_rows"] is False and t["appdb.plain"]["rows_final_after"] is None, "a plain MergeTree: exact, no FINAL count", t["appdb.plain"])
    ok(t["appdb.rep"]["merges_rows"] is True and t["appdb.rep"]["rows_after"] == 300 and t["appdb.rep"]["rows_final_after"] == 100, "ReplacingMergeTree: 300 rows in parts, 100 with FINAL", t["appdb.rep"])
    ok(t["appdb.rep"]["exact"] is False and t["appdb.rep"]["final_exact"] is True, "and exact is FALSE (the plain count can change with a merge) while final_exact is true", t["appdb.rep"])
    ok(t["appdb.agg"]["merges_rows"] is True and t["appdb.agg"]["rows_after"] == 80 and t["appdb.agg"]["rows_final_after"] == 40 and t["appdb.agg"]["exact"] is False, "AggregatingMergeTree: 80 in parts, 40 with FINAL, exact false", t["appdb.agg"])
    ok(t["appdb.ttl"]["row_ttl"] is True and t["appdb.ttl"]["rows_after"] == 50 and t["appdb.ttl"]["exact"] is False and t["appdb.ttl"]["rows_final_after"] is None, "a table with a row TTL: the expired rows are counted, exact false, no FINAL", t["appdb.ttl"])
    ok(t["appdb.rep"].get("rows_day_before") == 100 and t["appdb.rep"].get("rows_day_after") == 100 and t["appdb.rep"].get("day") and t["appdb.rep"].get("day_comparable") is True, "dayColumns: the day before the last complete UTC day is counted (FINAL), with the day, and is comparable (no row arrived during the backup)", t["appdb.rep"])
    ok("appdb.plain" in m["tables"] and "count_semantics" in m and "exact" in m["count_semantics"], "count_semantics defines every field", list(m.get("count_semantics", {})))

    # the bound on FINAL
    rc, outs, l2 = L.run(docs, "audit", env_extra={"FINAL_MAX_ROWS": "150"})
    m2 = newest_meta(l2)["tables"]
    ok(rc == 0 and m2["appdb.rep"]["rows_final_after"] is None and "skipped" in (m2["appdb.rep"]["note"] or "") and m2["appdb.rep"]["rows_after"] == 300, "above finalCountMaxRows the FINAL count is skipped: null and the reason, the plain counts stay", m2["appdb.rep"])
    ok(m2["appdb.agg"]["rows_final_after"] == 40, "and a table under the bound is still counted", m2["appdb.agg"])
    # a count that cannot run does not fail the backup
    rc, outs, l3 = L.run(docs, "audit", env_extra={"COUNT_MAX_MEMORY": "1000"})
    m3 = newest_meta(l3)["tables"] if l3 and l3.get("result") == "success" else {}
    ok(rc == 0 and l3 and l3["result"] == "success" and m3.get("appdb.rep", {}).get("rows_after") is None and m3["appdb.rep"]["note"], "counts that fail (a 1 KB memory limit) do not fail the backup: null and the reason", (rc, l3, m3.get("appdb.rep")))

    # restore into an empty throwaway server whose merges are stopped BEFORE the restore
    chain = l1["backup_id"]
    url = f"{L.endpoint}/{L.bucket}/{P}{chain}/{chain}"

    ddl = {x: L.ch(f"SHOW CREATE TABLE appdb.{x} FORMAT TSVRaw") for x in ("plain", "rep", "agg", "ttl", "part")}

    def target(mode):
        """mode: "none" (restore straight away), "global" (SYSTEM STOP MERGES with no table, then RESTORE creates the tables),
        "tables" (the tables are created first, merges stopped on each, and RESTORE uses them: create_table = 'must-exist')."""
        name = f"{L.srv}-t{uuid.uuid4().hex[:4]}"
        pw = lab.secrets.token_hex(8)
        lab.sh("docker", "run", "-d", "--name", name, "--network", L.net, "-e", "CLICKHOUSE_USER=admin", "-e", f"CLICKHOUSE_PASSWORD={pw}",
               "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", lab.SERVER)
        L.created.append(("container", name))

        def q(sql):
            r = lab.sh("docker", "exec", name, "clickhouse-client", "--user", "admin", "--password", pw, "-q", sql, check=False)
            return r.stdout.strip() if r.returncode == 0 else "ERR " + r.stderr.strip()[-300:]
        for _ in range(120):
            if q("SELECT 1") == "1":
                break
            time.sleep(1)
        src = f"S3('{url}', '{ro_key}', '{ro_secret}')"
        if mode == "global":
            print("INFO  SYSTEM STOP MERGES ->", q("SYSTEM STOP MERGES"), "; SYSTEM STOP TTL MERGES ->", q("SYSTEM STOP TTL MERGES"), flush=True)
            return name, q, q(f"RESTORE DATABASE appdb FROM {src}")
        if mode == "tables":
            q("CREATE DATABASE appdb")
            for x in ("plain", "rep", "agg", "ttl", "part"):
                r = q(ddl[x])
                if r.startswith("ERR"):
                    return name, q, r
                q(f"SYSTEM STOP MERGES appdb.{x}")
            q("SYSTEM STOP TTL MERGES appdb.ttl")
            for x in ("plain", "rep", "agg", "ttl", "part"):
                r = q(f"RESTORE TABLE appdb.{x} FROM {src} SETTINGS create_table = 'must-exist', allow_different_table_def = 1")
                if r.startswith("ERR"):
                    return name, q, r
            return name, q, ""
        return name, q, q(f"RESTORE DATABASE appdb FROM {src}")

    name, q, r = target("tables")
    try:
        ok(not r.startswith("ERR"), "the tables created first, merges stopped on each, RESTORE ... create_table = 'must-exist' with a list-and-get key", r)
        got = {x: q(f"SELECT count() FROM appdb.{x}") for x in ("plain", "rep", "agg", "ttl", "part")}
        print("INFO  restored plain counts:", got, flush=True)
        ok(got == {"plain": "100", "rep": "300", "agg": "80", "ttl": "50", "part": "90"}, "the restored PLAIN counts equal the recorded rows_after, for every engine, the TTL table included", got)
        parts = q("SELECT partition, sum(rows) FROM system.parts WHERE database = 'appdb' AND table = 'part' AND active GROUP BY partition ORDER BY partition")
        src_parts = L.ch("SELECT partition, sum(rows) FROM system.parts WHERE database = 'appdb' AND table = 'part' AND active GROUP BY partition ORDER BY partition")
        ok(parts == src_parts and parts.count("\n") == 2, "a PARTITION BY toDate(ts) table restored into a bare server: the same three partitions with the same rows", (parts, src_parts))
        fin = {x: q(f"SELECT count() FROM appdb.{x} FINAL") for x in ("rep", "agg")}
        ok(fin == {"rep": "100", "agg": "40"}, "and the FINAL counts equal rows_final_after", fin)
    finally:
        lab.sh("docker", "rm", "-f", "-v", name, check=False)
        L.created[:] = [c for c in L.created if c[1] != name]
    # MEASURED, not asserted: a global SYSTEM STOP MERGES on an empty server does not reach tables the RESTORE creates afterwards
    name, q, r = target("global")
    try:
        print("INFO  after a global SYSTEM STOP MERGES and a RESTORE that creates the tables:", {x: q(f"SELECT count() FROM appdb.{x}") for x in ("plain", "rep", "agg", "ttl", "part")},
              "(recorded rows_after: plain 100, rep 300, agg 80, ttl 50)", flush=True)
    finally:
        lab.sh("docker", "rm", "-f", "-v", name, check=False)
        L.created[:] = [c for c in L.created if c[1] != name]
    name, q, r = target("none")
    try:
        # control: without the stop a merge changes the plain count (forced here, a real one may come any time)
        q("OPTIMIZE TABLE appdb.rep FINAL")
        after = q("SELECT count() FROM appdb.rep")
        ok(after == "100", "CONTROL without stopping merges a merge brings the plain count of the ReplacingMergeTree to 100: the plain count is not comparable", after)
        q("OPTIMIZE TABLE appdb.ttl FINAL")
        print("INFO  TTL table after OPTIMIZE FINAL on a server that does not stop TTL merges:", q("SELECT count() FROM appdb.ttl"), flush=True)
    finally:
        lab.sh("docker", "rm", "-f", "-v", name, check=False)
        L.created[:] = [c for c in L.created if c[1] != name]
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
