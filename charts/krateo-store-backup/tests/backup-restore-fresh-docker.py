#!/usr/bin/env python3
"""krateo-store-backup: "the whole cluster is gone". A platform is installed fresh, creates its own (empty) tables, and the backup of the
old cluster must come back INTO them. Everything runs against real servers: the real seal.sh and verify.sh of charts/krateo-audit-worm,
the chart's own backup runs, MinIO, and a ClickHouse server with an embedded Keeper whose `platdb` database is a Replicated database
(the platform's `default`), with `showback` as its own Atomic database.

  0. the OLD cluster: audit tables (krateo_audit with a row TTL and partitions, seal, WORM with its materialized view, checkpoint) sealed by the
     real seal.sh, showback with a table, a materialized view and a view; both sets backed up (a full, then an incremental)
  1. into existing EMPTY tables: create_table 'must-exist' and 'if-not-exists', plain and Replicated target engines, a TTL that differs
  2. into tables that already hold rows: refused by default; allow_non_empty_tables adds; a second run doubles
  3. THE CHAIN: the recipe of the README ("The whole cluster is gone") on the fresh platform, then the real verify.sh and seal.sh: the restored
     chain verifies, the fresh platform's rows are sealed on its last seal, and without the seal-table step the chain is reported tampered
  4. TTL merges: stopped during the restore (counts equal the backup's), started after (only the table's own TTL removes rows; WORM keeps them)
  5. the first backup afterwards: what the chart does with the old chain, that the old objects stay as they were, and that a restore of it equals the platform
Run: python3 charts/krateo-store-backup/tests/backup-restore-fresh-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import re
import sys
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
ok = lab.Checks()
TABLES = ["platdb.krateo_audit", "platdb.krateo_audit_seal", "platdb.krateo_audit_worm", "platdb.krateo_audit_checkpoint"]
NAMES = [t.split(".")[1] for t in TABLES]
SETS = [{"name": "audit", "tables": TABLES, "schedule": "0 2 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35},
        {"name": "billing", "databases": ["showback"], "schedule": "30 2 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35}]
L = lab.Lab(databases=["showback"], tables=TABLES, replicated=True)
RDB = "ENGINE = Replicated('/clickhouse/databases/{db}', '{{shard}}', '{{replica}}')"
COLS = ("Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, "
        "ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)")
INSERT = ("INSERT INTO {db}.krateo_audit SELECT now64(9) - toIntervalSecond({age}), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', "
          "concat('{tag} ', toString(number)), map('a','1'), map('b','2') FROM numbers({n})")


def audit_ddl(db, ttl_days, replicated=False):
    """krateo_audit as the collector's exporter creates it: partitioned by day, a row TTL, its own ORDER BY."""
    return (f"CREATE TABLE {db}.krateo_audit ({COLS}) ENGINE = {'ReplicatedMergeTree' if replicated else 'MergeTree'} PARTITION BY toDate(Timestamp) "
            f"ORDER BY (ServiceName, SeverityText, toUnixTimestamp(Timestamp), TraceId) TTL toDateTime(Timestamp) + toIntervalDay({ttl_days})")


CHECKPOINT = "CREATE TABLE {db}.krateo_audit_checkpoint (checkpoint_seq UInt64, seal_seq UInt64, seal_hash String, created_at DateTime64(9)) ENGINE = MergeTree ORDER BY checkpoint_seq"
SHOWBACK = [
    "CREATE DATABASE showback",
    "CREATE TABLE showback.usage_records (day Date, tenant String, tokens UInt64) ENGINE = MergeTree ORDER BY (day, tenant)",
    "CREATE MATERIALIZED VIEW showback.usage_by_day ENGINE = SummingMergeTree ORDER BY (day, tenant) AS SELECT day, tenant, sum(tokens) AS tokens FROM showback.usage_records GROUP BY day, tenant",
    "CREATE VIEW showback.usage_view AS SELECT day, tenant, tokens FROM showback.usage_records",
]


class Srv:
    """A ClickHouse server on the lab network with an embedded Keeper and the macros (`self.name`, admin login `self.pw`)."""

    def __init__(self, name=None, existing=False):
        if existing:
            self.name, self.pw = L.srv, L.ch_admin_pw
            return
        self.name, self.pw = f"{L.srv}-p{uuid.uuid4().hex[:4]}", lab.secrets.token_hex(8)
        kc = L.tmp / f"{self.name}.xml"
        kc.write_text(lab.KEEPER_XML)
        kc.chmod(0o644)
        lab.sh("docker", "run", "-d", "--name", self.name, "--network", L.net, "-v", f"{kc}:/etc/clickhouse-server/config.d/keeper.xml:ro",
               "-e", "CLICKHOUSE_USER=admin", "-e", f"CLICKHOUSE_PASSWORD={self.pw}", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", lab.SERVER)
        L.created.append(("container", self.name))
        for _ in range(120):
            if self.q("SELECT 1")[1] == "1":
                break
            lab.time.sleep(1)

    def q(self, sql):
        r = lab.sh("docker", "exec", self.name, "clickhouse-client", "--user", "admin", "--password", self.pw, "-q", sql, check=False)
        return r.returncode, (r.stdout.strip() if r.returncode == 0 else " ".join(r.stderr.split())[:700])

    def ok(self, sql):
        rc, o = self.q(sql)
        if rc:
            raise RuntimeError(f"{self.name}: {sql[:100]}: {o}")
        return o

    def n(self, t):
        return int(self.ok(f"SELECT count() FROM {t}"))


def audit_scripts():
    out = lab.sh("helm", "template", "t", str(ROOT / "charts/krateo-audit-worm"), "--set", "seal.lagSeconds=0", "--show-only", "templates/configmap-scripts.yaml").stdout
    d = L.tmp / "audit-scripts"
    d.mkdir(exist_ok=True)
    d.chmod(0o755)
    for n, b in yaml.safe_load(out)["data"].items():
        (d / n).write_text(b)
        (d / n).chmod(0o644)
    return d


def run_script(srv, name, db="platdb"):
    """The chart's own seal.sh or verify.sh, in the server image, against srv. Returns (exit code, output, the verifier's status line)."""
    r = lab.sh("docker", "run", "--rm", "--network", L.net, "-v", f"{SCRIPTS}:/scripts:ro", "-e", f"CH_HOST={srv.name}", "-e", "CH_PORT=9000", "-e", f"CH_DB={db}",
               "-e", "CH_USER=admin", "-e", f"CH_PASSWORD={srv.pw}", "-e", "LAG_SECONDS=0", "--entrypoint", "sh", lab.CLIENT, f"/scripts/{name}.sh", check=False)
    out = r.stdout + r.stderr

    def a(k):
        m = re.findall(r'"krateo\.audit\.%s":"([^"]*)"' % k, out)
        return m[-1] if m else None
    return r.returncode, out, {"status": a("status"), "checked": a("checked_seals"), "problems": a("problem_seals"), "head": a("head_seal_seq")}


def seal(srv):
    rc, out, _ = run_script(srv, "seal")
    lab.time.sleep(1.1)
    return rc, out


def platform(srv, ttl, replicated=False):
    """A platform as its owners create it: the collector's krateo_audit, then the real seal.sh (WORM, its view, the seal table), the checkpoint table, showback."""
    srv.ok("CREATE DATABASE platdb " + RDB.format(db="platdb"))
    srv.ok(audit_ddl("platdb", ttl, replicated))
    srv.ok(CHECKPOINT.format(db="platdb"))
    for s in SHOWBACK:
        srv.ok(s)
    seal(srv)


def short(x, n=300):
    return " ".join(str(x).split())[:n]


SCRIPTS = None

try:
    L.start()
    SCRIPTS = audit_scripts()
    ro_key, ro_secret, _ = L.make_user("ro", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"])
    old = Srv(existing=True)

    # ---- 0. the old cluster
    platform(old, 365)
    old.ok("SYSTEM STOP TTL MERGES platdb.krateo_audit")
    old.ok("INSERT INTO showback.usage_records SELECT today() - number % 3, concat('t', toString(number % 4)), number FROM numbers(200)")
    old.ok(INSERT.format(db="platdb", age=800 * 86400, tag="ancient", n=5))        # older than any TTL here: only TTL merges can remove them
    for i in range(3):
        old.ok(INSERT.format(db="platdb", age=0, tag=f"old{i}", n=40 + i))
        seal(old)
    old.ok("INSERT INTO platdb.krateo_audit_checkpoint SELECT 1, 4, 'x', now64(9)")
    docs = L.render(L.sets_values(SETS))
    for n in ("audit", "billing"):
        rc, outs, ln = L.run(docs, n)
        ok(rc == 0 and ln and ln["kind"] == "full", f"the old cluster's set {n}: a full backup", (rc, ln))
    old.ok(INSERT.format(db="platdb", age=0, tag="old9", n=30))
    seal(old)
    old.ok("INSERT INTO showback.usage_records SELECT today(), 'late', number FROM numbers(10)")
    for n in ("audit", "billing"):
        rc, outs, ln = L.run(docs, n)
        ok(rc == 0 and ln and ln["kind"] == "incremental", f"the old cluster's set {n}: then an incremental", (rc, ln))
    src = {t: old.n(t) for t in TABLES + ["showback.usage_records"]}
    rc, out, v = run_script(old, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "5", "CONTROL the old cluster's chain verifies (real verify.sh): 5 seals", (rc, v))
    print("INFO  the old cluster:", src, flush=True)

    def newest(n):
        chain = sorted({k.split("/")[2] for k in L.keys(f"pre/{n}/")})[-1]
        return chain, sorted({k.split("/")[3] for k in L.keys(f"pre/{n}/{chain}/") if k.endswith("metadata.json")})[-1]
    U = {n: "%s/%s/pre/%s/%s/%s" % (L.endpoint, lab.BUCKET, n, *newest(n)) for n in ("audit", "billing")}
    S = lambda n: f"S3('{U[n]}', '{ro_key}', '{ro_secret}')"       # the reader key: list and get only

    # ---- the fresh platform: tables made by their owners, empty; a few seals and rows of its own
    F = Srv()
    platform(F, 730)
    for i in range(2):
        F.ok(INSERT.format(db="platdb", age=0, tag=f"new{i}", n=5))
        seal(F)
    F.ok(INSERT.format(db="platdb", age=0, tag="new9", n=7))            # not yet sealed
    F.ok("INSERT INTO showback.usage_records SELECT today(), 'fresh', number FROM numbers(3)")
    fresh = {t: F.n(t) for t in TABLES + ["showback.usage_records"]}
    ok(fresh["platdb.krateo_audit"] == 17 and fresh["platdb.krateo_audit_worm"] == 17 and fresh["platdb.krateo_audit_seal"] == 3, "CONTROL the fresh platform has its own 17 rows (the view mirrored them) and 3 seals", fresh)

    # ---- 1. restore into EXISTING EMPTY tables
    def scratch(db, ttl, replicated, stop_ttl=True):
        F.ok(f"CREATE DATABASE {db} " + RDB.format(db=db))
        F.ok(audit_ddl(db, ttl, replicated))
        if stop_ttl:      # else the five rows older than the TTL are removed by the first merge after they arrive (shown below)
            F.ok(f"SYSTEM STOP TTL MERGES {db}.krateo_audit")
    n = 0
    q1 = {}
    for flavour, repl in (("plain", False), ("replicated", True)):
        for ttl in (730, 365):
            for label, settings in (("must-exist", "create_table='must-exist'"), ("must-exist+different", "create_table='must-exist', allow_different_table_def=1"),
                                    ("if-not-exists", "create_table='if-not-exists'"), ("if-not-exists+different", "create_table='if-not-exists', allow_different_table_def=1")):
                n += 1
                db = f"q{n}"
                scratch(db, ttl, repl)
                rc, o = F.q(f"RESTORE TABLE platdb.krateo_audit AS {db}.krateo_audit FROM {S('audit')} SETTINGS {settings}")
                rows = F.q(f"SELECT count() FROM {db}.krateo_audit")[1]
                q1[(flavour, ttl, label)] = (rc, rows, o)
                print(f"INFO  empty {flavour} target (TTL {ttl} d), {label}: rc={rc} rows={rows} {short(o, 200) if rc else ''}", flush=True)
    want_rows = str(src["platdb.krateo_audit"])
    ok(q1[("plain", 365, "must-exist")][0] == 0 and q1[("plain", 365, "must-exist")][1] == want_rows, "an empty plain table with the SAME definition: must-exist alone restores every row", q1[("plain", 365, "must-exist")])
    ok(q1[("plain", 730, "must-exist")][0] != 0 and "different definition" in q1[("plain", 730, "must-exist")][2], "a target whose TTL differs: must-exist is refused (The table has a different definition)", q1[("plain", 730, "must-exist")])
    ok(q1[("replicated", 365, "must-exist")][0] != 0 and "different definition" in q1[("replicated", 365, "must-exist")][2], "a Replicated target for a plain backup: refused, though the TTL is the same: the engine differs", q1[("replicated", 365, "must-exist")])
    ok(all(q1[(f, t, "must-exist+different")][0] == 0 and q1[(f, t, "must-exist+different")][1] == want_rows for f in ("plain", "replicated") for t in (730, 365)),
       "with allow_different_table_def = 1 every target, plain or Replicated, with either TTL, takes all the rows", {k: v[:2] for k, v in q1.items()})
    ok(all((q1[(f, t, "if-not-exists")][0] == 0) == (q1[(f, t, "must-exist")][0] == 0) for f in ("plain", "replicated") for t in (730, 365)),
       "if-not-exists on a table that exists checks the definition exactly as must-exist does (it only differs when the table is missing)")
    kept = F.ok("SELECT extract(engine_full, 'toIntervalDay\\\\(\\\\d+\\\\)') FROM system.tables WHERE database = 'q1' AND name = 'krateo_audit'")
    ok(kept == "toIntervalDay(730)", "the TARGET's definition is kept (its own 730-day TTL), not the backup's 365", kept)

    scratch("q98", 730, False, stop_ttl=False)
    rc, o = F.q(f"RESTORE TABLE platdb.krateo_audit AS q98.krateo_audit FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1")
    F.q("OPTIMIZE TABLE q98.krateo_audit FINAL")
    ok(rc == 0 and F.n("q98.krateo_audit") == src["platdb.krateo_audit"] - 5, "CONTROL without SYSTEM STOP TTL MERGES the table's own TTL removes the five old rows as soon as a merge runs: the restored count is then 5 short", F.n("q98.krateo_audit"))

    # ---- 2. into tables that already hold rows
    scratch("q99", 730, False)
    F.ok(INSERT.format(db="q99", age=0, tag="newq", n=11))
    base = "RESTORE TABLE platdb.krateo_audit AS q99.krateo_audit FROM " + S("audit") + " SETTINGS create_table='must-exist', allow_different_table_def=1"
    rc, o = F.q(base)
    ok(rc != 0 and "already contains some data" in o and F.n("q99.krateo_audit") == 11, "a table with rows: refused by default, nothing changed", (rc, short(o)))
    rc, o = F.q(base + ", allow_non_empty_tables=1")
    ok(rc == 0 and F.n("q99.krateo_audit") == 11 + src["platdb.krateo_audit"], "allow_non_empty_tables = 1 ADDS the backup's rows to the existing ones, exactly", F.n("q99.krateo_audit"))
    rc, o = F.q(base + ", allow_non_empty_tables=1")
    ok(rc == 0 and F.n("q99.krateo_audit") == 11 + 2 * src["platdb.krateo_audit"], "run a SECOND time by mistake it adds them again: every restored row is doubled (shown, not prevented)", F.n("q99.krateo_audit"))

    # ---- 3 and 4. the recipe (README "The whole cluster is gone")
    t0 = F.ok("SELECT if(count() = 0, now64(9), min(ingested_at)) FROM platdb.krateo_audit_worm")
    guard = f"SELECT count() FROM platdb.krateo_audit_worm WHERE ingested_at < toDateTime64('{t0}', 9)"
    ok(F.ok(guard) == "0", "recipe step 3: the guard (rows of the WORM table older than the fresh platform's first row) is 0 before the restore")
    for t in NAMES:
        F.ok(f"SYSTEM STOP MERGES platdb.{t}")
    F.ok("SYSTEM STOP TTL MERGES platdb.krateo_audit")
    F.ok("TRUNCATE TABLE platdb.krateo_audit_seal")
    rc, o = F.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    ok(rc == 0, "recipe step 5: the four audit tables restored, into the owners' tables, with the reader key", short(o))
    got = {t: F.n(t) for t in TABLES}
    ok(got["platdb.krateo_audit"] == src["platdb.krateo_audit"] + fresh["platdb.krateo_audit"], "krateo_audit: the old rows and the fresh platform's, each once", got)
    ok(got["platdb.krateo_audit_worm"] == src["platdb.krateo_audit_worm"] + fresh["platdb.krateo_audit_worm"],
       "the WORM table: the old rows and the fresh ones, each once: the restore did NOT run the materialized view (no row mirrored twice)", got)
    ok(got["platdb.krateo_audit_seal"] == src["platdb.krateo_audit_seal"] and got["platdb.krateo_audit_checkpoint"] == src["platdb.krateo_audit_checkpoint"], "the seals and the checkpoint are exactly the old cluster's", got)
    ok(int(F.ok(guard)) > 0, "the guard now counts the restored rows: a second run of the recipe would be refused by it", F.ok(guard))
    rc, out, v = run_script(F, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "5" and v["head"] == "5", "THE CHAIN: the real verify.sh on the restored chain: ok, 5 seals, head 5 (the fresh seals are gone, the fresh rows wait)", (rc, v))
    rc, out = seal(F)
    seals = F.ok("SELECT groupArray((seal_seq, row_count)) FROM (SELECT * FROM platdb.krateo_audit_seal ORDER BY seal_seq)")
    ok(rc == 0 and "sealed seq=6 rows=17" in out, "the real seal.sh continues on the restored chain's last seal: seal 6 covers exactly the fresh platform's 17 rows", (rc, out.strip()[-200:], seals))
    rc, out, v = run_script(F, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "6" and v["head"] == "6", "and verify.sh: ok, 6 seals", (rc, v))
    # showback
    rc, o = F.q(f"RESTORE DATABASE showback FROM {S('billing')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    ok(rc == 0 and F.n("showback.usage_records") == src["showback.usage_records"] + fresh["showback.usage_records"], "recipe step 6: the showback database restored into the existing table and views, rows added once", (rc, short(o), F.n("showback.usage_records")))
    a = F.ok("SELECT sum(tokens) FROM showback.usage_records")
    b = F.ok("SELECT sum(tokens) FROM showback.usage_by_day")
    ok(a == b, "and the materialized view's own table agrees with the records (it was restored, not fed again): same total", (a, b))
    # TTL
    before = F.n("platdb.krateo_audit")
    ok(before == src["platdb.krateo_audit"] + 17, "TTL merges were stopped during the restore: the five rows older than the TTL are still in krateo_audit", before)
    for t in NAMES:
        F.ok(f"SYSTEM START MERGES platdb.{t}")
    F.ok("SYSTEM START TTL MERGES platdb.krateo_audit")
    F.ok("OPTIMIZE TABLE platdb.krateo_audit FINAL")
    ok(F.n("platdb.krateo_audit") == before - 5, "after SYSTEM START TTL MERGES the table's own TTL removes exactly the 5 expired rows", F.n("platdb.krateo_audit"))
    ok(F.n("platdb.krateo_audit_worm") == got["platdb.krateo_audit_worm"], "the WORM table (no TTL) keeps them", F.n("platdb.krateo_audit_worm"))
    rc, out, v = run_script(F, "verify")
    ok(rc == 0 and v["status"] == "ok", "and the chain still verifies after the TTL merge", (rc, v))

    # ---- 5. the first backup afterwards
    F.ok(f"CREATE USER {L.user} IDENTIFIED WITH sha256_password BY '{L.user_pw}'")
    F.ok(lab.grant_statement(L.user, ["showback"], TABLES))
    etags = lambda: L.aws("s3api", "list-objects-v2", "--bucket", L.bucket, "--query", "Contents[].[Key,ETag]", "--output", "json").stdout
    before_objs = {k: e for k, e in json.loads(etags())}
    docs2 = L.render(L.sets_values(SETS, clickhouse={"host": F.name, "user": L.user, "credentialsSecret": {"name": "chcreds"}}))
    rc, outs, l1 = L.run(docs2, "audit")
    ok(rc == 0 and l1 and l1["result"] == "success", "recipe step 9: the first backup of the restored platform succeeds", (rc, l1, [o[2][-300:] for o in outs]))
    print("INFO  the first backup after the restore is a", l1["kind"] if l1 else "?", "(the old full is younger than fullEvery, so the chart continues its chain)", flush=True)
    after_objs = {k: e for k, e in json.loads(etags())}
    ok(all(after_objs.get(k) == e for k, e in before_objs.items()), "every object of the old chains is still there, byte for byte (same ETag): nothing of the old backups is touched", [k for k, e in before_objs.items() if after_objs.get(k) != e][:3])
    docs3 = L.render(L.sets_values([dict(SETS[0], fullEvery="1m")], clickhouse={"host": F.name, "user": L.user, "credentialsSecret": {"name": "chcreds"}}))
    rc, outs, l3 = L.run(docs3, "audit")
    chains_after = {k.split("/")[2] for k in L.keys("pre/audit/")}
    ok(rc == 0 and l3 and l3["kind"] == "full" and l3["backup_id"] in chains_after and len(chains_after) == 2, "fullEvery 1m for one run: a FULL in a new chain, next to the old chain", (rc, l3, chains_after))
    ok(all({k: e for k, e in json.loads(etags())}.get(k) == e for k, e in before_objs.items()), "and the old chain's objects are still byte for byte the same", "")
    counts_f = {t: F.n(t) for t in TABLES}
    T = Srv()
    T.ok("CREATE DATABASE platdb " + RDB.format(db="platdb"))
    newest_audit = newest("audit")
    url2 = "%s/%s/pre/audit/%s/%s" % (L.endpoint, lab.BUCKET, *newest_audit)
    rc, o = T.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES) + " FROM S3('%s', '%s', '%s')" % (url2, ro_key, ro_secret))
    got_t = {t: T.n(t) for t in TABLES} if rc == 0 else None
    ok(rc == 0 and got_t == counts_f, "a restore of that backup on a throwaway server holds exactly the platform's rows (old and new, sealed and not)", (rc, short(o), got_t, counts_f))

    # ---- the two mistakes, shown: no TRUNCATE of the fresh seals; the recipe run twice
    F2 = Srv()
    platform(F2, 730)
    for i in range(2):
        F2.ok(INSERT.format(db="platdb", age=0, tag=f"newb{i}", n=5))
        seal(F2)
    F2.ok("SYSTEM STOP MERGES platdb.krateo_audit_seal")
    rc, o = F2.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    rc, out, v = run_script(F2, "verify")
    ok(rc != 0 and v["status"] == "tampered" and ("sequence" in (v["problems"] or "") or "linkage" in (v["problems"] or "")), "WITHOUT removing the fresh platform's seals first, two chains meet and the real verify.sh says tampered", (rc, v))
    rc, o = F.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES[:1] + NAMES[2:3]) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    rc, out, v = run_script(F, "verify")
    ok(rc != 0 and v["status"] == "tampered", "the recipe's restore run a second time on the platform doubles krateo_audit and the WORM rows, and verify.sh says tampered", (rc, v))
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
