#!/usr/bin/env python3
"""Restoring a backup made with a shorter retention period: the restored parts carry the expiry dates of the BACKUP.

The statements are cut out of the README (between their BEGIN and END markers) and run in the ORDER THE README HAS THEM: a README that starts
the expiry before the dates are renewed, or leaves the renewal out, makes this test red. The table is krateo_audit as the schema applier of
charts/krateo-observability makes it, in a Replicated database. Two backups, both by the chart's own run into MinIO: one of a table that kept
365 days, one made after the renewal.

  1. the README's order: every row stays, also after expiry has run, and expiry does run (control: a row older than the new period goes)
  2. CONTROL the order without the renewal: the rows between the two periods are removed, although the table's definition says the longer one
  3. a backup made after the renewal carries the new dates
  4. RESTORE where there is no table: the table comes back with the retention period of the backup

Needs docker, helm, PyYAML.
"""
import pathlib
import re
import sys
import time
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
README = (ROOT / "charts/krateo-store-backup/README.md").read_text()
DB, OLD, NEW = "appdb", 365, 732
AGES = (400, 370, 360, 100, 3)      # days: with 365 the first two are over, with 732 none
STEPS = ("expiry-hold", "expiry-restore", "expiry-renew", "expiry-wait", "expiry-check", "expiry-start")
ok = lab.Checks()
L = lab.Lab(databases=[], tables=[f"{DB}.krateo_audit"], replicated=True)
SET = {"name": "audit", "tables": [f"{DB}.krateo_audit"], "schedule": "0 * * * *", "mode": "full", "retentionDays": 35}


def readme_steps():
    """The README's statements, [(tag, sql)], in the order they have in the text. Each exactly once."""
    found = re.findall(r"^-- BEGIN (expiry-[a-z]+)\n(.*?)\n-- END \1$", README, re.S | re.M)
    if sorted(t for t, _ in found) != sorted(STEPS):
        raise SystemExit(f"FAIL  the README does not hold each of {STEPS} exactly once: {[t for t, _ in found]}")
    return [(t, q.replace("default.", DB + ".").replace("'default'", f"'{DB}'").replace("<days>", str(NEW))) for t, q in found]


def ddl(days):
    """krateo_audit as the schema applier creates it, with this retention period."""
    text = (ROOT / "charts/krateo-observability/files/clickhouse-schema.yaml").read_text()
    q = text.split("\n- name: table-krateo_audit\n", 1)[1].split("\n- name:", 1)[0].split("  query: |\n", 1)[1]
    q = "\n".join(x for x in q.splitlines() if not x.startswith("#"))
    out = q.replace("`default`.`krateo_audit`", f"`{DB}`.`krateo_audit`").replace("{{ .auditTtlDays }}", str(days))
    if out.count(f"toIntervalDay({days})") != 1 or "{{" in out or f"`{DB}`" not in out:
        raise SystemExit("FAIL  the table's statement in clickhouse-schema.yaml is not what this test expects")
    return out


def table(days):
    L.ch(f"DROP TABLE IF EXISTS {DB}.krateo_audit SYNC")
    L.ch(ddl(days))


def put(tag, age, n=20):
    """n rows of one day (noon UTC, `age` days ago), so that a day is never cut by midnight."""
    L.ch(f"INSERT INTO {DB}.krateo_audit (Timestamp, TraceId, ServiceName, Body) SELECT toDateTime64(toStartOfDay(now('UTC')) - INTERVAL {age} DAY + INTERVAL 12 HOUR, 9) + toIntervalSecond(number), "
         f"lower(hex(rand64())), 'audit', concat('{tag}-', toString(number)) FROM numbers({n})")


def tags():
    """{tag: rows}. An error stops the test: it must never compare as equal."""
    rows = L.ch(f"SELECT splitByChar('-', Body)[1], count() FROM {DB}.krateo_audit GROUP BY 1")
    return {a: int(b) for a, b in (x.split("\t") for x in rows.splitlines())}


def until(fn, secs):
    for _ in range(secs):
        if fn():
            return True
        time.sleep(1)
    return False


def dates():
    """The README's question about old dates: "<parts with an old date>\\t<parts>"."""
    return L.ch(dict(readme_steps())["expiry-check"])


def run_step(tag, sql):
    """One step of the README. The two questions are waited for or judged, as the README says."""
    if tag == "expiry-wait":
        ok(until(lambda: L.ch(sql) == "0", 180), "README step: the renewal has ended (unfinished changes: 0)", L.ch(f"SELECT latest_fail_reason FROM system.mutations WHERE database = '{DB}'"))
    elif tag == "expiry-check":
        old, parts = (int(x) for x in L.ch(sql).split("\t"))
        ok(old == 0 and parts > 0, f"README step: no part carries an old date ({parts} parts)", (old, parts))
    else:
        for q in sql.split(";"):
            got = L.ch(q)
            if tag == "expiry-renew" and "START MERGES" in q:      # an ordinary merge that comes before the renewal, forced: with expiry held it must not remove a row
                L.ch(f"OPTIMIZE TABLE {DB}.krateo_audit FINAL")
                ok(until(lambda: dates().split("\t")[1] == "5", 60), "the forced merge took place: 5 parts, one a day", dates())
                ok(tags() == {f"age{a}": 20 for a in AGES}, "ordinary merges before the renewal, while expiry is held, remove nothing", tags())
                ok(dates() == "5\t5", "and the merged parts still carry the old dates, so the renewal is still needed", dates())
            if tag == "expiry-restore":
                ok("RESTORED" in got, "README step: the restore says RESTORED", got)


def backup(docs):
    rc, outs, line = L.run(docs, "audit")
    if not ok(rc == 0 and line and line["result"] == "success", "a full backup by the chart's own run", (rc, line, [o[2][-300:] for o in outs])):
        raise SystemExit(1)
    return f"{L.endpoint}/{L.bucket}/pre/audit/{line['backup_id']}/{line['backup_id']}"


try:
    steps = readme_steps()
    ok([t for t, _ in steps] == list(STEPS), "the README has the steps in the order that keeps the rows: hold, restore, renew, wait, ask, start", [t for t, _ in steps])
    sql = dict(steps)
    L.start()
    key, secret, _ = L.make_user("ro", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"])
    from_backup = lambda q, url: q.replace("<url>", url).replace("<read key>", key).replace("<read secret>", secret)
    L.ch(f"CREATE DATABASE {DB} ENGINE = Replicated('/clickhouse/databases/{DB}', '{{shard}}', '{{replica}}')")
    docs = L.render(L.sets_values([SET]))

    # ---- the backup: made while the table kept 365 days, before the two oldest days were over (expiry is held while they are written)
    table(OLD)
    for q in sql["expiry-hold"].split(";"):
        L.ch(q)
    for age in AGES:
        for _ in range(2):      # two parts a day: the merges that start before the expiry then have something to do
            put(f"age{age}", age, 10)
    want = {f"age{a}": 20 for a in AGES}
    ok(tags() == want, "the source holds the five days", tags())
    n_old, n_parts = L.ch(sql["expiry-check"]).split("\t")
    ok(n_old == n_parts == "10", "CONTROL the README's question counts every part of a 365-day table as old", (n_old, n_parts))
    url = backup(docs)

    # ---- 1. the README's order
    table(NEW)
    for tag, q in steps:
        run_step(tag, from_backup(q, url))
        if tag == "expiry-restore":
            ok(tags() == want, "after the restore every row of the backup is there", tags())
            ok(dates() == "10\t10", "and all 10 restored parts carry the old date, although the table says 732 days", dates())
    put("over", NEW + 10)
    ok(until(lambda: "over" not in tags(), 300), "CONTROL expiry runs: a day older than 732 days is removed", tags())
    L.ch(f"OPTIMIZE TABLE {DB}.krateo_audit FINAL")
    ok(tags() == want, "THE README'S ORDER keeps every row of the backup, after expiry has run", tags())

    # ---- 3. a backup made after the renewal
    url_new = backup(docs)
    table(NEW)
    for tag in ("expiry-hold", "expiry-restore"):
        run_step(tag, from_backup(sql[tag], url_new))
    ok(tags() == want and L.ch(sql["expiry-check"]).split("\t")[0] == "0", "a backup made after the renewal: the restored parts carry the new dates", (tags(), L.ch(sql["expiry-check"])))

    # ---- 2. CONTROL: the same restore without the renewal
    table(NEW)
    for tag in ("expiry-hold", "expiry-restore"):
        run_step(tag, from_backup(sql[tag], url))
    L.ch(f"SYSTEM START MERGES {DB}.krateo_audit")
    L.ch(f"SYSTEM START TTL MERGES {DB}.krateo_audit")
    gone = until(lambda: not {"age400", "age370"} & set(tags()), 300)
    ok(gone and tags() == {f"age{a}": 20 for a in (360, 100, 3)}, "CONTROL without the renewal the days between the two periods are removed: the order matters", tags())
    ok(f"toIntervalDay({NEW})" in L.ch(f"SHOW CREATE TABLE {DB}.krateo_audit FORMAT TSVRaw"), "CONTROL although the table's definition says 732 days")

    # ---- 4. no table there
    L.ch(f"DROP TABLE {DB}.krateo_audit SYNC")
    got = L.ch(from_backup(sql["expiry-restore"], url).split(" SETTINGS ")[0])
    made = L.ch(f"SHOW CREATE TABLE {DB}.krateo_audit FORMAT TSVRaw")
    ok("RESTORED" in got and f"toIntervalDay({OLD})" in made, "RESTORE without a table makes it with the retention period of the backup", (got, made[-300:]))
finally:
    L.stop()
print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}", flush=True)
sys.exit(1 if ok.fails else 0)
