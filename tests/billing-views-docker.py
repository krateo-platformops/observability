#!/usr/bin/env python3
"""The billing materialized views on the pinned ClickHouse, with this checkout's rendered users and startup scripts.

What it holds (docs/billing-views.md is the contract):
  1. Render (helm template, default values): the startup scripts create the databases and the two target tables
     (their owners' DDL, IF NOT EXISTS) BEFORE the three views, every view is DEFINER = `billing-mv-definer` with
     SQL SECURITY DEFINER and is gated on its source table by a `condition`; the user billing-mv-definer has ONE
     grants item with exactly SELECT on the two source tables and INSERT on the two targets and `networks` limited
     to ::1 and 127.0.0.1 (it never logs in); ONLY gateway-writer (metrics only) runs under the profile `ingest`
     (`default` plus materialized_views_ignore_errors = 1), otel_writer stays on `default`; the Secret and the env
     variable are wired like every other user's.
  2. Start clickhouse/clickhouse-server:26.10.3.7 with the rendered users.d and startup scripts and prove, with the
     exporter's real DDL for the metric tables and rows inserted AS otel_writer and AS gateway-writer:
       - a first start, before the collectors made the metric tables, skips the views (no error) and still makes
         the databases and targets; after the tables exist, a restart creates the views; a row inserted before
         that is not copied (no backfill);
       - production usage rows (gauge, capacity, delta monotonic counter, with dimensions) land in
         showback.usage_records with the right fields, tenant, window and tags; cumulative, non-monotonic and
         kind-mismatched rows, other metrics and rows without a tenant never do;
       - NEGATIVE CONTROLS: a row with a non-empty krateo.sandbox.run_id never lands, and neither does a row whose
         host namespace is bp-sbx-*, in the usage and the health view, each beside a production twin that does;
       - idempotence: the same source row inserted twice has one record_id and collapses to one record after
         OPTIMIZE FINAL (the later insert wins); rows that differ only by a dimension, a resource or a time do not;
       - health rows land in cmp.health_records with the status as an Enum8 and the latest status per component by
         argMax(status, checked_at); an unknown status becomes Unknown;
       - a failing METRIC view does not stop ingestion: with the target dropped, renamed or replaced, the source
         INSERT still succeeds as gateway-writer (its profile) and as otel_writer WITH the per-connection setting
         materialized_views_ignore_errors=1 (what the host collectors' metrics exporter sends), and the source row is
         stored; the SAME insert as otel_writer WITHOUT the setting FAILS (so audit and trace inserts stay strict), as
         does it for `default` and with the setting turned off per query; the views work again once the target is back;
       - an insert into default.krateo_audit (the audit view's source table, which otel_writer feeds) FAILS while its
         view's target is broken, and works again once the target is back;
       - billing-mv-definer holds exactly its four grants and cannot do anything else; the inserters cannot write
         the targets; the views' create_table_query says SQL SECURITY DEFINER with that user; the views still write
         with the definer limited to localhost, and a network login as the definer is refused.

Needs docker, helm with the chart's subchart vendored under charts/ (nothing is downloaded), PyYAML.
Run: python3 tests/billing-views-docker.py [repo-root]
     --render-only   step 1 only (no docker)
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

CHART = "charts/krateo-observability"
IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on krateo-057 (since 2026-11-11)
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
                " ingested_at DateTime64(3, 'UTC') DEFAULT now64(3)) ENGINE = ReplacingMergeTree(ingested_at)"
                " PARTITION BY toYYYYMM(window_start)"
                " ORDER BY (org, tenant, blueprint, metric, resource_id, window_start, record_id)")
HEALTH_DDL = ("CREATE TABLE IF NOT EXISTS cmp.health_records ( record_id String, org LowCardinality(String),"
              " tenant LowCardinality(String), blueprint LowCardinality(String), component LowCardinality(String),"
              " status Enum8('OK' = 1, 'Warning' = 2, 'Critical' = 3, 'Unknown' = 4), reason String,"
              " checked_at DateTime64(3, 'UTC') DEFAULT now64(3)) ENGINE = ReplacingMergeTree(checked_at)"
              " PARTITION BY toYYYYMM(checked_at) ORDER BY (org, tenant, blueprint, component, record_id)")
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


def check_render(root, docs):
    chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    users, profiles = euc["users"], euc["profiles"]
    ss = spec["settings"]["extraConfig"]["startup_scripts"]
    scripts = ss["scripts"]
    # 0.1.87's fourteen dedup scripts (the collector tables and their ALTERs, tests/otel-dedup-window-docker.py) are not this test's subject.
    q = [s["query"] for s in scripts if "non_replicated_deduplication_window" not in s["query"] and "ADD COLUMN IF NOT EXISTS TimestampTime" not in s["query"]]
    kind = [re.match(r"(CREATE (?:DATABASE|TABLE|MATERIALIZED VIEW)) IF NOT EXISTS ([\w.]+)", x) for x in q]
    check(all(kind), "every startup script is CREATE DATABASE | TABLE | MATERIALIZED VIEW ... IF NOT EXISTS")
    names = [(m.group(1).split()[-1], m.group(2)) for m in kind if m]
    check(ss.get("throw_on_error") is False, "startup_scripts: throw_on_error false (a failed script never stops the server)")
    pos = {n: i for i, (_, n) in enumerate(names)}
    check(all(pos.get(t, 99) < min(pos.get(v, -1) for v in VIEWS) for t in TARGETS),
          "both target tables are created before the first view")
    check(all(pos.get(d, 99) < pos.get(t, -1) for d, t in (("showback", "showback.usage_records"), ("cmp", "cmp.health_records"))),
          "each database is created before its table")
    check([n for k, n in names if k == "VIEW"] == list(VIEWS), f"the views are exactly {list(VIEWS)}, in that order")
    for v, src in VIEWS.items():
        s = next((x for x in scripts if f"EXISTS {v} " in x["query"]), {})
        text = s.get("query", "")
        check("DEFINER = `billing-mv-definer` SQL SECURITY DEFINER" in text, f"{v}: DEFINER = `{DEFINER}` SQL SECURITY DEFINER")
        check(s.get("condition") == f"SELECT count() = 1 FROM system.tables WHERE database = 'default' AND name = '{src}'",
              f"{v}: runs only when default.{src} exists (the condition)")
        check(f"FROM default.{src}\n" in text, f"{v}: reads default.{src}")
        check("ResourceAttributes['krateo.sandbox.run_id'] = ''" in text, f"{v}: excludes every row with a run id")
        check("ResourceAttributes['k8s.namespace.name'] NOT LIKE 'bp-sbx-%'" in text, f"{v}: excludes the sandbox host namespaces")
        check("ResourceAttributes['krateo.tenant'] != ''" in text, f"{v}: excludes rows without a tenant")
    tbl = {n: next(x for x in q if f"EXISTS {n} " in x) for k, n in names if k == "TABLE"}
    norm = lambda x: re.sub(r"\s+", " ", x).strip()
    check(norm(tbl["showback.usage_records"]) == SHOWBACK_DDL and norm(tbl["cmp.health_records"]) == HEALTH_DDL,
          "the two target tables are created with exactly their owners' DDL (ReplacingMergeTree on ingested_at and checked_at)")
    u = users.get(DEFINER, {})
    g = u.get("grants") or []
    check(u.get("password_sha256_hex") == {"@from_env": DEFINER_ENV} and u.get("profile") == "default"
          and set(u) == {"password_sha256_hex", "profile", "grants", "networks"},
          f"{DEFINER}: password from {DEFINER_ENV}, profile default, grants and networks, no other key")
    check(u.get("networks") == {"ip": ["::1", "127.0.0.1"]}, f"{DEFINER}: networks are ::1 and 127.0.0.1, two ip items (it is only ever a DEFINER)")
    check(len(g) == 1 and set(g[0]) == {"query"} and g[0]["query"].count("GRANT") == 1, f"{DEFINER}: ONE grants item, ONE statement")
    check(profiles.get("ingest") == {"profile": "default", "materialized_views_ignore_errors": 1},
          "the profile ingest is `default` plus materialized_views_ignore_errors = 1 and nothing else")
    check(sorted(n for n, x in users.items() if x.get("profile") == "ingest") == ["gateway-writer"],
          "exactly gateway-writer (metrics only) runs under the profile ingest")
    check(users.get("otel_writer", {}).get("profile") == "default",
          "otel_writer stays on the default profile: its audit and trace views must fail an insert they cannot serve")
    env = {e["name"]: e for e in spec["containerTemplate"]["env"]}
    check(((env.get(DEFINER_ENV) or {}).get("valueFrom") or {}).get("secretKeyRef") == {"name": DEFINER, "key": "password_sha256_hex"},
          f"env {DEFINER_ENV} reads Secret {DEFINER}/password_sha256_hex")
    sec = next((x for x in docs if x["kind"] == "Secret" and x["metadata"]["name"] == DEFINER), None)
    check(sec is not None and set(sec["data"]) == {"username", "password", "password_sha256_hex"}
          and base64.b64decode(sec["data"]["username"]).decode() == DEFINER, f"Secret {DEFINER}: username, password, password_sha256_hex")
    doc = (root / DOC).read_text() if (root / DOC).exists() else ""
    check(DIAGNOSTIC in doc, f"{DOC} gives the diagnostic query for rows without a tenant, byte for byte")
    return chc, scripts


# --- step 2: ClickHouse ---------------------------------------------------------------------------------------------

class Server:
    def __init__(self, name, pws):
        self.name, self.pws = name, pws

    def cli(self, sql, user="default", stdin=None, settings=()):
        cmd = ["docker", "exec", "-i", self.name, "clickhouse-client", "--user", user, f"--password={self.pws[user]}", *settings, "-q", sql]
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

    def ready(self):
        for _ in range(120):
            if self.cli("SELECT 1") == (True, "1"):
                return True
            time.sleep(1)
        return False

    def restart(self):
        subprocess.run(["docker", "restart", self.name], check=True, capture_output=True)
        return self.ready()


def start(chc, scripts):
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    env_lines, pws, var_user = [], {}, {}
    for u, v in euc["users"].items():
        h = v.get("password_sha256_hex")
        if isinstance(h, dict):
            var_user[h["@from_env"]] = u
    for e in spec["containerTemplate"]["env"]:
        if "value" in e:
            env_lines.append(f"{e['name']}={e['value']}")
        elif e["name"] in var_user:
            pw = secrets.token_urlsafe(24)
            pws[var_user[e["name"]]] = pw
            env_lines.append(f"{e['name']}={hashlib.sha256(pw.encode()).hexdigest()}")
    pws["default"] = ""  # this server is OPEN: the empty password
    work = tempfile.mkdtemp(prefix="ch-billing-")
    os.chmod(work, 0o700)
    usersd, configd, envfile = (os.path.join(work, n) for n in ("99-extra-users-config.yaml", "99-extra-config.yaml", "env"))
    with open(usersd, "w") as f:
        yaml.safe_dump(euc, f, sort_keys=True)  # the operator writes this map with its keys sorted
    with open(configd, "w") as f:  # the rendered startup_scripts, as the operator writes extraConfig to config.d
        yaml.safe_dump({"startup_scripts": spec["settings"]["extraConfig"]["startup_scripts"]}, f, sort_keys=True)
    for p in (usersd, configd):
        os.chmod(p, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(env_lines + ["CLICKHOUSE_SKIP_USER_SETUP=1"]) + "\n")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    name = f"ch-billing-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--env-file", envfile,
                    "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro",
                    "-v", f"{configd}:/etc/clickhouse-server/config.d/99-extra-config.yaml:ro", IMAGE], check=True, capture_output=True)
    return Server(name, pws), (work, usersd, configd, envfile)


def usage(srv, where):
    """The usage_records rows matching `where`, as tab-separated lines."""
    return srv.s(f"SELECT org, tenant, blueprint, resource_id, metric, quantity, unit, toString(window_start), toString(window_end), "
                 f"toString(tags), source, length(record_id) FROM showback.usage_records WHERE {where} ORDER BY metric, resource_id, window_end FORMAT TSVRaw")


def n(srv, sql):
    return srv.s(sql)


def run_checks(srv, sv, scripts):
    GAUGE, SUM = "otel_metrics_gauge", "otel_metrics_sum"
    T = dt.datetime(2026, 11, 30, 12, 0, 0)
    ts = lambda t: t.strftime("%Y-%m-%d %H:%M:%S.000")

    print("\n== first start: no metric tables yet, as on a fresh install")
    check(srv.ready(), "ClickHouse answered on the first start")
    check(srv.s("SELECT count() FROM system.databases WHERE name IN ('showback', 'cmp')") == "2", "the databases showback and cmp exist")
    check(srv.s("SELECT count() FROM system.tables WHERE (database, name) IN (('showback', 'usage_records'), ('cmp', 'health_records'))") == "2",
          "both target tables exist, made by the startup scripts")
    check(srv.s("SELECT count() FROM system.tables WHERE engine = 'MaterializedView' AND database IN ('showback', 'cmp')") == "0",
          "no view yet: each is skipped by its condition while its source table does not exist")
    check(srv.s("SELECT value FROM system.metrics WHERE metric = 'StartupScriptsExecutionState'") == "1",
          "StartupScriptsExecutionState = 1 (Success): a skipped view is not a failed script")

    print("\n== the collectors create the metric tables; a row exists BEFORE the views")
    for t in ("otel_metrics_gauge", "otel_metrics_sum"):
        check(srv.cli(sv.DDL[t])[0], f"(setup) default.{t} from the exporter's DDL")
    for t in ("otel_logs", "krateo_audit", "otel_metrics_histogram"):  # real tables beside, so a refusal is ACCESS_DENIED
        if t == "otel_logs":  # window 0 still creates the real otel_logs at the first start (0.1.89); this test wants its stand-in, with Timestamp for the chart's ADD COLUMN
            srv.cli("DROP TABLE IF EXISTS default.otel_logs SYNC")
        ddl = sv.DDL.get(t) or f"CREATE TABLE default.{t} (" + ("Timestamp DateTime64(9), " if t == "otel_logs" else "") + "x UInt8) ENGINE = MergeTree ORDER BY x"
        check(srv.cli(ddl)[0], f"(setup) default.{t}")
    pre = prow(sv, GAUGE, "svc-a", "before.views", "count", "gauge", T - dt.timedelta(hours=1), 9)
    check(all(ok for ok, _ in srv.plant([pre])), "a production row inserted before the views exist")
    check(srv.restart(), "ClickHouse answered after a restart")
    check(srv.s("SELECT value FROM system.metrics WHERE metric = 'StartupScriptsExecutionState'") == "1", "StartupScriptsExecutionState = 1 after the restart")
    got = srv.s("SELECT name FROM system.tables WHERE engine = 'MaterializedView' AND database IN ('showback', 'cmp') ORDER BY database, name")
    check(got.split("\n") == ["mv_otel_health", "mv_otel_usage_gauge", "mv_otel_usage_sum"], f"the three views exist after the restart ({got.split()})")
    for v in VIEWS:
        db, name = v.split(".")
        ddl = srv.s(f"SELECT create_table_query FROM system.tables WHERE database = '{db}' AND name = '{name}'")
        check("SQL SECURITY DEFINER" in ddl and f"DEFINER = `{DEFINER}`" in ddl, f"{v}: create_table_query says DEFINER = `{DEFINER}` SQL SECURITY DEFINER")
        check(f"TO {db}." in ddl, f"{v}: writes to its target with TO")
    check(srv.s("SELECT count() FROM default.otel_metrics_gauge WHERE MetricName = 'krateo.usage.before.views'") == "1"
          and srv.s("SELECT count() FROM showback.usage_records") == "0",
          "no backfill: the row inserted before the views is in the source table and not in usage_records")
    ver = srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database IN ('showback', 'cmp')")
    check(srv.restart() and srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database IN ('showback', 'cmp')") == ver,
          "another restart changes nothing (CREATE ... IF NOT EXISTS, no ALTER)")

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
                   ("n.notenant", "a health row without a tenant"), ("ignored", "a value-0 health row")):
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


def main():
    argv = sys.argv[1:]
    args = [a for a in argv if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    sv = load_helpers(root)
    if "--self-test" in argv:
        return self_test(sv)
    docs = render(root)
    chc, scripts = check_render(root, docs)
    if "--render-only" not in argv:
        # The first-start scenario below is a server on which the collectors have not made the metric tables yet. Since 0.1.87 the startup
        # scripts make them (default window), so the views would exist at the first start; window 0 skips those scripts and gives the
        # old first start. tests/otel-dedup-window-docker.py holds the default (tables, and the views, at the first start).
        chc = next(x for x in render(root, "--set", "global.otelDedup.window=0") if x["kind"] == "ClickHouseCluster")
        scripts = chc["spec"]["settings"]["extraConfig"]["startup_scripts"]["scripts"]
        srv, files = start(chc, scripts)
        try:
            run_checks(srv, sv, scripts)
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
