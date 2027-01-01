#!/usr/bin/env python3
"""krateo-store-backup: "the whole cluster is gone". A platform is installed fresh, creates its own (empty) tables, and the backup of the
old cluster must come back INTO them. Everything runs against real servers: the real seal.sh and verify.sh of charts/krateo-audit-worm,
the chart's own backup runs, MinIO, and a ClickHouse server with an embedded Keeper whose `platdb` database is a Replicated database
(the platform's `default`), with `showback` as its own Atomic database.

  0. the OLD cluster: audit tables (krateo_audit with a row TTL and partitions, seal, WORM with its materialized view, checkpoint) sealed by the
     real seal.sh, showback made by ITS REAL PROGRAM (image ghcr.io/krateo-platformops/showback, MIGRATE=true, no controllers: refreshable views, materialized views, a price dictionary
     with a password in its definition); both sets backed up (a full, then an incremental)
  1. into existing EMPTY tables: create_table 'must-exist' and 'if-not-exists', plain and Replicated target engines, a TTL that differs
  2. into tables that already hold rows: refused by default; allow_non_empty_tables adds; a second run doubles
  3. THE CHAIN: the recipe of the README ("The whole cluster is gone") on the fresh platform, then the real verify.sh and seal.sh: the restored
     chain verifies, the fresh platform's rows are sealed on its last seal, and without the seal-table step the chain is reported tampered
  4. TTL merges: stopped during the restore (counts equal the backup's), started after (only the table's own TTL removes rows; WORM keeps them)
  5. the first backup afterwards: what the chart does with the old chain, that the old objects stay as they were, and that a restore of it equals the platform
  6. SHOWBACK (README step 6): the database is dropped and restored whole, after a freshness check that refuses a database holding rows;
     the views do not fire on the restore, the refreshable views are scheduled, the backup's prices win, the dictionary is not in the
     backup (its definition holds a password), grants survive, showback's own start-up DDL then changes nothing
ENTRY POINT for a "cluster deleted" test: restore_showback(srv, url) below is README step 6 as one function; showback_create(srv, version) (the real showback image creates the schema) and
showback_seed(srv, ...) build the real database; platform(srv, ttl) builds the audit side. A server is `Srv()`, the stores' URLs come from `S(set)`.
Run: python3 charts/krateo-store-backup/tests/backup-restore-fresh-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import os
import pathlib
import re
import sys
import uuid

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
ok = lab.Checks()
TABLES = ["platdb.krateo_audit", "platdb.krateo_audit_seal", "platdb.krateo_audit_worm", "platdb.krateo_audit_checkpoint"]
NAMES = [t.split(".")[1] for t in TABLES]
SETS = [{"name": "audit", "tables": TABLES, "schedule": "0 2 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35},
        {"name": "billing", "databases": ["showback"], "schedule": "30 2 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35,
         "exceptTables": ["showback.price_dict"]}]
L = lab.Lab(databases=["showback", "chk"], tables=TABLES, replicated=True)   # chk: the table of the changed-byte case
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
SHOWBACK_IMAGE = "ghcr.io/krateo-platformops/showback"
PROBE_USER = "showback_probe"


def showback_start(srv, version, wait=120, must=True, env=(), hold=None):
    """The real showback program creates and migrates the schema: MIGRATE=true, no authentication, no controllers (no Kubernetes API), against srv; waits (with a limit) for
    its log line "showback ready", then stops it. Returns True when it got ready; with must=False a program that does not start returns False (its log tail is printed)."""
    name = f"{srv.name}-sb{uuid.uuid4().hex[:4]}"
    lab.sh("docker", "run", "-d", "--name", name, "--network", L.net, "-e", f"CLICKHOUSE_ADDR={srv.name}:9000", "-e", "CLICKHOUSE_USERNAME=admin", "-e", f"CLICKHOUSE_PASSWORD={srv.pw}",
           "-e", "MIGRATE=true", "-e", "AUTH_MODE=off", "-e", "CONTROLLERS_ENABLED=false",
           *[x for kv in env for x in ("-e", kv)], f"{SHOWBACK_IMAGE}:{version}")
    L.created.append(("container", name))
    tail, ready = "", False
    try:
        for _ in range(wait):
            r = lab.sh("docker", "logs", name, check=False)
            tail = (r.stdout + r.stderr).replace(srv.pw, "[password]")
            if "showback ready" in tail:
                ready = True
                if hold:
                    hold()          # the program keeps running (the derive pass, say) until this returns
                break
            if lab.sh("docker", "inspect", "-f", "{{.State.Running}}", name, check=False).stdout.strip() != "true":
                break
            lab.time.sleep(1)
    finally:
        lab.sh("docker", "rm", "-f", "-v", name, check=False)
    if not ready:
        print(f"INFO  showback {version} did not get ready; log tail: {' '.join(tail.split())[-500:]}", flush=True)
        if must:
            raise RuntimeError(f"showback {version} did not log 'showback ready' within {wait} s")
    return ready


def showback_derive(srv, version, quiet=8, limit=90):
    """The real program with its derive pass on (every 2 s, no grace, 72 h back) until the number of derived rows has not changed for `quiet` seconds, or `limit`."""
    def hold():
        last, still, t0 = -1, 0, lab.time.time()
        while lab.time.time() - t0 < limit:
            n = int(srv.ok("SELECT count() FROM showback.usage_records FINAL WHERE source = 'ledger'"))
            still = still + 2 if n == last else 0
            if still >= quiet:
                return
            last = n
            lab.time.sleep(2)
    return showback_start(srv, version, env=("DERIVE_ENABLED=true", "DERIVE_INTERVAL=2s", "DERIVE_GRACE=0s", "DERIVE_LOOKBACK=72h"), hold=hold)


def readme_sql(tag):
    """A statement of the README, cut out between its BEGIN and END marker, so that text and test cannot drift apart."""
    text = (ROOT / "charts/krateo-store-backup/README.md").read_text()
    return text.split(f"-- BEGIN {tag}\n", 1)[1].split(f"-- END {tag}", 1)[0].strip()


def seed_open_rows(srv, hour0):
    """Two tenants with an OPEN row each, as a backup holds them: ta, whose external feed last saw it 47.5 h before the hour (so the outage starts there), and tb, with no feed
    row at all (never billed). Feed 'external' is the watermark of every row of resource_revisions (derive.go), so no other kind of feed is seeded."""
    def rev(tenant, comp, res):
        return (f"INSERT INTO showback.resource_revisions (tenant, org, composition_id, resource_id, type, blueprint, blueprint_version, metric, attributes, quantity, unit, started_at, ended_at, ended_estimated, revision_start, source) "
                f"VALUES ('{tenant}', 'o', '{comp}', '{res}', 'managed-resource', 'bp', '', 'cpu', map(), 1, 'core-h', toDateTime64('{hour0}', 3, 'UTC') - INTERVAL 60 HOUR, NULL, 0, toDateTime64('{hour0}', 3, 'UTC') - INTERVAL 60 HOUR, 'external')")
    for t in ("ta", "tb"):
        srv.ok(rev(t, "c1", "r-" + t))
    for feed, tenant in (("external", "ta"),):
        srv.ok("INSERT INTO showback.feed_state (feed, tenant, last_observed_at, last_window_end, status, detail, first_seen_at) VALUES "
               f"('{feed}', '{tenant}', toDateTime64('{hour0}', 3, 'UTC') - INTERVAL 47 HOUR - INTERVAL 30 MINUTE, toDateTime64('{hour0}', 3, 'UTC') - INTERVAL 47 HOUR - INTERVAL 30 MINUTE, 'ok', '', toDateTime64('{hour0}', 3, 'UTC') - INTERVAL 60 HOUR)")


def showback_create(srv, version="0.13.3"):
    """A platform's showback as its own start makes it (the real program and image), plus a user whose grant names the database."""
    showback_start(srv, version)
    srv.ok(f"CREATE USER {PROBE_USER} IDENTIFIED WITH sha256_password BY 'x-{srv.name}'")
    srv.ok(f"GRANT SELECT ON showback.* TO {PROBE_USER}")


FINGERPRINT = ("SELECT toUInt8(position(create_table_query, 'dictGet') > 0) FROM system.tables WHERE database = 'showback' AND name = 'mv_usage_to_showback'")


def has_dictionary(srv):
    return srv.ok("SELECT count() FROM system.tables WHERE database = 'showback' AND name = 'price_dict'") == "1"


def showback_seed(srv, n, price_id, price, tenant):
    """A price and n usage rows (the rating view prices them), the last 5 of them fenced pieces (the fence materialized view fills its table)."""
    srv.ok(f"INSERT INTO showback.price_list (price_list_id, blueprint, metric, class, unit, unit_price, currency, valid_from) VALUES ('{price_id}', 'bp', 'cpu', '', 'core-h', {price}, 'EUR', toDateTime('2020-01-01'))")
    if has_dictionary(srv):
        srv.ok("SYSTEM RELOAD DICTIONARY showback.price_dict")
    srv.ok("INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity, unit, window_start, window_end, tags, source, "
           "piece_start, piece_end, piece_epoch, piece_lease, piece_lease_at) SELECT concat('" + tenant + "', toString(number)), 'o', '" + tenant + "', 'bp', 'res', 'cpu', 1.5, 'core-h', "
           "toStartOfHour(now()) - toIntervalHour(number + 1), toStartOfHour(now()) - toIntervalHour(number), map('env', 'x'), 'adapter', "
           f"toStartOfHour(now()) - toIntervalHour(number + 1), toStartOfHour(now()) - toIntervalHour(number), if(number >= {n - 5}, toUInt32(1), NULL), "
           f"if(number >= {n - 5}, 'lease-a', ''), if(number >= {n - 5}, toUInt32(1), toUInt32(0)) FROM numbers({n})")
    for v in ("mv_showback_daily", "mv_showback_daily_by_tag"):
        srv.ok(f"SYSTEM REFRESH VIEW showback.{v}")
        srv.ok(f"SYSTEM WAIT VIEW showback.{v}")


SB_TABLES = ("usage_records", "showback_records", "fence_candidates", "price_list", "showback_daily", "showback_daily_by_tag", "usage_samples_1m", "tenant_roster")


def fence_rows(srv):
    """The PHYSICAL row count of the fence table. Merges are stopped on it (old cluster and restored table), so a view that fired on the restore shows as more rows."""
    return int(srv.ok("SELECT count() FROM showback.fence_candidates"))


def sb_state(srv):
    present = set(srv.ok("SELECT groupArray(name) FROM system.tables WHERE database = 'showback'").strip("[]").replace("'", "").split(","))
    st = {t: srv.n(f"showback.{t}") for t in SB_TABLES if t in present}
    st["price_list"] = int(srv.ok("SELECT count() FROM showback.price_list FINAL"))      # a row written twice is one row once merged; the parts' merge state is not the point
    if "fence_candidates" in present:      # an AggregatingMergeTree: the same key inserted twice is one row only after a background merge, so compare the merged CONTENT
        st["fence_candidates"] = srv.ok("SELECT concat(toString(count()), ':', toString(cityHash64(groupArray((source, piece_lease, window_start, lo, hi))))) FROM "
                                        "(SELECT source, piece_lease, window_start, min(lo) AS lo, max(hi) AS hi FROM showback.fence_candidates GROUP BY source, piece_lease, window_start ORDER BY source, piece_lease, window_start)")
    st["cost"] = srv.ok("SELECT sum(cost) FROM showback.showback_records")
    return st


def restore_showback(srv, url_expr):
    """README step 6, with showback's Deployment and the writers at 0. Returns (done, text). Stops (done False) unless showback is fresh."""
    rc, o = srv.q("SELECT (SELECT count() FROM system.databases WHERE name = 'showback') = 0 OR "
                  "(SELECT count() FROM system.tables WHERE database = 'showback' AND name IN ('showback_records', 'usage_records')) = 0 OR "
                  "(SELECT count() FROM showback.showback_records) + (SELECT count() FROM showback.usage_records) = 0")
    if rc or o.strip() != "1":
        return False, "refused: showback already holds rows (or cannot be read): " + short(o)
    rc, o = srv.q("DROP DATABASE IF EXISTS showback SYNC")
    if rc:
        return False, short(o)
    rc, o = srv.stdin_q(f"RESTORE DATABASE showback FROM {url_expr}")
    return rc == 0, short(o)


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

    def stdin_q(self, sql):
        """README's `ch` function, the text cut out of the README (only the kubectl parts replaced), run as `ch "<statement>"`: the password and the statement travel on stdin."""
        r = lab.sh("bash", "-c", ch_function() + '\nch "$STMT"', env={**os.environ, "POD": self.name, "CHPW": self.pw, "STMT": sql}, check=False)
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
               "-e", "CH_USER=admin", "-e", f"CH_PASSWORD={srv.pw}", "-e", "CLICKHOUSE_USER=admin", "-e", f"CLICKHOUSE_PASSWORD={srv.pw}", "-e", "LAG_SECONDS=0", "--entrypoint", "sh", lab.CLIENT, f"/scripts/{name}.sh", check=False)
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
    showback_create(srv)
    seal(srv)


def ch_function():
    """The README's `ch` function, as written, with the kubectl parts replaced by what the lab has (docker exec, the lab's login, the password in $CHPW)."""
    text = (ROOT / "charts/krateo-store-backup/README.md").read_text()
    fn = text.split("# BEGIN ch\n", 1)[1].split("# END ch", 1)[0]
    for old, new in (("kubectl -n krateo-system get secret clickhouse-default-password -o jsonpath='{.data.password}' | base64 -d", "printf '%s' \"$CHPW\""),
                     ('kubectl -n krateo-system exec -i "$POD" --', 'docker exec -i "$POD"'), ("--user default", "--user admin")):
        assert fn.count(old) == 1, old
        fn = fn.replace(old, new)
    return fn


def audit_guard(srv, end):
    """README steps 4 and 5: rows of the old cluster are already there if the WORM table or the seal table holds anything up to the backup's end_time
    (a fresh platform started after the backup ended). A number from OUTSIDE the tables: it must print 0."""
    e = f"parseDateTime64BestEffort('{end}', 9, 'UTC')"
    return int(srv.ok(f"SELECT (SELECT count() FROM platdb.krateo_audit_worm WHERE ingested_at <= {e}) + (SELECT count() FROM platdb.krateo_audit_seal WHERE window_end <= {e})"))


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
    old.ok("SYSTEM STOP MERGES showback.fence_candidates")      # every insert stays its own part: the physical row count can then show a view that fires twice
    showback_seed(old, 30, "pl-old", 0.25, "t1")
    hour0 = old.ok("SELECT toString(toStartOfHour(now()))")
    seed_open_rows(old, hour0)
    showback_derive(old, "0.13.3")
    ledger_old = old.ok("SELECT concat(toString(count()), ' ', toString(sum(quantity))) FROM showback.usage_records FINAL WHERE source = 'ledger' AND tenant = 'ta'")
    ok(ledger_old == "12 12", "CONTROL the old cluster's own derive pass billed the tenant ta up to its feed's last report (12 hourly windows of 1 core-hour), and nothing after it", ledger_old)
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
    showback_seed(old, 12, "pl-old", 0.25, "late")
    for n in ("audit", "billing"):
        rc, outs, ln = L.run(docs, n)
        ok(rc == 0 and ln and ln["kind"] == "incremental", f"the old cluster's set {n}: then an incremental", (rc, ln))
    src = {t: old.n(t) for t in TABLES}
    sb_old = sb_state(old)
    fence_old = fence_rows(old)
    rc, out, v = run_script(old, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "5", "CONTROL the old cluster's chain verifies (real verify.sh): 5 seals", (rc, v))
    print("INFO  the old cluster:", src, flush=True)
    # CONTROL for the physical count: one more fenced usage row on the old cluster makes the view insert one more row
    t_ctl = old.ok("SELECT toString(now64(6))")
    old.ok("INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity, unit, window_start, window_end, tags, source, piece_start, piece_end, piece_epoch, piece_lease, piece_lease_at) "
           "VALUES ('ctl', 'o', 'ctl', 'bp', 'res', 'cpu', 1, 'core-h', toDateTime('2020-02-01 00:00:00'), toDateTime('2020-02-01 01:00:00'), map(), 'adapter', toDateTime('2020-02-01 00:00:00'), toDateTime('2020-02-01 01:00:00'), 1, 'lease-ctl', 1)")
    ok(fence_rows(old) == fence_old + 1, "CONTROL the physical count is not blind: one more fenced usage row adds one row to the fence table", (fence_rows(old), fence_old))
    old.ok("SYSTEM FLUSH LOGS")
    fired_old = int(old.ok(f"SELECT count() FROM system.query_views_log WHERE view_name LIKE '%fence%' AND event_time_microseconds >= parseDateTime64BestEffort('{t_ctl}', 6)"))
    ok(fired_old >= 1, "CONTROL the views log is not blind: the same insert shows the fence view firing in system.query_views_log", fired_old)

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
    # the fresh platform's showback: created by its own start (real DDL), the chart's prices inserted, no usage yet
    F.ok("INSERT INTO showback.price_list (price_list_id, blueprint, metric, class, unit, unit_price, currency, valid_from) VALUES ('pl-chart', 'bp', 'cpu', '', 'core-h', 0.10, 'EUR', toDateTime('2020-01-01'))")
    fresh = {t: F.n(t) for t in TABLES}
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
    ch, bk = newest("audit")
    END = json.loads(L.get(f"pre/audit/{ch}/{bk}/metadata.json"))["end_time"]
    ok(re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", END) is not None, "recipe step 3: end_time of the backup's metadata.json is a plain UTC time", END)
    ok(audit_guard(F, END) == 0, "recipe step 3: the guard (rows of the WORM and seal tables up to the backup's end_time) is 0 on the fresh platform")
    for t in NAMES:
        F.ok(f"SYSTEM STOP MERGES platdb.{t}")
    F.ok("SYSTEM STOP TTL MERGES platdb.krateo_audit")
    ok(audit_guard(F, END) == 0, "recipe step 4: the guard again, immediately before the TRUNCATE: this is the fresh platform's seal table")
    F.ok("TRUNCATE TABLE platdb.krateo_audit_seal")
    ok(audit_guard(F, END) == 0, "recipe step 5: and again immediately before the restore")
    stmt = "RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1"
    rc, o = F.stdin_q(stmt)      # the way the README sends it: the statement and the password on stdin
    ok(rc == 0, "recipe step 5: the four audit tables restored, into the owners' tables, with the reader key, the secrets through stdin", short(o))
    got = {t: F.n(t) for t in TABLES}
    ok(got["platdb.krateo_audit"] == src["platdb.krateo_audit"] + fresh["platdb.krateo_audit"], "krateo_audit: the old rows and the fresh platform's, each once", got)
    ok(got["platdb.krateo_audit_worm"] == src["platdb.krateo_audit_worm"] + fresh["platdb.krateo_audit_worm"],
       "the WORM table: the old rows and the fresh ones, each once: the restore did NOT run the materialized view (no row mirrored twice)", got)
    ok(got["platdb.krateo_audit_seal"] == src["platdb.krateo_audit_seal"] and got["platdb.krateo_audit_checkpoint"] == src["platdb.krateo_audit_checkpoint"], "the seals and the checkpoint are exactly the old cluster's", got)
    ok(audit_guard(F, END) > 0, "THE SECOND RUN: the guard recomputed exactly as written now counts the restored rows, before step 4 and before step 5: the recipe stops", audit_guard(F, END))
    old_first2 = F.ok("SELECT min(ingested_at) FROM platdb.krateo_audit_worm")
    ok(F.ok(f"SELECT count() FROM platdb.krateo_audit_worm WHERE ingested_at < toDateTime64('{old_first2}', 9)") == "0",
       "MUTATION the first version of the guard (rows older than the table's own oldest row) prints 0 on the second run too: it could never stop anything", old_first2)
    rc, out, v = run_script(F, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "5" and v["head"] == "5", "THE CHAIN: the real verify.sh on the restored chain: ok, 5 seals, head 5 (the fresh seals are gone, the fresh rows wait)", (rc, v))
    rc, out = seal(F)
    seals = F.ok("SELECT groupArray((seal_seq, row_count)) FROM (SELECT * FROM platdb.krateo_audit_seal ORDER BY seal_seq)")
    ok(rc == 0 and "sealed seq=6 rows=17" in out, "the real seal.sh continues on the restored chain's last seal: seal 6 covers exactly the fresh platform's 17 rows", (rc, out.strip()[-200:], seals))
    rc, out, v = run_script(F, "verify")
    ok(rc == 0 and v["status"] == "ok" and v["checked"] == "6" and v["head"] == "6", "and verify.sh: ok, 6 seals", (rc, v))
    # ---- 6. showback
    print("INFO  the old cluster's showback:", sb_old, flush=True)
    keys = L.keys("pre/billing/")
    ok(not any("price_dict" in k for k in keys), "the billing backup holds no dictionary (exceptTables): its definition carries the dictionary user's password", [k for k in keys if "price_dict" in k])
    leaked = [k for k in keys if (k.endswith(".sql") or k.endswith(".json")) and L.ch_admin_pw in L.get(k)]
    ok(not leaked, "and no object of the billing backup contains the password", leaked)
    views = F.ok("SELECT groupArray(concat(view, ':', status)) FROM system.view_refreshes WHERE database = 'showback'")
    ok("mv_showback_daily:Scheduled" in views and "mv_showback_daily_by_tag:Scheduled" in views, "the fresh platform's two refreshable views are scheduled (they run every 5 minutes on their own)", views)
    ok(F.n("showback.showback_records") == 0 and F.n("showback.usage_records") == 0, "CONTROL the fresh showback holds no usage and no rated rows", sb_state(F))
    # the freshness check REFUSES a database with rows: a platform in use (a throwaway server)
    BUSY = Srv()
    showback_create(BUSY)
    showback_seed(BUSY, 4, "pl-in-use", 0.5, "live")
    before = sb_state(BUSY)
    done, o = restore_showback(BUSY, S("billing"))
    ok(not done and "refused" in o and sb_state(BUSY) == before and BUSY.ok("SELECT count() FROM system.databases WHERE name = 'showback'") == "1",
       "CONTROL a showback that holds rows: the check refuses, nothing is dropped, nothing restored", (done, o, sb_state(BUSY)))
    lab.sh("docker", "rm", "-f", "-v", BUSY.name)
    # the fresh one: dropped and restored whole
    grants = F.ok(f"SHOW GRANTS FOR {PROBE_USER}")
    # Merges stopped on the whole server BEFORE the restore: the restored table is created by the restore, so a stop of its own name can only come after, and the new
    # server merges the restored parts in between (CI, 10 rows against 15). A stop without a table name reaches the tables that exist when it runs; whether it reaches the
    # ones created later is shown below, and the proof that does not depend on it is the views log.
    F.ok("SYSTEM STOP MERGES")
    t_restore = F.ok("SELECT toString(now64(6))")
    done, o = restore_showback(F, S("billing"))
    ok(done, "recipe step 6: DROP DATABASE showback SYNC, then RESTORE DATABASE showback as a whole, with the reader key", o)
    fence_new = fence_rows(F)       # first thing after the restore, before any stop by name
    # PROBE: does the whole-server stop reach a table the restore created? OPTIMIZE ... FINAL has to merge the fence table's parts (it has several), so if the
    # merges of this table are blocked it is refused ("Cancelled merging parts"), and if it is not blocked it merges and succeeds.
    rcp, op = F.q("OPTIMIZE TABLE showback.fence_candidates FINAL SETTINGS optimize_skip_merged_partitions = 0, optimize_throw_if_noop = 1")
    stop_reaches = rcp != 0 and ("ancel" in op or "ABORTED" in op or "(236)" in op or "Code: 236" in op)
    print(f"INFO  the whole-server SYSTEM STOP MERGES {'DOES' if stop_reaches else 'does NOT'} reach the table the restore created (OPTIMIZE FINAL: rc={rcp}, {op[:140]})", flush=True)
    F.ok("SYSTEM STOP MERGES showback.fence_candidates")
    F.ok("SYSTEM FLUSH LOGS")
    fired_new = int(F.ok(f"SELECT count() FROM system.query_views_log WHERE view_name LIKE '%fence%' AND event_time_microseconds >= parseDateTime64BestEffort('{t_restore}', 6)"))
    ok(fired_new == 0, "the fence table's view did NOT fire on the restore: system.query_views_log has no entry for it since the restore began (no dependence on merges)", fired_new)
    for t in F.ok("SELECT groupArray(name) FROM system.tables WHERE database = 'showback' AND name != 'fence_candidates' AND engine LIKE '%MergeTree%'").strip("[]").replace("'", "").split(","):
        if t:
            F.ok(f"SYSTEM START MERGES showback.{t}")        # only what the whole-server stop covered; the audit tables stay stopped until recipe step 8
    st = sb_state(F)
    if stop_reaches:
        ok(fence_old > 0 and fence_new == fence_old, "the fence table's view did NOT fire on the restore: the physical row count (merges stopped before the restore) is the backup's", (fence_new, fence_old))
    else:
        # The stop did not reach the table the restore created, so the new server may merge the restored parts before the count and a physical count proves
        # nothing here (in CI: 10 against 15, ten being the merged keys). The views log above is the assertion; both numbers are printed for the reader.
        print(f"INFO  the physical row count of the fence table is not an assertion here (merges can run on a table the restore created): restored {fence_new}, backup {fence_old}", flush=True)
    ok(st == sb_old, "every table and the total cost equal the backup: the materialized views did NOT fire on the restore (nothing rated twice)", (st, sb_old))
    ok(not st["fence_candidates"].startswith("0:") and st["fence_candidates"] == sb_old["fence_candidates"], "including the content of the fence table the other materialized view fills (count of keys and a hash over their merged values)", st["fence_candidates"])
    ok(F.ok("SELECT groupArray(price_list_id) FROM showback.price_list FINAL") == "['pl-old']" and st["price_list"] == 1,
       "the price list is the backup's alone: the fresh platform's chart price is gone, none doubled", F.ok("SELECT groupArray(price_list_id) FROM showback.price_list FINAL"))
    ok(F.ok(f"SHOW GRANTS FOR {PROBE_USER}") == grants and F.ok(f"SELECT count() FROM system.grants WHERE user_name = '{PROBE_USER}'") != "0", "the grants that name the database survive the drop (a grant is by name)", grants)
    pq = re.search(r'`ch "(SELECT price_list_id, blueprint[^`]*?)"`', (ROOT / "charts/krateo-store-backup/README.md").read_text()).group(1)
    rc, o = F.stdin_q(pq)
    ok(rc == 0 and "pl-old" in o and "pl-chart" not in o, "recipe step 6c: the README's query shows the price set that was active in the backup (read from the restored price_list)", (rc, o))
    views = F.ok("SELECT groupArray(concat(view, ':', status)) FROM system.view_refreshes WHERE database = 'showback'")
    ok("mv_showback_daily:Scheduled" in views and "mv_showback_daily_by_tag:Scheduled" in views, "the refreshable views are scheduled again right after the restore", views)
    F.ok("SYSTEM REFRESH VIEW showback.mv_showback_daily"); F.ok("SYSTEM WAIT VIEW showback.mv_showback_daily")
    F.ok("SYSTEM REFRESH VIEW showback.mv_showback_daily_by_tag"); F.ok("SYSTEM WAIT VIEW showback.mv_showback_daily_by_tag")
    ok(sb_state(F) == sb_old, "a refresh of both views after the restore changes nothing (the daily tables equal the backup's)", sb_state(F))
    ok(F.ok("SELECT count() FROM system.tables WHERE database = 'showback' AND name = 'price_dict'") == "0", "the dictionary is not there: showback creates it", "")
    # showback starts (the real program, the version that wrote the backup): its migration creates what is missing
    showback_start(F, "0.13.3")
    F.ok("SYSTEM RELOAD DICTIONARY showback.price_dict")
    ok(F.ok("SELECT status FROM system.dictionaries WHERE database = 'showback' AND name = 'price_dict'") == "LOADED", "showback's own DDL at its start creates the dictionary (with the platform's own password) and it loads", "")
    ok(sb_state(F) == sb_old, "and changes nothing else: every table as in the backup", sb_state(F))
    F.ok("INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity, unit, window_start, window_end, tags, source) "
         "VALUES ('rnew', 'o', 't1', 'bp', 'res', 'cpu', 2, 'core-h', now(), now(), map(), 'adapter')")
    ok(F.ok("SELECT concat(toString(cost), ' ', price_list_id) FROM showback.showback_records WHERE record_id = 'rnew'") == "0.5 pl-old", "a new usage row is rated by the restored materialized view and the restored price (2 x 0.25)", "")
    # the other path, shown: restore INTO the tables of a showback that is up (the Deployment not at 0 or the database not dropped) adds a second price
    INTO = Srv()
    showback_create(INTO)
    INTO.ok("INSERT INTO showback.price_list (price_list_id, blueprint, metric, class, unit, unit_price, currency, valid_from) VALUES ('pl-chart', 'bp', 'cpu', '', 'core-h', 0.10, 'EUR', toDateTime('2021-06-01'))")
    rc, o = INTO.q(f"RESTORE DATABASE showback FROM {S('billing')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    prices = INTO.ok("SELECT groupArray((price_list_id, unit_price)) FROM showback.price_list FINAL")
    ok(rc == 0 and "pl-chart" in prices and "pl-old" in prices, "CONTROL restoring INTO a showback that has its own price: two prices are valid together (the reason step 6 drops first)", prices)
    lab.sh("docker", "rm", "-f", "-v", INTO.name)
    # ---- 6, the versions: a backup of showback 0.13.3 restored under a fresh 0.15.0 and then started as 0.15.0 (the real upgrade), and a backup of 0.15.0 without exceptTables
    def scenario(label, fresh_version, url, expect, start_version, dictionary, fp_restored):
        X = Srv()
        showback_create(X, fresh_version)
        X.ok("INSERT INTO showback.price_list (price_list_id, blueprint, metric, class, unit, unit_price, currency, valid_from) VALUES ('pl-chart', 'bp', 'cpu', '', 'core-h', 0.10, 'EUR', toDateTime('2020-01-01'))")
        done, o = restore_showback(X, url)
        ok(done and sb_state(X) == expect, f"{label}: restored whole into a fresh {fresh_version}: every table and the total cost as in the backup", (done, o, sb_state(X), expect))
        ok(X.ok(FINGERPRINT) == str(fp_restored), f"{label}: the version fingerprint on the restored database, before showback starts: the rating view {'still' if fp_restored else 'no longer'} looks prices up in a dictionary", X.ok(FINGERPRINT))
        showback_start(X, start_version)
        ok(X.ok(FINGERPRINT) == ("1" if start_version == "0.13.3" else "0"), f"{label}: and after the start of {start_version} it matches that version", X.ok(FINGERPRINT))
        ok(sb_state(X) == expect, f"{label}: after showback {start_version} started on it (its migration ran): counts and total cost still as in the backup", (sb_state(X), expect))
        ok(has_dictionary(X) == dictionary, f"{label}: the price dictionary {'exists' if dictionary else 'does not exist'} after the start", has_dictionary(X))
        X.ok("INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity, unit, window_start, window_end, tags, source) "
             "VALUES ('rnew', 'o', 't1', 'bp', 'res', 'cpu', 2, 'core-h', now(), now(), map(), 'adapter')")
        got = X.ok("SELECT concat(toString(cost), ' ', price_list_id) FROM showback.showback_records WHERE record_id = 'rnew'")
        ok(got == "0.5 pl-old", f"{label}: a new usage row is rated with the restored price (2 x 0.25)", got)
        return X
    X = scenario("0.13.3 backup, started as 0.13.3", "0.13.3", S("billing"), sb_old, "0.13.3", True, 1)
    lab.sh("docker", "rm", "-f", "-v", X.name)
    X = scenario("0.13.3 backup, started as 0.15.0", "0.15.0", S("billing"), sb_old, "0.15.0", False, 1)
    back = showback_start(X, "0.13.3", wait=60, must=False)
    print(f"INFO  showback 0.13.3 started on the database that 0.15.0 migrated: ready={back} (the recipe says: the started version must be at least as new as the one that wrote the backup)", flush=True)
    lab.sh("docker", "rm", "-f", "-v", X.name)
    # the old cluster now runs 0.15.0 (no dictionary): its showback is replaced, seeded and backed up WITHOUT exceptTables
    old.ok("DROP DATABASE showback SYNC")
    showback_start(old, "0.15.0")
    showback_seed(old, 30, "pl-old", 0.25, "t1")
    sets15 = SETS + [{"name": "billing15", "databases": ["showback"], "schedule": "30 2 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35}]
    docs15 = L.render(L.sets_values(sets15))
    rc, outs, ln = L.run(docs15, "billing15")
    ok(rc == 0 and ln and ln["result"] == "success", "a showback 0.15.0 database is backed up without exceptTables (no credential in any definition)", (rc, ln))
    sb_old15 = sb_state(old)
    X = scenario("0.15.0 backup, started as 0.15.0", "0.15.0", "S3('%s/%s/pre/billing15/%s/%s', '%s', '%s')" % (L.endpoint, lab.BUCKET, *newest("billing15"), ro_key, ro_secret), sb_old15, "0.15.0", False, 0)
    lab.sh("docker", "rm", "-f", "-v", X.name)
    # ---- 6d, the open rows: a backup that holds tenants whose rows are still open, restored under a fresh 0.15.0 and started WITH the derive pass, after the tenants' feeds report again
    OPEN, STEP = readme_sql("open-rows-check"), readme_sql("open-rows-step")
    HOUR0 = f"toDateTime64('{hour0}', 3, 'UTC')"
    LATEST = "(SELECT * FROM showback.resource_revisions FINAL ORDER BY revision_start DESC LIMIT 1 BY tenant, composition_id, resource_id, metric)"

    def open_case(label, step):
        X = Srv()
        showback_create(X, "0.15.0")
        done, o = restore_showback(X, S("billing"))
        ok(done, f"{label}: the 0.13.3 backup is restored whole", o)
        X.ok("SYSTEM STOP MERGES showback.resource_revisions")      # the physical counts below are compared with each other: a background merge between them would be a false red
        rc, got = X.stdin_q(OPEN)
        ok(rc == 0 and got.split() == ["ta", "1", "tb", "1"], f"{label}: the README's check shows one open row for each of the two tenants before anything is done", (rc, got))
        if step:
            rc, o = X.stdin_q(STEP)
            ok(rc == 0, f"{label}: the README's step runs", o)
            rc, got = X.stdin_q(OPEN)
            ok(rc == 0 and got == "", f"{label}: and the check then shows no open row", (rc, got))
            phys = X.n("showback.resource_revisions")
            rc, o = X.stdin_q(STEP)
            ok(rc == 0 and X.n("showback.resource_revisions") == phys, f"{label}: the step run a second time writes nothing (safe to run twice)", (rc, o, phys, X.n("showback.resource_revisions")))
            marks = X.ok(f"SELECT arraySort(groupArray(concat(tenant, ':', source, ':', toString(ended_estimated)))) FROM {LATEST}")
            ok(marks == "['ta:restore-close:1','tb:restore-close:1']", f"{label}: every closed row is marked ended_estimated = 1 and source = 'restore-close'", marks)
            ended = X.ok(f"SELECT groupArray(concat(tenant, '=', toString(ended_at = revision_start))) FROM {LATEST}")
            print(f"INFO  {label}: ended at the row's own start? {ended} (ta has an external feed row; tb has none)", flush=True)
            ta_end = X.ok(f"SELECT toString(ended_at) FROM {LATEST} WHERE tenant = 'ta'")
            want = X.ok(f"SELECT toString({HOUR0} - INTERVAL 47 HOUR - INTERVAL 30 MINUTE)")
            ok(ta_end == want, f"{label}: ta is ended at the time its feed last saw it, not at the end of the backup and not now", (ta_end, want))
        # the tenants' feeds report again (the new cluster's first poll), then the real program derives
        for tenant in ("ta", "tb"):
            X.ok("INSERT INTO showback.feed_state (feed, tenant, last_observed_at, last_window_end, status, detail, first_seen_at) VALUES "
                 f"('external', '{tenant}', now(), now(), 'ok', '', now() - INTERVAL 1 HOUR)")
        showback_derive(X, "0.15.0")
        after = X.ok(f"SELECT groupArray(concat(tenant, ':', toString(c))) FROM (SELECT tenant, count() AS c FROM showback.usage_records FINAL WHERE source = 'ledger' AND window_start >= {HOUR0} - INTERVAL 47 HOUR GROUP BY tenant ORDER BY tenant)")
        ta_total = X.ok("SELECT toString(round(sum(quantity), 4)) FROM showback.usage_records FINAL WHERE source = 'ledger' AND tenant = 'ta'")
        return X, after, ta_total
    X, after, ta_total = open_case("6d with the step", True)
    ok(after == "[]", "6d with the step: no usage for the time of the outage (no ledger row from 47 hours before the backup on, for either tenant)", after)
    ok(ta_total == "12.5", "6d with the step: ta's total is the 12 hours before its last report plus the half hour up to it, as if the outage never happened", ta_total)
    lab.sh("docker", "rm", "-f", "-v", X.name)
    X, after, ta_total = open_case("6d CONTROL without the step", False)
    ok(all(t + ":" in after for t in ("ta", "tb")), "6d CONTROL without the step: usage for the outage APPEARS for both tenants, so the test above is not blind", after)
    lab.sh("docker", "rm", "-f", "-v", X.name)
    # Keeper paths: a Replicated showback database drops and restores with its path
    rw_key, rw_secret, _ = L.make_user("rw", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject", "s3:PutObject", "s3:DeleteObject"])
    KPR = Srv()
    KPR.ok("CREATE DATABASE rshow " + RDB.format(db="rshow"))
    KPR.ok("CREATE TABLE rshow.t (a UInt64) ENGINE = MergeTree ORDER BY a")
    KPR.ok("INSERT INTO rshow.t SELECT number FROM numbers(50)")
    node = "SELECT count() FROM system.zookeeper WHERE path = '/clickhouse/databases' AND name = 'rshow'"
    KPR.ok(f"BACKUP DATABASE rshow TO S3('{L.endpoint}/{lab.BUCKET}/keeper-probe/rshow', '{rw_key}', '{rw_secret}')")
    for cycle in (1, 2):
        KPR.ok("DROP DATABASE rshow SYNC")
        gone = KPR.ok(node)
        rc, o = KPR.q(f"RESTORE DATABASE rshow FROM S3('{L.endpoint}/{lab.BUCKET}/keeper-probe/rshow', '{rw_key}', '{rw_secret}')")
        ok(gone == "0" and rc == 0 and KPR.n("rshow.t") == 50 and KPR.ok(node) == "1",
           f"KEEPER a Replicated database, drop and restore, cycle {cycle}: DROP ... SYNC removes its Keeper path, the restore recreates it, 50 rows back", (gone, rc, short(o)))
    lab.sh("docker", "rm", "-f", "-v", KPR.name)

    # TTL
    before = F.n("platdb.krateo_audit")
    ok(before == src["platdb.krateo_audit"] + 17, "TTL merges were stopped during the restore: the five rows older than the TTL are still in krateo_audit", before)
    for t in NAMES:
        F.ok(f"SYSTEM START MERGES platdb.{t}")
    plat = lambda tag: readme_sql(tag).replace("default.", "platdb.").replace("'default'", "'platdb'").replace("<days>", "730")      # the README names the platform's database
    old_dates = lambda: F.ok(plat("expiry-check")).split("\t")[0]
    ok(int(old_dates()) > 0, "recipe step 8: before the renewal the restored parts carry the expiry dates of the backup (365 days), not the platform's 730", old_dates())
    F.ok(plat("expiry-renew").split(";")[1])
    for _ in range(120):
        left = F.ok(plat("expiry-wait"))
        if left == "0":
            break
        lab.time.sleep(1)
    ok(left == "0" and old_dates() == "0", "recipe step 8: MATERIALIZE TTL ends while expiry is held, and no part carries an old date", (left, old_dates()))
    ok(F.n("platdb.krateo_audit") == before - 5, "recipe step 8: the renewal itself removes exactly the 5 rows that are past the platform's own period, although expiry is held; every other row stays", F.n("platdb.krateo_audit"))
    F.ok(plat("expiry-start"))
    F.ok("OPTIMIZE TABLE platdb.krateo_audit FINAL")
    ok(F.n("platdb.krateo_audit") == before - 5, "after SYSTEM START TTL MERGES and a merge no further row is gone: still the 5 expired rows only", F.n("platdb.krateo_audit"))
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


    # ---- 6. A RESTORE THAT SAYS SUCCESS IS NOT PROOF: one changed byte in the store, and the recipe's step after the restore
    # (README "After a restore: prove the data can be read"; its two statements are cut out of the README, as for step 6d).
    import time as _t
    CHECK, READ = readme_sql("verify-check"), readme_sql("verify-read")
    def verify(srv, label):
        """The two statements of the README on db chk, table t. Returns (parts, bad_parts, check_s, read_result, read_s)."""
        t0 = _t.time()
        rc, o = srv.q(CHECK.replace("<db>.<table>", "chk.t"))
        t1 = _t.time()
        rc2, o2 = srv.q(READ.replace("<db>.<table>", "chk.t"))
        t2 = _t.time()
        rows = [r.split("\t") for r in o.splitlines()] if rc == 0 else []
        bad = [r for r in rows if len(r) > 1 and r[1] != "1"]
        size = srv.q("SELECT sum(bytes_on_disk) FROM system.parts WHERE database = 'chk' AND table = 't' AND active")[1]
        print(f"INFO  {label}: table {size} bytes; CHECK TABLE rc={rc} parts={len(rows)} not passed={len(bad)} in {t1 - t0:.1f}s; full read rc={rc2} in {t2 - t1:.1f}s; "
              f"{'' if rc == 0 else o[:160]} {o2[:160]}", flush=True)
        return rc, rows, bad, t1 - t0, rc2, o2, t2 - t1
    old.ok("CREATE DATABASE chk")
    old.ok("CREATE TABLE chk.t (id UInt64, v String CODEC(NONE)) ENGINE = MergeTree ORDER BY id")
    old.ok("INSERT INTO chk.t SELECT number, concat('row-', hex(randomString(40))) FROM numbers(1000000)")
    want = old.ok("SELECT concat(toString(count()), ' ', toString(sum(cityHash64(*)))) FROM chk.t")
    rc, outs, lc = L.run(L.render(L.sets_values([{"name": "chk", "databases": ["chk"], "schedule": "0 3 * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35}])), "chk")
    ok(rc == 0 and lc and lc["result"] == "success", "the set of the table to be damaged backs up", (rc, lc))
    chk_chain, chk_id = newest("chk")
    CU = "%s/%s/pre/chk/%s/%s" % (L.endpoint, lab.BUCKET, chk_chain, chk_id)
    good = Srv()
    good.ok("CREATE DATABASE chk")
    rc, o = good.q(f"RESTORE TABLE chk.t FROM S3('{CU}', '{ro_key}', '{ro_secret}')")
    ok(rc == 0, "CONTROL the untouched backup restores", o)
    rc, rows, bad, _, rc2, o2, _ = verify(good, "CONTROL untouched")
    ok(rc == 0 and rows and not bad and rc2 == 0 and o2.split("\t")[0] == want.split()[0], "CONTROL the recipe's step on the untouched restore: every part passes, the full read gives the count", (rc, rows, bad, o2))
    # one byte of the largest object of the backup, flipped in the store itself
    objs = json.loads(L.aws("s3api", "list-objects-v2", "--bucket", L.bucket, "--prefix", f"pre/chk/{chk_chain}/{chk_id}/", "--query", "Contents[].[Key,Size]", "--output", "json").stdout)
    big = max(objs, key=lambda o: o[1])
    L.aws("s3api", "get-object", "--bucket", L.bucket, "--key", big[0], "/host/tamper-in")
    data = bytearray((L.tmp / "tamper-in").read_bytes())
    data[len(data) // 2] ^= 0x01
    (L.tmp / "tamper-out").write_bytes(bytes(data))
    L.aws("s3api", "put-object", "--bucket", L.bucket, "--key", big[0], "--body", "/host/tamper-out")
    dmg = Srv()
    dmg.ok("CREATE DATABASE chk")
    rc, o = dmg.q(f"RESTORE TABLE chk.t FROM S3('{CU}', '{ro_key}', '{ro_secret}')")
    ok(rc == 0, "ONE CHANGED BYTE in the store: RESTORE says success (this is why the recipe has a step after it)", o)
    rc, rows, bad, _, rc2, o2, _ = verify(dmg, "after one changed byte")
    found_check, found_read = bool(bad) or rc != 0, rc2 != 0
    cnt = dmg.q("SELECT count() FROM chk.t")
    ok(cnt[0] == 0 and cnt[1] == want.split()[0], "the plain COUNT does not see the changed byte (it equals metadata.json's)", cnt)
    ok(found_read, "the full read of every column finds it (CHECKSUM_DOESNT_MATCH)", o2)
    print(f"INFO  the changed byte is found by: CHECK TABLE {found_check}, full read {found_read}", flush=True)
    # THE SOURCE: does the backup job notice a table that is already damaged? One byte of the live part, then the chart's own run.
    rc, path = old.q("SELECT concat(path, 'v.bin') FROM system.parts WHERE database = 'chk' AND table = 't' AND active LIMIT 1")
    sz = int(lab.sh("docker", "exec", "--user", "0", old.name, "stat", "-c", "%s", path).stdout)
    lab.sh("docker", "exec", "--user", "0", old.name, "sh", "-c", f"printf '\\377\\377\\377' | dd of={path} bs=1 seek={sz // 2} conv=notrunc 2>/dev/null")
    t0 = _t.time()
    rcs, ocs = old.q(CHECK.replace("<db>.<table>", "chk.t"))
    cs = _t.time() - t0
    print(f"INFO  SOURCE damaged: CHECK TABLE on the live table rc={rcs} in {cs:.1f}s: {ocs[:200]}", flush=True)
    t0 = _t.time()
    rc, outs, ls = L.run(L.render(L.sets_values([{"name": "chk", "databases": ["chk"], "schedule": "0 3 * * *", "mode": "incremental", "fullEvery": "1m", "retentionDays": 35}])), "chk")
    print(f"INFO  SOURCE damaged: the chart's backup run rc={rc} result={ls and ls.get('result')} reason={ls and ls.get('reason')} in {_t.time() - t0:.1f}s", flush=True)
    SOURCE_BACKED_UP = rc == 0
    print(f"INFO  the backup job {'DID' if SOURCE_BACKED_UP else 'did NOT'} back up a damaged source table", flush=True)

    # ---- the two mistakes, shown: no TRUNCATE of the fresh seals; the recipe run twice
    FNOSEAL = Srv()
    platform(FNOSEAL, 730)
    for i in range(2):
        FNOSEAL.ok(INSERT.format(db="platdb", age=0, tag=f"newb{i}", n=5))
        seal(FNOSEAL)
    FNOSEAL.ok("SYSTEM STOP MERGES platdb.krateo_audit_seal")
    rc, o = FNOSEAL.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    rc, out, v = run_script(FNOSEAL, "verify")
    ok(rc != 0 and v["status"] == "tampered" and ("sequence" in (v["problems"] or "") or "linkage" in (v["problems"] or "")), "WITHOUT removing the fresh platform's seals first, two chains meet and the real verify.sh says tampered", (rc, v))
    rc, o = F.q("RESTORE " + ", ".join(f"TABLE platdb.{t}" for t in NAMES[:1] + NAMES[2:3]) + f" FROM {S('audit')} SETTINGS create_table='must-exist', allow_different_table_def=1, allow_non_empty_tables=1")
    rc, out, v = run_script(F, "verify")
    ok(rc != 0 and v["status"] == "tampered", "the recipe's restore run a second time on the platform doubles krateo_audit and the WORM rows, and verify.sh says tampered", (rc, v))

    # ---- the audit verifier on a DAMAGED part of the WORM table (audit-export owns the verifier; this only watches it): does the real verify.sh
    # stop with an error, or can it say "ok" for a part it could not read? Last, because it damages the old cluster's live table.
    rc0, out0, v0 = run_script(old, "verify")
    ok(rc0 == 0 and v0["status"] == "ok", "CONTROL the real verify.sh on the old cluster's WORM table before the damage: ok", (rc0, v0))
    rcp, wpath = old.q("SELECT path FROM system.parts WHERE database = 'platdb' AND table = 'krateo_audit_worm' AND active ORDER BY rows DESC LIMIT 1")
    fl = lab.sh("docker", "exec", "--user", "0", old.name, "sh", "-c", f"ls {wpath} | grep -E '^(data|Body)\\.bin$' | head -1").stdout.strip()
    szw = int(lab.sh("docker", "exec", "--user", "0", old.name, "stat", "-c", "%s", wpath + fl).stdout)
    lab.sh("docker", "exec", "--user", "0", old.name, "sh", "-c", f"printf '\\377\\377\\377' | dd of={wpath + fl} bs=1 seek={szw // 2} conv=notrunc 2>/dev/null")
    rcv, outv, vv = run_script(old, "verify")
    print(f"INFO  verify.sh on a damaged part ({fl}, {szw} bytes): exit {rcv}, status line {vv['status']!r}; last output: {' '.join(outv.split())[-300:]}", flush=True)
    ok(rcv != 0 and vv["status"] in (None, "tampered", "unreadable"), "the real verify.sh on a damaged part of the WORM table: it exits non-zero and never says ok (no line, tampered, or, from audit-worm 0.2.1, unreadable)", (rcv, vv))
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
