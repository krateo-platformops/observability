#!/usr/bin/env python3
"""The Audit page's prepared table (docs/audit-page-table.md), made by the schema applier, on the pinned ClickHouse, with this checkout's rendered
users, schema and alerts.

What it holds:
  1. Render: the page's steps exist, in order, only with auditPage.enabled; each names the login page_ddl (file <n>-<step>.login) and has a guard that
     is a SELECT; the two fills carry their `each` query; auditPage.read source renders the way back (no refreshable views, no fill, no switch);
     the Job and CronJob carry PAGE_DDL_USER and PAGE_DDL_PASSWORD only with the page; chart_ddl has NO right on krateo_audit; the three alerts exist
     with the page and are gone without it; the doc exists and names the alerts and the values.
  2. A real server (the render's users and schema, run by the Job's own script):
       - the first apply on an empty krateo_audit makes everything; the page's view reads krateo_audit (the way it did before the table);
       - the moment the table is new and empty: the page's objects are dropped on a server that holds days of audit records, the applier fills the
         newest days (newest first, idempotent), starts the two refreshable views AFTER the fill, fills the older days, and the table equals the
         source row for row (EXCEPT both ways) with duplicates kept (identical keyless records have distinct row numbers);
       - after three clean checks the next apply switches the view to the table (read auto); until then it reads krateo_audit;
       - a new record reaches the page within a few refresh intervals; a late record (three days old) is healed by the refresh; nothing is copied twice;
       - a run against a complete schema issues no DDL; read source puts the view back and read auto switches again;
       - rights: the portal's login reads the view and page_check and not the table; page_ddl cannot DROP (but the page's view, which CREATE OR REPLACE VIEW needs), TRUNCATE, ALTER DELETE or read other tables;
         chart_ddl cannot read krateo_audit; the two definers read and write exactly what they were given;
       - the three alert conditions, as rendered, are quiet when healthy and fire when the check stops, when the table holds more than the source and
         when the feed stops.
Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/audit-page-table-docker.py [repo-root]     (--render-only: step 1 only, no docker; --self-test: no docker, no helm)
Exit 0 = every check passed, 1 = at least one did not."""
import datetime as dt
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import yaml

CHART = "charts/krateo-observability"
DOC = "docs/audit-page-table.md"
ALERTS = ("sre-audit-page-table-behind", "sre-audit-page-table-doubled", "sre-audit-page-check-stopped")
EVERY = 10  # auditPage.refreshSeconds in the server part: ten runs of the check are 100 s

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def info(msg):
    print("     " + msg, flush=True)


def load_billing(root):
    spec = importlib.util.spec_from_file_location("billing_views_docker", str(root / "tests" / "billing-views-docker.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def self_test():
    ok = True

    def t(name, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + name)
        ok &= bool(cond)
    t("the three alerts are named", len(ALERTS) == 3 and all(a.startswith("sre-audit-page-") for a in ALERTS))
    t("a day key is a date", bool(re.match(r"^\d{4}-\d{2}-\d{2}$", "2026-12-25")))
    return 0 if ok else 1


# --- 1: the render ---------------------------------------------------------------------------------------------------

def steps(cm):
    d = cm["data"]
    return [{"key": k[:-len(".guard.sql")], "name": re.sub(r"^\d+-", "", k[:-len(".guard.sql")]), "guard": d[k], "query": d[k[:-len(".guard.sql")] + ".sql"],
             "login": d.get(k[:-len(".guard.sql")] + ".login"), "each": d.get(k[:-len(".guard.sql")] + ".each.sql")}
            for k in sorted(d) if k.endswith(".guard.sql")]


def page_steps(sts):
    return [s for s in sts if s["login"] == "page_ddl"]


def check_render(B, root, docs, docs_off, docs_src):
    cm = B.schema_cm(docs)
    sts = steps(cm)
    names = [s["name"] for s in page_steps(sts)]
    want = ["table-krateo_audit_page_data", "table-page_check", "view-krateo_audit_page-source", "backfill-recent", "view-rv_page-create",
            "view-rv_page-modify-query", "view-rv_page-modify-refresh", "view-rv_page-comment", "view-rv_check-create", "view-rv_check-modify-query",
            "view-rv_check-modify-refresh", "view-rv_check-comment", "backfill-depth", "view-krateo_audit_page-table"]
    check(names == want, f"read auto: the page's steps, in this order: {want} (got {names})")
    check(all(re.match(r"SELECT ", s["guard"]) for s in sts), "every step's guard is a SELECT")
    check(all(s["login"] in (None, "page_ddl") for s in sts), "no step names another login than page_ddl")
    check([s["name"] for s in sts if s["each"]] == ["backfill-recent", "backfill-depth"], "exactly the two fills have an `each` query")
    for s in sts:
        if s["each"]:
            check("@DAY@" in s["query"] and "NOT IN (SELECT c_hash, c_rn FROM default.krateo_audit_page_data" in s["query"],
                  f"{s['name']}: the statement is per day (@DAY@) and idempotent (a row already in the table is not copied again)")
            check(s["guard"].count("SELECT count() FROM (") >= 1 and ") > 0" in s["guard"], f"{s['name']}: the guard is 'the `each` query returns a day'")
    by = {s["name"]: s for s in sts}
    check("system.tables" in by["table-krateo_audit_page_data"]["guard"] and "= 0" in by["table-krateo_audit_page_data"]["guard"],
          "the table is created only when it does not exist (and krateo_audit does)")
    check("rv_page') = 0" in by["backfill-recent"]["guard"], "the first fill of the newest days runs only while rv_page does not exist (one writer)")
    check("Timestamp < now() - INTERVAL 2 MINUTE" in by["backfill-recent"]["each"], "the first fill compares rows older than two minutes (those on their way are not a difference)")
    rv = by["view-rv_page-create"]
    check(f"REFRESH EVERY {EVERY} SECOND APPEND TO default.krateo_audit_page_data" in rv["query"] and "DEFINER = `page_feed` SQL SECURITY DEFINER" in rv["query"]
          and "(SELECT count() FROM (" in rv["guard"], "rv_page: refreshable, APPEND, DEFINER page_feed, created only when the first fill is complete")
    check(f"REFRESH EVERY {EVERY} SECOND APPEND TO default.page_check" in by["view-rv_check-create"]["query"], "rv_check: refreshable, APPEND, writes page_check")
    sw = by["view-krateo_audit_page-table"]
    check("CREATE OR REPLACE VIEW default.krateo_audit_page DEFINER = `page_view` SQL SECURITY DEFINER" in sw["query"] and "FROM default.krateo_audit_page_data" in sw["query"]
          and "rv_page" in sw["guard"] and "rv_check" in sw["guard"] and "LIMIT 3" in sw["guard"] and "diff != 0" in sw["guard"]
          and "(SELECT count() FROM (" in sw["guard"], "the switch: atomic, definer page_view, only when both views exist, every day is filled and the newest 3 checks are clean")
    src = by["view-krateo_audit_page-source"]
    check("FROM default.krateo_audit\n" in src["query"] + "\n" and "krateo_audit_page_data" not in src["query"].split("AS\n", 1)[1], "the view starts over krateo_audit")
    check("krateo_audit_page_data" not in src["guard"], "the source view needs nothing but krateo_audit")
    # the cm of the other renders
    sts_src = steps(B.schema_cm(docs_src))
    names_src = [s["name"] for s in page_steps(sts_src)]
    check(names_src == ["table-krateo_audit_page_data", "table-page_check", "view-krateo_audit_page-back"],
          f"read source: tables and the view back over krateo_audit, no refresh views, no fill, no switch (got {names_src})")
    sts_off = steps(B.schema_cm(docs_off))
    check(not page_steps(sts_off) and not any(s["each"] for s in sts_off), "auditPage.enabled false: no page step at all")

    def job_env(dd):
        cmx = B.schema_cm(dd)
        job = next(x for x in dd if x["kind"] == "Job" and x["metadata"]["name"] == cmx["metadata"]["name"])
        return {e["name"]: e for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    e_on, e_off = job_env(docs), job_env(docs_off)
    ref = lambda e, n: ((e.get(n) or {}).get("valueFrom") or {}).get("secretKeyRef")
    check(ref(e_on, "PAGE_DDL_USER") == {"name": "clickhouse-page-ddl-credentials", "key": "username"}
          and ref(e_on, "PAGE_DDL_PASSWORD") == {"name": "clickhouse-page-ddl-credentials", "key": "password"}, "the Job's pod has page_ddl's user and password from its own Secret")
    check("PAGE_DDL_USER" not in e_off and "PAGE_DDL_PASSWORD" not in e_off, "without the page the pod does not carry page_ddl")
    check(ref(e_on, "CLICKHOUSE_PASSWORD") == {"name": "clickhouse-chart-ddl-credentials", "key": "password"}, "chart_ddl's login is the same as before")
    cj = next(x for x in docs if x["kind"] == "CronJob" and x["metadata"]["name"] == "krateo-observability-clickhouse-schema")
    cenv = {e["name"] for e in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    check({"PAGE_DDL_USER", "PAGE_DDL_PASSWORD"} <= cenv, "the CronJob's pod has them too (it does the switch)")
    chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
    users = chc["spec"]["settings"]["extraUsersConfig"]["users"]
    ddl = users["chart_ddl"]["grants"][0]["query"]
    sys.path.insert(0, str(root / "tests"))
    from clickhouse_users_expected import parse_grant
    check((parse_grant(ddl) or {}).get("default.krateo_audit") == {"CREATE TABLE"},
          "chart_ddl has no right on krateo_audit but CREATE TABLE (the page's steps use page_ddl)")
    alerts = {x["metadata"]["name"]: x for x in docs if x["kind"] == "Alert"}
    check(all(a in alerts for a in ALERTS), f"the three alerts are rendered with the page ({[a for a in ALERTS if a not in alerts]} missing)")
    check(not any(x["kind"] == "Alert" and x["metadata"]["name"] in ALERTS for x in docs_off), "and not without it")
    for a in ALERTS:
        w = (alerts.get(a) or {"spec": {}})["spec"].get("where", "")
        check("%PAGE_" not in w and "default.page_check" in w and "krateo_audit" not in w.replace("page_check", ""),
              f"{a}: the tokens are replaced and it reads page_check only")
    wc = alerts["sre-audit-page-check-stopped"]["spec"]["where"]
    check("INTERVAL 3600 SECOND" in wc and "%PAGE_FIRST_FILL" not in wc and f"> {10 * EVERY}" in wc,
          "sre-audit-page-check-stopped: %PAGE_FIRST_FILL_SECONDS% is 3600 at the default of 60 minutes, and the other token (ten intervals) too")
    for v in ("0", "1441", "-5"):
        r = subprocess.run(["helm", "template", "krateo-observability", str(root / B.CHART), "-n", "krateo-system", "--set", f"auditPage.firstFillMinutes={v}"],
                           capture_output=True, text=True)
        check(r.returncode != 0 and "firstFillMinutes" in r.stderr, f"auditPage.firstFillMinutes={v} is refused by the chart's schema")
    for v in ("1", "1440"):
        r = subprocess.run(["helm", "template", "krateo-observability", str(root / B.CHART), "-n", "krateo-system", "--set", f"auditPage.firstFillMinutes={v}"],
                           capture_output=True, text=True)
        check(r.returncode == 0 and f"INTERVAL {int(v) * 60} SECOND" in r.stdout and "%PAGE_FIRST_FILL" not in r.stdout,
              f"auditPage.firstFillMinutes={v} is accepted and replaces the token everywhere ({int(v) * 60} s)")
    doc = (root / DOC).read_text() if (root / DOC).exists() else ""
    check(all(a in doc for a in ALERTS) and "auditPage.read" in doc and "depthDays" in doc, f"{DOC} names the three alerts and the values")
    return alerts


# --- 2: a real server -------------------------------------------------------------------------------------------------

def row_json(ts, action, user, dup=0):
    return json.dumps({"Timestamp": ts, "ScopeName": "github.com/krateo-platformops/snowplow/audit", "TraceId": f"t{abs(hash((ts, action, user))) % 10**8:08d}" if not dup else "",
                       "LogAttributes": {"krateo.action": action, "user.name": user, "k8s.namespace.name": "ns-" + user[-1], "http.request.method": "GET",
                                         "krateo.audit.verb": "get"}})


def tsfmt(t):
    return t.strftime("%Y-%m-%d %H:%M:%S.%f") + "000"


def plant(srv, rows):
    ok, out = srv.cli("INSERT INTO default.krateo_audit FORMAT JSONEachRow", "default", "\n".join(rows) + "\n")
    return check(ok, f"{len(rows)} audit records planted ({'' if ok else out})")


def n(srv, sql, user="default"):
    return srv.s(sql, user)


def wait_until(fn, limit, step=3):
    t0 = time.time()
    while time.time() - t0 < limit:
        v = fn()
        if v:
            return round(time.time() - t0)
        time.sleep(step)
    return None


def equal_to_source(srv, upto="now() - INTERVAL 2 MINUTE"):
    """The table and krateo_audit hold the same rows (both ways, duplicates counted) for every record older than two minutes."""
    a = n(srv, f"SELECT count() FROM default.krateo_audit WHERE Timestamp < {upto}")
    b = n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE Timestamp < {upto}")
    x = n(srv, "SELECT count() FROM (SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'], LogAttributes['user.name'] FROM default.krateo_audit "
               f"WHERE Timestamp < {upto} EXCEPT SELECT Timestamp, ScopeName, TraceId, c_action, c_user_name FROM default.krateo_audit_page_data WHERE Timestamp < {upto})")
    y = n(srv, "SELECT count() FROM (SELECT Timestamp, ScopeName, TraceId, c_action, c_user_name FROM default.krateo_audit_page_data "
               f"WHERE Timestamp < {upto} EXCEPT SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'], LogAttributes['user.name'] FROM default.krateo_audit "
               f"WHERE Timestamp < {upto})")
    return a == b and x == "0" and y == "0", f"source {a}, table {b}, only in source {x}, only in table {y}"


def view_reads(srv):
    q = n(srv, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page'")
    if q.startswith("ERR") or not q:
        return "none"
    return "table" if "krateo_audit_page_data" in q else "source"


def mark(srv):
    """The server's own clock, in microseconds, taken right before the apply under test: the DDL of an EARLIER apply is older than this, however
    close in time (a whole-second clock from this process counted the first apply's DDL into the same second)."""
    return srv.s("SELECT toString(now64(6))")


def ddl_since(srv, t):
    srv.s("SYSTEM FLUSH LOGS")
    return srv.s(f"SELECT count() FROM system.query_log WHERE user IN ('chart_ddl', 'page_ddl') AND type = 'QueryFinish' "
                 f"AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') AND event_time_microseconds >= toDateTime64('{t}', 6)")


def ddl_what(srv, t):
    """The statements counted by ddl_since (kind, user and the first 120 characters), for the line of a red check."""
    srv.s("SYSTEM FLUSH LOGS")
    out = srv.s(f"SELECT concat(query_kind, ' ', user, ': ', substring(replaceRegexpAll(query, '[[:space:]]+', ' '), 1, 120)) FROM system.query_log WHERE user IN ('chart_ddl', 'page_ddl') "
                f"AND type = 'QueryFinish' AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') AND event_time_microseconds >= toDateTime64('{t}', 6) "
                f"ORDER BY event_time_microseconds LIMIT 6")
    return " | ".join(out.splitlines())


def no_ddl(srv, t, rc, label):
    n_ = ddl_since(srv, t)
    check(rc == 0 and n_ == "0", f"{label} (rc {rc}, DDL {n_}" + (f": {ddl_what(srv, t)}" if n_ != "0" else "") + ")")


OLD_COL = "LogAttributes['user.name'] AS c_user_name"


def changed_view(cm, steps_with, old, new, stub=False, query_key=None):
    """The schema ConfigMap as a later chart version would render it when one view's SELECT differs: in the steps whose key contains `steps_with`
    the chart marker is new and `old` (a text of the SELECT) is replaced by `new` in the CREATE and MODIFY QUERY statements (for a replace-view step:
    in its one statement). stub=True empties the MODIFY QUERY step (the control: an applier without MODIFY QUERY)."""
    d = dict(cm["data"])
    keys = [k for k in d if steps_with in k]
    check(bool(keys), f"the test finds the steps of {steps_with}")
    old_marker = re.search(r"chart-ddl:[0-9a-f]{16}", " ".join(d[k] for k in keys if k.endswith(".sql") and not k.endswith(".guard.sql"))).group(0)
    new_marker = "chart-ddl:" + hashlib.sha256((old_marker + new).encode()).hexdigest()[:16]
    for k in keys:
        v = d[k].replace(old_marker, new_marker)
        if k.endswith("-create.sql") or k.endswith("-modify-query.sql") or (query_key and k.endswith(query_key)):
            check(old in v, f"the test finds its text in {k}")
            v = v.replace(old, new, 1)
        if stub and k.endswith("-modify-query.sql"):
            v = "SELECT 1"
        d[k] = v
    return dict(cm, data=d)


def changed_select(cm, expr, stub=False):
    return changed_view(cm, "-view-rv_page-", OLD_COL, f"{expr} AS c_user_name", stub)


KEEPER_XML = """<clickhouse>
  <keeper_server>
    <tcp_port>9181</tcp_port>
    <server_id>1</server_id>
    <log_storage_path>/var/lib/clickhouse/coordination/log</log_storage_path>
    <snapshot_storage_path>/var/lib/clickhouse/coordination/snapshots</snapshot_storage_path>
    <coordination_settings><operation_timeout_ms>10000</operation_timeout_ms><session_timeout_ms>30000</session_timeout_ms></coordination_settings>
    <raft_configuration><server><id>1</id><hostname>localhost</hostname><port>9234</port></server></raft_configuration>
  </keeper_server>
  <zookeeper><node><host>localhost</host><port>9181</port></node></zookeeper>
  <macros><shard>01</shard><replica>r1</replica></macros>
</clickhouse>
"""


def make_replicated(srv):
    """AUDIT_PAGE_REPLICATED=1: the platform's `default` database is Replicated (a Keeper behind it). Give the test server an embedded Keeper and make
    `default` a Replicated database before anything is applied, so that the refreshable views, CREATE OR REPLACE VIEW and the DDL of the steps are
    proved on the engine they meet in a cluster."""
    import tempfile
    d = tempfile.mkdtemp(prefix="ch-keeper-")
    f = os.path.join(d, "keeper.xml")
    with open(f, "w") as fh:
        fh.write(KEEPER_XML)
    os.chmod(f, 0o644)
    subprocess.run(["docker", "cp", f, f"{srv.name}:/etc/clickhouse-server/config.d/keeper.xml"], check=True, capture_output=True)
    os.unlink(f)
    os.rmdir(d)
    check(srv.restart(), "the server restarts with an embedded Keeper")
    p = subprocess.run(["docker", "exec", srv.name, "clickhouse-client", "--database", "system", "-q",
                        "DROP DATABASE default SYNC; CREATE DATABASE default ENGINE = Replicated('/clickhouse/databases/default', '{shard}', '{replica}')"],
                       capture_output=True, text=True)
    check(p.returncode == 0 and n(srv, "SELECT engine FROM system.databases WHERE name = 'default'") == "Replicated",
          f"`default` is a Replicated database ({p.stderr.strip()[:200] or 'ok'})")


def run_server(B, root, chc, cm, cm_src, cm_chg, alerts, where_fill1, where_fill1440):
    srv, files = B.start(chc)
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            return
        if os.environ.get("AUDIT_PAGE_REPLICATED"):
            make_replicated(srv)
        srv.load_schema(cm)
        rc, log = srv.apply()
        info(log.strip().splitlines()[-1] if log.strip() else "")
        check(rc == 0, "the first apply (empty krateo_audit) exits 0: every step applied")
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('krateo_audit_page_data', 'page_check', 'krateo_audit_page', 'rv_page', 'rv_check')") == "5",
              "the table, the check table, the view and the two refreshable views exist")
        check(view_reads(srv) == "source", "the page's view reads krateo_audit until the table is complete and checked")
        # --- the new-and-empty moment: days of records, the page's objects gone
        now = dt.datetime.utcnow()
        rows = []
        for day in range(0, 13):
            base = (now - dt.timedelta(days=day)).replace(hour=3, minute=0, second=0, microsecond=0)
            if day == 0:
                base = now - dt.timedelta(hours=3)
            for i in range(40):
                rows.append(row_json(tsfmt(base + dt.timedelta(seconds=7 * i)), "login" if i % 3 else "get", f"user{i % 7}"))
            for _ in range(5):  # five identical keyless records: one nanosecond, every value the same
                rows.append(row_json(tsfmt(base + dt.timedelta(seconds=500)), "dup", "userx", dup=1))
        plant(srv, rows)
        for s_ in ("DROP VIEW default.rv_page", "DROP VIEW default.rv_check", "DROP VIEW default.krateo_audit_page", "DROP TABLE default.krateo_audit_page_data SYNC",
                   "DROP TABLE default.page_check SYNC"):
            srv.s(s_)
        t0 = int(time.time())
        rc, log = srv.apply()
        info("; ".join(l.split("schema: ", 1)[-1] for l in log.splitlines() if "day " in l or "applied" in l)[:700])
        check(rc == 0, "the apply on a server that holds 13 days of records exits 0")
        days_log = [l for l in log.splitlines() if " filled in " in l]
        recent = [l for l in days_log if "backfill-recent" in l]
        deep = [l for l in days_log if "backfill-depth" in l]
        check(len(recent) >= 8 and len(deep) >= 3, f"the newest days and the older days were filled one per INSERT ({len(recent)} + {len(deep)})")
        check(recent and recent[0].split("day ")[1].startswith(now.strftime("%Y-%m-%d")), "newest day first")
        order = [l for l in log.splitlines() if "applied" in l or "filled" in l]
        pos = lambda pat: next((i for i, l in enumerate(order) if pat in l), -1)
        check(pos("backfill-recent") < pos("view-rv_page-create") < pos("backfill-depth"), "the fill of the newest days is done before rv_page starts; the older days after it")
        ok, msg = equal_to_source(srv)
        check(ok, f"the table equals the source row for row: {msg}")
        check(n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'dup'") == "65"
              and n(srv, "SELECT count() FROM (SELECT c_hash FROM default.krateo_audit_page_data WHERE c_action = 'dup' GROUP BY c_hash HAVING uniqExact(c_rn) != count())") == "0",
              "the 65 identical keyless records (13 days of 5) are all in the table, each with its own row number")
        check(view_reads(srv) == "source", "still reading krateo_audit: no check has run yet")
        # --- the checks, then the switch
        got = wait_until(lambda: int(n(srv, "SELECT count(DISTINCT checked_at) FROM default.page_check") or 0) >= 4, 120)
        check(got is not None, f"page_check collects checks ({got} s)")
        check(n(srv, "SELECT count() FROM default.page_check WHERE diff != 0") == "0", "no day differs in any check")
        srv.s("SELECT 1")
        rc, log = srv.apply()
        check(rc == 0 and view_reads(srv) == "table", f"the next apply switches the view to the table (rc {rc}, reads {view_reads(srv)})")
        if os.environ.get("AUDIT_PAGE_STOP_AFTER") == "switch":  # the planted-fault run (a chart without DROP VIEW) only needs to get this far
            return
        ok, msg = equal_to_source(srv)
        a = n(srv, "SELECT count() FROM default.krateo_audit_page WHERE Timestamp < now() - INTERVAL 2 MINUTE")
        check(ok and a == n(srv, "SELECT count() FROM default.krateo_audit WHERE Timestamp < now() - INTERVAL 2 MINUTE"), f"the view gives the source's count ({a}); {msg}")
        # --- a new record, a late record
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), "fresh", "userz")])
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'fresh'") == "1", 4 * EVERY + 10)
        check(got is not None, f"a new record reaches the page ({got} s, refresh every {EVERY} s)")
        late = [row_json(tsfmt(dt.datetime.utcnow() - dt.timedelta(days=3, minutes=i)), "late", "userq") for i in range(20)]
        plant(srv, late)
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'late'") == "20", 240)
        check(got is not None, f"20 late records (three days old) are healed by the refresh ({got} s)")
        time.sleep(3 * EVERY)
        check(n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action IN ('late', 'fresh')") == "21", "nothing is copied twice (21 rows, 21 records)")
        # --- steady state: no DDL; the way back and forth
        t1 = mark(srv)
        rc, log = srv.apply()
        no_ddl(srv, t1, rc, "a run against a complete schema issues no DDL")
        srv.load_schema(cm_src)
        rc, log = srv.apply()
        check(rc == 0 and view_reads(srv) == "source", f"read source: the view reads krateo_audit again (rc {rc}, reads {view_reads(srv)})")
        check(n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action IN ('late', 'fresh')") == "21", "the page still answers, the same")
        srv.load_schema(cm)
        rc, log = srv.apply()
        check(rc == 0 and view_reads(srv) == "table", f"read auto again: the view reads the table (rc {rc}, reads {view_reads(srv)})")
        # --- a changed definition of the two refreshable views, on this database (on a Replicated one with AUDIT_PAGE_REPLICATED=1): the first chart
        #     change after the first release needs MODIFY QUERY and MODIFY REFRESH on views that already run. Forward, then back; the feed never stops.
        for label, cm_x, every in (("longer interval", cm_chg, EVERY + 5), ("the original interval", cm, EVERY)):
            srv.load_schema(cm_x)
            t2 = int(time.time())
            rc, log = srv.apply()
            if rc != 0:
                info("; ".join(l[:300] for l in log.splitlines() if "rror" in l or "Code:" in l or "DB::Exception" in l)[:1500])
            check(rc == 0, f"{label}: the apply with a changed definition of rv_page and rv_check exits 0")
            for v in ("rv_page", "rv_check"):
                q = n(srv, f"SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = '{v}'")
                check(f"EVERY {every} SECOND" in q, f"{label}: {v} refreshes every {every} s (changed in place)")
            check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('rv_page', 'rv_check') AND comment LIKE 'chart-ddl:%'") == "2", f"{label}: both views carry the new marker")
            check(view_reads(srv) == "table", f"{label}: the page's view still reads the table")
            tag = "chg" + str(every)
            plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), tag, "userz")])
            got = wait_until(lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page WHERE c_action = '{tag}'") == "1", 4 * every + 20)
            check(got is not None, f"{label}: a new record reaches the page through the changed view ({got} s)")
            t3 = mark(srv)
            rc, log = srv.apply()
            no_ddl(srv, t3, rc, f"{label}: the next apply issues no DDL")
        time.sleep(2 * EVERY)
        check(n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action LIKE 'chg%'") == "2", "after both changes nothing is copied twice")
        # --- the SELECT itself differs (not only the interval): one column computed differently. A record from before keeps the old value, a record
        #     after the change carries the new one; then the way back; then the control, an applier without MODIFY QUERY, where the new value must NOT appear.
        user_of = lambda tag: n(srv, f"SELECT c_user_name FROM default.krateo_audit_page WHERE c_action = '{tag}'")
        steps_ = (("select changed", changed_select(cm, "upper(LogAttributes['user.name'])"), "sel1", "USERZ", True),
                  ("select changed back", cm, "sel2", "userz", True),
                  ("CONTROL, no MODIFY QUERY in the applier", changed_select(cm, "concat('x-', LogAttributes['user.name'])", stub=True), "sel3", "x-userz", False),
                  ("control undone", cm, "sel4", "userz", True))
        for label, cm_x, tag, want, expect in steps_:
            before = user_of("chg%d" % EVERY)
            srv.load_schema(cm_x)
            rc, log = srv.apply()
            if rc != 0:
                info("; ".join(l[:300] for l in log.splitlines() if "rror" in l or "Code:" in l or "DB::Exception" in l)[:1500])
            check(rc == 0, f"{label}: the apply exits 0")
            plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), tag, "userz")])
            got = wait_until(lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page WHERE c_action = '{tag}'") == "1", 4 * EVERY + 20)
            check(got is not None, f"{label}: the new record reaches the page ({got} s)")
            if expect:
                check(user_of(tag) == want, f"{label}: the record after the change carries {want!r} (got {user_of(tag)!r})")
            else:
                check(user_of(tag) != want, f"{label}: without MODIFY QUERY the new value does NOT appear (got {user_of(tag)!r}); the check above can be red")
            check(user_of("chg%d" % EVERY) == before, f"{label}: a record from before keeps its value ({before!r})")
            t4 = mark(srv)
            rc, log = srv.apply()
            no_ddl(srv, t4, rc, f"{label}: the next apply issues no DDL")
        time.sleep(2 * EVERY)
        check(n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action LIKE 'sel%'") == "4", "four planted records, four rows")
        check(n(srv, "SELECT count() FROM (SELECT c_hash, c_rn FROM default.krateo_audit_page_data GROUP BY c_hash, c_rn HAVING count() > 1)") == "0", "no row twice after the changes")
        check(user_of("sel1") == "USERZ", "the record planted under the changed SELECT keeps its value after the way back")
        # --- the other two definitions: rv_check's SELECT (visible in its definition), the page's view (visible in the rows); a control for rv_check
        def apply_with(label, cm_x):
            srv.load_schema(cm_x)
            rc_, log_ = srv.apply()
            if rc_ != 0:
                info("; ".join(l[:300] for l in log_.splitlines() if "last answer" in l or "rror" in l or "Code:" in l)[:1500])
            check(rc_ == 0, f"{label}: the apply exits 0")
            t_ = mark(srv)
            rc_, _ = srv.apply()
            no_ddl(srv, t_, rc_, f"{label}: the next apply issues no DDL")
        view_sql = lambda v: n(srv, f"SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = '{v}'")
        chk_old, chk_new = "now() AS checked_at", "greatest(now(), toDateTime(0)) AS checked_at"
        apply_with("rv_check changed", changed_view(cm, "-view-rv_check-", chk_old, chk_new))
        check("greatest(" in view_sql("rv_check"), "rv_check: its SELECT was changed in place (MODIFY QUERY)")
        apply_with("rv_check back", cm)
        check("greatest(" not in view_sql("rv_check"), "rv_check: and changed back")
        apply_with("CONTROL rv_check, no MODIFY QUERY", changed_view(cm, "-view-rv_check-", chk_old, "greatest(now(), toDateTime(1)) AS checked_at", stub=True))
        check("toDateTime(1)" not in view_sql("rv_check"), "rv_check: without MODIFY QUERY the new SELECT does NOT appear (the check above can be red)")
        apply_with("control undone", cm)
        pv_old, pv_new = "c_user_name,", "upper(c_user_name) AS c_user_name,"
        apply_with("the page's view changed", changed_view(cm, "-view-krateo_audit_page-table", pv_old, pv_new, query_key="-table.sql"))
        check(user_of("sel2") == "USERZ" and view_reads(srv) == "table", f"the page's view: replaced by CREATE OR REPLACE VIEW as page_ddl; an old row now reads {user_of('sel2')!r}")
        apply_with("the page's view back", cm)
        check(user_of("sel2") == "userz", "the page's view: and replaced back")
        # --- page_ddl may drop the page's view, only that one; the next run makes it again
        r = srv.cli("DROP VIEW default.krateo_audit_page", "page_ddl")
        check(r[0], f"page_ddl may DROP VIEW krateo_audit_page ({r[1]})")
        gone = n(srv, "SELECT count() FROM default.krateo_audit_page")
        check(not gone.isdigit(), f"while the view is gone the page's statements fail ({gone[:60]})")
        rc, log = srv.apply()
        check(rc == 0 and view_reads(srv) == "table", f"the next run creates the view again and switches it back (rc {rc}, reads {view_reads(srv)})")
        srv.s("CREATE TABLE IF NOT EXISTS default.krateo_audit_worm (x UInt8) ENGINE = MergeTree ORDER BY x")
        # --- rights
        sn = lambda sql, who: srv.cli(sql, who)
        r = sn("SELECT count() FROM default.krateo_audit_page", "snowplow_reader")
        check(r[0], f"snowplow_reader reads the view ({r[1]})")
        r = sn("SELECT count() FROM default.page_check", "snowplow_reader")
        check(r[0], "snowplow_reader reads page_check")
        for sql, what in (("SELECT count() FROM default.krateo_audit_page_data", "the table behind the view"), ("INSERT INTO default.page_check (checked_at) VALUES (now())", "INSERT into page_check")):
            r = sn(sql, "snowplow_reader")
            check(r[0] is False and r[1] in ("497", "164"), f"snowplow_reader: refused ({r[1]}): {what}")
        check(sn("SELECT count() FROM default.krateo_audit", "snowplow_reader")[0], "snowplow_reader still reads krateo_audit (the portal's way back)")
        r = sn("SELECT count() FROM default.krateo_audit", "chart_ddl")
        check(r[0] is False and r[1] == "497", f"chart_ddl cannot read krateo_audit ({r[1]})")
        for sql, what in (("DROP TABLE default.krateo_audit_page_data", "DROP TABLE"), ("DROP VIEW default.rv_page", "DROP VIEW"), ("DROP VIEW default.rv_check", "DROP VIEW rv_check"), ("DROP TABLE default.krateo_audit", "DROP TABLE krateo_audit"),
                          ("DROP TABLE default.krateo_audit_worm", "DROP TABLE krateo_audit_worm"), ("DROP TABLE default.page_check", "DROP TABLE page_check"),
                          ("DROP VIEW default.krateo_audit_page_data", "DROP VIEW on the table behind the view"), ("TRUNCATE TABLE default.page_check", "TRUNCATE"),
                          ("ALTER TABLE default.krateo_audit_page_data DELETE WHERE 1", "ALTER DELETE"), ("SELECT count() FROM default.otel_logs", "SELECT on otel_logs"),
                          ("INSERT INTO default.krateo_audit (Timestamp) VALUES (now())", "INSERT into krateo_audit"), ("CREATE TABLE default.zzz (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE another table"),
                          ("CREATE USER evil", "CREATE USER"), ("SYSTEM STOP VIEW default.rv_page", "SYSTEM STOP VIEW")):
            if what == "DROP VIEW on the table behind the view":
                # ClickHouse answers 80 (wrong kind of object) before it looks at rights: a refusal, but no proof about rights. Accepted for this one line,
                # with the proof that matters: the table is still there with the same rows. The general list below stays 497 or 164.
                rows0 = n(srv, "SELECT count() FROM default.krateo_audit_page_data")
                r = sn(sql, "page_ddl")
                rows1 = n(srv, "SELECT count() FROM default.krateo_audit_page_data")
                there = n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page_data' AND engine = 'MergeTree'")
                check(r[0] is False and r[1] in ("497", "164", "80") and there == "1" and rows0 == rows1 and rows0 not in ("", "0"),
                      f"page_ddl: refused ({r[1]}): {what}; the table is still there with the same rows ({rows0} then {rows1})")
                continue
            r = sn(sql, "page_ddl")
            check(r[0] is False and r[1] in ("497", "164"), f"page_ddl: refused ({r[1]}): {what}")
        for who, allowed in (("page_feed", ("SELECT count() FROM default.krateo_audit", "INSERT INTO default.page_check (checked_at) VALUES (now())")),
                             ("page_view", ("SELECT count() FROM default.krateo_audit", "SELECT count() FROM default.krateo_audit_page_data"))):
            for sql in allowed:
                if sql.startswith("INSERT"):
                    continue  # (a stray row in page_check would be read by the alert proof below)
                check(sn(sql, who)[0], f"{who}: {sql[:70]}")
            for sql in ("SELECT count() FROM default.otel_logs", "DROP TABLE default.page_check", "INSERT INTO default.krateo_audit (Timestamp) VALUES (now())"):
                r = sn(sql, who)
                check(r[0] is False and r[1] in ("497", "164"), f"{who}: refused ({r[1]}): {sql[:60]}")
        r = srv.cli("SELECT 1", "page_feed", None)
        check(r == (True, "1"), "page_feed logs in from inside the server only (it is a definer)")
        # --- alerts, as rendered
        srv.s("INSERT INTO default.otel_logs (Timestamp, ServiceName, Body) VALUES (now(), 'x', 'row')")
        fire = {}
        for name in ALERTS:
            fire[name] = lambda name=name: n(srv, f"SELECT count() FROM default.otel_logs WHERE {alerts[name]['spec']['where']}", "hyperdx")
        check(all(fire[a]() == "0" for a in ALERTS), f"healthy: the three alerts are quiet ({[fire[a]() for a in ALERTS]})")
        srv.s("SYSTEM STOP VIEW default.rv_check")
        got = wait_until(lambda: fire["sre-audit-page-check-stopped"]() != "0", 12 * EVERY + 90, 5)
        check(got is not None, f"the check stopped: sre-audit-page-check-stopped fires after {got} s")
        srv.s("SYSTEM START VIEW default.rv_check")
        got = wait_until(lambda: fire["sre-audit-page-check-stopped"]() == "0", 60, 3)
        check(got is not None, f"the check started again: quiet after {got} s")
        # --- sre-audit-page-check-stopped before the first check: an empty page_check is quiet while the table is younger than auditPage.firstFillMinutes. The age is real:
        #     one render with a limit of 1 minute (the table is made older than that first, by the server's clock) and one with 1440 minutes.
        w_old, w_young = where_fill1, where_fill1440
        def wfire(w, user="hyperdx"):
            return n(srv, f"SELECT count() FROM default.otel_logs WHERE {w}", user)
        age_sql = "SELECT dateDiff('second', metadata_modification_time, now()) FROM system.tables WHERE database = 'default' AND name = 'page_check'"
        got = wait_until(lambda: (lambda v: v.isdigit() and int(v) >= 70)(n(srv, age_sql)), 150, 5)
        check(got is not None, f"page_check is older than the 1 minute limit of the test ({n(srv, age_sql)} s by the server's clock)")
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'page_check'", "hyperdx") == "1",
              "control: the login of the alerts (hyperdx) sees page_check in system.tables")
        srv.s("SYSTEM STOP VIEW default.rv_check")
        srv.s("TRUNCATE TABLE default.page_check")
        empty = n(srv, "SELECT count() FROM default.page_check")
        if check(empty == "0", f"page_check is empty for the cases ({empty})"):
            check(wfire(w_young) == "0", "page_check empty, table younger than the limit (1440 minutes): quiet")
            check(wfire(w_old) != "0", f"page_check empty, table older than the limit (1 minute): fires")
            hidden = w_young.replace("name = 'page_check'", "name = 'page_check_not_there'")
            check(hidden != w_young and wfire(hidden) != "0",
                  "page_check empty and the table NOT seen in system.tables (as if the login could not see it): fires, an unreadable table never reads as young")
            srv.s("INSERT INTO default.page_check (checked_at, d, source_rows, page_rows, diff) VALUES (now(), today(), 1, 1, 0)")
            check(wfire(w_old) == "0" and wfire(w_young) == "0", "a fresh check is there (table older than the limit): quiet")
            srv.s("TRUNCATE TABLE default.page_check")
            srv.s("INSERT INTO default.page_check (checked_at, d, source_rows, page_rows, diff) VALUES (now() - INTERVAL 1000 SECOND, today(), 1, 1, 0)")
            check(wfire(w_old) != "0" and wfire(w_young) != "0", "the newest check is 1000 s old (ten intervals are 100 s): fires, whatever the first-fill limit says")
        srv.s("TRUNCATE TABLE default.page_check")
        srv.s("SYSTEM START VIEW default.rv_check")
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.page_check") not in ("0",) and fire["sre-audit-page-check-stopped"]() == "0", 12 * EVERY + 30, 3)
        check(got is not None, f"the check started again: a check is in page_check and the alert is quiet after {got} s")
        srv.s("SYSTEM STOP VIEW default.rv_page")
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow() - dt.timedelta(hours=5, minutes=i)), "gap", "userg") for i in range(10)])
        got = wait_until(lambda: fire["sre-audit-page-table-behind"]() != "0", 12 * EVERY + 150, 5)
        check(got is not None, f"the feed stopped: sre-audit-page-table-behind fires after {got} s")
        srv.s("SYSTEM START VIEW default.rv_page")
        got = wait_until(lambda: fire["sre-audit-page-table-behind"]() == "0", 240, 5)
        check(got is not None, f"the feed started again: it catches up and the alert is quiet after {got} s")
        # --- rows copied twice. The check (rv_check) compares the newest eight days only, so the two cases pin the limit down: first five double rows in a day OLDER
        #     than eight days (the alert must stay quiet: a documented limit, not chance), then in a named day INSIDE the window (it must fire). The planted state is read back
        #     before waiting; a day that does not hold what the case needs makes the case NOT JUDGED (a failure with that word), never a quiet pass.
        def doubled_case(label, lo, hi, expect_fire):
            day = n(srv, f"SELECT toString(d) FROM (SELECT toDate(Timestamp) AS d, count() AS c FROM default.krateo_audit_page_data WHERE toDate(Timestamp) >= toDate(now()) - {lo} "
                         f"AND toDate(Timestamp) <= toDate(now()) - {hi} GROUP BY d HAVING c >= 5) ORDER BY d DESC LIMIT 1")
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", day or ""):
                check(False, f"{label}: NOT JUDGED, no day between {lo} and {hi} days back holds five rows in the table ({day!r})")
                return
            before = int(n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}'"))
            srv.s(f"INSERT INTO default.krateo_audit_page_data SELECT * FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}' ORDER BY Timestamp LIMIT 5")
            after = int(n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}'"))
            src = int(n(srv, f"SELECT count() FROM default.krateo_audit WHERE toDate(Timestamp) = '{day}'"))
            if not check(after == before + 5 and after == src + 5, f"{label}: day {day} holds {after} rows in the table (was {before}), the audit log {src}: exactly five too many"):
                return
            if expect_fire:
                got = wait_until(lambda: fire["sre-audit-page-table-doubled"]() != "0", 3 * EVERY + 20, 3)
                ok = check(got is not None, f"{label}: sre-audit-page-table-doubled fires after {got} s")
            else:
                time.sleep(4 * EVERY + 10)
                seen = n(srv, f"SELECT count() FROM default.page_check WHERE d = '{day}'")
                ok = check(fire["sre-audit-page-table-doubled"]() == "0" and seen == "0",
                           f"{label}: sre-audit-page-table-doubled stays quiet (the check does not look at a day older than eight days; page_check rows for {day}: {seen})")
            if not ok:
                info("page_check, newest rows: " + " | ".join(n(srv, "SELECT concat(toString(checked_at), ' ', toString(d), ' src ', toString(source_rows), ' page ', toString(page_rows), ' diff ', toString(diff)) "
                                                                    "FROM default.page_check ORDER BY checked_at DESC, d DESC LIMIT 12").splitlines()))
        doubled_case("five rows copied twice in a day older than eight days", 12, 10, False)
        doubled_case("five rows copied twice in a day inside the window", 7, 1, True)
    finally:
        if failures:
            subprocess.run(["docker", "logs", "--tail", "60", srv.name])
        subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
        for p in files[1:]:
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(files[0])
        except OSError:
            pass


def main():
    argv = sys.argv[1:]
    if "--self-test" in argv:
        return self_test()
    root = pathlib.Path(([a for a in argv if not a.startswith("--")] or ["."])[0]).resolve()
    B = load_billing(root)
    base = ["--set", "global.clickhouseDefaultUser.closed=false"]
    docs = B.render(root, *base, "--set", f"auditPage.refreshSeconds={EVERY}")
    docs_off = B.render(root, *base, "--set", "auditPage.enabled=false")
    docs_src = B.render(root, *base, "--set", f"auditPage.refreshSeconds={EVERY}", "--set", "auditPage.read=source")
    docs_chg = B.render(root, *base, "--set", f"auditPage.refreshSeconds={EVERY + 5}")
    alerts = check_render(B, root, docs, docs_off, docs_src)
    def where_with(minutes):
        dd = B.render(root, *base, "--set", f"auditPage.refreshSeconds={EVERY}", "--set", f"auditPage.firstFillMinutes={minutes}")
        return next(x for x in dd if x["kind"] == "Alert" and x["metadata"]["name"] == "sre-audit-page-check-stopped")["spec"]["where"]
    where_fill1, where_fill1440 = where_with(1), where_with(1440)
    if "--render-only" not in argv:
        chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
        run_server(B, root, chc, B.schema_cm(docs), B.schema_cm(docs_src), B.schema_cm(docs_chg), alerts, where_fill1, where_fill1440)
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
