#!/usr/bin/env python3
"""Backup and restore of tables in a DatabaseReplicated database (the audit tables of the platform's ClickHouse live in one),
and the restore the weekly check does: into an EMPTY STANDALONE server, with a storage key that can only list and read.

What it settles, by measurement (every result is printed as INFO):
  * the chart's own full and incremental runs against a Replicated database, with the one-statement backup grant;
  * which restore of a Replicated table works on a standalone server without Keeper, and which does not (the failures are
    printed with the server's message): the one that works is the command in the README;
  * the same restore on a standalone server that has an embedded Keeper;
  * a restore beside the source on the same server (the path conflict a Replicated table can have);
  * that a store key with list and get only is enough for every RESTORE, and that it cannot write.
Needs docker, helm, PyYAML. Run through ~/krateo/heavy.sh.
"""
import json
import pathlib
import sys
import uuid
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["rdb"], replicated=True)
SET = {"name": "audit", "databases": ["rdb"], "schedule": "0 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 30}
P = "pre/audit/"
DDL = "(ts DateTime, k UInt32, v String) ENGINE = ReplicatedMergeTree ORDER BY ts"


class Target:
    """A throwaway ClickHouse server on the lab network: standalone, or with an embedded Keeper."""

    def __init__(self, mode):
        """mode: "none" (a bare server), "macros" (shard and replica macros, no Keeper), "keeper" (macros and an embedded Keeper)."""
        self.name = f"{L.srv}-t{uuid.uuid4().hex[:4]}"
        self.pw = lab.secrets.token_hex(8)
        extra = []
        if mode != "none":
            kc = L.tmp / f"{self.name}.xml"
            kc.write_text(lab.KEEPER_XML if mode == "keeper" else lab.MACROS_XML)
            kc.chmod(0o644)
            extra = ["-v", f"{kc}:/etc/clickhouse-server/config.d/keeper.xml:ro"]
        lab.sh("docker", "run", "-d", "--name", self.name, "--network", L.net, *extra, "-e", "CLICKHOUSE_USER=admin",
               "-e", f"CLICKHOUSE_PASSWORD={self.pw}", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", lab.SERVER)
        L.created.append(("container", self.name))
        for _ in range(120):
            if self.q("SELECT 1")[1] == "1":
                break
            lab.time.sleep(1)

    def q(self, sql):
        r = lab.sh("docker", "exec", self.name, "clickhouse-client", "--user", "admin", "--password", self.pw, "-q", sql, check=False)
        return r.returncode, (r.stdout.strip() if r.returncode == 0 else r.stderr.strip())

    def drop(self):
        lab.sh("docker", "rm", "-f", "-v", self.name, check=False)
        L.created[:] = [c for c in L.created if c[1] != self.name]


def s3(url, k, s):
    return f"S3('{url}', '{k}', '{s}')"


def short(e):
    e = " ".join(str(e).split())
    return e[:330]


try:
    L.start()
    ro_key, ro_secret, ro_policy = L.make_user("ro", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"])
    print("INFO  read-only store policy:", json.dumps(ro_policy), flush=True)
    L.ch(f"CREATE DATABASE rdb ENGINE = Replicated('/clickhouse/databases/rdb', '{{shard}}', '{{replica}}')")
    L.ch(f"CREATE TABLE rdb.events {DDL}")
    L.ch("INSERT INTO rdb.events SELECT now() - number, number, toString(number) FROM numbers(500)")
    L.ch("CREATE TABLE rdb.names (id UInt32, n String) ENGINE = ReplicatedMergeTree ORDER BY id")
    L.ch("INSERT INTO rdb.names SELECT number, toString(number) FROM numbers(20)")
    print("INFO  source table:", short(L.ch("SELECT engine_full FROM system.tables WHERE database='rdb' AND name='events'")), flush=True)

    docs = L.render(L.sets_values([SET]))
    rc, outs, l1 = L.run(docs, "audit")
    ok(rc == 0 and l1 and l1["result"] == "success" and l1["kind"] == "full", "full backup of a DatabaseReplicated database, with the one-statement backup grant", (rc, l1, [o[2][-400:] for o in outs]))
    if not (l1 and l1["result"] == "success"):
        raise SystemExit(1)
    chain = l1["backup_id"]
    L.ch("INSERT INTO rdb.events SELECT now(), 1000 + number, 'more' FROM numbers(250)")
    L.ch("INSERT INTO rdb.names SELECT 100 + number, 'x' FROM numbers(5)")
    rc, outs, l2 = L.run(docs, "audit")
    ok(rc == 0 and l2 and l2["result"] == "success" and l2["kind"] == "incremental", "incremental backup of it", (rc, l2, [o[2][-400:] for o in outs]))
    if not (l2 and l2["result"] == "success"):
        raise SystemExit(1)
    inc = l2["backup_id"]
    meta = json.loads(L.get(f"{P}{chain}/{inc}/metadata.json"))
    print("INFO  metadata.json of the incremental backup:", json.dumps(meta, indent=1), flush=True)
    want = {t: v["rows_after"] for t, v in meta["tables"].items()}
    ok(want == {"rdb.events": 750, "rdb.names": 25}, "the metadata counts both Replicated tables", want)

    def url(bid):
        return f"{L.endpoint}/{L.bucket}/{P}{chain}/{bid}"

    # the read-only key cannot write (control for 'the restore works with a key that only reads')
    r = L.aws("s3api", "put-object", "--bucket", L.bucket, "--key", "x/ro-check", "--body", "/host/users.yaml", key=ro_key, secret=ro_secret, check=False)
    ok(r.returncode != 0, "CONTROL the list-and-get key cannot write", r.stdout[-200:])

    def counts(t, db):
        rc1, e = t.q(f"SELECT count() FROM {db}.events")
        rc2, n = t.q(f"SELECT count() FROM {db}.names")
        return (e, n) if rc1 == 0 and rc2 == 0 else (e if rc1 else None, n if rc2 else None)

    def attempt(label, mode, steps, db="rdb", bid=None, expect=True):
        """steps: SQL run on a fresh target, with {url} filled in. Returns True when the data is there and equal to the metadata."""
        bid = bid or inc
        t = Target(mode)
        try:
            err = ""
            for st in steps:
                rc, out = t.q(st.format(url=s3(url(bid), ro_key, ro_secret)))
                if rc != 0:
                    err = out
                    break
            got = counts(t, db) if not err else None
            good = (not err) and got == ("750", "25") if bid == inc else (not err) and got is not None
            engine = t.q(f"SELECT engine FROM system.tables WHERE database='{db}' AND name='events'")[1] if not err else ""
            print(f"INFO  {label}: {'WORKS, tables are ' + engine + ', counts ' + str(got) if good else 'FAILS: ' + short(err or got)}", flush=True)
            return good
        finally:
            t.drop()

    R = "RESTORE {what} FROM {{url}}"
    results = {}
    plain = "(ts DateTime, k UInt32, v String) ENGINE = MergeTree ORDER BY ts"
    plain2 = "(id UInt32, n String) ENGINE = MergeTree ORDER BY id"
    pre = ["CREATE DATABASE rdb", f"CREATE TABLE rdb.events {plain}", f"CREATE TABLE rdb.names {plain2}"]

    def restore_tables(settings):
        return [f"RESTORE TABLE rdb.{t} FROM {{url}} SETTINGS {settings}" for t in ("events", "names")]
    results["A bare server: RESTORE DATABASE"] = attempt("A bare standalone server, RESTORE DATABASE rdb", "none", ["RESTORE DATABASE rdb FROM {url}"])
    results["B bare server: RESTORE TABLE into an Atomic database"] = attempt("B bare standalone server, CREATE DATABASE rdb, RESTORE TABLE rdb.events", "none", ["CREATE DATABASE rdb", "RESTORE TABLE rdb.events FROM {url}"])
    results["C bare server: plain tables first, create_table = must-exist"] = attempt(
        "C bare standalone server, plain MergeTree tables created first, RESTORE TABLE ... SETTINGS create_table = 'must-exist'", "none", pre + restore_tables("create_table = 'must-exist'"))
    results["CC bare server: same, allow_different_table_def = 1"] = attempt(
        "CC as C, with allow_different_table_def = 1", "none", pre + restore_tables("create_table = 'must-exist', allow_different_table_def = 1"))
    results["H macros only, no Keeper: RESTORE DATABASE"] = attempt("H standalone with the macros but no Keeper, RESTORE DATABASE rdb", "macros", ["RESTORE DATABASE rdb FROM {url}"])
    results["HH macros only, no Keeper: plain tables first"] = attempt("HH macros but no Keeper, plain tables first, create_table = must-exist, allow_different_table_def = 1", "macros", pre + restore_tables("create_table = 'must-exist', allow_different_table_def = 1"))
    results["D embedded Keeper: RESTORE DATABASE"] = attempt("D standalone with an embedded Keeper, RESTORE DATABASE rdb", "keeper", ["RESTORE DATABASE rdb FROM {url}"])
    results["E embedded Keeper: RESTORE DATABASE rdb AS scratch"] = attempt(
        "E embedded Keeper, RESTORE DATABASE rdb AS scratch (the database is created by the restore)", "keeper", ["RESTORE DATABASE rdb AS scratch FROM {url}"], db="scratch")
    results["I embedded Keeper: RESTORE TABLE into an Atomic database"] = attempt(
        "I embedded Keeper, CREATE DATABASE rdb (Atomic), RESTORE TABLE rdb.events and rdb.names", "keeper", ["CREATE DATABASE rdb"] + [f"RESTORE TABLE rdb.{t} FROM {{url}}" for t in ("events", "names")])
    for k, v in results.items():
        print(f"INFO  RESULT {k}: {'works' if v else 'does not work'}", flush=True)

    # beside the source, on the platform's own server (a person restoring by hand): the path conflict a Replicated table can have
    src_rc = {}
    for label, sql in (("F RESTORE DATABASE rdb AS rdb_copy (same server)", f"RESTORE DATABASE rdb AS rdb_copy FROM {s3(url(inc), L.root_key, L.root_secret)}"),
                       ("G CREATE DATABASE scratch (Atomic) then RESTORE TABLE rdb.events AS scratch.events (same server)", None)):
        if sql is None:
            L.ch("CREATE DATABASE scratch")
            sql = f"RESTORE TABLE rdb.events AS scratch.events FROM {s3(url(inc), L.root_key, L.root_secret)}"
        r = lab.sh("docker", "exec", L.srv, "clickhouse-client", "--user", "admin", "--password", L.ch_admin_pw, "-q", sql, check=False)
        db = "rdb_copy" if label.startswith("F") else "scratch"
        n = L.ch(f"SELECT count() FROM {db}.events", check=False) if r.returncode == 0 else "-"
        src_rc[label] = (r.returncode, n)
        print(f"INFO  {label}: {'WORKS, rows ' + n if r.returncode == 0 else 'FAILS: ' + short(r.stderr)}", flush=True)
        if r.returncode == 0:
            print("INFO  source count after it:", L.ch("SELECT count() FROM rdb.events"), "; its engine:", short(L.ch(f"SELECT engine_full FROM system.tables WHERE database='{db}' AND name='events'")), flush=True)
    ok(L.ch("SELECT count() FROM rdb.events") == "750", "the source table is untouched by a restore beside it", L.ch("SELECT count() FROM rdb.events"))

    working = [k for k, v in results.items() if v]
    standalone = [k for k, v in results.items() if v and k.split()[0] in ("B", "C", "CC", "H", "HH")]
    ok(bool(standalone), "AT LEAST ONE restore of Replicated tables works on a standalone server without Keeper", results)
    ok(bool(working), "AT LEAST ONE restore works on a standalone server (with or without Keeper)", results)
    if standalone:
        best = standalone[0]
        print(f"INFO  the first working standalone command shape is: {best}", flush=True)
        # the same on the FULL backup (the incremental's base) with the same key
        steps = {"B": ["CREATE DATABASE rdb", "RESTORE TABLE rdb.events FROM {url}"],
                 "C": pre[:2] + ["RESTORE TABLE rdb.events FROM {url} SETTINGS create_table = 'must-exist'"],
                 "CC": pre[:2] + ["RESTORE TABLE rdb.events FROM {url} SETTINGS create_table = 'must-exist', allow_different_table_def = 1"],
                 "H": ["RESTORE DATABASE rdb FROM {url}"],
                 "HH": pre[:2] + ["RESTORE TABLE rdb.events FROM {url} SETTINGS create_table = 'must-exist', allow_different_table_def = 1"]}[best.split()[0]]
        t = Target("macros" if best.split()[0] in ("H", "HH") else "none")
        try:
            err = ""
            for st in steps:
                rc, out = t.q(st.format(url=s3(url(chain), ro_key, ro_secret)))
                if rc:
                    err = out
                    break
            n = t.q("SELECT count() FROM rdb.events")[1] if not err else err
            ok(n == "500", "and the FULL backup restores the same way, with its 500 rows", n)
        finally:
            t.drop()
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
