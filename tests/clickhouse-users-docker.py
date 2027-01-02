#!/usr/bin/env python3
"""krateo-observability's ClickHouse users: the rendered config, then loaded into ClickHouse.

1. Render (helm template, default values plus a componentValues-shaped overlay) and check the shape:
   - every chart user is in extraUsersConfig.users with password_sha256_hex {"@from_env": <var>},
     a profile that exists, and exactly ONE grants item holding ONE GRANT statement (users.d applies
     only the first item and drops the rest without a word);
   - each statement grants exactly the per-object privileges below, never ON *.*, default.* or
     system.* wholesale, never WITH GRANT OPTION, no ALTER/DROP/TRUNCATE on an audit table;
   - the profiles carry the limits below;
   - containerTemplate.env maps each variable to <Secret>/password_sha256_hex;
   - one Secret per user with exactly username, password, password_sha256_hex, and the hash is the
     sha256 of the password; no generated password appears in the ClickHouseCluster CR;
   - app and otelcollector (0.1.112): upstream's users, their `password` a reference {"@from_env": <var>} to the plain password in
     their generated Secrets (clickhouse-app-credentials, otel-clickhouse-credentials); no password of either is in the
     ClickHouseCluster object, and no published default password is anywhere in the default render (tests/no-published-passwords.py);
   - `default` (0.1.68): the switch global.clickhouseDefaultUser.closed, ON by default since 0.1.112. Rendered in
     both positions: OPEN reads the empty-string hash from CLICKHOUSE_USER_DEFAULT_SHA256_OPEN, any
     host, GRANT ALL with grant option; CLOSED reads the Secret's hash through
     CLICKHOUSE_USER_DEFAULT_SHA256, ::1 and 127.0.0.1, GRANT ALL without grant option; one grants
     item each; `@replace`. Everything else in the two renders is identical (the whole
     ClickHouseCluster spec but users.default, and every non-Secret object), so a flip changes only
     the users config and the pod does not restart;
   - each user's variable reads its own Secret and no other variable reads it;
   - the render fails if an override of containerTemplate.env drops an entry, or points another
     variable at a user's Secret;
   - showback_app (0.1.84): one statement, SHOW GRANTS exactly it, and in docker it creates database showback, a table,
     a dictionary and works in them and is refused everything else (check_showback_app);
   - the schema ConfigMap (templates/clickhouse-schema.yaml, no startup_scripts) starts with CREATE DATABASE IF NOT EXISTS cmp, ends with CREATE DATABASE llm_usage (the view in it is
     created by krateo-llm-usage-writer's initContainer), and every script is a CREATE ... IF NOT EXISTS;
   - every user's rendered `grants` (the chart's, and upstream's app and otelcollector) is
     byte-identical to tests/fixtures/clickhouse-users-grants.json, so a change to one user's grants
     shows up in that file's diff and nobody else's moves with it.
2. Load the rendered users.d YAML and schema applier (the Job script, run as chart_ddl) into the ClickHouse version a production cluster runs,
   with the hashes from a 0600 env file, and check per user: login, readonly, SHOW GRANTS (one line
   per object, as expected), CHECK GRANT on the audit tables, and the per-query settings each client
   sends. Then usage_collector against `cmp`, which must exist before it ever logs in: its own
   CREATE TABLE IF NOT EXISTS and INSERT work, SELECT, any other table and CREATE DATABASE are
   refused, and a restart leaves `cmp` and its rows as they were. Then analyst against the CMP
   contract tables: its grant on showback.usage_records loads while the `showback` database does not
   exist, with no error in the server log; once both tables exist (their real DDLs) analyst reads
   them, can't write, alter, drop or truncate them, and can't read cmp.other or showback.other; a
   restart with `showback` present changes nothing. Last, every user's SHOW GRANTS is
   byte-identical to the fixture. Then `default` in both positions, on one server that is never
   restarted: next to a stand-in for the operator's own no_password `default` (without `@replace`
   the server does not start: the control), OPEN answers an empty password from anywhere and refuses
   another; CLOSED refuses everything from another address, even the right password, and answers
   the right password (and no other) over 127.0.0.1 and ::1; a rename inside a mounted users.d (what the kubelet's symlink swap does)
   flips it both ways while uptime keeps counting; a failed uptime query or a restart is a failure, and
   a red run prints the server's error log.
   Then snowplow_reader's answers (check_portal_wait_end, 0.1.120): a query the time limit stops after its first bytes is a clean 408 with no data
   (control: the same login with the setting off in the URL gets a 200 whose body breaks off), a 200-row answer and one over the 4 MiB buffer come back whole.
   Passwords are generated here and never printed.

Run: python3 tests/clickhouse-users-docker.py [repo-root]   (--render-only skips step 2)
     --write-grants PATH writes what this run saw (rendered grants, SHOW GRANTS) to PATH instead of
     comparing it with the fixture: regenerate the fixture with it, or point [repo-root] at another
     revision's checkout to compare two versions.
Exit 0 = every check passed, 1 = at least one did not.
"""
import base64
import copy
import hashlib
import json
import os
import pathlib
import re
import secrets
import socket
import string
import subprocess
import sys
import tempfile
import time
import datetime
import urllib.error
import urllib.request

import yaml

from clickhouse_users_expected import GRANTS_FIXTURE, apply_schema, parse_grant, privset  # noqa: E402
from vendored import published_secrets, require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/krateo-observability"
IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)

TELEMETRY6 = ["otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum",
              "otel_metrics_histogram", "krateo_audit"]
OTEL_TABLES = ["otel_logs", "otel_traces", "otel_traces_trace_id_ts", "otel_metrics_gauge",
               "otel_metrics_sum", "otel_metrics_histogram", "otel_metrics_exponential_histogram",
               "otel_metrics_summary", "krateo_audit"]


# krateo-portal-rollup's five rollup tables (0.1.78); snowplow_reader reads them, portal_rollup owns them.
PORTAL_ROLLUPS = ["krateo_portal_error_1m", "krateo_portal_usage_1m", "krateo_portal_hist_1m", "krateo_portal_log_stream",
                  "krateo_portal_log_services"]


SEAL_COLUMNS_RIGHT = "ALTER ADD COLUMN(earlier, newest_ns, period_days, seal_form)"   # these four columns and no other


def d(*tables, privs="SELECT"):
    return {f"default.{t}": privs for t in tables}


# user -> (env variable, Secret, profile, {object: privileges}). The kind run of 2026-11-10
# (users-test-C) is where these were proven against a production cluster's DDL, the real seal/verify Jobs and the MVs.
USERS = {
    "sse_proxy": ("CLICKHOUSE_USER_SSE_PROXY_SHA256", "clickhouse-sse-proxy-credentials",
                  "portal_reader", d("otel_logs", "krateo_audit")),
    "snowplow_reader": ("CLICKHOUSE_USER_SNOWPLOW_READER_SHA256", "clickhouse-snowplow-reader-credentials",
                        "portal_reader_snowplow", d(*TELEMETRY6, "krateo_slo_daily", "krateo_maintenance_windows", *PORTAL_ROLLUPS,
                          "krateo_audit_page", "page_check",   # 0.1.129: the Audit page's view and its check table
                          "otel_traces_trace_id_ts",   # 0.1.143: ids, start and end of each trace
                          "krateo_audit_page_state", "page_check_2")),   # 0.1.145: from when the Audit page's table is complete, and the check of the new one
    "analyst": ("CLICKHOUSE_USER_ANALYST_SHA256", "clickhouse-analyst-credentials", "analyst",
                {**d("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
                     "otel_metrics_exponential_histogram", "otel_metrics_summary", "krateo_audit"),
                 "cmp.health_records": "SELECT", "showback.usage_records": "SELECT",
                 **d("krateo_slo_daily", "krateo_maintenance_windows")}),
    "mcp_reader": ("CLICKHOUSE_USER_MCP_READER_SHA256", "clickhouse-mcp-reader-credentials", "mcp_reader",
                   d(*TELEMETRY6[:-1])),   # 0.1.119: telemetry only, no krateo_audit
    "nightly_reader": ("CLICKHOUSE_USER_NIGHTLY_READER_SHA256", "clickhouse-nightly-reader-credentials",
                       "batch_reader", d("otel_logs")),
    "audit_sealer": ("CLICKHOUSE_USER_AUDIT_SEALER_SHA256", "clickhouse-audit-sealer-credentials", "default",
                     {"default.krateo_audit": "SELECT",
                      "default.krateo_audit_worm": "SELECT, INSERT, CREATE TABLE",
                      "default.krateo_audit_seal": "SELECT, INSERT, CREATE TABLE, ALTER MODIFY SETTING",
                      "default.krateo_audit_worm_mv": "CREATE VIEW",
                      "default.krateo_audit_checkpoint": "SELECT, INSERT, CREATE TABLE",
                      "default.krateo_audit_signer_state": "SELECT, INSERT, CREATE TABLE"}),
    "audit_verifier": ("CLICKHOUSE_USER_AUDIT_VERIFIER_SHA256", "clickhouse-audit-verifier-credentials",
                       "audit_readonly",
                       {**d("krateo_audit", "krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint",
                            "krateo_audit_signer_state", "krateo_audit_export"),
                        "default.krateo_audit_worm_mv": "SHOW TABLES"}),
    "audit_exporter": ("CLICKHOUSE_USER_AUDIT_EXPORTER_SHA256", "clickhouse-audit-exporter-credentials", "default",
                       {**d("krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint", "krateo_audit_export_verify"),
                        "default.krateo_audit_export": "SELECT, INSERT, CREATE TABLE"}),
    # 0.1.113: the export's independent check (reads the export table, writes only its own verify table) and a one-table reader.
    "audit_export_verifier": ("CLICKHOUSE_USER_AUDIT_EXPORT_VERIFIER_SHA256", "clickhouse-audit-export-verifier-credentials", "default",
                              {"default.krateo_audit_export": "SELECT", "default.krateo_audit_export_verify": "SELECT, INSERT, CREATE TABLE"}),
    "audit_export_reader": ("CLICKHOUSE_USER_AUDIT_EXPORT_READER_SHA256", "clickhouse-audit-export-reader-credentials", "audit_readonly",
                            d("krateo_audit_export")),
    # the compare job of krateo-audit-worm: reads the source, the copy and the seal table, writes nothing.
    "audit_comparer": ("CLICKHOUSE_USER_AUDIT_COMPARER_SHA256", "clickhouse-audit-comparer-credentials", "audit_readonly",
                       d("krateo_audit", "krateo_audit_worm", "krateo_audit_seal")),
    # backup (0.1.112): BACKUP and SELECT on showback.* and four audit tables, READ and WRITE on S3, SELECT on system.backups.
    "backup": ("CLICKHOUSE_USER_BACKUP_SHA256", "clickhouse-backup-credentials", "backup",
               {**{f"default.{t}": "BACKUP, SELECT" for t in ("krateo_audit", "krateo_audit_seal", "krateo_audit_worm", "krateo_audit_checkpoint",
                                                              "krateo_audit_export", "krateo_audit_export_verify")},
                "krateo_security.krateo_security_logs": "BACKUP, SELECT",
                "showback.*": "BACKUP, SELECT", "S3": "READ, WRITE", "system.backups": "SELECT"}),
    "otel_writer": ("CLICKHOUSE_USER_OTEL_WRITER_SHA256", "clickhouse-otel-writer-credentials", "default",
                    {**d(*OTEL_TABLES, privs="SELECT, INSERT, CREATE TABLE"),
                     "default.otel_traces_trace_id_ts_mv": "CREATE VIEW"}),
    "hyperdx": ("CLICKHOUSE_USER_HYPERDX_SHA256", "clickhouse-hyperdx-credentials", "hyperdx",
                {**d(*TELEMETRY6, "krateo_maintenance_windows", "page_check_2", "security_log_check"), "system.data_skipping_indices": "SELECT"}),   # page_check_2: the page alerts
    "slo_rollup": ("CLICKHOUSE_USER_SLO_ROLLUP_SHA256", "clickhouse-slo-rollup-credentials", "default",
                   {**d("otel_metrics_sum", "otel_metrics_histogram", "krateo_maintenance_windows"),
                    "default.krateo_slo_daily": "SELECT, INSERT, CREATE TABLE, ALTER MODIFY TTL, ALTER ADD COLUMN, ALTER MODIFY ORDER BY",
                    "default.krateo_slo_daily_mv": "CREATE VIEW, DROP VIEW"}),
    "portal_rollup": ("CLICKHOUSE_USER_PORTAL_ROLLUP_SHA256", "clickhouse-portal-rollup-credentials", "default",
                      {**d("otel_logs", "otel_metrics_gauge", "otel_metrics_histogram"),
                       **d(*PORTAL_ROLLUPS, privs="SELECT, INSERT, CREATE TABLE, ALTER DELETE, ALTER MODIFY TTL"),
                       "default.krateo_portal_rollup_state": "SELECT, INSERT, CREATE TABLE",
                       **{f"default.{t}_mv": "CREATE VIEW" for t in PORTAL_ROLLUPS}}),
    # krateo-llm-usage-writer (0.1.83): ONE grant, on a view that exposes three columns of the gateway's priced
    # lines. Nothing on otel_logs. tests/llm-usage-writer-docker.py proves the view and the refusals.
    "llm_usage_writer": ("CLICKHOUSE_USER_LLM_USAGE_WRITER_SHA256", "clickhouse-llm-usage-writer-credentials", "batch_reader",
                         {"llm_usage.gateway_cost": "SELECT"}),
    # The view's definer, and the only user that creates it (the writer chart's initContainer): CREATE VIEW in llm_usage and
    # SELECT on five columns of otel_logs. One statement.
    "llm_usage_ddl": ("CLICKHOUSE_USER_LLM_USAGE_DDL_SHA256", "clickhouse-llm-usage-ddl-credentials", "default",
                      {"llm_usage.*": "CREATE VIEW, DROP VIEW", "default.otel_logs": "SELECT(Timestamp, TimestampTime, ServiceName, ScopeName, LogAttributes, TraceId, SpanId)"}),
    # The showback service's own user (0.1.84), in place of `default`. One statement; SYSTEM RELOAD DICTIONARY is ON *.* because
    # ClickHouse refuses it on a database (INVALID_GRANT, proven in check_showback_app). check_showback_app proves what it can do.
    "showback_app": ("CLICKHOUSE_USER_SHOWBACK_APP_SHA256", "clickhouse-showback-credentials", "default",
                     {"showback.*": "CREATE DATABASE, CREATE TABLE, CREATE DICTIONARY, DROP TABLE, DROP DICTIONARY, SELECT, INSERT, OPTIMIZE,"
                                    " ALTER MODIFY TTL, ALTER ADD COLUMN, ALTER MODIFY ORDER BY, ALTER VIEW MODIFY QUERY, dictGet, SYSTEM VIEWS",
                      "*.*": "SYSTEM RELOAD DICTIONARY"}),
    "usage_collector": ("CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256", "clickhouse-usage-collector-credentials",
                        "default", {"cmp.health_records": "INSERT, CREATE TABLE"}),
    # docs/clickhouse-disk-full.md's operator: frees space in the five telemetry tables, nothing else.
    "chops": ("CLICKHOUSE_USER_CHOPS_SHA256", "clickhouse-chops-credentials", "default",
              {"system.disks": "SELECT", "system.parts": "SELECT", "system.tables": "SELECT",
               **d("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
                   privs="ALTER DELETE, ALTER MATERIALIZE TTL")}),
    # The tenant log shipper's user (otel-collector-daemonset tenantShipper): one INSERT, one table.
    "chlog-writer": ("CLICKHOUSE_USER_CHLOG_WRITER_SHA256", "chlog-writer", "default",
                     {"default.otel_logs": "INSERT"}),
    # otel-collector-gateway's user (0.1.85): INSERT on the three metric tables its pipeline writes.
    "gateway-writer": ("CLICKHOUSE_USER_GATEWAY_WRITER_SHA256", "gateway-writer", "ingest",
                       d("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram", privs="INSERT")),
    # GET /sandbox-verdict's user (0.1.85): SELECT on the three metric tables the verdict reads, a row filter on
    # the histogram one (tests/sandbox-verdict-docker.py proves the handler, the filter and the limits).
    "sandbox-reader": ("CLICKHOUSE_USER_SANDBOX_READER_SHA256", "sandbox-reader", "sandbox_reader",
                       d("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram")),
    # The billing views' DEFINER (0.1.85): SELECT on the two source tables, INSERT on the two targets
    # (tests/billing-views-docker.py proves the views, the exclusions and the limits of this grant).
    "billing-mv-definer": ("CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256", "billing-mv-definer", "default",
                           {**d("otel_metrics_gauge", "otel_metrics_sum"),
                            "showback.usage_records": "INSERT", "cmp.health_records": "INSERT"}),
    # The schema Job's and CronJob's user (0.1.99): the databases, the collector tables' CREATE and dedup window, the billing tables and views.
    # tests/billing-views-docker.py proves it creates and changes them and is refused everything else.
    "chart_ddl": ("CLICKHOUSE_USER_CHART_DDL_SHA256", "clickhouse-chart-ddl-credentials", "default",
                  {"cmp.*": "CREATE DATABASE", "showback.*": "CREATE DATABASE", "llm_usage.*": "CREATE DATABASE",
                   "default.otel_logs": "CREATE TABLE, ALTER ADD COLUMN, ALTER MODIFY SETTING, SELECT(Body, ResourceAttributes, ScopeName, Timestamp)",
                   **{f"default.{x}": "CREATE TABLE, ALTER MODIFY SETTING" for x in
                      ("otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary")},
                   "default.otel_traces": "SELECT, CREATE TABLE, ALTER MODIFY SETTING",
                   "default.otel_traces_trace_id_ts": "SELECT, INSERT, CREATE TABLE",
                   "default.otel_traces_trace_id_ts_mv": "CREATE VIEW",
                   "default.krateo_audit": "CREATE TABLE",
                   "default.krateo_audit_worm_mv": "SHOW TABLES",   # 0.1.138: the step report-collector-user-views reads its definition
                   "default.otel_metrics_gauge": "SELECT, CREATE TABLE, ALTER MODIFY SETTING",
                   "default.otel_metrics_sum": "SELECT, CREATE TABLE, ALTER MODIFY SETTING",
                   "showback.usage_records": "SELECT, INSERT, CREATE TABLE", "cmp.health_records": "SELECT, INSERT, CREATE TABLE",
                   **{v: "CREATE VIEW, ALTER VIEW MODIFY QUERY, ALTER MODIFY COMMENT" for v in
                      ("showback.mv_otel_usage_gauge", "showback.mv_otel_usage_sum", "cmp.mv_otel_health")},
                   "default.krateo_maintenance_windows": "CREATE TABLE",
                   # (0.1.140) four named columns of the seal table, which krateo-audit-worm makes
                   "default.krateo_audit_seal": SEAL_COLUMNS_RIGHT,
                   # the table for security logs (0.1.134): chart_ddl creates it and reads two columns of it, never a text; the four columns of otel_logs are for
                   # the narrow view it creates
                   "krateo_security.*": "CREATE DATABASE", "krateo_security.krateo_security_logs": "CREATE TABLE, SELECT(Source, Timestamp)",
                   "default.security_log_check": "CREATE TABLE, SELECT, INSERT",
                   "krateo_security.rv_security_log_check": "CREATE VIEW, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, ALTER MODIFY COMMENT",
                   "krateo_security.v_security_rows": "CREATE VIEW, DROP VIEW, SELECT", "krateo_security.v_otel_rows": "CREATE VIEW, DROP VIEW, SELECT",
                   "security_check": "SET DEFINER",
                   "`billing-mv-definer`": "SET DEFINER"}),
    # The audit page's table (0.1.129, docs/audit-page-table.md, tests/audit-page-table-docker.py proves it): the two DEFINERs (page_feed: the refreshable
    # views, reads the audit table, writes the page's table and its check table; page_view: the page's view reads both) and the schema applier's second
    # login, which creates and fills them. chart_ddl may create krateo_audit and never reads it.
    "page_feed": ("CLICKHOUSE_USER_PAGE_FEED_SHA256", "clickhouse-page-feed-credentials", "default",
                  {"default.krateo_audit": "SELECT", "default.krateo_audit_page_data": "SELECT, INSERT", "default.page_check": "SELECT, INSERT",
                   "default.krateo_audit_page_data_2": "SELECT, INSERT", "default.page_check_2": "SELECT, INSERT"}),   # 0.1.145: the table with more columns
    "page_view": ("CLICKHOUSE_USER_PAGE_VIEW_SHA256", "clickhouse-page-view-credentials", "default",
                  {"default.krateo_audit": "SELECT", "default.krateo_audit_page_data": "SELECT", "default.page_check": "SELECT",
                   "default.krateo_audit_page_data_2": "SELECT", "default.page_check_2": "SELECT",
                   "default.krateo_audit_page": "SHOW TABLES"}),   # 0.1.145: the state reads the view's definition
    "page_ddl": ("CLICKHOUSE_USER_PAGE_DDL_SHA256", "clickhouse-page-ddl-credentials", "default",
                 {"default.krateo_audit": "SELECT", "default.krateo_audit_page_data_2": "SELECT, INSERT, CREATE TABLE",
                  "default.page_check_2": "SELECT, INSERT, CREATE TABLE",
                  "default.krateo_audit_page_data": "SELECT, INSERT", "default.page_check": "SELECT", "default.rv_page": "DROP VIEW", "default.rv_check": "DROP VIEW",   # the older set: kept going, never made
                  "default.krateo_audit_page": "CREATE VIEW, DROP VIEW, ALTER VIEW MODIFY QUERY, ALTER MODIFY COMMENT",
                  "default.krateo_audit_page_state": "CREATE VIEW, DROP VIEW",
                  **{f"default.{v}": "CREATE VIEW, DROP VIEW, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, ALTER MODIFY COMMENT" for v in ("rv_page_2", "rv_check_2")},
                  "page_feed": "SET DEFINER", "page_view": "SET DEFINER"}),
    # The table for security logs (0.1.134, docs/security-log-table.md, tests/security-log-table-docker.py proves it): the collector's login writes and
    # cannot read, the reader reads and cannot write, the DEFINER of the check view reads two columns.
    "security_writer": ("CLICKHOUSE_USER_SECURITY_WRITER_SHA256", "clickhouse-security-writer-credentials", "default",
                        {"krateo_security.krateo_security_logs": "INSERT"}),
    "security_reader": ("CLICKHOUSE_USER_SECURITY_READER_SHA256", "clickhouse-security-reader-credentials", "audit_readonly",
                        {"krateo_security.krateo_security_logs": "SELECT"}),
    "security_check": ("CLICKHOUSE_USER_SECURITY_CHECK_SHA256", "clickhouse-security-check-credentials", "default",
                       {"krateo_security.krateo_security_logs": "SELECT(Source, Timestamp)", "default.otel_logs": "SELECT(Body, ResourceAttributes, ScopeName, Timestamp)",
                        "default.security_log_check": "SELECT, INSERT", "krateo_security.v_security_rows": "SELECT", "krateo_security.v_otel_rows": "SELECT"}),
    # The maintenance-window sync CronJob's user (0.1.109): SELECT and INSERT on the one table chart_ddl creates for it.
    "maintenance_sync": ("CLICKHOUSE_USER_MAINTENANCE_SYNC_SHA256", "clickhouse-maintenance-sync-credentials", "default",
                         {"default.krateo_maintenance_windows": "SELECT, INSERT"}),
}
# The platform's schema Job creates `cmp` (templates/clickhouse-schema.yaml); usage_collector never can. The billing views follow it (0.1.85);
# tests/billing-views-docker.py holds their DDL. 0.1.83 adds the llm_usage database; the view in it is created by krateo-llm-usage-writer's initContainer.
CMP_STEP = "CREATE DATABASE IF NOT EXISTS cmp ENGINE = Atomic"
LLM_USAGE_STEP = "CREATE DATABASE IF NOT EXISTS llm_usage ENGINE = Atomic"
# cmp-usage-collector's own DDL (internal/health/clickhouse.go TableDDL), for cmp.health_records.
HEALTH_DDL = ("CREATE TABLE IF NOT EXISTS cmp.health_records ( record_id String, org LowCardinality(String),"
              " tenant LowCardinality(String), blueprint LowCardinality(String), component LowCardinality(String),"
              " status Enum8('OK' = 1, 'Warning' = 2, 'Critical' = 3, 'Unknown' = 4), reason String,"
              " checked_at DateTime64(3, 'UTC') DEFAULT now64(3)) ENGINE = ReplacingMergeTree(checked_at)"
              " PARTITION BY toYYYYMM(checked_at) ORDER BY (org, tenant, blueprint, component, record_id)")
# showback's own DDL (krateo-platformops/showback ddl/001_usage_records.sql at dd56c3b, {{database}} =
# showback). The showback component creates `showback` and this table; the platform does not.
SHOWBACK_DDL = ("CREATE TABLE IF NOT EXISTS showback.usage_records ( record_id String, org LowCardinality(String),"
                " tenant LowCardinality(String), blueprint LowCardinality(String), resource_id String,"
                " metric LowCardinality(String), quantity Float64, unit LowCardinality(String),"
                " window_start DateTime64(3, 'UTC'), window_end DateTime64(3, 'UTC'),"
                " tags Map(LowCardinality(String), String), source LowCardinality(String) DEFAULT 'adapter',"
                " ingested_at DateTime64(3, 'UTC') DEFAULT now64(3)) ENGINE = ReplacingMergeTree(ingested_at)"
                " PARTITION BY toYYYYMM(window_start)"
                " ORDER BY (org, tenant, blueprint, metric, resource_id, window_start, record_id)")
SHOWBACK_GRANT = ("GRANT CREATE DATABASE, CREATE TABLE, CREATE DICTIONARY, DROP TABLE, DROP DICTIONARY, SELECT, INSERT, OPTIMIZE,"
                  " ALTER MODIFY TTL, ALTER ADD COLUMN, ALTER MODIFY ORDER BY, ALTER VIEW MODIFY QUERY, dictGet, SYSTEM VIEWS ON showback.*, SYSTEM RELOAD DICTIONARY ON *.*")
# `default`'s future hash: a Secret and an env variable, no users.default entry yet.
DEFAULT_PW = ("CLICKHOUSE_USER_DEFAULT_SHA256", "clickhouse-default-password")
# app and otelcollector (0.1.112) are upstream's users. Their `password` is a reference to the plain password in the Secret's key
# `password` (not a hash): user -> (variable, Secret). Every other user's variable carries the hash.
PLAIN = {"app": ("CLICKHOUSE_USER_APP_PASSWORD", "clickhouse-app-credentials"),
         "otelcollector": ("CLICKHOUSE_USER_OTELCOLLECTOR_PASSWORD", "otel-clickhouse-credentials")}


def all_passwords():
    """One generated password per user the server holds with a password of its own (a new dict each call)."""
    return {u: dash_pw() for u in [*USERS, *PLAIN, "default"]}


def env_file_lines(pws):
    """What the server's pod environment holds: a hash per USERS entry and for `default` (closed and open), the plain password of
    app and otelcollector."""
    out = [f"{var}={hashlib.sha256(pws[u].encode()).hexdigest()}" for u, (var, *_r) in USERS.items()]
    out += [f"{var}={pws[u]}" for u, (var, _s) in PLAIN.items()]
    out += [f"{DEFAULT_PW[0]}={hashlib.sha256(pws['default'].encode()).hexdigest()}", f"{DEFAULT_OPEN_VAR}={hashlib.sha256(b'').hexdigest()}"]
    return out
# Single system tables a user may read, per user; never system.* wholesale.
# The one wildcard grant a chart user may hold: CREATE VIEW in the database that exists for it alone.
WILDCARD_ALLOWED = {"llm_usage_ddl": {"llm_usage.*"}, "showback_app": {"showback.*", "*.*"}, "backup": {"showback.*"},
                    "chart_ddl": {"cmp.*", "showback.*", "llm_usage.*", "krateo_security.*"}}
SYSTEM_GRANTS_ALLOWED = {"hyperdx": {"system.data_skipping_indices"}, "backup": {"system.backups"},
                         "chops": {"system.disks", "system.parts", "system.tables"}}

GiB = 1024 ** 3


def caps(met, threads=None, conc=None, mem=None, ro=2, cancel=True):
    p = {"readonly": ro}
    if cancel:
        p["cancel_http_readonly_queries_on_client_close"] = 1
    p["max_execution_time"] = met
    c = {"max_execution_time": {"max": met}}
    if threads:
        p["max_threads"] = threads
        c["max_threads"] = {"max": threads}
    if conc:
        p["max_concurrent_queries_for_user"] = conc
        c["max_concurrent_queries_for_user"] = {"const": True}
    if mem:
        p["max_memory_usage"] = mem
        c["max_memory_usage"] = {"max": mem}
    p["constraints"] = c
    return p


PROFILES = {
    "portal_reader": caps(8, 2, 16),
    # 0.1.120: the portal's login holds an answer back until the query has finished (a stopped query is a clean 408, not a broken 200)
    # 0.1.139: a failed or timed-out query is an error, never rows in the answer's format or a shortened result (the server's defaults, written out)
    "portal_reader_snowplow": {**caps(9, 4, 16), "http_wait_end_of_query": 1, "http_response_buffer_size": 4 * 1024 ** 2,
                               "http_write_exception_in_output_format": 0, "timeout_overflow_mode": "throw"},
    "analyst": caps(30, 4, 4, 4 * GiB),
    "mcp_reader": caps(30, 2, 4, 2 * GiB, ro=0, cancel=False),
    "batch_reader": caps(60, 2, 2),
    "hyperdx": caps(60),
    "audit_readonly": {"readonly": 2},
    "exec_reader": caps(30, 4, 8, 4 * GiB, ro=0, cancel=False),
    # backup (0.1.112, 8 at a time from 0.1.113): 6 h, so a long BACKUP is not killed at an interactive profile's seconds; 2 GiB, 4 threads.
    # While a set runs, the job polls system.backups and counts rows, and an hourly and a nightly set can overlap.
    "backup": caps(21600, 4, 8, 2 * GiB, ro=0, cancel=False),
    # gateway-writer's profile (0.1.85): `default` plus one setting. otel_writer stays on `default`: it also feeds
    # the audit and trace views, whose failure must fail the insert.
    "ingest": {"profile": "default", "materialized_views_ignore_errors": 1},
    "sandbox_reader": {
        "readonly": 2, "cancel_http_readonly_queries_on_client_close": 1, "max_execution_time": 10, "max_threads": 2,
        "max_rows_to_read": 20000000, "max_bytes_to_read": 2 * GiB, "max_memory_usage": 512 * 1024 ** 2,
        "max_concurrent_queries_for_user": 8,
        "constraints": {"max_execution_time": {"max": 10}, "max_threads": {"max": 2},
                        "max_rows_to_read": {"max": 20000000}, "max_bytes_to_read": {"max": 2 * GiB},
                        "max_memory_usage": {"max": 512 * 1024 ** 2},
                        "max_concurrent_queries_for_user": {"const": True}}},
}

# A componentValues-shaped overlay: an extra user an installer adds, which must deep-merge with
# the chart's users and leave them alone. No credential in it.
OVERLAY = {"clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"extraUsersConfig": {"users": {
    "extra_user": {"profile": "default", "grants": [{"query": "GRANT SELECT ON system.disks"}]}}}}}}}}}

failures = []
# What this run saw, per user: the rendered `grants` list and SHOW GRANTS' lines, as returned.
seen = {"rendered": {}, "show_grants": {}}


def q(user):
    """A user name as SHOW GRANTS prints it: backticked when it is not a plain identifier."""
    return user if re.fullmatch(r"\w+", user) else f"`{user}`"


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        failures.append(msg)
    return ok


def render(root, *extra, expect_fail=False):
    cmd = ["helm", "template", "krateo-observability", str(root / CHART), "-n", "krateo-system", *extra]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if expect_fail:
        return r
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit("helm template failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def check_render(root, docs):
    chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    users, profiles = euc["users"], euc.get("profiles", {})
    env = {e["name"]: e for e in spec["containerTemplate"].get("env", [])}
    secrets_ = {x["metadata"]["name"]: x for x in docs if x["kind"] == "Secret"}
    # The portal's login: snowplow reads an endpointRef Secret with exactly these keys, and refuses more
    # than one kind of credential in it.
    ep, own = secrets_.get("clickhouse-portal-endpoint", {}).get("data", {}), secrets_["clickhouse-snowplow-reader-credentials"]["data"]
    check(set(ep) == {"server-url", "username", "password"}, "clickhouse-portal-endpoint has server-url, username, password and nothing else")
    check((ep.get("username"), ep.get("password")) == (own["username"], own["password"]), "clickhouse-portal-endpoint carries snowplow_reader's own login")
    check(base64.b64decode(ep.get("server-url", "")).decode() == "http://krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc:8123",
          "clickhouse-portal-endpoint points at the ClickHouse headless Service")
    # The sandbox verdict's login for KOG's *Configuration: the same three keys, sandbox-reader's own login.
    sep, sown = secrets_.get("clickhouse-sandbox-endpoint", {}).get("data", {}), secrets_["sandbox-reader"]["data"]
    check(set(sep) == {"server-url", "username", "password"}, "clickhouse-sandbox-endpoint has server-url, username, password and nothing else")
    check((sep.get("username"), sep.get("password")) == (sown["username"], sown["password"]), "clickhouse-sandbox-endpoint carries sandbox-reader's own login")
    check(base64.b64decode(sep.get("server-url", "")).decode() == base64.b64decode(ep.get("server-url", "")).decode(),
          "clickhouse-sandbox-endpoint points at the same ClickHouse headless Service as the portal's")
    # The row filter: the one `databases` entry in the chart's users, on this user and this table.
    check(users.get("sandbox-reader", {}).get("databases") == {"default": {"otel_metrics_histogram": {"filter": "startsWith(MetricName, 'krateo.usage.')"}}},
          "sandbox-reader: a row filter on default.otel_metrics_histogram for MetricName starting krateo.usage.")
    check([u for u, v in users.items() if "databases" in v] == ["sandbox-reader"], "no other user carries a `databases` row filter")
    chc_text = json.dumps(chc)

    for prof, want in PROFILES.items():
        check(profiles.get(prof) == want, f"profile {prof} carries its limits and constraints")

    seen["rendered"] = {user: u.get("grants") for user, u in sorted(users.items())}
    for user, (var, sec, prof, objects) in USERS.items():
        u = users.get(user) or {}
        check(u.get("password_sha256_hex") == {"@from_env": var}, f"{user}: password_sha256_hex from env {var}")
        check(not ({"password", "no_password", "password_double_sha1_hex"} & set(u)), f"{user}: no plaintext or empty password key")
        check(u.get("profile") == prof and (prof == "default" or prof in profiles), f"{user}: profile {prof}")
        g = u.get("grants") or []
        one = len(g) == 1 and set(g[0]) == {"query"} and g[0]["query"].count("GRANT") == 1
        check(one, f"{user}: exactly one grants item, one GRANT statement")
        stmt = g[0]["query"] if g else ""
        got = parse_grant(stmt) or {}
        check({o: privset(", ".join(p)) for o, p in got.items()} == {o: privset(p) for o, p in objects.items()},
              f"{user}: grants exactly {sorted(objects)}")
        bad = [o for o in got if (o.endswith(".*") and o not in WILDCARD_ALLOWED.get(user, set())) or o == "*"
               or (o.startswith("system.") and o not in SYSTEM_GRANTS_ALLOWED.get(user, set()))]
        check(not bad, f"{user}: nothing on *.*, default.* or system.* wholesale ({bad or 'none'})")
        check("GRANT OPTION" not in stmt.upper(), f"{user}: no WITH GRANT OPTION")
        audit_bad = [(o, p) for o, ps in got.items() if o.startswith("default.krateo_audit")
                     for p in ps if re.match(r"(ALTER|DROP|TRUNCATE|ALL)", p)
                     and not (user == "audit_sealer" and o == "default.krateo_audit_seal" and p == "ALTER MODIFY SETTING")
                     and not (user == "chart_ddl" and o == "default.krateo_audit_seal" and p == SEAL_COLUMNS_RIGHT)
                     # the one exception besides: page_ddl keeps the page's VIEW (krateo_audit_page, named exactly) in step with the chart: no table of the audit
                     # log (krateo_audit, krateo_audit_worm, krateo_audit_seal, ...) and not krateo_audit_page_data or krateo_audit_page_data_2
                     and not (user == "page_ddl" and o == "default.krateo_audit_page"
                              and p in ("DROP VIEW", "ALTER VIEW MODIFY QUERY", "ALTER MODIFY COMMENT"))
                     and not (user == "page_ddl" and o == "default.krateo_audit_page_state" and p == "DROP VIEW")]
        check(not audit_bad, f"{user}: no ALTER/DROP/TRUNCATE on an audit table (but for the sealer's ALTER MODIFY SETTING and chart_ddl's four columns on the seal table, and page_ddl's DROP VIEW, ALTER VIEW MODIFY QUERY, ALTER MODIFY COMMENT on the view krateo_audit_page, and its DROP VIEW on krateo_audit_page_state)")
        if user != "audit_sealer":
            check("INSERT" not in got.get("default.krateo_audit_seal", set())
                  and "INSERT" not in got.get("default.krateo_audit_worm", set()),
                  f"{user}: no INSERT on krateo_audit_seal / krateo_audit_worm")
            check(all("INSERT" not in got.get(f"default.{t}", set()) for t in ("krateo_audit_checkpoint", "krateo_audit_signer_state")),
                  f"{user}: no INSERT on krateo_audit_checkpoint / krateo_audit_signer_state")
        if user != "audit_exporter":
            check("INSERT" not in got.get("default.krateo_audit_export", set()), f"{user}: no INSERT on krateo_audit_export")

    env_list = spec["containerTemplate"].get("env", [])
    for user, (var, sec, *_rest) in list(USERS.items()) + [("default", DEFAULT_PW)]:
        e = env.get(var, {})
        ref = (e.get("valueFrom") or {}).get("secretKeyRef") or {}
        check(ref == {"name": sec, "key": "password_sha256_hex"}, f"env {var} -> {sec}/password_sha256_hex")
        readers = [x["name"] for x in env_list
                   if ((x.get("valueFrom") or {}).get("secretKeyRef") or {}).get("name") == sec]
        check(readers == [var], f"Secret {sec} is read by {var} alone ({readers})")
        s = secrets_.get(sec)
        if not check(s is not None, f"Secret {sec} rendered"):
            continue
        data = s.get("data") or {}
        check(set(data) == {"username", "password", "password_sha256_hex"} and "stringData" not in s,
              f"Secret {sec}: keys username, password, password_sha256_hex (data, not stringData)")
        pw = base64.b64decode(data.get("password", "")).decode()
        check(base64.b64decode(data.get("username", "")).decode() == user, f"Secret {sec}: username {user}")
        check(len(pw) == 32 and all(c in string.ascii_letters + string.digits for c in pw),
              f"Secret {sec}: a generated 32-character password")
        check(base64.b64decode(data.get("password_sha256_hex", "")).decode() == hashlib.sha256(pw.encode()).hexdigest(),
              f"Secret {sec}: password_sha256_hex is sha256(password)")
        check(pw not in chc_text and hashlib.sha256(pw.encode()).hexdigest() not in chc_text,
              f"Secret {sec}: neither password nor hash appears in the ClickHouseCluster CR")

    # 0.1.138: the collectors' user has otel_writer's rights, per table (ClickHouse is asked in check_published_refused)
    check(users["otelcollector"].get("grants") == users["otel_writer"]["grants"] and users["otelcollector"].get("profile") == users["otel_writer"]["profile"] == "default",
          "otelcollector: the one grants item and the profile are exactly otel_writer's")
    objects = set(parse_grant(users["otelcollector"]["grants"][0]["query"]))
    check(objects == {f"default.{t}" for t in OTEL_TABLES} | {"default.otel_traces_trace_id_ts_mv"},
          f"otelcollector: rights on the collectors' tables and the trace-id view only, no wildcard ({sorted(objects)})")
    # Nothing about default, app or the clients changes.
    check("startup_scripts" not in spec["settings"].get("extraConfig", {}),
          "extraConfig has no startup_scripts (ClickHouse runs them in one try/catch: one failure skipped the rest); the schema Job applies the DDL")
    cm = next(x for x in docs if x["kind"] == "ConfigMap" and x["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
    cmk = sorted(k for k in cm["data"] if k.endswith(".sql") and not k.endswith(".guard.sql") and not k.endswith(".each.sql"))
    reports = [k for k in cmk if k[:-len(".sql")] + ".report" in cm["data"]]   # a report step lists what to look at and changes nothing
    check(all(cm["data"][k].startswith("SELECT ") for k in reports), f"a report step of the schema is a SELECT ({reports})")
    cmk = [k for k in cmk if k not in reports]
    qs = [cm["data"][k] for k in cmk]
    check(qs[0].strip() == CMP_STEP and qs[-1].strip() == LLM_USAGE_STEP,
          "the schema ConfigMap: CREATE DATABASE IF NOT EXISTS cmp ENGINE = Atomic first and llm_usage last")
    faults = schema_faults(cm["data"])
    check(faults == [], f"every schema statement is a CREATE ... IF NOT EXISTS, the dedup window ALTER, ADD COLUMN IF NOT EXISTS TimestampTime, a view's MODIFY QUERY / COMMENT / REFRESH, or (0.1.129) the audit page's day INSERT and its one view's CREATE OR REPLACE or (0.1.132) the one line about the expiry of cmp.health_records (nothing drops) ({faults})")
    for what, change, key in schema_controls(cm["data"]):
        got = schema_faults({**cm["data"], **change})
        check(got == [key], f"(control) refused, and by name: {what} ({got})")
    ids = {k[:-len(".sql")]: cm["data"].get(k[:-len(".sql")] + ".lock") for k in cmk + reports}
    reads = {k for k in ids if k + ".report" in cm["data"] or k + ".warn" in cm["data"]}
    check(len(ids) > 20 and all(ids[k] is None if k in reads else ids[k] in ("krateo-schema-change", "krateo-audit-page-fill") for k in ids),
          f"every step that changes something carries a query id, so two runs do not change the schema at the same time on one server; a step that only reads has none ({sorted(k for k in ids if (ids[k] is None) != (k in reads))})")
    asks = {re.sub(r"^\d+-", "", k): v for k, v in cm["data"].items() if k.endswith(".right")}
    names = lambda t: sorted(re.findall(r"\w+", t.split("(", 1)[1].split(")", 1)[0])) if "(" in t else []
    ask = asks.get("columns-krateo_audit_seal.right", "")
    check(list(asks) == ["columns-krateo_audit_seal.right"] and ask.startswith("CHECK GRANT ALTER ADD COLUMN(") and ask.endswith(" ON default.krateo_audit_seal")
          and names(ask) == names(SEAL_COLUMNS_RIGHT) == sorted(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+)", SEAL_COLUMNS_STEP)),
          f"the seal table's step asks for exactly the right that chart_ddl has, on the columns it adds ({asks})")
    check(all("CREATE DATABASE" not in (u.get("grants") or [{}])[0].get("query", "").upper()
              for n_, u in users.items() if u.get("grants") and n_ not in ("showback_app", "chart_ddl")),
          "no user but showback_app and chart_ddl is granted CREATE DATABASE")
    check(((users.get("showback_app") or {}).get("grants") or [{}])[0].get("query") == SHOWBACK_GRANT,
          "showback_app: the one grants item is exactly the statement the showback team proved minimal")
    # exec_reader has no password, so its network limit is its only door: pinned whole.
    check(users.get("exec_reader") == {"no_password": True, "networks": {"ip": ["127.0.0.1", "::1"]}, "profile": "exec_reader",
                                       "grants": [{"query": "GRANT SELECT ON default.*, SELECT ON system.*, SHOW ACCESS ON *.*"}]},
          "exec_reader: no password, localhost only, SELECT and SHOW ACCESS")
    check([u for u, v in users.items() if "no_password" in v] == ["exec_reader"], "no other user is passwordless in the chart")
    # billing-mv-definer is only ever a SQL SECURITY DEFINER, never a login: localhost only, two ip items.
    check(users.get("billing-mv-definer", {}).get("networks") == {"ip": ["::1", "127.0.0.1"]},
          "billing-mv-definer: networks are ::1 and 127.0.0.1 (two ip items), nothing else")
    for definer in ("page_feed", "page_view", "security_check"):
        check(users.get(definer, {}).get("networks") == {"ip": ["::1", "127.0.0.1"]},
              f"{definer}: networks are ::1 and 127.0.0.1 (two ip items), nothing else (it is only ever a DEFINER)")
    check(sorted(u for u, v in users.items() if "networks" in v) == ["billing-mv-definer", "default", "exec_reader", "page_feed", "page_view", "security_check"],
          "only default, exec_reader, billing-mv-definer, page_feed, page_view and security_check carry a `networks` limit")
    check(sorted(u for u, v in users.items() if v.get("profile") == "ingest") == ["gateway-writer"],
          "only gateway-writer runs under the ingest profile; otel_writer stays on default (audit and trace views stay strict)")
    check("default" in users and "no_password" not in users["default"], "users.default is the chart's switch, never no_password")
    check("defaultUserPassword" not in spec["settings"], "no settings.defaultUserPassword")
    for user, (var, sec) in PLAIN.items():
        check(users.get(user, {}).get("password") == {"@from_env": var} and "password_sha256_hex" not in users.get(user, {}),
              f"{user}: password is {{\"@from_env\": {var}}}, nothing else sets it")
        ref = (env.get(var, {}).get("valueFrom") or {}).get("secretKeyRef") or {}
        check(ref == {"name": sec, "key": "password"}, f"env {var} -> {sec}/password")
        d = (secrets_.get(sec) or {}).get("data") or {}
        pw = base64.b64decode(d.get("password", "")).decode()
        check(set(d) == {"username", "password", "password_sha256_hex"} and len(pw) == 32 and base64.b64decode(d.get("username", "")).decode() == user,
              f"Secret {sec}: keys username, password, password_sha256_hex; username {user}; a generated 32-character password")
        check(pw not in chc_text and hashlib.sha256(pw.encode()).hexdigest() not in chc_text, f"Secret {sec}: the password is not in the ClickHouseCluster CR")
    conn = secrets_.get("hyperdx-clickhouse-connections") or {}
    cj = json.loads(base64.b64decode((conn.get("data") or {}).get("connections.json", "e30=")).decode() or "{}")
    app_pw = base64.b64decode((secrets_.get("clickhouse-app-credentials") or {}).get("data", {}).get("password", "")).decode()
    check(isinstance(cj, list) and len(cj) == 1 and cj[0].get("username") == "app" and cj[0].get("password") == app_pw and app_pw
          and cj[0].get("host") == "http://krateo-clickstack-clickhouse-clickhouse-headless:8123",
          "Secret hyperdx-clickhouse-connections: HyperDX's one default connection, as app, with the app Secret's password")
    return chc, euc


DEFAULT_OPEN_VAR = "CLICKHOUSE_USER_DEFAULT_SHA256_OPEN"


SCHEMA_STATEMENT = re.compile(r"(CREATE DATABASE|CREATE TABLE|CREATE MATERIALIZED VIEW) IF NOT EXISTS |ALTER TABLE default\.otel_\w+ MODIFY SETTING non_replicated_deduplication_window = |ALTER TABLE default\.otel_logs ADD COLUMN IF NOT EXISTS TimestampTime |ALTER TABLE [\w.]+ MODIFY (QUERY|COMMENT|REFRESH)|INSERT INTO default\.krateo_audit_page_data(_2)? SETTINGS max_memory_usage = \d+, max_bytes_before_external_sort = \d+, max_bytes_ratio_before_external_sort = 0, min_free_disk_space_for_temporary_data = \d+ SELECT |CREATE OR REPLACE VIEW default\.krateo_audit_page(_state)? ")
# The step for the seal table's four columns (0.1.140), whole: another column or another change in it is refused.
SEAL_COLUMNS_STEP = """ALTER TABLE default.krateo_audit_seal
    ADD COLUMN IF NOT EXISTS seal_form UInt8 DEFAULT 1,
    ADD COLUMN IF NOT EXISTS newest_ns Int64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS period_days UInt32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS earlier Array(Tuple(UInt64, Int64)) DEFAULT []"""
# The two steps that only warn, whole: anything else in them, or any other step of that kind, is refused.
EXPIRY = "toDateTime(checked_at) + toIntervalDay(400)"
FOUND = "extract(engine_full, ' TTL (.+?)(?: SETTINGS |$)')"
EXPIRY_LINE = (f"SELECT concat('table cmp.health_records: expiry found: ', if({FOUND} = '', 'none', {FOUND}), ', expected: {EXPIRY} (global.otelRetention.healthDays). "
               "Nothing was changed. To set it by hand, as a user that may alter the table (rows older than 400 days are then deleted): "
               f"ALTER TABLE cmp.health_records MODIFY TTL {EXPIRY}') FROM system.tables WHERE database = 'cmp' AND name = 'health_records'")

LIMIT = "toUInt32OrZero(extract(t, '^toDateTime[(]Timestamp[)] [+] toIntervalDay[(]([0-9]+)[)]$'))"
AUDIT_LINE = ("SELECT concat('table default.krateo_audit: expiry ', multiIf(t = '', 'missing', d = 0, 'not as expected', d < 732, 'too short', 'too long'), ': found: ', if(t = '', 'none', t), "
              "', expected: 732 days (global.otelRetention.auditDays). Nothing was changed. ', multiIf(t = '', 'No record is deleted by age.', d = 0, 'It may delete records too early: see "
              "docs/audit-retention.md', d < 732, 'Records are deleted too early. To raise it by hand, see docs/audit-retention.md', 'Do not lower it by hand: that deletes records.')) "
              f"FROM (SELECT {FOUND} AS t, {LIMIT} AS d FROM system.tables WHERE database = 'default' AND name = 'krateo_audit') FORMAT TSVRaw")
WARN_LINES = {"expiry-cmp.health_records": EXPIRY_LINE, "expiry-krateo_audit": AUDIT_LINE}


def schema_faults(data):
    """The statements of the schema ConfigMap that are not on the list: what the Job may run, so that nothing is deleted or changed unnoticed."""
    bad = []
    for k in sorted(data):
        if not k.endswith(".sql") or k.endswith((".guard.sql", ".each.sql")):
            continue
        step, text = k[:-len(".sql")], data[k].strip()
        if step + ".report" in data:
            ok = text.startswith("SELECT ")
        elif step + ".warn" in data:
            ok = WARN_LINES.get(re.sub(r"^\d+-", "", step)) == text
        else:
            ok = SCHEMA_STATEMENT.match(text) is not None or text == SEAL_COLUMNS_STEP
        if not ok:
            bad.append(k)
    return bad


def schema_controls(data):
    """(what, the change to the ConfigMap, the key that must be refused)"""
    warn = next((k[:-len(".warn")] for k in sorted(data) if k.endswith("-expiry-cmp.health_records.warn")), "none")
    audit = next((k[:-len(".warn")] for k in sorted(data) if k.endswith("-expiry-krateo_audit.warn")), "none")
    ttl = f"ALTER TABLE cmp.health_records MODIFY TTL {EXPIRY}"
    new = "999-control.sql"
    return [
        ("a step that changes an expiry", {new: ttl}, new),
        ("a step that changes the expiry of a collector table", {new: "ALTER TABLE default.otel_logs MODIFY TTL toDateTime(Timestamp) + toIntervalDay(1)"}, new),
        ("a step that deletes rows by ALTER", {new: "ALTER TABLE cmp.health_records DELETE WHERE 1"}, new),
        ("a step that deletes rows by DELETE", {new: "DELETE FROM cmp.health_records WHERE 1"}, new),
        ("the warning step with the ALTER as its statement", {warn + ".sql": ttl}, warn + ".sql"),
        ("the warning step with a second statement behind its own", {warn + ".sql": EXPIRY_LINE + "; " + ttl}, warn + ".sql"),
        ("the line about krateo_audit with an ALTER as its statement", {audit + ".sql": "ALTER TABLE default.krateo_audit MODIFY TTL toDateTime(Timestamp) + toIntervalDay(732)"}, audit + ".sql"),
        ("the seal table's step with a fifth column", {new: SEAL_COLUMNS_STEP + ", ADD COLUMN IF NOT EXISTS note String"}, new),
        ("a step that drops a column of the seal table", {new: "ALTER TABLE default.krateo_audit_seal DROP COLUMN seal_form"}, new),
        ("another step that is marked as a warning", {new: EXPIRY_LINE, "999-control.warn": "true"}, new),
        ("the line as a step that is not marked as a warning", {new: EXPIRY_LINE}, new),
    ]


def check_default_user(root, open_docs, closed_docs):
    """`default` in both positions, and that a flip changes the users config and nothing else."""
    def chc_of(docs):
        return next(x for x in docs if x["kind"] == "ClickHouseCluster")
    o, c = chc_of(open_docs), chc_of(closed_docs)
    ou, cu = o["spec"]["settings"]["extraUsersConfig"]["users"]["default"], c["spec"]["settings"]["extraUsersConfig"]["users"]["default"]
    for pos, u, var, ips, grant in (
            ("OPEN", ou, DEFAULT_OPEN_VAR, ["::/0", "::/0"], "GRANT ALL ON *.* WITH GRANT OPTION"),
            ("CLOSED", cu, DEFAULT_PW[0], ["::1", "127.0.0.1"], "GRANT ALL ON *.*")):
        check(u == {"@replace": "replace", "password_sha256_hex": {"@from_env": var}, "networks": {"ip": ips},
                    "profile": "default", "quota": "default", "grants": [{"query": grant}]},
              f"default {pos}: @replace, hash from {var}, networks {ips}, ONE grants item '{grant}'")
        check(not ({"password", "no_password", "password_double_sha1_hex"} & set(u)), f"default {pos}: no plaintext or empty password key")
    # Both variables are on the pod in both positions; OPEN's is the hash of the empty string,
    # CLOSED's reads the Secret. Neither hash is written in values.yaml.
    for pos, docs in (("OPEN", open_docs), ("CLOSED", closed_docs)):
        env = {e["name"]: e for e in chc_of(docs)["spec"]["containerTemplate"]["env"]}
        check(env.get(DEFAULT_OPEN_VAR) == {"name": DEFAULT_OPEN_VAR, "value": hashlib.sha256(b"").hexdigest()},
              f"{pos}: {DEFAULT_OPEN_VAR} is sha256 of the empty string, computed by the template")
        check(env.get(DEFAULT_PW[0], {}).get("valueFrom", {}).get("secretKeyRef") == {"name": DEFAULT_PW[1], "key": "password_sha256_hex"},
              f"{pos}: {DEFAULT_PW[0]} reads {DEFAULT_PW[1]}/password_sha256_hex")
    check(not re.search(r"\b[0-9a-f]{64}\b", (root / CHART / "values.yaml").read_text()), "values.yaml holds no 64-hex hash literal")
    # THE FLIP TOUCHES ONLY THE USERS CONFIG. Strip users.default from both specs: nothing else may
    # differ (podTemplate, containerTemplate and its env, volumes, every other user and setting).
    so, sc = json.loads(json.dumps(o["spec"])), json.loads(json.dumps(c["spec"]))
    del so["settings"]["extraUsersConfig"]["users"]["default"], sc["settings"]["extraUsersConfig"]["users"]["default"]
    check(so == sc, "flipping the switch changes nothing in the ClickHouseCluster spec outside users.default")
    check(o["spec"]["containerTemplate"] == c["spec"]["containerTemplate"] and o["spec"].get("podTemplate") == c["spec"].get("podTemplate"),
          "containerTemplate (env included) and podTemplate are identical in both positions")
    nonsecret = lambda docs: [x for x in docs if x["kind"] != "Secret"]
    strip = lambda docs: [x if x["kind"] != "ClickHouseCluster" else
                          {**x, "spec": so if docs is open_docs else sc} for x in nonsecret(docs)]
    check(strip(open_docs) == strip(closed_docs), "every non-Secret object of the chart (ClickHouseCluster aside) is identical in both positions")
    # The Secret exists in both positions, with the three keys: closing needs it already there.
    for pos, docs in (("OPEN", open_docs), ("CLOSED", closed_docs)):
        sec = next((x for x in docs if x["kind"] == "Secret" and x["metadata"]["name"] == DEFAULT_PW[1]), None)
        check(bool(sec) and set(sec["data"]) == {"username", "password", "password_sha256_hex"}
              and base64.b64decode(sec["data"]["username"]).decode() == "default",
              f"{pos}: Secret {DEFAULT_PW[1]} rendered with username=default, password, password_sha256_hex")
    # Generated once and kept: the same lookup-and-reuse every chart user's Secret has.
    tpl_text = (root / CHART / "templates/clickhouse-user-credentials.yaml").read_text()
    check('(dict "user" "default"         "secret" "clickhouse-default-password"' in tpl_text
          and 'lookup "v1" "Secret" $.Release.Namespace $r.secret' in tpl_text
          and 'index $existing.data "password" | b64dec' in tpl_text,
          "default's Secret goes through the same lookup-and-keep as chops (no cluster here to run it)")


def env_entry(var, sec, key="password_sha256_hex"):
    return {"name": var, "valueFrom": {"secretKeyRef": {"name": sec, "key": key}}}


def render_env(root, env):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump({"clickstack": {"clickhouse": {"cluster": {"spec": {"containerTemplate": {"env": env}}}}}}, f)
    try:
        return render(root, "-f", f.name, expect_fail=True)
    finally:
        os.unlink(f.name)


def check_guard(root):
    r = render_env(root, [env_entry("CLICKHOUSE_USER_SSE_PROXY_SHA256", "clickhouse-sse-proxy-credentials")])
    check(r.returncode != 0 and "must contain CLICKHOUSE_USER_SNOWPLOW_READER_SHA256" in r.stderr,
          "a containerTemplate.env override that drops entries fails the render")
    full = [env_entry(var, sec) for var, sec, *_r in list(USERS.values()) + [DEFAULT_PW]] \
        + [env_entry(var, sec, "password") for var, sec in PLAIN.values()] + [
        {"name": DEFAULT_OPEN_VAR, "value": hashlib.sha256(b"").hexdigest()}]
    r = render_env(root, full[:-1])
    check(r.returncode != 0 and f"must contain {DEFAULT_OPEN_VAR}" in r.stderr,
          "an env override without the OPEN variable fails the render (a flip would need a restart)")
    r = render_env(root, full)
    check(r.returncode == 0, "the chart's own env list, repeated in an override, renders")
    # usage_collector's variable borrowing another user's Secret (the krateo-slo-rollup 0.1.1 shape).
    borrowed = [env_entry(v, "clickhouse-otel-writer-credentials" if v == "CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256" else s, k)
                for v, s, k in ((e["name"], e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"]) for e in full[:-1])] + full[-1:]
    r = render_env(root, borrowed)
    check(r.returncode != 0 and "CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256 reads Secret clickhouse-otel-writer-credentials" in r.stderr,
          "usage_collector's variable reading another user's Secret fails the render")
    # A second variable reading usage_collector's Secret.
    inline = {"clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"extraUsersConfig": {"users": {
        "chops": {"password_sha256_hex": "0" * 64, "profile": "default"}}}}}}}}}
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(inline, f)
    try:
        r = render(root, "-f", f.name, expect_fail=True)
    finally:
        os.unlink(f.name)
    check(r.returncode != 0 and 'users.chops.password_sha256_hex must be {"@from_env": CLICKHOUSE_USER_CHOPS_SHA256}' in r.stderr,
          "an inline password hash for a chart user (chops before 0.1.59) fails the render")
    inline_default = {"clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"extraUsersConfig": {"users": {
        "default": {"password_sha256_hex": "0" * 64}}}}}}}}}
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(inline_default, f)
    try:
        r = render(root, "-f", f.name, expect_fail=True)
    finally:
        os.unlink(f.name)
    check(r.returncode != 0 and "users.default.password_sha256_hex must be" in r.stderr,
          "an inline password hash for `default` fails the render")
    r = render_env(root, full + [env_entry("CLICKHOUSE_USER_OTHER_SHA256", "clickhouse-usage-collector-credentials")])
    check(r.returncode != 0 and "entry CLICKHOUSE_USER_OTHER_SHA256 reads Secret clickhouse-usage-collector-credentials" in r.stderr,
          "another variable reading usage_collector's Secret fails the render")

    def overlay(values, want, msg):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(values, f)
        try:
            r = render(root, "-f", f.name, expect_fail=True)
        finally:
            os.unlink(f.name)
        check(r.returncode != 0 and want in r.stderr, msg)
    users = lambda u: {"clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"extraUsersConfig": {"users": u}}}}}}}
    # 0.1.112: a literal password for app or otelcollector (the key a values file cannot remove) and the other ways to set one.
    overlay(users({"app": {"password": "x" * 12}}), "users.app.password must be", "a literal password for app fails the render")
    overlay(users({"otelcollector": {"password": "x" * 12}}), "users.otelcollector.password must be", "a literal password for otelcollector fails the render")
    overlay(users({"app": {"password_sha256_hex": "0" * 64}}), "users.app.password must be", "a second kind of password for app fails the render")
    overlay(users({"otelcollector": {"no_password": True}}), "users.otelcollector.password must be", "no_password for otelcollector fails the render")
    pub = next(iter(sorted(v for k, v in published_secrets(root / CHART).items() if k != "HYPERDX_API_KEY")))
    overlay({"otelCredentials": {"password": pub}}, "otelCredentials.password is a published default", "otelCredentials.password set to a published default fails the render")
    overlay({"otelCredentials": {"password": ""}} | {"clickstack": {"hyperdx": {"deployment": {"defaultConnections": "[]"}}}},
            "/clickstack/hyperdx/deployment/defaultConnections': maxLength", "a non-empty defaultConnections (upstream's, with the password in the pod spec) fails the render")
    overlay({"clickstack": {"hyperdx": {"deployment": {"initContainers": [{"name": "wait-for-mongodb-auth", "image": "x"}]}}}},
            "initContainers", "an initContainers override that drops wait-for-clickhouse-connection fails the render")
    ok = render(root, "--set", "otelCredentials.password=" + "p" * 20)
    on = next(d for d in ok if d["kind"] == "Secret" and d["metadata"]["name"] == "otel-clickhouse-credentials")["data"]
    check(base64.b64decode(on["password"]).decode() == "p" * 20 and base64.b64decode(on["password_sha256_hex"]).decode() == hashlib.sha256(b"p" * 20).hexdigest(),
          "otelCredentials.password, when set, is the password in Secret otel-clickhouse-credentials (honoured)")


# --- step 2: ClickHouse ---------------------------------------------------------------------------

def dash_pw():
    """A generated password that starts with "-": token_urlsafe does that one time in 64, so the tests
    make it every time, and a client that gets `--password <pw>` as two arguments fails here, not one run in 64."""
    return "-" + secrets.token_urlsafe(23)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


LOCAL_ONLY = {"billing-mv-definer", "page_feed", "page_view", "security_check"}  # users whose `networks` is localhost: a login from the host through the port is refused
CONTAINER = [None]


def ch(port, sql, user="default", key="", database=None, net=False):
    """One statement over HTTP from the host. A localhost-only user (and net=False) logs in INSIDE the container instead,
    with clickhouse-client over 127.0.0.1; net=True forces the network path (to prove it is refused)."""
    if user in LOCAL_ONLY and CONTAINER[0] and not net:
        cmd = ["docker", "exec", CONTAINER[0], "clickhouse-client", "--host", "127.0.0.1", "--user", user, f"--password={key}"]
        if database:
            cmd += ["--database", database]
        p = subprocess.run(cmd + ["-q", sql], capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:120])
    headers = {"X-ClickHouse-User": user, "X-ClickHouse-Key": key}
    if database:
        headers["X-ClickHouse-Database"] = database
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", data=sql.encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return True, r.read().decode().strip()
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        m = re.search(r"Code: (\d+)", body)
        return False, m.group(1) if m else body[:120]
    except Exception as e:  # noqa: BLE001 - connection not ready yet
        return False, type(e).__name__


def wait_ready(port):
    for _ in range(90):
        if ch(port, "SELECT 1") == (True, "1"):
            return True
        time.sleep(1)
    return False


SCHEMA = {}  # set by check_clickhouse: the rendered schema ConfigMap's data, the container name, chart_ddl's password and the first apply's exit code


def apply_again():
    return apply_schema(SCHEMA["name"], SCHEMA["data"], "chart_ddl", SCHEMA["pw"], page_ddl_password=SCHEMA.get("pw_page"))


def check_usage_collector(port, name, k):
    """cmp exists before usage_collector's first login; then its whole life cycle, and a restart."""
    u = "usage_collector"
    # The schema Job ran before any client logged in.
    check(ch(port, "SELECT engine FROM system.databases WHERE name = 'cmp'") == (True, "Atomic"),
          "[ch] database cmp exists (Atomic) once the schema applier has run, before usage_collector logs in")
    check(ch(port, "SELECT count() FROM system.query_log WHERE user = 'usage_collector'") in ((True, "0"), (False, "60")),
          "[ch] usage_collector has run nothing yet")
    check(SCHEMA["rc"] == 0, "[ch] the schema applier exited 0 (every step applied, nothing failed)")
    # A real table usage_collector must not reach, so a refusal is ACCESS_DENIED, not UNKNOWN_TABLE.
    check(ch(port, "CREATE TABLE default.otel_logs (Timestamp DateTime64(9), Body String) ENGINE = MergeTree ORDER BY tuple()")[0],
          "[ch] (setup) default.otel_logs exists")
    ok, out = ch(port, "SHOW GRANTS", u, k)
    check((ok, out) == (True, "GRANT INSERT, CREATE TABLE ON cmp.health_records TO usage_collector"),
          f"[ch] {u}: SHOW GRANTS is exactly 'GRANT INSERT, CREATE TABLE ON cmp.health_records TO usage_collector'")
    check(ch(port, HEALTH_DDL, u, k)[0], f"[ch] {u}: CREATE TABLE IF NOT EXISTS cmp.health_records (the collector's DDL)")
    check(ch(port, HEALTH_DDL, u, k)[0], f"[ch] {u}: the same CREATE TABLE IF NOT EXISTS again, on the existing table")
    row = '{"record_id":"r1","org":"o","tenant":"t","blueprint":"s","component":"c","status":"OK","reason":""}'
    check(ch(port, "INSERT INTO cmp.health_records FORMAT JSONEachRow\n" + row, u, k)[0],
          f"[ch] {u}: INSERT INTO cmp.health_records")
    check(ch(port, "INSERT INTO health_records FORMAT JSONEachRow\n" + row, u, k, database="cmp")[0],
          f"[ch] {u}: INSERT with database=cmp (unqualified table)")
    check(ch(port, "SELECT count() FROM cmp.health_records") == (True, "2"), "[ch] (as default) the two rows landed")
    refused = [
        ("SELECT * FROM cmp.health_records", "SELECT on cmp.health_records"),
        ("SELECT count() FROM cmp.health_records", "SELECT count() on cmp.health_records"),
        ("INSERT INTO default.otel_logs FORMAT JSONEachRow\n{\"Body\":\"x\"}", "INSERT into default.otel_logs"),
        ("SELECT * FROM default.otel_logs", "SELECT on default.otel_logs"),
        ("CREATE DATABASE cmp2", "CREATE DATABASE cmp2"),
        ("CREATE DATABASE IF NOT EXISTS cmp", "CREATE DATABASE IF NOT EXISTS cmp (an existing one)"),
        ("CREATE TABLE cmp.other (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE cmp.other"),
        ("CREATE TABLE default.health_records (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE default.health_records"),
        ("DROP TABLE cmp.health_records", "DROP TABLE cmp.health_records"),
        ("TRUNCATE TABLE cmp.health_records", "TRUNCATE cmp.health_records"),
        ("ALTER TABLE cmp.health_records DELETE WHERE 1", "ALTER DELETE on cmp.health_records"),
        ("DROP DATABASE cmp", "DROP DATABASE cmp"),
    ]
    for sql, what in refused:
        check(ch(port, sql, u, k) == (False, "497"), f"[ch] {u}: refused (497 ACCESS_DENIED): {what}")
    # Restart, then the applier again (what the CronJob does): it meets an existing cmp; nothing is lost and nothing fails.
    subprocess.run(["docker", "restart", name], check=True, capture_output=True)
    if not check(wait_ready(port), "[ch] ClickHouse answered after a restart"):
        return
    check(apply_again()[0] == 0, "[ch] after the restart: the schema applier exits 0, on an existing cmp")
    check(ch(port, "SELECT count() FROM cmp.health_records") == (True, "2"), "[ch] after the restart: cmp.health_records keeps its rows")
    check(ch(port, HEALTH_DDL, u, k)[0] and ch(port, "INSERT INTO cmp.health_records FORMAT JSONEachRow\n" + row, u, k)[0],
          f"[ch] after the restart: {u} creates-if-not-exists and inserts again")


def check_chlog_writer(port, k):
    """chlog-writer on the real otel_logs DDL: INSERT works, and nothing else does."""
    u = "chlog-writer"
    reset_collector_tables(port)  # the applier after the restart in the usage_collector check made them again
    root = pathlib.Path(__file__).resolve().parent / "fixtures"
    # Real tables beside otel_logs, so a refusal is ACCESS_DENIED and never UNKNOWN_TABLE. The
    # earlier usage_collector check left a one-column stand-in for otel_logs; replace it.
    check(ch(port, "DROP TABLE IF EXISTS default.otel_logs")[0], "[ch] (setup) the stand-in otel_logs is dropped")
    for f in ("otel_logs", "krateo_audit"):
        ddl = (root / f"{f}.sql").read_text().replace(f"CREATE TABLE {f}", f"CREATE TABLE IF NOT EXISTS default.{f}", 1)
        check(ch(port, ddl)[0], f"[ch] (setup) default.{f} from tests/fixtures/{f}.sql")
    check(ch(port, "CREATE TABLE IF NOT EXISTS default.otel_metrics_gauge (x UInt8) ENGINE = MergeTree ORDER BY x")[0],
          "[ch] (setup) default.otel_metrics_gauge")
    ok, out = ch(port, "SHOW GRANTS", u, k)
    check((ok, out) == (True, "GRANT INSERT ON default.otel_logs TO `chlog-writer`"),
          f"[ch] {u}: SHOW GRANTS is exactly 'GRANT INSERT ON default.otel_logs TO `chlog-writer`'")
    # otel_logs has TTL TimestampTime + 7 days and ttl_only_drop_parts: a fixed date in the row is a clock
    # that runs out (2026-11-28 expired on 2026-12-05 and the part was dropped under the count). The row is
    # an hour old, so it is always inside the TTL.
    ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S.000000000")
    row = ('{"Timestamp":"' + ts + '","Body":"hello","ServiceName":"svc",'
           '"ResourceAttributes":{"k8s.pod.name":"p"}}')
    check(ch(port, "INSERT INTO default.otel_logs FORMAT JSONEachRow\n" + row, u, k)[0],
          f"[ch] {u}: INSERT INTO default.otel_logs works")
    check(ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow\n" + row, u, k, database="default")[0],
          f"[ch] {u}: INSERT with database=default (the exporter's unqualified form)")
    # A TTL merge, forced now instead of whenever the background scheduler runs: a row the TTL would
    # drop is gone before the count, on every run, not on the runs the scheduler is early.
    check(ch(port, "OPTIMIZE TABLE default.otel_logs FINAL")[0], "[ch] (as default) the TTL merge ran")
    check(ch(port, "SELECT count() FROM default.otel_logs") == (True, "2"), "[ch] (as default) the two rows landed")
    refused = [
        ("SELECT count() FROM default.otel_logs", "SELECT on otel_logs"),
        ("SELECT * FROM default.otel_logs", "SELECT * on otel_logs"),
        ("CREATE TABLE default.chlog_x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE in default"),
        ("CREATE TABLE IF NOT EXISTS default.otel_logs (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE IF NOT EXISTS otel_logs"),
        ("CREATE DATABASE chlog_db", "CREATE DATABASE"),
        ("INSERT INTO default.krateo_audit (Body) VALUES ('x')", "INSERT into krateo_audit"),
        ("INSERT INTO default.otel_metrics_gauge (x) VALUES (1)", "INSERT into otel_metrics_gauge"),
        ("ALTER TABLE default.otel_logs DELETE WHERE 1", "ALTER DELETE on otel_logs"),
        ("TRUNCATE TABLE default.otel_logs", "TRUNCATE otel_logs"),
        ("DROP TABLE default.otel_logs", "DROP TABLE otel_logs"),
    ]
    for sql, what in refused:
        check(ch(port, sql, u, k) == (False, "497"), f"[ch] {u}: refused (497 ACCESS_DENIED): {what}")
    check(ch(port, "SELECT count() FROM default.otel_logs") == (True, "2"), "[ch] (as default) the refused statements changed nothing")
    check(ch(port, "SELECT count() FROM default.krateo_audit") == (True, "0"), "[ch] (as default) krateo_audit is still empty")
    for g, allowed in (("INSERT ON default.otel_logs", True), ("SELECT ON default.otel_logs", False),
                       ("CREATE TABLE ON default.*", False), ("INSERT ON default.krateo_audit", False),
                       ("INSERT ON default.otel_metrics_gauge", False), ("ALTER DELETE ON default.otel_logs", False)):
        check(ch(port, f"CHECK GRANT {g}", u, k) == (True, "1" if allowed else "0"), f"[ch] {u}: CHECK GRANT {g} = {int(allowed)}")


def check_gateway_writer(port, k):
    """gateway-writer: INSERT into the three metric tables works, and nothing else does. The metric tables are
    stand-ins with one column (the grants do not depend on the columns); the tables it must NOT write are real
    (otel_logs and krateo_audit from the earlier check) or stand-ins, so a refusal is ACCESS_DENIED and never
    UNKNOWN_TABLE."""
    u = "gateway-writer"
    reset_collector_tables(port, only=("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary"))
    for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
              "otel_metrics_exponential_histogram", "otel_metrics_summary"):
        check(ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} (x UInt8) ENGINE = MergeTree ORDER BY x")[0],
              f"[ch] (setup) default.{t} exists")
    ok, out = ch(port, "SHOW GRANTS", u, k)
    want = "\n".join(f"GRANT INSERT ON default.{t} TO `gateway-writer`" for t in
                     ("otel_metrics_gauge", "otel_metrics_histogram", "otel_metrics_sum"))
    check((ok, out) == (True, want), f"[ch] {u}: SHOW GRANTS is exactly INSERT on gauge, histogram and sum")
    for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"):
        check(ch(port, f"INSERT INTO default.{t} (x) VALUES (7)", u, k)[0], f"[ch] {u}: INSERT INTO default.{t} works")
        check(ch(port, f"INSERT INTO {t} (x) VALUES (7)", u, k, database="default")[0],
              f"[ch] {u}: INSERT INTO {t} with database=default (the exporter's unqualified form)")
    refused = [
        ("SELECT count() FROM default.otel_metrics_gauge", "SELECT on a metric table"),
        ("CREATE TABLE default.gw_x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE in default"),
        ("CREATE TABLE IF NOT EXISTS default.otel_metrics_sum (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE IF NOT EXISTS (create_schema must stay false)"),
        ("CREATE DATABASE gw_db", "CREATE DATABASE"),
        ("INSERT INTO default.otel_logs (Body) VALUES ('x')", "INSERT into otel_logs"),
        ("INSERT INTO default.krateo_audit (Body) VALUES ('x')", "INSERT into krateo_audit"),
        ("INSERT INTO default.otel_metrics_exponential_histogram (x) VALUES (1)", "INSERT into otel_metrics_exponential_histogram"),
        ("INSERT INTO default.otel_metrics_summary (x) VALUES (1)", "INSERT into otel_metrics_summary"),
        ("ALTER TABLE default.otel_metrics_gauge DELETE WHERE 1", "ALTER DELETE on a metric table"),
        ("TRUNCATE TABLE default.otel_metrics_sum", "TRUNCATE a metric table"),
        ("DROP TABLE default.otel_metrics_histogram", "DROP a metric table"),
    ]
    for sql, what in refused:
        check(ch(port, sql, u, k) == (False, "497"), f"[ch] {u}: refused (497 ACCESS_DENIED): {what}")
    check(ch(port, "SELECT count() FROM default.otel_metrics_sum") == (True, "2"), "[ch] (as default) the refused statements changed nothing")
    check(ch(port, "SELECT count() FROM default.krateo_audit") == (True, "0"), "[ch] (as default) krateo_audit is still empty")
    # Clean up what this check made, so the checks after it see what the earlier ones left.
    for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"):
        ch(port, f"TRUNCATE TABLE default.{t}")
    for t in ("otel_metrics_sum", "otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary"):
        ch(port, f"DROP TABLE IF EXISTS default.{t}")


def server_log(name, path="/var/log/clickhouse-server/clickhouse-server.err.log"):
    """The server's error log (the image logs to files; `docker logs` has only the entrypoint's lines).
    None when it can't be read, so an unreadable log never passes for a clean one."""
    r = subprocess.run(["docker", "exec", name, "cat", path], capture_output=True, text=True)
    return r.stdout.splitlines() if r.returncode == 0 else None


def server_errors(lines):
    """<Error>/<Fatal> lines that are not a refused query: a query's lines carry its id in {} or come
    from the HTTP/TCP handler, and this test sends refused queries on purpose. What is left is the
    server's own trouble: config, users.d, startup."""
    return [l for l in lines if ("<Error>" in l or "<Fatal>" in l)
            and not re.search(r"\{[0-9a-f-]{36}\}", l) and not re.search(r"<(Error|Fatal)> (HTTPHandler|TCPHandler)", l)]


def check_analyst_contract(port, name, k):
    """analyst's grants on cmp.health_records and showback.usage_records: they load, then read the real tables and
    nothing else in cmp or showback. Since 0.1.85 the platform's startup scripts create `showback`, usage_records
    and health_records (IF NOT EXISTS, their owners' DDL), so both exist before the first client; the grants were
    first proven (0.1.48) against a database that did not exist, and tests/billing-views-docker.py holds the new
    startup."""
    u = "analyst"
    new = {"GRANT SELECT ON cmp.health_records TO analyst", "GRANT SELECT ON showback.usage_records TO analyst"}
    check(ch(port, "SELECT engine FROM system.databases WHERE name = 'showback'") == (True, "Atomic"),
          "[ch] (setup) database showback exists (Atomic), created by the startup scripts before the first client")
    # The metric tables so far are one-column stand-ins of the earlier checks; a billing view over one would fail
    # at the restart below. A cluster has them only once its collectors made them (the views' `condition`).
    for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
              "otel_metrics_exponential_histogram", "otel_metrics_summary"):
        check(ch(port, f"DROP TABLE IF EXISTS default.{t}")[0], f"[ch] (setup) the stand-in default.{t} is dropped")
    log = server_log(name)
    # The instrument first: usage_collector's refused queries above are in this log, so it is the
    # file the server writes to and it can be read.
    if check(log is not None and any("ACCESS_DENIED" in l and "usage_collector" in l for l in log),
             "[ch] the server error log is readable and holds the refused queries sent so far"):
        errs = server_errors(log)
        check(not errs, f"[ch] no server <Error> (outside refused queries) with users.d granting on a missing database ({errs[:3]})")
        check(not [l for l in log if "showback" in l],
              "[ch] the error log does not mention showback before analyst queries it")
    ok, out = ch(port, "SHOW GRANTS", u, k)
    check(ok and new <= set(out.splitlines()), f"[ch] {u}: SHOW GRANTS holds both new grants")
    check(ch(port, "SELECT count() FROM showback.usage_records", u, k) == (True, "0"),
          f"[ch] {u}: SELECT on showback.usage_records answers 0 rows from the table the startup scripts made")
    # As the admin, the way the components do it: showback's database and table, cmp's (already
    # there from usage_collector), and one table beside each that analyst must not read.
    for sql in ("CREATE DATABASE IF NOT EXISTS showback ENGINE = Atomic", SHOWBACK_DDL, HEALTH_DDL,
                "CREATE TABLE cmp.other (x UInt8) ENGINE = MergeTree ORDER BY x",
                "CREATE TABLE showback.other (x UInt8) ENGINE = MergeTree ORDER BY x",
                "INSERT INTO cmp.other VALUES (1)", "INSERT INTO showback.other VALUES (1)",
                "INSERT INTO showback.usage_records (record_id, org, tenant, blueprint, resource_id, metric, quantity,"
                " unit, window_start, window_end) VALUES ('u1', 'o', 't', 's', 'r', 'cpu', 1.5, 'core_h',"
                " '2026-11-16 00:00:00', '2026-11-16 01:00:00')"):
        check(ch(port, sql)[0], f"[ch] (setup, as default) {sql[:70]}")
    for t in ("cmp.health_records", "showback.usage_records"):
        want = ch(port, f"SELECT count() FROM {t}")
        check(want[0] and want[1] != "0" and ch(port, f"SELECT count() FROM {t}", u, k) == want,
              f"[ch] {u}: SELECT count() FROM {t} = {want[1]}, as default sees it")
        check(ch(port, f"SELECT * FROM {t} FORMAT Null", u, k)[0], f"[ch] {u}: SELECT * FROM {t}")
    check(ch(port, "SELECT count() FROM usage_records", u, k, database="showback")[0],
          f"[ch] {u}: SELECT with database=showback (unqualified table)")
    check(ch(port, "SELECT arrayStringConcat(groupArray(database || '.' || name), ',') FROM "
                   "(SELECT database, name FROM system.tables WHERE database IN ('cmp', 'showback') ORDER BY 1, 2)", u, k)
          == (True, "cmp.health_records,showback.usage_records"),
          f"[ch] {u}: system.tables shows exactly cmp.health_records and showback.usage_records of the two databases")
    # CHECK GRANT isolates the grant from the readonly=2 profile, which would refuse writes anyway.
    for g, allowed in (("SELECT ON cmp.health_records", True), ("SELECT ON showback.usage_records", True),
                       ("SELECT ON cmp.other", False), ("SELECT ON showback.other", False),
                       ("SELECT ON cmp.*", False), ("SELECT ON showback.*", False)) + tuple(
                      (f"{p} ON {t}", False) for t in ("cmp.health_records", "showback.usage_records")
                      for p in ("INSERT", "ALTER", "ALTER DELETE", "ALTER UPDATE", "DROP TABLE", "TRUNCATE",
                                "OPTIMIZE", "CREATE TABLE")):
        check(ch(port, f"CHECK GRANT {g}", u, k) == (True, "1" if allowed else "0"), f"[ch] {u}: CHECK GRANT {g} = {int(allowed)}")
    row = {"cmp.health_records": '{"record_id":"x","org":"o","tenant":"t","blueprint":"s","component":"c","status":"OK","reason":""}',
           "showback.usage_records": '{"record_id":"x","org":"o","tenant":"t","blueprint":"s","resource_id":"r","metric":"m",'
                                     '"quantity":1,"unit":"u","window_start":"2026-11-16 00:00:00","window_end":"2026-11-16 01:00:00"}'}
    refused = [(sql, what) for t in ("cmp.health_records", "showback.usage_records") for sql, what in (
        (f"INSERT INTO {t} FORMAT JSONEachRow\n{row[t]}", f"INSERT into {t}"),
        (f"ALTER TABLE {t} DELETE WHERE 1", f"ALTER DELETE on {t}"),
        (f"ALTER TABLE {t} ADD COLUMN x UInt8", f"ALTER ADD COLUMN on {t}"),
        (f"TRUNCATE TABLE {t}", f"TRUNCATE {t}"),
        (f"DROP TABLE {t}", f"DROP TABLE {t}"))] + [
        ("SELECT * FROM cmp.other", "SELECT on cmp.other"),
        ("SELECT * FROM showback.other", "SELECT on showback.other"),
        ("CREATE TABLE showback.x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE showback.x"),
        ("DROP DATABASE showback", "DROP DATABASE showback")]
    for sql, what in refused:
        # 497 ACCESS_DENIED, or 164 READONLY where readonly=2 answers before the grant check: both refuse.
        got = ch(port, sql, u, k)
        check(got[0] is False and got[1] in ("497", "164"), f"[ch] {u}: refused ({got[1]}): {what}")
    for t in ("cmp.health_records", "showback.usage_records", "cmp.other", "showback.other"):
        check(ch(port, f"EXISTS TABLE {t}") == (True, "1"), f"[ch] (as default) {t} still exists")
    # Restart: the same grants, and no error.
    seen_lines = len(server_log(name) or [])
    subprocess.run(["docker", "restart", name], check=True, capture_output=True)
    if not check(wait_ready(port), "[ch] ClickHouse answered after a restart"):
        return
    log = server_log(name)
    if check(log is not None and len(log) >= seen_lines > 0, "[ch] the server error log survives the restart, readable"):
        errs = server_errors(log[seen_lines:])
        check(not errs, f"[ch] no server <Error> after the restart ({errs[:3]})")
    ok, out2 = ch(port, "SHOW GRANTS", u, k)
    check(ok and out2 == out, f"[ch] {u}: SHOW GRANTS after the restart is byte-identical to before the restart")
    check(ch(port, "SELECT count() FROM showback.usage_records", u, k) == ch(port, "SELECT count() FROM showback.usage_records"),
          f"[ch] {u}: reads showback.usage_records after the restart")


def check_audit_immutability(port, pws):
    """0.1.108: the tables krateo-audit-worm's checkpoint and export features add, as each of the three audit users. The sealer
    creates and fills the checkpoint and signer-state tables, the exporter creates and fills its own bookkeeping table, the
    verifier reads all three, and nobody can write another's table or alter, delete, drop or truncate any of them."""
    refused = lambda r: r[0] is False and r[1] in ("497", "164")
    sealer, exporter, verifier = ("audit_sealer", pws["audit_sealer"]), ("audit_exporter", pws["audit_exporter"]), ("audit_verifier", pws["audit_verifier"])
    ddl = "(seal_seq UInt64, note String) ENGINE = MergeTree ORDER BY seal_seq"
    for t in ("krateo_audit_worm", "krateo_audit_seal"):
        check(ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} {ddl}")[0], f"[ch] (setup) default.{t} exists, so a refusal below is ACCESS_DENIED")
    for t in ("krateo_audit_checkpoint", "krateo_audit_signer_state"):
        check(ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} {ddl}", *sealer)[0], f"[ch] audit_sealer creates {t}")
        check(ch(port, f"INSERT INTO default.{t} VALUES (1, 'x')", *sealer)[0], f"[ch] audit_sealer inserts into {t}")
        check(ch(port, f"SELECT count() FROM default.{t}", *sealer) == (True, "1"), f"[ch] audit_sealer reads {t}")
        check(ch(port, f"SELECT count() FROM default.{t}", *verifier) == (True, "1"), f"[ch] audit_verifier reads {t}")
        check(ch(port, f"SELECT count() FROM default.{t}", *exporter) == (True, "1") or t == "krateo_audit_signer_state",
              f"[ch] audit_exporter reads {t} (only the checkpoint table)")
        for who, cred in (("audit_exporter", exporter), ("audit_verifier", verifier)):
            check(refused(ch(port, f"INSERT INTO default.{t} VALUES (2, 'y')", *cred)), f"[ch] {who} cannot insert into {t}")
        for what, sql in (("TRUNCATE", f"TRUNCATE TABLE default.{t}"), ("ALTER DELETE", f"ALTER TABLE default.{t} DELETE WHERE 1"),
                          ("DROP", f"DROP TABLE default.{t}")):
            check(refused(ch(port, sql, *sealer)), f"[ch] audit_sealer cannot {what} {t}")
    # 0.1.116: the seal table's settings, and nothing else of it
    check(ch(port, "ALTER TABLE default.krateo_audit_seal MODIFY SETTING non_replicated_deduplication_window = 1000", *sealer)[0],
          "[ch] audit_sealer sets a setting of krateo_audit_seal")
    check(ch(port, "SELECT toUInt64OrZero(extract(engine_full, 'non_replicated_deduplication_window = ([0-9]+)')) FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_seal'")
          == (True, "1000"), "[ch] ...and the window is on the table")
    for t in ("krateo_audit_worm", "krateo_audit_checkpoint", "krateo_audit_signer_state"):
        check(refused(ch(port, f"ALTER TABLE default.{t} MODIFY SETTING non_replicated_deduplication_window = 1000", *sealer)),
              f"[ch] audit_sealer cannot set a setting of {t}")
    for what, sql in (("ALTER UPDATE", "ALTER TABLE default.krateo_audit_seal UPDATE note = 'x' WHERE 1"),
                      ("ALTER DELETE", "ALTER TABLE default.krateo_audit_seal DELETE WHERE 1"),
                      ("ADD COLUMN", "ALTER TABLE default.krateo_audit_seal ADD COLUMN extra String"),
                      ("MODIFY TTL", "ALTER TABLE default.krateo_audit_seal MODIFY TTL toDateTime(0) + INTERVAL 1 DAY"),
                      ("DROP COLUMN", "ALTER TABLE default.krateo_audit_seal DROP COLUMN note"),
                      ("DETACH", "ALTER TABLE default.krateo_audit_seal DETACH PARTITION tuple()"),
                      ("RENAME", "RENAME TABLE default.krateo_audit_seal TO default.krateo_audit_seal2")):
        check(refused(ch(port, sql, *sealer)), f"[ch] audit_sealer cannot {what} krateo_audit_seal even with the right to set its settings")
    for who, cred in (("audit_exporter", exporter), ("audit_verifier", verifier)):
        check(refused(ch(port, "ALTER TABLE default.krateo_audit_seal MODIFY SETTING non_replicated_deduplication_window = 0", *cred)),
              f"[ch] {who} cannot set a setting of krateo_audit_seal")
    check(refused(ch(port, "SELECT count() FROM default.krateo_audit_signer_state", *exporter)), "[ch] audit_exporter cannot read krateo_audit_signer_state")
    check(ch(port, "CREATE TABLE IF NOT EXISTS default.krateo_audit_export (seal_seq UInt64, object_key String) ENGINE = MergeTree ORDER BY seal_seq", *exporter)[0],
          "[ch] audit_exporter creates krateo_audit_export")
    check(ch(port, "INSERT INTO default.krateo_audit_export VALUES (1, 'k')", *exporter)[0], "[ch] audit_exporter inserts into krateo_audit_export")
    check(ch(port, "SELECT count() FROM default.krateo_audit_export", *verifier) == (True, "1"), "[ch] audit_verifier reads krateo_audit_export")
    check(refused(ch(port, "SELECT count() FROM default.krateo_audit_export", *sealer)), "[ch] audit_sealer cannot read krateo_audit_export")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export VALUES (2, 'k')", *sealer)), "[ch] audit_sealer cannot insert into krateo_audit_export")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export VALUES (2, 'k')", *verifier)), "[ch] audit_verifier cannot insert into krateo_audit_export")
    for what, sql in (("TRUNCATE", "TRUNCATE TABLE default.krateo_audit_export"), ("ALTER DELETE", "ALTER TABLE default.krateo_audit_export DELETE WHERE 1"),
                      ("DROP", "DROP TABLE default.krateo_audit_export")):
        check(refused(ch(port, sql, *exporter)), f"[ch] audit_exporter cannot {what} krateo_audit_export")
    for t in ("krateo_audit_worm", "krateo_audit_seal"):
        check(ch(port, f"SELECT count() FROM default.{t}", *exporter)[0], f"[ch] audit_exporter reads {t}")
        check(refused(ch(port, f"INSERT INTO default.{t} VALUES (9, 'z')", *exporter)), f"[ch] audit_exporter cannot insert into {t}")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_checkpoint VALUES (9, 'z')", *exporter)), "[ch] audit_exporter cannot forge a checkpoint")
    check(refused(ch(port, "SELECT count() FROM default.krateo_audit", *exporter)), "[ch] audit_exporter cannot read krateo_audit itself")
    check(refused(ch(port, "CREATE TABLE default.krateo_audit_elsewhere (x UInt8) ENGINE = MergeTree ORDER BY x", *exporter)), "[ch] audit_exporter cannot create another table")
    check(refused(ch(port, "CREATE TABLE default.krateo_audit_export2 (x UInt8) ENGINE = MergeTree ORDER BY x", *sealer)), "[ch] audit_sealer cannot create the exporter's table")
    for t in ("krateo_audit_checkpoint", "krateo_audit_signer_state", "krateo_audit_export", "krateo_audit_worm", "krateo_audit_seal"):
        ch(port, f"DROP TABLE IF EXISTS default.{t} SYNC")


def check_showback_app(port, k):
    """showback_app (0.1.84) against a server where `showback` does not exist yet: it creates the database and everything in it,
    and is refused everything else. Runs after check_analyst_contract, which leaves showback behind; this drops it first (as
    the admin) and again at the end."""
    u = "showback_app"
    check(ch(port, "DROP DATABASE IF EXISTS showback SYNC")[0], "[ch] (setup) showback is dropped, so showback_app creates it")
    # What the other tables are, so a refusal is ACCESS_DENIED and never UNKNOWN_TABLE.
    check(ch(port, "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('otel_logs', 'krateo_audit')") == (True, "2"),
          "[ch] (setup) default.otel_logs and default.krateo_audit exist")
    check(ch(port, "CREATE TABLE llm_usage.t (x UInt8) ENGINE = MergeTree ORDER BY x")[0], "[ch] (setup) llm_usage.t (llm_usage is the startup script's database)")
    check(ch(port, "CREATE DICTIONARY default.other_dct (x UInt8) PRIMARY KEY x SOURCE(CLICKHOUSE(TABLE 't' DB 'llm_usage')) LAYOUT(FLAT()) LIFETIME(0)")[0],
          "[ch] (setup) default.other_dct, a dictionary outside showback")
    ok, out = ch(port, "SHOW GRANTS", u, k)
    lines = sorted(out.splitlines()) if ok else [out]
    want = sorted(["GRANT CREATE DATABASE, CREATE TABLE, CREATE DICTIONARY, DROP TABLE, DROP DICTIONARY, SELECT, INSERT, OPTIMIZE,"
                   " ALTER ADD COLUMN, ALTER ORDER BY, ALTER TTL, ALTER VIEW MODIFY QUERY, dictGet, SYSTEM VIEWS ON showback.* TO showback_app",
                   "GRANT SYSTEM RELOAD DICTIONARY ON *.* TO showback_app"])
    norm = lambda ls: sorted(re.sub(r"^GRANT (.+?) ON ", lambda m: "GRANT " + ", ".join(sorted(privset(m.group(1)))) + " ON ", l) for l in ls)
    check(ok and norm(lines) == norm(want),
          f"[ch] {u}: SHOW GRANTS is exactly the one statement (showback.* privileges, and SYSTEM RELOAD DICTIONARY ON *.*) ({len(lines)} lines)")
    # Scoping the reload to the database is refused by this server version: why the statement carries ON *.*.
    check(ch(port, "CREATE USER IF NOT EXISTS scope_probe NOT IDENTIFIED")[0], "[ch] (setup) a probe user")
    check(ch(port, "GRANT SYSTEM RELOAD DICTIONARY ON showback.* TO scope_probe") == (False, "509"),
          "[ch] SYSTEM RELOAD DICTIONARY ON showback.* is refused by this server (509 INVALID_GRANT): the privilege is global-only")
    check(ch(port, "DROP USER IF EXISTS scope_probe")[0], "[ch] (setup) the probe user is dropped")
    # What it can do.
    steps = [
        ("CREATE DATABASE showback", "CREATE DATABASE showback"),
        ("CREATE TABLE showback.t (k UInt64, v String, d DateTime DEFAULT now()) ENGINE = MergeTree ORDER BY k", "CREATE TABLE"),
        ("INSERT INTO showback.t (k, v) VALUES (1, 'a'), (2, 'b')", "INSERT"),
        ("SELECT count() FROM showback.t", "SELECT"),
        ("OPTIMIZE TABLE showback.t FINAL", "OPTIMIZE"),
        ("ALTER TABLE showback.t MODIFY TTL d + INTERVAL 30 DAY", "ALTER MODIFY TTL"),
        ("ALTER TABLE showback.t ADD COLUMN IF NOT EXISTS c1 String DEFAULT ''", "ALTER ADD COLUMN"),
        ("ALTER TABLE showback.t ADD COLUMN IF NOT EXISTS c2 LowCardinality(String) DEFAULT '', ADD COLUMN IF NOT EXISTS c3 String DEFAULT ''", "ALTER ADD COLUMN, several at once"),
        # showback 0.13.x's startup migrations on a 0.12.x database (019 and 016): the sorting key is extended by a column added in the same ALTER, and a
        # materialized view's query is replaced in place.
        ("ALTER TABLE showback.t ADD COLUMN ps DateTime64(3, 'UTC'), MODIFY ORDER BY (k, ps)", "ALTER MODIFY ORDER BY (with the column it appends)"),
        ("CREATE TABLE showback.mv_tgt (k UInt64, v String) ENGINE = MergeTree ORDER BY k", "a materialized view's target table"),
        ("CREATE MATERIALIZED VIEW showback.mv TO showback.mv_tgt AS SELECT k, v FROM showback.t", "CREATE MATERIALIZED VIEW"),
        ("ALTER TABLE showback.mv MODIFY QUERY SELECT k, concat(v, 'x') AS v FROM showback.t", "ALTER VIEW MODIFY QUERY"),
        ("DROP VIEW showback.mv", "DROP VIEW (covered by DROP TABLE)"),
        ("DROP TABLE showback.mv_tgt", "DROP the view's target table"),
        ("CREATE TABLE showback.t_new AS showback.t", "a staging table (CREATE TABLE ... AS)"),
        ("INSERT INTO showback.t_new SELECT * FROM showback.t", "INSERT ... SELECT into the staging table"),
        ("EXCHANGE TABLES showback.t AND showback.t_new", "EXCHANGE TABLES inside showback"),
        ("DROP TABLE showback.t_new", "DROP the exchanged staging table"),
        ("CREATE DICTIONARY showback.dct (k UInt64, v String) PRIMARY KEY k"
         " SOURCE(CLICKHOUSE(TABLE 't' DB 'showback')) LAYOUT(FLAT()) LIFETIME(0)", "CREATE DICTIONARY"),
        ("SELECT dictGet('showback.dct', 'v', toUInt64(1))", "dictGet"),
        ("SYSTEM RELOAD DICTIONARY showback.dct", "SYSTEM RELOAD DICTIONARY"),
        ("CREATE TABLE showback.t2 (x UInt8) ENGINE = MergeTree ORDER BY x", "a second table"),
        ("DROP TABLE showback.t2", "DROP TABLE"),
    ]
    for sql, what in steps:
        got = ch(port, sql, u, k)
        check(got[0], f"[ch] {u}: {what} works in showback" + ("" if got[0] else f" (error {got[1]})"))
    check(ch(port, "SELECT dictGet('showback.dct', 'v', toUInt64(1))", u, k) == (True, "a"), f"[ch] {u}: dictGet reads the dictionary's value")
    check(ch(port, "INSERT INTO showback.t (k, v) VALUES (3, 'c')")[0] and ch(port, "SYSTEM RELOAD DICTIONARY showback.dct", u, k)[0]
          and ch(port, "SELECT dictGet('showback.dct', 'v', toUInt64(3))", u, k) == (True, "c"),
          f"[ch] {u}: a reload picks up a new row")
    check(ch(port, "DROP DICTIONARY showback.dct", u, k)[0], f"[ch] {u}: DROP DICTIONARY works in showback")
    # What it cannot.
    refused = [
        ("SELECT count() FROM default.otel_logs", "SELECT on default.otel_logs"),
        ("SELECT count() FROM default.krateo_audit", "SELECT on krateo_audit"),
        ("INSERT INTO default.krateo_audit (Body) VALUES ('x')", "INSERT into krateo_audit"),
        ("ALTER TABLE default.krateo_audit DELETE WHERE 1", "ALTER DELETE on krateo_audit"),
        ("DROP TABLE default.krateo_audit", "DROP krateo_audit"),
        ("SELECT count() FROM llm_usage.t", "SELECT in llm_usage"),
        ("CREATE TABLE llm_usage.x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE in llm_usage"),
        ("CREATE VIEW llm_usage.v AS SELECT 1", "CREATE VIEW in llm_usage"),
        ("CREATE TABLE default.showback_x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE in default"),
        ("CREATE TABLE cmp.x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE in cmp"),
        ("ALTER TABLE default.krateo_audit ADD COLUMN IF NOT EXISTS zz String DEFAULT ''", "ALTER ADD COLUMN on krateo_audit"),
        ("ALTER TABLE llm_usage.t ADD COLUMN IF NOT EXISTS zz String DEFAULT ''", "ALTER ADD COLUMN in llm_usage"),
        ("ALTER TABLE default.otel_logs ADD COLUMN IF NOT EXISTS zz String DEFAULT ''", "ALTER ADD COLUMN on otel_logs"),
        ("ALTER TABLE llm_usage.t ADD COLUMN zz2 String, MODIFY ORDER BY (x, zz2)", "ALTER MODIFY ORDER BY in llm_usage"),
        ("ALTER TABLE default.krateo_audit MODIFY QUERY SELECT 1", "ALTER VIEW MODIFY QUERY on krateo_audit"),
        ("EXCHANGE TABLES showback.t AND default.krateo_audit", "EXCHANGE TABLES across into default"),
        ("DROP TABLE default.otel_logs", "DROP TABLE outside showback"),
        ("DROP TABLE llm_usage.t", "DROP TABLE in llm_usage"),
        ("DROP DICTIONARY default.other_dct", "DROP DICTIONARY outside showback"),
        ("DROP DATABASE showback", "DROP DATABASE"),
        ("DROP DATABASE llm_usage", "DROP DATABASE llm_usage"),
        ("SELECT * FROM system.query_log LIMIT 1", "SELECT on system.query_log"),
        ("SELECT * FROM system.users LIMIT 1", "SELECT on system.users"),
        ("SELECT * FROM system.processes LIMIT 1", "SELECT on system.processes"),
        ("SYSTEM FLUSH LOGS", "SYSTEM FLUSH LOGS"),
        ("SYSTEM RELOAD CONFIG", "SYSTEM RELOAD CONFIG"),
        ("TRUNCATE TABLE default.otel_logs", "TRUNCATE otel_logs"),
        ("CREATE USER x NOT IDENTIFIED", "CREATE USER"),
        ("GRANT SELECT ON default.otel_logs TO showback_app", "granting itself more"),
        ("SHOW GRANTS FOR default", "SHOW GRANTS FOR default"),
    ]
    for sql, what in refused:
        got = ch(port, sql, u, k)
        check(got[0] is False and got[1] in ("497", "164"), f"[ch] {u}: refused ({got[1]}): {what}")
    check(ch(port, "SELECT count() FROM default.krateo_audit") == (True, "0"), "[ch] (as default) krateo_audit is still empty")
    # system.tables answers every user, filtered to what that user may see: no table of default.* or llm_usage.*.
    check(ch(port, "SELECT count() FROM system.tables WHERE database IN ('default', 'llm_usage', 'cmp')", u, k) == (True, "0"),
          f"[ch] {u}: system.tables shows none of the default, llm_usage or cmp tables")
    check(ch(port, "SELECT groupArray(name) FROM (SELECT name FROM system.tables WHERE database = 'showback' ORDER BY name)", u, k) == (True, "['t']"),
          f"[ch] {u}: system.tables shows its own showback table")
    check(ch(port, "EXISTS TABLE default.otel_logs") == (True, "1") and ch(port, "EXISTS TABLE llm_usage.t") == (True, "1")
          and ch(port, "EXISTS DATABASE llm_usage") == (True, "1") and ch(port, "EXISTS DATABASE showback") == (True, "1"),
          "[ch] (as default) the refused statements dropped nothing")
    for g, allowed in (("SELECT ON default.otel_logs", False), ("SELECT ON default.krateo_audit", False), ("INSERT ON default.krateo_audit", False),
                       ("SELECT ON llm_usage.gateway_cost", False), ("CREATE TABLE ON llm_usage.*", False), ("CREATE TABLE ON default.*", False),
                       ("DROP TABLE ON default.*", False), ("SELECT ON system.query_log", False),
                       ("CREATE DATABASE ON *.*", False), ("DROP DATABASE ON showback.*", False), ("ALTER DELETE ON showback.*", False),
                       ("SELECT ON showback.t", True), ("CREATE TABLE ON showback.t", True), ("SYSTEM RELOAD DICTIONARY ON *.*", True)):
        check(ch(port, f"CHECK GRANT {g}", u, k) == (True, "1" if allowed else "0"), f"[ch] {u}: CHECK GRANT {g} = {int(allowed)}")
    check(ch(port, "SELECT 1", u, "wrong")[0] is False, f"[ch] {u}: a wrong password is refused")
    # Leave the server as check_analyst_contract found it.
    check(ch(port, "DROP DICTIONARY IF EXISTS default.other_dct")[0], "[ch] (cleanup) default.other_dct is dropped")
    check(ch(port, "DROP DATABASE IF EXISTS showback SYNC")[0] and ch(port, "DROP TABLE IF EXISTS llm_usage.t SYNC")[0],
          "[ch] (cleanup) the database and table this check made are dropped")


def show_grants_all(port, pws):
    """SHOW GRANTS as each user, byte for byte, into seen; and compared with the fixture."""
    for user, k in sorted(pws.items()):
        ok, out = ch(port, "SHOW GRANTS", user, k)
        seen["show_grants"][user] = out.splitlines() if ok else [f"error {out}"]


def compare_fixture(root, part):
    path = root / GRANTS_FIXTURE
    want = json.loads(path.read_text())[part] if path.exists() else None
    got = seen[part]
    check(want is not None and sorted(got) == sorted(want), f"{part}: the fixture lists exactly these users {sorted(got)}")
    for user in sorted(set(got) | set(want or {})):
        check(want is not None and got.get(user) == want.get(user),
              f"{part}: {user} byte-identical to {GRANTS_FIXTURE}"
              + ("" if want is None or got.get(user) == want.get(user) else f" (got {got.get(user)}, fixture {want.get(user)})"))


def check_exec_reader(port, name):
    """Inside the container without a password; from outside never; reads and nothing else."""
    def inside(sql, *flags):
        p = subprocess.run(["docker", "exec", name, "clickhouse-client", "--user", "exec_reader", *flags, "-q", sql], capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:120])
    check(inside("SELECT currentUser()") == (True, "exec_reader"), "[ch] exec_reader: logs in inside the pod without a password")
    for host in ("127.0.0.1", "::1"):
        check(inside("SELECT 1", "--host", host) == (True, "1"), f"[ch] exec_reader: over {host}")
    check(inside("SELECT 1", "--readonly=1", "--max_threads=2") == (True, "1"), "[ch] exec_reader: --readonly=1 and a lower thread limit are accepted")
    # From the host, through the published port: the same request `default` answers is refused.
    check(ch(port, "SELECT 1") == (True, "1"), "[ch] CONTROL default answers over the network (not closed in this chart version)")
    check(ch(port, "SELECT 1", "exec_reader", "") == (False, "516"), "[ch] exec_reader: refused over the network")
    ip = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name], capture_output=True, text=True).stdout.strip()
    # ClickHouse counts the machine's own address as local, so the pod may use it. Another pod may not.
    check(bool(ip) and inside("SELECT 1", "--host", ip) == (True, "1"), "[ch] exec_reader: from the pod to its own address counts as inside")
    for user, want in (("exec_reader", "516"), ("default", "")):
        p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "clickhouse-client", IMAGE, "--host", ip, "--user", user, "-q", "SELECT 1"], capture_output=True, text=True)
        got = (re.search(r"Code: (\d+)", p.stderr) or [None, p.stderr[:80]])[1] if p.returncode else ""
        check(got == want, f"[ch] {'exec_reader: refused' if want else 'CONTROL default is answered'} from another container ({got or 'answered'})")
    for sql in ("SELECT count() FROM system.query_log", "SELECT count() > 5 FROM system.users", "SHOW GRANTS FOR mcp_reader",
                "SELECT count() FROM system.settings_profile_elements", "SELECT count() FROM system.columns WHERE database = 'default'"):
        check(inside(sql)[0], f"[ch] exec_reader: {sql}")
    check(ch(port, "CREATE TABLE IF NOT EXISTS default.er (x UInt8) ENGINE = MergeTree ORDER BY x")[0] and ch(port, "INSERT INTO default.er VALUES (1)")[0], "[ch] (setup) a table in default")
    check(inside("SELECT count() FROM default.er") == (True, "1"), "[ch] exec_reader: reads a table in default")
    for sql in ("INSERT INTO default.er VALUES (2)", "ALTER TABLE default.er DELETE WHERE 1", "TRUNCATE TABLE default.er", "DROP TABLE default.er",
                "CREATE TABLE default.er2 (x UInt8) ENGINE = Memory", "CREATE USER u2 IDENTIFIED BY 'x'", "GRANT SELECT ON default.* TO mcp_reader",
                "SYSTEM FLUSH LOGS", "SELECT * FROM url('http://127.0.0.1:8123/', 'TSV', 'x String')", "SELECT * FROM file('x.tsv', 'TSV', 'x String')",
                "SELECT * FROM remote('127.0.0.1', 'system', 'one')", "SELECT count() FROM cmp.health_records"):
        got = inside(sql)
        check(got[0] is False and got[1] in ("497", "164"), f"[ch] exec_reader: refused: {sql[:60]} ({got[1]})")
    for g in ("READ ON FILE", "WRITE ON FILE", "READ ON URL", "READ ON S3", "READ ON REMOTE", "CREATE TEMPORARY TABLE ON *.*", "KILL QUERY ON *.*",
              "SYSTEM ON *.*", "SELECT ON *.*", "INSERT ON default.*", "INSERT ON system.*"):
        check(inside(f"CHECK GRANT {g}") == (True, "0"), f"[ch] exec_reader: CHECK GRANT {g} = 0")
    check(inside("SELECT 1 SETTINGS max_execution_time=31")[0] is False, "[ch] exec_reader: cannot raise its time limit")
    ch(port, "DROP TABLE default.er")


def check_default_flip(open_users, closed_users):
    """`default` in both positions on ONE server that is never restarted. A stand-in for the operator's
    own `default` (no_password, any host) sits in users.d beside the chart's, as it does in the pod."""
    failures_before = len(failures)
    pw = dash_pw()
    work = tempfile.mkdtemp(prefix="ch-default-")
    os.chmod(work, 0o700)
    # The whole users.d directory is mounted, not two files: a single-file bind mount pins the inode, so
    # only an in-place rewrite (truncate, then write) could reach the server, and ClickHouse may read the
    # half-written file. The kubelet swaps a symlink under a mounted directory, atomically; this does the
    # same with a rename inside the directory.
    udir = os.path.join(work, "users.d")
    os.mkdir(udir, 0o755)
    operator, usersd, envfile = (os.path.join(udir, "00-operator.yaml"), os.path.join(udir, "99-extra-users-config.yaml"),
                                 os.path.join(work, "env"))
    usersd_tmp = usersd + ".tmp"  # not *.yaml: the server does not read it
    with open(operator, "w") as f:
        yaml.safe_dump({"users": {"default": {"no_password": True, "networks": {"ip": "::/0"}, "profile": "default", "quota": "default"}}}, f)
    os.chmod(operator, 0o644)

    def write(users):
        with open(usersd_tmp, "w") as f:
            yaml.safe_dump({"users": {"default": users["default"]}}, f, sort_keys=True)
        os.chmod(usersd_tmp, 0o644)
        os.replace(usersd_tmp, usersd)  # atomic: the server sees the old file or the whole new one
    write(open_users)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"{DEFAULT_PW[0]}={hashlib.sha256(pw.encode()).hexdigest()}\n{DEFAULT_OPEN_VAR}={hashlib.sha256(b'').hexdigest()}\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
    port = free_port()
    name = f"ch-default-test-{port}"
    run = ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "--env-file", envfile,
           "-v", f"{udir}:/etc/clickhouse-server/users.d:ro", IMAGE]

    def inside(sql, *flags, password=None):
        pwf = [f"--password={password}"] if password is not None else []
        p = subprocess.run(["docker", "exec", name, "clickhouse-client", *pwf, *flags, "-q", sql], capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:120])

    def uptime(*flags, password=None):
        """uptime() in seconds, or None when the query failed: inside() returns an error CODE as its
        second item then, and int() of that is not an uptime (the 0 -> 516 -> 5 of a failed run)."""
        ok, out = inside("SELECT uptime()", *flags, password=password)
        return int(out) if ok and out.isdigit() else None

    def closed_effective():
        # the CLOSED state, seen from both sides: the network is refused AND the right password answers
        # inside. A half-applied reload satisfies one of these, never both.
        return (ch(port, "SELECT 1")[0] is False
                and inside("SELECT currentUser()", "--user", "default", "--host", "127.0.0.1", password=pw) == (True, "default"))

    def settle(pred):
        for _ in range(40):  # ClickHouse reloads users.d on its own; no restart, no SYSTEM RELOAD
            if pred():
                return True
            time.sleep(1)
        return False
    try:
        # CONTROL: the same users config without @replace next to the operator's `default` is two
        # password kinds on one user, and the server does not start.
        bad = {"users": {"default": {k: v for k, v in open_users["default"].items() if k != "@replace"}}}
        with open(usersd, "w") as f:
            yaml.safe_dump(bad, f, sort_keys=True)
        os.chmod(usersd, 0o644)
        subprocess.run(run, check=True, capture_output=True)
        time.sleep(8)
        st = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True).stdout.strip()
        check(st == "false" and ch(port, "SELECT 1")[0] is False, "[default] CONTROL without @replace, beside the operator's no_password default: the server does not start")
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        write(open_users)
        subprocess.run(run, check=True, capture_output=True)
        if not wait_ready(port):
            return check(False, "[default] ClickHouse answered")
        started = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", name], capture_output=True, text=True).stdout.strip()
        up0 = uptime("--user", "default")
        # OPEN
        check(ch(port, "SELECT currentUser()") == (True, "default"), "[default] OPEN: an empty password is answered over the network")
        ok, code = ch(port, "SELECT 1", "default", "x")
        check(not ok and code in ("516", "194"), f"[default] OPEN: a non-empty password is refused ({code})")
        check(inside("SELECT currentUser()", "--user", "default", password="") == (True, "default"), "[default] OPEN: in the pod, default answers with no password")
        check(ch(port, "SHOW GRANTS") == (True, "GRANT ALL ON *.* TO default WITH GRANT OPTION"), "[default] OPEN: SHOW GRANTS is ALL with GRANT OPTION")
        ip = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name], capture_output=True, text=True).stdout.strip()
        p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "clickhouse-client", IMAGE, "--host", ip, "--user", "default", "-q", "SELECT 1"], capture_output=True, text=True)
        check(p.returncode == 0, "[default] OPEN: another container (another address) is answered, as today")
        # FLIP to CLOSED: users.d rewritten in place.
        write(closed_users)
        check(settle(closed_effective), "[default] the flip to CLOSED took effect without a restart")
        ok, code = ch(port, "SELECT 1", "default", "")
        check(not ok, f"[default] CLOSED: an empty password is refused over the network ({code})")
        ok, code = ch(port, "SELECT 1", "default", pw)
        check(not ok, f"[default] CLOSED: even the right password is refused over the network, which is not localhost ({code})")
        p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "clickhouse-client", IMAGE, "--host", ip, "--user", "default", f"--password={pw}", "-q", "SELECT 1"], capture_output=True, text=True)
        check(p.returncode != 0, "[default] CLOSED: another container with the right password is refused")
        for host in ("127.0.0.1", "::1"):
            check(inside("SELECT currentUser()", "--user", "default", "--host", host, password=pw) == (True, "default"), f"[default] CLOSED: the right password over {host} logs in")
            ok, code = inside("SELECT 1", "--user", "default", "--host", host, password="not-" + pw)
            check(not ok, f"[default] CLOSED: a wrong password over {host} is refused ({code})")
            ok, code = inside("SELECT 1", "--user", "default", "--host", host)
            check(not ok, f"[default] CLOSED: no password over {host} is refused ({code})")
        ok, out = inside("SHOW GRANTS", "--user", "default", password=pw)
        check((ok, out) == (True, "GRANT ALL ON *.* TO default"), "[default] CLOSED: SHOW GRANTS is exactly GRANT ALL ON *.* TO default, no GRANT OPTION")
        check(inside("SELECT sum(grant_option) FROM system.grants WHERE user_name = 'default'", "--user", "default", password=pw) == (True, "0"),
              "[default] CLOSED: no grant has grant_option")
        check(inside("CREATE TABLE default.dflt (x UInt8) ENGINE = Memory", "--user", "default", password=pw)[0]
              and inside("DROP TABLE default.dflt", "--user", "default", password=pw)[0], "[default] CLOSED: ALL still creates and drops a table")
        up1 = uptime("--user", "default", password=pw)
        # FLIP BACK
        write(open_users)
        check(settle(lambda: ch(port, "SELECT 1") == (True, "1")), "[default] the flip back to OPEN took effect without a restart")
        up2 = uptime("--user", "default")
        started2 = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", name], capture_output=True, text=True).stdout.strip()
        check(None not in (up0, up1, up2) and started == started2 and up0 <= up1 <= up2,
              f"[default] two flips, no restart: same StartedAt, uptime {up0} -> {up1} -> {up2} (None = the query failed)")
    finally:
        if len(failures) > failures_before:  # the evidence a red run needs: what the server itself said
            log = server_log(name)
            print(f"--- [default] server error log ({'unreadable' if log is None else f'{len(log)} lines'}), last 60:")
            print("\n".join((log or [])[-60:]))
            print("--- [default] docker logs, last 30:")
            print("\n".join(subprocess.run(["docker", "logs", "--tail", "30", name], capture_output=True, text=True).stderr.splitlines()))
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        for p_ in (operator, usersd, usersd_tmp, envfile):
            if os.path.exists(p_):
                os.unlink(p_)
        os.rmdir(udir)
        os.rmdir(work)


def reset_collector_tables(port, only=None):
    """Since 0.1.87 the startup scripts create the seven collector tables (with the dedup window) and, because they exist, the three billing
    views on the metric tables at the FIRST start. The access checks below were written for a server with none of that: they make their own
    one-column stand-ins or fixture tables. Put the server back in that state: drop the views, then the tables. tests/otel-dedup-window-docker.py
    holds the tables themselves; tests/billing-views-docker.py holds the views."""
    for v in ("showback.mv_otel_usage_gauge", "showback.mv_otel_usage_sum", "cmp.mv_otel_health"):
        ch(port, f"DROP VIEW IF EXISTS {v} SYNC")
    for t in only or ("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
                      "otel_metrics_exponential_histogram", "otel_metrics_summary"):
        ch(port, f"DROP TABLE IF EXISTS default.{t} SYNC")


ROOT_DIR = [None]


def check_published_refused(port, pws):
    """0.1.112: every password clickstack publishes as a default (read from the vendored archive now, no literal here) is refused for app,
    otelcollector and default, and each one's generated password works. `default` is OPEN on this server, so it answers the empty
    password and refuses the published ones."""
    pub = published_secrets(ROOT_DIR[0] / CHART)
    words = {k: v for k, v in pub.items() if k != "HYPERDX_API_KEY"}
    check(len(words) >= 3, f"the vendored clickstack publishes {len(words)} default passwords ({', '.join(sorted(words))})")
    for user in ("app", "otelcollector", "default"):
        for key, value in sorted(words.items()):
            ok, out = ch(port, "SELECT currentUser()", user, value)
            check(not ok, f"[ch] {user}: upstream's published {key} is refused ({out if not ok else 'ACCEPTED'})")
    for user in ("app", "otelcollector"):
        check(ch(port, "SELECT currentUser()", user, pws[user]) == (True, user), f"[ch] {user}: its generated password works")
        check(ch(port, "SELECT currentUser()", user, "")[0] is False, f"[ch] {user}: the empty password is refused")
    check(ch(port, "SELECT currentUser()", "default", "") == (True, "default"), "[ch] default (OPEN on this server): the empty password works")
    # app keeps the grants it had: it reads default.* and shows everything. otelcollector (0.1.138) has rights per table.
    check(ch(port, "SELECT count() FROM default.otel_logs", "app", pws["app"])[0], "[ch] app reads default.otel_logs")
    check(ch(port, "INSERT INTO default.otel_logs (Timestamp, Body) VALUES (now(), 'x')", "app", pws["app"])[0] is False, "[ch] app cannot insert")
    check(ch(port, "INSERT INTO default.otel_logs (Timestamp, Body) VALUES (now(), 'x')", "otelcollector", pws["otelcollector"])[0],
          "[ch] otelcollector inserts into default.otel_logs")
    refused = ch(port, "CREATE TABLE default.not_on_the_list (x UInt8) ENGINE = MergeTree ORDER BY x", "otelcollector", pws["otelcollector"])
    check(refused == (False, "497"), f"[ch] otelcollector cannot create another table in default ({refused[1]})")
    for g, allowed in ([(f"{p} ON default.{t}", True) for t in OTEL_TABLES for p in ("SELECT", "INSERT", "CREATE TABLE")]
                       + [("CREATE VIEW ON default.otel_traces_trace_id_ts_mv", True), ("INSERT ON default.krateo_audit_worm", False),
                          ("INSERT ON default.krateo_audit_seal", False), ("SELECT ON default.krateo_audit_worm", False),
                          ("INSERT ON default.*", False), ("CREATE TABLE ON default.*", False), ("DROP TABLE ON default.otel_logs", False)]):
        check(ch(port, f"CHECK GRANT {g}", "otelcollector", pws["otelcollector"]) == (True, "1" if allowed else "0"),
              f"[ch] otelcollector: CHECK GRANT {g} = {int(allowed)}")


def check_report_collector_views(port, ddl_pw):
    """0.1.138: the step report-collector-user-views. A view that names otelcollector as its DEFINER ends the run red with the view's name and is left as
    it is; a view without one is not reported. Runs on the schema as the Job made it, with the chart's own trace-id view, and puts the view back."""
    view, step = "otel_traces_trace_id_ts_mv", "report-collector-user-views"
    definition = lambda: ch(port, f"SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = '{view}'")[1]
    seen_by_ddl = ch(port, f"SELECT count() FROM system.tables WHERE database = 'default' AND name = '{view}'", "chart_ddl", ddl_pw)
    check(seen_by_ddl == (True, "1"), f"[ch] chart_ddl sees {view} in system.tables ({seen_by_ddl[1]})")
    check(ch(port, "CHECK GRANT SHOW TABLES ON default.krateo_audit_worm_mv", "chart_ddl", ddl_pw) == (True, "1"),
          "[ch] chart_ddl may read the definition of krateo_audit_worm_mv")
    rc, log = apply_again()
    check("DEFINER" not in definition() and rc == 0 and step not in log, f"[ch] {view} as the chart makes it names no definer: nothing is reported, exit {rc}")
    ok, out = ch(port, f"ALTER TABLE default.{view} MODIFY SQL SECURITY DEFINER DEFINER = otelcollector")
    named = definition()
    check(ok and "DEFINER = otelcollector" in named, f"[ch] (control) the view now names otelcollector ({out})")
    rc, log = apply_again()
    last = [l for l in log.splitlines() if "last answer for step" in l and step in l]
    check(rc == 1 and len(last) == 1 and f"view default.{view}" in last[0] and log.count("schema: FAILED step") == 1,
          f"[ch] the run ends with 1 and names the view, and no other step fails (exit {rc}, {last})")
    check(definition() == named, "[ch] the step changed nothing: the view is as it was")
    ch(port, f"DROP VIEW default.{view} SYNC")
    rc, log = apply_again()
    check(rc == 0 and step not in log and "DEFINER" not in definition() and "CREATE MATERIALIZED VIEW" in definition(),
          f"[ch] made again by the chart, the view names no definer and the run is green (exit {rc})")


def check_audit_export_users(port, pws):
    """0.1.113: the evidence export's independent check. audit_exporter writes krateo_audit_export and only reads krateo_audit_export_verify;
    audit_export_verifier reads the export table and writes only the verify table; audit_export_reader reads the export table and nothing else.
    None of the three can ALTER, DELETE, DROP or TRUNCATE; backup can BACKUP both tables."""
    refused = lambda r: r[0] is False and r[1] in ("497", "164")
    exporter, verifier, reader = [(u, pws[u]) for u in ("audit_exporter", "audit_export_verifier", "audit_export_reader")]
    ddl = "(seal_seq UInt64, note String) ENGINE = MergeTree ORDER BY seal_seq"
    for t in ("krateo_audit", "krateo_audit_worm"):
        check(ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} {ddl}")[0], f"[ch] (setup) default.{t} exists, so a refusal below is ACCESS_DENIED")
    check(ch(port, f"CREATE TABLE IF NOT EXISTS default.krateo_audit_export {ddl}", *exporter)[0], "[ch] audit_exporter creates krateo_audit_export")
    check(ch(port, "INSERT INTO default.krateo_audit_export VALUES (7, 'o')", *exporter)[0], "[ch] audit_exporter inserts into krateo_audit_export")
    check(ch(port, f"CREATE TABLE IF NOT EXISTS default.krateo_audit_export_verify {ddl}", *verifier)[0], "[ch] audit_export_verifier creates krateo_audit_export_verify")
    check(ch(port, "INSERT INTO default.krateo_audit_export_verify VALUES (7, 'v')", *verifier)[0], "[ch] audit_export_verifier inserts into krateo_audit_export_verify")
    check(ch(port, "SELECT count() FROM default.krateo_audit_export", *verifier)[0], "[ch] audit_export_verifier reads krateo_audit_export")
    check(ch(port, "SELECT count() FROM default.krateo_audit_export_verify", *exporter)[0], "[ch] audit_exporter reads krateo_audit_export_verify")
    check(ch(port, "SELECT count() FROM default.krateo_audit_export", *reader) == ch(port, "SELECT count() FROM default.krateo_audit_export", *verifier),
          "[ch] audit_export_reader reads krateo_audit_export (the same rows as the verifier)")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export_verify VALUES (9, 'x')", *exporter)), "[ch] audit_exporter cannot insert into krateo_audit_export_verify")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export VALUES (9, 'x')", *verifier)), "[ch] audit_export_verifier cannot insert into krateo_audit_export")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export VALUES (9, 'x')", *reader)), "[ch] audit_export_reader cannot insert into krateo_audit_export")
    check(refused(ch(port, "INSERT INTO default.krateo_audit_export_verify VALUES (9, 'x')", *reader)), "[ch] audit_export_reader cannot insert into krateo_audit_export_verify")
    for t in ("krateo_audit", "krateo_audit_worm", "krateo_audit_export_verify"):
        check(refused(ch(port, f"SELECT count() FROM default.{t}", *reader)), f"[ch] audit_export_reader cannot read {t}")
    for t in ("krateo_audit", "krateo_audit_worm"):
        check(refused(ch(port, f"SELECT count() FROM default.{t}", *verifier)), f"[ch] audit_export_verifier cannot read {t}")
    for who, cred in (("audit_exporter", exporter), ("audit_export_verifier", verifier), ("audit_export_reader", reader)):
        for t in ("krateo_audit_export", "krateo_audit_export_verify"):
            for what, sql in (("TRUNCATE", f"TRUNCATE TABLE default.{t}"), ("ALTER DELETE", f"ALTER TABLE default.{t} DELETE WHERE 1"),
                              ("ALTER ADD COLUMN", f"ALTER TABLE default.{t} ADD COLUMN z UInt8"), ("DROP", f"DROP TABLE default.{t}")):
                check(refused(ch(port, sql, *cred)), f"[ch] {who} cannot {what} {t}")
    check(refused(ch(port, "CREATE TABLE default.krateo_audit_elsewhere (x UInt8) ENGINE = MergeTree ORDER BY x", *reader)), "[ch] audit_export_reader cannot create another table")
    check(refused(ch(port, "CREATE TABLE default.krateo_audit_elsewhere (x UInt8) ENGINE = MergeTree ORDER BY x", *verifier)), "[ch] audit_export_verifier cannot create another table")
    for t in ("krateo_audit_export", "krateo_audit_export_verify"):
        check(ch(port, f"CHECK GRANT BACKUP ON default.{t}", "backup", pws["backup"]) == (True, "1"), f"[ch] backup: CHECK GRANT BACKUP ON {t} = 1")


def check_backup_user(port, k):
    """backup (0.1.112): BACKUP and SELECT on showback.* and four audit tables, READ and WRITE on S3, SELECT on system.backups, and nothing
    else: it cannot write, alter, drop or create, cannot read otel_logs or any other table, and cannot BACKUP another table. The grant is valid
    while showback does not exist (the schema Job makes the audit tables, showback comes from its own component)."""
    u = "backup"
    for g, allowed in (("BACKUP ON default.krateo_audit", True), ("BACKUP ON default.krateo_audit_seal", True), ("BACKUP ON default.krateo_audit_worm", True),
                       ("BACKUP ON default.krateo_audit_checkpoint", True), ("SELECT ON default.krateo_audit", True), ("SELECT ON default.krateo_audit_worm", True),
                       ("BACKUP ON showback.usage_records", True), ("SELECT ON showback.usage_records", True),
                       ("READ ON S3", True), ("WRITE ON S3", True), ("SELECT ON system.backups", True),
                       # the other audit tables, and every other table
                       ("BACKUP ON default.krateo_audit_signer_state", False),
                       ("SELECT ON default.krateo_audit_signer_state", False),
                       ("SELECT ON default.krateo_audit_export", True), ("BACKUP ON default.krateo_audit_export", True),
                       ("SELECT ON default.krateo_audit_export_verify", True), ("BACKUP ON default.krateo_audit_export_verify", True),
                       ("BACKUP ON default.otel_logs", False), ("SELECT ON default.otel_logs", False), ("SELECT ON default.otel_traces", False),
                       ("BACKUP ON default.krateo_slo_daily", False), ("SELECT ON cmp.health_records", False), ("BACKUP ON cmp.health_records", False),
                       ("SELECT ON system.query_log", False), ("BACKUP ON system.backups", False),
                       ("INSERT ON system.backups", False), ("SELECT ON *.*", False), ("BACKUP ON *.*", False), ("SELECT ON default.*", False),
                       # no write of any kind
                       *[(f"{p} ON {t}", False) for t in ("default.krateo_audit", "default.krateo_audit_seal", "default.krateo_audit_worm",
                                                          "default.krateo_audit_checkpoint", "default.krateo_audit_export", "default.krateo_audit_export_verify",
                                                          "showback.usage_records")
                         for p in ("INSERT", "ALTER", "ALTER DELETE", "ALTER UPDATE", "DROP TABLE", "TRUNCATE", "CREATE TABLE", "OPTIMIZE")],
                       ("CREATE DATABASE ON showback.*", False), ("DROP DATABASE ON showback.*", False)):
        check(ch(port, f"CHECK GRANT {g}", u, k) == (True, "1" if allowed else "0"), f"[ch] {u}: CHECK GRANT {g} = {int(allowed)}")
    for sql, what in (("SELECT count() FROM default.otel_logs", "read otel_logs"), ("SELECT count() FROM system.query_log", "read system.query_log"),
                      ("INSERT INTO default.krateo_audit VALUES (1)", "INSERT into krateo_audit"),
                      ("ALTER TABLE default.krateo_audit DELETE WHERE 1", "ALTER DELETE on krateo_audit"),
                      ("DROP TABLE default.krateo_audit", "DROP krateo_audit"), ("TRUNCATE TABLE default.krateo_audit", "TRUNCATE krateo_audit"),
                      ("CREATE TABLE default.backup_elsewhere (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE"),
                      ("BACKUP TABLE default.otel_logs TO Null", "BACKUP another table (otel_logs)"),
                      ("BACKUP TABLE default.krateo_audit_signer_state TO Null", "BACKUP krateo_audit_signer_state"),
                      ("BACKUP DATABASE default TO Null", "BACKUP the whole default database")):
        got = ch(port, sql, u, k)
        check(got[0] is False and got[1] in ("497", "164"), f"[ch] {u}: refused ({got[1]}): {what}")
    ok = ch(port, "SELECT count() FROM system.backups", u, k)
    check(ok[0], f"[ch] {u}: reads system.backups ({ok[1]})")
    # What the profile does to a BACKUP: asked of the server, printed as a finding, not asserted (the destination here is Null, a
    # backup of a few rows ends in milliseconds, and whether max_execution_time bounds the BACKUP of a large table needs one that
    # runs for seconds). A statement the grants refuse is a failure above; here only an unexpected server error is shown.
    r = ch(port, "BACKUP TABLE default.krateo_audit TO Null SETTINGS max_execution_time=0.001", u, k)
    print(f"FINDING backup (sync, max_execution_time=0.001): {r} (159 = TIMEOUT_EXCEEDED)", flush=True)
    r = ch(port, "BACKUP TABLE default.krateo_audit TO Null ASYNC SETTINGS max_execution_time=0.001", u, k)
    print(f"FINDING backup (ASYNC, max_execution_time=0.001): {r}", flush=True)
    if r[0] and "\t" in r[1]:
        time.sleep(3)
        bid = r[1].split("\t")[0]
        q2 = "SELECT status, substring(error, 1, 160) FROM system.backups WHERE id = '" + bid + "' FORMAT TSV"
        print(f"FINDING backup (that ASYNC backup, 3 s later, status and error): {ch(port, q2, u, k)}", flush=True)
    # 0.1.113: eight queries at a time, constant. An async BACKUP and three parallel queries (the job's polls and counts, two sets overlapping)
    # must not meet TOO_MANY_SIMULTANEOUS_QUERIES (202); the ninth running at once does, and the limit cannot be raised.
    import concurrent.futures as cf
    ch(port, "BACKUP TABLE default.krateo_audit TO Null ASYNC", u, k)
    with cf.ThreadPoolExecutor(8) as ex:
        three = list(ex.map(lambda _: ch(port, "SELECT sleep(2)", u, k), range(3)))
    check(all(r[0] for r in three), f"[ch] {u}: an async BACKUP and three parallel queries are not refused ({three})")
    with cf.ThreadPoolExecutor(12) as ex:
        nine = list(ex.map(lambda _: ch(port, "SELECT sleep(2)", u, k), range(12)))
    ok_n = sum(1 for r in nine if r[0])
    check(ok_n == 8 and all(r == (False, "202") for r in nine if not r[0]),
          f"[ch] {u}: of 12 queries at once, 8 run and the rest are refused with 202 ({ok_n} ran, {[r for r in nine if not r[0]][:2]})")
    check(ch(port, "SELECT 1 SETTINGS max_concurrent_queries_for_user = 9", u, k)[0] is False, f"[ch] {u}: the concurrency limit cannot be raised")
    check(ch(port, "SELECT getSetting('max_execution_time')", u, k) == (True, "21600"), f"[ch] {u}: max_execution_time 21600")
    check(ch(port, "SELECT getSetting('max_execution_time')", u, k) == (True, "21600")
          and ch(port, "SELECT 1 SETTINGS max_execution_time=21601", u, k)[0] is False, f"[ch] {u}: max_execution_time cannot be raised above 6 h")


def check_assistants_login(port, pws, usersd):
    """0.1.119: the assistants' login (mcp_reader) reads telemetry only. On the real server, with its own password and the per-query
    readonly=1 clickhouse-mcp-server sends: it reads logs, traces and the three metric tables, and is refused (497, ACCESS_DENIED) on the audit
    record; control: analyst reads the same audit table, so the refusal is the grant and not a missing table."""
    for t in ("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram", "krateo_audit"):
        ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} (x UInt8) ENGINE = MergeTree ORDER BY x")  # a stand-in only where a table is missing
    k = pws["mcp_reader"]
    for t in ("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"):
        ok, out = ch(port, f"SELECT count() FROM default.{t} SETTINGS readonly=1", "mcp_reader", k)
        check(ok, f"[ch] mcp_reader reads {t} with readonly=1 ({out[:60]})")
    for sql in ("SELECT count() FROM default.krateo_audit SETTINGS readonly=1", "SELECT * FROM default.krateo_audit LIMIT 1"):
        check(ch(port, sql, "mcp_reader", k) == (False, "497"), f"[ch] mcp_reader is refused: {sql.split(' FROM ')[1][:40]} (497)")
    ok, out = ch(port, "SHOW GRANTS", "mcp_reader", k)
    check(ok and "krateo_audit" not in out, "[ch] mcp_reader: SHOW GRANTS names no audit table")
    ok, out = ch(port, "SELECT count() FROM default.krateo_audit", "analyst", pws["analyst"])
    check(ok, f"[ch] control: analyst reads krateo_audit ({out[:60]})")
    check_assistants_open_session(port, pws, usersd)


def portal_get(port, user, key, sql, **params):
    """One statement the way snowplow sends it: HTTP GET, the statement in the URL, the login in the headers. Returns (status, body);
    an answer that the server breaks off (no final chunk) comes back as far as it arrived."""
    import http.client
    import urllib.parse
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, **params})
    req = urllib.request.Request(url, method="GET", headers={"X-ClickHouse-User": user, "X-ClickHouse-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            try:
                return r.status, r.read().decode(errors="replace")
            except http.client.IncompleteRead as e:
                return r.status, e.partial.decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def check_portal_wait_end(port, pws):
    """0.1.120: snowplow_reader (the portal's login) holds an answer back until the query has finished. A query that the time limit stops AFTER
    its first bytes were sent is a clean 408 with no data for this login (the control: the SAME login with both settings turned off in the URL
    gives the old answer, HTTP 200 and a JSON body that breaks off, then the exception). A 200-row answer and one larger than the 4 MiB
    buffer (held in a temporary file) come back whole; another profile's login is not changed."""
    k = pws["snowplow_reader"]
    check(ch(port, "SELECT toUInt8(getSetting('http_wait_end_of_query')), getSetting('http_response_buffer_size')", "snowplow_reader", k)
          == (True, "1\t4194304"), "[ch] snowplow_reader: http_wait_end_of_query 1, http_response_buffer_size 4194304")
    check(ch(port, "SELECT toUInt8(getSetting('http_wait_end_of_query')), getSetting('http_response_buffer_size')", "sse_proxy", pws["sse_proxy"])
          == (True, "0\t0"), "[ch] control: sse_proxy keeps the defaults (0, 0)")
    # About 2 MB leave at once (more than the 1 MiB the server writes before it sends the first bytes), then one row a second until the
    # 3 s limit. `if(number >= 10, sleep(1), 0)` sleeps per row because max_block_size is 1.
    slow = ("SELECT repeat('x', 200000) AS pad, number AS n, if(number >= 10, sleep(1), 0) AS s FROM numbers(40) "
            "SETTINGS max_block_size = 1 FORMAT JSON")
    st, body = portal_get(port, "snowplow_reader", k, slow, max_execution_time=3)
    check(st == 408 and "Code: 159" in body and '"data"' not in body,
          f"[ch] snowplow_reader: a query stopped by its time limit after its first bytes is a clean 408 with no data (status {st}, {len(body)} bytes)")
    st, body = portal_get(port, "snowplow_reader", k, slow, max_execution_time=3, http_wait_end_of_query=0, http_response_buffer_size=0)

    def whole(b):
        try:
            json.loads(b)
            return True
        except ValueError:
            return False
    check(st == 200 and not whole(body) and len(body) > 1024 ** 2 and '"data"' in body,
          f"[ch] control: the same login with both settings off in the URL gives a 200 whose body breaks off ({st}, whole JSON {whole(body)}, {len(body)} bytes)")
    # The profile's own limit, no URL parameter: 9 s (snowplow's page step waits 10), so the same slow query ends in a clean 408 after 9 to 10 s;
    # and the constraint holds the number: a URL parameter asking for 15 is refused (Code 452, SETTING_CONSTRAINT_VIOLATION).
    t0 = time.time()
    st, body = portal_get(port, "snowplow_reader", k, slow)
    took = time.time() - t0
    check(st == 408 and "Code: 159" in body and '"data"' not in body and 8.5 <= took <= 10.0,
          f"[ch] snowplow_reader: the profile's own limit stops a slow query at 9 s with a clean 408 (status {st}, {took:.1f} s)")
    st, body = portal_get(port, "snowplow_reader", k, "SELECT 1", max_execution_time=15)
    check(st != 200 and "452" in body, f"[ch] snowplow_reader: a URL parameter max_execution_time=15 is refused by the constraint (status {st})")
    st, body = portal_get(port, "snowplow_reader", k, "SELECT number, repeat('y', 600) AS pad FROM numbers(200) FORMAT JSON")
    check(st == 200 and whole(body) and len(json.loads(body)["data"]) == 200, f"[ch] snowplow_reader: a 200-row answer comes back whole ({st}, {len(body)} bytes)")
    st, body = portal_get(port, "snowplow_reader", k, "SELECT number, repeat('z', 1000) AS pad FROM numbers(6000) FORMAT JSON")
    check(st == 200 and whole(body) and len(json.loads(body)["data"]) == 6000 and len(body) > 4 * 1024 ** 2,
          f"[ch] snowplow_reader: an answer over the 4 MiB buffer (held in a temporary file) comes back whole ({st}, {len(body)} bytes)")


def check_assistants_open_session(port, pws, usersd):
    """An OPEN connection follows a changed grant: users.d is reloaded while the server runs, and a kept-alive HTTP connection, which is what
    clickhouse-mcp-server's client holds, gets the new rights with its next query (every request is authenticated again), like a new login.
    The test widens mcp_reader's statement by one table, asks over the open connection (the control), puts the chart's own statement back and
    asks again over the SAME connection."""
    import http.client
    k = pws["mcp_reader"]
    orig = open(usersd).read()
    chart = yaml.safe_load(orig)
    wide = copy.deepcopy(chart)
    g = wide["users"]["mcp_reader"]["grants"]
    g[0]["query"] = " ".join(str(g[0]["query"]).split()) + ", SELECT ON default.krateo_audit"

    def write(doc):
        with open(usersd, "w") as f:  # in place: a single-file bind mount pins the inode
            yaml.safe_dump(doc, f, sort_keys=True)

    def settle(pred):
        for _ in range(40):
            if pred():
                return True
            time.sleep(1)
        return False
    sql = "SELECT count() FROM default.krateo_audit"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    hdr = {"X-ClickHouse-User": "mcp_reader", "X-ClickHouse-Key": k}

    def ask(q=sql):
        """The answer and the local port: the same port twice is the same connection."""
        try:
            conn.request("POST", "/?readonly=1", body=q, headers=hdr)
            local = conn.sock.getsockname()[1] if conn.sock else None  # free-ports: ok (the local port of a client connection, not a port handed to another program)
            r = conn.getresponse()
            body = r.read().decode(errors="replace")
        except Exception as e:  # a connection the server closed
            return f"error {type(e).__name__}", None
        m = re.search(r"Code: (\d+)", body)
        return (f"refused {m.group(1)}" if r.status != 200 and m else ("answered" if r.status == 200 else f"status {r.status}")), local
    try:
        write(wide)
        check(settle(lambda: ch(port, sql, "mcp_reader", k)[0]), "[ch] (control) with one more table in the statement mcp_reader reads it")
        before = ask()
        check(before[0] == "answered", f"[ch] (control) the open connection reads it too ({before[0]})")
        write(chart)
        # `SELECT 1` once a second keeps the open connection from being closed as idle while the server reloads
        check(settle(lambda: ask("SELECT 1")[0] == "answered" and ch(port, sql, "mcp_reader", k) == (False, "497")),
              "[ch] the chart's own statement is back without a restart: a new login is refused (497)")
        after = ask()
        check(after[0] == "refused 497", f"[ch] the open connection is refused with its next query ({after[0]})")
        check(before[1] is not None and before[1] == after[1], "[ch] both answers came over the same connection")
    finally:
        conn.close()
        with open(usersd, "w") as f:
            f.write(orig)
        settle(lambda: ch(port, sql, "mcp_reader", k) == (False, "497"))  # later checks read SHOW GRANTS: wait for the chart's statement


def check_clickhouse(euc, schema_data):
    pws = all_passwords()  # `default`'s is read only by CLOSED; this server is OPEN
    work = tempfile.mkdtemp(prefix="ch-users-")
    os.chmod(work, 0o700)
    usersd, envfile = os.path.join(work, "99-extra-users-config.yaml"), os.path.join(work, "env")
    with open(usersd, "w") as f:
        yaml.safe_dump(euc, f, sort_keys=True)  # the operator writes this map with its keys sorted
    os.chmod(usersd, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(env_file_lines(pws)) + "\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
    port = free_port()
    name = f"ch-users-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "--env-file", envfile,
                    "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro", IMAGE],
                   check=True, capture_output=True)
    CONTAINER[0] = name
    try:
        if not wait_ready(port):
            return check(False, "ClickHouse answered")
        SCHEMA.update(data=schema_data, name=name, pw=pws["chart_ddl"], pw_page=pws.get("page_ddl"))
        SCHEMA["rc"] = apply_again()[0]  # the schema Job, as the first thing that runs against a new server
        check_report_collector_views(port, pws["chart_ddl"])
        reset_collector_tables(port)
        check_usage_collector(port, name, pws["usage_collector"])
        check_chlog_writer(port, pws["chlog-writer"])
        check_gateway_writer(port, pws["gateway-writer"])
        check_analyst_contract(port, name, pws["analyst"])
        check_showback_app(port, pws["showback_app"])
        check_audit_immutability(port, pws)
        check_audit_export_users(port, pws)
        check_assistants_login(port, pws, usersd)
        check_portal_wait_end(port, pws)
        check_backup_user(port, pws["backup"])
        check_published_refused(port, pws)
        # upstream's app and otelcollector log in with the password in the rendered config.
        show_grants_all(port, {**{u: k for u, k in pws.items() if u != "default"}, "default": ""})
        for user, (var, sec, prof, objects) in USERS.items():
            k = pws[user]
            check(ch(port, "SELECT currentUser()", user, k) == (True, user), f"[ch] {user}: logs in")
            check(ch(port, "SELECT 1", user, "wrong")[0] is False, f"[ch] {user}: a wrong password is refused")
            ro = str((PROFILES.get(prof) or {}).get("readonly", 0))
            check(ch(port, "SELECT getSetting('readonly')", user, k) == (True, ro), f"[ch] {user}: readonly={ro}")
            ok, out = ch(port, "SHOW GRANTS", user, k)
            # READ, WRITE ON S3 prints as `GRANT S3 ON *.*` on this server
            want = sorted((f"GRANT S3 ON *.* TO {q(user)}" if o == "S3" else f"GRANT {', '.join(sorted(privset(p)))} ON {o} TO {q(user)}") for o, p in objects.items())
            got = sorted(re.sub(r"^GRANT (.+?) ON ", lambda m: "GRANT " + ", ".join(sorted(privset(m.group(1)))) + " ON ", l)
                         for l in out.splitlines()) if ok else [out]
            check(got == want, f"[ch] {user}: SHOW GRANTS is one line per granted object ({len(want)})")
            for g, allowed in (("INSERT ON default.krateo_audit_seal", user == "audit_sealer"),
                               ("INSERT ON default.krateo_audit_worm", user == "audit_sealer"),
                               ("INSERT ON default.krateo_audit_checkpoint", user == "audit_sealer"),
                               ("INSERT ON default.krateo_audit_signer_state", user == "audit_sealer"),
                               ("INSERT ON default.krateo_audit_export", user == "audit_exporter"),
                               ("SELECT ON default.krateo_audit_checkpoint", user in ("audit_sealer", "audit_verifier", "audit_exporter", "backup")),
                               ("SELECT ON default.krateo_audit_export", user in ("audit_verifier", "audit_exporter", "audit_export_verifier", "audit_export_reader", "backup")),
                               ("SELECT ON default.krateo_audit_export_verify", user in ("audit_exporter", "audit_export_verifier", "backup")),
                               ("INSERT ON default.krateo_audit_export_verify", user == "audit_export_verifier"),
                               ("ALTER DELETE ON default.krateo_audit_export_verify", False),
                               ("DROP TABLE ON default.krateo_audit_export_verify", False),
                               ("TRUNCATE ON default.krateo_audit_export_verify", False),
                               ("ALTER DELETE ON default.krateo_audit_checkpoint", False),
                               ("ALTER DELETE ON default.krateo_audit_export", False),
                               ("DROP TABLE ON default.krateo_audit_checkpoint", False),
                               ("DROP TABLE ON default.krateo_audit_export", False),
                               ("TRUNCATE ON default.krateo_audit_checkpoint", False),
                               ("TRUNCATE ON default.krateo_audit_export", False),
                               ("ALTER DELETE ON default.krateo_audit", False),
                               ("ALTER DELETE ON default.krateo_audit_worm", False),
                               ("DROP TABLE ON default.krateo_audit_seal", False),
                               ("SELECT ON system.query_log", False)):
                check(ch(port, f"CHECK GRANT {g}", user, k) == (True, "1" if allowed else "0"),
                      f"[ch] {user}: CHECK GRANT {g} = {int(allowed)}")
        k = pws["chops"]
        for g, allowed in (("ALTER DELETE ON default.otel_logs", True), ("ALTER MATERIALIZE TTL ON default.otel_metrics_sum", True),
                           ("SELECT ON default.otel_logs", False), ("INSERT ON default.otel_logs", False),
                           ("ALTER DELETE ON default.krateo_slo_daily", False)):
            check(ch(port, f"CHECK GRANT {g}", "chops", k) == (True, "1" if allowed else "0"),
                  f"[ch] chops: CHECK GRANT {g} = {int(allowed)} (docs/clickhouse-disk-full.md)")
        # audit_comparer: reads the source, the copy and the seal table, in the read-only profile, and writes nothing anywhere.
        k = pws["audit_comparer"]
        for g, allowed in (("SELECT ON default.krateo_audit", True), ("SELECT ON default.krateo_audit_worm", True), ("SELECT ON default.krateo_audit_seal", True),
                           ("SELECT ON default.krateo_audit_checkpoint", False), ("SELECT ON default.krateo_audit_export", False),
                           ("INSERT ON default.krateo_audit", False), ("INSERT ON default.krateo_audit_worm", False), ("INSERT ON default.krateo_audit_seal", False),
                           ("ALTER UPDATE ON default.krateo_audit", False), ("ALTER DELETE ON default.krateo_audit", False), ("ALTER DELETE ON default.krateo_audit_worm", False),
                           ("CREATE TABLE ON default.krateo_audit_compare", False), ("DROP TABLE ON default.krateo_audit", False), ("TRUNCATE ON default.krateo_audit_worm", False)):
            check(ch(port, f"CHECK GRANT {g}", "audit_comparer", k) == (True, "1" if allowed else "0"),
                  f"[ch] audit_comparer: CHECK GRANT {g} = {int(allowed)}")
        # slo_rollup (krateo-slo-rollup 0.1.9): the one in-place migration it runs (ADD COLUMN + MODIFY ORDER BY), the replacement of its view, and the
        # read of the window table; nothing that loses a row or touches another table.
        k = pws["slo_rollup"]
        for g, allowed in (("ALTER ADD COLUMN ON default.krateo_slo_daily", True), ("ALTER ORDER BY ON default.krateo_slo_daily", True),
                           ("ALTER MODIFY TTL ON default.krateo_slo_daily", True), ("DROP VIEW ON default.krateo_slo_daily_mv", True),
                           ("SELECT ON default.krateo_maintenance_windows", True), ("INSERT ON default.krateo_maintenance_windows", False),
                           ("ALTER DELETE ON default.krateo_slo_daily", False), ("ALTER DROP COLUMN ON default.krateo_slo_daily", False),
                           ("DROP TABLE ON default.krateo_slo_daily", False), ("TRUNCATE ON default.krateo_slo_daily", False),
                           ("DROP VIEW ON default.krateo_slo_daily", False), ("ALTER ADD COLUMN ON default.krateo_maintenance_windows", False),
                           ("DROP TABLE ON default.krateo_maintenance_windows", False), ("SELECT ON default.krateo_audit", False)):
            check(ch(port, f"CHECK GRANT {g}", "slo_rollup", k) == (True, "1" if allowed else "0"),
                  f"[ch] slo_rollup: CHECK GRANT {g} = {int(allowed)}")
        # analyst (0.1.112): SELECT on the two SLO tables, one statement; and nothing it could not do before. The set it held before is
        # written out here, so a grant added by accident (or by a later user's change) shows as a difference, not as a pass.
        k = pws["analyst"]
        before = {f"GRANT SELECT ON default.{t} TO analyst" for t in ("otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum",
                  "otel_metrics_histogram", "otel_metrics_exponential_histogram", "otel_metrics_summary", "krateo_audit")} | {
                  "GRANT SELECT ON cmp.health_records TO analyst", "GRANT SELECT ON showback.usage_records TO analyst"}
        added = {"GRANT SELECT ON default.krateo_slo_daily TO analyst", "GRANT SELECT ON default.krateo_maintenance_windows TO analyst"}
        ok, out = ch(port, "SHOW GRANTS", "analyst", k)
        check(ok and set(out.splitlines()) == before | added,
              f"[ch] analyst: SHOW GRANTS is what it held before plus exactly the two SLO tables ({sorted(set(out.splitlines()) ^ (before | added))})")
        for g, allowed in (("SELECT ON default.krateo_slo_daily", True), ("SELECT ON default.krateo_maintenance_windows", True),
                           # not the two tables' writers' rights
                           ("INSERT ON default.krateo_slo_daily", False), ("INSERT ON default.krateo_maintenance_windows", False),
                           ("ALTER DELETE ON default.krateo_slo_daily", False), ("ALTER DELETE ON default.krateo_maintenance_windows", False),
                           ("ALTER ADD COLUMN ON default.krateo_slo_daily", False), ("DROP TABLE ON default.krateo_slo_daily", False),
                           ("TRUNCATE ON default.krateo_maintenance_windows", False), ("CREATE TABLE ON default.krateo_slo_daily", False),
                           # still unreadable, as before: the rollup's view, the portal rollups, the audit side tables, system tables of other users
                           ("SELECT ON default.krateo_slo_daily_mv", False), ("SELECT ON default.krateo_portal_hist_1m", False),
                           ("SELECT ON default.krateo_audit_seal", False), ("SELECT ON default.krateo_audit_worm", False),
                           ("SELECT ON default.krateo_audit_checkpoint", False), ("SELECT ON system.query_log", False),
                           ("SELECT ON default.llm_usage", False), ("SELECT ON default.*", False), ("SELECT ON *.*", False)):
            check(ch(port, f"CHECK GRANT {g}", "analyst", k) == (True, "1" if allowed else "0"),
                  f"[ch] analyst: CHECK GRANT {g} = {int(allowed)}")
        k = pws["snowplow_reader"]
        for g, allowed in (("SELECT ON default.krateo_maintenance_windows", True), ("INSERT ON default.krateo_maintenance_windows", False),
                           ("ALTER DELETE ON default.krateo_maintenance_windows", False)):
            check(ch(port, f"CHECK GRANT {g}", "snowplow_reader", k) == (True, "1" if allowed else "0"),
                  f"[ch] snowplow_reader: CHECK GRANT {g} = {int(allowed)}")
        # 0.1.143: the trace-time lookup table, and nothing next to it. The two tables it is refused are made here where no earlier step made
        # them, so that the refusal is ACCESS_DENIED (497) on a table that exists and not an unknown table.
        for t in ("krateo_portal_rollup_state", "krateo_audit_seal"):
            check(ch(port, f"CREATE TABLE IF NOT EXISTS default.{t} (x UInt8) ENGINE = MergeTree ORDER BY x")[0], f"[ch] default.{t} is there")
            got = ch(port, f"SELECT count() FROM default.{t}", "snowplow_reader", k)
            check(got == (False, "497"), f"[ch] snowplow_reader: still cannot read {t} ({got})")
        got = ch(port, "SELECT count() FROM default.otel_traces_trace_id_ts", "snowplow_reader", k)
        check(got[0] and got[1].isdigit(), f"[ch] snowplow_reader reads otel_traces_trace_id_ts ({got})")
        got = ch(port, "INSERT INTO default.otel_traces_trace_id_ts VALUES ('t', now(), now())", "snowplow_reader", k)
        check(got[0] is False and got[1] in ("497", "164"), f"[ch] snowplow_reader: cannot write otel_traces_trace_id_ts ({got})")
        for g in ("SELECT ON default.krateo_audit_worm", "SELECT ON default.krateo_audit_checkpoint", "INSERT ON default.otel_traces_trace_id_ts",
                  "ALTER DELETE ON default.otel_traces_trace_id_ts", "DROP TABLE ON default.otel_traces_trace_id_ts",
                  "TRUNCATE ON default.otel_traces_trace_id_ts"):
            check(ch(port, f"CHECK GRANT {g}", "snowplow_reader", k) == (True, "0"), f"[ch] snowplow_reader: CHECK GRANT {g} = 0")
        check_exec_reader(port, name)
        # billing-mv-definer: a login only ever happens inside the pod; over the network it is refused (516, AUTHENTICATION_FAILED).
        dk = pws["billing-mv-definer"]
        check(ch(port, "SELECT 1", "billing-mv-definer", dk, net=True) == (False, "516"),
              "[ch] billing-mv-definer: the right password over the network is refused")
        ip = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name], capture_output=True, text=True).stdout.strip()
        p = subprocess.run(["docker", "run", "--rm", "--entrypoint", "clickhouse-client", IMAGE, "--host", ip, "--user", "billing-mv-definer",
                            f"--password={dk}", "-q", "SELECT 1"], capture_output=True, text=True)
        got = (re.search(r"Code: (\d+)", p.stderr) or [None, p.stderr[:80]])[1] if p.returncode else ""
        check(bool(ip) and got == "516", f"[ch] billing-mv-definer: refused from another container with the right password ({got or 'answered'})")
        # The per-query settings each client sends, under its profile.
        probes = [
            ("sse_proxy", "SELECT 1 SETTINGS readonly=2, cancel_http_readonly_queries_on_client_close=1, max_execution_time=8", True),
            ("sse_proxy", "SELECT 1 SETTINGS max_execution_time=9", False),
            ("mcp_reader", "SELECT 1 SETTINGS readonly=1", True),
            ("mcp_reader", "SELECT 1 SETTINGS max_threads=3", False),
            ("analyst", "SELECT 1 SETTINGS log_comment='q', max_block_size=1000, max_execution_time=30", True),
            ("analyst", "SELECT 1 SETTINGS readonly=1", False),
            ("analyst", "SELECT 1 SETTINGS max_memory_usage=5000000000", False),
            ("audit_verifier", "SELECT 1 SETTINGS log_comment='verify'", True),
            ("nightly_reader", "SELECT 1 SETTINGS max_result_rows=10, result_overflow_mode='break'", True),
            ("hyperdx", "SELECT 1 SETTINGS max_execution_time=61", False),
        ]
        for user, sql, want in probes:
            ok, _ = ch(port, sql, user, pws[user])
            check(ok == want, f"[ch] {user}: {'accepted' if want else 'refused'}: {sql.split('SETTINGS ')[1]}")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        for p in (usersd, envfile):
            os.unlink(p)
        os.rmdir(work)


def main():
    argv = sys.argv[1:]
    write = argv[argv.index("--write-grants") + 1] if "--write-grants" in argv else None
    args = [a for a in argv if not a.startswith("--") and a != write]
    root = pathlib.Path(args[0] if args else ".").resolve()
    ROOT_DIR[0] = root
    require_vendored(str(root / CHART))
    open_docs = render(root, "--set", "global.clickhouseDefaultUser.closed=false")
    chc, euc = check_render(root, open_docs)
    default_chc = next(x for x in render(root) if x["kind"] == "ClickHouseCluster")
    check(default_chc["spec"]["settings"]["extraUsersConfig"]["users"]["default"]
          == next(x for x in render(root, "--set", "global.clickhouseDefaultUser.closed=true") if x["kind"] == "ClickHouseCluster")["spec"]["settings"]["extraUsersConfig"]["users"]["default"],
          "the default render has `default` CLOSED (global.clickhouseDefaultUser.closed is true unless set)")
    closed_docs = render(root, "--set", "global.clickhouseDefaultUser.closed=true")
    check_default_user(root, open_docs, closed_docs)
    closed_euc = next(x for x in closed_docs if x["kind"] == "ClickHouseCluster")["spec"]["settings"]["extraUsersConfig"]
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(OVERLAY, f)
    try:
        docs = render(root, "-f", f.name)
    finally:
        os.unlink(f.name)
    users = next(x for x in docs if x["kind"] == "ClickHouseCluster")["spec"]["settings"]["extraUsersConfig"]["users"]
    check("extra_user" in users and set(USERS) <= set(users), "a componentValues user deep-merges beside the chart's users")
    check_guard(root)
    if "--render-only" not in sys.argv:
        schema_cm = next(x for x in open_docs if x["kind"] == "ConfigMap" and x["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
        check_clickhouse(euc, schema_cm["data"])
        check_default_flip(euc["users"], closed_euc["users"])
    if write:
        pathlib.Path(write).write_text(json.dumps(seen, indent=2, sort_keys=True) + "\n")
        print(f"wrote {write} (not compared with the fixture)")
    else:
        compare_fixture(root, "rendered")
        if "--render-only" not in sys.argv:
            compare_fixture(root, "show_grants")
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
