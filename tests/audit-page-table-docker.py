#!/usr/bin/env python3
"""The Audit page's prepared table (docs/audit-page-table.md), made by the schema applier, on the pinned ClickHouse, with this checkout's rendered
users, schema and alerts.

What it holds:
  1. Render: the page's steps exist, in order, only with auditPage.enabled; each names the login page_ddl (file <n>-<step>.login) and has a guard that
     is a SELECT; the two fills carry their `each` query; auditPage.read source renders the way back (no refreshable views, no fill, no switch);
     auditPage.enabled false renders the three steps that remove the views and nothing else of the page; the Job and CronJob carry PAGE_DDL_USER and
     PAGE_DDL_PASSWORD either way; chart_ddl has NO right on krateo_audit; the three alerts exist
     with the page and are gone without it; the doc exists and names the alerts and the values.
  2. A real server (the render's users and schema, run by the Job's own script):
       - the first apply on an empty krateo_audit makes everything; the page's view reads krateo_audit (the way it did before the table);
       - the moment the table is new and empty: the page's objects are dropped on a server that holds days of audit records, the applier fills the
         newest days (newest first, idempotent), starts the two refreshable views AFTER the fill, fills the older days, and the table equals the
         source row for row (EXCEPT both ways) with duplicates kept (identical keyless records have distinct row numbers);
       - after three clean checks the next apply switches the view to the table (read auto); until then it reads krateo_audit;
       - a new record reaches the page within a few refresh intervals; a late record (three days old) is healed by the refresh; nothing is copied twice;
       - a gap record (action audit.gap) shows its number, period and reason from both fills, the refresh and krateo_audit, as the list in c_changed_fields;
       - a question about the last 24 hours reads few granules through the page's view. CONTROL: with the view of 0.1.138 to 0.1.142, which computes columns, it reads all;
       - back to a version with that view and forward; back to one that does not copy the gap values (before 0.1.138) and forward;
       - a run against a complete schema issues no DDL; read source puts the view back and read auto switches again;
       - rights: the portal's login reads the view and page_check and not the table; page_ddl cannot DROP a table (but the page's three views), TRUNCATE, ALTER DELETE or read other tables;
         chart_ddl cannot read krateo_audit; the two definers read and write exactly what they were given;
       - the three alert conditions, as rendered, are quiet when healthy and fire when the check stops, when the table holds more than the source and
         when the feed stops.
  3. With AUDIT_PAGE_CONCURRENT=K, instead of the rest of 2: overlapping runs. Two runs at the same moment, K times over an empty table and K times over a table that
     has no rows for one day; records that count only after a run made its list of days; a fill that is running while another run creates rv_page; a statement sent after rv_page was created; a run that finds the id held; the refresh beside the fill of an older day. None
     leaves a double row. The same cases without the query id (without the condition, for the late statement) are the controls: they must double.
AUDIT_PAGE_SEQUENCE=K (by hand, not in the workflow) repeats one sequence of these cases K times on one server, to show a rare fault: see sequence().
AUDIT_PAGE_DAYS=control|chart|list|release (by hand: it waits up to 80 minutes for a whole hour) proves which side writes which day while the server's clock passes midnight.
AUDIT_PAGE_FROM=<folder that holds charts/krateo-observability of an older release, 0.1.129 or later> (by hand) goes from that chart's own users and schema to this checkout's, back, and forward again.
AUDIT_PAGE_REPLICATED=1 makes `default` a Replicated database first, for all of these.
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
import threading
import time

import yaml

CHART = "charts/krateo-observability"
DOC = "docs/audit-page-table.md"
ALERTS = ("sre-audit-page-table-behind", "sre-audit-page-table-doubled", "sre-audit-page-check-stopped")
EVERY = 10  # auditPage.refreshSeconds in the server part: ten runs of the check are 100 s
LOCK_STEPS = ("backfill-recent", "view-rv_page-create", "backfill-depth")
LOCK_ID = "krateo-audit-page-fill"
SCHEMA_ID = "krateo-schema-change"   # every other step that changes something (0.1.140): tests/schema-two-runs-docker.py
NEWEST = "toDate(Timestamp) >= toDate(now() + INTERVAL 1 HOUR) - 8 AND "   # what keeps the refresh to the newest nine days
REFRESH_LIMIT = 1800   # seconds after which the server stops a refresh of rv_page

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
    log = "\n".join(("schema: step 040-report-page-doubled:   day 2026-12-24 table 90 audit log 45", "schema: step 040-report-page-doubled:   day 2026-12-23 table 90 audit log 45",
                     "schema: last answer for step 040-report-page-doubled: day 2026-12-24 table 90 audit log 45;day 2026-12-23 table 90 audit log 45"))
    t("a day that the report prints twice is read once", named_days(log) == ["2026-12-24", "2026-12-23"])
    cm = {"data": {"1-a.sql": "x", "1-a.lock": "id"}}
    t("the control drops the query id only", without_lock(cm)["data"] == {"1-a.sql": "x"} and "1-a.lock" in cm["data"])
    t("the hour ahead is a whole hour and the zone makes it midnight or 23:00", all(
        x[0] % 3600 == 0 and x[0] - time.time() >= 299 and (x[0] // 3600 - int(x[1][7:] or 0)) % 24 == h for h in (0, 23) for x in [hour_ahead(5, h)]))
    clocks = [dt.datetime(2026, 12, 27, *c) for c in ((0, 0, 0), (0, 0, 30), (0, 36, 49), (2, 55, 0), (2, 58, 30), (2, 59, 59), (3, 0, 0), (12, 0, 0), (23, 59, 59))]
    good = lambda now, starts: (len(starts) == 13 and starts == sorted(starts, reverse=True) and len({s.date() for s in starts}) == 13
                                and all(s.date() == (s + dt.timedelta(seconds=LAST_AFTER)).date() and s + dt.timedelta(seconds=LAST_AFTER) < now - dt.timedelta(minutes=2) for s in starts))
    t("at any time of the day the 13 planted days are 13 calendar days, each whole and past", all(good(c, day_starts(c)) for c in clocks))
    # the control: today always three hours back, as it was
    always = lambda now: [now - dt.timedelta(hours=3)] + [(now - dt.timedelta(days=d)).replace(hour=3, minute=0, second=0, microsecond=0) for d in range(1, 13)]
    t("(control) with today always three hours back it is so from 03:00 on only", [good(c, always(c)) for c in clocks] == [c.hour >= 3 for c in clocks])
    fills = {"data": {"1-backfill-recent.sql": "a", "1-backfill-recent.guard.sql": "b", "2-backfill-depth.sql": "c"}}
    t("the pause of a slowed fill does not depend on the number of its rows", slowed(fills, 2.25)["data"] == {
        "1-backfill-recent.sql": "a AND sleep(2.25) = 0", "1-backfill-recent.guard.sql": "b", "2-backfill-depth.sql": "c AND sleep(2.25) = 0"})
    t("a day key is a date", bool(re.match(r"^\d{4}-\d{2}-\d{2}$", "2026-12-25")))
    return 0 if ok else 1


# --- 1: the render ---------------------------------------------------------------------------------------------------

def steps(cm):
    d = cm["data"]
    return [{"key": k[:-len(".guard.sql")], "name": re.sub(r"^\d+-", "", k[:-len(".guard.sql")]), "guard": d[k], "query": d[k[:-len(".guard.sql")] + ".sql"],
             "login": d.get(k[:-len(".guard.sql")] + ".login"), "each": d.get(k[:-len(".guard.sql")] + ".each.sql"),
             "pending": d.get(k[:-len(".guard.sql")] + ".pending"), "lock": d.get(k[:-len(".guard.sql")] + ".lock"), "only": d.get(k[:-len(".guard.sql")] + ".only"), "report": d.get(k[:-len(".guard.sql")] + ".report")}
            for k in sorted(d) if k.endswith(".guard.sql")]


def page_steps(sts):
    return [s for s in sts if s["login"] == "page_ddl"]


def check_render(B, root, docs, docs_off, docs_src):
    cm = B.schema_cm(docs)
    sts = steps(cm)
    names = [s["name"] for s in page_steps(sts)]
    want = ["table-krateo_audit_page_data", "table-page_check", "expiry-krateo_audit", "view-krateo_audit_page-source", "backfill-recent", "view-rv_page-create",
            "view-rv_page-modify-query", "view-rv_page-modify-refresh", "view-rv_page-comment", "view-rv_check-create", "view-rv_check-modify-query",
            "view-rv_check-modify-refresh", "view-rv_check-comment", "backfill-depth", "view-krateo_audit_page-table", "report-page-doubled"]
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
    check({s["name"] for s in sts if s["lock"] == LOCK_ID} == set(LOCK_STEPS) and {s["lock"] for s in sts} <= {LOCK_ID, SCHEMA_ID, None},
          "both fills and the creation of rv_page carry the same fixed query id, and no other step has that one (the server runs one of them at a time)")
    check(by["backfill-recent"]["query"].rstrip().endswith("AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page') = 0"),
          "the recent fill looks for rv_page in the statement itself, not only in its guard")
    rp = by["report-page-doubled"]
    check(rp["only"] == "cronjob" and rp["report"] and "t > s" in rp["guard"] and "t > s" in rp["query"] and "INSERT" not in rp["query"].upper() and "ALTER" not in rp["query"].upper(),
          "the report step: CronJob only, changes nothing, lists the days whose table holds MORE rows than the audit log (guard and statement)")
    check(all(s["only"] is None and s["report"] is None for s in sts if s["name"] not in ("report-page-doubled", "report-collector-user-views")),
          "no other step is CronJob-only or a report (report-collector-user-views is tests/clickhouse-users-docker.py's)")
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
    body = lambda s: re.search(r" SQL SECURITY DEFINER AS\n(.*)\nCOMMENT '", s["query"], re.S).group(1)
    check(re.fullmatch(r"SELECT (\w+, )+\w+ FROM default\.krateo_audit_page_data", body(sw)) is not None,
          "over the table the page's view names columns and does nothing else: only then ClickHouse hands a reader's time range on to the table")
    check(rv["query"].count(NEWEST) == 4 and by["view-rv_check-create"]["query"].count(NEWEST) == 2 and by["view-rv_page-modify-query"]["query"].count(NEWEST) == 4
          and NEWEST not in by["backfill-depth"]["query"], "both refreshable views keep to the newest nine days in every read of the two tables that decides what is copied or counted")
    # the ranges without a gap and without a day that two sides write: refresh, first fill and older days all come from the one place in the template
    newest = set(re.findall(r"toDate\(Timestamp\) >= toDate\(now\(\)\) - (\d+)", by["backfill-recent"]["each"]))
    older = set(re.findall(r"toDate\(Timestamp\) <= toDate\(now\(\)\) - (\d+)", by["backfill-depth"]["each"]))
    let_go = set(re.findall(r"toDate\(now\(\) \+ INTERVAL 1 HOUR\) - (\d+)", rv["query"] + by["view-rv_check-create"]["query"]))
    check(newest == let_go == {"8"} and older == {"9"}, f"the newest days end where the older ones begin (first fill from {newest}, refresh from {let_go}, older days up to {older})")
    check(all(by[x]["query"].count(f"SETTINGS max_execution_time = {REFRESH_LIMIT}") == 1 for x in ("view-rv_page-create", "view-rv_page-modify-query")) and REFRESH_LIMIT < 3600,
          "the server stops a refresh of rv_page well inside the hour between the two writers of a day")
    text = (root / "charts/krateo-observability/files/clickhouse-schema.yaml").read_text()
    check(not re.search(r"toDate\(now\([^{}]*?\) - \d", text), "the limits are written in the template only, not in the steps")
    check({s["name"] for s in page_steps(sts) if s["pending"]} == {"view-rv_page-create", "view-rv_check-create", "view-krateo_audit_page-table"}
          and all(s["guard"].startswith(s["pending"] + " AND ") for s in page_steps(sts) if s["pending"]),
          "the three steps that wait for a condition carry the same guard without it, so a run can say that they are still to be done")
    # the cm of the other renders
    sts_src = steps(B.schema_cm(docs_src))
    names_src = [s["name"] for s in page_steps(sts_src)]
    check(names_src == ["table-krateo_audit_page_data", "table-page_check", "expiry-krateo_audit", "view-krateo_audit_page-back"],
          f"read source: tables and the view back over krateo_audit, no refresh views, no fill, no switch (got {names_src})")
    sts_off = steps(B.schema_cm(docs_off))
    off = [(s["name"], s["query"].strip()) for s in page_steps(sts_off)]
    check(off == [(f"view-{v}-remove", f"DROP VIEW IF EXISTS default.{v} SYNC") for v in ("rv_page", "rv_check", "krateo_audit_page")] and not any(s["each"] for s in sts_off),
          f"auditPage.enabled false: the three views are removed, the refreshable ones first, and no other page step is there ({off})")
    drops = lambda some: [s["name"] for s in some if re.search(r"\b(DROP|TRUNCATE|DETACH)\b", s["query"], re.I)]   # a word of its own: the setting ttl_only_drop_parts is no statement
    check(len(drops(sts_off)) == 3, f"(control) with the page off the search for statements that remove something finds the three steps ({drops(sts_off)})")
    check(drops(sts + sts_src) == [], f"with the page on, in either read mode, no step drops anything ({drops(sts + sts_src)})")

    def job_pod_env(dd):
        cmx = B.schema_cm(dd)
        job = next(x for x in dd if x["kind"] == "Job" and x["metadata"]["name"] == cmx["metadata"]["name"])
        return job["spec"]["template"]["spec"]["containers"][0]["env"]

    def job_env(dd):
        cmx = B.schema_cm(dd)
        job = next(x for x in dd if x["kind"] == "Job" and x["metadata"]["name"] == cmx["metadata"]["name"])
        return {e["name"]: e for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    e_on, e_off = job_env(docs), job_env(docs_off)
    ref = lambda e, n: ((e.get(n) or {}).get("valueFrom") or {}).get("secretKeyRef")
    check(ref(e_on, "PAGE_DDL_USER") == {"name": "clickhouse-page-ddl-credentials", "key": "username"}
          and ref(e_on, "PAGE_DDL_PASSWORD") == {"name": "clickhouse-page-ddl-credentials", "key": "password"}, "the Job's pod has page_ddl's user and password from its own Secret")
    check({"PAGE_DDL_USER", "PAGE_DDL_PASSWORD"} <= set(e_off), "without the page the pod carries page_ddl too (it removes the views)")
    check(ref(e_on, "CLICKHOUSE_PASSWORD") == {"name": "clickhouse-chart-ddl-credentials", "key": "password"}, "chart_ddl's login is the same as before")
    cj = next(x for x in docs if x["kind"] == "CronJob" and x["metadata"]["name"] == "krateo-observability-clickhouse-schema")
    cenv = {e["name"] for e in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    check({"PAGE_DDL_USER", "PAGE_DDL_PASSWORD"} <= cenv, "the CronJob's pod has them too (it does the switch)")
    run_of = lambda c: next((e.get("value") for e in c if e["name"] == "SCHEMA_RUN"), None)
    check(run_of(job_pod_env(docs)) == "job" and run_of(cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]) == "cronjob",
          "the install/upgrade Job's pod says SCHEMA_RUN=job, the CronJob's pod SCHEMA_RUN=cronjob")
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


GAP = ("c_gap_count", "c_gap_first", "c_gap_last", "c_gap_reason")   # the view's columns from 0.1.138 to 0.1.142
GAP_LIST = tuple(f"JSONExtractString(c_changed_fields, {i})" for i in (1, 2, 3, 4))   # the same four values as a reader takes them since 0.1.143
DAY_QUESTION = "SELECT Timestamp, c_action, c_user_name FROM default.krateo_audit_page WHERE Timestamp >= now() - INTERVAL 24 HOUR"


def gap_json(ts, count, reason):
    """The record of audit records that could not be sent (the audit library's action audit.gap, v0.34.0). Its action is all the page needs beside the four values."""
    return json.dumps({"Timestamp": ts, "ScopeName": "github.com/krateo-platformops/snowplow/audit", "TraceId": "",
                       "LogAttributes": {"krateo.action": "audit.gap", "krateo.audit.outcome": "failure", "krateo.audit.gap.count": str(count), "krateo.audit.gap.first_unix_nano": f"1766800000{count:09d}",
                                         "krateo.audit.gap.last_unix_nano": f"1766800060{count:09d}", "krateo.audit.gap.reason": reason}})


def gaps(srv, cols=GAP_LIST):
    """The gap records as a reader of the page's view gets them: {count or "": (first, last, reason)}, and how many rows. cols=GAP: from the older view's own columns."""
    out = srv.s(f"SELECT {', '.join(cols)} FROM default.krateo_audit_page WHERE c_action = 'audit.gap' ORDER BY Timestamp FORMAT JSONCompactEachRow")
    rows = [json.loads(x) for x in out.splitlines()] if out.startswith("[") else []
    return {r[0]: tuple(r[1:]) for r in rows}, len(rows)


def gap(count, reason):
    return {str(count): (f"1766800000{count:09d}", f"1766800060{count:09d}", reason)}


def before_gaps(cm):
    """The schema ConfigMap of a chart version before 0.1.138: the fills and rv_page copy the changed fields as they are. Its view over the table is this checkout's."""
    plain = "LogAttributes['krateo.audit.changed_fields']"
    d, hit = dict(cm["data"]), 0
    for k, v in d.items():
        w, a = re.subn(r"if\(LogAttributes\['krateo\.action'\] = 'audit\.gap', toJSONString\(\[[^\]]*(?:\][^\]]*){4}\]\), " + re.escape(plain) + r"\)", lambda _: plain, v)
        hit += a
        d[k] = w
    step = "-view-rv_page-"   # it carries a marker of its definition
    old = re.search(r"chart-ddl:[0-9a-f]{16}", " ".join(d[k] for k in d if step in k and k.endswith(".sql") and not k.endswith(".guard.sql"))).group(0)
    for k in d:
        if step in k:
            d[k] = d[k].replace(old, "chart-ddl:" + hashlib.sha256(old.encode()).hexdigest()[:16])
    check(hit >= 4 and "audit.gap" not in "".join(v for k, v in d.items() if "backfill" in k or "rv_page" in k), f"the test makes the older version's statements ({hit})")
    return dict(cm, data=d)


def with_gap_columns(cm):
    """The schema ConfigMap with the page's view over the table as 0.1.138 to 0.1.142 had it, text and marker: it takes the list apart into four columns."""
    d = dict(cm["data"])
    key = next(k for k in d if k.endswith("-view-krateo_audit_page-table.sql"))
    body = re.search(r" SQL SECURITY DEFINER AS\n(.*)\nCOMMENT '(chart-ddl:[0-9a-f]{16})'", d[key], re.S)
    of = lambda i: f"if(t.c_action = 'audit.gap', JSONExtractString(t.c_changed_fields, {i}), '')"
    was = body.group(1).replace(" c_changed_fields,", " if(t.c_action = 'audit.gap', '', t.c_changed_fields) AS c_changed_fields,").replace(
        " c_repeated_count,", " c_repeated_count, " + "".join(f"{of(i + 1)} AS {c}, " for i, c in enumerate(GAP)).rstrip()) + " AS t"
    marker = "chart-ddl:" + hashlib.sha256(f"view|page_view|{was}".encode()).hexdigest()[:16]
    for k in d:
        if "-view-krateo_audit_page-table." in k:
            d[k] = d[k].replace(body.group(1), was).replace(body.group(2), marker)
    check(was.count("audit.gap") == 5 and marker in d[key], "the test makes the view of 0.1.138 to 0.1.142")
    return dict(cm, data=d)


def page_columns(srv):
    return n(srv, "SELECT arrayStringConcat(groupArray(name), ',') FROM (SELECT name FROM system.columns WHERE database = 'default' AND table = 'krateo_audit_page' ORDER BY position)")


def reads_the_day_only(B, srv, label, want=True):
    """A question about the last 24 hours, as the page's login and as `default`. The days lie in partitions of their own; merged first, so that a part more or less does not decide it.
    want False is the control: sealed, and all of the table is read (the page's login is not shown how much)."""
    srv.s("OPTIMIZE TABLE default.krateo_audit_page_data FINAL")
    for user in ("snowplow_reader", "default"):
        r = srv.plan(DAY_QUESTION, user)
        what = f"{label}: 24 hours through the page's view, as {user}: sealed {r[0]}, {r[1]} of {r[2]} granules"
        if want:
            check(r[0] is False and B.reads_little(r), what)
        else:
            check(r[0] is True and not B.reads_little(r) and (user != "default" or r[1] == r[2] is not None), f"(control) {what}")


def tsfmt(t):
    return t.strftime("%Y-%m-%d %H:%M:%S.%f") + "000"


LAST_AFTER = 500   # seconds from the first to the last record of a planted day


def day_starts(now):
    """The first record of each of the 13 planted days, newest first; each day lies in one calendar day and is over before `now`. Today is one of them from 03:00 on, three hours
    back. Earlier than that three hours back is yesterday, which has its own records already and would hold twice as many: the 13 days then end with yesterday."""
    early = (now - dt.timedelta(hours=3)).date() != now.date()
    return [now - dt.timedelta(hours=3) if day == 0 else (now - dt.timedelta(days=day)).replace(hour=3, minute=0, second=0, microsecond=0) for day in range(int(early), 13 + int(early))]


def plant(srv, rows):
    # Not covered: several cases read today's date and plant at the current time in two steps, up to 15 records 10 ms apart. If midnight UTC falls in
    # exactly that second, the records lie on the next day, or on both, and the case can be red without a fault in the chart. Run it again then; a
    # red case whose planting line is not at 00:00:00 UTC, give or take a second or two, has another cause.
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


def differing(srv, upto="now() - INTERVAL 2 MINUTE"):
    """The rows behind the last two numbers of equal_to_source: (side, action, user, trace) of what only one of the two holds."""
    src = f"SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'] AS a, LogAttributes['user.name'] AS u FROM default.krateo_audit WHERE Timestamp < {upto}"
    tab = f"SELECT Timestamp, ScopeName, TraceId, c_action AS a, c_user_name AS u FROM default.krateo_audit_page_data WHERE Timestamp < {upto}"
    out = n(srv, f"SELECT 'source' AS side, a, u, TraceId, Timestamp FROM ({src} EXCEPT {tab}) UNION ALL SELECT 'table' AS side, a, u, TraceId, Timestamp FROM ({tab} EXCEPT {src}) LIMIT 40")
    return sorted(tuple(l.split("\t")) for l in out.splitlines())   # sorted here: ORDER BY after a UNION ALL orders its last part only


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


def extra_days(srv):
    """The days (all of them) whose table holds more rows than the audit log: [(day, rows too many)]."""
    out = n(srv, "SELECT toString(d), t - s FROM (SELECT d, sumIf(n, src = 1) AS s, sumIf(n, src = 0) AS t FROM (SELECT toDate(Timestamp) AS d, count() AS n, 1 AS src FROM default.krateo_audit "
                 "GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, count() AS n, 0 AS src FROM default.krateo_audit_page_data GROUP BY d) GROUP BY d HAVING t > s) ORDER BY d")
    return [(l.split("\t")[0], int(l.split("\t")[1])) for l in out.splitlines() if l.strip()]


def two_at_once(srv):
    """Two runs of the applier at the same moment (the install/upgrade Job and the CronJob, or any two): [(rc, log), (rc, log)]."""
    res, bar = [None, None], threading.Barrier(2)

    def go(i):
        bar.wait()
        res[i] = srv.apply(extra_env={"SCHEMA_RUN": "cronjob" if i else "job"})
    th = [threading.Thread(target=go, args=(i,)) for i in (0, 1)]
    [t.start() for t in th]
    [t.join() for t in th]
    return res


def without_lock(cm):
    """The control: the same steps without their query id, so nothing holds a second run back."""
    return dict(cm, data={k: v for k, v in cm["data"].items() if not k.endswith(".lock")})


def slowed(cm, seconds):
    """The two fills with a pause of `seconds`, after the statement has taken its view of both tables: two runs that start together then overlap for certain.
    The pause is per block and not per row, so it does not grow with the records of a day (the server allows 3 s per block)."""
    d = dict(cm["data"])
    keys = [k for k in d if "-backfill-" in k and k.endswith(".sql") and not k.endswith((".guard.sql", ".each.sql"))]
    check(len(keys) == 2, f"the test finds the statements of the two fills ({keys})")
    for k in keys:
        d[k] = d[k].rstrip() + f" AND sleep({seconds}) = 0"
    return dict(cm, data=d)


def named_days(log):
    """The days that the report names. Only the summary's line is read: the run prints each day once when the step runs and once more in the summary."""
    return re.findall(r"day (\d{4}-\d\d-\d\d) table", " ".join(l for l in log.splitlines() if "last answer for step" in l and "report-page-doubled" in l))


def drop_page(srv):
    for s_ in ("DROP VIEW IF EXISTS default.rv_page SYNC", "DROP VIEW IF EXISTS default.rv_check SYNC", "DROP VIEW IF EXISTS default.krateo_audit_page",
               "DROP TABLE IF EXISTS default.krateo_audit_page_data SYNC", "DROP TABLE IF EXISTS default.page_check SYNC"):
        out = srv.s(s_)
        if out.startswith("ERR"):
            check(False, f"(setup) {s_}: {out}")


def two_minutes_ago(srv):
    """A fixed moment, taken BEFORE a run: what is older has to be in the table when the run ends. Compared with a moving `now() - 2 minutes` afterwards, a record that turns
    two minutes old between the run's own list of days and the comparison would count as missing, although it is the refresh that brings it."""
    return f"toDateTime64('{n(srv, 'SELECT toString(now64(9) - INTERVAL 2 MINUTE)')}', 9)"


def show_run(srv, log, since):
    """What a red run did: its log, the days that differ now, and every query with the lock's id since `since`."""
    info("the run's log:")
    for l in log.strip().splitlines()[-60:]:
        info("  " + l[:300])
    info("rows per day, newest first (day, audit log, table; all ages): " + n(srv, "SELECT arrayStringConcat(groupArray(concat(toString(d), ' ', toString(s), ' ', toString(t))), '; ') FROM (SELECT d, sumIf(n, src = 1) AS s, "
         "sumIf(n, src = 0) AS t FROM (SELECT toDate(Timestamp) AS d, count() AS n, 1 AS src FROM default.krateo_audit GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, count() AS n, 0 AS src "
         "FROM default.krateo_audit_page_data GROUP BY d) GROUP BY d ORDER BY d DESC)"))
    srv.s("SYSTEM FLUSH LOGS")
    info(f"system.query_log, id {LOCK_ID} (time, type, exception code, kind, written rows, first query):")
    for l in n(srv, "SELECT concat(toString(event_time_microseconds), ' ', toString(type), ' ', toString(exception_code), ' ', query_kind, ' ', toString(written_rows), ' ', toString(is_initial_query)) FROM system.query_log "
                    f"WHERE query_id = '{LOCK_ID}' AND event_time_microseconds >= toDateTime64('{since}', 6) ORDER BY event_time_microseconds LIMIT 80").splitlines():
        info("  " + l)


def fresh_start(srv, cm):
    """A complete table without doubles, made by one run."""
    drop_page(srv)
    srv.load_schema(cm)
    since, limit = mark(srv), two_minutes_ago(srv)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    ok, msg = equal_to_source(srv, limit)
    good = check(rc == 0 and ok and extra_days(srv) == [], f"(setup) one run fills the table without doubles (else NOT JUDGED): rc {rc}, records older than two minutes at its start: {msg}")
    if not good:
        show_run(srv, log, since)
    return good


def moments(srv, since, qid):
    """From system.query_log: when the fill sent by hand ended and when the statement that creates rv_page started (the one that was let through), in microseconds."""
    srv.s("SYSTEM FLUSH LOGS")
    end = n(srv, f"SELECT toUnixTimestamp64Micro(max(event_time_microseconds)) FROM system.query_log WHERE query_id = '{qid}' AND type = 'QueryFinish' AND query_kind = 'Insert' "
                 f"AND query LIKE '%sleepEachRow%' AND query NOT LIKE '%query_log%' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    begin = n(srv, "SELECT toUnixTimestamp64Micro(min(event_time_microseconds)) FROM system.query_log WHERE is_initial_query AND type = 'QueryStart' AND query_kind = 'Create' "
                   f"AND query LIKE 'CREATE MATERIALIZED VIEW%default.rv_page %' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    return (int(end) if end.isdigit() else 0), (int(begin) if begin.isdigit() else 0)


def judge(srv, label, control, rcs, logs):
    """After an overlap: the doubled days, the table against the source, and the CronJob's report. Returns the rows too many."""
    dd = extra_days(srv)
    tot = sum(e for _, e in dd)
    rc_c, log_c = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    named = named_days(log_c)
    newest = sorted((d for d, _ in dd), reverse=True)[:5]   # the report lists the newest five
    check((rc_c == 1 and named == newest) if dd else (rc_c == 0 and not named),
          f"{label}: the CronJob's report names exactly the newest doubled days, each once (expected {newest or 'none'}, named {named or 'none'}, rc {rc_c})")
    if not control:
        check(tot == 0, f"{label}: no row twice ({dd or 'none'})")
        check(all(r == 0 for r in rcs), f"{label}: both runs exit 0 ({rcs})")
        if any(r != 0 for r in rcs):
            info(" | ".join(l[:300] for log in logs for l in log.splitlines() if "last answer" in l or "Code:" in l)[:1500])
        ok, msg = equal_to_source(srv)
        check(ok, f"{label}: the table equals the source: {msg}")
    return tot


def waited(logs):
    return any("a statement with its query id is running" in log for log in logs)


def overlap_two_runs(srv, cm, reps, case, control):
    """Two runs at the same moment, `reps` times. case "empty": the first fill, at its natural speed. case "one-day": a complete table that has no rows for one day,
    with the slowed fill, because at natural speed the second run often finds the day already there and the case would show nothing."""
    cm_x = slowed(cm, 2.25) if case == "one-day" else cm
    if control:
        cm_x = without_lock(cm_x)
    hits = extra = waits = judged = 0
    for rep in range(1, reps + 1):
        label = f"{'control, no query id' if control else 'chart'}, {case} {rep}"
        if case == "one-day":
            if not fresh_start(srv, cm):
                continue
            day = n(srv, "SELECT toString(toDate(now()) - 11)")
            srv.s(f"ALTER TABLE default.krateo_audit_page_data DROP PARTITION '{day}'")
            if not check(n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}'") == "0"
                         and n(srv, f"SELECT count() FROM default.krateo_audit WHERE toDate(Timestamp) = '{day}'") == "45", f"{label}: (setup) {day} has 45 records and no row in the table"):
                continue
        else:
            drop_page(srv)
        srv.load_schema(cm_x)
        (rc1, log1), (rc2, log2) = two_at_once(srv)
        judged += 1
        tot = judge(srv, label, control, (rc1, rc2), (log1, log2))
        hits += bool(tot)
        extra += tot
        waits += waited((log1, log2))
    info(f"RESULT concurrent {'control' if control else 'chart'} {case}: {hits} of {judged} repetitions left double rows ({extra} rows too many in all); a run waited for the other in {waits}")
    check(judged == reps, f"{case}: every repetition was judged ({judged} of {reps})")
    if control:
        check(hits >= 1, f"control, {case}: without the query id the overlap does leave double rows ({hits} of {judged}), so the check above can be red")
    else:
        check(hits == 0, f"{case}: two runs at once leave no double row ({hits} of {judged})")
        check(waits >= 1, f"{case}: the runs did overlap, one waited for the other at least once ({waits} of {judged})")


def fill_against_refresh(srv, cm, control, tag=None):
    """A fill of today that is still running when another run creates rv_page: the refresh would copy the same new records. The fill is sent by hand, as page_ddl
    with the step's own text and id, slowed; the run beside it is the applier."""
    label = "control, no query id: rv_page created during a fill" if control else "rv_page created during a fill"
    if not fresh_start(srv, cm):
        return
    srv.s("DROP VIEW default.rv_page SYNC")
    since = mark(srv)
    today = n(srv, "SELECT toString(toDate(now()))")
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-recent.sql"))
    tag = tag or "race" + ("0" if control else "1")
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    plant(srv, [row_json(tsfmt(now - dt.timedelta(milliseconds=10 * i)), tag, f"user{i % 7}") for i in range(15)])
    sql = cm["data"][key].replace("@DAY@", today).rstrip() + " AND sleepEachRow(2.5) = 0"   # 15 rows: at least 37 s, longer than the run beside it and the first refresh need
    qid = "page-fill-by-hand" if control else LOCK_ID
    res = []
    th = threading.Thread(target=lambda: res.append(srv.cli(sql, "page_ddl", settings=("--query_id", qid, "--function_sleep_max_microseconds_per_block=600000000"))))
    th.start()
    running = lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{qid}'") == "1"
    if not check(wait_until(running, 10, 0.2) is not None, f"{label}: (setup) the fill is running"):
        th.join()
        info(str(res)[:300])
        return
    time.sleep(1)
    srv.load_schema(without_lock(cm) if control else cm)
    box = []
    th2 = threading.Thread(target=lambda: box.append(srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})))
    th2.start()
    # which kind of query holds the id at the moments when the view is already in system.tables (information: see below why this is not the judgement)
    kinds, ask = set(), (f"SELECT DISTINCT query_kind FROM system.processes WHERE query_id = '{qid}' AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page') = 1")
    while th2.is_alive():
        kinds |= set(n(srv, ask).split())
        time.sleep(0.02)
    th.join()
    th2.join()
    rc, log = box[0]
    check(res and res[0][0], f"{label}: the fill ended without an error ({res})")
    got = wait_until(lambda: int(n(srv, f"SELECT uniqExact(c_hash, c_rn) FROM default.krateo_audit_page_data WHERE c_action = '{tag}'") or 0) == 15, 60)
    check(got is not None, f"{label}: the 15 new records are in the table ({got} s)")
    time.sleep(2 * EVERY + 2)   # two more refreshes
    rows = n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE c_action = '{tag}'")
    # Judged by the server's query log. The statement that creates rv_page has the fill's id, so "a query with this id is running" does not say which of the two it is, and on a
    # Replicated database the view is in system.tables before that statement has returned.
    end, begin = moments(srv, since, qid)
    gap = f"rv_page's CREATE started {(begin - end) / 1000:.0f} ms after the fill ended" if end and begin else f"not found in the query log (end {end}, start {begin})"
    info(f"RESULT fill against refresh, {'control' if control else 'chart'}: {rows} rows for 15 records; {gap}; the view was visible while the id was held by: {', '.join(sorted(kinds)) or 'nothing seen'}")
    if control:
        check(0 < begin < end and int(rows) > 15, f"{label}: created while the fill ran, and the records are there twice ({rows} rows), so the check below can be red")
    else:
        good = check(0 < end <= begin, f"{label}: the creation started after the fill had ended ({gap})")
        good &= check(waited((log,)), f"{label}: the run beside the fill was held back and said so")
        if not good:
            show_run(srv, log, since)
        check(rc == 0 and rows == "15" and extra_days(srv) == [], f"{label}: 15 records, {rows} rows, no day with rows too many (rc {rc})")
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page'") == "1", f"{label}: rv_page exists after the run")


def without_second_pass(cm):
    """The control: an applier that goes once over its list of days and does not ask again."""
    a = '      if [ "$days" = "$_prev" ] || [ "$_pass" -ge 5 ]; then _last=1; fi\n      _prev=$days\n      continue\n'
    b = '      applied=$((applied + 1)); break\n'
    check(cm["data"]["apply.sh"].count(a) == 1, "the test finds the applier's second pass")
    return dict(cm, data=dict(cm["data"], **{"apply.sh": cm["data"]["apply.sh"].replace(a, b)}))


def records_during_fill(srv, cm, control, by_age=False):
    """Records that count only after the run made its list of days: the day they belong to differs again when the other days are done, so rv_page may not be created yet.
    The chart's run asks again, fills that day and creates rv_page. The control goes over its list once: rv_page is left out, and the run says so.
    by_age False: records three minutes old arrive while the fill is at work. True: they are there before the run, 108 seconds old, on a day (today, just after midnight yesterday) that holds nothing older."""
    label = f"records {'that turn two minutes old' if by_age else 'that arrive'} during the fill{', control, one pass' if control else ''}"
    drop_page(srv)
    srv.load_schema(slowed(without_second_pass(cm) if control else cm, 2.25))   # at least 2.25 s per day
    tag = ("aged" if by_age else "arrived") + ("0" if control else "1")
    since = mark(srv)

    def put(age):
        t = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=age)
        plant(srv, [row_json(tsfmt(t - dt.timedelta(milliseconds=10 * i)), tag, f"user{i % 7}") for i in range(15)])
    if by_age:
        # an older record would put their day on the list; in the first two minutes after midnight their day is yesterday
        for day in set(n(srv, "SELECT concat(toString(toDate(now())), ' ', toString(toDate(now() - INTERVAL 110 SECOND)))").split()):
            srv.s(f"ALTER TABLE default.krateo_audit DROP PARTITION '{day}'")
        put(108)
    box = []
    th = threading.Thread(target=lambda: box.append(srv.apply(extra_env={"SCHEMA_RUN": "job"})))
    th.start()
    if not by_age:
        got = wait_until(lambda: int(n(srv, "SELECT uniqExact(toDate(Timestamp)) FROM default.krateo_audit_page_data") if n(srv, "EXISTS TABLE default.krateo_audit_page_data") == "1" else 0) >= 2, 60, 0.3)
        check(got is not None, f"{label}: (setup) the two newest days are filled, the others are not yet")
        put(180)
    th.join()
    rc, log = box[0]
    there = n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE c_action = '{tag}'")
    view = n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page'")
    after = equal_to_source(srv)[1]
    info(f"RESULT {label}: rc {rc}, {there} of 15 records in the table, rv_page exists: {view}; compared right after the run: {after}; {log.strip().splitlines()[-1]}")
    if control:
        good = check(rc == 0 and there == "0" and view == "0", f"{label}: the records are not in the table and rv_page is not there, so the check of the chart can be red")
        good &= check("view-rv_page-create: not yet" in log and ", not yet " in log.strip().splitlines()[-1], f"{label}: the run says that rv_page is still to be made")
        rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
        good &= check(rc == 0 and n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE c_action = '{tag}'") == "15"
                      and n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page'") == "1", f"{label}: the next run fills the day and creates rv_page (rc {rc})")
    else:
        good = check(rc == 0 and there == "15" and view == "1" and "view-rv_page-create: not yet" not in log, f"{label}: the same run fills the day after all and creates rv_page")
    good &= check(extra_days(srv) == [], f"{label}: no row twice")
    if not good:
        show_run(srv, log, since)


def sequence(srv, cm, reps):
    """AUDIT_PAGE_SEQUENCE=K: a fill beside the creation of rv_page, then a run over dropped tables, K times in a row, on a server whose today holds only the records planted here.
    After each run over dropped tables the records younger than two minutes at its start must come with the refresh. Then the records that turn two minutes old during the fill."""
    done = moved = 0
    for rep in range(1, reps + 1):
        info(f"--- sequence {rep} of {reps}")
        before = len(failures)
        fill_against_refresh(srv, cm, control=False, tag=f"seq{rep}")
        if fresh_start(srv, cm):
            ok, msg = equal_to_source(srv)
            moved += not ok
            info(f"compared with a moving limit right after the run: {'the same' if ok else 'would be red'} ({msg})")
            got = wait_until(lambda: equal_to_source(srv, "now64(9) + INTERVAL 1 DAY")[0], 4 * EVERY, 1)
            check(got is not None and extra_days(srv) == [], f"sequence {rep}: the refresh brings the younger records, none twice ({got} s)")
        done += len(failures) == before
    check(reps >= 1 and done == reps, f"sequence: every repetition ran and none has a finding ({done} of {reps})")
    info(f"RESULT sequence: {done} of {reps} repetitions without a finding; a moving limit would have been red in {moved}")
    records_during_fill(srv, cm, control=True, by_age=True)
    records_during_fill(srv, cm, control=False, by_age=True)


def late_statement(srv, cm):
    """A run asked its guard before rv_page existed and sends its statement afterwards: the statement copies nothing. With the look for rv_page taken out it does."""
    if not fresh_start(srv, cm):
        return
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-recent.sql"))
    own = " AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page') = 0"
    srv.s("SYSTEM STOP VIEW default.rv_page")
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    plant(srv, [row_json(tsfmt(now - dt.timedelta(milliseconds=10 * i)), "latestmt", "userq") for i in range(5)])
    sql = cm["data"][key].replace("@DAY@", n(srv, "SELECT toString(toDate(now()))")).rstrip()
    check(sql.endswith(own), "the recent fill's statement ends with its own look for rv_page")
    count = lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'latestmt'")
    r = srv.cli(sql, "page_ddl")
    check(r[0] and count() == "0", f"rv_page exists: a recent fill that is sent late copies nothing ({count()} rows, {r})")
    r = srv.cli(sql[:-len(own)], "page_ddl")
    check(r[0] and count() == "5", f"control: without that condition it copies the 5 records ({count()} rows, {r})")
    srv.s("SYSTEM START VIEW default.rv_page")


def held_id(srv, cm):
    """While a query holds the id a run waits, then leaves the step to the other run. The id is free as soon as that query has ended, and the next run completes a day
    that was filled in part."""
    if not fresh_start(srv, cm):
        return
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-depth.sql"))
    day = n(srv, "SELECT toString(toDate(now()) - 11)")
    in_day = lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}'")
    srv.s(f"ALTER TABLE default.krateo_audit_page_data DROP PARTITION '{day}'")
    holder = threading.Thread(target=lambda: srv.cli("SELECT sleep(60)", "page_ddl", settings=("--query_id", LOCK_ID, "--function_sleep_max_microseconds_per_block=100000000")))
    holder.start()
    held = wait_until(lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{LOCK_ID}'") == "1", 10, 0.2)
    check(held is not None, "a query holds the id")
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "job", "SCHEMA_BUSY_WAIT": "2", "SCHEMA_BUSY_STEP": "1"})
    check(rc == 0 and "left to another run 1" in log and in_day() == "0", f"while the id is held a run waits, then leaves the day to the other run and exits 0 (rc {rc}, {in_day()} rows)")
    srv.s(f"KILL QUERY WHERE query_id = '{LOCK_ID}' SYNC")
    holder.join()
    r = srv.cli(cm["data"][key].replace("@DAY@", day).rstrip() + " LIMIT 7", "page_ddl")
    check(r[0] and in_day() == "7", f"(setup) the day is filled in part ({in_day()} rows, {r})")
    limit = two_minutes_ago(srv)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    ok, msg = equal_to_source(srv, limit)
    check(rc == 0 and ok and not waited((log,)) and in_day() == "45" and extra_days(srv) == [], f"the holder has ended: the next run completes the day without waiting and without doubles (rc {rc}, {msg})")


def show_overlap(srv, label, since):
    """Start and end of the fill, of the creation of rv_page and of its refreshes, from the server's own records, so that an overlap can be read from the log."""
    srv.s("SYSTEM FLUSH LOGS")
    out = n(srv, f"SELECT concat(multiIf(query_id = '{LOCK_ID}', 'fill', query_kind = 'Create', 'creation of rv_page', 'refresh'), ': ', toString(query_start_time_microseconds), ' to ', "
                 "toString(event_time_microseconds), ', ', toString(type), ', rows written ', toString(written_rows)) FROM system.query_log WHERE type != 'QueryStart' "
                 f"AND query_start_time_microseconds >= toDateTime64('{since}', 6) AND ((query_kind = 'Insert' AND query LIKE '%krateo_audit_page_data%') "
                 "OR (query_kind = 'Create' AND query LIKE '%default.rv_page %')) ORDER BY query_start_time_microseconds LIMIT 12")
    for l in out.splitlines():
        info(f"TIMES {label}: {l}")
    info(f"TIMES {label}: last refresh by system.view_refreshes (start or end, milliseconds, rows written): "
         + n(srv, "SELECT concat(toString(last_success_time), ', ', toString(last_success_duration_ms), ', ', toString(written_rows)) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'"))


def refresh_against_old_day(srv, cm, control, midnight):
    """The refresh beside the fill of a day that is the fill's. The fill is the step's own statement, sent by hand and slowed; rv_page is created while it runs.
    midnight False: the table is empty and the audit log holds nothing newer than ten days, so a refresh without a limit starts with the oldest day.
    midnight True: the clock of rv_page is set to one minute before the next midnight, and three checks have just found a difference in the oldest of the nine days, the
    day that becomes the fill's one minute later.
    The control is the same refresh without the limit to the newest nine days: it has to double the day."""
    label = f"the refresh beside the fill of {'the day that leaves the nine at midnight' if midnight else 'the oldest day'}{', control without the limit' if control else ''}"
    d = dict(cm["data"])
    key = next(k for k in d if k.endswith("-view-rv_page-create.sql"))
    if control:
        check(d[key].count(NEWEST) == 4, "the test finds the limit in rv_page")
        d[key] = d[key].replace(NEWEST, "")
    clock = n(srv, "SELECT toString(toStartOfDay(now() + INTERVAL 1 DAY) - INTERVAL 1 MINUTE)")
    if midnight:
        check("now()" in d[key], "the test finds the clock in rv_page")
        d[key] = d[key].replace("now()", f"toDateTime('{clock}')")
    if not fresh_start(srv, cm):   # by the chart's own refresh, for the control too; the one under test is made below
        return
    # the oldest day of the audit log: 12 days back, or 13 when midnight has passed or the days were planted before 03:00
    oldest = int(n(srv, "SELECT dateDiff('day', min(toDate(Timestamp)), toDate(now())) FROM default.krateo_audit") or 0)
    back = 8 if midnight else oldest
    day = n(srv, f"SELECT toString(toDate(now()) - {back})")
    in_day = lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page_data WHERE toDate(Timestamp) = '{day}'")
    want = n(srv, f"SELECT count() FROM default.krateo_audit WHERE toDate(Timestamp) = '{day}'")
    srv.s("DROP VIEW default.rv_page SYNC")
    if midnight:
        srv.s(f"ALTER TABLE default.krateo_audit_page_data DROP PARTITION '{day}'")
        srv.s("INSERT INTO default.page_check (checked_at, d, source_rows, page_rows, diff) SELECT toDateTime('" + clock + f"') - {EVERY} * (number + 1), '{day}', {want}, 0, {want} FROM numbers(3)")
        window = f"SELECT count() FROM default.page_check WHERE d = '{day}' AND diff > 0 AND checked_at >= toDateTime('{clock}') - {5 * EVERY}"
        check(int(n(srv, window) or 0) >= 3, f"{label}: (setup) three checks with a difference are in the window that rv_page looks at")
    else:
        for b in range(10, oldest + 1):
            srv.s(f"ALTER TABLE default.krateo_audit_page_data DROP PARTITION '{n(srv, f'SELECT toString(toDate(now()) - {b})')}'")
    left = n(srv, "SELECT count() FROM default.krateo_audit_page_data")
    if not check(want == "45" and in_day() == "0" and (midnight or left == "0"), f"{label}: (setup) {day} has {want} records and no row in the table, which holds {left}"):
        return
    sql = cm["data"][next(k for k in cm["data"] if k.endswith("-backfill-depth.sql"))].replace("@DAY@", day).rstrip() + " AND sleepEachRow(0.6) = 0"   # 27 s: more than two refreshes
    res = []
    th = threading.Thread(target=lambda: res.append(srv.cli(sql, "page_ddl", settings=("--query_id", LOCK_ID, "--function_sleep_max_microseconds_per_block=600000000"))))
    since = mark(srv)
    th.start()
    up = wait_until(lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{LOCK_ID}'") == "1", 10, 0.2)
    time.sleep(1)
    made = srv.cli(d[key], "page_ddl")   # its first refresh starts at once
    th.join()
    time.sleep(EVERY + 2)
    ran = n(srv, "SELECT concat(toString(status), ' ', toString(last_success_time), ' ', exception) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'")
    fresh = n(srv, f"SELECT ifNull(max(last_success_time), toDateTime(0)) >= toDateTime(toDateTime64('{since}', 6)) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'")
    info(f"RESULT {label}: {in_day()} rows for {want} records; rv_page: {ran}")
    show_overlap(srv, label, since)
    check(up is not None and made[0] and res and res[0][0] and fresh == "1", f"{label}: the fill ended without an error and the refresh ran ({res}, {made}, {ran})")
    if control:
        check(in_day() == "90", f"{label}: the day is there twice, so the check of the chart can be red ({in_day()} rows)")
        return
    check(in_day() == want and extra_days(srv) == [], f"{label}: every record once ({in_day()} rows)")
    if not midnight:
        rc, _ = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
        plant(srv, [row_json(tsfmt(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)), "awake", "userz")])
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'awake'") == "1", 4 * EVERY + 10)
        ok, msg = equal_to_source(srv, "now64(9) + INTERVAL 1 DAY")
        check(rc == 0 and got is not None and ok, f"{label}: the next run fills the other old days, and the first new record after the pause reaches the table ({got} s, {msg})")


def refresh_and_old_days(srv, cm):
    """Last, because it takes the newest days out of the audit log."""
    for control in (True, False):
        refresh_against_old_day(srv, cm, control, midnight=True)
    for b in range(0, 10):
        srv.s(f"ALTER TABLE default.krateo_audit DROP PARTITION '{n(srv, f'SELECT toString(toDate(now()) - {b})')}'")
    newest = n(srv, "SELECT dateDiff('day', max(toDate(Timestamp)), toDate(now())) FROM default.krateo_audit")
    if check(newest == "10", f"(setup) the newest record of the audit log is ten days old ({newest})"):
        for control in (True, False):
            refresh_against_old_day(srv, cm, control, midnight=False)


# --- 4: which side writes which day, with a server clock that really passes midnight ------------------------------------

def hour_ahead(minutes, local_hour):
    """The next whole hour (epoch seconds) that is at least `minutes` away, and the time zone in which it is `local_hour` o'clock."""
    t = (int(time.time() + minutes * 60) // 3600 + 1) * 3600
    off = (local_hour - (t // 3600) % 24 + 12) % 24 - 12
    return t, "Etc/GMT" + (f"{-off:+d}" if off else "")


def set_zone(srv, zone):
    import tempfile
    d = tempfile.mkdtemp(prefix="ch-zone-")
    f = os.path.join(d, "zone.xml")
    with open(f, "w") as fh:
        fh.write(f"<clickhouse><timezone>{zone}</timezone></clickhouse>\n")
    os.chmod(f, 0o644)
    subprocess.run(["docker", "cp", f, f"{srv.name}:/etc/clickhouse-server/config.d/zone.xml"], check=True, capture_output=True)
    os.unlink(f)
    os.rmdir(d)
    return check(srv.restart() and n(srv, "SELECT timezone()") == zone, f"the server's time zone is {zone}; its clock says {n(srv, 'SELECT toString(now())')}")


def put(srv, when, count, tag):
    """`count` records from the moment `when` (SQL, the server's clock) on, ten milliseconds apart, each with a trace id of its own."""
    r = srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, LogAttributes) SELECT toDateTime64(" + when + ", 9) + toIntervalMillisecond(10 * number), "
                f"'github.com/krateo-platformops/snowplow/audit', concat('{tag}-', toString(number)), map('krateo.action', '{tag}', 'user.name', concat('user', toString(number % 7)), "
                f"'http.request.method', 'GET', 'krateo.audit.verb', 'get') FROM numbers({count})")
    if not r[0]:
        check(False, f"(setup) records {tag}: {r}")


def put_days(srv, days):
    srv.s("TRUNCATE TABLE default.krateo_audit")
    for b in days:
        put(srv, f"toStartOfDay(now()) - INTERVAL {b} DAY + INTERVAL 12 HOUR", 45, f"base{b}")


def same(srv):
    """Source and table, all ages: rows, distinct records, and what only one of them holds."""
    q = lambda tab: n(srv, f"SELECT concat(toString(count()), '/', toString(uniqExact(Timestamp, TraceId))) FROM default.{tab}")
    a, b = q("krateo_audit"), q("krateo_audit_page_data")
    diff = lambda x, y: n(srv, f"SELECT count() FROM (SELECT Timestamp, TraceId FROM default.{x} EXCEPT SELECT Timestamp, TraceId FROM default.{y})")
    x, y = diff("krateo_audit", "krateo_audit_page_data"), diff("krateo_audit_page_data", "krateo_audit")
    return a == b and x == "0" and y == "0" and a.split("/")[0] == a.split("/")[1], f"rows/distinct: source {a}, table {b}; only in source {x}, only in table {y}"


def next_refresh(srv, limit=400):
    """Waits for a refresh of rv_page that started after this call and has ended."""
    t = n(srv, "SELECT toString(now())")
    seen = "SELECT count() FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page' AND last_success_time - toIntervalMillisecond(ifNull(last_success_duration_ms, 0)) > toDateTime('" + t + "')"
    return wait_until(lambda: n(srv, seen) == "1", limit, 1)


def slow_case(cm, control, per_row, fill=None):
    """The chart's steps with a slow refresh (a pause per row that it copies) and, with `fill`, slow fills. control: the two views without their limit to the newest days."""
    long_sleep = " SETTINGS function_sleep_max_microseconds_per_block = 600000000"
    d = dict(cm["data"])
    for k in d:
        if "-view-rv_" in k and k.endswith((".sql", ".pending")) and control:
            d[k] = d[k].replace(NEWEST, "")
        if k.endswith("-view-rv_page-create.sql"):
            # an older chart has no limit in the view: there the SELECT ends at its COMMENT
            end = " SETTINGS max_execution_time = " if " SETTINGS max_execution_time = " in d[k] else "\nCOMMENT '"
            check(d[k].count(end) == 1, "the test finds the end of rv_page's SELECT")
            slow = f" AND sleepEachRow({per_row}) = 0{long_sleep}"
            d[k] = d[k].replace(end, slow + (", " + end[len(" SETTINGS "):] if "max_execution_time" in end else end))
        if fill and "-backfill-" in k and k.endswith(".sql") and not k.endswith((".guard.sql", ".each.sql")):
            d[k] = d[k].rstrip() + f" AND sleepEachRow({fill}) = 0{long_sleep}"
    return dict(cm, data=d)


def verdict(srv, label, control, rc, log, since):
    """The comparison three times: when the overlap has ended, after the next refresh, after the next run. The control has to hold rows twice each time."""
    # a refresh that is under way copies nothing more after the one that follows it has ended
    waited_, out = next_refresh(srv), []
    out.append(("after the overlap", same(srv)))
    waited_2 = next_refresh(srv)
    out.append(("after the next refresh", same(srv)))
    rc2, log2 = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    waited_3 = next_refresh(srv)
    out.append(("after the next run", same(srv)))
    for when, (ok, msg) in out:
        info(f"RESULT {label}, {when}: {msg}")
    good = check(None not in (waited_, waited_2, waited_3), f"{label}: the refresh goes on ({waited_}, {waited_2}, {waited_3} s)")
    doubled = extra_days(srv)
    if control:
        good &= check(all(not ok for _, (ok, _) in out) and doubled != [] and rc2 == 1 and named_days(log2) != [],
                      f"{label}: a day is there twice and stays so, and the CronJob's run names it ({doubled}, rc {rc2}), so the check of the chart can be red")
    else:
        good &= check(all(ok for _, (ok, _) in out) and doubled == [], f"{label}: every record is in the table once, each time")
        good &= check(rc == 0 and rc2 == 0, f"{label}: both runs exit 0 ({rc}, {rc2})")
    if not good:
        show_run(srv, log + "\n--- the next run\n" + log2, since)


def refreshing(srv):
    """A refresh of rv_page has been running for a second (one that copies nothing ends at once)."""
    run = lambda: n(srv, "SELECT status FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'") == "Running"

    def twice():
        if not run():
            return False
        time.sleep(1)
        return run()
    return wait_until(twice, 3 * EVERY, 0.2)


def empty_newest_days(srv, cm, control):
    """The newest nine days hold nothing; a run makes everything and fills an older day while the first refresh is at work."""
    label = f"newest nine days empty{', control without the limit' if control else ''}"
    put_days(srv, [10])
    drop_page(srv)
    srv.load_schema(slow_case(cm, control, 0.3, 0.27))
    since = mark(srv)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    verdict(srv, label, control, rc, log, since)


def after_a_pause(srv, cm, control):
    """The last record is ten days old and the table lacks the last 15; the refresh and a run start together. Then records arrive again."""
    label = f"after a pause of ten days{', control without the limit' if control else ''}"
    put_days(srv, [10, 11, 12])
    drop_page(srv)
    srv.load_schema(cm)
    srv.apply(extra_env={"SCHEMA_RUN": "job"})
    srv.s("DROP VIEW default.rv_page SYNC")
    srv.load_schema(slow_case(cm, control, 3))
    rc0, _ = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    ok, msg = same(srv)
    if not check(rc0 == 0 and ok, f"{label}: (setup) the table is complete before the last records ({msg})"):
        return
    since = mark(srv)
    put(srv, "toStartOfDay(now()) - INTERVAL 10 DAY + INTERVAL 13 HOUR", 15, "beforepause")
    if control:
        check(refreshing(srv) is not None, f"{label}: (setup) the refresh is copying")
    else:
        time.sleep(EVERY + 2)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    if not control:
        put(srv, "now()", 15, "afterpause")
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'afterpause'") == "15", 180)
        check(got is not None, f"{label}: the first new records reach the table ({got} s)")
    verdict(srv, label, control, rc, log, since)


def refresh_is_stopped(srv, cm):
    """The limit in rv_page's text is what stops a refresh: with 5 seconds in its place a refresh of 45 ends with ClickHouse's timeout. Then the chart's own view copies the rest."""
    label = "a refresh that takes too long"
    put_days(srv, [1, 2, 11])   # not today: it may be shortly after midnight
    drop_page(srv)
    srv.load_schema(cm)
    srv.apply(extra_env={"SCHEMA_RUN": "job"})
    srv.s("DROP VIEW default.rv_page SYNC")
    slow = slow_case(cm, False, 3)
    d = slow["data"]
    key = next(k for k in d if k.endswith("-view-rv_page-create.sql"))
    if not check(d[key].count(f"max_execution_time = {REFRESH_LIMIT}") == 1, f"{label}: the test finds the limit in rv_page"):
        return
    made = srv.cli(d[key].replace(f"max_execution_time = {REFRESH_LIMIT}", "max_execution_time = 5"), "page_ddl")
    put(srv, "now()", 15, "toolong")
    why = lambda: n(srv, "SELECT exception FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'")
    got = wait_until(lambda: "TIMEOUT_EXCEEDED" in why() or "Code: 159" in why(), 60, 1)
    info(f"RESULT {label}: stopped after {got} s of waiting: {why()[:200]}")
    check(made[0] and got is not None, f"{label}: the server stops it ({made})")
    srv.s("DROP VIEW default.rv_page SYNC")
    srv.load_schema(cm)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    verdict(srv, label, False, rc, log, mark(srv))


def until(srv, t, before):
    """Sleeps until `before` seconds before the epoch second t."""
    left = t - before - time.time()
    if not check(left > 0, f"(setup) there is time before the hour ({left:.0f} s)"):
        return False
    time.sleep(left)
    return True


def day_passes(srv, cm, control, t, what):
    """what "midnight": a refresh that began before midnight is still copying the day that turns nine days old, and a run that began before midnight reaches the older days
    after it. what "release": the same at 23:00, when the views let go of that day."""
    label = f"{'a day turns nine days old at midnight' if what == 'midnight' else 'the views let go of a day at 23:00'}{', control without the limit' if control else ''}"
    put_days(srv, range(0, 13))
    drop_page(srv)
    srv.load_schema(slow_case(cm, control, 6))   # 15 late records: a refresh of 90 s
    rc0, _ = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    ok, msg = same(srv)
    day = n(srv, "SELECT toString(toDate(now()) - 8)")
    if not check(rc0 == 0 and ok, f"{label}: (setup) the table is complete ({msg})") or not until(srv, t, 57):
        return
    since = mark(srv)
    put(srv, f"toStartOfDay(toDateTime('{day} 12:00:00')) + INTERVAL 86390 SECOND", 15, "late")   # from 23:59:50 on, so the check sees them until ten seconds before midnight
    until(srv, t, 1)
    busy = n(srv, "SELECT status FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page'")
    start = n(srv, "SELECT toString(now())")
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    end = n(srv, "SELECT toString(now())")
    info(f"{label}: the run went from {start} to {end}; the refresh was {busy} when it began; day {day}")
    check(start[:13] != end[:13], f"{label}: (setup) the hour passed during the run ({start}, {end})")
    if control or what == "release":
        check(busy == "Running", f"{label}: (setup) a refresh was copying when the hour passed ({busy})")
    verdict(srv, label, control, rc, log, since)
    check(n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'late'") == ("30" if control else "15"), f"{label}: the late records are in the table {'twice' if control else 'once'}")


def list_before_midnight(srv, cm, t):
    """A run over dropped tables makes its list of days before midnight; the oldest of them turns nine days old before rv_page is created."""
    label = "a day turns nine days old between the list and the creation of rv_page"
    put_days(srv, range(0, 13))
    drop_page(srv)
    srv.load_schema(slow_case(cm, False, 0.3, 0.12))   # nine days of 45 records: about 49 s of filling
    day = n(srv, "SELECT toString(toDate(now()) - 8)")
    if not until(srv, t, 30):
        return
    since = mark(srv)
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "job"})
    srv.s("SYSTEM FLUSH LOGS")
    first = n(srv, f"SELECT toString(min(event_time)) FROM system.query_log WHERE query_id = '{LOCK_ID}' AND type = 'QueryStart' AND query_kind = 'Insert' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    made = n(srv, f"SELECT toString(min(event_time)) FROM system.query_log WHERE query_id = '{LOCK_ID}' AND type = 'QueryStart' AND query_kind = 'Create' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    check(first[:10] < made[:10] and f"backfill-recent: day {day} filled" in log, f"{label}: (setup) the list was made before midnight (first INSERT {first}), rv_page after it ({made}), and {day} was on the list")
    verdict(srv, label, False, rc, log, since)


def days_and_clock(B, srv, cm, mode, replicated):
    """AUDIT_PAGE_DAYS=control|chart|list|release. The server gets a time zone in which the next whole hour is midnight (release: 23:00); the clock is the real one."""
    if not check(mode in ("control", "chart", "list", "release"), f"AUDIT_PAGE_DAYS is control, chart, list or release ({mode})"):
        return
    t, zone = hour_ahead(20 if mode in ("control", "chart") else 6, 23 if mode == "release" else 0)
    if not set_zone(srv, zone):
        return
    if replicated:
        make_replicated(srv)
    srv.load_schema(cm)
    rc, _ = srv.apply()
    check(rc == 0, "the first apply exits 0")
    if mode in ("control", "chart"):
        empty_newest_days(srv, cm, mode == "control")
        after_a_pause(srv, cm, mode == "control")
        day_passes(srv, cm, mode == "control", t, "midnight")
        if mode == "chart":
            refresh_is_stopped(srv, cm)
    elif mode == "release":
        day_passes(srv, cm, False, t, "release")
    else:
        list_before_midnight(srv, cm, t)
    info(f"RESULT days, {mode}: ended")


def concurrent_fill(srv, cm, reps):
    """AUDIT_PAGE_CONCURRENT=K: overlapping runs, K repetitions of each case, each with a control that must double."""
    if not check(reps >= 1, f"at least one repetition ({reps})"):
        return
    for case in ("empty", "one-day"):
        overlap_two_runs(srv, cm, reps, case, control=True)
        overlap_two_runs(srv, cm, reps, case, control=False)
    fill_against_refresh(srv, cm, control=True)
    fill_against_refresh(srv, cm, control=False)
    records_during_fill(srv, cm, control=True)
    records_during_fill(srv, cm, control=False)
    late_statement(srv, cm)
    held_id(srv, cm)
    refresh_and_old_days(srv, cm)


PAGE_OBJECTS = ("krateo_audit", "krateo_audit_page", "krateo_audit_page_data", "page_check", "rv_check", "rv_page")


def page_objects(srv):
    return n(srv, "SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND name IN "
                  f"({', '.join(repr(x) for x in PAGE_OBJECTS)})").split(",")


def page_off_and_on(srv, cm, cm_off):
    """auditPage.enabled false on a server that has the page, a second run, and the page on again. Counts are of the two tables, which stay."""
    tables = ["krateo_audit", "krateo_audit_page_data", "page_check"]
    count = lambda t: int(n(srv, f"SELECT count() FROM default.{t}"))
    check(page_objects(srv) == sorted(PAGE_OBJECTS), "before: the three tables and the three views exist")
    # the counter-test: the statement goes through the login's rights, so a login without them leaves the view
    ok, out = srv.cli("DROP VIEW IF EXISTS default.rv_page SYNC", "chart_ddl")
    check(not ok and "rv_page" in page_objects(srv), f"(control) chart_ddl may not drop the page's view ({out[:80]})")
    # one record is known to differ: 'sel1' was copied while the SELECT of the refreshable view was changed (upper), and a copied row keeps its value
    differ = differing(srv)
    check([d[:3] for d in differ] == [("source", "sel1", "userz"), ("table", "sel1", "USERZ")], f"before: the table equals the source but for the one record copied under the changed SELECT ({differ})")
    audit, data = count("krateo_audit"), count("krateo_audit_page_data")
    srv.load_schema(cm_off)
    rc, log = srv.apply()
    check(rc == 0 and page_objects(srv) == tables, f"auditPage.enabled false: the three views are gone and the tables are there (rc {rc}, {page_objects(srv)})")
    check(count("krateo_audit") == audit and count("krateo_audit_page_data") >= data, "no row of the audit log or of the page's table is gone")
    before = count("page_check")
    time.sleep(3 * EVERY)
    check(count("page_check") == before, f"nothing refreshes any more ({before} rows in page_check, {count('page_check')} after three intervals)")
    t = mark(srv)
    rc, log = srv.apply()
    no_ddl(srv, t, rc, "a second run with the page off")
    plant(srv, [row_json(tsfmt(dt.datetime.utcnow() - dt.timedelta(hours=6, minutes=i)), "whileoff", "userw") for i in range(7)])
    off_rows = lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data WHERE c_action = 'whileoff'")
    time.sleep(2 * EVERY)
    check(off_rows() == "0", f"with the page off, records that arrive are not copied ({off_rows()} of 7)")
    srv.load_schema(cm)
    rc, log = srv.apply()
    check(rc == 0 and page_objects(srv) == sorted(PAGE_OBJECTS), f"the page on again: the views are back (rc {rc}, {page_objects(srv)})")
    got = wait_until(lambda: off_rows() == "7", 4 * EVERY + 20)
    check(got is not None, f"the seven records that arrived while the page was off are in the table, once each ({off_rows()}, {got} s)")
    a, b = (n(srv, f"SELECT count() FROM default.{t} WHERE Timestamp < now() - INTERVAL 2 MINUTE") for t in ("krateo_audit", "krateo_audit_page_data"))
    after = differing(srv)
    check(a == b and after == differ, f"and the table equals the source as before the switch: source {a}, table {b}, the same one record differs ({after})")


def old_chart_and_back(B, srv, usersd, chc, cm, old):
    """One server under the older chart's own users and schema, then this checkout's, then the older ones again, then this checkout's again."""
    was = B.render(pathlib.Path(old).resolve(), "--set", "global.clickhouseDefaultUser.closed=false", "--set", f"auditPage.refreshSeconds={EVERY}")
    was_cm, version = B.schema_cm(was), yaml.safe_load((pathlib.Path(old) / CHART / "Chart.yaml").read_text())["version"]
    euc = lambda c: c["spec"]["settings"]["extraUsersConfig"]
    sides = {version: (euc(next(x for x in was if x["kind"] == "ClickHouseCluster")), was_cm), "this version": (euc(chc), cm)}
    # the one right that only this version has, in the server's words: it says which users file the server has loaded
    right = lambda: bool(re.search(r"\bTimestamp\b", n(srv, "SHOW GRANTS FOR llm_usage_ddl")))

    def users(name):
        with open(usersd, "w") as f:   # the same file, in place: the server sees it through its mount
            yaml.safe_dump(sides[name][0], f, sort_keys=True)
        srv.s("SYSTEM RELOAD CONFIG")
        return check(wait_until(lambda: right() == (name == "this version"), 60, 1) is not None, f"{name}: the server has loaded its users")

    def schema(label, name, done):
        srv.load_schema(sides[name][1])
        rcs = []

        def run():
            rcs.append(srv.apply()[0])
            return done()
        got = wait_until(run, 300, 5)
        check(got is not None and set(rcs) == {0}, f"{label}: the schema's runs exit 0 and the page's view is the one of {name}, over the table ({got} s, {rcs}, reads {view_reads(srv)}, {page_columns(srv)})")
        t_ = mark(srv)
        no_ddl(srv, t_, srv.apply()[0], f"{label}: the next run issues no DDL")

    def fresh(label, tag):
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), tag, "userz")])
        got = wait_until(lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page WHERE c_action = '{tag}'", "snowplow_reader") == "1", 4 * EVERY + 20)
        ok, msg = equal_to_source(srv)
        check(got is not None and ok, f"{label}: a new record reaches the page once ({got} s), and the table equals the source ({msg})")
    if not users(version):
        return
    srv.load_schema(was_cm)
    rc, _ = srv.apply()
    check(rc == 0, f"{version}: its schema is applied")
    starts = day_starts(dt.datetime.utcnow())
    plant(srv, [row_json(tsfmt(s + dt.timedelta(seconds=7 * i)), "login" if i % 3 else "get", f"user{i % 7}") for s in starts for i in range(40)]
          + [gap_json(tsfmt(starts[1] + dt.timedelta(seconds=300)), 7, "queue_full"), gap_json(tsfmt(starts[11] + dt.timedelta(seconds=300)), 12, "shutdown")])
    drop_page(srv)
    schema(version, version, lambda: view_reads(srv) == "table")
    own = page_columns(srv)
    r = srv.plan(DAY_QUESTION)
    info(f"{version}: 24 hours through its view: sealed {r[0]}, {r[1]} of {r[2]} granules")
    computed = own.count("c_gap_") == 4
    filled = {**gap(7, "queue_full"), **gap(12, "shutdown")}
    fresh(version, "on-old")
    plain = [c for c in own.split(",") if c not in GAP]
    for i, label in enumerate((f"{version} to this version", f"{version} to this version, the second time")):
        users("this version")
        schema(label, "this version", lambda: view_reads(srv) == "table" and page_columns(srv) == ",".join(plain))
        reads_the_day_only(B, srv, label)
        check(not computed or gaps(srv) == (filled, 2), f"{label}: the gap records that {version} copied read as they should ({gaps(srv)})")
        fresh(label, f"on-new-{i}")
        if i == 0:
            users(version)
            schema(f"back to {version}", version, lambda: view_reads(srv) == "table" and page_columns(srv) == own)
            check(not computed or gaps(srv, GAP) == (filled, 2), f"back to {version}: its own columns have the values of the gap records")
            fresh(f"back to {version}", "on-old-again")


def run_server(B, root, chc, cm, cm_src, cm_chg, alerts, where_fill1, where_fill1440, cm_off):
    srv, files = B.start(chc)
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            return
        if os.environ.get("AUDIT_PAGE_FROM"):
            old_chart_and_back(B, srv, files[1], chc, cm, os.environ["AUDIT_PAGE_FROM"])
            return
        if os.environ.get("AUDIT_PAGE_DAYS"):
            days_and_clock(B, srv, cm, os.environ["AUDIT_PAGE_DAYS"], bool(os.environ.get("AUDIT_PAGE_REPLICATED")))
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
        for base in day_starts(now):
            for i in range(40):
                rows.append(row_json(tsfmt(base + dt.timedelta(seconds=7 * i)), "login" if i % 3 else "get", f"user{i % 7}"))
            for _ in range(5):  # five identical keyless records: one nanosecond, every value the same
                rows.append(row_json(tsfmt(base + dt.timedelta(seconds=LAST_AFTER)), "dup", "userx", dup=1))
        if os.environ.get("AUDIT_PAGE_SEQUENCE"):   # today holds nothing but what the sequence plants, at any time of the day
            today = n(srv, "SELECT toString(toDate(now()))")
            plant(srv, [r for r in rows if json.loads(r)["Timestamp"][:10] < today])
            sequence(srv, cm, int(os.environ["AUDIT_PAGE_SEQUENCE"]))
            return
        plant(srv, rows)
        if os.environ.get("AUDIT_PAGE_CONCURRENT"):
            concurrent_fill(srv, cm, int(os.environ["AUDIT_PAGE_CONCURRENT"]))
            return
        starts = day_starts(now)   # one gap record in a day of the recent fill, one in a day of the older one; and changed fields of an ordinary record
        plant(srv, [gap_json(tsfmt(starts[1] + dt.timedelta(seconds=300)), 7, "queue_full"), gap_json(tsfmt(starts[11] + dt.timedelta(seconds=300)), 12, 'made "up", a|b'),
                    json.dumps({"Timestamp": tsfmt(starts[1] + dt.timedelta(seconds=301)), "ScopeName": "x", "LogAttributes": {"krateo.action": "fields", "krateo.audit.changed_fields": '["spec.a"]'}})])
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
        # the newest records are three hours old: before 03:00 UTC their day is yesterday
        recent_days = [l.split("day ")[1][:10] for l in recent]
        newest = (now - dt.timedelta(hours=3)).strftime("%Y-%m-%d")
        check(recent_days[:1] == [newest] and recent_days == sorted(recent_days, reverse=True), f"newest day first ({newest}), then backwards")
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
        # --- the four values of a gap record, from both fills and from the refresh; the same from krateo_audit (below, read source)
        filled = {**gap(7, "queue_full"), **gap(12, 'made "up", a|b')}
        check(gaps(srv) == (filled, 2), f"the view gives the gap records of both fills: number, first, last, reason ({gaps(srv)})")
        fields = lambda: n(srv, "SELECT c_changed_fields FROM default.krateo_audit_page WHERE c_action = 'fields'")
        check(fields() == '["spec.a"]', f"an ordinary record keeps its changed fields ({fields()})")
        columns = page_columns(srv)
        check(not any(c in columns.split(",") for c in GAP) and "c_changed_fields" in columns.split(","), f"the view has no column of its own for them ({columns})")
        reads_the_day_only(B, srv, "the view over the table")
        plant(srv, [gap_json(tsfmt(dt.datetime.utcnow()), 3, "shutdown")])
        seen = {**filled, **gap(3, "shutdown")}
        got = wait_until(lambda: gaps(srv) == (seen, 3), 4 * EVERY + 10)
        check(got is not None, f"and the one the refresh brings ({got} s, {gaps(srv)})")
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
        check(gaps(srv) == (seen, 3) and fields() == '["spec.a"]', f"the gap records and the changed fields read the same from krateo_audit ({gaps(srv)})")
        check(page_columns(srv) == columns, f"and the view has the same columns in the same order ({page_columns(srv)})")
        srv.load_schema(cm)
        rc, log = srv.apply()
        check(rc == 0 and view_reads(srv) == "table", f"read auto again: the view reads the table (rc {rc}, reads {view_reads(srv)})")
        # --- from a version whose view computes the gap columns (0.1.138 to 0.1.142) to this one, back and forward again; the planted case of the reads
        cm_gap = with_gap_columns(cm)
        gap_columns = lambda: [c for c in page_columns(srv).split(",") if c in GAP]

        def move(label, cm_x):
            srv.load_schema(cm_x)
            rc_, _ = srv.apply()
            t_x = mark(srv)
            rc_2, _ = srv.apply()
            no_ddl(srv, t_x, rc_2, f"{label}: the next apply issues no DDL")
            return rc_ == 0 and view_reads(srv) == "table"
        for label in ("to the version whose view computes the gap columns", "and the way back to it after this one"):
            check(move(label, cm_gap) and gap_columns() == list(GAP), f"{label}: its view is there, over the table ({gap_columns()})")
            check(gaps(srv, GAP) == (seen, 3) and n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'audit.gap' AND c_changed_fields != ''") == "0", f"{label}: its four columns have the values ({gaps(srv, GAP)})")
            reads_the_day_only(B, srv, label, want=False)
            check(move("this version over it", cm) and gap_columns() == [] and page_columns(srv) == columns, f"this version over it: the view is replaced, without the four columns ({gap_columns()})")
            check(gaps(srv) == (seen, 3) and fields() == '["spec.a"]', f"this version over it: the gap records have their values in the list ({gaps(srv)})")
            reads_the_day_only(B, srv, "this version over it")
        # --- back to a version that does not copy the gap values (before 0.1.138), and forward again: the table is the same, so the older version's fill still fits
        old_day = starts[11].strftime("%Y-%m-%d")
        srv.load_schema(before_gaps(cm))
        srv.s(f"ALTER TABLE default.krateo_audit_page_data DROP PARTITION '{old_day}'")
        t_ = mark(srv)
        rc, log = srv.apply()
        ok, msg = equal_to_source(srv)
        check(rc == 0 and ok, f"the older version: its fill brings the day {old_day} back, the table equals the source (rc {rc}, {msg})")
        check(gap_columns() == [] and view_reads(srv) == "table", f"its view has no gap column and reads the table ({gap_columns()}, {view_reads(srv)}, {ddl_what(srv, t_)})")
        plant(srv, [gap_json(tsfmt(dt.datetime.utcnow()), 5, "refused")])
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'audit.gap'") == "4", 4 * EVERY + 10)
        check(got is not None, f"its refresh goes on ({got} s)")
        srv.load_schema(cm)
        rc, log = srv.apply()
        check(rc == 0 and page_columns(srv) == columns and view_reads(srv) == "table", f"the upgrade leaves the view and the table as they are (rc {rc}, {gap_columns()})")
        plant(srv, [gap_json(tsfmt(dt.datetime.utcnow()), 9, "too_large")])
        want = ({**gap(7, "queue_full"), **gap(3, "shutdown"), **gap(9, "too_large"), "": ("", "", "")}, 5)
        got = wait_until(lambda: gaps(srv) == want, 4 * EVERY + 10)
        check(got is not None, f"a gap record from after the upgrade has its values; the two the older version copied have none and are there once ({got} s, {gaps(srv)})")
        if os.environ.get("AUDIT_PAGE_STOP_AFTER") == "gaps":   # the fills, the switch and the gap records only
            return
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
        for sql, what in (("DROP TABLE default.krateo_audit_page_data", "DROP TABLE"), ("DROP TABLE default.krateo_audit", "DROP TABLE krateo_audit"),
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
        page_off_and_on(srv, cm, cm_off)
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
        # --- the report (CronJob form only): the two doubled days are named with both numbers; the install/upgrade Job's form does not look at it. Every other step has run
        #     before the run goes red (a failed step never stops the later ones), so the run is red only because of the report.
        rc_c, log_c = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
        lines_c = [l for l in log_c.splitlines() if "last answer for step" in l and "report-page-doubled" in l]
        info(lines_c[0][:300] if lines_c else (log_c.strip().splitlines() or [""])[-1])
        days_c = re.findall(r"day (\d{4}-\d\d-\d\d) table (\d+) audit log (\d+)", lines_c[0]) if lines_c else []
        check(rc_c == 1 and len(days_c) == 2 and all(int(t_) == int(s_) + 5 for _, t_, s_ in days_c) and "FAILED step" in log_c and log_c.count("FAILED step") == 1,
              f"the CronJob's run is red ONLY for the report and names two days with five rows too many ({days_c}, rc {rc_c})")
        rc_j, log_j = srv.apply(extra_env={"SCHEMA_RUN": "job"})
        check(rc_j == 0 and "failed 0" in log_j, f"the install/upgrade Job's form does not look at it (rc {rc_j})")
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
        run_server(B, root, chc, B.schema_cm(docs), B.schema_cm(docs_src), B.schema_cm(docs_chg), alerts, where_fill1, where_fill1440, B.schema_cm(docs_off))
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
