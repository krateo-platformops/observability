#!/usr/bin/env python3
"""The Audit page's prepared table (docs/audit-page-table.md), made by the schema applier, on the pinned ClickHouse, with this checkout's rendered
users, schema and alerts.

What it holds:
  1. Render: the page's steps exist, in order, only with auditPage.enabled; each names the login page_ddl (file <n>-<step>.login) and has a guard that
     is a SELECT; the fills carry their `each` query; auditPage.read source renders the way back (no refreshable views, no fill, no switch);
     auditPage.enabled false renders the six steps that remove the views and nothing else of the page; the Job and CronJob carry PAGE_DDL_USER and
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
       - back to a version with that view and forward; a row whose columns are not the audit log's is reported, and the document's repair puts it right;
       - a run against a complete schema issues no DDL; read source puts the view back and read auto switches again;
       - rights: the portal's login reads the view and page_check_3 and not the table; page_ddl cannot DROP a table (but the page's three views), TRUNCATE, ALTER DELETE or read other tables;
         chart_ddl cannot read krateo_audit; the two definers read and write exactly what they were given;
       - the three alert conditions, as rendered, are quiet when healthy and fire when the check stops, when the table holds more than the source and
         when the feed stops.
  3. With AUDIT_PAGE_CONCURRENT=K, instead of the rest of 2: overlapping runs. Two runs at the same moment, K times over an empty table and K times over a table that
     has no rows for one day; records that count only after a run made its list of days; a fill that is running while another run creates rv_page_3; a statement sent after rv_page_3 was created; a run that finds the id held; a check written while a refresh starts; the refresh beside the fill of an older day. None
     leaves a double row. The same cases without the query id (without the condition, for the late statement) are the controls: they must double.
     The six columns of set 3 are compared with planted records whose values stand in this file (SIX), in 2 and in 5.
  4. With AUDIT_PAGE_STATE=<time zone>[,<time zone>], instead of the rest of 2, one server per zone: the view krateo_audit_page_state (docs/audit-page-table.md, "Which of the
     two a reader asks") in every state of the table. Each time its values are compared with the two tables, and a reader that keeps the rule gets krateo_audit's rows for
     eight periods. CONTROLS: one day before complete_from records are missing, and a chart whose text gives one day too early is found; a check that counts the oldest of its days in part and a
     state that trusts a check for ten intervals are found too. See state_cases().
     The first zone gets every case, the others the cases in which the days' limits matter; an empty first one (AUDIT_PAGE_STATE=,UTC) leaves the first out.
AUDIT_PAGE_SEQUENCE=K (by hand, not in the workflow) repeats one sequence of these cases K times on one server, to show a rare fault: see sequence().
AUDIT_PAGE_DAYS=control|chart|list|release (by hand: it waits up to 80 minutes for a whole hour) proves which side writes which day while the server's clock passes midnight.
  5. With AUDIT_PAGE_FROM=<folder that holds charts/krateo-observability of a release from 0.1.129 to 0.1.144>, instead of the rest of 2: from that chart's own users, schema and table
     to this checkout's table, back, and forward again. All the while the page's login asks for a fixed month over each set of columns, and every answer is compared with krateo_audit's;
     the state's columns_version is compared with the columns the view has. Forward is stopped after every step once. CONTROLS: a day is missing, a row's new columns are empty, the switch is
     made too early, the state names set 2 over the old view, a column is taken from the wrong expression: each must be found. Three people (two with namespaces from a start on, one who may read all; the portal's own condition) get their own rows of
     krateo_audit through each view, and named records are shown to be left out or there. The way back is made twice: with a late
     record that the older table lacks (its switch waits, and the page's view answers nothing until then) and without. Then auditPage.enabled, the removal of the first set as the document says, and the way back without it.
     With the chart of 0.1.145, which has a table of its own: from_0145(). Its view and its state must be refused, or the state must say "not complete", until the switch; AUDIT_PAGE_BEFORE=<folder of
     an older chart> as well lets 0.1.145 come from that one first.
     With AUDIT_PAGE_SIZE=<records a day> as well: only the cost and the disk of an update, on a server limited to 4 CPUs and 8 GiB.
AUDIT_PAGE_REPLICATED=1 makes `default` a Replicated database first, for all of these.
Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/audit-page-table-docker.py [repo-root]     (--render-only: step 1 only, no docker; --self-test: no docker, no helm)
Exit 0 = every check passed, 1 = at least one did not."""
import copy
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
import types

import yaml

CHART = "charts/krateo-observability"
DOC = "docs/audit-page-table.md"
LIST = CHART + "/files/audit-page-table.yaml"   # the columns, the order key and the indexes of the table
FIRST_SET = ("krateo_audit_page_data", "page_check", "rv_page", "rv_check")   # what 0.1.129 to 0.1.144 made
ALERTS = ("sre-audit-page-table-behind", "sre-audit-page-table-doubled", "sre-audit-page-check-stopped")
EVERY = 10  # auditPage.refreshSeconds in the server part: ten runs of the check are 100 s
LOCK_STEPS = ("backfill-depth-first", "backfill-recent", "view-rv_page_3-create", "backfill-depth")
LOCK_ID = "krateo-audit-page-fill"
SCHEMA_ID = "krateo-schema-change"   # every other step that changes something (0.1.140): tests/schema-two-runs-docker.py
NEWEST = "toDate(Timestamp) >= toDate(now() + INTERVAL 1 HOUR) - 8 AND "   # what keeps the refresh to the newest nine days
REFRESH_LIMIT = 1800   # seconds after which the server stops a refresh of rv_page_3
MEMORY = 2147483648   # bytes that a fill or a refresh may take
MIN_FREE = 3221225472   # bytes of free disk below which the table takes no insert
LIMITS = f"max_memory_usage = {MEMORY}, max_bytes_before_external_sort = 536870912, max_bytes_ratio_before_external_sort = 0, min_free_disk_space_for_temporary_data = {MIN_FREE}"
COUNTED = "toDate(Timestamp) >= toDate(now()) - 8 AND Timestamp < now() - INTERVAL 2 MINUTE GROUP BY d"   # what rv_check_3 counts: nine days, each from its first moment
CHECK_LATE = max(60, 3 * EVERY)   # seconds after which the state no longer trusts the newest check
UNSEEN = 120 + CHECK_LATE   # seconds: younger records are no part of the state's promise (docs/audit-page-table.md)

COLUMN_SETS = {1: "c69e33956d362dff", 2: "1aa9513d1d1c44e6", 3: "84581652d0d0157a"}   # columns_version -> of its sorted names; a reader relies on what a number means: a new set gets a new line here
LAST = str(max(COLUMN_SETS))   # the set that this checkout's view has
# the columns of set 3 (0.1.146), written out here a second time and not taken from the chart's list: a wrong expression there is found
IDP = "krateo.audit.identity_provider."
IMPERSONATED = f"if(arrayExists(k -> startsWith(k, '{IDP}impersonator.'), mapKeys(LogAttributes)), '1', '')"
SET_3 = {"c_idp_impersonated": IMPERSONATED, "c_idp_impersonator_name": f"LogAttributes['{IDP}impersonator.name']", "c_idp_impersonator_id": f"LogAttributes['{IDP}impersonator.id']",
         "c_user_id": "LogAttributes['user.id']", "c_decision_reason": "LogAttributes['krateo.audit.decision_reason']", "c_idp_resource_path": f"LogAttributes['{IDP}resource_path']"}
OF_0145 = ("krateo_audit_page_data_2", "page_check_2", "rv_page_2", "rv_check_2")   # what 0.1.145 alone made; nothing of this checkout reads or fills it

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
    w = Watch(None)
    w.seen = [("0", STATE_NEVER), None]
    readings = iter([{"2026-12-01 00:00:00.000000000"}, {"2026-12-01 00:00:00.000000000"}])
    w.days = lambda: next(readings)
    was = globals()["state"]

    def once(_):
        w.stop = True
        return ("1", "2026-11-30 00:00:00.000000000")
    globals()["state"] = once
    w.go()
    globals()["state"] = was
    t("a reading that calls a day complete which lacks records is a finding", len(w.bad) == 1 and STATE_NEVER > "2099")
    t("a day key is a date", bool(re.match(r"^\d{4}-\d{2}-\d{2}$", "2026-12-25")))
    return 0 if ok else 1


# --- 1: the render ---------------------------------------------------------------------------------------------------

def steps(cm):
    d = cm["data"]
    return [{"key": k[:-len(".guard.sql")], "name": re.sub(r"^\d+-", "", k[:-len(".guard.sql")]), "guard": d[k], "query": d[k[:-len(".guard.sql")] + ".sql"],
             "login": d.get(k[:-len(".guard.sql")] + ".login"), "each": d.get(k[:-len(".guard.sql")] + ".each.sql"),
             "pending": d.get(k[:-len(".guard.sql")] + ".pending"), "lock": d.get(k[:-len(".guard.sql")] + ".lock"), "if": d.get(k[:-len(".guard.sql")] + ".if"), "only": d.get(k[:-len(".guard.sql")] + ".only"), "report": d.get(k[:-len(".guard.sql")] + ".report")}
            for k in sorted(d) if k.endswith(".guard.sql")]


def page_steps(sts):
    return [s for s in sts if s["login"] == "page_ddl"]


def check_render(B, root, docs, docs_off, docs_src):
    cm = B.schema_cm(docs)
    sts = steps(cm)
    names = [s["name"] for s in page_steps(sts)]
    want = ["table-krateo_audit_page_data_3", "table-page_check_3", "expiry-krateo_audit", "view-krateo_audit_page-source", "view-krateo_audit_page_state-wait",
            "view-krateo_audit_page_state-wait-first", "backfill-depth-first", "view-krateo_audit_page_state-both", "backfill-recent", "view-rv_page_3-create",
            "view-rv_page_3-modify-query", "view-rv_page_3-modify-refresh", "view-rv_page_3-comment", "view-rv_check_3-create", "view-rv_check_3-modify-query",
            "view-rv_check_3-modify-refresh", "view-rv_check_3-comment", "backfill-depth", "view-krateo_audit_page_state-ready", "view-krateo_audit_page-table",
            "view-krateo_audit_page_state-ready-after", "report-page-doubled", "report-page-contents"]
    check(names == want, f"read auto: the page's steps, in this order: {want} (got {names})")
    check(all(re.match(r"SELECT ", s["guard"]) for s in sts), "every step's guard is a SELECT")
    check(all(s["login"] in (None, "page_ddl") for s in sts), "no step names another login than page_ddl")
    check([s["name"] for s in sts if s["each"]] == ["backfill-depth-first", "backfill-recent", "backfill-depth"], "exactly the three fills have an `each` query")
    for s in sts:
        if s["each"]:
            into = "krateo_audit_page_data" + ("" if s["name"].endswith("-first") else "_3")
            check("@DAY@" in s["query"] and s["query"].startswith(f"INSERT INTO default.{into} SETTINGS {LIMITS} SELECT ") and f"NOT IN (SELECT c_hash, c_rn FROM default.{into} " in s["query"],
                  f"{s['name']}: the statement is per day (@DAY@) and idempotent (a row already in the table is not copied again), with its limits of memory and disk")
            check(s["guard"].count("SELECT count() FROM (") >= 1 and ") > 0" in s["guard"], f"{s['name']}: the guard is 'the `each` query returns a day'")
    by = {s["name"]: s for s in sts}
    check({s["name"] for s in sts if s["lock"] == LOCK_ID} == set(LOCK_STEPS) and {s["lock"] for s in sts} <= {LOCK_ID, SCHEMA_ID, None},
          "the fills and the creation of rv_page_3 carry the same fixed query id, and no other step has that one (the server runs one of them at a time)")
    check(by["backfill-recent"]["query"].rstrip().endswith("AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3') = 0"),
          "the recent fill looks for rv_page_3 in the statement itself, not only in its guard")
    rp = by["report-page-doubled"]
    check(rp["only"] == "cronjob" and rp["report"] and "t > s" in rp["guard"] and "t > s" in rp["query"] and "INSERT" not in rp["query"].upper() and "ALTER" not in rp["query"].upper(),
          "the report step: CronJob only, changes nothing, lists the days whose table holds MORE rows than the audit log (guard and statement)")
    check(all(s["only"] is None and s["report"] is None for s in sts if s["name"] not in ("report-page-doubled", "report-page-contents", "report-collector-user-views")),
          "no other step is CronJob-only or a report (report-collector-user-views is tests/clickhouse-users-docker.py's)")
    check("system.tables" in by["table-krateo_audit_page_data_3"]["guard"] and "= 0" in by["table-krateo_audit_page_data_3"]["guard"],
          "the table is created only when it does not exist (and krateo_audit does)")
    check("rv_page_3') = 0" in by["backfill-recent"]["guard"], "the first fill of the newest days runs only while rv_page_3 does not exist (one writer)")
    check("Timestamp < now() - INTERVAL 2 MINUTE" in by["backfill-recent"]["each"], "the first fill compares rows older than two minutes (those on their way are not a difference)")
    rv = by["view-rv_page_3-create"]
    check(f"REFRESH EVERY {EVERY} SECOND OFFSET {EVERY // 2} SECOND APPEND TO default.krateo_audit_page_data_3" in rv["query"] and "DEFINER = `page_feed` SQL SECURITY DEFINER" in rv["query"]
          and "(SELECT count() FROM (" in rv["guard"], "rv_page_3: refreshable, half an interval after the full one, APPEND, DEFINER page_feed, created only when the first fill is complete")
    check(f"REFRESH EVERY {EVERY} SECOND APPEND TO default.page_check_3" in by["view-rv_check_3-create"]["query"], "rv_check_3: refreshable, APPEND, writes page_check_3")
    sw = by["view-krateo_audit_page-table"]
    check("CREATE OR REPLACE VIEW default.krateo_audit_page DEFINER = `page_view` SQL SECURITY DEFINER" in sw["query"] and "FROM default.krateo_audit_page_data_3" in sw["query"]
          and "rv_page_3" in sw["guard"] and "rv_check_3" in sw["guard"] and "LIMIT 3" in sw["guard"] and "diff != 0" in sw["guard"]
          and "(SELECT count() FROM (" in sw["guard"], "the switch: atomic, definer page_view, only when both views exist, every day is filled and the newest 3 checks are clean")
    src = by["view-krateo_audit_page-source"]
    check("FROM default.krateo_audit\n" in src["query"] + "\n" and "krateo_audit_page_data_3" not in src["query"].split("AS\n", 1)[1], "the view starts over krateo_audit")
    check("krateo_audit_page_data_3" not in src["guard"], "the source view needs nothing but krateo_audit")
    body = lambda s: re.search(r" SQL SECURITY DEFINER AS\n(.*)\nCOMMENT '", s["query"], re.S).group(1)
    check(re.fullmatch(r"SELECT (\w+, )+\w+ FROM default\.krateo_audit_page_data_3", body(sw)) is not None,
          "over the table the page's view names columns and does nothing else: only then ClickHouse hands a reader's time range on to the table")
    check(all(by[f"view-rv_page_3-{x}"]["query"].split(") NOT IN (")[0].count(NEWEST) == by[f"view-rv_page_3-{x}"]["query"].count(NEWEST) == 2 for x in ("create", "modify-query"))
          and NEWEST not in by["backfill-depth"]["query"], "the refresh keeps to the newest nine days in both reads that decide what is copied")
    check(all(by[f"view-rv_check_3-{x}"]["query"].count(COUNTED) == by[f"view-rv_check_3-{x}"]["query"].count(" WHERE ") == 2 for x in ("create", "modify-query")), "the check counts the newest nine days in both tables, each of them whole, until midnight")
    check(f"SECOND AND checked_at <= now() AND diff > 0 GROUP BY d HAVING count() >= 3" in rv["query"].split(") NOT IN (")[0] and "HAVING" not in rv["query"].split(") NOT IN (")[1]
          and f"INTERVAL {5 * EVERY} SECOND" in rv["query"].split(") NOT IN (")[0] and f"INTERVAL {10 * EVERY} SECOND AND diff > 0" in rv["query"].split(") NOT IN (")[1],
          "the refresh copies a day after three differing checks and compares with the rows of every day that differed once")
    made_by = by["table-krateo_audit_page_data_3"]["query"]
    check(f"min_free_disk_bytes_to_perform_insert = {MIN_FREE}" in made_by and [s["name"] for s in sts if "min_free_disk_bytes_to_perform_insert" in s["query"]] == ["table-krateo_audit_page_data_3"],
          "the new table alone takes no insert while the disk is short; no other table has that limit")
    # the ranges without a gap and without a day that two sides write: refresh, first fill and older days all come from the one place in the template
    newest = set(re.findall(r"toDate\(Timestamp\) >= toDate\(now\(\)\) - (\d+)", by["backfill-recent"]["each"]))
    older = set(re.findall(r"toDate\(Timestamp\) <= toDate\(now\(\)\) - (\d+)", by["backfill-depth"]["each"]))
    let_go = set(re.findall(r"toDate\(now\(\) \+ INTERVAL 1 HOUR\) - (\d+)", rv["query"]))
    counted = set(re.findall(r"toDate\(Timestamp\) >= toDate\(now\(\)\) - (\d+)", by["view-rv_check_3-create"]["query"]))
    check(newest == let_go == counted == {"8"} and older == {"9"}, f"the newest days end where the older ones begin (first fill from {newest}, refresh from {let_go}, check from {counted}, older days up to {older})")
    check(all(by[x]["query"].count(f"SETTINGS max_execution_time = {REFRESH_LIMIT}, {LIMITS}\n") + by[x]["query"].endswith(f"SETTINGS max_execution_time = {REFRESH_LIMIT}, {LIMITS}") == 1 for x in ("view-rv_page_3-create", "view-rv_page_3-modify-query")) and REFRESH_LIMIT < 3600,
          "the server stops a refresh of rv_page_3 well inside the hour between the two writers of a day, and it has the limits of memory and disk")
    text = (root / "charts/krateo-observability/files/clickhouse-schema.yaml").read_text()
    check(not re.search(r"toDate\(now\([^{}]*?\) - \d", text), "the limits are written in the template only, not in the steps")
    check({s["name"] for s in page_steps(sts) if s["pending"]} == {"view-rv_page_3-create", "view-rv_check_3-create", "view-krateo_audit_page-table", "view-krateo_audit_page_state-both",
                                                                     "view-krateo_audit_page_state-ready", "view-krateo_audit_page_state-ready-after"}
          and all(s["guard"].startswith(s["pending"] + " AND ") for s in page_steps(sts) if s["pending"]),
          "the six steps that wait for a condition carry the same guard without it, so a run can say that they are still to be done")
    # the state: three texts of one view
    wait_, both, ready = (by[f"view-krateo_audit_page_state-{x}"] for x in ("wait", "both", "ready"))
    check(all("CREATE OR REPLACE VIEW default.krateo_audit_page_state DEFINER = `page_view` SQL SECURITY DEFINER" in s["query"] for s in (wait_, both, ready)), "the state: each text replaces the view whole, definer page_view")
    check(by["view-krateo_audit_page_state-wait-first"]["query"] == wait_["query"] and by["view-krateo_audit_page_state-ready-after"]["query"] == ready["query"], "the text for the first table's older days is the same `wait`, the one after the switch the same `ready`")
    check(not any(re.search(r"default\.krateo_audit\b", s["query"]) for s in (wait_, both, ready)) and re.search(r"default\.krateo_audit\b", wait_["guard"]) is not None,
          "the state does not read krateo_audit (control: the same search finds it in the step's guard)")
    check(re.fullmatch(r"SELECT toUInt8\(.*\) AS reads_table, toDateTime64\('2200-01-01 00:00:00', 9, 'UTC'\) AS complete_from, toUInt16\(.*\) AS columns_version", body(wait_)) is not None, "the first text always says: not complete")
    offered = re.fullmatch(r"SELECT (.*) FROM default\.krateo_audit_page_data_3", body(sw)).group(1).split(", ")
    known = [{int(k): re.findall(r"'(\w+)'", x) for x, k in re.findall(r"names = \[([^\]]*)\], (\d+)", s["query"])} for s in (wait_, both, ready)]
    check(known[0] == known[1] == known[2] and {k: hashlib.sha256(",".join(v).encode()).hexdigest()[:16] for k, v in known[0].items()} == COLUMN_SETS,
          f"every text knows the sets {sorted(known[0])} of columns_version, each with the names it has always had (a changed set needs the next number)")
    check(known[0][max(known[0])] == sorted(offered), f"the view's own set of {len(offered)} columns is the one with the highest number")
    # one place for the columns, the key and the indexes; everything else is made of it
    listed = yaml.safe_load((root / LIST).read_text())
    cols = [c["name"] for c in listed["columns"]]
    made = re.findall(r"^\s*`(\w+)` ", by["table-krateo_audit_page_data_3"]["query"], re.M)
    check(made == cols + ["c_hash", "c_rn"] == offered and f"ORDER BY {listed['orderBy']}" in by["table-krateo_audit_page_data_3"]["query"] and all(i in by["table-krateo_audit_page_data_3"]["query"] for i in listed["indexes"]),
          f"the table and the view have the {len(cols)} columns of {LIST}, in its order, and its key and indexes")
    fills = {x: by[x]["query"] for x in ("backfill-recent", "backfill-depth", "view-rv_page_3-create", "view-rv_page_3-modify-query")}
    copied = ", ".join(cols) + ", h AS c_hash, rn AS c_rn FROM (SELECT "
    check(all(copied in q for q in fills.values()), "both fills and the refresh copy these columns in the table's order")
    taken = ", ".join(f"{c['expr']} AS {c['name']}" if "expr" in c else c["name"] for c in listed["columns"])
    own = "cityHash64(" + ", ".join(c.get("id", c.get("expr", c["name"])) for c in listed["columns"]) + ")"
    check(all(f"(SELECT {taken}, {own} AS h, " in q for q in fills.values()) and body(src) == f"SELECT {taken}, {own} AS c_hash, toUInt32(0) AS c_rn FROM default.krateo_audit",
          "they and the view over krateo_audit take each column from the same expression, and a row's identity covers every column")
    stored = "c_hash != cityHash64(" + ", ".join(c["name"] if "expr" in c else c.get("id", c["name"]) for c in listed["columns"]) + ")"
    check(stored in sw["guard"] and stored in by["report-page-contents"]["guard"] and stored in by["report-page-contents"]["query"], "the switch and the report compare that identity with the stored columns")
    check([sum(c.get("set", 1) == k for c in listed["columns"]) for k in COLUMN_SETS] == [44, 24, 6], "set 1 has 44 columns, set 2 has 24 more, set 3 has 6 more")
    check({c["name"]: c["expr"] for c in listed["columns"] if c.get("set") == 3} == SET_3, f"the six columns of set 3 are taken from the attributes that this test names ({', '.join(SET_3)})")
    named = [s["name"] for s in sts if any(x in s["query"] + s["guard"] + (s["each"] or "") for x in OF_0145)]
    check(named == [] and not any(x in json.dumps(next(d for d in docs if d["kind"] == "ClickHouseCluster")) for x in OF_0145), f"no step names an object of 0.1.145 alone, and no login has a right on one ({named or 'none'})")
    # the first set of objects is named only where a step asks first whether it is there; it is never made
    old_name = re.compile(r"default\.(krateo_audit_page_data|page_check|rv_page|rv_check)(?!\w)")
    about = [s for s in page_steps(sts) if old_name.search(s["query"] + s["guard"] + (s["each"] or ""))]
    check({s["name"] for s in about} == {"view-krateo_audit_page_state-wait-first", "backfill-depth-first", "view-krateo_audit_page_state-both"}
          and all(s["if"] and s["if"].startswith("SELECT (position(") and "krateo_audit_page_data'" in s["if"] and "'krateo_audit_page_data_') = 0" in s["if"] for s in about), f"the steps that name the first table ask first whether the page's view reads it ({[s['name'] for s in about]})")
    check(not any(re.match(r"CREATE (TABLE|MATERIALIZED VIEW) IF NOT EXISTS " + old_name.pattern, s["query"]) for s in sts), "no step makes an object of the first set")
    days = re.compile(r"\(SELECT count\(\) FROM \(SELECT d, .* HAVING s != t\)\)")
    for w_, r_ in ((wait_, ready), (by["view-krateo_audit_page_state-wait-first"], both)):
        same_days = days.search(r_["guard"][len(r_["pending"]):]).group(0)
        check(f"AND {same_days} > 0))" in w_["guard"] and r_["guard"].endswith(f"{same_days} = 0"), f"{w_['name']} comes back when an older day differs, {r_['name']} waits until none does: the same comparison")
    check(names.index("view-krateo_audit_page_state-wait") < names.index("backfill-recent") and names.index("backfill-depth") < names.index("view-krateo_audit_page_state-ready") < names.index("view-krateo_audit_page-table"),
          "it is taken back before the fills and given again before the switch, so the switch changes its values at once")
    check(f"checked_at > now() - INTERVAL {CHECK_LATE} SECOND), 0) AS fresh_checks" in body(ready) and "range(9, 36)" in body(ready), f"a check older than {CHECK_LATE} s does not count, and the older days are those from nine back to the depth")
    # the cm of the other renders
    sts_src = steps(B.schema_cm(docs_src))
    names_src = [s["name"] for s in page_steps(sts_src)]
    check(names_src == ["table-krateo_audit_page_data_3", "table-page_check_3", "expiry-krateo_audit", "view-krateo_audit_page-back", "view-krateo_audit_page_state-wait"],
          f"read source: tables, the view back over krateo_audit and its state, no refresh views, no fill, no switch (got {names_src})")
    sts_off = steps(B.schema_cm(docs_off))
    off = [(s["name"], s["query"].strip()) for s in page_steps(sts_off)]
    check(off == [(f"view-{v}-remove", f"DROP VIEW IF EXISTS default.{v} SYNC") for v in ("krateo_audit_page_state", "rv_page_3", "rv_check_3", "rv_page", "rv_check", "krateo_audit_page")] and not any(s["each"] for s in sts_off),
          f"auditPage.enabled false: the six views are removed, the state first, then the refreshable ones, and no other page step is there ({off})")
    drops = lambda some: [s["name"] for s in some if re.search(r"\b(DROP|TRUNCATE|DETACH)\b", s["query"], re.I)]   # a word of its own: the setting ttl_only_drop_parts is no statement
    check(len(drops(sts_off)) == 6, f"(control) with the page off the search for statements that remove something finds the six steps ({drops(sts_off)})")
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
        check("%PAGE_" not in w and "default.page_check_3" in w and "krateo_audit" not in w.replace("page_check_3", ""),
              f"{a}: the tokens are replaced and it reads page_check_3 only")
    wc = alerts["sre-audit-page-check-stopped"]["spec"]["where"]
    check("INTERVAL 3600 SECOND" in wc and "%PAGE_FIRST_FILL" not in wc and f"> {10 * EVERY}" in wc,
          "sre-audit-page-check-stopped: %PAGE_FIRST_FILL_SECONDS% is 3600 at the default of 60 minutes, and the other token (ten intervals) too")
    check("AND d >= toDate(now() + INTERVAL 1 HOUR) - 8 GROUP BY d" in alerts["sre-audit-page-table-behind"]["spec"]["where"], "sre-audit-page-table-behind leaves out the day that the refresh has let go of: the run after midnight completes it")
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
    flat = re.sub(r"\s+", " ", doc)
    check("two minutes and three intervals" in flat and "3.5 minutes" in flat and "min_free_disk_bytes_to_perform_insert" in flat and "2 GiB" in flat and "3 GiB" in flat, f"{DOC} names the limit of the newest records and those of memory and disk")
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
    srv.s("OPTIMIZE TABLE default.krateo_audit_page_data_3 FINAL")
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
    b = n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE Timestamp < {upto}")
    x = n(srv, "SELECT count() FROM (SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'], LogAttributes['user.name'] FROM default.krateo_audit "
               f"WHERE Timestamp < {upto} EXCEPT SELECT Timestamp, ScopeName, TraceId, c_action, c_user_name FROM default.krateo_audit_page_data_3 WHERE Timestamp < {upto})")
    y = n(srv, "SELECT count() FROM (SELECT Timestamp, ScopeName, TraceId, c_action, c_user_name FROM default.krateo_audit_page_data_3 "
               f"WHERE Timestamp < {upto} EXCEPT SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'], LogAttributes['user.name'] FROM default.krateo_audit "
               f"WHERE Timestamp < {upto})")
    return a == b and x == "0" and y == "0", f"source {a}, table {b}, only in source {x}, only in table {y}"


def differing(srv, upto="now() - INTERVAL 2 MINUTE"):
    """The rows behind the last two numbers of equal_to_source: (side, action, user, trace) of what only one of the two holds."""
    src = f"SELECT Timestamp, ScopeName, TraceId, LogAttributes['krateo.action'] AS a, LogAttributes['user.name'] AS u FROM default.krateo_audit WHERE Timestamp < {upto}"
    tab = f"SELECT Timestamp, ScopeName, TraceId, c_action AS a, c_user_name AS u FROM default.krateo_audit_page_data_3 WHERE Timestamp < {upto}"
    out = n(srv, f"SELECT 'source' AS side, a, u, TraceId, Timestamp FROM ({src} EXCEPT {tab}) UNION ALL SELECT 'table' AS side, a, u, TraceId, Timestamp FROM ({tab} EXCEPT {src}) LIMIT 40")
    return sorted(tuple(l.split("\t")) for l in out.splitlines())   # sorted here: ORDER BY after a UNION ALL orders its last part only


def view_reads(srv):
    q = n(srv, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page'")
    if q.startswith("ERR") or not q:
        return "none"
    return "table" if "krateo_audit_page_data_3" in q else "second" if "krateo_audit_page_data_2" in q else "first" if "krateo_audit_page_data" in q else "source"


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


def changed_view(cm, steps_with, old, new, stub=False, query_key=None, times=1):
    """The schema ConfigMap as a later chart version would render it when one view's SELECT differs: in the steps whose key contains `steps_with`
    the chart marker is new and `old` (a text of the SELECT) is replaced by `new` in the CREATE and MODIFY QUERY statements (for a replace-view step:
    in its one statement), the first `times` of them. stub=True empties the MODIFY QUERY step (the control: an applier without MODIFY QUERY)."""
    d = dict(cm["data"])
    keys = [k for k in d if steps_with in k]
    check(bool(keys), f"the test finds the steps of {steps_with}")
    old_marker = re.search(r"chart-ddl:[0-9a-f]{16}", " ".join(d[k] for k in keys if k.endswith(".sql") and not k.endswith(".guard.sql"))).group(0)
    new_marker = "chart-ddl:" + hashlib.sha256((old_marker + new).encode()).hexdigest()[:16]
    for k in keys:
        v = d[k].replace(old_marker, new_marker)
        if k.endswith("-create.sql") or k.endswith("-modify-query.sql") or (query_key and k.endswith(query_key)):
            check(old in v, f"the test finds its text in {k}")
            v = v.replace(old, new, times)
        if stub and k.endswith("-modify-query.sql"):
            v = "SELECT 1"
        d[k] = v
    return dict(cm, data=d)


def changed_select(cm, expr, stub=False):
    return changed_view(cm, "-view-rv_page_3-", OLD_COL, f"{expr} AS c_user_name", stub)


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
                 "GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, count() AS n, 0 AS src FROM default.krateo_audit_page_data_3 GROUP BY d) GROUP BY d HAVING t > s) ORDER BY d")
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
    check(len(keys) in (2, 3), f"the test finds the statements of the fills ({keys})")
    for k in keys:
        d[k] = d[k].rstrip() + f" AND sleep({seconds}) = 0"
    return dict(cm, data=d)


def named_days(log):
    """The days that the report names. Only the summary's line is read: the run prints each day once when the step runs and once more in the summary."""
    return re.findall(r"day (\d{4}-\d\d-\d\d) table", " ".join(l for l in log.splitlines() if "last answer for step" in l and "report-page-doubled" in l))


def drop_page(srv):
    for s_ in ("DROP VIEW IF EXISTS default.krateo_audit_page_state SYNC", "DROP VIEW IF EXISTS default.rv_page_3 SYNC", "DROP VIEW IF EXISTS default.rv_check_3 SYNC", "DROP VIEW IF EXISTS default.krateo_audit_page",
               "DROP TABLE IF EXISTS default.krateo_audit_page_data_3 SYNC", "DROP TABLE IF EXISTS default.page_check_3 SYNC",
               *(f"DROP {'VIEW' if x.startswith('rv_') else 'TABLE'} IF EXISTS default.{x} SYNC" for x in (*reversed(FIRST_SET), *reversed(OF_0145)))):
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
         "FROM default.krateo_audit_page_data_3 GROUP BY d) GROUP BY d ORDER BY d DESC)"))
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
    """From system.query_log: when the fill sent by hand ended and when the statement that creates rv_page_3 started (the one that was let through), in microseconds."""
    srv.s("SYSTEM FLUSH LOGS")
    end = n(srv, f"SELECT toUnixTimestamp64Micro(max(event_time_microseconds)) FROM system.query_log WHERE query_id = '{qid}' AND type = 'QueryFinish' AND query_kind = 'Insert' "
                 f"AND query LIKE '%sleepEachRow%' AND query NOT LIKE '%query_log%' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    begin = n(srv, "SELECT toUnixTimestamp64Micro(min(event_time_microseconds)) FROM system.query_log WHERE is_initial_query AND type = 'QueryStart' AND query_kind = 'Create' "
                   f"AND query LIKE 'CREATE MATERIALIZED VIEW%default.rv_page_3 %' AND event_time_microseconds >= toDateTime64('{since}', 6)")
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
            srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'")
            if not check(n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'") == "0"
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
    """A fill of today that is still running when another run creates rv_page_3: the refresh would copy the same new records. The fill is sent by hand, as page_ddl
    with the step's own text and id, slowed; the run beside it is the applier."""
    label = "control, no query id: rv_page_3 created during a fill" if control else "rv_page_3 created during a fill"
    if not fresh_start(srv, cm):
        return
    srv.s("DROP VIEW default.rv_page_3 SYNC")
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
    kinds, ask = set(), (f"SELECT DISTINCT query_kind FROM system.processes WHERE query_id = '{qid}' AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3') = 1")
    while th2.is_alive():
        kinds |= set(n(srv, ask).split())
        time.sleep(0.02)
    th.join()
    th2.join()
    rc, log = box[0]
    check(res and res[0][0], f"{label}: the fill ended without an error ({res})")
    got = wait_until(lambda: int(n(srv, f"SELECT uniqExact(c_hash, c_rn) FROM default.krateo_audit_page_data_3 WHERE c_action = '{tag}'") or 0) == 15, 60)
    check(got is not None, f"{label}: the 15 new records are in the table ({got} s)")
    time.sleep(2 * EVERY + 2)   # two more refreshes
    rows = n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = '{tag}'")
    # Judged by the server's query log. The statement that creates rv_page_3 has the fill's id, so "a query with this id is running" does not say which of the two it is, and on a
    # Replicated database the view is in system.tables before that statement has returned.
    end, begin = moments(srv, since, qid)
    gap = f"rv_page_3's CREATE started {(begin - end) / 1000:.0f} ms after the fill ended" if end and begin else f"not found in the query log (end {end}, start {begin})"
    info(f"RESULT fill against refresh, {'control' if control else 'chart'}: {rows} rows for 15 records; {gap}; the view was visible while the id was held by: {', '.join(sorted(kinds)) or 'nothing seen'}")
    if control:
        check(0 < begin < end and int(rows) > 15, f"{label}: created while the fill ran, and the records are there twice ({rows} rows), so the check below can be red")
    else:
        good = check(0 < end <= begin, f"{label}: the creation started after the fill had ended ({gap})")
        good &= check(waited((log,)), f"{label}: the run beside the fill was held back and said so")
        if not good:
            show_run(srv, log, since)
        check(rc == 0 and rows == "15" and extra_days(srv) == [], f"{label}: 15 records, {rows} rows, no day with rows too many (rc {rc})")
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3'") == "1", f"{label}: rv_page_3 exists after the run")


def without_second_pass(cm):
    """The control: an applier that goes once over its list of days and does not ask again."""
    a = '      if [ "$days" = "$_prev" ] || [ "$_pass" -ge 5 ]; then _last=1; fi\n      _prev=$days\n      continue\n'
    b = '      applied=$((applied + 1)); break\n'
    check(cm["data"]["apply.sh"].count(a) == 1, "the test finds the applier's second pass")
    return dict(cm, data=dict(cm["data"], **{"apply.sh": cm["data"]["apply.sh"].replace(a, b)}))


def records_during_fill(srv, cm, control, by_age=False):
    """Records that count only after the run made its list of days: the day they belong to differs again when the other days are done, so rv_page_3 may not be created yet.
    The chart's run asks again, fills that day and creates rv_page_3. The control goes over its list once: rv_page_3 is left out, and the run says so.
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
        got = wait_until(lambda: int(n(srv, "SELECT uniqExact(toDate(Timestamp)) FROM default.krateo_audit_page_data_3") if n(srv, "EXISTS TABLE default.krateo_audit_page_data_3") == "1" else 0) >= 2, 60, 0.3)
        check(got is not None, f"{label}: (setup) the two newest days are filled, the others are not yet")
        put(180)
    th.join()
    rc, log = box[0]
    there = n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = '{tag}'")
    view = n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3'")
    after = equal_to_source(srv)[1]
    info(f"RESULT {label}: rc {rc}, {there} of 15 records in the table, rv_page_3 exists: {view}; compared right after the run: {after}; {log.strip().splitlines()[-1]}")
    if control:
        good = check(rc == 0 and there == "0" and view == "0", f"{label}: the records are not in the table and rv_page_3 is not there, so the check of the chart can be red")
        good &= check("view-rv_page_3-create: not yet" in log and ", not yet " in log.strip().splitlines()[-1], f"{label}: the run says that rv_page_3 is still to be made")
        rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
        good &= check(rc == 0 and n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = '{tag}'") == "15"
                      and n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3'") == "1", f"{label}: the next run fills the day and creates rv_page_3 (rc {rc})")
    else:
        good = check(rc == 0 and there == "15" and view == "1" and "view-rv_page_3-create: not yet" not in log, f"{label}: the same run fills the day after all and creates rv_page_3")
    good &= check(extra_days(srv) == [], f"{label}: no row twice")
    if not good:
        show_run(srv, log, since)


def sequence(srv, cm, reps):
    """AUDIT_PAGE_SEQUENCE=K: a fill beside the creation of rv_page_3, then a run over dropped tables, K times in a row, on a server whose today holds only the records planted here.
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
    """A run asked its guard before rv_page_3 existed and sends its statement afterwards: the statement copies nothing. With the look for rv_page_3 taken out it does."""
    if not fresh_start(srv, cm):
        return
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-recent.sql"))
    own = " AND (SELECT count() FROM system.tables WHERE database = 'default' AND name = 'rv_page_3') = 0"
    srv.s("SYSTEM STOP VIEW default.rv_page_3")
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    plant(srv, [row_json(tsfmt(now - dt.timedelta(milliseconds=10 * i)), "latestmt", "userq") for i in range(5)])
    sql = cm["data"][key].replace("@DAY@", n(srv, "SELECT toString(toDate(now()))")).rstrip()
    check(sql.endswith(own), "the recent fill's statement ends with its own look for rv_page_3")
    count = lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'latestmt'")
    r = srv.cli(sql, "page_ddl")
    check(r[0] and count() == "0", f"rv_page_3 exists: a recent fill that is sent late copies nothing ({count()} rows, {r})")
    r = srv.cli(sql[:-len(own)], "page_ddl")
    check(r[0] and count() == "5", f"control: without that condition it copies the 5 records ({count()} rows, {r})")
    srv.s("SYSTEM START VIEW default.rv_page_3")


def held_id(srv, cm):
    """While a query holds the id a run waits, then leaves the step to the other run. The id is free as soon as that query has ended, and the next run completes a day
    that was filled in part."""
    if not fresh_start(srv, cm):
        return
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-depth.sql"))
    day = n(srv, "SELECT toString(toDate(now()) - 11)")
    in_day = lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'")
    srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'")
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
    """Start and end of the fill, of the creation of rv_page_3 and of its refreshes, from the server's own records, so that an overlap can be read from the log."""
    srv.s("SYSTEM FLUSH LOGS")
    out = n(srv, f"SELECT concat(multiIf(query_id = '{LOCK_ID}', 'fill', query_kind = 'Create', 'creation of rv_page_3', 'refresh'), ': ', toString(query_start_time_microseconds), ' to ', "
                 "toString(event_time_microseconds), ', ', toString(type), ', rows written ', toString(written_rows)) FROM system.query_log WHERE type != 'QueryStart' "
                 f"AND query_start_time_microseconds >= toDateTime64('{since}', 6) AND ((query_kind = 'Insert' AND query LIKE '%krateo_audit_page_data_3%') "
                 "OR (query_kind = 'Create' AND query LIKE '%default.rv_page_3 %')) ORDER BY query_start_time_microseconds LIMIT 12")
    for l in out.splitlines():
        info(f"TIMES {label}: {l}")
    info(f"TIMES {label}: last refresh by system.view_refreshes (start or end, milliseconds, rows written): "
         + n(srv, "SELECT concat(toString(last_success_time), ', ', toString(last_success_duration_ms), ', ', toString(written_rows)) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'"))


def refresh_against_old_day(srv, cm, control, midnight):
    """The refresh beside the fill of a day that is the fill's. The fill is the step's own statement, sent by hand and slowed; rv_page_3 is created while it runs.
    midnight False: the table is empty and the audit log holds nothing newer than ten days, so a refresh without a limit starts with the oldest day.
    midnight True: the clock of rv_page_3 is set to one minute before the next midnight, and three checks have just found a difference in the oldest of the nine days, the
    day that becomes the fill's one minute later.
    The control is the same refresh without the limit to the newest nine days: it has to double the day."""
    label = f"the refresh beside the fill of {'the day that leaves the nine at midnight' if midnight else 'the oldest day'}{', control without the limit' if control else ''}"
    d = dict(cm["data"])
    key = next(k for k in d if k.endswith("-view-rv_page_3-create.sql"))
    if control:
        check(d[key].count(NEWEST) == 2, "the test finds the limit in rv_page_3")
        d[key] = d[key].replace(NEWEST, "")
    clock = n(srv, "SELECT toString(toStartOfDay(now() + INTERVAL 1 DAY) - INTERVAL 1 MINUTE)")
    if midnight:
        check("now()" in d[key], "the test finds the clock in rv_page_3")
        d[key] = d[key].replace("now()", f"toDateTime('{clock}')")
    if not fresh_start(srv, cm):   # by the chart's own refresh, for the control too; the one under test is made below
        return
    # the oldest day of the audit log: 12 days back, or 13 when midnight has passed or the days were planted before 03:00
    oldest = int(n(srv, "SELECT dateDiff('day', min(toDate(Timestamp)), toDate(now())) FROM default.krateo_audit") or 0)
    back = 8 if midnight else oldest
    day = n(srv, f"SELECT toString(toDate(now()) - {back})")
    in_day = lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'")
    want = n(srv, f"SELECT count() FROM default.krateo_audit WHERE toDate(Timestamp) = '{day}'")
    srv.s("DROP VIEW default.rv_page_3 SYNC")
    if midnight:
        srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'")
        srv.s("INSERT INTO default.page_check_3 (checked_at, d, source_rows, page_rows, diff) SELECT toDateTime('" + clock + f"') - {EVERY} * (number + 1), '{day}', {want}, 0, {want} FROM numbers(3)")
        window = f"SELECT count() FROM default.page_check_3 WHERE d = '{day}' AND diff > 0 AND checked_at >= toDateTime('{clock}') - {5 * EVERY}"
        check(int(n(srv, window) or 0) >= 3, f"{label}: (setup) three checks with a difference are in the window that rv_page_3 looks at")
    else:
        for b in range(10, oldest + 1):
            srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{n(srv, f'SELECT toString(toDate(now()) - {b})')}'")
    left = n(srv, "SELECT count() FROM default.krateo_audit_page_data_3")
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
    ran = n(srv, "SELECT concat(toString(status), ' ', toString(last_success_time), ' ', exception) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'")
    fresh = n(srv, f"SELECT ifNull(max(last_success_time), toDateTime(0)) >= toDateTime(toDateTime64('{since}', 6)) FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'")
    info(f"RESULT {label}: {in_day()} rows for {want} records; rv_page_3: {ran}")
    show_overlap(srv, label, since)
    check(up is not None and made[0] and res and res[0][0] and fresh == "1", f"{label}: the fill ended without an error and the refresh ran ({res}, {made}, {ran})")
    if control:
        check(in_day() == "90", f"{label}: the day is there twice, so the check of the chart can be red ({in_day()} rows)")
        return
    check(in_day() == want and extra_days(srv) == [], f"{label}: every record once ({in_day()} rows)")
    if not midnight:
        rc, _ = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
        plant(srv, [row_json(tsfmt(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)), "awake", "userz")])
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'awake'") == "1", 4 * EVERY + 10)
        ok, msg = equal_to_source(srv, "now64(9) + INTERVAL 1 DAY")
        check(rc == 0 and got is not None and ok, f"{label}: the next run fills the other old days, and the first new record after the pause reaches the table ({got} s, {msg})")


def check_in_between(srv, cm):
    """A check is written while a refresh starts: the days to copy are then read after it and the table's rows to compare with before it. The refresh's own SELECT is asked by hand for what it would copy
    of a day that differs; for its second half the newest of three differing checks is hidden. CONTROL: the second half asks for three checks too, and the whole day would be copied again."""
    label = "a check written between the two halves of a refresh"
    if not fresh_start(srv, cm):
        return
    for v in ("rv_page_3", "rv_check_3"):
        srv.s(f"DROP VIEW default.{v} SYNC")
    day = n(srv, "SELECT toString(toDate(now()) - 3)")
    had = n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'")
    put(srv, f"toDateTime('{day} 20:00:00')", 1, "inbetween")
    create = cm["data"][next(k for k in cm["data"] if k.endswith("-view-rv_page_3-create.sql"))]
    take, held = re.search(r" SQL SECURITY DEFINER AS\n(.*)\nCOMMENT '", create, re.S).group(1).split(" WHERE (h, rn) NOT IN (")
    table = "FROM default.page_check_3 WHERE "
    three = re.search(r"toDate\(Timestamp\) IN \(SELECT d FROM default\.page_check_3 .*? HAVING count\(\) >= 3\)", take)
    one = re.search(r"toDate\(Timestamp\) IN \(SELECT d FROM default\.page_check_3 WHERE .*? AND diff > 0\)", held)
    if not check(had == "45" and three is not None and one is not None and held.count(table) == take.count(table) == 1, f"(setup) {day} has {had} rows, and the test finds both lists of days"):
        return
    srv.s("TRUNCATE TABLE default.page_check_3")
    now_ = n(srv, "SELECT toString(now())")
    srv.s(f"INSERT INTO default.page_check_3 (checked_at, d, source_rows, page_rows, diff) SELECT toDateTime('{now_}') - {EVERY} * number, '{day}', 46, 45, 1 FROM numbers(3)")
    unseen = lambda text: text.replace(table, f"{table}checked_at != toDateTime('{now_}') AND ")
    ask = lambda second: n(srv, f"SELECT count() FROM ({take} WHERE (h, rn) NOT IN ({second}) WHERE toDate(Timestamp) = '{day}'")
    got = {"nothing in between": ask(held), "a check in between": ask(unseen(held)), "control": ask(unseen(held.replace(one.group(0), three.group(0))))}
    late = int(n(srv, f"SELECT dateDiff('second', toDateTime('{now_}'), now())") or 999)
    check(late < 2 * EVERY, f"{label}: (setup) the three checks were young enough all the time ({late} s)")
    check(got["nothing in between"] == got["a check in between"] == "1", f"{label}: the refresh copies the one record that the table lacks and no other ({got})")
    check(got["control"] == "46", f"(control) {label}: with three checks asked for in both halves the whole day would be copied again ({got})")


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
    a, b = q("krateo_audit"), q("krateo_audit_page_data_3")
    diff = lambda x, y: n(srv, f"SELECT count() FROM (SELECT Timestamp, TraceId FROM default.{x} EXCEPT SELECT Timestamp, TraceId FROM default.{y})")
    x, y = diff("krateo_audit", "krateo_audit_page_data_3"), diff("krateo_audit_page_data_3", "krateo_audit")
    return a == b and x == "0" and y == "0" and a.split("/")[0] == a.split("/")[1], f"rows/distinct: source {a}, table {b}; only in source {x}, only in table {y}"


def next_refresh(srv, limit=400):
    """Waits for a refresh of rv_page_3 that started after this call and has ended."""
    t = n(srv, "SELECT toString(now())")
    seen = "SELECT count() FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3' AND last_success_time - toIntervalMillisecond(ifNull(last_success_duration_ms, 0)) > toDateTime('" + t + "')"
    return wait_until(lambda: n(srv, seen) == "1", limit, 1)


def slow_case(cm, control, per_row, fill=None):
    """The chart's steps with a slow refresh (a pause per row that it copies) and, with `fill`, slow fills. control: rv_page_3 without its limit to the newest days."""
    long_sleep = " SETTINGS function_sleep_max_microseconds_per_block = 600000000"
    d = dict(cm["data"])
    for k in d:
        if "-view-rv_page_3-" in k and k.endswith((".sql", ".pending")) and control:
            d[k] = d[k].replace(NEWEST, "")
        if k.endswith("-view-rv_page_3-create.sql"):
            # an older chart has no limit in the view: there the SELECT ends at its COMMENT
            end = " SETTINGS max_execution_time = " if " SETTINGS max_execution_time = " in d[k] else "\nCOMMENT '"
            check(d[k].count(end) == 1, "the test finds the end of rv_page_3's SELECT")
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
    """A refresh of rv_page_3 has been running for a second (one that copies nothing ends at once)."""
    run = lambda: n(srv, "SELECT status FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'") == "Running"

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
    srv.s("DROP VIEW default.rv_page_3 SYNC")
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
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'afterpause'") == "15", 180)
        check(got is not None, f"{label}: the first new records reach the table ({got} s)")
    verdict(srv, label, control, rc, log, since)


def refresh_is_stopped(srv, cm):
    """The limit in rv_page_3's text is what stops a refresh: with 5 seconds in its place a refresh of 45 ends with ClickHouse's timeout. Then the chart's own view copies the rest."""
    label = "a refresh that takes too long"
    put_days(srv, [1, 2, 11])   # not today: it may be shortly after midnight
    drop_page(srv)
    srv.load_schema(cm)
    srv.apply(extra_env={"SCHEMA_RUN": "job"})
    srv.s("DROP VIEW default.rv_page_3 SYNC")
    slow = slow_case(cm, False, 3)
    d = slow["data"]
    key = next(k for k in d if k.endswith("-view-rv_page_3-create.sql"))
    if not check(d[key].count(f"max_execution_time = {REFRESH_LIMIT}") == 1, f"{label}: the test finds the limit in rv_page_3"):
        return
    made = srv.cli(d[key].replace(f"max_execution_time = {REFRESH_LIMIT}", "max_execution_time = 5"), "page_ddl")
    put(srv, "now()", 15, "toolong")
    why = lambda: n(srv, "SELECT exception FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'")
    got = wait_until(lambda: "TIMEOUT_EXCEEDED" in why() or "Code: 159" in why(), 60, 1)
    info(f"RESULT {label}: stopped after {got} s of waiting: {why()[:200]}")
    check(made[0] and got is not None, f"{label}: the server stops it ({made})")
    srv.s("DROP VIEW default.rv_page_3 SYNC")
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
    busy = n(srv, "SELECT status FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'")
    start = n(srv, "SELECT toString(now())")
    rc, log = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
    end = n(srv, "SELECT toString(now())")
    info(f"{label}: the run went from {start} to {end}; the refresh was {busy} when it began; day {day}")
    check(start[:13] != end[:13], f"{label}: (setup) the hour passed during the run ({start}, {end})")
    if control or what == "release":
        check(busy == "Running", f"{label}: (setup) a refresh was copying when the hour passed ({busy})")
    verdict(srv, label, control, rc, log, since)
    check(n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'late'") == ("30" if control else "15"), f"{label}: the late records are in the table {'twice' if control else 'once'}")


def list_before_midnight(srv, cm, t):
    """A run over dropped tables makes its list of days before midnight; the oldest of them turns nine days old before rv_page_3 is created."""
    label = "a day turns nine days old between the list and the creation of rv_page_3"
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
    check(first[:10] < made[:10] and f"backfill-recent: day {day} filled" in log, f"{label}: (setup) the list was made before midnight (first INSERT {first}), rv_page_3 after it ({made}), and {day} was on the list")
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
    check_in_between(srv, cm)
    refresh_and_old_days(srv, cm)


PAGE_OBJECTS = ("krateo_audit", "krateo_audit_page", "krateo_audit_page_data_3", "krateo_audit_page_state", "page_check_3", "rv_check_3", "rv_page_3")


def page_objects(srv):
    return n(srv, "SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND name IN "
                  f"({', '.join(repr(x) for x in PAGE_OBJECTS)})").split(",")


def page_off_and_on(srv, cm, cm_off):
    """auditPage.enabled false on a server that has the page, a second run, and the page on again. Counts are of the two tables, which stay."""
    tables = ["krateo_audit", "krateo_audit_page_data_3", "page_check_3"]
    count = lambda t: int(n(srv, f"SELECT count() FROM default.{t}"))
    check(page_objects(srv) == sorted(PAGE_OBJECTS), "before: the three tables and the four views exist")
    # the counter-test: the statement goes through the login's rights, so a login without them leaves the view
    ok, out = srv.cli("DROP VIEW IF EXISTS default.rv_page_3 SYNC", "chart_ddl")
    check(not ok and "rv_page_3" in page_objects(srv), f"(control) chart_ddl may not drop the page's view ({out[:80]})")
    differ = differing(srv)
    check(differ == [], f"before: the table equals the source ({differ})")
    audit, data = count("krateo_audit"), count("krateo_audit_page_data_3")
    srv.load_schema(cm_off)
    rc, log = srv.apply()
    check(rc == 0 and page_objects(srv) == tables, f"auditPage.enabled false: the four views are gone and the tables are there (rc {rc}, {page_objects(srv)})")
    check(count("krateo_audit") == audit and count("krateo_audit_page_data_3") >= data, "no row of the audit log or of the page's table is gone")
    before = count("page_check_3")
    time.sleep(3 * EVERY)
    check(count("page_check_3") == before, f"nothing refreshes any more ({before} rows in page_check_3, {count('page_check_3')} after three intervals)")
    t = mark(srv)
    rc, log = srv.apply()
    no_ddl(srv, t, rc, "a second run with the page off")
    plant(srv, [row_json(tsfmt(dt.datetime.utcnow() - dt.timedelta(hours=6, minutes=i)), "whileoff", "userw") for i in range(7)])
    off_rows = lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'whileoff'")
    time.sleep(2 * EVERY)
    check(off_rows() == "0", f"with the page off, records that arrive are not copied ({off_rows()} of 7)")
    srv.load_schema(cm)
    rc, log = srv.apply()
    check(rc == 0 and page_objects(srv) == sorted(PAGE_OBJECTS), f"the page on again: the views are back (rc {rc}, {page_objects(srv)})")
    got = wait_until(lambda: off_rows() == "7", 4 * EVERY + 20)
    check(got is not None, f"the seven records that arrived while the page was off are in the table, once each ({off_rows()}, {got} s)")
    a, b = (n(srv, f"SELECT count() FROM default.{t} WHERE Timestamp < now() - INTERVAL 2 MINUTE") for t in ("krateo_audit", "krateo_audit_page_data_3"))
    after = differing(srv)
    check(a == b and after == differ, f"and the table equals the source as before the switch: source {a}, table {b}, no record differs ({after})")


STATE_NEVER = "2200-01-01 00:00:00.000000000"   # complete_from while the table is not complete
STATE_RIGHTS = {"page_ddl": ", CREATE VIEW, DROP VIEW ON default.krateo_audit_page_state", "page_view": ", SHOW TABLES ON default.krateo_audit_page",
                "snowplow_reader": ", SELECT ON default.krateo_audit_page_state"}   # what the three statements hold for the state
SETTLED = f"now() - INTERVAL {UNSEEN} SECOND"   # younger records are still on their way into the table
PERIODS = (1, 7, 9, 14, 18, 30, 34, 38)   # days back; 9 begins before the first moment of the oldest day that the check counts


def state(srv, user="snowplow_reader"):
    """(reads_table, complete_from) as the page's login reads them; None when the view is missing or fails."""
    ok, out = srv.cli("SELECT reads_table, toString(complete_from) FROM default.krateo_audit_page_state FORMAT TSVRaw", user)
    got = tuple(out.split("\t")) if ok else ()
    return got if len(got) == 2 and "\n" not in out else None


def whole_state(srv):
    """The row's three values from one question, as a reader asks: the switch must not fall between two questions. None: refused, or no such view."""
    ok, out = srv.cli("SELECT reads_table, toString(complete_from), columns_version FROM default.krateo_audit_page_state FORMAT TSVRaw", "snowplow_reader")
    return tuple(out.strip().split("\t")) if ok and out.strip() else None


def column_set(srv):
    return n(srv, "SELECT columns_version FROM default.krateo_audit_page_state", "snowplow_reader")


def day_start(srv, back):
    """The first moment of the day `back` days ago (the server's days), in UTC."""
    return n(srv, f"SELECT toString(toTimeZone(toDateTime64(toDate(now()) - toIntervalDay({back}), 9), 'UTC'))")


def differs_from(srv, table, since):
    """How many settled records from `since` on krateo_audit and `table` do not hold equally often: one that is missing counts once, one that is there twice too."""
    end = n(srv, f"SELECT toString(toTimeZone(toDateTime64({SETTLED}, 9), 'UTC'))")   # one moment for both tables
    t = f"Timestamp >= toDateTime64('{since}', 9, 'UTC') AND Timestamp < toDateTime64('{end}', 9, 'UTC')"
    return n(srv, f"SELECT sum(abs(c)) FROM (SELECT sum(k) AS c FROM (SELECT Timestamp, TraceId, toInt64(1) AS k FROM default.krateo_audit WHERE {t} UNION ALL SELECT Timestamp, TraceId, toInt64(-1) AS k FROM default.{table} WHERE {t}) GROUP BY Timestamp, TraceId)")


def lacking(srv, since):
    """How many settled records from `since` on the table lacks or holds too often."""
    return differs_from(srv, "krateo_audit_page_data_3", since)


def by_the_rule(srv, need=int(LAST), again=False):
    """What a reader that keeps the rule of docs/audit-page-table.md gets for eight periods, beside krateo_audit's own rows: the count and a sum over all columns, so neither a missing record nor one
    that is there twice nor a wrong value passes. [(days back, asked, got, right)] of the wrong ones. need: the set of columns that the reader needs.
    again: where the question to the view fails it asks krateo_audit, as the rule says; without it a failure is a finding, because nothing changes meanwhile."""
    wrong, cols = [], listed_columns(ROOT[0], need)
    rows = f"count(), sum(cityHash64({', '.join(f'toString({c})' for c, _ in cols)}))"
    log_ = f"(SELECT {', '.join(f'{e_} AS {c}' if e_ != c else c for c, e_ in cols)} FROM default.krateo_audit)"
    for back in PERIODS:
        start = n(srv, f"SELECT toString(toTimeZone(now64(9) - INTERVAL {back} DAY, 'UTC'))")
        end = n(srv, f"SELECT toString(toTimeZone(toDateTime64({SETTLED}, 9), 'UTC'))")   # one moment for both questions
        period = f"Timestamp >= toDateTime64('{start}', 9, 'UTC') AND Timestamp < toDateTime64('{end}', 9, 'UTC')"
        st = whole_state(srv)
        ask = "default.krateo_audit_page" if st and st[0] == "1" and start >= st[1] and int(st[2]) >= need else log_
        ok, got = srv.cli(f"SELECT {rows} FROM {ask} WHERE {period}", "snowplow_reader")
        if again and not ok:
            ok, got = srv.cli(f"SELECT {rows} FROM {log_} WHERE {period}", "snowplow_reader")
        right = n(srv, f"SELECT {rows} FROM {log_} WHERE {period}")
        if not ok or got != right:
            wrong.append((back, "krateo_audit" if ask == log_ else "krateo_audit_page", got, right))
    return wrong


def expect_state(srv, label, reads, back, limit=5, early=False, columns=LAST):
    """The state is (reads, the start of the day `back` days ago; None = not complete) within `limit` seconds, the table holds everything from there on, and the rule gives the right counts.
    early: the day before is not complete, so a complete_from one day too early would be found here."""
    want = lambda: (str(reads), STATE_NEVER if back is None else day_start(srv, back))
    got = wait_until(lambda: state(srv) == want(), limit, 1)
    st = state(srv)
    good = check(got is not None, f"{label}: reads_table {reads}, complete from {'never' if back is None else f'{back} days back'} ({st}, after {got} s)")
    good &= check(column_set(srv) == columns, f"{label}: columns_version {columns} ({column_set(srv)})")
    if st and st[1] != STATE_NEVER:
        good &= check(lacking(srv, st[1]) == "0", f"{label}: from there on the table lacks no record and holds none twice ({lacking(srv, st[1])})")
    if early:
        miss = lacking(srv, day_start(srv, back + 1))
        good &= check(miss.isdigit() and int(miss) > 0, f"(control) {label}: one day earlier {miss} records differ, so a complete_from one day too early is found")
    wrong = by_the_rule(srv)
    return good & check(wrong == [], f"{label}: a reader that keeps the rule gets krateo_audit's rows for every period ({wrong or f'all {len(PERIODS)}'})")


class Watch:
    """Reads the state again and again while something else runs. A finding is a day that lacked records, or held too many, both before and after one reading and lies in what that reading called complete."""

    def __init__(self, srv):
        self.srv, self.seen, self.bad, self.stop = srv, [], [], False
        self.th = threading.Thread(target=self.go)

    def days(self):
        q = (f"SELECT toString(toTimeZone(toDateTime64(d, 9), 'UTC')) FROM (SELECT d FROM (SELECT toDate(Timestamp) AS d, count() AS a, 0 AS b FROM default.krateo_audit WHERE Timestamp < {SETTLED} "
             f"GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, 0 AS a, count() AS b FROM default.krateo_audit_page_data_3 WHERE Timestamp < {SETTLED} GROUP BY d) GROUP BY d HAVING sum(a) != sum(b))")
        ok, out = self.srv.cli(q)
        return set(out.split("\n")) - {""} if ok else None   # None: the table is not there; its state cannot be read then either

    def go(self):
        while not self.stop:
            before, st, after = self.days(), state(self.srv), self.days()
            if st not in self.seen[-1:]:
                self.seen.append(st)
            if st and st[0] == "1" and before is not None and after is not None:
                self.bad += [(st, d) for d in before & after if d >= st[1]]

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *_):
        self.stop = True
        self.th.join()

    def result(self, label, allowed=None):
        check(bool(self.seen) and self.bad == [], f"{label}: no reading called a day complete that lacked records or held too many ({len(self.seen)} different readings in a row, findings {self.bad[:3] or 'none'})")
        if allowed is not None:
            check(set(self.seen) <= set(allowed), f"{label}: only the expected readings ({self.seen})")


def without_state(cm):
    """The schema ConfigMap of a chart without the state, as up to 0.1.144."""
    return dict(cm, data={k: v for k, v in cm["data"].items() if "-view-krateo_audit_page_state-" not in k})


def one_day_early(cm):
    """The control: a chart whose complete_from is one day too early."""
    return changed_view(cm, "-view-krateo_audit_page_state-ready", "newer_gap + 1), 9)", "newer_gap + 1) - 1, 9)", query_key="-ready.sql")


def state_cases(B, srv, usersd, chc, cm, cm_src, cm_off, deeper, flatter, whole):
    """The state in every condition of the table. whole False: the cases in which the days' limits matter, for a second time zone."""
    euc = chc["spec"]["settings"]["extraUsersConfig"]
    before = copy.deepcopy(euc)
    for user, end in STATE_RIGHTS.items():
        g = before["users"][user]["grants"][0]
        check(g["query"].count(end) == 1, f"(setup) {user}'s statement holds the rights for the state once")
        g["query"] = g["query"].replace(end, "")
    cron = {"SCHEMA_RUN": "cronjob"}

    def users(which):
        with open(usersd, "w") as f:   # the same file, in place: the server sees it through its mount
            yaml.safe_dump(which, f, sort_keys=True)
        srv.s("SYSTEM RELOAD CONFIG")
        has = "1" if which is euc else "0"
        return wait_until(lambda: srv.cli("CHECK GRANT SELECT ON default.krateo_audit_page_state", "snowplow_reader") == (True, has), 60, 0.5) is not None

    def run(cm_x, label, want_rc=0, **env):
        srv.load_schema(cm_x)
        rc, log = srv.apply(extra_env={**cron, **env})
        check(rc == want_rc, f"{label}: the schema's run exits {want_rc} (rc {rc})")
        if rc != want_rc:
            info("; ".join(l[:300] for l in log.splitlines() if "last answer" in l)[:1500])
        return log

    def checks(more=4):
        since = n(srv, "SELECT toString(now())")
        got = wait_until(lambda: int(n(srv, f"SELECT count(DISTINCT checked_at) FROM default.page_check_3 WHERE checked_at > toDateTime('{since}')") or 0) >= more, 20 * EVERY)
        check(got is not None, f"(setup) {more} more checks ({got} s)")

    def days(some):
        for b in some:
            put(srv, "greatest(toStartOfDay(now()), now() - INTERVAL 10 MINUTE)" if b == 0 else f"toStartOfDay(now() - INTERVAL {b} DAY) + INTERVAL 12 HOUR", 20, f"day{b}")
    drop_day = lambda b: srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{n(srv, f'SELECT toString(toDate(now()) - {b})')}'")

    def expired(back):
        """The table drops the day `back` days ago by its expiry."""
        def gone():
            srv.s("OPTIMIZE TABLE default.krateo_audit_page_data_3 FINAL")
            return n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = toDate(now()) - {back}") == "0"
        return wait_until(gone, 90, 3) is not None and lacking(srv, day_start(srv, back)) not in ("", "0")
    text_of = lambda end: cm["data"][next(k for k in sorted(cm["data"]) if k.endswith(end))]

    def fill(back, swap=("", "")):
        """The day `back` days ago, filled by hand with the chart's own statement for an older day."""
        return srv.cli(text_of("-backfill-depth.sql").replace("@DAY@", n(srv, f"SELECT toString(toDate(now()) - {back})")).replace(*swap), "page_ddl")

    def let_go():
        """The refresh has let go of the oldest of the nine days, or is about to, or midnight has just passed (docs/audit-page-table.md, "Who writes which day")."""
        return n(srv, "SELECT toHour(now() + INTERVAL 10 MINUTE) IN (23, 0)") == "1"

    def refresh_error(*texts):
        """Waits until a refresh of rv_page_3 ends with one of these texts in its error: (seconds or None, the error)."""
        why = lambda: n(srv, "SELECT exception FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'")
        got_ = wait_until(lambda: any(t in why() for t in texts), 6 * EVERY, 1)
        return got_, why()[:200]

    def stopped_together(tag):
        """Both refreshes are stopped at once, and then a record arrives that is a little too young to have been counted by the last check. Returns the readings of the state that vouched for it although
        it was older than the document's limit, the age of the last check when the state ended, and how often it was read."""
        for v in ("rv_page_3", "rv_check_3"):
            srv.s(f"SYSTEM STOP VIEW default.{v}")
        time.sleep(2)
        newest = lambda: n(srv, "SELECT toString(max(checked_at)) FROM default.page_check_3")
        last, found, read = newest(), [], []
        put(srv, f"toDateTime('{last}') - INTERVAL 115 SECOND", 1, tag)

        def ended():
            owed = n(srv, f"SELECT count() FROM default.krateo_audit WHERE LogAttributes['krateo.action'] = '{tag}' AND Timestamp < now() - INTERVAL {UNSEEN} SECOND")   # asked before the state
            read.append(state(srv))
            if owed == "1" and read[-1] and read[-1][1] != STATE_NEVER:
                found.append(read[-1])
            return read[-1] and read[-1][1] == STATE_NEVER
        wait_until(ended, 13 * EVERY, 1)
        age = int(n(srv, f"SELECT dateDiff('second', toDateTime('{last}'), now())") or 999)
        check(newest() == last and read[0] == ("1", day_start(srv, 35)), f"(setup) no check ran meanwhile, and right after the stop the state still vouched ({last}, {read[0]})")
        for v in ("rv_page_3", "rv_check_3"):
            srv.s(f"SYSTEM START VIEW default.{v}")
        return found, age, len(read)
    state_lines = lambda log: re.findall(r"view-krateo_audit_page_state-(\w+): applied", log)
    step_ = lambda text: info(f"--- {text}")

    step_("a server that has not loaded the new rights yet")
    check(users(before), "(setup) the server has the users of the chart before")
    log = run(cm, "the new rights never come", 1, SCHEMA_ACCESS_WAIT="6", SCHEMA_ACCESS_STEP="2")
    check(re.findall(r"FAILED step \d+-(\S+)", log) == ["view-krateo_audit_page_state-wait"] and page_objects(srv) == sorted(set(PAGE_OBJECTS) - {"krateo_audit_page_state"}),
          f"without them every other step runs, and the run names the one that waits ({re.findall(r'FAILED step (.*?) ', log)}, {page_objects(srv)})")
    srv.load_schema(cm)
    box, since = [], mark(srv)
    th = threading.Thread(target=lambda: box.append(srv.apply(extra_env=cron)))
    th.start()
    def refused():
        srv.s("SYSTEM FLUSH LOGS")
        return n(srv, "SELECT count() > 0 FROM system.query_log WHERE user = 'page_ddl' AND exception_code = 497 AND query LIKE 'CREATE OR REPLACE VIEW default.krateo_audit_page_state%' "
                      f"AND event_time_microseconds >= toDateTime64('{since}', 6)") == "1"
    still = wait_until(refused, 90, 1) is not None and th.is_alive()
    loaded = users(euc)
    th.join()
    check(still and loaded and box[0][0] == 0 and state(srv) is not None, f"they come while a run waits: the same run makes the view and exits 0 (rc {box[0][0]}, {state(srv)})")
    expect_state(srv, "first install, an empty audit log", 0, None)
    kinds = n(srv, "SELECT concat(toTypeName(reads_table), '; ', toTypeName(complete_from), '; ', toTypeName(columns_version)) FROM default.krateo_audit_page_state FORMAT TSVRaw")
    check(kinds == "UInt8; DateTime64(9, 'UTC'); UInt16", f"one row, three values, with these types: {kinds}")
    check(srv.cli("SELECT count() FROM default.krateo_audit_page_data_3", "snowplow_reader")[0] is False, "the page's login still has no right on the table behind it")

    def first_fill(cm_x, label, back, early=False):
        """From no page object at all to the switch."""
        drop_page(srv)
        with Watch(srv) as w:
            run(dict(cm_x, data={k: v for k, v in cm_x["data"].items() if "-view-krateo_audit_page-table." not in k}), f"{label}, the first fill")   # a long fill can outlast three checks
        w.result(f"{label}, the first fill", [None, ("0", STATE_NEVER)])
        expect_state(srv, f"{label}, filled, not switched yet", 0, None)
        checks()
        with Watch(srv) as w:
            run(cm_x, f"{label}, the switch")
        w.result(f"{label}, reads_table and complete_from change at once", [("0", STATE_NEVER), ("1", day_start(srv, back))])
        check(view_reads(srv) == "table", f"{label}: the page's view reads the table")
        return expect_state(srv, label, 1, back, early=early)

    if whole:
        step_("an audit log of three days")
        days(range(0, 3))
        first_fill(cm, "an audit log of three days", 8)
        days(range(3, 41))
    else:
        days(range(0, 41))
    step_("an audit log of 41 days, a table of 35")
    first_fill(cm, "35 of 41 days", 35, early=True)
    t_ = mark(srv)
    srv.load_schema(cm)
    no_ddl(srv, t_, srv.apply(extra_env=cron)[0], "the next run issues no DDL")
    srv.s("SYSTEM FLUSH LOGS")
    info("RESULT a reading of the state (rows, bytes, ms): " + n(srv, "SELECT concat(toString(read_rows), ', ', toString(read_bytes), ', ', toString(query_duration_ms)) FROM system.query_log WHERE type = 'QueryFinish' AND user = 'snowplow_reader' "
                                                                 "AND query LIKE 'SELECT reads_table, toString%' ORDER BY event_time_microseconds DESC LIMIT 1"))
    run(one_day_early(cm), "(control) a chart whose text is one day early")
    st = state(srv)
    check(st == ("1", day_start(srv, 36)) and int(lacking(srv, st[1])) > 0, f"(control) its complete_from is one day too early and the comparison finds it ({st}, {lacking(srv, st[1]) if st else None} records)")
    run(cm, "the chart's own text again")
    expect_state(srv, "the chart's own text again", 1, 35)

    step_("an older day is taken out of the table and filled again")
    drop_day(20)
    expect_state(srv, "an older day without rows, before any run", 1, 19, early=True)
    with Watch(srv) as w:
        log = run(slowed(cm, 2.25), "the day is filled")
    w.result("the day is filled", [("1", day_start(srv, 19)), ("1", STATE_NEVER), ("1", day_start(srv, 35))])
    check(state_lines(log) == ["wait", "ready"] and ("1", STATE_NEVER) in w.seen, f"the state is taken back before the fill and given again after it ({state_lines(log)}, {w.seen})")
    expect_state(srv, "the day is filled", 1, 35)

    step_("a fill that stops in the middle of an older day")
    drop_day(20)
    holder = threading.Thread(target=lambda: srv.cli("SELECT sleep(60)", "page_ddl", settings=("--query_id", LOCK_ID, "--function_sleep_max_microseconds_per_block=100000000")))
    holder.start()
    check(wait_until(lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{LOCK_ID}'") == "1", 10, 0.2) is not None, "(setup) a query holds the fill's id")
    log = run(cm, "the fill is left to another run", SCHEMA_BUSY_WAIT="2", SCHEMA_BUSY_STEP="1")
    srv.s(f"KILL QUERY WHERE query_id = '{LOCK_ID}' SYNC")
    holder.join()
    key = next(k for k in sorted(cm["data"]) if k.endswith("-backfill-depth.sql"))
    r = srv.cli(cm["data"][key].replace("@DAY@", n(srv, "SELECT toString(toDate(now()) - 20)")).rstrip() + " LIMIT 7", "page_ddl")
    check(r[0] and state_lines(log) == ["wait"] and "view-krateo_audit_page_state-ready: not yet" in log, f"(setup) the day holds 7 of 20 records ({r}, {state_lines(log)})")
    expect_state(srv, "an older day filled in part", 1, None)
    run(cm, "the next run completes the day")
    expect_state(srv, "the next run completes the day", 1, 35)

    step_("a record that arrives late for an older day")
    put(srv, "toStartOfDay(now() - INTERVAL 15 DAY) + INTERVAL 13 HOUR", 1, "late15")
    st = state(srv)
    info(f"RESULT late record, older day: until the next run complete_from is {st}, and the table lacks {lacking(srv, st[1]) if st else None} record (docs/audit-page-table.md names this limit)")
    log = run(cm, "the next run copies it")
    check(state_lines(log) == ["wait", "ready"], f"the run takes the state back while it copies the record ({state_lines(log)})")
    expect_state(srv, "a late record for an older day, after the next run", 1, 35)

    step_("the table is dropped and made again")
    srv.s("DROP TABLE default.krateo_audit_page_data_3 SYNC")
    st = state(srv)
    check(st is None, f"without the table the state cannot be read: the reader asks krateo_audit ({st})")
    check(by_the_rule(srv) == [], "and gets the right counts")
    with Watch(srv) as w:
        run(slowed(cm, 2.25), "the table is made again")
        got = wait_until(lambda: state(srv) == ("1", day_start(srv, 35)) or (let_go() and state(srv) == ("1", day_start(srv, 7))), 40 * EVERY, 2)
        near_midnight = let_go()
    w.result("the table is made again while the page's view names it")
    check(got is not None and len(w.seen) > 2, f"in the end it is complete again, or, near midnight, from the day on that the refresh still writes ({got} s, {w.seen})")
    if near_midnight:
        # rv_page_3 has outlived the table, so the refresh fills the newest days, and from 23:00 on it leaves the oldest of them to the first run after midnight
        info(f"between 22:50 and 00:50 the oldest day is copied by hand ({state(srv)})")
        srv.s("SYSTEM STOP VIEW default.rv_page_3")   # one writer at a time
        idle = wait_until(lambda: n(srv, "SELECT status FROM system.view_refreshes WHERE database = 'default' AND view = 'rv_page_3'") == "Disabled", 60, 1)
        check(idle is not None and all(fill(b)[0] for b in (8, 9)), "(setup) the day is filled by hand, also when midnight has just passed")
        srv.s("SYSTEM START VIEW default.rv_page_3")
        wait_until(lambda: state(srv) == ("1", day_start(srv, 35)), 30 * EVERY, 2)
    expect_state(srv, "the table is made again", 1, 35)

    step_("the oldest day that the check counts, from its first moment on")
    srv.s("SYSTEM STOP VIEW default.rv_page_3")   # so that nothing heals the day before it has been looked at
    first_moment = "toStartOfDay(now() - INTERVAL 8 DAY)"
    in_part = COUNTED.replace(" AND Timestamp < ", " AND Timestamp > now() - INTERVAL 8 DAY AND Timestamp < ")
    run(changed_view(cm, "-view-rv_check_3-", COUNTED, in_part, times=2), "(control) a check that counts that day in part")
    put(srv, f"{first_moment} + INTERVAL 1 SECOND", 5, "early8")
    checks(2)
    st, wrong = state(srv), by_the_rule(srv)
    check(st == ("1", day_start(srv, 35)) and lacking(srv, st[1]) == "5" and [x[0] for x in wrong][:1] == [9], f"(control) the state vouches for the day that lacks five records, and both comparisons find it ({st}, {wrong[:1]})")
    run(cm, "the chart's own check")
    expect_state(srv, "five late records at the start of the day eight days back", 1, 7, limit=3 * EVERY, early=True)
    r = fill(8)
    check(r[0], f"(setup) the day is filled by hand ({r})")
    expect_state(srv, "they are copied", 1, 35, limit=3 * EVERY)
    srv.s("INSERT INTO default.krateo_audit_page_data_3 SELECT * FROM default.krateo_audit_page_data_3 WHERE c_action = 'early8'")
    check(n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'early8'") == "10", "(setup) the five rows are there twice")
    expect_state(srv, "five rows twice at the start of the day eight days back", 1, 7, limit=3 * EVERY, early=True)
    drop_day(8)
    r = fill(8)
    check(r[0], f"(setup) the day is dropped and filled by hand ({r})")
    expect_state(srv, "the day is right again", 1, 35, limit=3 * EVERY)
    # the hour before midnight: what the check's own SELECT gives when its clock says 23:30
    put(srv, f"{first_moment} + INTERVAL 2 SECOND", 1, "hour8")
    counts = re.search(r" SQL SECURITY DEFINER AS\n(.*)\nCOMMENT '", text_of("-view-rv_check_3-create.sql"), re.S).group(1)
    half_past = "toDateTime('" + n(srv, "SELECT toString(toDate(now()))") + " 23:30:00')"
    at_half_past = lambda q: n(srv, f"SELECT concat(toString(count()), ' ', toString(sum(diff))) FROM ({q.replace('now()', half_past)}) WHERE d = toDate({half_past}) - 8")
    seen = at_half_past(counts), at_half_past(counts.replace("toDate(now()) - 8", "toDate(now() + INTERVAL 1 HOUR) - 8"))
    check(seen == ("1 1", "0 0"), f"at 23:30, when the refresh has let go of that day, the check still counts it and finds the record; (control) with the refresh's limit it would not ({seen})")
    # first the check has to see it: until then the state is the one from before the record (docs: until the next check)
    expect_state(srv, "a record at the start of that day", 1, 7, limit=3 * EVERY, early=True)
    if let_go():
        info("between 22:50 and midnight the refresh lets go of that day, so the record is copied by hand and the refresh is not judged")
        check(fill(8)[0], "(setup) the day is filled by hand")   # before the refresh runs again: one writer at a time
    srv.s("SYSTEM START VIEW default.rv_page_3")
    expect_state(srv, "a record at the start of that day is copied", 1, 35, limit=30 * EVERY)
    if not whole:
        return

    step_("the newest days")
    drop_day(3)
    expect_state(srv, "a newer day is taken out, before the next check", 1, 2, limit=3, early=True)
    expect_state(srv, "the refresh has copied it", 1, 35, limit=20 * EVERY)
    srv.s("SYSTEM STOP VIEW default.rv_page_3")
    t0 = time.time()
    put(srv, "toStartOfDay(now() - INTERVAL 2 DAY) + INTERVAL 13 HOUR", 1, "late2")
    expect_state(srv, "a late record for a newer day, the refresh stopped", 1, 1, limit=3 * EVERY, early=True)
    info(f"RESULT late record, newer day: seen by the state within {time.time() - t0:.0f} s, checks every {EVERY} s")
    put(srv, "now() - INTERVAL 4 MINUTE", 5, "stopped")
    at = n(srv, "SELECT toDate(now() - INTERVAL 4 MINUTE) = toDate(now())")
    expect_state(srv, "the refresh stopped, newer records are missing", 1, -1 if at == "1" else 0, limit=3 * EVERY)
    srv.s("SYSTEM START VIEW default.rv_page_3")
    expect_state(srv, "the refresh runs again", 1, 35, limit=30 * EVERY)
    srv.s("SYSTEM STOP VIEW default.rv_check_3")
    expect_state(srv, f"no check for {CHECK_LATE} s", 1, None, limit=CHECK_LATE + 2 * EVERY)
    srv.s("SYSTEM START VIEW default.rv_check_3")
    expect_state(srv, "the check runs again", 1, 35, limit=6 * EVERY)

    step_("both refreshes stop together")
    trusted = lambda seconds: f"INTERVAL {seconds} SECOND), 0) AS fresh_checks"
    run(changed_view(cm, "-view-krateo_audit_page_state-ready", trusted(CHECK_LATE), trusted(10 * EVERY), query_key="-ready.sql"), "(control) a state that trusts a check for ten intervals")
    found, age, times = stopped_together("bothctl")
    check(found != [], f"(control) it vouches for a record that is missing and older than {UNSEEN} s, and the comparison finds it ({len(found)} of {times} readings, until the last check was {age} s old)")
    expect_state(srv, "both run again", 1, 35, limit=30 * EVERY)
    run(cm, "the chart's own state")
    found, age, times = stopped_together("both")
    info(f"RESULT both refreshes stopped: the state ended {age} s after the last check, {times} readings")
    check(found == [] and age <= CHECK_LATE + EVERY, f"no reading vouched for a missing record older than {UNSEEN} s, and the state says 'not complete' once the last check is {CHECK_LATE} s old ({found[:1] or 'none'}, {age} s)")
    expect_state(srv, "both run again, the chart's own state", 1, 35, limit=30 * EVERY)

    step_("limits of memory and disk")
    srv.s("SYSTEM FLUSH LOGS")
    fills = n(srv, f"SELECT concat(toString(count() > 0), ' ', toString(countIf(Settings['max_memory_usage'] != '{MEMORY}'))) FROM system.query_log WHERE query_id = '{LOCK_ID}' AND query_kind = 'Insert' AND type = 'QueryFinish'")
    check(fills == "1 0", f"every fill ran with its limit of memory ({fills}: fills seen, fills without it)")
    full, little = f"max_memory_usage = {MEMORY}", "max_memory_usage = 1, max_untracked_memory = 1"
    r = fill(20, (full, little))
    check(r == (False, "241"), f"the limit in the fill's text is the one that holds: with one byte it ends with error 241 ({r})")
    run(changed_view(cm, "-view-rv_page_3-", full, little), "(setup) a refresh that may take one byte")
    short = lambda: -1 if n(srv, "SELECT toDate(now() - INTERVAL 4 MINUTE) = toDate(now())") == "1" else 0
    put(srv, "now() - INTERVAL 4 MINUTE", 5, "nomemory")
    got, why = refresh_error("Code: 241", "MEMORY_LIMIT_EXCEEDED")
    check(got is not None, f"the limit in the refresh's text is the one that holds ({got} s, {why})")
    expect_state(srv, "a refresh without memory", 1, short(), limit=3 * EVERY)
    run(cm, "the chart's own refresh")
    expect_state(srv, "the chart's own refresh has copied the records", 1, 35, limit=30 * EVERY)
    need_free = lambda v: srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 MODIFY SETTING min_free_disk_bytes_to_perform_insert = {v}")
    out = need_free(10 ** 15)
    put(srv, "now() - INTERVAL 4 MINUTE", 5, "nodisk")
    had = n(srv, "SELECT count() FROM default.krateo_audit WHERE LogAttributes['krateo.action'] = 'nodisk'")
    got, why = refresh_error("Code: 243", "NOT_ENOUGH_SPACE")
    check(not out.startswith("ERR") and had == "5" and got is not None, f"with less free disk than the table asks for, krateo_audit takes the records and the table takes none ({had} of 5, {got} s, {why or out})")
    expect_state(srv, "the table takes no insert", 1, short(), limit=3 * EVERY)
    need_free(MIN_FREE)
    expect_state(srv, "the table takes inserts again", 1, 35, limit=30 * EVERY)

    step_("auditPage.read source, and back")
    run(cm_src, "read source")
    expect_state(srv, "read source", 0, None)
    checks()
    run(cm, "read auto")
    expect_state(srv, "read auto again", 1, 35)

    step_("the view is missing, and a view with other columns")
    srv.s("DROP VIEW default.krateo_audit_page SYNC")
    expect_state(srv, "the page's view is missing", 0, None, columns="0")
    checks()
    run(with_gap_columns(cm), "a view with four more columns")
    expect_state(srv, "a view with a set of columns that has no number here", 1, 35, columns="0")
    run(cm, "the chart's own view again")
    expect_state(srv, "the chart's own view again", 1, 35)

    step_("auditPage.depthDays")
    run(flatter, "20 days")
    expect_state(srv, "20 days instead of 35", 1, 20)
    run(cm, "35 days")
    expect_state(srv, "35 days again", 1, 35)
    run(deeper, "60 days")
    expect_state(srv, "60 days, over a table made for 35: its expiry decides", 1, 35)
    check(expired(39), "(control) the table has dropped what is too old for it")
    expect_state(srv, "60 days, after the table has dropped what is too old for it", 1, 35)
    first_fill(deeper, "60 days, a new table, an audit log of 41 days", 40)
    run(cm, "35 days over the deeper table")
    expect_state(srv, "35 days over the deeper table", 1, 35)
    srv.s("ALTER TABLE default.krateo_audit_page_data_3 MODIFY TTL toDateTime(Timestamp) + toIntervalDay(22)")
    expect_state(srv, "the table's expiry is 22 days", 1, 20)
    check(expired(24), "(control) the table has dropped the older rows")
    expect_state(srv, "the table's expiry is 22 days, older rows are gone", 1, 20)
    srv.s("ALTER TABLE default.krateo_audit_page_data_3 REMOVE TTL")
    expect_state(srv, "an expiry that cannot be read", 1, None)

    step_("auditPage.enabled false, and true")
    run(cm_off, "the page off")
    check(state(srv) is None and page_objects(srv) == ["krateo_audit", "krateo_audit_page_data_3", "page_check_3"], f"the state is removed with the other views ({page_objects(srv)})")
    check(by_the_rule(srv) == [], "without the views the rule gives krateo_audit's counts")
    first_fill(cm, "the page on again, a new table", 35)

    step_("the chart before this one, and forward")
    check(users(before), "(setup) the server has the users of the chart before")
    t_ = mark(srv)
    run(without_state(cm), "the chart before")
    no_ddl(srv, t_, 0, "the chart before leaves the view where it is")
    check(state(srv) is None and by_the_rule(srv) == [] and view_reads(srv) == "table", f"there the login may not read the state: it asks krateo_audit and gets the right counts ({state(srv)})")
    drop_day(12)
    run(without_state(cm), "the chart before fills a day")
    check(users(euc), "(setup) the server has this chart's users")
    expect_state(srv, "forward again", 1, 35)
    run(cm, "forward again")
    expect_state(srv, "forward again, after a run", 1, 35)


# --- 5: from a chart that made the first table to this one, back, and forward ------------------------------------------------------------------------------

def listed_columns(root, upto=9):
    """[(name, its expression in krateo_audit)] of the columns up to this number of columns_version."""
    return [(c["name"], c.get("expr", c["name"])) for c in yaml.safe_load((root / LIST).read_text())["columns"] if c.get("set", 1) <= upto]


def rich(srv, root, when, count, tag, lean=0):
    """`count` records from the moment `when` (SQL) on, ten milliseconds apart. Every attribute that the page's table takes has a value of its own, but for every fifth record, which has the
    first few only; lean=K: only every K-th record has them all. The text of a record is one of three, two of them the page's decisions."""
    keys = [m for _, e_ in listed_columns(root) for m in re.findall(r"LogAttributes\['([^']+)'\]", e_) if not m.startswith("krateo.audit.gap.") and m != "krateo.action"]
    keys = list(dict.fromkeys(keys))
    few = ["user.name", "http.request.method", "krateo.audit.verb", "krateo.audit.request_id", "krateo.audit.outcome", "k8s.namespace.name", "krateo.audit.object_ref.resource", "krateo.audit.object_ref.name"]
    value = lambda k: f"'{k}', concat('{k[-12:]}-', toString(number % {97 if k not in few[3:4] else 10**9}))"
    of = lambda ks: f"map('krateo.action', '{tag}', {', '.join(value(k) for k in ks)})"
    every = f"number % {lean} = 1" if lean else "number % 5 != 0"
    r = srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, Body, ServiceName, LogAttributes) SELECT toDateTime64(" + when + ", 9) + toIntervalMillisecond(10 * number), "
                f"'github.com/krateo-platformops/snowplow/audit', concat('{tag}-', toString(number)), ['access request approved', 'access request rejected', 'something else'][number % 3 + 1], 'snowplow', "
                f"if({every}, {of(keys)}, {of(few)}) FROM numbers({count})")
    if not r[0]:
        check(False, f"(setup) records {tag}: {r}")


BREAK_GLASS = "github.com/krateo-blueprints/krateo-selfservice-blueprint/break-glass/audit"
NS = lambda i: f"{'k8s.namespace.name'[-12:]}-{i}"   # the namespaces that rich() writes, one record of each a day
# who may read what: {namespace: how many days back their right on it starts}. The third may read every namespace: the portal adds no condition there. The first two overlap in one namespace.
PEOPLE = {"one": {NS(1): 25, NS(3): 10}, "two": {NS(3): 6, NS(4): 20}, "all": None}
# records planted to be left out, or not: (tag, days back, scope, attributes, who of the first two sees it). The third sees each of them.
SIGHTS = [("see-before", 15, "snowplow", {"k8s.namespace.name": NS(3)}, ()),   # after the earliest start of both, before their start on this namespace
          ("see-between", 8, "snowplow", {"k8s.namespace.name": NS(3)}, ("one",)),
          ("see-after", 3, "snowplow", {"k8s.namespace.name": NS(3)}, ("one", "two")),
          ("see-signin", 2, "authn", {"user.name": "ann", "krateo.action": "authn.login.basic"}, ()),   # ann is the first person: no namespace, so not even their own
          ("see-own", 2, "snowplow", {"user.name": "ann", "k8s.namespace.name": NS(7)}, ()),
          ("see-glass", 2, "glass", {"k8s.namespace.name": NS(3)}, ())]
SCOPES = {"snowplow": "github.com/krateo-platformops/snowplow/audit", "authn": "github.com/krateo-platformops/authn/audit", "glass": BREAK_GLASS}


def plant_sights(srv):
    for tag, back, scope, attrs, _ in SIGHTS:
        pairs = ", ".join(f"'{k}', '{v}'" for k, v in {"krateo.action": tag, **attrs}.items())
        r = srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, LogAttributes) SELECT "
                    f"toDateTime64(toStartOfDay(now() - INTERVAL {back} DAY) + INTERVAL 9 HOUR, 9), '{SCOPES[scope]}', '{tag}', map({pairs})")
        check(r[0], f"(setup) the record {tag} is planted ({'' if r[0] else r})")


# records for the six columns of set 3: (tag, attributes, the six values in the order of SET_3). The third has keys that look like the ones asked for and are not.
SIX = [("six-name-empty", {IDP + "impersonator.name": ""}, ("1", "", "", "", "", "")),
       ("six-id-empty", {IDP + "impersonator.id": "", IDP + "realm": "r"}, ("1", "", "", "", "", "")),
       ("six-other", {IDP + "client_id": "c", IDP + "impersonator": "x", IDP + "impersonators.name": "y", "impersonator.name": "z"}, ("", "", "", "", "", "")),
       ("six-name", {IDP + "impersonator.name": "ann"}, ("1", "ann", "", "", "", "")),
       ("six-id", {IDP + "impersonator.id": "7f-1"}, ("1", "", "7f-1", "", "", "")),
       ("six-third", {IDP + "impersonator.realm": "r"}, ("1", "", "", "", "", "")),
       ("six-none", {"user.name": "ann"}, ("", "", "", "", "", "")),
       ("six-rest", {"user.id": "u-1", "krateo.audit.decision_reason": "within the limit", IDP + "resource_path": "users/7f-1"}, ("", "", "", "u-1", "within the limit", "users/7f-1"))]
BY_VALUE = f"if(LogAttributes['{IDP}impersonator.name'] != '', '1', '')"   # a wrong expression for the first of them
WRONG_BY_VALUE = ["six-id", "six-id-empty", "six-name-empty", "six-third"]   # the records that it gets wrong


def plant_six(srv, when, end):
    """The records of SIX at the moment `when` (SQL), their tags with `end`; and two that differ only in an empty attribute, without a request id or a trace."""
    row = lambda tag, attrs, trace: (f"SELECT toDateTime64({when}, 9) AS t, 'x' AS s, '{trace}' AS r, CAST(map('krateo.action', '{tag}'" + "".join(f", '{k}', '{v}'" for k, v in attrs.items()) + "), 'Map(LowCardinality(String), String)') AS m")
    rows = [row("six", attrs, tag + end) for tag, attrs, _ in SIX] + [row("sixtwin" + end, attrs, "") for attrs in ({}, {IDP + "impersonator.id": ""})]
    r = srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, LogAttributes) SELECT t, s, r, m FROM (" + " UNION ALL ".join(rows) + ")")
    return check(r[0], f"(setup) {len(rows)} records for the six columns of set 3 are planted {end} ({'' if r[0] else r})")


def six_wrong(srv, end, source="default.krateo_audit_page", user="snowplow_reader"):
    """[the tags whose six values are not the ones of SIX], and the two that differ in an empty attribute only, if they are not two rows."""
    out = n(srv, f"SELECT arrayStringConcat([TraceId, {', '.join(f'toString({c})' for c in SET_3)}], '|') FROM {source} WHERE c_action = 'six' AND endsWith(TraceId, '{end}')", user)
    got = sorted(tuple(x.split("|")) for x in out.splitlines())
    wrong = [tag for tag, _, want in SIX if got.count((tag + end, *want)) != 1]
    twins = n(srv, f"SELECT arrayStringConcat(arraySort(groupArray(c_idp_impersonated)), ',') FROM {source} WHERE c_action = 'sixtwin{end}'", user)
    return sorted(wrong) + ([] if len(got) == len(SIX) else [f"{len(got)} rows: {out[:200]}"]) + ([] if twins == ",1" else [f"twins {twins[:100]!r}"])


def portal_condition(srv, rights, ns):
    """The portal's condition for a person who may not read every namespace, with `ns` for the namespace of a record. None: they may read all, and there is none."""
    if rights is None:
        return None
    starts = [n(srv, f"SELECT toUnixTimestamp(toStartOfDay(now() - INTERVAL {back} DAY))") for back in rights.values()]
    names = ", ".join(f"'{x}'" for x in rights)
    return (f"ScopeName != '{BREAK_GLASS}' AND {ns} IN ({names}) AND Timestamp >= toDateTime64({min(starts, key=int)}, 9) "
            f"AND arrayExists((n, s) -> {ns} = n AND Timestamp >= toDateTime64(s, 9), [{names}], [{', '.join(starts)}])")


class Answers:
    """What the page's login gets from krateo_audit_page for a fixed month of planted records: the count and a sum over the columns of set 1, and the same over those of sets 2 and 3. An answer that differs from
    krateo_audit's is a finding, whatever the state says; a question that fails is not, and is counted. In a `with` it asks again and again while something else runs."""

    def __init__(self, srv, root, start, end):
        self.srv, self.stop = srv, False
        period = f"Timestamp >= toDateTime64('{start}', 9, 'UTC') AND Timestamp < toDateTime64('{end}', 9, 'UTC')"
        ask = lambda k, source: f"SELECT count(), sum(cityHash64({', '.join(c for c, _ in listed_columns(root, k))})) FROM {source} WHERE {period}"
        self.q = {k: ask(k, "default.krateo_audit_page") for k in COLUMN_SETS}
        body_ = ", ".join(f"{e_} AS {c}" if e_ != c else c for c, e_ in listed_columns(root))
        self.right = {k: n(srv, ask(k, f"(SELECT {body_} FROM default.krateo_audit)")) for k in COLUMN_SETS}
        self.seen, self.bad, self.failed, self.asked = [], [], [], 0
        # three people: the portal has one login here and adds to its statement what a person may see (PEOPLE). The same condition is asked of krateo_audit, on the attribute, and of the view, on its column.
        also = lambda cond, glue: f" {glue} {cond}" if cond else ""
        self.where = {p: (portal_condition(srv, r, "c_ns"), portal_condition(srv, r, "LogAttributes['k8s.namespace.name']")) for p, r in PEOPLE.items()}
        self.mine = {(p, k): ask(k, "default.krateo_audit_page") + also(view and f"({view})", "AND") for p, (view, _) in self.where.items() for k in COLUMN_SETS}
        self.owed = {(p, k): n(srv, ask(k, f"(SELECT {body_} FROM default.krateo_audit{also(raw, 'WHERE')})"), "snowplow_reader") for p, (_, raw) in self.where.items() for k in COLUMN_SETS}
        self.period = period

    def people(self):
        """[(person, set, got)] where a person's rows through the page's view are not the rows that the same right gives in krateo_audit: count and sum over all columns the view has."""
        have = self.offers()
        got = {(p, k): self.srv.cli(q, "snowplow_reader") for (p, k), q in self.mine.items() if k <= have}
        return [(*who, x) for who, x in got.items() if x != (True, self.owed[who])] or ([] if got else [("nobody", 0, "the view has no known set of columns")])

    def sights(self, label):
        """Each record of SIGHTS, by name: left out for those who may not see it and there for those who may, through the view and in krateo_audit."""
        for tag, _, _, _, who in SIGHTS:
            got, want = {}, {}
            for p, (view, raw) in self.where.items():
                for source, cond in (("default.krateo_audit_page", view), ("default.krateo_audit", raw)):
                    q = f"SELECT count() FROM {source} WHERE {self.period} AND TraceId = '{tag}'" + (f" AND ({cond})" if cond else "")
                    got[p, source[8:]] = n(self.srv, q, "snowplow_reader")
                    want[p, source[8:]] = "1" if p == "all" or p in who else "0"
            check(got == want, f"{label}: {tag} is there for {' and '.join((*who, 'all'))} and for nobody else, through the view and in krateo_audit ({'as it should' if got == want else got})")

    def offers(self):
        """The set of columns that the view really has, by the server's list of its columns: 3, 2, 1 or 0."""
        have = set(page_columns(self.srv).split(","))
        return max([k for k in COLUMN_SETS if {c for c, _ in listed_columns(ROOT[0], k)} <= have] or [0])

    def once(self):
        """One round: [(set, got)] of the wrong answers."""
        now_ = whole_state(self.srv)
        if now_ not in self.seen[-1:]:
            self.seen.append(now_)
        wrong = []
        for k, q in self.q.items():
            ok, got = self.srv.cli(q, "snowplow_reader")
            self.asked += 1
            if not ok:
                self.failed.append((k, got, now_))
            elif got != self.right[k]:
                wrong.append((k, got, now_))
        self.bad += wrong
        return wrong

    def go(self):
        while not self.stop:
            self.once()

    def __enter__(self):
        self.seen, self.bad, self.failed, self.asked, self.stop = [], [], [], 0, False
        self.th = threading.Thread(target=self.go)
        self.th.start()
        return self

    def __exit__(self, *_):
        self.stop = True
        self.th.join()

    def result(self, label, states=None, may_fail=False):
        """Sets 2 and 3 fail while the view does not have them: that is how it should be. Set 1 may fail only where the case says so."""
        first = [x for x in self.failed if x[0] == 1]
        check(self.asked >= 2 and self.bad == [], f"{label}: no answer of the page's view differed from krateo_audit's ({self.asked} questions, findings {self.bad[:3] or 'none'})")
        claimed = [x for x in self.failed if x[0] > 1 and x[2] and int(x[2][2]) >= x[0]]
        if not may_fail:
            check(first == [] and len(claimed) <= 2, f"{label}: no question of set 1 failed ({first[:2] or 'none'}), and none of a later set while the state named it, but for one each at the moment of a change ({claimed[:3] or 'none'})")
        if states is not None:
            check(set(self.seen) <= set(states), f"{label}: only the expected states ({self.seen})")
        return len(first)


ROOT = [None]   # the checkout, for Answers


def every_column_equal(srv, root):
    """(both sides the same, how): every column of every settled record of the table's days, as krateo_audit has it. Each way with EXCEPT, and the two counts."""
    cols = listed_columns(root)
    where = f"toDate(Timestamp) >= toDate(now()) - 35 AND Timestamp < {SETTLED}"
    src = f"SELECT {', '.join(f'toString({e_})' for _, e_ in cols)} FROM default.krateo_audit WHERE {where}"
    tab = f"SELECT {', '.join(f'toString({c})' for c, _ in cols)} FROM default.krateo_audit_page_data_3 WHERE {where}"
    a, b, x, y = (n(srv, f"SELECT count() FROM ({q})") for q in (src, tab, f"{src} EXCEPT {tab}", f"{tab} EXCEPT {src}"))
    return a == b != "0" and x == y == "0", f"source {a}, table {b}, only in source {x}, only in table {y}"


def up_to_step(cm, k):
    """The schema ConfigMap without the page's steps after the k-th: a run that was stopped there."""
    keys = [s["key"] for s in page_steps(steps(cm))]
    gone = tuple(x + "." for x in keys[k:])
    return dict(cm, data={f: v for f, v in cm["data"].items() if not f.startswith(gone)}) if gone else cm


def drop_second(srv, state_too=True):
    """This checkout's table and what belongs to it."""
    for s_ in (*(["DROP VIEW IF EXISTS default.krateo_audit_page_state SYNC"] if state_too else []), "DROP VIEW IF EXISTS default.rv_page_3 SYNC", "DROP VIEW IF EXISTS default.rv_check_3 SYNC",
               "DROP TABLE IF EXISTS default.krateo_audit_page_data_3 SYNC", "DROP TABLE IF EXISTS default.page_check_3 SYNC"):
        out = srv.s(s_)
        if out.startswith("ERR"):
            check(False, f"(setup) {s_}: {out}")


def removal(root, table="krateo_audit_page_data"):
    """The statements of the document that remove the first set, or the one of 0.1.145."""
    return [x.strip() for b in re.findall(r"```sql\n(.*?)```", (root / DOC).read_text(), re.S) if f"DROP TABLE IF EXISTS default.{table} SYNC" in b for x in b.split(";") if x.strip()]


def older_chart(B, old, *extra):
    was = B.render(pathlib.Path(old).resolve(), "--set", "global.clickhouseDefaultUser.closed=false", "--set", f"auditPage.refreshSeconds={EVERY}", *extra)
    return B.schema_cm(was), next(x for x in was if x["kind"] == "ClickHouseCluster")["spec"]["settings"]["extraUsersConfig"], yaml.safe_load((pathlib.Path(old) / CHART / "Chart.yaml").read_text())["version"]


def old_chart_and_back(B, root, srv, usersd, chc, cm, cm_src, cm_off, old, before=None):
    """One server under the older chart's own users and schema (its table, krateo_audit_page_data), then this checkout's, and so on. The older chart is 0.1.129 to 0.1.144;
    with the one of 0.1.145, which has a table of its own, the cases are those of from_0145()."""
    ROOT[0] = root
    was_cm, was_users, version = older_chart(B, old)
    of_0145 = "krateo_audit_page_data_2" in json.dumps(was_cm)
    if not check("krateo_audit_page_data_3" not in json.dumps(was_cm) and "krateo_audit_page_data" in json.dumps(was_cm) and of_0145 == (version == "0.1.145"), f"(setup) {version} makes a table of its own and knows nothing of this checkout's"):
        return
    loads = {"this version": chc["spec"]["settings"]["extraUsersConfig"], version: was_users}
    first_cm = None
    if of_0145 and before:
        first_cm, loads["first"], first_version = older_chart(B, before)
        check("krateo_audit_page_data_2" not in json.dumps(first_cm), f"(setup) {first_version} makes the first table")
    cron = {"SCHEMA_RUN": "cronjob"}
    step_ = lambda text: info(f"--- {text}")
    edge = lambda: day_start(srv, 35)

    def users(name):
        with open(usersd, "w") as f:   # the same file, in place: the server sees it through its mount
            yaml.safe_dump(loads[name], f, sort_keys=True)
        srv.s("SYSTEM RELOAD CONFIG")
        sign = lambda text: [x in text for x in ("page_check_3", "page_check_2")]   # says which users file the server has loaded
        return check(wait_until(lambda: sign(n(srv, "SHOW GRANTS FOR page_view")) == sign(json.dumps(loads[name]["users"]["page_view"])), 60, 0.5) is not None, f"(setup) the server has loaded the users of {name}")

    def run(cm_x, label, want_rc=0, env=None, want_failed=None):
        srv.load_schema(cm_x)
        rc, log = srv.apply(extra_env={**cron, **(env or {})})
        bad = re.findall(r"FAILED step \d+-(\S+)", log)
        if not check(rc == want_rc and (want_failed is None or bad == want_failed), f"{label}: the schema's run exits {want_rc} (rc {rc}, failed steps {bad or 'none'})"):
            info("; ".join(l[:300] for l in log.splitlines() if "last answer" in l)[:1500])
        return log

    def until_reads(cm_x, what, label):
        """Runs as the CronJob does, until the page's view reads `what`."""
        srv.load_schema(cm_x)
        rcs = []

        def go():
            rcs.append(srv.apply(extra_env=cron)[0])
            return view_reads(srv) == what
        got = wait_until(go, 300, 5)
        return check(got is not None and set(rcs) == {0}, f"{label}: the page's view reads {what} after {len(rcs)} run(s) ({got} s, exit codes {rcs})")

    def settled(label):
        """Everything as it should be after the switch."""
        st = state(srv)
        check(st == ("1", edge()) and column_set(srv) == LAST and A.offers() == int(LAST), f"{label}: the state says table, 35 days and set {LAST}, and the view has set {LAST} ({st}, {column_set(srv)}, {A.offers()})")
        ok, msg = every_column_equal(srv, root)
        check(ok and extra_days(srv) == [], f"{label}: every column of every record is krateo_audit's ({msg})")
        check(A.once() == [] and by_the_rule(srv) == [], f"{label}: all sets of columns answer right, and so does the rule for every period")
        wrong = [x for end in ("-day20", "-day1") for x in six_wrong(srv, end)]
        check(wrong == [], f"{label}: each of the six columns of set 3 is what krateo_audit says, for the records of both fills ({wrong or 'all'})")
        theirs = A.people()
        check(theirs == [], f"{label}: three people with different rights each get exactly their rows of krateo_audit, no more and no fewer ({theirs or 'all three'})")
        A.sights(label)

    def to_first(label):
        """The page's view over the first table again, by the older chart's own statement."""
        key = next(k for k in was_cm["data"] if k.endswith("-view-krateo_audit_page-table.sql"))
        r = srv.cli(was_cm["data"][key], "page_ddl")
        check(r[0] and view_reads(srv) == "first", f"(setup) {label}: the page's view reads the first table again ({r})")

    def fresh(label, tag, tables=("krateo_audit_page_data_3",)):
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), tag, "userz")])
        got = wait_until(lambda: n(srv, f"SELECT count() FROM default.krateo_audit_page WHERE c_action = '{tag}'", "snowplow_reader") == "1", 4 * EVERY + 20)
        check(got is not None, f"{label}: a new record reaches the page once ({got} s)")
        for t in tables:
            got = wait_until(lambda: n(srv, f"SELECT count() FROM default.{t} WHERE c_action = '{tag}'") == "1", 4 * EVERY + 20)
            check(got is not None, f"{label}: and the table {t} ({got} s)")
    page = [s["name"] for s in page_steps(steps(cm))]

    step_(f"{version}, its table complete and read")
    if not users(version):
        return
    run(was_cm, version)
    for b in range(0, 41):
        rich(srv, root, "greatest(toStartOfDay(now()), now() - INTERVAL 10 MINUTE)" if b == 0 else f"toStartOfDay(now() - INTERVAL {b} DAY) + INTERVAL 12 HOUR", 40, f"day{b}")
    plant_sights(srv)
    plant_six(srv, "toStartOfDay(now() - INTERVAL 20 DAY) + INTERVAL 10 HOUR", "-day20")
    plant_six(srv, "toStartOfDay(now() - INTERVAL 1 DAY) + INTERVAL 10 HOUR", "-day1")
    twin = lambda decision: srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, LogAttributes) SELECT toDateTime64(toStartOfDay(now() - INTERVAL 1 DAY) + INTERVAL 14 HOUR, 9), 'x', '', "
                                    f"map('krateo.action', 'twin', 'krateo.audit.decision', '{decision}')")[0]
    check(twin("approved"), "(setup) a record with a decision and without an id")
    drop_page(srv)
    if of_0145:
        if first_cm:
            users("first")
            if not until_reads(first_cm, "first", first_version):
                return
            users(version)
        if not until_reads(was_cm, "second", version):
            return
    elif not until_reads(was_cm, "first", version):
        return
    start, end = (n(srv, f"SELECT toString(toTimeZone({x}, 'UTC'))") for x in ("now64(9) - INTERVAL 30 DAY", "toDateTime64(toStartOfDay(now() - INTERVAL 1 DAY) + INTERVAL 13 HOUR, 9)"))
    A = Answers(srv, root, start, end)
    check(len(set(A.right.values())) == len(COLUMN_SETS) and len({x.split("\t")[0] for x in A.right.values()}) == 1 and A.right[1].split("\t")[0] not in ("0", ""), f"(setup) a fixed month of records with its right answers ({A.right})")
    counts = [A.owed[p, 1].split("\t")[0] for p in PEOPLE]
    check(len(set(counts)) == 3 and all(x.isdigit() and int(x) > 0 for x in counts) and A.people() == [], f"(setup) three people with different rights see different parts of it, and get them through the view of {version} ({counts}, {A.people()})")
    A.sights(f"(setup) {version}")
    if of_0145:
        from_0145(srv, root, cm, cm_src, cm_off, was_cm, version, first_cm, A, page, types.SimpleNamespace(users=users, run=run, until_reads=until_reads, settled=settled, fresh=fresh, step=step_, edge=edge, cron=cron))
        return
    check(A.once() == [] and {x[0] for x in A.failed} == {2, 3} and A.offers() == 1, f"{version}: set 1 answers right, sets 2 and 3 are refused ({A.failed[:2]})")

    step_(f"{version} to this version")
    users("this version")
    before_switch = ("1", STATE_NEVER, "1"), ("1", edge(), "1")
    with A:
        log = run(cm, "the first run of this version")
        mid = view_reads(srv), state(srv), column_set(srv)
        until_reads(cm, "table", "this version")
    A.result(f"{version} to this version", [None, *before_switch, ("1", edge(), LAST)])
    check(mid in (("first", ("1", edge()), "1"), ("table", ("1", edge()), LAST)), f"after the first run the page reads the first table as before and the state says so, or the switch has been made ({mid})")
    check("backfill-recent: applied" in log and "backfill-depth: applied" in log, "the second table was filled by the first run")
    check(("1", edge(), LAST) in A.seen and ("1", STATE_NEVER, LAST) not in A.seen, f"reads_table, complete_from and columns_version changed at once ({A.seen})")
    settled("after the switch")
    of_state = n(srv, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page_state'")
    check(re.search(r"default\.(krateo_audit_page_data|page_check)(?!\w)", of_state) is None and "default.page_check_3" in of_state, "after the run of the switch the state reads nothing of the first set")
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=cron)[0], "the next run issues no DDL")
    fresh("after the switch", "both", ("krateo_audit_page_data_3", "krateo_audit_page_data"))
    reads_the_day_only(B, srv, "the view over the second table")

    step_("two records that differ only in a new column")
    check(twin("rejected"), "(setup) the second one arrives late, in the same nanosecond")
    had = lambda: n(srv, "SELECT arrayStringConcat(arraySort(groupArray(c_decision)), ',') FROM default.krateo_audit_page_data_3 WHERE c_action = 'twin'")
    got = wait_until(lambda: had() == "approved,rejected", 30 * EVERY)
    check(got is not None, f"both are in the table, each with its own decision ({had()}, {got} s)")
    plant_six(srv, "toStartOfSecond(now64(9))", "-live")
    got = wait_until(lambda: six_wrong(srv, "-live") == [], 4 * EVERY + 20)
    check(got is not None, f"the refresh copies the six columns of set 3 as krateo_audit has them, and two records that differ in one empty attribute only are two rows ({six_wrong(srv, '-live') or 'all'}, {got} s)")

    late = lambda tag: srv.cli("INSERT INTO default.krateo_audit (Timestamp, ScopeName, TraceId, LogAttributes) SELECT toDateTime64(toStartOfDay(now() - INTERVAL 1 DAY) + INTERVAL 15 HOUR, 9), 'x', "
                               f"'{tag}', map('krateo.action', '{tag}', 'user.name', 'userz')")[0]

    def older_clean(label):
        """The older chart makes its switch only when the newest three checks of its own table found no difference."""
        got = wait_until(lambda: n(srv, f"SELECT count(DISTINCT checked_at) >= 3 AND sum(abs(diff)) = 0 FROM default.page_check WHERE checked_at >= now() - INTERVAL {5 * EVERY} SECOND") == "1", 40 * EVERY)
        check(got is not None, f"(setup) {label}: the newest checks of the older table find no difference ({got} s)")

    step_(f"back to {version} while a late record is not in its table yet")
    older_clean("before the way back")
    out = srv.s("SYSTEM STOP VIEW default.rv_page")   # holds the moment between the record and the refresh that copies it
    check(not out.startswith("ERR") and late("lateback"), f"(setup) a record for yesterday arrives, and the older table has not copied it ({out or 'ok'})")
    with A:
        users(version)
        t0 = time.time()
        log = run(was_cm, f"back to {version}, the first run")
    refused = A.result(f"back to {version}, a late record", may_fail=True)
    info(f"RESULT way back: {refused} questions failed while the server had the older users and the view still named the second table; the older chart's first run took {time.time() - t0:.0f} s")
    check(view_reads(srv) == "table" and "view-krateo_audit_page-table: not yet" in log, f"back to {version}: its first run leaves the view as it is and says so, because its own table lacks a record ({view_reads(srv)})")
    A.failed = []
    wrong = A.once()
    check(wrong == [] and {x[:2] for x in A.failed} == {(k, "497") for k in COLUMN_SETS}, f"until its switch the view answers nothing: every question is refused with error 497, and none gets an old or a short answer ({wrong}, {A.failed})")
    plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), "between", "userz")])
    newest = n(srv, "SELECT count() FROM default.krateo_audit WHERE LogAttributes['krateo.action'] IN ('lateback', 'between')", "snowplow_reader")
    wrong = by_the_rule(srv)
    check(state(srv) is None and wrong == [] and newest == "2", f"in between the page's login may not read the state, the rule asks krateo_audit and gets every record, the late and the newest one too ({state(srv)}, {wrong or 'every period'}, {newest} of 2)")
    out = srv.s("SYSTEM START VIEW default.rv_page")
    check(not out.startswith("ERR"), f"(setup) the older table's refresh goes on ({out or 'ok'})")
    until_reads(was_cm, "first", f"back to {version}, the CronJob's next runs")
    seen = n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'lateback'", "snowplow_reader")
    wrong = A.once() + A.people()
    check(wrong == [] and A.offers() == 1 and seen == "1", f"back to {version}: then its own view reads its own table, with the late record, and every answer is right ({wrong or 'all'}, {seen})")
    fresh(f"back to {version}", "onold", ("krateo_audit_page_data",))
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=cron)[0], f"back to {version}: the next run issues no DDL")

    step_("forward again, over a second set that stood still meanwhile")
    users("this version")
    with A:
        until_reads(cm, "table", "forward over the second set as it was")
    A.result("forward over the second set as it was")
    settled("forward over the second set as it was")

    step_(f"back to {version}, its table without a difference")
    older_clean("before the second way back")
    with A:
        users(version)
        run(was_cm, f"back to {version} without a difference, the first run")
    A.result(f"back to {version} without a difference", may_fail=True)
    wrong = A.once() + A.people()
    check(view_reads(srv) == "first" and wrong == [] and A.offers() == 1, f"back to {version} without a difference: its first run puts its own view over its own table ({view_reads(srv)}, {wrong or 'every answer right'})")
    check(state(srv) is None and by_the_rule(srv) == [], "its login may not read the state: the rule asks krateo_audit")
    fresh(f"back to {version} without a difference", "onclean", ("krateo_audit_page_data",))
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=cron)[0], f"back to {version} without a difference: the next run issues no DDL")

    step_(f"forward again, stopped after each of the {len(page)} steps")
    users("this version")
    drop_second(srv)
    wrong, reads = [], []
    for k in range(1, len(page) + 1):
        srv.load_schema(up_to_step(cm, k))
        rc, log = srv.apply(extra_env=cron)
        st = state(srv)
        claims = (st is None or int(column_set(srv)) == A.offers()) and (st is None or st[1] == STATE_NEVER or lacking_in(srv, st[1]) == "0")
        bad = A.once() + A.people()
        reads.append(view_reads(srv))
        if rc != 0 or bad or not claims:
            wrong.append((page[k - 1], rc, bad, st, column_set(srv), A.offers()))
    check(wrong == [], f"after each of them every answer is right, for each of the three people too, and the state claims no column and no day that is not there ({wrong[:3] or 'all'})")
    cut = page.index("view-krateo_audit_page-table")
    check(set(reads[:cut]) == {"first"}, f"before the step of the switch the view reads the first table ({sorted(set(reads[:cut]))})")
    until_reads(cm, "table", "forward again, the whole chart")
    settled("forward again")

    step_("planted: a day is missing in the second table")
    day = n(srv, "SELECT toString(toDate(now()) - 20)")
    holder = threading.Thread(target=lambda: srv.cli("SELECT sleep(120)", "default", settings=("--query_id", LOCK_ID, "--function_sleep_max_microseconds_per_block=200000000")))
    holder.start()
    check(wait_until(lambda: n(srv, f"SELECT count() FROM system.processes WHERE query_id = '{LOCK_ID}'") == "1", 10, 0.2) is not None, "(setup) a query holds the fills' id, so the day cannot be filled")
    srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'")
    to_first("a day is missing")
    log = run(cm, "a day is missing", env={"SCHEMA_BUSY_WAIT": "2", "SCHEMA_BUSY_STEP": "1"})
    st = state(srv), column_set(srv)
    check(view_reads(srv) == "first" and "view-krateo_audit_page-table: not yet" in log and st == (("1", edge()), "1") and A.once() == [], f"the switch waits, the page and the state go on with the first table ({view_reads(srv)}, {st})")
    switch = next(k for k in cm["data"] if k.endswith("-view-krateo_audit_page-table.sql"))
    r = srv.cli(cm["data"][switch], "page_ddl")
    bad, theirs = A.once(), A.people()
    st = state(srv)
    check(r[0] and {k for k, _, _ in bad} == set(COLUMN_SETS), f"(control) switched too early, every answer is wrong and the comparison finds it ({bad})")
    check({p for p, _, _ in theirs} == set(PEOPLE), f"(control) and so are the rows of each of the three people ({theirs})")
    check(st == ("1", day_start(srv, 19)) and by_the_rule(srv) == [], f"and even then the state does not vouch for the missing day, so a reader that keeps the rule is right ({st})")
    srv.s(f"KILL QUERY WHERE query_id = '{LOCK_ID}' SYNC")
    holder.join()
    to_first("the day can be filled")
    until_reads(cm, "table", "the day can be filled")
    settled("the day is filled")

    step_("planted: a row whose new columns are empty")
    empty_ = f"ALTER TABLE default.krateo_audit_page_data_3 UPDATE c_decision = '', c_acted_by_name = '' WHERE TraceId = 'day20-7' SETTINGS mutations_sync = 1"
    out = srv.s(empty_)
    check(not out.startswith("ERR") and n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE TraceId = 'day20-7' AND c_decision = '' AND c_user_name != ''") == "1", f"(setup) one row of {day} is without two of them ({out or 'ok'})")
    to_first("an empty row")
    log = run(cm, "an empty row", 1, want_failed=["report-page-contents"])
    check(view_reads(srv) == "first" and f"day {day} rows 1" in log and A.once() == [], f"no count differs, and still the switch waits and the run names the day with its one row ({view_reads(srv)})")
    d = dict(cm["data"])
    guard = switch.replace(".sql", ".guard.sql")
    cond = re.search(r" AND \(SELECT count\(\) FROM default\.krateo_audit_page_data_3 WHERE toDate\(Timestamp\) >= .*? AND c_hash != cityHash64\(.*?\)\) = 0", d[guard])
    if check(cond is not None, "(control) the test finds the look at the contents in the switch's guard"):
        d[guard] = d[guard].replace(cond.group(0), "")
        run(dict(cm, data=d), "(control) a switch without that look")
        bad = A.once()
        check(view_reads(srv) == "table" and {k for k, _, _ in bad} == {2, 3}, f"(control) it is made, sets 2 and 3 then answer wrong and the comparison finds it ({bad})")
        to_first("the repair")
    srv.s(f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'")
    until_reads(cm, "table", "the day dropped, as the document says")
    settled("the day is copied again")

    step_("planted: a chart that takes c_idp_impersonated from the attribute's value")
    takes = [k for k in cm["data"] if IMPERSONATED in cm["data"][k]]
    check(len(takes) >= 5, f"(setup) the test finds the expression in the steps ({len(takes)})")
    to_first("the value in the columns only")
    drop_second(srv)
    log = run(dict(cm, data={k: v.replace(f"{IMPERSONATED} AS c_idp_impersonated", f"{BY_VALUE} AS c_idp_impersonated") for k, v in cm["data"].items()}), "the value in the columns only", 1, want_failed=["report-page-contents"])
    named = re.findall(r"day (\S+) rows (\d+)", " ".join(l for l in log.splitlines() if "last answer for step" in l and "report-page-contents" in l))
    yesterday = n(srv, "SELECT toString(toDate(now()) - 1)")
    check(view_reads(srv) == "first" and {(day, "5"), (yesterday, "5")} <= set(named) and A.once() == [], f"c_hash covers the column: the switch waits and the run names both days of those records, with the four it gets wrong and the one of the two that differ in it only ({named})")
    to_first("the value everywhere")
    drop_second(srv)
    until_reads(dict(cm, data={k: v.replace(IMPERSONATED, BY_VALUE) for k, v in cm["data"].items()}), "table", "the value everywhere")
    wrong = [six_wrong(srv, end) for end in ("-day20", "-day1")]
    check([w[:4] for w in wrong] == [WRONG_BY_VALUE] * 2, f"(control) with the same fault in the identity too the switch is made, and the comparison of the planted records names exactly the four ({wrong})")
    bad = A.once()
    check({k for k, _, _ in bad} == {3}, f"(control) and the answers of set 3 are wrong, those of sets 1 and 2 are not ({bad})")
    to_first("the right expression again")
    drop_second(srv)
    until_reads(cm, "table", "the right expression again")
    settled("the right expression again")

    step_("planted: the state names set 2 while the view has set 1")
    to_first("a wrong state")
    srv.s("CREATE OR REPLACE VIEW default.krateo_audit_page_state AS SELECT toUInt8(1) AS reads_table, toDateTime64('2000-01-01 00:00:00', 9, 'UTC') AS complete_from, toUInt16(2) AS columns_version")
    A.failed = []
    check(A.once() == [] and column_set(srv) == "2" != str(A.offers()) and [x[0] for x in A.failed] == [2, 3], f"(control) the comparison of the state with the view's columns finds it, and a question of a later set fails and answers nothing wrong ({A.failed[:1]})")
    until_reads(cm, "table", "after a wrong state")
    settled("after a wrong state")

    step_("two runs at once, over an empty second set")
    for i in (1, 2):
        to_first(f"two at once {i}")
        drop_second(srv)
        srv.load_schema(cm)
        with A:
            runs = two_at_once(srv)
        A.result(f"two at once {i}", [None, ("1", STATE_NEVER, "1"), ("1", edge(), "1"), ("1", edge(), LAST)])
        check([rc for rc, _ in runs] == [0, 0] and extra_days(srv) == [], f"two at once {i}: both exit 0 and no row is there twice ({[rc for rc, _ in runs]}, {extra_days(srv)})")
        until_reads(cm, "table", f"two at once {i}")
        settled(f"two at once {i}")

    step_("auditPage.enabled false, with both sets there, and true")
    run(cm_off, "the page off")
    left = lambda: n(srv, "SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND (name LIKE 'krateo_audit_page%' OR name LIKE 'page_check%' OR name LIKE 'rv_page%' OR name LIKE 'rv_check%')")
    check(left() == "krateo_audit_page_data,krateo_audit_page_data_3,page_check,page_check_3", f"every view is gone, of both sets, and the four tables are there ({left()})")
    check(by_the_rule(srv) == [], "without the views the rule gives krateo_audit's counts")
    until_reads(cm, "table", "the page on again")
    settled("the page on again")

    step_("a person removes the first set")
    statements = removal(root)
    check(len(statements) == 4, f"{DOC} has the four statements ({statements})")
    with A:
        for s_ in statements:
            out = srv.s(s_)
            check(not out.startswith("ERR"), f"{s_} ({out or 'ok'})")
    A.result("the first set is removed", [("1", edge(), LAST)])
    check(left() == "krateo_audit_page,krateo_audit_page_data_3,krateo_audit_page_state,page_check_3,rv_check_3,rv_page_3", f"only the second set is left ({left()})")
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=cron)[0], "the next run issues no DDL")
    settled("the first set is removed")

    step_(f"back to {version} without its table, by way of auditPage.read source, as the document says")
    with A:
        run(cm_src, "read source")
        wrong = [x for end in ("-day20", "-day1", "-live") for x in six_wrong(srv, end)]
        check(wrong == [], f"the six columns of set 3 are the same over krateo_audit ({wrong or 'all'})")
        check(view_reads(srv) == "source", f"the page's view reads krateo_audit ({view_reads(srv)})")
        users(version)
        until_reads(was_cm, "first", f"back to {version}")
    A.result(f"back to {version} by way of read source")

    step_(f"an update from {version} whose own first fill was not finished: its view reads krateo_audit")
    drop_page(srv)
    cut_ = {k: v for k, v in was_cm["data"].items() if "-view-krateo_audit_page-table." not in k}
    run(dict(was_cm, data=cut_), f"{version}, not switched")
    check(view_reads(srv) == "source" and A.offers() == 1, "(setup) the view reads krateo_audit and has set 1")
    users("this version")
    with A:
        until_reads(cm, "table", "from a view over krateo_audit")
    A.result("from a view over krateo_audit", [None, ("0", STATE_NEVER, "1"), ("1", edge(), LAST)])
    settled("from a view over krateo_audit")

    step_("an update from a version whose view has four more columns (0.1.138 to 0.1.142)")
    drop_page(srv)
    users(version)
    if until_reads(with_gap_columns(was_cm), "first", "the view with four more columns"):
        users("this version")
        with A:
            until_reads(cm, "table", "from the view with four more columns")
        A.result("from the view with four more columns", [None, ("1", STATE_NEVER, "0"), ("1", edge(), "0"), ("1", edge(), LAST)])
        settled("from the view with four more columns")
    info("RESULT upgrade: ended")


class ByTheRule:
    """In a `with`: a reader that keeps the rule, and needs the set `need`, asks for eight periods again and again while something else runs. Every wrong answer is a finding."""

    def __init__(self, srv, need):
        self.srv, self.need, self.bad, self.rounds, self.stop = srv, need, [], 0, False
        self.th = threading.Thread(target=self.go)

    def go(self):
        while not self.stop:
            self.bad += by_the_rule(self.srv, self.need, again=True)
            self.rounds += 1

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *_):
        self.stop = True
        self.th.join()

    def result(self, label):
        check(self.rounds >= 1 and self.bad == [], f"{label}: a reader that keeps the rule got krateo_audit's rows for every period all the time ({self.rounds} rounds, findings {self.bad[:3] or 'none'})")


def from_0145(srv, root, cm, cm_src, cm_off, was_cm, version, first_cm, A, page, h):
    """From 0.1.145, whose table krateo_audit_page_data_2 nobody reads here, to this checkout, back, and forward again, with records. Until the switch a question to the view fails, or the state says
    "not complete"; no answer is wrong at any moment. first_cm: 0.1.145 had itself come from an older chart (AUDIT_PAGE_BEFORE), whose table is still there."""
    ready, old_ready = ("1", h.edge(), LAST), ("1", h.edge(), "2")
    wait_ = ("1", STATE_NEVER, "2")
    rows_2 = lambda: n(srv, "SELECT count() FROM default.krateo_audit_page_data_2")

    def refused(label):
        """The view reads a table on which its definer has no right: nothing is answered."""
        A.failed = []
        wrong = A.once()
        check(wrong == [] and {x[:2] for x in A.failed if x[0] < 3} == {(1, "497"), (2, "497")} and len(A.failed) == 3, f"{label}: every question to the view is refused, none gets a short answer ({wrong}, {[x[:2] for x in A.failed]})")

    def on_0145(label):
        st = whole_state(srv)
        wrong = A.once() + A.people() + by_the_rule(srv, 2)
        check(st == old_ready and A.offers() == 2 and wrong == [] and differs_from(srv, "krateo_audit_page_data_2", h.edge()) == "0", f"{label}: its view reads its own table, the state says so, and every answer is right, for each of the three people too ({st}, {wrong or 'all'})")

    def move(label, cm_x, what, need, states):
        """Runs as the CronJob does until the view reads `what`, with both readers at work."""
        with A, ByTheRule(srv, need) as rule:
            log = h.run(cm_x, f"{label}, the first run")
            h.until_reads(cm_x, what, label)
            wait_until(lambda: A.seen[-1:] == [ready if cm_x is cm else old_ready], 30, 0.2)
        A.result(label, states, may_fail=True)
        rule.result(label)
        return log

    h.step(f"{version}, its table complete and read")
    on_0145(version)
    check({x[0] for x in A.failed} == {3}, f"{version}: a question of set 3 is refused ({A.failed[:1]})")

    h.step(f"{version} to this version")
    h.users("this version")
    refused("the users of this version, before its schema has run")
    check(state(srv) is None and by_the_rule(srv) == [], f"and the state fails too, so the rule asks krateo_audit ({state(srv)})")
    log = move(f"{version} to this version", cm, "table", int(LAST), [None, wait_, ready])
    check("backfill-recent: applied" in log and "backfill-depth: applied" in log, "this version's table was filled by the first run")
    check(wait_ in A.seen and A.seen[-1:] == [ready], f"the state said \"not complete\" and named set {LAST} only with the switch ({A.seen})")
    check({x[1] for x in A.failed if x[0] < 3} <= {"497"}, f"and every refused question had error 497 ({sorted({x[1] for x in A.failed})})")
    h.settled("after the switch")
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=h.cron)[0], "the next run issues no DDL")
    stood = rows_2()
    h.fresh("after the switch", "after145", ("krateo_audit_page_data_3", *(["krateo_audit_page_data"] if first_cm else [])))
    plant_six(srv, "toStartOfSecond(now64(9))", "-live")
    got = wait_until(lambda: six_wrong(srv, "-live") == [], 4 * EVERY + 20)
    check(got is not None, f"the refresh copies the six columns of set 3 as krateo_audit has them ({six_wrong(srv, '-live') or 'all'}, {got} s)")
    why = lambda v: n(srv, f"SELECT exception FROM system.view_refreshes WHERE database = 'default' AND view = '{v}'")
    got = wait_until(lambda: all("497" in why(v) or "ACCESS_DENIED" in why(v) for v in ("rv_page_2", "rv_check_2")), 4 * EVERY)
    check(got is not None and rows_2() == stood, f"the two refreshable views of {version} end with an error and copy nothing ({stood} rows, {rows_2()}; {why('rv_page_2')[:120]!r})")

    h.step(f"back to {version}")
    h.users(version)
    refused(f"back to {version}, before its schema has run")
    check(state(srv) is None and by_the_rule(srv, 2, again=True) == [], f"its login may not read the state's tables, so the rule asks krateo_audit ({state(srv)})")
    # with the first table there, the older chart's state speaks of that one until its switch, and knows no number for the view's columns
    move(f"back to {version}", was_cm, "second", 2, [None, wait_, old_ready, ("1", STATE_NEVER, "0"), ("1", h.edge(), "0")])
    got = wait_until(lambda: whole_state(srv) == old_ready, 60, 2)
    check(got is not None, f"back to {version}: the state names its table ({whole_state(srv)}, {got} s)")
    on_0145(f"back to {version}")
    h.fresh(f"back to {version}", "on145", ("krateo_audit_page_data_2",))
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=h.cron)[0], f"back to {version}: the next run issues no DDL")

    h.step("forward again, over a table that stood still meanwhile")
    h.users("this version")
    move("forward again", cm, "table", int(LAST), [None, wait_, ready])
    h.settled("forward again")

    h.step(f"from {version}, stopped after each of the {len(page)} steps")
    h.users(version)
    h.until_reads(was_cm, "second", f"back to {version} a second time")
    h.users("this version")
    drop_second(srv, state_too=False)
    wrong, reads = [], []
    for k in range(1, len(page) + 1):
        srv.load_schema(up_to_step(cm, k))
        rc, _ = srv.apply(extra_env=h.cron)
        st, bad = whole_state(srv), A.once() + by_the_rule(srv, again=True)
        reads.append(view_reads(srv))
        if reads[-1] == "table":
            bad += A.people()
        elif st not in (None, wait_):
            bad.append(("the state", st))
        if rc != 0 or bad:
            wrong.append((page[k - 1], rc, bad, st))
    check(wrong == [], f"after each of them no answer is wrong, and before the switch the state is refused or says \"not complete\" ({wrong[:3] or 'all'})")
    cut = page.index("view-krateo_audit_page-table")
    check(set(reads[:cut]) == {"second"}, f"before the step of the switch the view names the table of {version} ({sorted(set(reads[:cut]))})")
    h.until_reads(cm, "table", "the whole chart")
    h.settled("the whole chart")

    h.step("auditPage.enabled false, and true")
    left = lambda: n(srv, "SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND (name LIKE 'krateo_audit_page%' OR name LIKE 'page_check%' OR name LIKE 'rv_page%' OR name LIKE 'rv_check%')")
    has = lambda *names: ",".join(sorted([*names, *(("krateo_audit_page_data", "page_check") if first_cm else ())]))
    h.run(cm_off, "the page off")
    check(left() == has("krateo_audit_page_data_3", "page_check_3", *OF_0145), f"the views of this version are gone; its tables and the four objects of {version} are there ({left()})")
    check(by_the_rule(srv) == [], "without the views the rule gives krateo_audit's rows")
    h.until_reads(cm, "table", "the page on again")
    h.settled("the page on again")

    h.step(f"a person removes the objects of {version}")
    statements = removal(root, "krateo_audit_page_data_2")
    check(len(statements) == 4, f"{DOC} has the four statements ({statements})")
    with A:
        for s_ in statements:
            out = srv.s(s_)
            check(not out.startswith("ERR"), f"{s_} ({out or 'ok'})")
    A.result(f"the objects of {version} are removed", [ready])
    now_ = has("krateo_audit_page", "krateo_audit_page_data_3", "krateo_audit_page_state", "page_check_3", "rv_check_3", "rv_page_3")
    check(left() == now_ and not any(x in left() for x in OF_0145), f"none of them is left, and nothing else is gone ({left()})")
    t_ = mark(srv)
    no_ddl(srv, t_, srv.apply(extra_env=h.cron)[0], "the next run issues no DDL")
    h.settled(f"the objects of {version} are removed")

    h.step(f"back to {version} by way of auditPage.read source: no question fails")
    with A:
        h.run(cm_src, "read source")
        check(view_reads(srv) == "source", f"the page's view reads krateo_audit ({view_reads(srv)})")
        h.users(version)
        h.until_reads(was_cm, "second", f"back to {version} by way of read source")
    A.result(f"back to {version} by way of read source")
    on_0145(f"back to {version} by way of read source")

    h.step(f"an update from {version} whose own first fill was not finished")
    unfinished = dict(was_cm, data={k: v for k, v in was_cm["data"].items() if "-view-krateo_audit_page-table." not in k})
    drop_page(srv)
    if first_cm:
        h.users("first")
        h.until_reads(first_cm, "first", "the oldest chart again")
        h.users(version)
    h.run(unfinished, f"{version}, not switched")
    was, set_ = ("first", "1") if first_cm else ("source", "2")
    check(view_reads(srv) == was and A.offers() == int(set_), f"(setup) the view reads {'the first table' if first_cm else 'krateo_audit'} and has set {set_} ({view_reads(srv)}, {A.offers()})")
    h.users("this version")
    with A, ByTheRule(srv, int(LAST)) as rule:
        h.until_reads(cm, "table", f"from an unfinished {version}")
    A.result(f"from an unfinished {version}", [None, ("1", STATE_NEVER, "1"), ("1", h.edge(), "1"), ready] if first_cm else [None, ("0", STATE_NEVER, "2"), ready])
    rule.result(f"from an unfinished {version}")
    h.settled(f"from an unfinished {version}")
    info("RESULT upgrade: ended")


def lacking_in(srv, since):
    """As lacking(), for the table that the page's view reads."""
    return differs_from(srv, "krateo_audit_page_data" if view_reads(srv) == "first" else "krateo_audit_page_data_3", since)


def size_case(B, root, srv, usersd, chc, cm, old, per_day):
    """AUDIT_PAGE_SIZE=<records a day>, with AUDIT_PAGE_FROM: 36 days of them on a server limited to 4 CPUs and 8 GiB, from the older chart's table to this one. What the fills cost, what both
    tables take on disk, and how long a question of the page takes meanwhile."""
    subprocess.run(["docker", "update", "--cpus", "4", "--memory", "8g", "--memory-swap", "8g", srv.name], check=True, capture_output=True)
    check(srv.restart(), "the server runs again, with 4 CPUs and 8 GiB")
    was_cm, was_users, version = older_chart(B, old)

    def users(which, second):
        with open(usersd, "w") as f:
            yaml.safe_dump(which, f, sort_keys=True)
        srv.s("SYSTEM RELOAD CONFIG")
        return wait_until(lambda: ("page_check_3" in n(srv, "SHOW GRANTS FOR page_view")) == second, 60, 0.5) is not None
    check(users(was_users, False), f"(setup) the users of {version}")
    srv.load_schema(was_cm)
    check(srv.apply()[0] == 0, f"(setup) {version}: its schema")
    for b in range(0, 36):
        # late in the day, so that every record lies inside the days that either version copies
        rich(srv, root, f"toStartOfDay(now() - INTERVAL {b + 1} DAY) + INTERVAL 23 HOUR + INTERVAL 30 MINUTE", per_day, f"d{b}", lean=10)
    runs = lambda: srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})[0]
    got = wait_until(lambda: runs() == 0 and view_reads(srv) == "first", 1800, 5)
    check(got is not None, f"(setup) {version}: its table is complete and read ({got} s)")
    check(users(chc["spec"]["settings"]["extraUsersConfig"], True), "(setup) the users of this version")
    since, slow, stop = mark(srv), [], []

    def ask():
        while not stop:
            t = time.time()
            ok, _ = srv.cli("SELECT c_outcome_a, count() FROM default.krateo_audit_page WHERE Timestamp >= now() - INTERVAL 7 DAY GROUP BY c_outcome_a", "snowplow_reader")
            slow.append((ok, time.time() - t))
            time.sleep(1)
    calm = []
    for _ in range(10):
        t = time.time()
        srv.cli("SELECT c_outcome_a, count() FROM default.krateo_audit_page WHERE Timestamp >= now() - INTERVAL 7 DAY GROUP BY c_outcome_a", "snowplow_reader")
        calm.append(time.time() - t)
    th = threading.Thread(target=ask)
    th.start()
    srv.load_schema(cm)
    t0 = time.time()
    first = runs()
    filled = time.time() - t0
    got = wait_until(lambda: runs() == 0 and view_reads(srv) == "table", 900, 5)
    stop.append(1)
    th.join()
    check(first == 0 and got is not None, f"this version: the second table is filled in {filled:.0f} s and read ({got} s)")
    both = [n(srv, f"SELECT concat(toString(count()), ' ', toString(sum(cityHash64({', '.join(f'toString({x})' for x in xs)})))) FROM {t} WHERE toDate(Timestamp) >= toDate(now()) - 35 AND Timestamp < {SETTLED}")
            for t, xs in (("default.krateo_audit", [e_ for _, e_ in listed_columns(root)]), ("default.krateo_audit_page_data_3", [c for c, _ in listed_columns(root)]))]
    check(both[0] == both[1] and not both[0].startswith(("ERR", "0")), f"every column of every record is krateo_audit's (count and sum over all columns: {both})")
    srv.s("SYSTEM FLUSH LOGS")
    fills = n(srv, "SELECT concat(toString(count()), ' days, CPU s in all ', toString(round(sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1e6, 1)), ', longest ', toString(max(query_duration_ms)), ' ms, most memory ', formatReadableSize(max(memory_usage))) "
                   f"FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Insert' AND query_id = '{LOCK_ID}' AND query LIKE 'INSERT INTO default.krateo_audit_page_data_3%' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    most = n(srv, f"SELECT max(memory_usage) FROM system.query_log WHERE type = 'QueryFinish' AND query_id = '{LOCK_ID}' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    look = n(srv, "SELECT concat(toString(count()), ' looks, CPU s each at most ', toString(round(max(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1e6, 2)), ', most memory ', formatReadableSize(max(memory_usage))) "
                  f"FROM system.query_log WHERE type = 'QueryFinish' AND user = 'page_ddl' AND query_kind = 'Select' AND query LIKE '%c_hash != cityHash64%' AND event_time_microseconds >= toDateTime64('{since}', 6)")
    for t in ("krateo_audit", "krateo_audit_page_data", "krateo_audit_page_data_3"):
        srv.s(f"OPTIMIZE TABLE default.{t} FINAL")
    disk = n(srv, "SELECT arrayStringConcat(groupArray(concat(table, ' ', formatReadableSize(b), ' for ', toString(r), ' rows')), '; ') FROM (SELECT table, sum(bytes_on_disk) AS b, sum(rows) AS r FROM system.parts WHERE active AND database = 'default' "
                  "AND table IN ('krateo_audit', 'krateo_audit_page_data', 'krateo_audit_page_data_3') GROUP BY table ORDER BY table)")
    s_ = sorted(x for _, x in slow)
    info(f"RESULT size, {per_day} records a day, the fills of the second table: {fills}")
    info(f"RESULT size, the look at the contents: {look}")
    info(f"RESULT size, disk: {disk}")
    info(f"RESULT size, a question of seven days: {sorted(calm)[5]:.2f} s before, {s_[len(s_) // 2]:.2f} s in the middle and {s_[-1]:.2f} s at most during the update ({len(s_)} questions)")
    refresh = n(srv, "SELECT arrayStringConcat(groupArray(concat(v, ' ', toString(round(c, 3)))), '; ') FROM (SELECT view_name AS v, avg(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1e6 AS c FROM system.query_views_log GROUP BY v)")
    info(f"RESULT size, CPU s of one refresh, where the server logs it: {refresh[:400] or 'not logged'}")
    check(all(o for o, _ in slow), "no question of the page failed meanwhile")
    check(most.isdigit() and int(most) <= MEMORY, f"no fill took more than its limit of 2 GiB ({most} bytes)")


def run_server(B, root, chc, cm, cm_src, cm_chg, alerts, where_fill1, where_fill1440, cm_off, zone=None, depths=()):
    srv, files = B.start(chc)
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            return
        if os.environ.get("AUDIT_PAGE_FROM"):
            if os.environ.get("AUDIT_PAGE_REPLICATED"):
                make_replicated(srv)
            if os.environ.get("AUDIT_PAGE_SIZE"):
                size_case(B, root, srv, files[1], chc, cm, os.environ["AUDIT_PAGE_FROM"], int(os.environ["AUDIT_PAGE_SIZE"]))
            else:
                old_chart_and_back(B, root, srv, files[1], chc, cm, cm_src, cm_off, os.environ["AUDIT_PAGE_FROM"], os.environ.get("AUDIT_PAGE_BEFORE"))
            return
        if zone:
            if set_zone(srv, zone):
                if os.environ.get("AUDIT_PAGE_REPLICATED"):
                    make_replicated(srv)
                state_cases(B, srv, files[1], chc, cm, cm_src, cm_off, *depths, whole=zone == os.environ["AUDIT_PAGE_STATE"].split(",")[0])
                info(f"RESULT state, {zone}: ended")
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
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('krateo_audit_page_data_3', 'page_check_3', 'krateo_audit_page', 'rv_page_3', 'rv_check_3')") == "5",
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
        plant_six(srv, "toStartOfDay(now() - INTERVAL 11 DAY) + INTERVAL 10 HOUR", "-day11")
        plant_six(srv, "toStartOfDay(now() - INTERVAL 1 DAY) + INTERVAL 10 HOUR", "-day1")
        for s_ in ("DROP VIEW default.rv_page_3", "DROP VIEW default.rv_check_3", "DROP VIEW default.krateo_audit_page", "DROP TABLE default.krateo_audit_page_data_3 SYNC",
                   "DROP TABLE default.page_check_3 SYNC"):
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
        check(pos("backfill-recent") < pos("view-rv_page_3-create") < pos("backfill-depth"), "the fill of the newest days is done before rv_page_3 starts; the older days after it")
        ok, msg = equal_to_source(srv)
        check(ok, f"the table equals the source row for row: {msg}")
        check(n(srv, "SELECT count() FROM default.krateo_audit_page_data_3 WHERE c_action = 'dup'") == "65"
              and n(srv, "SELECT count() FROM (SELECT c_hash FROM default.krateo_audit_page_data_3 WHERE c_action = 'dup' GROUP BY c_hash HAVING uniqExact(c_rn) != count())") == "0",
              "the 65 identical keyless records (13 days of 5) are all in the table, each with its own row number")
        check(view_reads(srv) == "source", "still reading krateo_audit: no check has run yet")
        # --- the checks, then the switch
        got = wait_until(lambda: int(n(srv, "SELECT count(DISTINCT checked_at) FROM default.page_check_3") or 0) >= 4, 120)
        check(got is not None, f"page_check_3 collects checks ({got} s)")
        check(n(srv, "SELECT count() FROM default.page_check_3 WHERE diff != 0") == "0", "no day differs in any check")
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
        six = lambda ends: [x for end in ends for x in six_wrong(srv, end)]
        check(six(("-day11", "-day1")) == [], f"the six columns of set 3 are those of krateo_audit, from both fills ({six(('-day11', '-day1')) or 'all'})")
        columns = page_columns(srv)
        check(not any(c in columns.split(",") for c in GAP) and "c_changed_fields" in columns.split(","), f"the view has no column of its own for them ({columns})")
        reads_the_day_only(B, srv, "the view over the table")
        plant(srv, [gap_json(tsfmt(dt.datetime.utcnow()), 3, "shutdown")])
        seen = {**filled, **gap(3, "shutdown")}
        got = wait_until(lambda: gaps(srv) == (seen, 3), 4 * EVERY + 10)
        check(got is not None, f"and the one the refresh brings ({got} s, {gaps(srv)})")
        # --- a new record, a late record
        plant_six(srv, "toStartOfSecond(now64(9))", "-live")
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow()), "fresh", "userz")])
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.krateo_audit_page WHERE c_action = 'fresh'") == "1", 4 * EVERY + 10)
        check(got is not None, f"a new record reaches the page ({got} s, refresh every {EVERY} s)")
        got = wait_until(lambda: six(("-live",)) == [], 4 * EVERY + 10)
        check(got is not None, f"and so do the six columns of set 3, from the refresh ({six(('-live',)) or 'all'}, {got} s)")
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
        check(six(("-day11", "-day1", "-live")) == [], f"and the six columns of set 3 ({six(('-day11', '-day1', '-live')) or 'all'})")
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
            check(rc == 0, f"{label}: the apply with a changed definition of rv_page_3 and rv_check_3 exits 0")
            for v in ("rv_page_3", "rv_check_3"):
                q = n(srv, f"SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = '{v}'")
                check(f"EVERY {every} SECOND" in q, f"{label}: {v} refreshes every {every} s (changed in place)")
            check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('rv_page_3', 'rv_check_3') AND comment LIKE 'chart-ddl:%'") == "2", f"{label}: both views carry the new marker")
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
        check(n(srv, "SELECT count() FROM (SELECT c_hash, c_rn FROM default.krateo_audit_page_data_3 GROUP BY c_hash, c_rn HAVING count() > 1)") == "0", "no row twice after the changes")
        check(user_of("sel1") == "USERZ", "the record planted under the changed SELECT keeps its value after the way back")
        # --- the report of the contents: that record's columns are not those of the audit log. The CronJob's run names its day; the repair of the document puts it right
        def contents_report():
            rc_, log_ = srv.apply(extra_env={"SCHEMA_RUN": "cronjob"})
            return rc_, re.findall(r"FAILED step \d+-(\S+)", log_), re.findall(r"day (\S+) rows (\d+)", " ".join(l for l in log_.splitlines() if "last answer for step" in l and "report-page-contents" in l))
        day = n(srv, "SELECT toString(toDate(Timestamp)) FROM default.krateo_audit WHERE LogAttributes['krateo.action'] = 'sel1'")
        got = contents_report()
        check(got == (1, ["report-page-contents"], [(day, "1")]), f"the CronJob's run is red only for the report of the contents and names the day with its one row ({got})")
        for s_ in ("SYSTEM STOP VIEW default.rv_page_3", f"ALTER TABLE default.krateo_audit_page_data_3 DROP PARTITION '{day}'", "SYSTEM START VIEW default.rv_page_3"):
            srv.s(s_)
        got = wait_until(lambda: equal_to_source(srv)[0] and user_of("sel1") == "userz", 240, 3)
        check(got is not None and contents_report() == (0, [], []), f"the day dropped and copied again: the record is right and the report has nothing to say ({got} s)")
        # --- the other two definitions: rv_check_3's SELECT (visible in its definition), the page's view (visible in the rows); a control for rv_check_3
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
        apply_with("rv_check_3 changed", changed_view(cm, "-view-rv_check_3-", chk_old, chk_new))
        check("greatest(" in view_sql("rv_check_3"), "rv_check_3: its SELECT was changed in place (MODIFY QUERY)")
        apply_with("rv_check_3 back", cm)
        check("greatest(" not in view_sql("rv_check_3"), "rv_check_3: and changed back")
        apply_with("CONTROL rv_check_3, no MODIFY QUERY", changed_view(cm, "-view-rv_check_3-", chk_old, "greatest(now(), toDateTime(1)) AS checked_at", stub=True))
        check("toDateTime(1)" not in view_sql("rv_check_3"), "rv_check_3: without MODIFY QUERY the new SELECT does NOT appear (the check above can be red)")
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
        r = sn("SELECT count() FROM default.page_check_3", "snowplow_reader")
        check(r[0], "snowplow_reader reads page_check_3")
        for sql, what in (("SELECT count() FROM default.krateo_audit_page_data_3", "the table behind the view"), ("INSERT INTO default.page_check_3 (checked_at) VALUES (now())", "INSERT into page_check_3")):
            r = sn(sql, "snowplow_reader")
            check(r[0] is False and r[1] in ("497", "164"), f"snowplow_reader: refused ({r[1]}): {what}")
        check(sn("SELECT count() FROM default.krateo_audit", "snowplow_reader")[0], "snowplow_reader still reads krateo_audit (the portal's way back)")
        r = sn("SELECT count() FROM default.krateo_audit", "chart_ddl")
        check(r[0] is False and r[1] == "497", f"chart_ddl cannot read krateo_audit ({r[1]})")
        for sql, what in (("DROP TABLE default.krateo_audit_page_data_3", "DROP TABLE"), ("DROP TABLE default.krateo_audit", "DROP TABLE krateo_audit"),
                          ("DROP TABLE default.krateo_audit_worm", "DROP TABLE krateo_audit_worm"), ("DROP TABLE default.page_check_3", "DROP TABLE page_check_3"),
                          ("DROP VIEW default.krateo_audit_page_data_3", "DROP VIEW on the table behind the view"), ("TRUNCATE TABLE default.page_check_3", "TRUNCATE"),
                          ("ALTER TABLE default.krateo_audit_page_data_3 DELETE WHERE 1", "ALTER DELETE"), ("SELECT count() FROM default.otel_logs", "SELECT on otel_logs"),
                          ("INSERT INTO default.krateo_audit (Timestamp) VALUES (now())", "INSERT into krateo_audit"), ("CREATE TABLE default.zzz (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE another table"),
                          ("CREATE TABLE default.krateo_audit_page_data (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE the first table"),
                          ("CREATE USER evil", "CREATE USER"), ("SYSTEM STOP VIEW default.rv_page_3", "SYSTEM STOP VIEW")):
            if what == "DROP VIEW on the table behind the view":
                # ClickHouse answers 80 (wrong kind of object) before it looks at rights: a refusal, but no proof about rights. Accepted for this one line,
                # with the proof that matters: the table is still there with the same rows. The general list below stays 497 or 164.
                rows0 = n(srv, "SELECT count() FROM default.krateo_audit_page_data_3")
                r = sn(sql, "page_ddl")
                rows1 = n(srv, "SELECT count() FROM default.krateo_audit_page_data_3")
                there = n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page_data_3' AND engine = 'MergeTree'")
                check(r[0] is False and r[1] in ("497", "164", "80") and there == "1" and rows0 == rows1 and rows0 not in ("", "0"),
                      f"page_ddl: refused ({r[1]}): {what}; the table is still there with the same rows ({rows0} then {rows1})")
                continue
            r = sn(sql, "page_ddl")
            check(r[0] is False and r[1] in ("497", "164"), f"page_ddl: refused ({r[1]}): {what}")
        for who, allowed in (("page_feed", ("SELECT count() FROM default.krateo_audit", "INSERT INTO default.page_check_3 (checked_at) VALUES (now())")),
                             ("page_view", ("SELECT count() FROM default.krateo_audit", "SELECT count() FROM default.krateo_audit_page_data_3"))):
            for sql in allowed:
                if sql.startswith("INSERT"):
                    continue  # (a stray row in page_check_3 would be read by the alert proof below)
                check(sn(sql, who)[0], f"{who}: {sql[:70]}")
            for sql in ("SELECT count() FROM default.otel_logs", "DROP TABLE default.page_check_3", "INSERT INTO default.krateo_audit (Timestamp) VALUES (now())"):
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
        srv.s("SYSTEM STOP VIEW default.rv_check_3")
        got = wait_until(lambda: fire["sre-audit-page-check-stopped"]() != "0", 12 * EVERY + 90, 5)
        check(got is not None, f"the check stopped: sre-audit-page-check-stopped fires after {got} s")
        srv.s("SYSTEM START VIEW default.rv_check_3")
        got = wait_until(lambda: fire["sre-audit-page-check-stopped"]() == "0", 60, 3)
        check(got is not None, f"the check started again: quiet after {got} s")
        # --- sre-audit-page-check-stopped before the first check: an empty page_check_3 is quiet while the table is younger than auditPage.firstFillMinutes. The age is real:
        #     one render with a limit of 1 minute (the table is made older than that first, by the server's clock) and one with 1440 minutes.
        w_old, w_young = where_fill1, where_fill1440
        def wfire(w, user="hyperdx"):
            return n(srv, f"SELECT count() FROM default.otel_logs WHERE {w}", user)
        age_sql = "SELECT dateDiff('second', metadata_modification_time, now()) FROM system.tables WHERE database = 'default' AND name = 'page_check_3'"
        got = wait_until(lambda: (lambda v: v.isdigit() and int(v) >= 70)(n(srv, age_sql)), 150, 5)
        check(got is not None, f"page_check_3 is older than the 1 minute limit of the test ({n(srv, age_sql)} s by the server's clock)")
        check(n(srv, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'page_check_3'", "hyperdx") == "1",
              "control: the login of the alerts (hyperdx) sees page_check_3 in system.tables")
        srv.s("SYSTEM STOP VIEW default.rv_check_3")
        srv.s("TRUNCATE TABLE default.page_check_3")
        empty = n(srv, "SELECT count() FROM default.page_check_3")
        if check(empty == "0", f"page_check_3 is empty for the cases ({empty})"):
            check(wfire(w_young) == "0", "page_check_3 empty, table younger than the limit (1440 minutes): quiet")
            check(wfire(w_old) != "0", f"page_check_3 empty, table older than the limit (1 minute): fires")
            hidden = w_young.replace("name = 'page_check_3'", "name = 'page_check_not_there'")
            check(hidden != w_young and wfire(hidden) != "0",
                  "page_check_3 empty and the table NOT seen in system.tables (as if the login could not see it): fires, an unreadable table never reads as young")
            srv.s("INSERT INTO default.page_check_3 (checked_at, d, source_rows, page_rows, diff) VALUES (now(), today(), 1, 1, 0)")
            check(wfire(w_old) == "0" and wfire(w_young) == "0", "a fresh check is there (table older than the limit): quiet")
            srv.s("TRUNCATE TABLE default.page_check_3")
            srv.s("INSERT INTO default.page_check_3 (checked_at, d, source_rows, page_rows, diff) VALUES (now() - INTERVAL 1000 SECOND, today(), 1, 1, 0)")
            check(wfire(w_old) != "0" and wfire(w_young) != "0", "the newest check is 1000 s old (ten intervals are 100 s): fires, whatever the first-fill limit says")
        srv.s("TRUNCATE TABLE default.page_check_3")
        srv.s("SYSTEM START VIEW default.rv_check_3")
        got = wait_until(lambda: n(srv, "SELECT count() FROM default.page_check_3") not in ("0",) and fire["sre-audit-page-check-stopped"]() == "0", 12 * EVERY + 30, 3)
        check(got is not None, f"the check started again: a check is in page_check_3 and the alert is quiet after {got} s")
        srv.s("SYSTEM STOP VIEW default.rv_page_3")
        plant(srv, [row_json(tsfmt(dt.datetime.utcnow() - dt.timedelta(hours=5, minutes=i)), "gap", "userg") for i in range(10)])
        got = wait_until(lambda: fire["sre-audit-page-table-behind"]() != "0", 12 * EVERY + 150, 5)
        check(got is not None, f"the feed stopped: sre-audit-page-table-behind fires after {got} s")
        srv.s("SYSTEM START VIEW default.rv_page_3")
        got = wait_until(lambda: fire["sre-audit-page-table-behind"]() == "0", 240, 5)
        check(got is not None, f"the feed started again: it catches up and the alert is quiet after {got} s")
        page_off_and_on(srv, cm, cm_off)
        # --- rows copied twice. The check (rv_check_3) compares the newest eight days only, so the two cases pin the limit down: first five double rows in a day OLDER
        #     than eight days (the alert must stay quiet: a documented limit, not chance), then in a named day INSIDE the window (it must fire). The planted state is read back
        #     before waiting; a day that does not hold what the case needs makes the case NOT JUDGED (a failure with that word), never a quiet pass.
        def doubled_case(label, lo, hi, expect_fire):
            day = n(srv, f"SELECT toString(d) FROM (SELECT toDate(Timestamp) AS d, count() AS c FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) >= toDate(now()) - {lo} "
                         f"AND toDate(Timestamp) <= toDate(now()) - {hi} GROUP BY d HAVING c >= 5) ORDER BY d DESC LIMIT 1")
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", day or ""):
                check(False, f"{label}: NOT JUDGED, no day between {lo} and {hi} days back holds five rows in the table ({day!r})")
                return
            before = int(n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'"))
            srv.s(f"INSERT INTO default.krateo_audit_page_data_3 SELECT * FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}' ORDER BY Timestamp LIMIT 5")
            after = int(n(srv, f"SELECT count() FROM default.krateo_audit_page_data_3 WHERE toDate(Timestamp) = '{day}'"))
            src = int(n(srv, f"SELECT count() FROM default.krateo_audit WHERE toDate(Timestamp) = '{day}'"))
            if not check(after == before + 5 and after == src + 5, f"{label}: day {day} holds {after} rows in the table (was {before}), the audit log {src}: exactly five too many"):
                return
            if expect_fire:
                got = wait_until(lambda: fire["sre-audit-page-table-doubled"]() != "0", 3 * EVERY + 20, 3)
                ok = check(got is not None, f"{label}: sre-audit-page-table-doubled fires after {got} s")
            else:
                time.sleep(4 * EVERY + 10)
                seen = n(srv, f"SELECT count() FROM default.page_check_3 WHERE d = '{day}'")
                ok = check(fire["sre-audit-page-table-doubled"]() == "0" and seen == "0",
                           f"{label}: sre-audit-page-table-doubled stays quiet (the check does not look at a day older than eight days; page_check_3 rows for {day}: {seen})")
            if not ok:
                info("page_check_3, newest rows: " + " | ".join(n(srv, "SELECT concat(toString(checked_at), ' ', toString(d), ' src ', toString(source_rows), ' page ', toString(page_rows), ' diff ', toString(diff)) "
                                                                    "FROM default.page_check_3 ORDER BY checked_at DESC, d DESC LIMIT 12").splitlines()))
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
    ROOT[0] = root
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
        args = (B, root, chc, B.schema_cm(docs), B.schema_cm(docs_src), B.schema_cm(docs_chg), alerts, where_fill1, where_fill1440, B.schema_cm(docs_off))
        zones = [z for z in os.environ.get("AUDIT_PAGE_STATE", "").split(",") if z]
        if zones:
            depths = [B.schema_cm(B.render(root, *base, "--set", f"auditPage.refreshSeconds={EVERY}", "--set", f"auditPage.depthDays={d}")) for d in (60, 20)]
            for zone in zones:
                run_server(*args, zone=zone, depths=depths)
        else:
            run_server(*args)
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
