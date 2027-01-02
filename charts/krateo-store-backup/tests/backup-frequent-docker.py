#!/usr/bin/env python3
"""A set with `mode: frequent` against a real ClickHouse server and a real S3 server (MinIO): the chart's own scripts, run as its CronJobs run them.

  1. without a backup of the base set: the run fails with reason no_base and writes nothing
  2. on a full of the base set, then on an incremental of it: each copy is a small incremental on the NEWEST good one, and ONE restore of it gives every row
  3. another backup on the same server: the run waits, then gives up (other_backup_running) and leaves that backup alone; a copy of this set that no job
     belongs to any more is stopped, and the run goes on
  4. a base taken by another server version: reason base_version
  5. the clean-up: every copy older than retentionDays goes, finished or not; the newest good copy stays even when it is that old; no other path is touched;
     a refused delete fails the job
Run: python3 charts/krateo-store-backup/tests/backup-frequent-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"], tables=["otherdb.t1"])
BASE = {"name": "audit", "databases": ["appdb"], "tables": ["otherdb.t1"], "schedule": "25 * * * *", "mode": "incremental", "fullEvery": "1d", "retentionDays": 35}
SET = {"name": "recent", "mode": "frequent", "schedule": "1-59/5 * * * *", "retentionDays": 2, "frequent": {"baseSet": "audit"}}
P = "pre/recent/"


def text(outs):
    return "\n".join(o[2] for o in outs)


def meta(key):
    return json.loads(L.get(key + "/metadata.json"))


def hanging(bid, path, user, pw):
    """A backup to an address that never answers: it stays in CREATING_BACKUP. Its query id is its backup id, as in a run of the chart."""
    lab.sh("docker", "exec", L.srv, "clickhouse-client", "--user", user, f"--password={pw}", "--query_id", bid, "-q",
           f"BACKUP TABLE otherdb.t1 TO S3('http://10.255.255.1:9000/backups/{path}', 'k', 's') SETTINGS id = '{bid}', async = 1")
    time.sleep(2)
    return L.ch(f"SELECT status FROM system.backups WHERE id = '{bid}'")


def restored(path, db):
    """ONE restore of the copy into an empty database; the counts."""
    L.ch(f"DROP DATABASE IF EXISTS {db} SYNC")
    L.ch(f"CREATE DATABASE {db}")
    L.ch(f"RESTORE TABLE appdb.events AS {db}.events, TABLE otherdb.t1 AS {db}.t1 FROM S3('{L.endpoint}/{lab.BUCKET}/{path}', '{L.root_key}', '{L.root_secret}')")
    return int(L.ch(f"SELECT count() FROM {db}.events")), int(L.ch(f"SELECT count() FROM {db}.t1"))


try:
    L.start()
    for q in ["CREATE DATABASE appdb", "CREATE DATABASE otherdb", "CREATE TABLE appdb.events (ts DateTime, k UInt32, v String) ENGINE = MergeTree ORDER BY ts",
              "CREATE TABLE appdb.latest (k UInt32, v String) ENGINE = ReplacingMergeTree ORDER BY k", "CREATE TABLE otherdb.t1 (k UInt32) ENGINE = MergeTree ORDER BY k",
              "INSERT INTO appdb.events SELECT now(), number, randomPrintableASCII(200) FROM numbers(50000)", "INSERT INTO appdb.latest SELECT number, 'a' FROM numbers(10)",
              "INSERT INTO otherdb.t1 SELECT number FROM numbers(7)"]:
        L.ch(q)
    docs = L.render(L.sets_values([BASE, SET], alerting={"enabled": False}))

    # 1
    rc, outs, ln = L.run(docs, "recent")
    ok(rc != 0 and ln and ln["reason"] == "no_base" and "run it once" in text(outs), "no backup of the base set yet: the run fails with reason no_base and says what to do", (rc, ln, text(outs)[-300:]))
    ok(not L.keys("pre/"), "and nothing is written")

    # 2
    rc, outs, full = L.run(docs, "audit")
    ok(rc == 0 and full["kind"] == "full", "the base set takes its full", (rc, full))
    # Merges stand still and these rows are large, so that the comparison of two copies' sizes below is about the rows: a merge would put them into a new part, which the
    # next copy stores again, and a few hundred equal letters are smaller than the files around them.
    L.ch("SYSTEM STOP MERGES appdb.events")
    L.ch("INSERT INTO appdb.events SELECT now(), number, randomPrintableASCII(2000) FROM numbers(300)")
    rc, outs, c1 = L.run(docs, "recent")
    ok(rc == 0 and c1 and c1["result"] == "success" and c1["base"] == full["backup_id"], "a frequent copy builds on the full", (rc, c1, text(outs)[-400:]))
    day = c1["backup_id"].split("T")[0]
    k1 = f"{P}{day}/{c1['backup_id']}"
    m1 = meta(k1)
    ok(m1["base_set"] == "audit" and m1["base_path"] == f"backups/pre/audit/{full['backup_id']}/{full['backup_id']}", "metadata.json names the backup it builds on", m1.get("base_path"))
    t = m1["tables"]
    ok(t["appdb.events"]["rows_after"] == 50300 and t["otherdb.t1"]["rows_after"] == 7 and t["appdb.events"]["exact"] is True, "the row counts from system.tables are the tables' own", t)
    ok(t["appdb.latest"]["rows_final_after"] is None and "mode frequent" in (t["appdb.latest"]["note"] or ""), "a merging engine has no FINAL count, and the note says so", t["appdb.latest"])
    listed = [k for k in L.keys(k1 + "/") if not k.endswith(("metadata.json", "/.lock"))]
    ok(0 < c1["stored_bytes"] < full["bytes"] / 5, "the copy put little into the store", (c1["stored_bytes"], full["bytes"]))
    ok(c1["bytes"] > full["bytes"], "while its size_bytes is what a restore writes: more than the full's", (c1["bytes"], full["bytes"]))
    ok(abs(c1["stored_files"] - len(listed)) <= 2, "stored_files is the number of objects (ClickHouse's own .backup beside it)", (c1["stored_files"], len(listed)))
    ok(restored(k1, "r1") == (50300, 7), "ONE restore of the copy gives every row")
    L.ch("INSERT INTO appdb.events SELECT now(), number, 'y' FROM numbers(40)")
    rc, outs, inc = L.run(docs, "audit")
    ok(rc == 0 and inc["kind"] == "incremental", "the base set takes an incremental", (rc, inc))
    ok(all(k.startswith(k1) for k in L.keys(P)), "and touches nothing of the frequent set")
    L.ch("INSERT INTO appdb.events SELECT now(), number, 'z' FROM numbers(5)")
    rc, outs, c2 = L.run(docs, "recent")
    ok(rc == 0 and c2["base"] == inc["backup_id"], "the next frequent copy builds on that incremental", (rc, c2))
    k2 = f"{P}{day}/{c2['backup_id']}"
    ok(restored(k2, "r2") == (50345, 7), "a restore through three backups (copy, incremental, full) gives every row")
    ok(c2["stored_bytes"] < c1["stored_bytes"], "and it is smaller than the copy before the base moved on", (c2["stored_bytes"], c1["stored_bytes"]))
    L.ch("SYSTEM START MERGES appdb.events")

    # 3
    st = hanging("somebody-elses", "pre/audit/x/hanging", "admin", L.ch_admin_pw)
    ok(st == "CREATING_BACKUP", "CONTROL another backup is running", st)
    before = len(L.keys(P))
    rc, outs, ln = L.run(docs, "recent", stage_env={"backup": {"WAIT_SECONDS": "6"}})
    ok(rc != 0 and ln and ln["reason"] == "other_backup_running" and "somebody-elses" in text(outs), "beside another backup the run waits, gives up and names it", (rc, ln))
    ok(L.ch("SELECT status FROM system.backups WHERE id = 'somebody-elses'") == "CREATING_BACKUP" and len(L.keys(P)) == before, "that backup goes on, and nothing is written")
    L.ch("KILL QUERY WHERE query_id = 'somebody-elses' ASYNC", check=False)
    for _ in range(40):
        if L.ch("SELECT status FROM system.backups WHERE id = 'somebody-elses'") != "CREATING_BACKUP":
            break
        time.sleep(3)
    # started by the backup user, as a run of the chart does it
    st = hanging("left-behind", "pre/recent/20260101/gone", L.user, L.user_pw)
    ok(st == "CREATING_BACKUP", "CONTROL a copy of this set is running without a job", st)
    rc, outs, ln = L.run(docs, "recent")
    ok(rc == 0 and ln and ln["result"] == "success" and "stopping left-behind" in text(outs), "a copy of this set that no job belongs to any more is stopped, and the run goes on", (rc, ln, text(outs)[-500:]))
    newest = ln["backup_id"] if ln else ""

    # 4
    mk = f"pre/audit/{full['backup_id']}/{inc['backup_id']}/metadata.json"
    keep = L.get(mk)
    L.put(mk, json.dumps({**json.loads(keep), "clickhouse_version": "25.1.1.1"}))
    rc, outs, ln = L.run(docs, "recent")
    ok(rc != 0 and ln and ln["reason"] == "base_version", "a base taken by another server version: reason base_version", (rc, ln))
    L.put(mk, keep)

    # 5
    others = sorted(L.keys("pre/audit/"))
    L.put("pre/recent/20200101/20200101T000000Z-aaaaaaaa/metadata.json", "{}")
    L.put("pre/recent/20200101/20200101T000000Z-aaaaaaaa/data/x", "x")
    L.put("pre/recent/20200101/20200101T000500Z-bbbbbbbb/data/x", "x")
    L.put("pre/recent/notes/readme.txt", "x")
    now = sorted(k for k in L.keys(P) if "/20200101/" not in k)
    rc, outs, ln = L.run(docs, "recent", job="cleanup")
    ok(rc == 0 and ln and ln["event"] == "krateo.backup.cleanup" and ln["result"] == "success" and ln["deleted"] == 2, "the clean-up removes the two old copies, the finished and the unfinished one", (rc, ln, text(outs)[-400:]))
    ok(sorted(L.keys(P)) == now and sorted(L.keys("pre/audit/")) == others, "and nothing else, in this set's path or another's")
    for k in [k for k in L.keys(P) if k.endswith("metadata.json")]:
        L.aws("s3", "rm", f"s3://{lab.BUCKET}/{k}")
    L.put("pre/recent/20200101/20200101T000000Z-aaaaaaaa/metadata.json", "{}")
    L.put("pre/recent/20200102/20200102T000000Z-cccccccc/metadata.json", "{}")
    rc, outs, ln = L.run(docs, "recent", job="cleanup")
    left = [k for k in L.keys(P) if "/2020" in k]
    ok(rc == 0 and left == ["pre/recent/20200102/20200102T000000Z-cccccccc/metadata.json"], "the newest good copy stays although it is years old, the one before it goes", (ln, left))
    L.put("pre/recent/20200101/20200101T000000Z-aaaaaaaa/metadata.json", "{}")
    key, secret, _ = L.make_user("nodelete", ["s3:ListBucket", "s3:GetObject", "s3:PutObject"])
    rc, outs, ln = L.run(docs, "recent", job="cleanup", key=key, secret=secret)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "delete_refused" and ln["refused"] == 1, "a refused delete fails the clean-up with reason delete_refused", (rc, ln))
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
