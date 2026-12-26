#!/usr/bin/env python3
"""krateo-store-backup, every failure and the grants, against a real ClickHouse server and a real S3 server (MinIO).

The chart's own scripts, as the CronJob runs them, as a user defined in users.d with the README's ONE grants item.

  1. every failure exits non-zero with a failed line and a reason, and writes nothing a later run could use:
     wrong object-store keys, wrong ClickHouse password, a table that does not exist, a newer chain with objects but no
     metadata.json (a pod killed mid-backup). A failed backup is never the base of the next one
  2. the grants: each element of the README's one GRANT statement is needed, and the statement is enough

Run: python3 charts/krateo-store-backup/tests/backup-failures-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import sys
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb", "sb15"], tables=["otherdb.t1"])
SET = {"name": "audit", "databases": ["appdb"], "tables": ["otherdb.t1"], "schedule": "0 * * * *", "mode": "incremental",
       "fullEvery": "7d", "retentionDays": 30}


def prefix(chain, bid=None):
    return f"pre/audit/{chain}/" + (f"{bid}/" if bid else "")


def meta(chain, bid):
    return json.loads(L.get(prefix(chain, bid) + "metadata.json"))


try:
    L.start()
    for q in ["CREATE DATABASE appdb", "CREATE DATABASE otherdb",
              "CREATE TABLE appdb.events (ts DateTime, k UInt32, v String) ENGINE = MergeTree ORDER BY ts",
              "CREATE TABLE otherdb.t1 (a UInt64) ENGINE = MergeTree ORDER BY a",
              "INSERT INTO otherdb.t1 SELECT number FROM numbers(300)",
              "INSERT INTO appdb.events SELECT now(), number, 'a' FROM numbers(1000)"]:
        L.ch(q)
    docs = L.render(L.sets_values([SET]))
    rc, outs, first = L.run(docs, "audit")
    full_id = first["backup_id"]
    ok(rc == 0 and first["kind"] == "full", "CONTROL a first good run is a full", first)
    # 1. failures: each exits non-zero with a failed line, and leaves nothing a later run could use as a base
    before = sorted(L.keys("pre/audit/"))
    rc, outs, bad = L.run(docs, "audit", key="WRONGKEY", secret="wrong" * 6)
    ok(rc != 0 and bad and bad["result"] == "failed" and bad["reason"] == "store_credentials", "wrong object-store keys: non-zero, a failed line, reason store_credentials", (rc, bad, outs[0][2][-300:]))
    rc, outs, bad = L.run(docs, "audit", ch_pw="wrong")
    ok(rc != 0 and bad and bad["result"] == "failed" and bad["reason"] == "clickhouse_unreachable", "wrong ClickHouse password: non-zero, a failed line, reason clickhouse_unreachable", (rc, bad))
    ok(sorted(L.keys("pre/audit/")) == before, "neither wrote anything to the store")
    docs_bad = L.render(L.sets_values([dict(SET, tables=["otherdb.t1", "otherdb.nosuch"])]))
    rc, outs, bad = L.run(docs_bad, "audit")
    ok(rc != 0 and bad and bad["result"] == "failed" and bad["reason"] == "table_missing" and bad["rows"] == 0, "a table that does not exist: non-zero, failed, table_missing (refused before the backup starts, since 0.1.3)", (rc, bad, outs[1][2][-300:]))
    after = sorted(L.keys("pre/audit/"))
    ok(after == before, "the failed backup left no object behind (its partial files were removed) and wrote no metadata.json", set(after) ^ set(before))
    rc, outs, ok5 = L.run(docs, "audit")
    ok(rc == 0 and ok5["kind"] == "incremental" and meta(full_id, ok5["backup_id"])["base"] == full_id,
       "the run after the failures is an incremental on the last GOOD full: a failed backup is never a base", ok5)
    # A full that died half way (pod killed): objects, no metadata.json. It must not become a base either.
    L.put("pre/audit/99990101T000000Z-deadbeef/99990101T000000Z-deadbeef/.backup", "partial")
    rc, outs, ok6 = L.run(docs, "audit")
    ok(rc == 0 and ok6["kind"] == "incremental" and meta(full_id, ok6["backup_id"])["base"] == full_id,
       "a newer chain with objects but no metadata.json (a pod killed mid-backup) is not a base", ok6)
    L.aws("s3api", "delete-object", "--bucket", lab.BUCKET, "--key", "pre/audit/99990101T000000Z-deadbeef/99990101T000000Z-deadbeef/.backup")
    # First ever run fails: the next is a full of a new chain
    other = dict(SET, name="fresh", tables=["otherdb.t1", "otherdb.nosuch"])
    docs_f = L.render(L.sets_values([other]))
    rc, outs, bad = L.run(docs_f, "fresh")
    ok(rc != 0 and not [k for k in L.keys("pre/fresh/")], "a first run that fails leaves nothing in the store", L.keys("pre/fresh/"))
    ok(bad and bad["reason"] == "table_missing" and any("table otherdb.nosuch doesn't exist" in o[2] for o in outs) and not any("otherdb.t1 doesn't" in o[2] for o in outs),
       "a table that does not exist: reason table_missing, the log names it (and only it)", (bad, [o[2][-300:] for o in outs]))
    # several missing objects are all named, a database too, in one line, before anything is written
    many = dict(other, name="many", databases=["nodb"], tables=["otherdb.t1", "otherdb.nosuch", "otherdb.nosuch2"])
    rc, outs, bad = L.run(L.render(L.sets_values([many])), "many")
    ok(rc != 0 and bad and bad["reason"] == "table_missing" and any(all(x in o[2] for x in ("database nodb doesn't exist", "table otherdb.nosuch doesn't exist", "table otherdb.nosuch2 doesn't exist")) for o in outs)
       and not [k for k in L.keys("pre/many/")], "three missing objects, a database among them: all named, nothing written", (bad, [o[2][-300:] for o in outs]))
    # A refusal of ClickHouse that stays backup_failed: a user who can SEE and read the table but has no BACKUP grant (code 497, ACCESS_DENIED).
    # The existence check passes (system.tables lists the table), BACKUP is refused, and nothing in the store counts as a base.
    for q in ["CREATE DATABASE nogrant", "CREATE TABLE nogrant.t (x UInt64) ENGINE = MergeTree ORDER BY x", "INSERT INTO nogrant.t SELECT number FROM numbers(50)",
              "CREATE USER nobackup IDENTIFIED BY 'nobackup-pw-0123456789'",
              "GRANT SELECT ON nogrant.t, SELECT ON system.backups, READ, WRITE ON S3 TO nobackup"]:
        L.ch(q)
    nb = dict(SET, name="nogrant", databases=[], tables=["nogrant.t"])
    docs_n = L.render(L.sets_values([nb], clickhouse={"host": L.srv, "user": "nobackup", "credentialsSecret": {"name": "chcreds"}}))
    rc, outs, bad = L.run(docs_n, "nogrant", ch_pw="nobackup-pw-0123456789")
    ok(rc != 0 and bad and bad["result"] == "failed" and bad["reason"] == "backup_failed", "a user with SELECT on the table but no BACKUP grant: the table is visible, BACKUP is refused: backup_failed", (rc, bad, [o[2][-300:] for o in outs]))
    ok(any(("Not enough privileges" in o[2] or "ACCESS_DENIED" in o[2] or "Code: 497" in o[2]) and "BACKUP" in o[2] for o in outs), "the log names the missing grant", [o[2][-400:] for o in outs])
    ok(not [k for k in L.keys("pre/nogrant/")], "nothing was left in the store, so nothing can count as a base", L.keys("pre/nogrant/"))
    L.ch("GRANT BACKUP ON nogrant.t TO nobackup")
    rc, outs, good = L.run(docs_n, "nogrant", ch_pw="nobackup-pw-0123456789")
    ok(rc == 0 and good and good["result"] == "success" and good["kind"] == "full", "CONTROL with the grant added the same set backs up, as a full", (rc, good, [o[2][-300:] for o in outs]))
    docs_g = L.render(L.sets_values([dict(other, tables=["otherdb.t1"])]))
    rc, outs, good = L.run(docs_g, "fresh")
    ok(rc == 0 and good["kind"] == "full", "and the next run is a full", good)

    # A definition that carries a credential (a dictionary's PASSWORD) is refused with a reason of its own; only exceptTables gets past it
    L.ch("CREATE DICTIONARY appdb.pw_dict (k UInt64, v UInt64) PRIMARY KEY k SOURCE(CLICKHOUSE(DB 'otherdb' TABLE 't1' USER 'default' PASSWORD 'dictpw-never-stored')) LAYOUT(FLAT()) LIFETIME(0)")
    keys_before = sorted(L.keys("pre/audit/"))
    rc, outs, bad = L.run(docs, "audit")
    ok(rc != 0 and bad and bad["result"] == "failed" and bad["reason"] == "secret_in_definition", "a definition with a credential: non-zero, reason secret_in_definition", (rc, bad))
    ok(any("appdb.pw_dict" in o[2] for o in outs) and not any("dictpw-never-stored" in o[2] for o in outs), "the log names the object and never the credential", [o[2][-300:] for o in outs])
    ok(sorted(L.keys("pre/audit/")) == keys_before, "and nothing was written to the store")
    docs_x = L.render(L.sets_values([dict(SET, exceptTables=["appdb.pw_dict"])]))
    rc, outs, good = L.run(docs_x, "audit")
    ok(rc == 0 and good["result"] == "success", "exceptTables for that object lets the set through", (rc, good))
    PLANTED = ["dictpw-never-stored"]

    scans = []

    def planted_in_bucket(prefix=""):
        """The prefix copied ONCE into a directory of the lab and every file in it searched as bytes for the planted passwords. Returns the files that hold one; fails when it read none
        (an empty copy would look like 'no password found')."""
        d = L.tmp / f"work-scan{len(scans)}"
        scans.append(d)
        L.aws("s3", "cp", "--recursive", "--quiet", f"s3://{L.bucket}/{prefix}", f"/host/{d.name}/")
        lab.sh("docker", "run", "--rm", "-v", f"{L.tmp}:/host", "--entrypoint", "sh", lab.S3CLI, "-c", f"chmod -R a+rX /host/{d.name}")
        files = [f for f in d.rglob("*") if f.is_file()]
        if not files:
            raise RuntimeError(f"the search read no file under {prefix!r}: an empty copy proves nothing")
        print(f"INFO  searched {len(files)} files under {prefix!r} for {len(PLANTED)} planted password(s)", flush=True)
        return [str(f.relative_to(d)) for f in files if any(w.encode() in f.read_bytes() for w in PLANTED)]
    ok(not [k for k in L.keys("pre/audit/") if "pw_dict" in k] and not planted_in_bucket(), "and the backup holds neither the dictionary nor the password: the whole bucket searched for it", planted_in_bucket())
    # MUTATION: without the guard (and without exceptTables) the same set stores the password; the test above would find it
    import copy
    docs_m = copy.deepcopy(L.render(L.sets_values([dict(SET, name="mut")])))
    patched = 0
    for d in docs_m:
        if d.get("kind") == "ConfigMap" and "backup.sh" in d.get("data", {}):
            body = d["data"]["backup.sh"]
            patched += body.count("[ -s \"$W/hidden.txt\" ]")
            d["data"]["backup.sh"] = body.replace("[ -s \"$W/hidden.txt\" ]", "false")
    ok(patched == 1, "MUTATION the guard's condition is found exactly once in the rendered script and switched off", patched)
    rc, outs, mut = L.run(docs_m, "mut")
    found = planted_in_bucket("pre/mut/")
    ok(rc == 0 and mut and mut["result"] == "success" and found, "MUTATION without the guard the run succeeds and the planted password IS in the bucket: the check above is not blind", (rc, mut, found))
    for k in L.keys("pre/mut/"):
        L.aws("s3api", "delete-object", "--bucket", lab.BUCKET, "--key", k)
    L.ch("DROP DICTIONARY appdb.pw_dict")
    # exceptTables with an object that does not exist (a showback without its dictionary, say): what the README says about it is measured here
    docs_n = L.render(L.sets_values([dict(SET, exceptTables=["appdb.no_such_object"])]))
    rc, outs, good = L.run(docs_n, "audit")
    ok(rc == 0 and good and good["result"] == "success", "exceptTables naming an object that does not exist: the backup still succeeds", (rc, good, [o[2][-300:] for o in outs]))

    # showback 0.15.0 and later have no dictionary: its database passes the check with no exceptTables, and a backup of it holds nothing planted
    fx = pathlib.Path(__file__).resolve().parent / "fixtures" / "showback-ddl-0.15.0"
    L.ch("CREATE DATABASE sb15")
    for f in sorted(fx.glob("*.sql")):
        sql = "\n".join(l for l in f.read_text().splitlines() if not l.strip().startswith("--"))
        L.ch(sql.replace("{{database}}", "sb15").replace("{{raw_months}}", "13").replace("{{zero_price_tenants}}", "[]").strip().rstrip(";"))
    docs_s = L.render(L.sets_values([dict(SET, name="sb15", databases=["sb15"], tables=[])]))
    rc, outs, good = L.run(docs_s, "sb15")
    ok(rc == 0 and good and good["result"] == "success", "a database made by showback 0.15.0 (no dictionary) is backed up with no exceptTables: the check does not fire", (rc, good))

    # 2. the grants: each element is needed (measured with the statements themselves), and the statement is enough
    print("INFO  " + lab.grant_statement("<user>", ["appdb"], ["otherdb.t1"]), flush=True)
    sql_backup = lambda bid: f"BACKUP DATABASE appdb TO S3('{L.endpoint}/{lab.BUCKET}/g/{bid}', '{L.root_key}', '{L.root_secret}') SETTINGS id = '{bid}'"
    sql_inc = lambda bid, base: sql_backup(bid) + f", base_backup = S3('{L.endpoint}/{lab.BUCKET}/g/{base}', '{L.root_key}', '{L.root_secret}')"
    L.ch("CREATE USER g_ok IDENTIFIED WITH sha256_password BY 'x'")
    L.ch(lab.grant_statement("g_ok", ["appdb"]))
    ok(L.ch(sql_backup("g1"), "g_ok", "x", check=False).endswith("BACKUP_CREATED"), "the whole statement is enough for a full backup")
    ok(L.ch(sql_inc("g2", "g1"), "g_ok", "x", check=False).endswith("BACKUP_CREATED"), "and for an incremental")
    ok(L.ch("SELECT status FROM system.backups WHERE id = 'g2'", "g_ok", "x", check=False) == "BACKUP_CREATED", "and to read its own status from system.backups")
    parts = {"BACKUP on appdb": "SELECT ON appdb.*, WRITE ON S3, SELECT ON system.backups",
             "WRITE on S3": "BACKUP, SELECT ON appdb.*, SELECT ON system.backups"}
    for i, (what, stmt) in enumerate(parts.items()):
        u = f"g_no{i}"
        L.ch(f"CREATE USER {u} IDENTIFIED WITH sha256_password BY 'x'")
        L.ch(f"GRANT {stmt} TO {u}")
        got = L.ch(sql_backup(f"gn{i}"), u, "x", check=False)
        st = L.ch(f"SELECT status FROM system.backups WHERE id = 'gn{i}'")
        ok(not got.endswith("BACKUP_CREATED") and st != "BACKUP_CREATED", f"without {what} the backup is refused", (got, st))
    L.ch("CREATE USER g_nosys IDENTIFIED WITH sha256_password BY 'x'")
    L.ch("GRANT BACKUP, SELECT ON appdb.*, WRITE ON S3 TO g_nosys")
    ok(L.ch("SELECT status FROM system.backups WHERE id = 'g1'", "g_nosys", "x", check=False).startswith("ERR 497"), "without SELECT on system.backups the run cannot read its status (refused)")
    L.ch("CREATE USER g_noread IDENTIFIED WITH sha256_password BY 'x'")
    L.ch("GRANT BACKUP, SELECT ON appdb.*, WRITE ON S3, SELECT ON system.backups TO g_noread")
    got = L.ch(sql_inc("g3", "g1"), "g_noread", "x", check=False)
    ok(got == "ERR 497", "without READ on S3 an incremental (which reads its base) is refused", got)
    L.ch("CREATE USER g_nosel IDENTIFIED WITH sha256_password BY 'x'")
    L.ch("GRANT BACKUP ON appdb.*, READ, WRITE ON S3, SELECT ON system.backups TO g_nosel")
    ok(L.ch(sql_backup("g4"), "g_nosel", "x", check=False).endswith("BACKUP_CREATED"), "MEASURED: BACKUP itself needs no SELECT on the data")
    ok(L.ch("SELECT count() FROM appdb.events", "g_nosel", "x", check=False) == "ERR 497",
       "but the run's row counts need it: without SELECT the user cannot count a table")
    ok(L.ch("DROP TABLE appdb.names", "g_ok", "x", check=False).startswith("ERR"), "least privilege: the user cannot drop, insert or alter (DROP refused)")
    ok(L.ch("INSERT INTO appdb.events VALUES (now(), 1, 'z')", "g_ok", "x", check=False).startswith("ERR"), "nor insert")
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
