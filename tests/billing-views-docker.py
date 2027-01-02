#!/usr/bin/env python3
"""The billing materialized views and the schema Job that creates them, on the pinned ClickHouse, with this checkout's rendered users and schema.

What it holds (docs/billing-views.md is the contract):
  1. Render (helm template, default values): no startup_scripts; the schema ConfigMap's steps create the databases and the two target tables
     (their owners' DDL, IF NOT EXISTS) BEFORE the three views, every step has a system-table guard, every view is DEFINER = `billing-mv-definer`
     with SQL SECURITY DEFINER, is created only when its source and target exist, and is changed in place when its comment (a hash of its
     definition) differs; the usage views admit a run-tagged row only for tenant sandbox-test and the health view excludes every sandbox row;
     billing-mv-definer has ONE grants item with exactly SELECT on the two source tables and INSERT on the two targets and `networks` limited
     to ::1 and 127.0.0.1 (it never logs in); chart_ddl (the Job's user) has ONE grants item and a generated Secret; the Job is a plain Job;
     ONLY gateway-writer (metrics only) runs under the profile `ingest`, otel_writer stays on `default`.
  2. Start clickhouse/clickhouse-server:26.10.3.7 with the rendered users.d, run the Job's script (apply.sh, as chart_ddl) in it and prove,
     with the exporter's real DDL for the metric tables and rows inserted AS otel_writer and AS gateway-writer:
       - a first apply, before the collectors made the metric tables, skips the views (no error) and still makes the databases and targets;
         after the tables exist, an apply creates the views; a row inserted before that is not copied (no backfill);
       - an install that has the previous view definition (no comment): the apply changes it in place (MODIFY QUERY, MODIFY COMMENT);
       - a run against a complete schema issues NO DDL; a transient NOT_A_LEADER is retried; a step that cannot be applied exits 1 by name;
       - production usage rows land with the right fields, tenant, window and tags; cumulative, non-monotonic and kind-mismatched rows,
         other metrics and rows without a tenant never do;
       - sandbox: a row of tenant sandbox-test with a run id lands with the tag sandbox_run_id (tags sorted); NEGATIVE CONTROLS: a run id with
         another tenant, a bp-sbx-* namespace without a run id, a sandbox health row (and every older exclusion), each beside a production twin;
       - idempotence, health with latest-status semantics, a failing METRIC view not stopping ingestion (and the audit side staying strict);
       - cmp.health_records expires global.otelRetention.healthDays after checked_at: a new table has the TTL (400 days, or the value), an old row is
         gone after OPTIMIZE FINAL and a new one stays; a table that exists without it, or with another period, is left as it is and the run says
         so in one WARN line whose statement, run by hand, puts it right (CONTROL: without the step there is no line);
       - chart_ddl holds exactly its grants and is refused everything else; billing-mv-definer holds exactly its four grants, the inserters
         cannot write the targets, the views say SQL SECURITY DEFINER, the views still write with the definer limited to localhost.

Needs docker, helm with the chart's subchart vendored under charts/ (nothing is downloaded), PyYAML.
Run: python3 tests/billing-views-docker.py [repo-root]
     --render-only   step 1 only (no docker)
     --health-only   step 1 and the expiry of cmp.health_records only
     --self-test     the helpers' own controls (no docker, no helm)
Exit 0 = every check passed, 1 = at least one did not.
"""
import base64
import datetime as dt
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/krateo-observability"
IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DEFINER = "billing-mv-definer"
DEFINER_ENV = "CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256"
VIEWS = {"showback.mv_otel_usage_gauge": "otel_metrics_gauge", "showback.mv_otel_usage_sum": "otel_metrics_sum",
         "cmp.mv_otel_health": "otel_metrics_gauge"}
TARGETS = ("showback.usage_records", "cmp.health_records")
DEFINER_GRANTS = {"default.otel_metrics_gauge": {"SELECT"}, "default.otel_metrics_sum": {"SELECT"},
                  "showback.usage_records": {"INSERT"}, "cmp.health_records": {"INSERT"}}
DOC = "docs/billing-views.md"
# The target tables' own DDL, as their owners write it (showback ddl/001_usage_records.sql with {{database}} = showback;
# cmp-usage-collector internal/health/clickhouse.go TableDDL). The startup scripts must create exactly these.
SHOWBACK_DDL = ("CREATE TABLE IF NOT EXISTS showback.usage_records ( record_id String, org LowCardinality(String),"
                " tenant LowCardinality(String), blueprint LowCardinality(String), resource_id String,"
                " metric LowCardinality(String), quantity Float64, unit LowCardinality(String),"
                " window_start DateTime64(3, 'UTC'), window_end DateTime64(3, 'UTC'),"
                " tags Map(LowCardinality(String), String), source LowCardinality(String) DEFAULT 'adapter',"
                " ingested_at DateTime64(3, 'UTC') DEFAULT now64(3), composition_id String DEFAULT '',"
                " blueprint_version LowCardinality(String) DEFAULT '', class LowCardinality(String) DEFAULT '')"
                " ENGINE = ReplacingMergeTree(ingested_at)"
                " PARTITION BY toYYYYMM(window_start)"
                " ORDER BY (org, tenant, blueprint, metric, resource_id, window_start, record_id)")
HEALTH_DDL = ("CREATE TABLE IF NOT EXISTS cmp.health_records ( record_id String, org LowCardinality(String),"
              " tenant LowCardinality(String), blueprint LowCardinality(String), component LowCardinality(String),"
              " status Enum8('OK' = 1, 'Warning' = 2, 'Critical' = 3, 'Unknown' = 4), reason String,"
              " checked_at DateTime64(3, 'UTC') DEFAULT now64(3)) ENGINE = ReplacingMergeTree(checked_at)"
              " PARTITION BY toYYYYMM(checked_at) ORDER BY (org, tenant, blueprint, component, record_id)")
HEALTH_TTL = " TTL toDateTime(checked_at) + toIntervalDay(%d)"  # the chart's one addition to that DDL (global.otelRetention.healthDays, 400 by default)
# The diagnostic the docs give for production rows the views cannot attribute (no krateo.tenant).
DIAGNOSTIC = ("SELECT count() FROM default.otel_metrics_gauge WHERE startsWith(MetricName, 'krateo.usage.') "
              "AND ResourceAttributes['krateo.sandbox.run_id'] = '' AND ResourceAttributes['krateo.tenant'] = ''")

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def info(msg):
    print("     " + msg, flush=True)


def load_helpers(root):
    """The exporter's DDL and the row builders of tests/sandbox-verdict-docker.py (one place for each)."""
    spec = importlib.util.spec_from_file_location("sandbox_verdict_docker", str(root / "tests" / "sandbox-verdict-docker.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# --- planted rows ---------------------------------------------------------------------------------------------------

def prow(sv, table, svc, name, unit, kind, ts, value=1.0, tenant="t1", run="", ns=None, rid="r1", dims=None, interval="300",
         temporality=1, monotonic=True, org=None):
    """One row as a production sender's would arrive after the gateway: tenant stamped, no run id (unless `run`)."""
    res = {}
    if tenant:
        res["krateo.tenant"] = tenant
    if ns:
        res["k8s.namespace.name"] = ns
    if org:
        res["krateo.org"] = org
    attrs = {"krateo.resource.id": rid, **{f"krateo.usage.dim.{k}": v for k, v in (dims or {}).items()}}
    return sv.row(table, run, svc, name, unit, kind, ts, value, interval=interval, attrs=attrs, res=res,
                  temporality=temporality, monotonic=monotonic)


def prow_health(sv, svc, component, status, ts, value=1.0, tenant="t1", run="", ns=None, reason=None):
    t, r = sv.health(run, svc, component, status, ts, value)
    if tenant:
        r["ResourceAttributes"]["krateo.tenant"] = tenant
    if ns:
        r["ResourceAttributes"]["k8s.namespace.name"] = ns
    if component is None:
        del r["Attributes"]["krateo.health.component"]
    if reason is not None:
        r["Attributes"]["krateo.health.reason"] = reason
    return t, r


def self_test(sv):
    ok = True

    def t(name, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + name)
        ok &= bool(cond)
    T = dt.datetime(2026, 11, 30, 12, 0, 0)
    tb, r = prow(sv, "otel_metrics_gauge", "s", "n", "1", "gauge", T, dims={"region": "eu"})
    t("a production row has a tenant, no run id and its dimension",
      r["ResourceAttributes"]["krateo.tenant"] == "t1" and r["ResourceAttributes"]["krateo.sandbox.run_id"] == ""
      and r["Attributes"]["krateo.usage.dim.region"] == "eu" and r["MetricName"] == "krateo.usage.n")
    t("a run-tagged row carries the run id", prow(sv, "otel_metrics_gauge", "s", "n", "1", "gauge", T, run="run-1")[1]["ResourceAttributes"]["krateo.sandbox.run_id"] == "run-1")
    t("a sandbox namespace row carries the namespace", prow(sv, "otel_metrics_gauge", "s", "n", "1", "gauge", T, ns="bp-sbx-x")[1]["ResourceAttributes"]["k8s.namespace.name"] == "bp-sbx-x")
    t("a row without a tenant has none", "krateo.tenant" not in prow(sv, "otel_metrics_gauge", "s", "n", "1", "gauge", T, tenant="")[1]["ResourceAttributes"])
    t("a delta counter row is monotonic delta", prow(sv, "otel_metrics_sum", "s", "n", "1", "counter", T)[1]["AggregationTemporality"] == 1)
    th, h = prow_health(sv, "s", "c", "OK", T, reason="up")
    t("a health row has component, status, reason and tenant",
      h["Attributes"] == {"krateo.health.component": "c", "krateo.health.status": "OK", "krateo.health.reason": "up"}
      and h["ResourceAttributes"]["krateo.tenant"] == "t1" and h["MetricName"] == "krateo.service.health.status")
    t("a health row can have no component", "krateo.health.component" not in prow_health(sv, "s", None, "OK", T)[1]["Attributes"])
    sealed = "ReadFromSealedView (default.v)\n  Parts: 36 | Granules: 385\n  Granules: 385/385\n  Granules: 385/385\n  Granules: 385/385"
    t("a plan that reads everything behind a sealed view is red", plan_reads(sealed) == (True, 385, 385) and not reads_little(plan_reads(sealed)))
    t("a plan that skips by partition and by key is green", plan_reads("Granules: 19/385\nGranules: 19/19\nGranules: 12/19") == (False, 12, 385) and reads_little((False, 12, 385)))
    t("a plan that hides what it reads, a small table and a failed EXPLAIN are red", not any(map(reads_little, (plan_reads("ReadFromSealedView (default.v)"), (False, 1, 5), (None, None, None)))))
    made = {"data": {"1-a.sql": "CREATE OR REPLACE VIEW d.v DEFINER = `x` SQL SECURITY DEFINER AS\nSELECT 1", "1-a.guard.sql": "SELECT 1", "2-b.sql": "CREATE MATERIALIZED VIEW IF NOT EXISTS d.m TO d.t AS SELECT 1"}}
    t("the plain views of a schema are found, a materialized one is not one", plain_views(made) == {"d.v"})
    t("the diagnostic counts production rows without a tenant", "krateo.tenant'] = ''" in DIAGNOSTIC and "krateo.sandbox.run_id'] = ''" in DIAGNOSTIC)
    return 0 if ok else 1


# --- step 1: the render ---------------------------------------------------------------------------------------------

def render(root, *extra):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # not on the path under `python3 -I`
    from vendored import require as require_vendored
    require_vendored(str(root / CHART))
    r = subprocess.run(["helm", "template", "krateo-observability", str(root / CHART), "-n", "krateo-system", *extra],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit("helm template failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def schema_cm(docs):
    return next(x for x in docs if x["kind"] == "ConfigMap" and x["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))


def steps_of(cm):
    """The schema ConfigMap as an ordered list of {name, guard, query} (the Job applies them in key order)."""
    d = cm["data"]
    return [{"name": k[:-len(".guard.sql")], "guard": d[k], "query": d[k[:-len(".guard.sql")] + ".sql"]}
            for k in sorted(d) if k.endswith(".guard.sql")]


CHART_DDL = "chart_ddl"
CHART_DDL_ENV = "CLICKHOUSE_USER_CHART_DDL_SHA256"
CHART_DDL_SECRET = "clickhouse-chart-ddl-credentials"


def check_render(root, docs):
    chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    users, profiles = euc["users"], euc["profiles"]
    check("startup_scripts" not in spec["settings"].get("extraConfig", {}),
          "no startup_scripts: ClickHouse runs them in one try/catch, so one failure skipped the rest (the schema is applied by the Job)")
    cm = schema_cm(docs)
    scripts = steps_of(cm)
    # 0.1.87's collector tables and their ALTERs (tests/otel-dedup-window-docker.py) are not this test's subject.
    # The collector tables (otel_*, krateo_audit, the trace-id lookup table and its view, their window and column steps) come from the same Job
    # since 0.1.122; tests/otel-dedup-window-docker.py holds their DDL. This test is about the billing and health objects.
    COLLECTOR = ("table-otel_", "table-krateo_audit", "view-otel_traces_trace_id_ts_mv", "setting-otel_", "column-otel_", "columns-krateo_audit_seal",
                 "table-page_check_2", "view-krateo_audit_page", "view-rv_", "backfill-", "report-page-", "report-collector-user-views", "expiry-cmp.health_records", "expiry-krateo_audit")  # (0.1.129) the audit page's steps: tests/audit-page-table-docker.py
    q = [s for s in scripts if not re.sub(r"^\d+-", "", s["name"]).startswith(COLLECTOR) and "non_replicated_deduplication_window" not in s["query"]
         and "ADD COLUMN IF NOT EXISTS TimestampTime" not in s["query"] and "MODIFY QUERY" not in s["query"] and "MODIFY COMMENT" not in s["query"]]
    kind = [re.match(r"(CREATE (?:DATABASE|TABLE|MATERIALIZED VIEW)) IF NOT EXISTS ([\w.]+)", s["query"]) for s in q]
    check(all(kind), "every schema statement is CREATE DATABASE | TABLE | MATERIALIZED VIEW ... IF NOT EXISTS (or a view's MODIFY QUERY / MODIFY COMMENT)")
    check(all(re.match(r"SELECT .*system\.(tables|databases|columns)", s["guard"]) for s in scripts),
          "every step has a guard that is a SELECT on system.tables, system.databases or system.columns (steady state writes no DDL)")
    names = [(m.group(1).split()[-1], m.group(2)) for m in kind if m]
    pos = {n: i for i, (_, n) in enumerate(names)}
    check(all(pos.get(t, 99) < min(pos.get(v, -1) for v in VIEWS) for t in TARGETS),
          "both target tables are created before the first view")
    check(all(pos.get(d, 99) < pos.get(t, -1) for d, t in (("showback", "showback.usage_records"), ("cmp", "cmp.health_records"))),
          "each database is created before its table")
    check([n for k, n in names if k == "VIEW"] == list(VIEWS), f"the views are exactly {list(VIEWS)}, in that order")
    for v, src in VIEWS.items():
        s = next((x for x in scripts if x["name"].endswith(f"{v}-create")), {})
        text = s.get("query", "")
        check("DEFINER = `billing-mv-definer` SQL SECURITY DEFINER" in text, f"{v}: DEFINER = `{DEFINER}` SQL SECURITY DEFINER")
        check(f"'{src}') = 1" in s.get("guard", "") and s.get("guard", "").endswith("= 0"),
              f"{v}: created only when default.{src} exists and the view does not (the guard)")
        check(f"FROM default.{src}\n" in text, f"{v}: reads default.{src}")
        check("ResourceAttributes['krateo.tenant'] != ''" in text, f"{v}: excludes rows without a tenant")
        mod = next((x for x in scripts if x["name"].endswith(f"{v}-modify-query")), {})
        com = next((x for x in scripts if x["name"].endswith(f"{v}-comment")), {})
        mk = re.search(r"COMMENT '(chart-ddl:[0-9a-f]{16})'", text)
        mkv = mk.group(1) if mk else ""
        check(bool(mk) and mod.get("query", "").startswith(f"ALTER TABLE {v} MODIFY QUERY") and com.get("query") == f"ALTER TABLE {v} MODIFY COMMENT '{mkv}'"
              and f"comment != '{mkv}'" in mod.get("guard", ""),
              f"{v}: a view with another definition comment is changed in place (MODIFY QUERY, MODIFY COMMENT)")
        if v == "cmp.mv_otel_health":
            check("ResourceAttributes['krateo.sandbox.run_id'] = ''" in text and "NOT LIKE 'bp-sbx-%'" in text and "sandbox-test" not in text,
                  f"{v}: the HEALTH view excludes every sandbox row, sandbox-test too")
        else:
            check("(ResourceAttributes['krateo.sandbox.run_id'] = '' OR ResourceAttributes['krateo.tenant'] = 'sandbox-test')" in text
                  and "(ResourceAttributes['krateo.sandbox.run_id'] != '' OR ResourceAttributes['k8s.namespace.name'] NOT LIKE 'bp-sbx-%')" in text
                  and "'sandbox_run_id'" in text,
                  f"{v}: admits a run-tagged row only for tenant sandbox-test (tag sandbox_run_id); the bp-sbx-% belt stays for rows without a run id")
    tbl = {n: next(x["query"] for x in q if f"EXISTS {n} " in x["query"]) for k, n in names if k == "TABLE"}
    norm = lambda x: re.sub(r"\s+", " ", x).strip()
    check(norm(tbl["showback.usage_records"]) == SHOWBACK_DDL and norm(tbl["cmp.health_records"]) == HEALTH_DDL + HEALTH_TTL % 400,
          "the two target tables are created with exactly their owners' DDL (ReplacingMergeTree on ingested_at and checked_at), health_records with an expiry of 400 days")
    check(sorted(re.sub(r"^\d+-", "", k) for k in cm["data"] if k.endswith(".warn")) == ["expiry-cmp.health_records.warn", "expiry-krateo_audit.warn"],
          "exactly two steps only warn: the ones about the expiry of cmp.health_records and of krateo_audit")
    u = users.get(DEFINER, {})
    g = u.get("grants") or []
    check(u.get("password_sha256_hex") == {"@from_env": DEFINER_ENV} and u.get("profile") == "default"
          and set(u) == {"password_sha256_hex", "profile", "grants", "networks"},
          f"{DEFINER}: password from {DEFINER_ENV}, profile default, grants and networks, no other key")
    check(u.get("networks") == {"ip": ["::1", "127.0.0.1"]}, f"{DEFINER}: networks are ::1 and 127.0.0.1, two ip items (it is only ever a DEFINER)")
    check(len(g) == 1 and set(g[0]) == {"query"} and g[0]["query"].count("GRANT") == 1, f"{DEFINER}: ONE grants item, ONE statement")
    d = users.get(CHART_DDL, {})
    dg = d.get("grants") or []
    check(d.get("password_sha256_hex") == {"@from_env": CHART_DDL_ENV} and d.get("profile") == "default" and set(d) == {"password_sha256_hex", "profile", "grants"}
          and len(dg) == 1 and dg[0]["query"].count("GRANT") == 1,
          f"{CHART_DDL}: password from {CHART_DDL_ENV} (never inline), profile default, ONE grants item, ONE statement")
    check(profiles.get("ingest") == {"profile": "default", "materialized_views_ignore_errors": 1},
          "the profile ingest is `default` plus materialized_views_ignore_errors = 1 and nothing else")
    check(sorted(n for n, x in users.items() if x.get("profile") == "ingest") == ["gateway-writer"],
          "exactly gateway-writer (metrics only) runs under the profile ingest")
    check(users.get("otel_writer", {}).get("profile") == "default",
          "otel_writer stays on the default profile: its audit and trace views must fail an insert they cannot serve")
    env = {e["name"]: e for e in spec["containerTemplate"]["env"]}
    check(((env.get(DEFINER_ENV) or {}).get("valueFrom") or {}).get("secretKeyRef") == {"name": DEFINER, "key": "password_sha256_hex"},
          f"env {DEFINER_ENV} reads Secret {DEFINER}/password_sha256_hex")
    check(((env.get(CHART_DDL_ENV) or {}).get("valueFrom") or {}).get("secretKeyRef") == {"name": CHART_DDL_SECRET, "key": "password_sha256_hex"},
          f"env {CHART_DDL_ENV} reads Secret {CHART_DDL_SECRET}/password_sha256_hex")
    for who, sname in ((DEFINER, DEFINER), (CHART_DDL, CHART_DDL_SECRET)):
        sec = next((x for x in docs if x["kind"] == "Secret" and x["metadata"]["name"] == sname), None)
        check(sec is not None and set(sec["data"]) == {"username", "password", "password_sha256_hex"}
              and base64.b64decode(sec["data"]["username"]).decode() == who, f"Secret {sname}: username, password, password_sha256_hex")
    job = next((x for x in docs if x["kind"] == "Job" and x["metadata"]["name"] == cm["metadata"]["name"]), None)
    check(job is not None and not (job["metadata"].get("annotations") or {}).get("helm.sh/hook"),
          "the schema Job is a plain Job (not a Helm hook) named with the hash of the ConfigMap content, the image and the chart version")
    cj = next((x for x in docs if x["kind"] == "CronJob" and x["metadata"]["name"] == "krateo-observability-clickhouse-schema"), None)
    check(cj is not None and cj["spec"]["concurrencyPolicy"] == "Forbid", "the self-healing CronJob exists, concurrencyPolicy Forbid")
    doc = (root / DOC).read_text() if (root / DOC).exists() else ""
    check(DIAGNOSTIC in doc, f"{DOC} gives the diagnostic query for rows without a tenant, byte for byte")
    return chc, scripts, cm


# --- step 2: ClickHouse ---------------------------------------------------------------------------------------------

# Every plain view of the schema (`kind: replace-view`) and the test that asks it a question with a time range and looks at what is read. A view with SQL SECURITY
# DEFINER that does more than name columns does not hand the reader's range on to its table, and the answers are right all the same: only a look at the plan shows it.
# A view that runs with the caller's rights hands it on. A new view of either kind belongs here with such a test. (llm_usage.gateway_cost is made by krateo-llm-usage-writer: tests/llm-usage-writer-docker.py measures its reads.)
PLAIN_VIEWS = {"default.krateo_audit_page": "tests/audit-page-table-docker.py", "default.krateo_audit_page_state": "tests/audit-page-table-docker.py",   # one row, no time range
               "krateo_security.v_security_rows": "tests/security-log-table-docker.py",
               "krateo_security.v_otel_rows": "tests/security-log-table-docker.py",
               "krateo_security.v_security_read_log": "tests/security-log-reads-docker.py", "krateo_security.v_security_reads_check": "tests/security-log-reads-docker.py"}   # these two run with the caller's rights


def plain_views(cm):
    """The plain views that a schema ConfigMap makes."""
    return {m for k, v in cm["data"].items() if k.endswith(".sql") for m in re.findall(r"CREATE (?:OR REPLACE )?VIEW (?:IF NOT EXISTS )?(\S+)", v)}


def plan_reads(text):
    """What EXPLAIN indexes = 1 says of a question to ONE table: (sealed, granules read, granules there). (sealed, None, None) where the plan names no granules:
    a login that may not see behind the view gets only the line ReadFromSealedView."""
    pairs = [(int(a), int(b)) for a, b in re.findall(r"Granules: (\d+)/(\d+)", text)]
    return "ReadFromSealedView" in text, min((a for a, _ in pairs), default=None), max((b for _, b in pairs), default=None)


def reads_little(r):
    """At most a third of a table of at least six granules is read. A plan without numbers is no proof and counts as red."""
    return r[1] is not None and r[2] >= 6 and r[1] * 3 <= r[2]


class Server:
    def __init__(self, name, pws):
        self.name, self.pws = name, pws

    def cli(self, sql, user="default", stdin=None, settings=()):
        cmd = ["docker", "exec", *(["-i"] if stdin is not None else []), self.name, "clickhouse-client", "--user", user, f"--password={self.pws[user]}", *settings, "-q", sql]
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:300])

    def s(self, sql, user="default"):
        ok, out = self.cli(sql, user)
        return out if ok else f"ERR {out}"

    def plant(self, rows, user="otel_writer", settings=()):
        by = {}
        for table, r in rows:
            by.setdefault(table, []).append(r)
        res = []
        for table, rs in by.items():
            res.append(self.cli(f"INSERT INTO default.{table} FORMAT JSONEachRow", user, "\n".join(json.dumps(r) for r in rs) + "\n", settings))
        return res

    def plan(self, sql, user="default"):
        """plan_reads of a question, as `user`; an EXPLAIN that fails is (None, None, None), which reads_little refuses."""
        ok, out = self.cli("EXPLAIN indexes = 1 " + sql, user)
        return plan_reads(out) if ok else (None, None, None)

    def ready(self):
        for _ in range(120):
            if self.cli("SELECT 1") == (True, "1"):
                return True
            time.sleep(1)
        return False

    def restart(self):
        subprocess.run(["docker", "restart", self.name], check=True, capture_output=True)
        return self.ready()

    def load_schema(self, cm):
        """Put the rendered schema ConfigMap (apply.sh and the step files) in the container at /schema, as the Job mounts it."""
        d = tempfile.mkdtemp(prefix="ch-schema-")
        for k, v in cm["data"].items():
            with open(os.path.join(d, k), "w") as f:
                f.write(v)
        subprocess.run(["docker", "exec", self.name, "rm", "-rf", "/schema"], check=True, capture_output=True)
        subprocess.run(["docker", "cp", d, f"{self.name}:/schema"], check=True, capture_output=True)
        for k in os.listdir(d):
            os.unlink(os.path.join(d, k))
        os.rmdir(d)

    def apply(self, user="chart_ddl", attempts=3, path=None, extra_env=None):
        """Run the Job's script inside the server container, as the Job does (clickhouse-client, CLICKHOUSE_PASSWORD from env)."""
        env = ["-e", "CH_HOST=127.0.0.1", "-e", f"CH_USER={user}", "-e", f"CLICKHOUSE_PASSWORD={self.pws[user]}",
               "-e", "SCHEMA_BACKOFF=1", "-e", f"SCHEMA_ATTEMPTS={attempts}"]
        if self.pws.get("page_ddl"):
            env += ["-e", "PAGE_DDL_USER=page_ddl", "-e", f"PAGE_DDL_PASSWORD={self.pws['page_ddl']}"]
        if path:
            env += ["-e", f"PATH={path}"]
        for k_, v_ in (extra_env or {}).items():   # e.g. SCHEMA_RUN=cronjob: the pod's own marker of the kind of run
            env += ["-e", f"{k_}={v_}"]
        p = subprocess.run(["docker", "exec", *env, self.name, "sh", "/schema/apply.sh"], capture_output=True, text=True)
        return p.returncode, p.stderr


def start(chc):
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    env_lines, pws, var_user = [], {}, {}
    plain_user = {}  # 0.1.112: app and otelcollector read the plain password from a variable
    for u, v in euc["users"].items():
        h = v.get("password_sha256_hex")
        if isinstance(h, dict):
            var_user[h["@from_env"]] = u
        if isinstance(v.get("password"), dict):
            plain_user[v["password"]["@from_env"]] = u
    for e in spec["containerTemplate"]["env"]:
        if "value" in e:
            env_lines.append(f"{e['name']}={e['value']}")
        elif e["name"] in var_user:
            pw = secrets.token_urlsafe(24)
            pws[var_user[e["name"]]] = pw
            env_lines.append(f"{e['name']}={hashlib.sha256(pw.encode()).hexdigest()}")
        elif e["name"] in plain_user:
            pw = secrets.token_urlsafe(24)
            pws[plain_user[e["name"]]] = pw
            env_lines.append(f"{e['name']}={pw}")
    pws["default"] = ""  # this server is OPEN: the empty password
    work = tempfile.mkdtemp(prefix="ch-billing-")
    os.chmod(work, 0o700)
    usersd, envfile = (os.path.join(work, n) for n in ("99-extra-users-config.yaml", "env"))
    with open(usersd, "w") as f:
        yaml.safe_dump(euc, f, sort_keys=True)  # the operator writes this map with its keys sorted
    os.chmod(usersd, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(env_lines + ["CLICKHOUSE_SKIP_USER_SETUP=1"]) + "\n")
    port = free_port()
    name = f"ch-billing-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--env-file", envfile,
                    "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro", IMAGE], check=True, capture_output=True)
    return Server(name, pws), (work, usersd, envfile)


def usage(srv, where):
    """The usage_records rows matching `where`, as tab-separated lines."""
    return srv.s(f"SELECT org, tenant, blueprint, resource_id, metric, quantity, unit, toString(window_start), toString(window_end), "
                 f"toString(tags), source, length(record_id) FROM showback.usage_records WHERE {where} ORDER BY metric, resource_id, window_end FORMAT TSVRaw")


def n(srv, sql):
    return srv.s(sql)


def old_view(name, target, src, kindcond):
    """The 0.1.98 definition of a usage view (no sandbox admission, no COMMENT), as an install that already has the view stores it."""
    dims = "arraySort(arrayFilter(k -> startsWith(k, 'krateo.usage.dim.'), mapKeys(Attributes)))"
    return (f"CREATE MATERIALIZED VIEW {name} TO {target} DEFINER = `{DEFINER}` SQL SECURITY DEFINER AS SELECT "
            "hex(sipHash128(org, tenant, blueprint, resource_id, metric, toString(window_end), toString(tags))) AS record_id, "
            "coalesce(nullIf(ResourceAttributes['krateo.org'], ''), 'default') AS org, ResourceAttributes['krateo.tenant'] AS tenant, "
            "ResourceAttributes['krateo.blueprint'] AS blueprint, Attributes['krateo.resource.id'] AS resource_id, "
            "substring(MetricName, 14) AS metric, Value AS quantity, MetricUnit AS unit, "
            "window_end - toIntervalSecond(toUInt32OrZero(ResourceAttributes['krateo.usage.interval'])) AS window_start, "
            "toDateTime64(TimeUnix, 3, 'UTC') AS window_end, "
            f"mapFromArrays(arrayMap(k -> substring(k, 18), {dims}), arrayMap(k -> Attributes[k], {dims})) AS tags, 'otel' AS source "
            f"FROM default.{src} WHERE startsWith(MetricName, 'krateo.usage.') AND {kindcond} "
            "AND ResourceAttributes['krateo.sandbox.run_id'] = '' AND ResourceAttributes['k8s.namespace.name'] NOT LIKE 'bp-sbx-%' "
            "AND ResourceAttributes['krateo.tenant'] != ''")


DDL_COUNT = ("SELECT count() FROM system.query_log WHERE user = 'chart_ddl' AND type = 'QueryFinish' "
             "AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') AND event_time >= toDateTime({t})")


def ddl_since(srv, t):
    srv.s("SYSTEM FLUSH LOGS")
    return srv.s(DDL_COUNT.format(t=t))


def run_checks(srv, sv, scripts, cm):
    GAUGE, SUM = "otel_metrics_gauge", "otel_metrics_sum"
    T = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)  # not a fixed date: health records expire
    ts = lambda t: t.strftime("%Y-%m-%d %H:%M:%S.000")

    print("\n== first apply: no metric tables yet, as on a fresh install")
    check(srv.ready(), "ClickHouse answered")
    srv.load_schema(cm)
    check(srv.s("SELECT count() FROM system.databases WHERE name IN ('showback', 'cmp', 'llm_usage')") == "0", "(control) the server starts with none of the chart's databases: nothing is a startup script")
    rc, log = srv.apply()
    check(rc == 0 and "failed 0" in log, f"the applier exits 0 ({log.strip().splitlines()[-1] if log.strip() else ''})")
    calm = lambda text: not any(x in text for x in ("WARN", "warnings", "not as expected"))
    check(calm(log), "a fresh install: the run warns of nothing")
    check(srv.s("SELECT count() FROM system.databases WHERE name IN ('showback', 'cmp', 'llm_usage')") == "3", "the databases showback, cmp and llm_usage exist")
    check(srv.s("SELECT count() FROM system.tables WHERE (database, name) IN (('showback', 'usage_records'), ('cmp', 'health_records'))") == "2",
          "both target tables exist, made by the Job")
    # 0.1.122: the Job makes the collector tables (the metric tables the views read) BEFORE the views in the same run, so the views exist after the
    # FIRST apply. Before, the first apply skipped them (their guards need the source tables) and a second apply, after the collectors had made
    # the tables, created them: the rows of that gap were never billed. The guards stay: they keep the step idempotent and skip a view whose source
    # table could not be made (the failed step is reported, the run exits 1).
    check(srv.s("SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('otel_logs', 'otel_traces', 'otel_metrics_gauge', 'otel_metrics_sum', "
                "'otel_metrics_histogram', 'otel_metrics_exponential_histogram', 'otel_metrics_summary', 'krateo_audit', 'otel_traces_trace_id_ts')") == "9",
          "the collector tables exist after the first run, made by the Job")
    check(srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE engine = 'MaterializedView' AND database IN ('showback', 'cmp')")
          == "mv_otel_health,mv_otel_usage_gauge,mv_otel_usage_sum", "all three billing and health views exist after the FIRST run")
    first = prow(sv, "otel_metrics_gauge", "svc-first", "first.run", "count", "gauge", dt.datetime(2026, 11, 30, 12, 0, 0), 4)
    check(all(ok for ok, _ in srv.plant([first])), "(setup) a production row inserted right after the first run")
    check(srv.s("SELECT count(), sum(quantity) FROM showback.usage_records WHERE blueprint = 'svc-first'") in ("1\t4", "1\t4.0"),
          "that row is billed exactly once by the view made in the first run (not skipped, not twice)")
    srv.cli("TRUNCATE TABLE showback.usage_records")

    print("\n== back to an install made by an older collector: the views and the collector tables dropped, the old tables recreated")
    for v in VIEWS:
        srv.cli(f"DROP VIEW IF EXISTS {v} SYNC")
    for t in ("otel_traces_trace_id_ts_mv", "otel_traces_trace_id_ts", "otel_traces", "otel_logs", "krateo_audit", "otel_metrics_gauge", "otel_metrics_sum",
              "otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary"):
        srv.cli(f"DROP TABLE IF EXISTS default.{t} SYNC")

    print("\n== the collectors create the metric tables; a row exists BEFORE the views")
    for t in ("otel_metrics_gauge", "otel_metrics_sum"):
        check(srv.cli(sv.DDL[t])[0], f"(setup) default.{t} from the exporter's DDL")
    for t in ("otel_logs", "krateo_audit", "otel_metrics_histogram"):  # real tables beside, so a refusal is ACCESS_DENIED
        if t == "otel_logs":  # window 0 still creates the real otel_logs at the first apply (0.1.89); this test wants its stand-in, with Timestamp for the chart's ADD COLUMN
            srv.cli("DROP TABLE IF EXISTS default.otel_logs SYNC")
        ddl = sv.DDL.get(t) or f"CREATE TABLE default.{t} (" + ("Timestamp DateTime64(9), " if t == "otel_logs" else "Timestamp DateTime64(9) DEFAULT now64(9), " if t == "krateo_audit" else "") + "x UInt8) ENGINE = MergeTree ORDER BY x"
        if t == "krateo_audit":  # with the chart's own expiry: this test is not about the line for another one (tests/audit-retention-docker.py)
            ddl += re.search(r"\sTTL [^\n]+", next(s["query"] for s in scripts if s["name"].endswith("-table-krateo_audit")))[0]
        check(srv.cli(ddl)[0], f"(setup) default.{t}")
    pre = prow(sv, GAUGE, "svc-a", "before.views", "count", "gauge", T - dt.timedelta(hours=1), 9)
    check(all(ok for ok, _ in srv.plant([pre])), "a production row inserted before the views exist")

    print("\n== an install that already has the usage views (their 0.1.98 definition, no comment): the applier changes them in place")
    check(srv.cli(old_view("showback.mv_otel_usage_gauge", "showback.usage_records", GAUGE, "Attributes['krateo.usage.kind'] IN ('gauge', 'capacity')"))[0],
          "(setup) the old gauge view, as an existing install holds it")
    check(srv.cli(old_view("showback.mv_otel_usage_sum", "showback.usage_records", SUM,
                           "AggregationTemporality = 1 AND IsMonotonic AND Attributes['krateo.usage.kind'] = 'counter'"))[0], "(setup) the old sum view")
    time.sleep(1.1)
    t_apply = srv.s("SELECT toUnixTimestamp(now())")
    time.sleep(1.1)
    rc, log = srv.apply()
    check(rc == 0 and "failed 0" in log, f"the second apply exits 0 ({' | '.join(l for l in log.splitlines() if 'FAILED' in l or 'last answer' in l or 'failed' in l)[:600] or (log.strip().splitlines()[-1] if log.strip() else '')})")
    check("mv_otel_usage_gauge-modify-query: applied" in log and "mv_otel_usage_sum-modify-query: applied" in log
          and "mv_otel_usage_gauge-create: applied" not in log and "mv_otel_health-create: applied" in log,
          "the two old views were changed in place (MODIFY QUERY), not dropped or created again; the health view, absent, was created")
    got = srv.s("SELECT name FROM system.tables WHERE engine = 'MaterializedView' AND database IN ('showback', 'cmp') ORDER BY database, name")
    check(got.split("\n") == ["mv_otel_health", "mv_otel_usage_gauge", "mv_otel_usage_sum"], f"the three views exist ({got.split()})")
    marks = {v: srv.s(f"SELECT comment FROM system.tables WHERE database = '{v.split('.')[0]}' AND name = '{v.split('.')[1]}'") for v in VIEWS}
    expect = {v: re.search(r"COMMENT '(chart-ddl:[0-9a-f]{16})'", next(s["query"] for s in scripts if s["name"].endswith(f"{v}-create"))).group(1) for v in VIEWS}
    check(marks == expect, f"every view carries the hash of its definition in its comment ({marks})")
    check(ddl_since(srv, t_apply) != "0", "(control) that apply issued DDL as chart_ddl")
    for v in VIEWS:
        db, name = v.split(".")
        ddl = srv.s(f"SELECT create_table_query FROM system.tables WHERE database = '{db}' AND name = '{name}'")
        check("SQL SECURITY DEFINER" in ddl and f"DEFINER = `{DEFINER}`" in ddl, f"{v}: create_table_query says DEFINER = `{DEFINER}` SQL SECURITY DEFINER")
        check(f"TO {db}." in ddl, f"{v}: writes to its target with TO")
    check(srv.s("SELECT count() FROM default.otel_metrics_gauge WHERE MetricName = 'krateo.usage.before.views'") == "1"
          and srv.s("SELECT count() FROM showback.usage_records") == "0",
          "no backfill: the row inserted before the views is in the source table and not in usage_records")
    check(srv.s("SELECT count() FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime'") == "1",
          "the ADD COLUMN step added TimestampTime to the stand-in otel_logs that lacked it")

    print("\n== steady state: a run against a complete schema issues NO DDL")
    ver = srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database IN ('showback', 'cmp')")
    time.sleep(1.1)
    t_steady = srv.s("SELECT toUnixTimestamp(now())")
    time.sleep(1.1)
    rc, log = srv.apply()
    check(rc == 0 and "applied 0" in log and "failed 0" in log, f"the third apply applies nothing ({log.strip().splitlines()[-1] if log.strip() else ''})")
    check(calm(log), "and it warns of nothing")
    check(ddl_since(srv, t_steady) == "0", "chart_ddl issued no CREATE, ALTER, DROP or RENAME in that run (SELECTs only)")
    check(srv.restart() and srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database IN ('showback', 'cmp')") == ver,
          "a restart changes nothing either")

    print("\n== the applier retries a transient error and fails visibly when a statement cannot be applied")
    srv.cli("DROP DATABASE llm_usage SYNC")
    shim = ("#!/bin/sh\nf=/shim/count\nn=$(cat $f 2>/dev/null || echo 0)\n"
            "case \"$*\" in *'CREATE DATABASE IF NOT EXISTS llm_usage'*) if [ $n -lt 2 ]; then echo $((n+1)) > $f; "
            "echo 'Code: 529. DB::Exception: Cannot enqueue query on this replica, NOT_A_LEADER' >&2; exit 210; fi;; esac\n"
            "exec /usr/bin/clickhouse-client \"$@\"\n")
    sd = tempfile.mkdtemp(prefix="ch-shim-")
    with open(os.path.join(sd, "clickhouse-client"), "w") as f:
        f.write(shim)
    os.chmod(os.path.join(sd, "clickhouse-client"), 0o755)
    subprocess.run(["docker", "exec", srv.name, "rm", "-rf", "/shim"], check=True, capture_output=True)
    subprocess.run(["docker", "cp", sd, f"{srv.name}:/shim"], check=True, capture_output=True)
    os.unlink(os.path.join(sd, "clickhouse-client"))
    os.rmdir(sd)
    rc, log = srv.apply(path="/shim:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    check(rc == 0 and log.count("database-llm_usage: statement attempt") == 2 and srv.s("SELECT count() FROM system.databases WHERE name = 'llm_usage'") == "1",
          f"a statement that fails twice with NOT_A_LEADER is retried and then applied (the run exits {rc})")
    srv.cli("DROP DATABASE llm_usage SYNC")
    rc, log = srv.apply(user="otel_writer")
    check(rc == 1 and "FAILED step 0" in log and "applied 0" in log,
          "a user without the grants: the run exits 1 and names each failed step (ACCESS_DENIED is not retried)")
    rc, log = srv.apply(attempts=2)
    check(rc == 0 and srv.s("SELECT count() FROM system.databases WHERE name = 'llm_usage'") == "1", "the next run with the right user heals the missing database")

    print("\n== chart_ddl holds exactly its grants, and no more")
    got = srv.s("SHOW GRANTS", CHART_DDL).split("\n")
    info("SHOW GRANTS: " + " | ".join(got))
    U = f"TO {CHART_DDL}"
    want = [f"GRANT SET DEFINER ON `{DEFINER}` {U}", f"GRANT CREATE DATABASE ON cmp.* {U}", f"GRANT CREATE DATABASE ON showback.* {U}",
            f"GRANT CREATE DATABASE ON llm_usage.* {U}",
            f"GRANT SELECT, INSERT, CREATE TABLE ON cmp.health_records {U}", f"GRANT SELECT, INSERT, CREATE TABLE ON showback.usage_records {U}",
            f"GRANT CREATE TABLE ON default.krateo_maintenance_windows {U}", f"GRANT CREATE TABLE ON default.krateo_audit {U}",
            f"GRANT SHOW TABLES ON default.krateo_audit_worm_mv {U}",   # (0.1.138) the step report-collector-user-views
            f"GRANT ALTER ADD COLUMN(earlier, newest_ns, period_days, seal_form) ON default.krateo_audit_seal {U}",   # (0.1.140) these four columns and no other
            f"GRANT SELECT, INSERT, CREATE TABLE ON default.otel_traces_trace_id_ts {U}",
            f"GRANT CREATE VIEW ON default.otel_traces_trace_id_ts_mv {U}",
            f"GRANT SELECT, ALTER SETTINGS, CREATE TABLE ON default.otel_traces {U}",
            f"GRANT ALTER ADD COLUMN, ALTER SETTINGS, CREATE TABLE, SELECT(Body, ResourceAttributes, ScopeName, Timestamp) ON default.otel_logs {U}",
            # (0.1.134) the table for security logs, tests/security-log-table-docker.py
            f"GRANT CREATE DATABASE ON krateo_security.* {U}", f"GRANT CREATE TABLE, SELECT(Source, Timestamp) ON krateo_security.krateo_security_logs {U}",
            f"GRANT SELECT, INSERT, CREATE TABLE ON default.security_log_check {U}", f"GRANT SET DEFINER ON security_check {U}",
            f"GRANT ALTER MODIFY COMMENT, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, CREATE VIEW ON krateo_security.rv_security_log_check {U}",
            f"GRANT SELECT, CREATE VIEW, DROP VIEW ON krateo_security.v_security_rows {U}", f"GRANT SELECT, CREATE VIEW, DROP VIEW ON krateo_security.v_otel_rows {U}",
            f"GRANT SELECT, ALTER SETTINGS, CREATE TABLE ON default.otel_metrics_gauge {U}",
            f"GRANT SELECT, ALTER SETTINGS, CREATE TABLE ON default.otel_metrics_sum {U}"] + \
           [f"GRANT ALTER SETTINGS, CREATE TABLE ON default.{x} {U}" for x in
            ("otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary")] + \
           [f"GRANT ALTER MODIFY COMMENT, ALTER VIEW MODIFY QUERY, CREATE VIEW ON {v} {U}" for v in VIEWS]
    check(sorted(got) == sorted(want), f"{CHART_DDL}: SHOW GRANTS is exactly the DDL's needs (no DROP, TRUNCATE, ALTER DELETE, GRANT OPTION or ALL)")
    for sql, what in (("DROP TABLE showback.usage_records", "DROP a table"), ("DROP VIEW showback.mv_otel_usage_gauge", "DROP a view"),
                      ("TRUNCATE TABLE showback.usage_records", "TRUNCATE"), ("ALTER TABLE showback.usage_records DELETE WHERE 1", "ALTER DELETE"),
                      ("SELECT count() FROM default.krateo_audit", "SELECT krateo_audit"), ("SELECT x FROM default.otel_logs", "SELECT a column of otel_logs outside its four"),
                      ("CREATE TABLE default.krateo_audit_x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE outside its list"),
                      ("CREATE USER evil", "CREATE USER"), ("GRANT SELECT ON default.otel_logs TO chart_ddl", "GRANT")):
        r = srv.cli(sql, CHART_DDL)
        check(r[0] is False and r[1] in ("497", "164"), f"{CHART_DDL}: refused ({r[1]}): {what}")

    print("\n== production usage rows land, with the right fields")
    rows = [prow(sv, GAUGE, "svc-a", "instances.count", "count", "gauge", T, 3, dims={"tier": "gold", "region": "eu"}),
            prow(sv, GAUGE, "svc-a", "storage.bytes", "By", "capacity", T, 1024, rid="vol-1", org="acme"),
            prow(sv, SUM, "svc-a", "requests.total", "1", "counter", T, 5, interval="60")]
    r1 = srv.plant(rows[:2], "otel_writer") + srv.plant(rows[2:], "gateway-writer")
    check(all(ok for ok, _ in r1), f"production rows insert as otel_writer (gauge, capacity) and gateway-writer (counter) ({r1})")
    got = usage(srv, "blueprint = 'svc-a'").split("\n")
    want = [f"default\tt1\tsvc-a\tr1\tinstances.count\t3\tcount\t{ts(T - dt.timedelta(seconds=300))}\t{ts(T)}\t{{'region':'eu','tier':'gold'}}\totel\t32",
            f"default\tt1\tsvc-a\tr1\trequests.total\t5\t1\t{ts(T - dt.timedelta(seconds=60))}\t{ts(T)}\t{{}}\totel\t32",
            f"acme\tt1\tsvc-a\tvol-1\tstorage.bytes\t1024\tBy\t{ts(T - dt.timedelta(seconds=300))}\t{ts(T)}\t{{}}\totel\t32"]
    check(got == want, f"exactly the three production rows, every field as expected\n       got  {got}\n       want {want}")
    # The target table carries composition_id, blueprint_version and class (showback 0.10.0, composition-level showback). The views
    # name their columns and do not set them, so every view row reads '' there, and record_id is still the hash of the same seven fields.
    check(n(srv, "SELECT count(), countIf(composition_id = '' AND blueprint_version = '' AND class = ''), "
                 "countIf(record_id = hex(sipHash128(org, tenant, blueprint, resource_id, metric, toString(window_end), toString(tags)))) "
                 "FROM showback.usage_records WHERE blueprint = 'svc-a'") == "3\t3\t3",
          "the view rows have composition_id = blueprint_version = class = '' and the record_id of the seven-field hash, as before the columns existed")
    check(n(srv, "SELECT arrayStringConcat(arraySlice(groupArray(name), -3), ',') FROM (SELECT name FROM system.columns "
                 "WHERE database = 'showback' AND table = 'usage_records' ORDER BY position)") == "composition_id,blueprint_version,class",
          "the three new columns are the last three of showback.usage_records, in that order")

    print("\n== rows that must NOT land, each beside a production twin that does")
    neg = [  # (metric, why, rows)
        ("n.run", "a run-tagged gauge (krateo.sandbox.run_id set)", prow(sv, GAUGE, "svc-a", "n.run", "count", "gauge", T, 1, run="run-9")),
        ("n.runsum", "a run-tagged delta counter", prow(sv, SUM, "svc-a", "n.runsum", "1", "counter", T, 1, run="run-9")),
        ("n.ns", "a gauge from a bp-sbx-* namespace without a run id (the second belt)", prow(sv, GAUGE, "svc-a", "n.ns", "count", "gauge", T, 1, ns="bp-sbx-abc")),
        ("n.nsum", "a delta counter from a bp-sbx-* namespace", prow(sv, SUM, "svc-a", "n.nsum", "1", "counter", T, 1, ns="bp-sbx-abc")),
        ("n.both", "a gauge with a run id AND a sandbox namespace", prow(sv, GAUGE, "svc-a", "n.both", "count", "gauge", T, 1, run="run-9", ns="bp-sbx-abc")),
        ("n.notenant", "a gauge without a tenant", prow(sv, GAUGE, "svc-a", "n.notenant", "count", "gauge", T, 1, tenant="")),
        ("n.cumulative", "a CUMULATIVE sum", prow(sv, SUM, "svc-a", "n.cumulative", "1", "counter", T, 1, temporality=2)),
        ("n.nonmono", "a non-monotonic delta sum", prow(sv, SUM, "svc-a", "n.nonmono", "1", "counter", T, 1, monotonic=False)),
        ("n.kindgauge", "a gauge whose krateo.usage.kind says counter", prow(sv, GAUGE, "svc-a", "n.kindgauge", "1", "counter", T, 1)),
        ("n.kindsum", "a sum whose krateo.usage.kind says gauge", prow(sv, SUM, "svc-a", "n.kindsum", "1", "gauge", T, 1)),
    ]
    twins = [prow(sv, GAUGE, "svc-a", f"{m}.twin", "count", "gauge", T, 1) for m, *_ in neg if m not in ("n.runsum", "n.nsum", "n.cumulative", "n.nonmono", "n.kindsum")] + \
            [prow(sv, SUM, "svc-a", f"{m}.twin", "1", "counter", T, 1) for m, *_ in neg if m in ("n.runsum", "n.nsum", "n.cumulative", "n.nonmono", "n.kindsum")]
    other = [sv.row(GAUGE, "", "svc-a", "", "1", "", T, 1, metric="process.cpu.time", res={"krateo.tenant": "t1"}),
             sv.row(GAUGE, "", "svc-a", "", "1", "", T, 1, metric="krateo.other.thing", res={"krateo.tenant": "t1"})]
    r2 = srv.plant([x[2] for x in neg] + twins + other, "otel_writer")
    check(all(ok for ok, _ in r2), f"the planted rows insert ({r2})")
    for m, why, _ in neg:
        check(srv.s(f"SELECT count() FROM default.{GAUGE} WHERE MetricName = 'krateo.usage.{m}'") == "1"
              or srv.s(f"SELECT count() FROM default.{SUM} WHERE MetricName = 'krateo.usage.{m}'") == "1", f"(control) the source table holds: {why}")
        check(n(srv, f"SELECT count() FROM showback.usage_records WHERE metric = '{m}'") == "0", f"NEVER lands: {why}")
    for m, *_ in neg:
        check(n(srv, f"SELECT count() FROM showback.usage_records WHERE metric = '{m}.twin'") == "1", f"(control) its production twin {m}.twin lands")
    check(n(srv, "SELECT count() FROM showback.usage_records WHERE metric IN ('process.cpu.time', 'cpu.time', 'other.thing', 'thing')") == "0"
          and n(srv, "SELECT count() FROM showback.usage_records") == str(3 + len(neg)),
          f"no non-krateo.usage.* metric lands; usage_records holds exactly {3 + len(neg)} rows")
    check(srv.s(DIAGNOSTIC) == "1", "the documented diagnostic counts the one production row that had no tenant (n.notenant)")

    print("\n== sandbox usage under tenant sandbox-test is admitted, with the run id as a tag; every other sandbox row stays out")
    SB = "sandbox-test"
    sbx = [prow(sv, GAUGE, "svc-s", "sbx.gauge", "count", "gauge", T, 4, tenant=SB, run="run-1", dims={"zeta": "1", "alpha": "2"}),
           prow(sv, SUM, "svc-s", "sbx.sum", "1", "counter", T, 6, tenant=SB, run="run-1", interval="60"),
           prow(sv, GAUGE, "svc-s", "sbx.ns", "count", "gauge", T, 5, tenant=SB, run="run-1", ns="bp-sbx-abc"),  # a run id beats the namespace belt
           prow(sv, GAUGE, "svc-s", "sbx.run2", "count", "gauge", T, 4, tenant=SB, run="run-2", dims={"zeta": "1", "alpha": "2"}),
           prow(sv, GAUGE, "svc-s", "sbx.run2", "count", "gauge", T, 4, tenant=SB, run="run-3", dims={"zeta": "1", "alpha": "2"}),
           prow(sv, GAUGE, "svc-s", "sbx.spoof", "count", "gauge", T, 4, tenant=SB, run="run-4", dims={"sandbox_run_id": "forged"})]
    sbn = [prow(sv, GAUGE, "svc-s", "sbx.othertenant", "count", "gauge", T, 1, tenant="t1", run="run-1"),
           prow(sv, SUM, "svc-s", "sbx.othertenant.sum", "1", "counter", T, 1, tenant="t2", run="run-1"),
           prow(sv, GAUGE, "svc-s", "sbx.beltnorun", "count", "gauge", T, 1, tenant=SB, ns="bp-sbx-abc"),  # the belt stays for a row with no run id
           prow(sv, SUM, "svc-s", "sbx.beltnorun.sum", "1", "counter", T, 1, tenant=SB, ns="bp-sbx-abc"),
           prow(sv, GAUGE, "svc-s", "sbx.notenant", "count", "gauge", T, 1, tenant="", run="run-1"),
           prow(sv, SUM, "svc-s", "sbx.cumulative", "1", "counter", T, 1, tenant=SB, run="run-1", temporality=2),
           prow(sv, GAUGE, "svc-s", "sbx.kindgauge", "1", "counter", T, 1, tenant=SB, run="run-1")]
    r5 = srv.plant(sbx + sbn, "otel_writer")
    check(all(ok for ok, _ in r5), f"the sandbox rows insert ({r5})")
    got = usage(srv, "blueprint = 'svc-s' AND metric IN ('sbx.gauge', 'sbx.sum', 'sbx.ns')").split("\n")
    want = [f"default\tsandbox-test\tsvc-s\tr1\tsbx.gauge\t4\tcount\t{ts(T - dt.timedelta(seconds=300))}\t{ts(T)}\t{{'alpha':'2','sandbox_run_id':'run-1','zeta':'1'}}\totel\t32",
            f"default\tsandbox-test\tsvc-s\tr1\tsbx.ns\t5\tcount\t{ts(T - dt.timedelta(seconds=300))}\t{ts(T)}\t{{'sandbox_run_id':'run-1'}}\totel\t32",
            f"default\tsandbox-test\tsvc-s\tr1\tsbx.sum\t6\t1\t{ts(T - dt.timedelta(seconds=60))}\t{ts(T)}\t{{'sandbox_run_id':'run-1'}}\totel\t32"]
    check(got == want, f"a sandbox-test row with a run id lands (gauge, delta counter, and one in a bp-sbx-* namespace), tags sorted with sandbox_run_id among them\n       got  {got}\n       want {want}")
    got = n(srv, "SELECT count(), uniqExact(record_id), arrayStringConcat(arraySort(groupArray(tags['sandbox_run_id'])), ',') FROM showback.usage_records WHERE metric = 'sbx.run2'")
    check(got == "2\t2\trun-2,run-3", f"the same point from two runs is two records (the run id is in the tags, so in record_id) ({got})")
    got = n(srv, "SELECT toString(tags) FROM showback.usage_records WHERE metric = 'sbx.spoof'")
    check(got.replace("\\'", "'") == "{'sandbox_run_id':'run-4'}", f"a datapoint dimension named sandbox_run_id cannot forge the tag ({got})")
    for m in ("sbx.othertenant", "sbx.othertenant.sum", "sbx.beltnorun", "sbx.beltnorun.sum", "sbx.notenant", "sbx.cumulative", "sbx.kindgauge"):
        check(srv.s(f"SELECT count() FROM default.{GAUGE} WHERE MetricName = 'krateo.usage.{m}'") == "1"
              or srv.s(f"SELECT count() FROM default.{SUM} WHERE MetricName = 'krateo.usage.{m}'") == "1", f"(control) the source table holds {m}")
        check(n(srv, f"SELECT count() FROM showback.usage_records WHERE metric = '{m}'") == "0", f"NEVER lands: {m}")
    check(n(srv, "SELECT count() FROM showback.usage_records WHERE NOT mapContains(tags, 'sandbox_run_id') AND metric LIKE 'n.%.twin' OR metric = 'instances.count'") == str(len(neg) + 1),
          "production rows (no run id) carry no sandbox_run_id tag")

    print("\n== idempotence: the same source row twice is one record")
    dup = prow(sv, GAUGE, "svc-a", "dup.metric", "count", "gauge", T, 7, rid="dup-a")
    check(all(ok for ok, _ in srv.plant([dup])), "insert #1 of a source row")
    time.sleep(0.05)
    check(all(ok for ok, _ in srv.plant([dup])), "insert #2 of the same source row")
    got = n(srv, "SELECT count(), uniqExact(record_id) FROM showback.usage_records WHERE metric = 'dup.metric'")
    info(f"rows and distinct record_ids of the doubly inserted point, before OPTIMIZE (a background merge may already have run): {got}")
    check(got.split("\t")[1:] == ["1"] and got.split("\t")[0] in ("1", "2"), "both inserts have ONE and the same record_id")
    check(srv.s("SELECT count() FROM default.otel_metrics_gauge WHERE MetricName = 'krateo.usage.dup.metric'") == "2", "(control) the source table holds both inserts")
    later = prow(sv, GAUGE, "svc-a", "dup.metric", "count", "gauge", T, 8, rid="dup-a")
    time.sleep(0.05)
    check(all(ok for ok, _ in srv.plant([later])), "insert #3: the same point re-delivered with a corrected value")
    check(srv.cli("OPTIMIZE TABLE showback.usage_records FINAL")[0], "OPTIMIZE TABLE showback.usage_records FINAL")
    check(n(srv, "SELECT count(), any(quantity) FROM showback.usage_records WHERE metric = 'dup.metric'") == "1\t8",
          "after OPTIMIZE FINAL: ONE record, the latest delivery's value (8)")
    distinct = [prow(sv, GAUGE, "svc-a", "sep.metric", "count", "gauge", T, 1, rid="x1", dims={"k": "a"}),
                prow(sv, GAUGE, "svc-a", "sep.metric", "count", "gauge", T, 1, rid="x1", dims={"k": "b"}),
                prow(sv, GAUGE, "svc-a", "sep.metric", "count", "gauge", T, 1, rid="x2", dims={"k": "a"}),
                prow(sv, GAUGE, "svc-a", "sep.metric", "count", "gauge", T + dt.timedelta(seconds=300), 1, rid="x1", dims={"k": "a"}),
                prow(sv, GAUGE, "svc-b", "sep.metric", "count", "gauge", T, 1, rid="x1", dims={"k": "a"}),
                prow(sv, GAUGE, "svc-a", "sep.metric", "count", "gauge", T, 1, rid="x1", dims={"k": "a"}, tenant="t2")]
    check(all(ok for ok, _ in srv.plant(distinct)), "six points that differ by a dimension, resource, time, blueprint or tenant")
    srv.cli("OPTIMIZE TABLE showback.usage_records FINAL")
    check(n(srv, "SELECT count(), uniqExact(record_id) FROM showback.usage_records WHERE metric = 'sep.metric'") == "6\t6",
          "after OPTIMIZE FINAL: SIX records with six record_ids (a different series or time never collapses)")
    two = [prow(sv, GAUGE, "svc-a", "ord.metric", "count", "gauge", T, 1, rid="o1", dims={"a": "1", "b": "2"})]
    two2 = [prow(sv, GAUGE, "svc-a", "ord.metric", "count", "gauge", T, 1, rid="o1", dims={"b": "2", "a": "1"})]
    srv.plant(two)
    srv.plant(two2)
    check(n(srv, "SELECT count(), uniqExact(record_id) FROM showback.usage_records WHERE metric = 'ord.metric'") == "2\t1",
          "the same dimensions sent in another order give the same record_id")

    print("\n== health rows")
    HA, HB = T, T + dt.timedelta(seconds=60)
    hrows = [prow_health(sv, "svc-h", "_service", "OK", HA),
             prow_health(sv, "svc-h", "_service", "Critical", HB, reason="db down"),
             prow_health(sv, "svc-h", "api", "Warning", HA, reason="slow"),
             prow_health(sv, "svc-h", None, "OK", HA + dt.timedelta(seconds=30)),
             prow_health(sv, "svc-h", "weird", "Bogus", HA),
             prow_health(sv, "svc-h", "ignored", "OK", HA, value=0.0),
             prow_health(sv, "svc-h", "n.run", "OK", HA, run="run-9"),
             prow_health(sv, "svc-h", "n.ns", "OK", HA, ns="bp-sbx-abc"),
             prow_health(sv, "svc-h", "n.notenant", "OK", HA, tenant=""),
             prow_health(sv, "svc-h", "n.sbxtest", "OK", HA, tenant="sandbox-test", run="run-9"),
             prow_health(sv, "svc-h", "n.sbxtest-ns", "OK", HA, tenant="sandbox-test", run="run-9", ns="bp-sbx-abc"),
             prow_health(sv, "svc-h", "twin", "OK", HA)]
    check(all(ok for ok, _ in srv.plant(hrows, "otel_writer")), "health rows insert as otel_writer")
    check(all(ok for ok, _ in srv.plant([prow_health(sv, "svc-g", "_service", "Warning", HA)], "gateway-writer")), "a health row inserts as gateway-writer")
    got = srv.s("SELECT component, status, reason, toString(checked_at), org, tenant FROM cmp.health_records WHERE blueprint = 'svc-h' ORDER BY component, checked_at")
    want = "\n".join(["_service\tOK\t\t" + ts(HA) + "\tdefault\tt1", "_service\tOK\t\t" + ts(HA + dt.timedelta(seconds=30)) + "\tdefault\tt1",
                      "_service\tCritical\tdb down\t" + ts(HB) + "\tdefault\tt1",
                      "api\tWarning\tslow\t" + ts(HA) + "\tdefault\tt1", "twin\tOK\t\t" + ts(HA) + "\tdefault\tt1",
                      "weird\tUnknown\t\t" + ts(HA) + "\tdefault\tt1"])
    check(got == want, f"health_records holds the history, the missing component as _service, Bogus as Unknown\n       got  {got.splitlines()}\n       want {want.splitlines()}")
    for c, why in (("n.run", "a run-tagged health row"), ("n.ns", "a health row from a bp-sbx-* namespace"),
                   ("n.notenant", "a health row without a tenant"),
                   ("n.sbxtest", "a health row of tenant sandbox-test with a run id (tests must not pollute service health)"),
                   ("n.sbxtest-ns", "a sandbox-test health row from a bp-sbx-* namespace"), ("ignored", "a value-0 health row")):
        check(n(srv, f"SELECT count() FROM cmp.health_records WHERE component = '{c}'") == "0", f"NEVER lands: {why}")
    check(srv.s("SELECT status, reason FROM (SELECT argMax(status, checked_at) AS status, argMax(reason, checked_at) AS reason "
                "FROM cmp.health_records WHERE blueprint = 'svc-h' AND component = '_service')") == "Critical\tdb down",
          "the latest status per component by argMax(status, checked_at) is Critical")
    check(srv.s("SELECT count() FROM cmp.health_records WHERE blueprint = 'svc-g'") == "1", "the gateway-writer's health row landed")
    hd = prow_health(sv, "svc-h", "dup", "OK", HA)
    srv.plant([hd])
    srv.plant([hd])
    srv.cli("OPTIMIZE TABLE cmp.health_records FINAL")
    check(n(srv, "SELECT count() FROM cmp.health_records WHERE component = 'dup'") == "1", "the same health row twice is one record after OPTIMIZE FINAL")

    print("\n== a failing METRIC view must not stop ingestion; an audit view must")
    MV_OFF = ("--materialized_views_ignore_errors=1",)  # the per-connection setting the collectors' metrics exporter sends in its DSN
    check(srv.s("SELECT getSetting('materialized_views_ignore_errors')", "gateway-writer") == "true",
          "gateway-writer: materialized_views_ignore_errors is on in its profile (it writes metrics only)")
    check(srv.s("SELECT getSetting('materialized_views_ignore_errors')", "otel_writer") == "false",
          "otel_writer: the setting is OFF in its profile (audit and trace inserts stay strict)")
    check(srv.cli("SELECT getSetting('materialized_views_ignore_errors')", "otel_writer", settings=MV_OFF) == (True, "true"),
          "otel_writer: the per-connection setting is accepted and takes effect (what the metrics exporter's DSN sets)")
    q_ = "SELECT getSetting('readonly'), getSetting('max_execution_time'), getSetting('max_threads'), getSetting('max_memory_usage')"
    for u in ("otel_writer", "gateway-writer"):
        check(srv.s(q_, u) == srv.s(q_),
              f"{u}: the profile inherits `default` (readonly, time, threads and memory limits as default's)")
    check(srv.s("SELECT getSetting('materialized_views_ignore_errors')") == "false", "(control) `default` does not have the setting on")
    check(srv.s("SELECT getSetting('materialized_views_ignore_errors')", DEFINER) == "false", f"(control) {DEFINER} does not either")

    def broken(label, break_sql, fix_sql, gauge_metric, sum_metric):
        """With the target broken: ingestion works for both inserters, the control insert fails, then recover."""
        print(f"  -- {label}")
        for s_ in break_sql:
            check(srv.cli(s_)[0], f"(break) {s_}")
        g = prow(sv, GAUGE, "svc-b", gauge_metric, "count", "gauge", T, 1, rid="ie")
        sm = prow(sv, SUM, "svc-b", sum_metric, "1", "counter", T, 1, rid="ie")
        h = prow_health(sv, "svc-b", f"ie-{gauge_metric}", "OK", T)
        res = srv.plant([g, h], "otel_writer", settings=MV_OFF) + srv.plant([sm], "gateway-writer")
        check(all(ok for ok, _ in res), f"{label}: the metric INSERT succeeds as otel_writer WITH the per-connection setting (gauge and health) and as gateway-writer (counter) ({res})")
        check(srv.s(f"SELECT count() FROM default.{GAUGE} WHERE MetricName = 'krateo.usage.{gauge_metric}'") == "1"
              and srv.s(f"SELECT count() FROM default.{GAUGE} WHERE MetricName = 'krateo.service.health.status' AND Attributes['krateo.health.component'] = 'ie-{gauge_metric}'") == "1"
              and srv.s(f"SELECT count() FROM default.{SUM} WHERE MetricName = 'krateo.usage.{sum_metric}'") == "1",
              f"{label}: the source rows ARE stored")
        ctl = srv.plant([prow(sv, GAUGE, "svc-b", gauge_metric + ".ctl", "count", "gauge", T, 1, rid="ie")], "default")[0]
        check(ctl[0] is False, f"{label}: (control) the same INSERT as a user WITHOUT the setting fails ({ctl[1]})")
        off = srv.plant([prow(sv, GAUGE, "svc-b", gauge_metric + ".off", "count", "gauge", T, 1, rid="ie")], "otel_writer",
                        settings=("--materialized_views_ignore_errors=0",))[0]
        check(off[0] is False, f"{label}: (control) otel_writer with the setting turned off for the query fails ({off[1]})")
        strict = srv.plant([g, h], "otel_writer")
        check(all(ok is False for ok, _ in strict),
              f"{label}: (control) the SAME metric insert as otel_writer WITHOUT the setting FAILS, so audit-type inserts stay strict ({strict})")
        for s_ in fix_sql:
            check(srv.cli(s_)[0], f"(fix) {s_}")
        srv.plant([prow(sv, GAUGE, "svc-b", gauge_metric + ".after", "count", "gauge", T, 1, rid="ie")], "otel_writer", settings=MV_OFF)
        return srv.s(f"SELECT count() FROM showback.usage_records WHERE metric = '{gauge_metric}.after'")

    usage_ddl = next(x["query"] for x in scripts if "EXISTS showback.usage_records " in x["query"])
    health_ddl = next(x["query"] for x in scripts if "EXISTS cmp.health_records " in x["query"])
    no_dep = "SETTINGS check_table_dependencies = 0"
    plain = srv.cli("DROP TABLE showback.usage_records")
    info(f"a plain DROP of a view's target answers {plain} (informational: ClickHouse's own dependency check)")
    after = broken("the usage target dropped", [f"DROP TABLE IF EXISTS showback.usage_records {no_dep}"], [usage_ddl], "ie.drop", "ie.dropsum")
    check(after == "1", f"the usage target dropped: after the target is created again the view writes to it without being recreated ({after})")
    after = broken("the usage target renamed", [f"RENAME TABLE showback.usage_records TO showback.usage_records_old {no_dep}"],
                   [f"DROP TABLE showback.usage_records_old {no_dep}", usage_ddl], "ie.rename", "ie.renamesum")
    check(after == "1", f"the usage target renamed: recovers after the target is created again ({after})")
    after = broken("the health target dropped", [f"DROP TABLE IF EXISTS cmp.health_records {no_dep}"], [health_ddl], "ie.hdrop", "ie.hdropsum")
    check(srv.s("SELECT count() FROM system.tables WHERE database = 'cmp' AND name = 'health_records'") == "1", "the health target is back")
    bad = "CREATE TABLE showback.usage_records (record_id UInt8, tenant UInt8, quantity Float64) ENGINE = MergeTree ORDER BY tuple()"
    after = broken("the usage target replaced by an incompatible table (a RUNTIME failure inside the view)",
                   [f"DROP TABLE showback.usage_records {no_dep}", bad], [f"DROP TABLE showback.usage_records {no_dep}", usage_ddl],
                   "ie.bad", "ie.badsum")
    check(after == "1", f"the incompatible target replaced by the real one: rows copy again ({after})")

    print("\n== an audit view stays strict: its source insert FAILS while its target is broken")
    # default.krateo_audit is the table otel_writer feeds (the clickhouse/audit exporter) and the WORM view hangs off; a stand-in
    # target and a view with no definer, as the audit-worm chart creates it, are enough to prove the insert's behaviour.
    audit_target = "CREATE TABLE IF NOT EXISTS default.krateo_audit_worm_target (x UInt8) ENGINE = MergeTree ORDER BY x"
    audit_ins = lambda u, st=(): srv.cli("INSERT INTO default.krateo_audit FORMAT JSONEachRow", u, '{"x":1}\n', st)
    for s_ in (audit_target, "CREATE MATERIALIZED VIEW IF NOT EXISTS default.krateo_audit_worm_mv TO default.krateo_audit_worm_target AS SELECT x FROM default.krateo_audit"):
        check(srv.cli(s_)[0], f"(setup) {s_[:90]}")
    r = audit_ins("otel_writer")
    check(r[0] and srv.s("SELECT count() FROM default.krateo_audit_worm_target") == "1", f"(control) with its target in place an audit insert as otel_writer works and the view copies the row ({r})")
    check(srv.cli("DROP TABLE default.krateo_audit_worm_target SETTINGS check_table_dependencies = 0")[0], "(break) the audit view's target dropped")
    r = audit_ins("otel_writer")
    check(r[0] is False, f"an insert into the audit source table as otel_writer FAILS while the view's target is broken, so the collector retries ({r[1]})")
    r = audit_ins("otel_writer", MV_OFF)
    check(r[0] is True, f"(control) the per-connection setting WOULD have hidden that failure, which is why only the metrics exporter sends it ({r})")
    check(srv.cli(audit_target)[0], "(fix) the audit view's target is back")
    r = audit_ins("otel_writer")
    check(r[0] is True, f"after the target is back the audit insert works again ({r})")

    print("\n== billing-mv-definer holds exactly its grants")
    got = srv.s("SHOW GRANTS", DEFINER).split("\n")
    check(sorted(got) == sorted([f"GRANT INSERT ON cmp.health_records TO `{DEFINER}`", f"GRANT INSERT ON showback.usage_records TO `{DEFINER}`",
                                 f"GRANT SELECT ON default.otel_metrics_gauge TO `{DEFINER}`", f"GRANT SELECT ON default.otel_metrics_sum TO `{DEFINER}`"]),
          f"{DEFINER}: SHOW GRANTS is exactly SELECT on the two source tables and INSERT on the two targets ({got})")
    refused = [
        ("SELECT count() FROM showback.usage_records", "SELECT on usage_records"),
        ("SELECT count() FROM cmp.health_records", "SELECT on health_records"),
        ("SELECT count() FROM default.otel_metrics_histogram", "SELECT on the histogram table"),
        ("SELECT count() FROM default.otel_logs", "SELECT on otel_logs"),
        ("SELECT count() FROM default.krateo_audit", "SELECT on krateo_audit"),
        ("SELECT count() FROM system.query_log", "SELECT on system.query_log"),
        ("INSERT INTO default.otel_metrics_gauge (ServiceName) VALUES ('x')", "INSERT into a source table"),
        ("INSERT INTO default.otel_logs (x) VALUES (1)", "INSERT into otel_logs"),
        ("CREATE TABLE showback.x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE"),
        ("CREATE DATABASE other", "CREATE DATABASE"),
        ("CREATE TABLE IF NOT EXISTS showback.usage_records (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE IF NOT EXISTS on the target"),
        ("DROP TABLE showback.usage_records", "DROP the target"),
        ("DROP VIEW showback.mv_otel_usage_gauge", "DROP a view"),
        ("TRUNCATE TABLE showback.usage_records", "TRUNCATE the target"),
        ("ALTER TABLE showback.usage_records DELETE WHERE 1", "ALTER DELETE on the target"),
        ("ALTER TABLE cmp.health_records ADD COLUMN y UInt8", "ALTER ADD COLUMN"),
        ("OPTIMIZE TABLE showback.usage_records FINAL", "OPTIMIZE the target"),
        ("GRANT SELECT ON default.otel_logs TO `" + DEFINER + "`", "GRANT to itself"),
        ("CREATE USER evil", "CREATE USER"),
    ]
    for sql, what in refused:
        r = srv.cli(sql, DEFINER)
        check(r[0] is False and r[1] in ("497", "164"), f"{DEFINER}: refused ({r[1]}): {what}")
    row = '{"record_id":"direct","org":"o","tenant":"t","blueprint":"s","resource_id":"r","metric":"direct.metric","quantity":1,"unit":"u","window_start":"2026-11-30 00:00:00","window_end":"2026-11-30 01:00:00"}'
    check(srv.cli("INSERT INTO showback.usage_records FORMAT JSONEachRow", DEFINER, row + "\n")[0], f"(control) {DEFINER} may INSERT into showback.usage_records")
    for u in ("otel_writer", "gateway-writer"):
        r = srv.cli("INSERT INTO showback.usage_records FORMAT JSONEachRow", u, row + "\n")
        check(r[0] is False and r[1] == "497", f"{u}: cannot write usage_records itself ({r[1]}): the views' rights are the definer's")
        r = srv.cli("SELECT count() FROM showback.usage_records", u)
        check(r[0] is False and r[1] == "497", f"{u}: cannot read usage_records ({r[1]})")
    r = srv.cli("INSERT INTO cmp.health_records FORMAT JSONEachRow", "otel_writer", '{"record_id":"x","org":"o","tenant":"t","blueprint":"s","component":"c","status":"OK","reason":""}\n')
    check(r[0] is False and r[1] == "497", f"otel_writer: cannot write health_records itself ({r[1]})")

    print("\n== billing-mv-definer is only a DEFINER: localhost only, and the views still write")
    check(srv.cli("SELECT currentUser()", DEFINER) == (True, DEFINER), f"{DEFINER} still logs in from inside the server (localhost)")
    ip = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", srv.name], capture_output=True, text=True).stdout.strip()

    def from_other_container(user):
        p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "clickhouse-client", IMAGE, "--host", ip, "--user", user,
                            f"--password={srv.pws[user]}", "-q", "SELECT currentUser()"], capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:200])
    check(bool(ip) and from_other_container("otel_writer") == (True, "otel_writer"),
          "(control) another container reaches the server over the network as otel_writer")
    r = from_other_container(DEFINER)
    check(r == (False, "516"), f"a network login as {DEFINER} with the right password is refused (516) ({r})")
    t_new = T + dt.timedelta(minutes=5)
    srv.plant([prow(sv, GAUGE, "svc-net", "net.check", "count", "gauge", t_new, 7)], "otel_writer", settings=MV_OFF)
    check(srv.s("SELECT count() FROM showback.usage_records WHERE blueprint = 'svc-net' AND metric = 'net.check'") == "1",
          f"the views still write usage_records with {DEFINER} limited to localhost")


WARN = re.compile(r"^schema: WARN table cmp\.health_records: expiry found: (.+), expected: (.+) \(global\.otelRetention\.healthDays\)\. Nothing was changed\. .*: "
                  r"(ALTER TABLE cmp\.health_records MODIFY TTL .+)$", re.M)


def health_expiry(srv, root):
    """global.otelRetention.healthDays on the server of run_checks, with the Job's own script as chart_ddl."""
    print("\n== cmp.health_records expires after global.otelRetention.healthDays")
    ttl = lambda: srv.s("SELECT extract(engine_full, ' TTL (.+?)(?: SETTINGS |$)') FROM system.tables WHERE database = 'cmp' AND name = 'health_records'")
    text = lambda: srv.s("SELECT create_table_query FROM system.tables WHERE database = 'cmp' AND name = 'health_records'")
    want = lambda days: f"toDateTime(checked_at) + toIntervalDay({days})"

    def cm_for(*extra):
        return schema_cm(render(root, "--set", "global.otelDedup.window=0", "--set", "global.clickhouseDefaultUser.closed=false", *extra))

    def run(cm, **env):
        """(exit code, log, the WARN lines as (found, expected, statement), DDL statements chart_ddl issued)"""
        srv.load_schema(cm)
        time.sleep(1.1)
        t = srv.s("SELECT toUnixTimestamp(now())")
        rc, log = srv.apply(extra_env=env)
        return rc, log, WARN.findall(log), ddl_since(srv, t)

    def new_table(ddl=None):
        check(srv.cli("DROP TABLE IF EXISTS cmp.health_records SYNC")[0], "(setup) cmp.health_records dropped")
        if ddl:
            check(srv.cli(ddl, "usage_collector")[0], "(setup) cmp.health_records made by the collector's login with the collector's own DDL, without an expiry")

    def old_and_new():
        """Rows on both sides of 400 days, then OPTIMIZE FINAL: the components that are left."""
        rows = [("old", 401), ("older", 800), ("inside", 399), ("today", 0)]
        srv.cli("TRUNCATE TABLE cmp.health_records")
        for c, d in rows:
            check(srv.cli(f"INSERT INTO cmp.health_records (record_id, org, tenant, blueprint, component, status, reason, checked_at) SELECT '{c}', 'o', 't', 'b', '{c}', 'OK', '', now64(3) - toIntervalDay({d})")[0],
                  f"(setup) a row {d} days old")
        for _ in range(3):   # a merge that runs in the background at that moment can make one OPTIMIZE a no-op
            check(srv.cli("OPTIMIZE TABLE cmp.health_records FINAL")[0], "OPTIMIZE TABLE cmp.health_records FINAL")
            time.sleep(1)
        return srv.s("SELECT arrayStringConcat(arraySort(groupArray(component)), ',') FROM cmp.health_records")

    default, short = cm_for(), cm_for("--set", "global.otelRetention.healthDays=30")
    new_table()
    rc, log, warns, _ = run(default)
    check(rc == 0 and ttl() == want(400) and "WARN" not in log and "warnings" not in log, f"a new table has the expiry {want(400)} and the run warns of nothing ({ttl()}; {log.strip().splitlines()[-1]})")
    got = old_and_new()
    check(got == "inside,today", f"after OPTIMIZE FINAL the rows of 401 and 800 days are gone, those of 399 days and of today are there ({got})")

    before = text()
    rc, log, warns, ddl = run(short)
    check(rc == 0 and len(warns) == 1 and warns[0] == (want(400), want(30), f"ALTER TABLE cmp.health_records MODIFY TTL {want(30)}"),
          f"healthDays 30 on a table with 400: the run exits 0 with one WARN line (found, expected, statement) ({warns})")
    check(text() == before and ddl == "0" and log.strip().splitlines()[-1].endswith(", warnings 1"), f"the table is unchanged, no DDL was issued, the last line counts the warning ({log.strip().splitlines()[-1]})")
    new_table()
    rc, log, warns, _ = run(short)
    check(rc == 0 and ttl() == want(30) and not warns, f"healthDays 30 on a new table: its expiry is 30 days ({ttl()})")

    new_table(HEALTH_DDL)
    before = text()
    check(" TTL " not in before, "(control) that table has no expiry")
    got = old_and_new()
    check(got == "inside,old,older,today", f"(control) without the expiry OPTIMIZE FINAL keeps all four rows ({got})")
    rc, log, warns, ddl = run(default)
    check(rc == 0 and len(warns) == 1 and warns[0][:2] == ("none", want(400)), f"a table without an expiry: the run exits 0 with one WARN line, found: none ({warns})")
    check(text() == before and ddl == "0", "the table is unchanged and no DDL was issued")
    check(srv.s("SELECT count() FROM cmp.health_records") == "4", "its rows are all still there")
    silent = {"data": {k: v for k, v in default["data"].items() if "-expiry-cmp.health_records." not in k}}
    rc, log, none, _ = run(silent)
    check(rc == 0 and len(silent["data"]) == len(default["data"]) - 3 and not none, "(control) without the step's three files the same run writes no such line, so the check above would be red")

    # once a day from the CronJob: the first run of a UTC day has started less than SCHEMA_WARN_SECONDS after midnight
    while not 120 < time.time() % 86400 < 86400 - 120:
        time.sleep(10)   # not across midnight
    since = int(time.time() % 86400)
    for what, env, line in (("the CronJob's first run of the day", {"SCHEMA_RUN": "cronjob", "SCHEMA_WARN_SECONDS": str(since + 100)}, True),
                            ("a later run of the CronJob", {"SCHEMA_RUN": "cronjob", "SCHEMA_WARN_SECONDS": str(since - 60)}, False),
                            ("the Job at the same time of day", {"SCHEMA_RUN": "job", "SCHEMA_WARN_SECONDS": str(since - 60)}, True),
                            ("a CronJob with another form of schedule", {"SCHEMA_RUN": "cronjob"}, True)):
        rc, log, got, ddl = run(default, **env)
        last = log.strip().splitlines()[-1]
        end = ", warnings 1" if line else ", not as expected 1 (named once a day)"
        check(rc == 0 and len(got) == int(line) and ("WARN" in log) == line and last.endswith(end) and ddl == "0" and text() == before,
              f"{what} {'writes the line' if line else 'writes no WARN line and says in its last line that something is not as expected'} ({last})")

    statement = warns[0][2] if warns else "SELECT throwIf(1)"
    check(srv.cli(statement)[0] and ttl() == want(400), f"the statement of the line, run by hand as it stands, sets the expiry ({ttl()})")
    rc, log, warns, _ = run(default)
    check(rc == 0 and "WARN" not in log, "the next run warns of nothing")
    check(srv.cli("ALTER TABLE cmp.health_records MODIFY TTL checked_at + INTERVAL 400 DAY")[0], "(setup) the same period written without toDateTime")
    rc, log, warns, _ = run(default)
    check(rc == 0 and "WARN" not in log, f"the same period in the other form is not warned of ({ttl()})")

    for bad in ("0", "1.5", "-1"):
        r = subprocess.run(["helm", "template", "t", str(root / CHART), "-n", "krateo-system", "--set", f"global.otelRetention.healthDays={bad}"], capture_output=True, text=True)
        check(r.returncode != 0 and "healthDays" in r.stderr, f"healthDays {bad} is refused by the schema, by name")


def main():
    argv = sys.argv[1:]
    args = [a for a in argv if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    sv = load_helpers(root)
    if "--self-test" in argv:
        return self_test(sv)
    docs = render(root, "--set", "global.clickhouseDefaultUser.closed=false")  # the servers here are OPEN (0.1.112 closes it by default)
    chc, scripts, cm = check_render(root, docs)
    if "--render-only" not in argv:
        # The first-apply scenario below is a server on which the collectors have not made the metric tables yet. The default window makes
        # them (the Job creates the collector tables itself), so the views would exist at the first apply; window 0 skips those steps and
        # gives the old first start. tests/otel-dedup-window-docker.py holds the default (tables, and the views, at the first apply).
        docs0 = render(root, "--set", "global.otelDedup.window=0", "--set", "global.clickhouseDefaultUser.closed=false")
        chc = next(x for x in docs0 if x["kind"] == "ClickHouseCluster")
        cm = schema_cm(docs0)
        scripts = steps_of(cm)
        srv, files = start(chc)
        try:
            if "--health-only" in argv:
                check(srv.ready(), "ClickHouse answered")
                srv.load_schema(cm)
                rc, log = srv.apply()
                check(rc == 0, f"the first apply exits 0 ({log.strip().splitlines()[-1] if log.strip() else ''})")
            else:
                run_checks(srv, sv, scripts, cm)
            health_expiry(srv, root)
        finally:
            if failures:
                subprocess.run(["docker", "logs", "--tail", "60", srv.name])
            subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
            for p in files[1:]:
                os.unlink(p)
            os.rmdir(files[0])
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
