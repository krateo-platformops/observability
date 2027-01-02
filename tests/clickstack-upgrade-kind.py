#!/usr/bin/env python3
"""krateo-observability upgraded in place on kind: an older chart installed, data written, the new
chart upgraded over it, and the data and wiring checked again. Written for 0.1.48 (clickstack 3.2.0,
HyperDX 2.35.0) -> 0.1.49 (clickstack 3.5.0, HyperDX 2.39.1, dashboard provisioner left OFF), and
now run for seven old charts (0.1.45 first: usage-collector, ops-users, default-user, single-logger, mongo-memory), each with the changes its release implies (--expect-change NAME, below):
0.1.48 (--old-tag 2.35.0, none named: report only), 0.1.64 (--old-tag 2.39.1: default-user, single-logger,
mongo-memory), 0.1.68 (--old-tag 2.46.0: single-logger, mongo-memory), 0.1.69 (--old-tag 2.46.0:
single-logger, mongo-memory), 0.1.72 (--old-tag 2.46.0: mongo-cache-default) and 0.1.78 (--old-tag 2.46.0: none, --expect-no-restart) -> the checkout (clickstack 3.8.0, HyperDX 2.46.0, dashboard provisioner on,
PromQL off).

The whole stack runs as the platform runs it: this repo's clickhouse-operator and mongodb-operator
charts in krateo-system, then the chart (only defaultAlerts.enabled=false differs from its defaults:
the Alert and Metric CRDs live in alert-provider-crds). global.storageClassName is not set: clickstack
stopped reading it in 2.0 and 3.6.0 refuses it.

Before the upgrade it writes:
  - ClickHouse: otel_logs, otel_traces (tests/fixtures DDL) and krateo_audit rows; every user's
    SHOW GRANTS; the `cmp` database.
  - HyperDX (MongoDB): the first admin and team (POST /api/register/password, as alert-provider's
    bootstrap does), and through the v2 API with the admin's access key, the objects alert-provider
    creates: a generic webhook, a one-tile dashboard (alert-provider's tile shape) and a tile alert
    on it, plus a second dashboard standing in for a user's own.
  - The HyperDX pod's ServiceAccount (`default` in the old charts).
After the upgrade it checks:
  1. HyperDX's pod rolled to 2.46.0 (only when the Deployment's pod template changed between the two
     releases; otherwise it must NOT roll, and the log says which), is Ready, runs the app container and the dashboard-watcher
     sidecar, as the new ServiceAccount krateo-clickstack (it was `default`), with
     DASHBOARD_PROVISIONER_DIR and ALL_TEAMS;
  2. the provisioner is confined to krateo-dashboards: the Namespace (kept on uninstall), a Role and
     RoleBinding there and none anywhere else, no ClusterRole or ClusterRoleBinding of it, `can-i` for
     the ServiceAccount: list and watch configmaps yes in krateo-dashboards, no in krateo-system and
     default, get secrets no; the provisioner runs; a ConfigMap labelled hyperdx.io/dashboard=true in
     krateo-system is NOT provisioned (control), and the dashboard "CMP performance SLOs" IS, with 12
     tiles, next to the dashboards the old release had;
  3. HyperDX's MongoDB credential: MONGO_URI from secretKeyRef mongodb-hyperdx-credentials/uri, the
     pod's only secretKeyRef, and clickstack-config without a MONGO_URI value (empty from 0.1.54);
  4. MongoDB data: the same team, the same access key (compared by hash), the webhook, both
     dashboards with their tile ids, the alert with its fields, the sources unchanged;
  5. alert-provider's calls still work: PUT of the alert and of the dashboard (same tile id, the
     alert survives), a new dashboard + alert, POST /api/v2/charts/series;
  6. ClickHouse: the users are exactly the ones THIS checkout declares and each one's SHOW GRANTS is
     what the checkout declares (tests/fixtures/clickhouse-users-grants.json, which
     tests/clickhouse-users-docker.py holds to the rendered chart and a real ClickHouse), not what
     the old release had: the chart has added users and narrowed grants since 0.1.48, and the log
     prints that drift. A user present before and still declared logs in after, with the password
     its Secret held before the upgrade. `cmp` present, the otel_* and krateo_audit row counts and
     content hashes identical, ONE logger in the ClickHouseCluster spec: the operator's own
     settings.logger (information, 100M, 5 files; 0.1.70) and none in settings.extraConfig;
     the server itself agrees: after the upgrade (every entry) /var/lib/clickhouse/preprocessed_configs/config.xml, read
     with cat, holds exactly ONE <logger> (console true, information, 100M, 5, the two log paths) and
     config.d/99-extra-config.yaml has no `logger` key;
     whether the ClickHouse, Keeper and MongoDB pods restarted is reported (pod UIDs); with
     --expect-no-restart (an old chart that already carries every ClickHouse change up to this one)
     none of them restarted, and the ClickHouseCluster, KeeperCluster and MongoDBCommunity specs are
     identical before and after; with --expect-change NAME (repeatable; excludes --expect-no-restart) the
     named intended changes are an explicit allow-list (CHANGES below): each says which CR it touches and
     exactly what it adds, removes or sets. A CR with a named change must be disrupted exactly once (a Tracker polls
     the pods every 3 s during the upgrade and counts UID changes plus restartCount increments, so an in-place
     mongod restart before a replacement counts as two; the sequence is printed) and
     Ready again, and its spec must equal the old one with those changes applied and NOTHING else (any other
     difference fails); a CR with none must not restart and must be identical; Keeper never has one.
     With --expect-no-roll (only with --expect-change) the named changes are users.d content that the operator reloads live: the CR they touch must NOT restart
     (same pod, no container restart, 0 disruptions over a longer quiet period) and its spec must still be the old one plus exactly the named changes.
       schema-job    ClickHouse (0.1.99): extraConfig.startup_scripts is removed (the Job applies the schema), containerTemplate.env gains
                     CLICKHOUSE_USER_CHART_DDL_SHA256 and settings.extraUsersConfig.users gains chart_ddl (the fixture's one grants item).
                     While it is named, the startup-script parts of the older changes are skipped (their users, variables and profiles stay
                     checked), and the suite waits for the schema Job and reads the schema from the upgraded server;
       default-user  ClickHouse (0.1.68): containerTemplate.env gains exactly CLICKHOUSE_USER_DEFAULT_SHA256_OPEN
                     and settings.extraUsersConfig.users gains exactly `default`;
       single-logger ClickHouse (0.1.70): settings.logger is set (information, 100M, 5, plus the CRD's own
                     defaults jsonLogs false and logToFile true) where the old one had none, and
                     settings.extraConfig.logger (the same three values) is gone;
       audit-page-state
                     ClickHouse (0.1.145, its names since 0.1.146; from any release before 0.1.145 with snowplow_reader and hyperdx): snowplow_reader's one GRANT gains SELECT on
                     default.krateo_audit_page_state and default.page_check_3 at its END; hyperdx's has SELECT on default.page_check_3 in the place
                     of default.page_check; page_ddl's, page_feed's and page_view's, where the old release has these three users, go from exactly the
                     statement of 0.1.129 to 0.1.144 to exactly the fixture's (the table krateo_audit_page_data_3 and its objects). users.d only.
                     Named FIRST, before timestamp-and-trace-times: its suffix is the outermost;
       timestamp-and-trace-times
                     ClickHouse (0.1.143, from any release with snowplow_reader, which has no right on the trace-time lookup table yet):
                     snowplow_reader's one GRANT gains SELECT on default.otel_traces_trace_id_ts at its END, and llm_usage_ddl's one grants
                     item, where the old release has that user, gains the column Timestamp. users.d only. Named before the older ones: its suffix is the
                     next one, and usage-ddl-grant expects the statement without Timestamp;
       usage-collector
                     ClickHouse (0.1.47, from 0.1.45-0.1.46): the env variable CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256 and the
                     user usage_collector are added, analyst's one GRANT gains cmp.health_records and showback.usage_records,
                     extraConfig.startup_scripts is added (CREATE DATABASE IF NOT EXISTS cmp). The old release has no `cmp`
                     database (checked before the upgrade) and the new variable rolls ClickHouse once;
       portal-rollup ClickHouse (0.1.78, from any older release): the env variable CLICKHOUSE_USER_PORTAL_ROLLUP_SHA256 and the user
                     portal_rollup are added, and snowplow_reader's one GRANT gains SELECT on the five krateo_portal_* rollup tables
                     (at its end: name this BEFORE ops-users). The new variable rolls ClickHouse once;
       showback-user ClickHouse (0.1.84, from any older release): the env variable CLICKHOUSE_USER_SHOWBACK_APP_SHA256 and the user
                     showback_app are added, nothing else. The new variable rolls ClickHouse once;
       gateway-writer
                     ClickHouse (0.1.85, from any older release): the env variable CLICKHOUSE_USER_GATEWAY_WRITER_SHA256 (Secret
                     gateway-writer) and the user gateway-writer are added: profile default, ONE grants item, INSERT on
                     otel_metrics_gauge, otel_metrics_sum and otel_metrics_histogram, nothing more. The new variable rolls ClickHouse once;
       llm-usage-writer
                     ClickHouse (0.1.83, from any older release): the two env variables CLICKHOUSE_USER_LLM_USAGE_{WRITER,DDL}_SHA256 and the
                     users llm_usage_writer and llm_usage_ddl are added, and extraConfig.startup_scripts gains, after what it held,
                     CREATE DATABASE llm_usage. Name it BEFORE usage-collector: it touches
                     the END of the startup list, which usage-collector then checks whole. The new variables roll ClickHouse once;
       otel-dedup-window
                     ClickHouse (0.1.87, from any older release; 0.1.89 adds the column): extraConfig.startup_scripts gains FIFTEEN entries, in
                     ONE contiguous block right after the cmp database script and before everything else the list held after it: for each of
                     otel_logs, otel_traces and otel_metrics_{gauge,sum,histogram,exponential_histogram,summary}, a CREATE TABLE IF NOT EXISTS
                     default.<t> carrying non_replicated_deduplication_window = 30000 in its SETTINGS, then ALTER TABLE default.<t> MODIFY SETTING
                     of the same window, each with condition `SELECT 1`, EXCEPT otel_logs (0.1.89): its CREATE (which carries the one column
                     TimestampTime DateTime DEFAULT toDateTime(Timestamp)) has no condition and is followed, before its MODIFY SETTING, by ONE
                     unconditional ALTER TABLE default.otel_logs ADD COLUMN IF NOT EXISTS TimestampTime ... AFTER Timestamp. Nothing else changes (no user, no variable). It is an extraConfig change: the
                     operator rewrites config.d and rolls ClickHouse once, like the other startup_scripts changes, and the scripts run at
                     that start, before the ports open. NAME IT FIRST (before billing-views, usage-collector and llm-usage-writer): those
                     check the rest of the startup list whole, and this one takes its block out of it. The old release has no such table
                     from the chart: its collectors made them without the setting, and the ALTER adds it;
       sandbox-verdict
                     ClickHouse (0.1.85, from any older release): the env variable CLICKHOUSE_USER_SANDBOX_READER_SHA256, the user
                     sandbox-reader (profile sandbox_reader, ONE SELECT statement on the three metric tables, a row filter on the
                     histogram table), the profile sandbox_reader, and ONE http_handlers rule, GET /sandbox-verdict, right after
                     /events, whose query is the chart's files/sandbox-verdict.sql. Rides the gateway-writer restart: name both;
       usage-ddl-grant
                     ClickHouse (0.1.86, from a release that has llm_usage_ddl, 0.1.83-0.1.85): llm_usage_ddl's one grants item becomes
                     exactly the new statement (CREATE VIEW and DROP VIEW on llm_usage.*, SELECT on TimestampTime, ServiceName,
                     LogAttributes, TraceId, SpanId of default.otel_logs), nothing else of the user changes. It adds no env variable, so it
                     does not roll ClickHouse by itself: it rides the gateway-writer restart, name both. (The framework requires one
                     disruption of a CR with any named change; a row where only this class is named and nothing else rolls ClickHouse
                     cannot be expressed. It is refused when the old spec has no llm_usage_ddl, so it is never named with llm-usage-writer);
       showback-alter-grant
                     ClickHouse (0.1.104, from a release that has showback_app, 0.1.84-0.1.103): showback_app's one grants item becomes
                     exactly the new statement (the old one plus ALTER ADD COLUMN, after ALTER MODIFY TTL), nothing else of the user
                     changes. It adds no env variable, and a users.d change alone does not roll ClickHouse (the pod template is the same),
                     so it rides another named change's restart (gateway-writer for 0.1.84). It is refused when the old spec has no
                     showback_app, so it is never named with showback-user (which adds the user with the new statement whole);
       showback-migrate-grants
                     ClickHouse (0.1.111, from a release that has showback_app, 0.1.84-0.1.110): showback_app's one grants item becomes exactly the
                     current statement (ALTER MODIFY ORDER BY and ALTER VIEW MODIFY QUERY added after ALTER ADD COLUMN: showback 0.13.x's migrations
                     019 and 016 on a 0.12.x database), nothing else of the user changes. It adds no env variable, and the operator reloads users.d
                     without rolling the pod (clickhouse-operator 0.0.7: extraUsersConfig is not a restart-requiring file, so the pod template's
                     checksum/configuration annotation does not move), so it rides another named change's restart. Name it BEFORE
                     showback-alter-grant: it puts the statement back to the one that class expects (the old release is 0.1.84-0.1.103 for it);
                     it is refused when the old spec has no showback_app (showback-user adds the user whole) or already has the new statement;
       crash-reports
                     ClickHouse (0.1.116, from any release): settings.extraConfig gains exactly send_crash_reports {enabled: "false", send_logical_errors:
                     "false"} (the server's default configuration sends a crash report to the maker's error-tracking service); nothing else of the spec
                     changes. extraConfig is a file the server reads at start, so ClickHouse rolls once. It is refused when the old spec already has the key.
       clickhouse-tls
                     ClickHouse (with --tls, which turns TLS on in the upgrade; named alone, from a release that has the schema Job): settings.tls is
                     added with exactly enabled true and serverCertSecret.name (no `required`: the plain ports stay) and nothing else of the spec changes.
                     The secure ports, the Secret's mount and the server's openSSL block change the pod: ClickHouse rolls once, Keeper and MongoDB do not.
                     --tls then runs the TLS phase after the other checks (plain clients keep working, a client with the right CA is accepted, a wrong
                     CA, no CA and a wrong name are refused, a renewed certificate is served without a restart, `required` closes 9000 and 8123, the way
                     back). It is refused when the old spec already has settings.tls;
       audit-sealer-setting
                     ClickHouse (0.1.116, from any older release with audit_sealer): audit_sealer's ONE grants item gains exactly
                     ALTER MODIFY SETTING ON default.krateo_audit_seal (krateo-audit-worm 0.2.1 sets the seal table's deduplication window with it),
                     nothing else of the user changes. It adds no variable and users.d is reloaded live, so it rides another named change's restart.
                     Name it BEFORE audit-immutability: it puts the item back to the 0.1.108 statement (old statement plus the checkpoint tables), which
                     audit-immutability then expects. It is refused when the old spec's item already has the setting right, or is neither the 0.1.108
                     statement nor the statement before it.
       assistants-login-grant
                     ClickHouse (0.1.119, from any release with mcp_reader, 0.1.42 and later): mcp_reader's ONE grants item loses exactly
                     ", SELECT ON default.krateo_audit" (the five telemetry tables stay), nothing else of the user changes. It adds no variable and
                     users.d is reloaded live, so it rides another named change's restart. It is refused when the old item is not the six-table
                     statement, when the new one is not the five-table statement, or when the user differs beyond its grants;
       portal-wait-end
                     ClickHouse (0.1.120, from any release with the profile portal_reader_snowplow, 0.1.45 and later): that profile gains exactly
                     http_wait_end_of_query 1 and http_response_buffer_size 4194304 (the portal's answers are held back until the query has finished,
                     so a stopped query is a clean 408), and its max_execution_time and that setting's constraint max become 9 (snowplow's page step
                     waits 10 s, so ClickHouse must stop first), nothing else of the profile or of any other profile changes. users.d is reloaded live, so it
                     adds no variable and rides another named change's restart. It is refused when the old profile already has either key, when
                     the new profile does not have both with these values, when the new max_execution_time or its constraint max is not 9, or when the old
                     spec has no portal_reader_snowplow;
       audit-immutability
                     ClickHouse (0.1.108, from any older release that has audit_sealer and audit_verifier, 0.1.42 and later): the env variable
                     CLICKHOUSE_USER_AUDIT_EXPORTER_SHA256 (Secret clickhouse-audit-exporter-credentials) and the user audit_exporter are added
                     (profile default, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json holds for it);
                     audit_sealer's one grants item becomes the old statement plus SELECT, INSERT, CREATE TABLE on krateo_audit_checkpoint and
                     krateo_audit_signer_state, and audit_verifier's the old statement plus SELECT on those two and on krateo_audit_export; nothing
                     else of either user changes. The new variable rolls ClickHouse once. It adds no startup script, so it is independent of the
                     order of the other names;
       maintenance-windows
                     ClickHouse (0.1.109, from any older release that has the user hyperdx, 0.1.42 and later): the env variable
                     CLICKHOUSE_USER_MAINTENANCE_SYNC_SHA256 (Secret clickhouse-maintenance-sync-credentials) and the user maintenance_sync are
                     added (profile default, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json holds for it);
                     hyperdx's one grants item becomes the old statement plus `, SELECT ON default.krateo_maintenance_windows`, and, when the old
                     spec already has the user chart_ddl (0.1.99 and later; before that schema-job adds it whole), chart_ddl's becomes the old
                     statement plus `, CREATE TABLE ON default.krateo_maintenance_windows`; nothing else of either user changes. The new variable rolls
                     ClickHouse once. It adds no startup script, so it is independent of the order of the other names;
       published-passwords
                     ClickHouse (0.1.112, from any release): the users app and otelcollector, upstream's, read their password from the pod's environment
                     ({"@from_env": CLICKHOUSE_USER_APP_PASSWORD} from Secret clickhouse-app-credentials, {"@from_env":
                     CLICKHOUSE_USER_OTELCOLLECTOR_PASSWORD} from Secret otel-clickhouse-credentials, both key password) instead of upstream's published
                     defaults; the two variables are added; nothing else of either user changes. When the old spec has `default` (0.1.68 and later) it
                     was OPEN and is now exactly the CLOSED form (any network address refused, 127.0.0.1 and ::1 with the generated password); an older
                     release has none: name default-user as well. The new variables roll ClickHouse once. After the upgrade the live checks read the
                     Secrets: the passwords are generated (never a published value), the old public ones are refused for app, otelcollector and
                     default, and the HyperDX connection stored in MongoDB holds the new one;
       audit-export-users
                    ClickHouse (0.1.113, from any release): the variables CLICKHOUSE_USER_AUDIT_EXPORT_VERIFIER_SHA256 and
                    CLICKHOUSE_USER_AUDIT_EXPORT_READER_SHA256 (Secrets clickhouse-audit-export-verifier-credentials and
                    clickhouse-audit-export-reader-credentials) and the users audit_export_verifier and audit_export_reader (`@from_env`, each ONE grants
                    item that is exactly the fixture's statement) are added; nothing else changes. The new variables roll ClickHouse once.
      audit-comparer-user
                    ClickHouse: the variable CLICKHOUSE_USER_AUDIT_COMPARER_SHA256 (Secret clickhouse-audit-comparer-credentials) and the user audit_comparer
                    (`@from_env`, profile audit_readonly, ONE grants item that is exactly the fixture's statement) are added; nothing else changes. The new
                    variable rolls ClickHouse once;
      security-log-table
                    ClickHouse (0.1.134, from any release with hyperdx): the variables CLICKHOUSE_USER_SECURITY_WRITER_SHA256, _READER_ and _CHECK_ (Secrets
                    clickhouse-security-writer-credentials, -reader-, -check-) and the users security_writer, security_reader and security_check
                    (`@from_env`, each ONE grants item that is exactly the fixture's statement; security_check localhost only) are added, and the ONE grants
                    item of hyperdx, and of backup, page_ddl and chart_ddl where the old release has them, gains its suffix; nothing else changes. The new
                    variables roll ClickHouse once. Name it FIRST: its suffixes are the outermost;
      portal-error-settings
                    ClickHouse (0.1.139, from any release with the profile portal_reader_snowplow, 0.1.45 and later): that profile gains exactly
                    http_write_exception_in_output_format 0 and timeout_overflow_mode throw, the server's defaults written out; nothing else changes.
                    It adds no variable and users.d is reloaded live, so it rides another named change's restart;
      collector-user-grants
                    ClickHouse (0.1.138, from any release): otelcollector's ONE grants item, upstream's statement on default.*, becomes exactly the fixture's
                    (otel_writer's rights, per table), and chart_ddl's, where the old release has that user, gains SHOW TABLES on
                    krateo_audit_worm_mv at its end; nothing else changes. It adds no variable and users.d is reloaded live, so it rides another named
                    change's restart. Name it FIRST: its chart_ddl suffix is the outermost;
      backup-user   ClickHouse (0.1.112, from any release): the env variable CLICKHOUSE_USER_BACKUP_SHA256 (Secret clickhouse-backup-credentials), the
                     user backup (`@from_env`, profile backup, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json
                     holds for it) and the settings profile backup (6 h, 2 GiB, 4 threads, 8 queries) are added; nothing else changes. The new
                     variable rolls ClickHouse once. It adds no startup script, so it is independent of the order of the other names;
       analyst-slo-grants
                     ClickHouse (0.1.112, from a release with analyst): analyst's one grants item gains, at its end, `, SELECT ON
                     default.krateo_slo_daily, SELECT ON default.krateo_maintenance_windows`; nothing else of the user changes. It adds no env
                     variable, so it rides another named change's restart (name both). Name it BEFORE usage-collector and ops-users, which
                     also append to that statement: its suffix is the outermost;
       collector-tables
                     ClickHouse (0.1.122, from a release that has chart_ddl, 0.1.99 and later): chart_ddl's one grants item gains, at its end, the
                     rights to create krateo_audit, otel_traces_trace_id_ts and its view otel_traces_trace_id_ts_mv, which the schema Job now
                     makes (the collectors no longer do): CREATE TABLE on the first two, CREATE VIEW on the view, SELECT on otel_traces and SELECT,
                     INSERT on otel_traces_trace_id_ts; nothing else of the user changes. It adds no env variable, so it rides another named
                     change's restart (name both). Name it BEFORE maintenance-windows, whose chart_ddl suffix it follows: its suffix is the outermost;
       seal-columns
                     ClickHouse (0.1.140, from a release that has chart_ddl, 0.1.99 and later; before that schema-job adds it whole): chart_ddl's one
                     grants item gains, at its end, ALTER ADD COLUMN for four named columns of krateo_audit_seal; nothing else of the user changes.
                     It adds no env variable, so it rides another named change's restart. Name it FIRST: its suffix is the outermost;
       slo-maintenance-grants
                     ClickHouse (0.1.110, from a release that has slo_rollup and snowplow_reader): snowplow_reader's one grants item becomes the old
                     statement plus `, SELECT ON default.krateo_maintenance_windows`, and slo_rollup's one grants item becomes exactly its 0.1.109
                     statement plus `, SELECT ON default.krateo_maintenance_windows, ALTER ADD COLUMN, ALTER MODIFY ORDER BY ON
                     default.krateo_slo_daily, DROP VIEW ON default.krateo_slo_daily_mv` (the migration krateo-slo-rollup 0.1.9 runs in place and the
                     replacement of its view); nothing else of either user changes. It adds no env variable, so it does not roll ClickHouse by
                     itself: it rides another named change's restart (name both, as for showback-alter-grant), and it is refused when the old
                     spec has neither user;
       ops-users     ClickHouse (0.1.57-0.1.64, from a release before them): users chops, chlog-writer and exec_reader (and the
                     two password variables), profiles.exec_reader, portal_reader_snowplow's limits (same keys, new values),
                     snowplow_reader's GRANT gains default.krateo_slo_daily;
       mongo-memory  MongoDB (from a release before 0.1.70): statefulSet.spec.template gains exactly the mongod
                     container with requests.memory 512Mi and limits.memory 1Gi; additionalMongodConfig has no
                     cacheSizeGB before or after. One pod roll, so one disruption.
       mongo-cache-default
                     MongoDB (from 0.1.70-0.1.72): additionalMongodConfig loses cacheSizeGB 0.25, nothing else
                     changes. One in-place mongod restart, so one disruption.
     After the install and after the upgrade the test also reads mongod's WiredTiger cache from the running server
     (db.serverStatus().wiredTiger.cache["maximum bytes configured"], through the HyperDX app container's own mongodb
     driver, outside the capped mongod container) and asserts it is 256 MiB, 268435456 bytes, the default under the
     1Gi limit (and under the old 500M limit): max(50% of (RAM - 1 GB), 256 MB), RAM the cgroup limit.
     HyperDX rolls iff its pod template changed (check 1; the watcher's memory limit). `--self-test` runs the
     spec comparison against planted controls without kind;
  8. PromQL is off: clickstack-config says ENABLE_PROMQL false, the ClickHouseCluster spec holds no
     prometheus handler, http rule or allow_experimental_time_series_table, `app` has no CREATE
     TEMPORARY TABLE, and no PromQL source appears;
  7. HyperDX's own telemetry is still emitted (installer#406(c)): a stand-in OTLP receiver on the node's
     port 4318 (the endpoint the chart sends to, http://$(HOST_IP):4318) logs every POST with its time and
     whether the body names the service krateo-observability; after the upgraded pod's start time, with
     requests made to HyperDX to produce sampled spans, it must have received traces and metrics from
     that service, and NO krateo-observability-next traffic. clickstack-config says
     HDX_EXPORTER_ENABLED false (upstream's: it serves the HyperDX API key to the browser and adds the
     Next.js server's own telemetry; the API and task processes' telemetry does not depend on it), and
     GET /api/config does not return the API key.
Credentials are generated here or read from the cluster and never printed (hashes only).

Run: python3 tests/clickstack-upgrade-kind.py --from OLD_CHART_DIR [--to NEW_CHART_DIR] [--keep] [--expect-change NAME ...]
     OLD_CHART_DIR: e.g. `git archive origin/main charts | tar -x -C /tmp/old` -> /tmp/old/charts/krateo-observability
It creates kind cluster clickstack-upgrade and deletes it at the end (--keep keeps it).
Exit 0 = every check passed.
"""
import argparse
import base64
import calendar
import hashlib
import http.client
import json
import os
import pathlib
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

import clickhouse_users_expected as expected
from vendored import published_secrets, require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

NS = "krateo-system"
REL = "krateo-observability"
CLUSTER = "clickstack-upgrade"
CH_POD = "krateo-clickstack-clickhouse-clickhouse-0-0-0"
SA = "krateo-clickstack"
NEW_TAG = "2.46.0"  # clickstack 3.8.0's app version
USERS = ["default", "app", "otelcollector", "sse_proxy", "snowplow_reader", "analyst", "mcp_reader",
         "nightly_reader", "audit_sealer", "audit_verifier", "otel_writer", "hyperdx", "slo_rollup",
         "portal_rollup", "gateway-writer", "sandbox-reader", "usage_collector", "llm_usage_writer", "llm_usage_ddl", "showback_app", "audit_exporter"]
OPERATOR_USERS = {"operator"}  # created by the ClickHouse operator, not by this chart
OTEL_LOGS_DDL = """CREATE TABLE IF NOT EXISTS default.otel_logs (
    Timestamp DateTime64(9) CODEC(Delta(8), ZSTD(1)),
    TimestampTime DateTime DEFAULT toDateTime(Timestamp),
    TraceId String CODEC(ZSTD(1)), SpanId String CODEC(ZSTD(1)), TraceFlags UInt8,
    SeverityText LowCardinality(String) CODEC(ZSTD(1)), SeverityNumber UInt8,
    ServiceName LowCardinality(String) CODEC(ZSTD(1)), Body String CODEC(ZSTD(1)),
    ResourceSchemaUrl LowCardinality(String) CODEC(ZSTD(1)),
    ResourceAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    ScopeSchemaUrl LowCardinality(String) CODEC(ZSTD(1)), ScopeName String CODEC(ZSTD(1)),
    ScopeVersion LowCardinality(String) CODEC(ZSTD(1)),
    ScopeAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    LogAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)), EventName String CODEC(ZSTD(1))
) ENGINE = MergeTree PARTITION BY toDate(TimestampTime) PRIMARY KEY (ServiceName, TimestampTime)
ORDER BY (ServiceName, TimestampTime, Timestamp) TTL TimestampTime + toIntervalDay(7)"""

failures = []


def check(ok, msg):
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    if not ok:
        failures.append(msg)
    return ok


def step(msg):
    print(f"\n== {msg} ({time.strftime('%H:%M:%S')})", flush=True)


def run(*args, check_=True, input_=None, timeout=None):
    r = subprocess.run(list(args), capture_output=True, text=True, input=input_, timeout=timeout)
    if check_ and r.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(args[:6])} ...\n{r.stderr[-2000:]}")
    return r


class Kube:
    def __init__(self, kubeconfig):
        self.kc = ["--kubeconfig", str(kubeconfig)]

    def k(self, *args, **kw):
        return run("kubectl", *self.kc, *args, **kw)

    def kn(self, *args, **kw):
        return self.k("-n", NS, *args, **kw)

    def json(self, *args):
        return json.loads(self.kn(*args, "-o", "json").stdout)

    def helm(self, *args, **kw):
        return run("helm", "--kubeconfig", self.kc[1], *args, **kw)


_MASK = re.compile(r"(?i)((?:password|passwd|token|secret|authorization|api[_-]?key)\S*\s*[=:]\s*|--password[= ]\s*|\bBY\s+(?='))(?:(?:Bearer|Basic)\s+)?\S+")


def schema_job_logs(kube, tail=60):
    """Prints the last `tail` lines of the log of every pod of the schema Job (failed pods too), values after password/token/secret/key words masked.
    Read only; a pod whose log cannot be read prints a line saying so. Makes the repeats on a late right (code 497) and a failed pod's message visible."""
    for j in kube.json("get", "job", "-l", "app.kubernetes.io/component=clickhouse-schema")["items"]:
        jn = j["metadata"]["name"]
        for p in kube.json("get", "pod", "-l", f"job-name={jn}")["items"]:
            pn = p["metadata"]["name"]
            r = kube.kn("logs", pn, f"--tail={tail}", check_=False)
            print(f"     schema Job pod {pn} (phase {(p.get('status') or {}).get('phase')}), last {tail} log lines:")
            if r.returncode != 0:
                print("       (log not readable)")
                continue
            for line in r.stdout.splitlines():
                print("       | " + _MASK.sub(lambda m: m.group(1) + "***", line)[:400])


def pod_report(kube, ns, name, tail=40):
    """Prints why a pod is not where a test wants it: its phase and conditions, the state of each container, its events and the last log lines.
    Read only. No Secret is read, a container's environment and command are left out, and values after password/token/secret/key words are masked."""
    def clean(text):
        return _MASK.sub(lambda m: m.group(1) + "***", str(text).replace("\n", " "))[:400]

    def ask(*args):
        try:
            return kube.k("-n", ns, *args, check_=False, timeout=30)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 1, "", "kubectl gave no answer in 30 s")

    print(f"     pod {ns}/{name}, now {time.strftime('%H:%M:%S', time.gmtime())}Z:")
    r = ask("get", "pod", name, "-o", "json")
    if r.returncode != 0:
        print(f"       cannot be read: {clean(r.stderr.strip())}")
    else:
        p = json.loads(r.stdout)
        st = p.get("status") or {}
        print(f"       phase {st.get('phase')} {clean(st.get('reason') or '')} {clean(st.get('message') or '')}, node {(p.get('spec') or {}).get('nodeName')}, started {st.get('startTime')}")
        for c in st.get("conditions") or []:
            print(f"       condition {c.get('type')}={c.get('status')} since {c.get('lastTransitionTime')} {c.get('reason') or ''} {clean(c.get('message') or '')}")
        for c in (st.get("initContainerStatuses") or []) + (st.get("containerStatuses") or []):
            print(f"       container {c.get('name')}: image {c.get('image')}, ready {c.get('ready')}, restarts {c.get('restartCount')}, state {clean(json.dumps(c.get('state') or {}))}"
                  f", before that {clean(json.dumps(c.get('lastState') or {}))}")
    r = ask("get", "events", "--field-selector", f"involvedObject.kind=Pod,involvedObject.name={name}", "-o", "json")
    if r.returncode != 0:
        print(f"       events cannot be read: {clean(r.stderr.strip())}")
    else:
        evs = sorted(json.loads(r.stdout)["items"], key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or "")
        print(f"       {len(evs)} event(s), the last 15:")
        for e in evs[-15:]:
            print(f"       | {e.get('lastTimestamp') or e.get('eventTime')} x{e.get('count') or 1} {e.get('type')} {e.get('reason')}: {clean(e.get('message') or '')}")
    for before in ((), ("--previous",)):
        r = ask("logs", name, "--all-containers", "--prefix", f"--tail={tail}", *before)
        if before and not r.stdout:
            continue    # no container ran before the ones of now
        print(f"       log{' of the containers before' if before else ''}, the last {tail} lines of each container" + (f": cannot be read: {clean(r.stderr.strip())}" if r.returncode else ":"))
        for line in r.stdout.splitlines():
            print("       | " + clean(line))
    sys.stdout.flush()


def pods_of(kube, *names):
    """A report for wait(): the named pods of the test's namespace."""
    return lambda: [pod_report(kube, NS, n) for n in names]


def wait(what, fn, timeout=900, every=5, report=None):
    """Waits until fn() is true. When the time is up, `report` (if any) prints what explains it, before the error."""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 -- polled until the deadline
            last = e
        time.sleep(every)
    if report:
        print(f"     {what}: not after {timeout} s; what the cluster says:", flush=True)
        try:
            report()
        except Exception as e:  # noqa: BLE001 -- a report that fails must not hide the wait that ended
            print(f"     (the report failed: {type(e).__name__}: {e})", flush=True)
    raise SystemExit(f"timed out waiting for {what} (last: {last})")


def pod_ready(kube, name):
    r = kube.kn("get", "pod", name, "-o", "json", check_=False)
    if r.returncode != 0:
        return False
    p = json.loads(r.stdout)
    conds = {c["type"]: c["status"] for c in p["status"].get("conditions", [])}
    return conds.get("Ready") == "True" and p


def hyperdx_pod(kube):
    pods = kube.json("get", "pods", "-l", "app=krateo-clickstack")["items"]
    pods = [p for p in pods if p["metadata"].get("deletionTimestamp") is None]
    return pods


DEFAULT_PW = [None]  # the password of `default` once the release has CLOSED it (0.1.112: closed unless set otherwise)


def ch(kube, sql, fmt="TSVRaw"):  # noqa: D401
    """SQL through clickhouse-client in the server pod, as `default`: with no password while the release has it OPEN (the operator's
    no_password before 0.1.68, the empty hash after), with the password in Secret clickhouse-default-password once it is CLOSED
    (0.1.112 and later; 127.0.0.1 inside the pod is the one address CLOSED accepts)."""
    for attempt in (0, 1):
        if DEFAULT_PW[0]:
            r = kube.kn("exec", "-i", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                        'clickhouse-client --user default --password "$0" --format "$1" --multiquery', DEFAULT_PW[0], fmt, input_=sql, check_=False)
        else:
            r = kube.kn("exec", "-i", CH_POD, "-c", "clickhouse-server", "--", "clickhouse-client",
                        "--format", fmt, "--multiquery", input_=sql, check_=False)
        if r.returncode == 0:
            return r.stdout
        if attempt == 0 and not DEFAULT_PW[0] and ("516" in r.stderr or "Authentication failed" in r.stderr or "password is incorrect" in r.stderr):
            g = kube.kn("get", "secret", "clickhouse-default-password", "-o", "json", check_=False)
            if g.returncode == 0:
                DEFAULT_PW[0] = base64.b64decode(json.loads(g.stdout)["data"]["password"]).decode()
                continue
        if attempt == 0 and DEFAULT_PW[0] and ("516" in r.stderr or "Authentication failed" in r.stderr):
            DEFAULT_PW[0] = None  # the Secret's password is not (yet) the server's: the old, OPEN server
            continue
        raise RuntimeError(r.stderr.strip()[-600:])
    raise RuntimeError("unreachable")


def audit_sealer_run(kube, chart):
    """audit-sealer-setting, after the upgrade: the way the platform seals. krateo-audit-worm (the chart at `chart`, its defaults: its own Secret
    clickhouse-audit-sealer-credentials, the headless ClickHouse Service) is installed in this cluster, its schedules on a date that never comes, and ONE Job
    is made from its seal CronJob, a pod of its own. The seal table is the one an earlier release made (no deduplication window). With the right the upgrade
    gave audit_sealer the first run sets the window and says nothing about a missing guard (seal_unguarded); a second run changes nothing about the setting."""
    for tname in ("krateo_audit_seal", "krateo_audit_worm_mv", "krateo_audit_worm", "krateo_audit"):
        ch(kube, f"DROP TABLE IF EXISTS default.{tname} SYNC")
    ch(kube, "CREATE TABLE default.krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), "
             "Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
    ch(kube, "CREATE TABLE default.krateo_audit_seal (seal_seq UInt64, window_start DateTime64(9), window_end DateTime64(9), row_count UInt64, segment_hash String, "
             "prev_seal_hash String, seal_hash String, sealed_at DateTime64(9)) ENGINE = MergeTree ORDER BY seal_seq")
    r = kube.helm("install", "aw", chart, "-n", NS, "--set", "seal.lagSeconds=0", "--set", "seal.schedule=0 0 31 2 *", "--set", "verify.schedule=0 0 31 2 *",
                  "--set", "alerts.enabled=false", "--wait", "--timeout", "5m", check_=False)
    check(r.returncode == 0, f"krateo-audit-worm installs in the cluster ({r.stderr.strip()[-300:]})")
    if r.returncode != 0:
        return

    def window():
        return ch(kube, "SELECT toUInt64OrZero(extract(engine_full, 'non_replicated_deduplication_window = ([0-9]+)')) FROM system.tables "
                        "WHERE database = 'default' AND name = 'krateo_audit_seal'").strip()

    def seal_job(name):
        ch(kube, "INSERT INTO default.krateo_audit SELECT now64(9), 'a', 'b', 'INFO', 'audit', concat('row ', toString(number)), map('a','1'), map('b','2') FROM numbers(3)")
        time.sleep(2)
        kube.kn("create", "job", name, f"--from=cronjob/{seal_cj}")
        w = kube.kn("wait", "--for=condition=complete", f"job/{name}", "--timeout=300s", check_=False)
        logs = kube.kn("logs", f"job/{name}", "--all-containers", "--tail=200", check_=False)
        return w.returncode == 0, logs.stdout + logs.stderr
    seal_cj = next(c["metadata"]["name"] for c in kube.json("get", "cronjob")["items"] if c["metadata"]["name"].endswith("-seal"))
    check(window() == "0", f"before: the seal table has no deduplication window ({window()})")
    done, out = seal_job("aw-seal-1")
    check(done, f"the chart's own seal Job completes ({out[-400:]})")
    check("seal_unguarded" not in out, "the first run does not say seal_unguarded: the grant let it set the window")
    w1 = window()
    check(w1 not in ("", "0"), f"the first run set the deduplication window ({w1})")
    check(ch(kube, "SELECT count() FROM default.krateo_audit_seal").strip() == "1", "the first run wrote exactly one seal")
    done, out = seal_job("aw-seal-2")
    check(done and "seal_unguarded" not in out, f"a second Job completes without a warning ({out[-300:]})")
    check(window() == w1, f"the second run leaves the setting as it was ({window()})")
    check(ch(kube, "SELECT count() FROM default.krateo_audit_seal").strip() == "2", "the second run wrote the second seal")


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


class PortForward:
    def __init__(self, kube, target, remote):
        self.port = free_port()
        self.p = subprocess.Popen(["kubectl", *kube.kc, "-n", NS, "port-forward", target, f"{self.port}:{remote}"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait(f"port-forward {target}", self._up, timeout=60, every=1)

    def _up(self):
        with socket.socket() as s:
            return s.connect_ex(("127.0.0.1", self.port)) == 0

    def close(self):
        self.p.terminate()
        self.p.wait(timeout=10)


def req(port, method, path, body=None, headers=None, form=False):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = dict(headers or {})
    data = None
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    raw = r.read()
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = raw.decode(errors="replace")[:300]
    return r.status, payload, r.getheader("Set-Cookie") or ""


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()[:12]


def unwrap(v):
    return v["data"] if isinstance(v, dict) and "data" in v else v


class HyperDX:
    """The admin's session (port 3000, the app's /api) and access key (port 8000, /api/v2)."""

    def __init__(self, kube, email, password):
        self.kube, self.email, self.password = kube, email, password
        self.app = PortForward(kube, "svc/krateo-clickstack", 3000)
        self.api = PortForward(kube, "svc/krateo-clickstack-api", 8000)
        self.sid = None

    def close(self):
        self.app.close()
        self.api.close()

    def _sid(self, cookie):
        m = re.search(r"connect\.sid=([^;]+)", cookie)
        return m.group(1) if m else None

    def register_or_login(self, register):
        if register:
            st, _, cookie = req(self.app.port, "POST", "/api/register/password",
                                 {"email": self.email, "password": self.password, "confirmPassword": self.password})
        else:
            st, _, cookie = req(self.app.port, "POST", "/api/login/password",
                                 {"email": self.email, "username": self.email, "password": self.password})
        self.sid = self._sid(cookie)
        return st, self.sid is not None

    def session(self, path):
        return req(self.app.port, "GET", path, headers={"Cookie": f"connect.sid={self.sid}"})

    def keys(self):
        _, team, _ = self.session("/api/team")
        _, me, _ = self.session("/api/me")
        return team, me

    def v2(self, method, path, body=None, key=None):
        st, payload, _ = req(self.api.port, method, "/api/v2" + path, body,
                              headers={"Authorization": f"Bearer {key}"})
        return st, unwrap(payload)


# alert-provider's request bodies (internal/hyperdx/hyperdx.go: tileFor, alertBody, EnsureWebhook).
def tile(name, source_id, where, tile_id="count"):
    return {"id": tile_id, "x": 0, "y": 0, "w": 6, "h": 3, "name": name,
            "config": {"displayType": "line", "sourceId": source_id, "asRatio": False, "fillNulls": True,
                       "select": [{"aggFn": "count", "where": where, "whereLanguage": "sql"}]}}


def alert_body(name, dashboard_id, tile_id, webhook_id):
    return {"name": name, "source": "tile", "dashboardId": dashboard_id, "tileId": tile_id,
            "interval": "5m", "threshold": 1, "thresholdType": "above",
            "channel": {"type": "webhook", "webhookId": webhook_id},
            "message": name + " threshold crossed — incident-agent will auto-triage.",
            "numConsecutiveWindows": 2}


ALERT_FIELDS = ["name", "source", "dashboardId", "tileId", "interval", "threshold", "thresholdType",
                "message", "numConsecutiveWindows", "channel"]


def ch_snapshot(kube):
    snap = {"grants": {}, "data": {}}
    snap["users"] = ch(kube, "SELECT name FROM system.users ORDER BY name").split()
    for u in sorted(set(USERS) | set(snap["users"])):
        # A user an older chart did not declare has no grants (SHOW GRANTS for it is an error).
        snap["grants"][u] = ch(kube, f"SHOW GRANTS FOR `{u}`") if u in snap["users"] else ""
    snap["cmp"] = ch(kube, "SELECT name, engine FROM system.databases WHERE name = 'cmp'").strip()
    for t in ("otel_logs", "otel_traces", "krateo_audit"):
        snap["data"][t] = ch(kube, f"SELECT count(), sum(cityHash64(*)) FROM default.{t}").strip()
    return snap


def user_secret(kube, user):
    """The password in the user's chart-generated Secret (clickhouse-<user>-credentials), or None."""
    r = kube.kn("get", "secret", f"clickhouse-{user.replace('_', '-')}-credentials", "-o", "json", check_=False)
    if r.returncode != 0:
        return None
    return base64.b64decode(json.loads(r.stdout)["data"]["password"]).decode()


def secret_password(kube, name):
    """The `password` of a Secret, or None."""
    r = kube.kn("get", "secret", name, "-o", "json", check_=False)
    if r.returncode != 0:
        return None
    return base64.b64decode((json.loads(r.stdout).get("data") or {}).get("password", "")).decode() or None


CONNECTIONS_SCRIPT = (
    'const { MongoClient } = require("mongodb"); const crypto = require("crypto");'
    "(async () => {"
    ' const c = new MongoClient(process.env.MONGO_URI, { serverSelectionTimeoutMS: 15000 });'
    ' try { await c.connect();'
    '  const docs = await c.db().collection("connections").find({}).toArray();'
    '  for (const d of docs) console.log("CONN " + d.username + " " + crypto.createHash("sha256").update(d.password || "").digest("hex"));'
    ' } finally { await c.close().catch(() => {}); }'
    '})().catch((e) => { console.log("ERR " + (e.codeName || e.name)); process.exit(1); });')
assert "'" not in CONNECTIONS_SCRIPT


def stored_connection_hashes(kube):
    """{username: [sha256 of the password HyperDX stored in MongoDB for each connection]}: the hash, never the value."""
    pod = hyperdx_pod(kube)[0]["metadata"]["name"]
    r = kube.kn("exec", pod, "-c", "app", "--", "sh", "-c", f"cd /app && node -e '{CONNECTIONS_SCRIPT}'", check_=False)
    if r.returncode != 0:
        raise RuntimeError(f"connections probe failed: {(r.stdout + r.stderr).strip()[-300:]}")
    out = {}
    for m in re.finditer(r"(?m)^CONN (\S+) ([0-9a-f]{64})$", r.stdout):
        out.setdefault(m.group(1), []).append(m.group(2))
    return out


def login_as(kube, user, password):
    """`SELECT currentUser()` as the user, over the pod's own clickhouse-client; password via env, not argv."""
    r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                f'clickhouse-client --user {user} --password="$0" -q "SELECT currentUser()"', password, check_=False)
    return r.returncode == 0 and r.stdout.strip() == user


def grant_diff(old, new):
    o, n = old.splitlines(), new.splitlines()
    return [f"-{l}" for l in o if l not in n] + [f"+{l}" for l in n if l not in o]


def can_i(kube, sa):
    who = f"system:serviceaccount:{NS}:{sa}"
    out = {}
    for verb, res, ns in (("list", "configmaps", NS), ("watch", "configmaps", NS), ("get", "secrets", NS),
                          ("list", "configmaps", "default"), ("list", "configmaps", "krateo-dashboards"),
                          ("watch", "configmaps", "krateo-dashboards"), ("get", "secrets", "krateo-dashboards")):
        out[f"{verb} {res} -n {ns}"] = kube.k("auth", "can-i", "--as", who, verb, res, "-n", ns, check_=False).stdout.strip()
    return out


def is_server_pod(p):
    """A pod of a long-running workload. A pod a Job owns (the operator's ClickHouse version probe) runs once
    and completes: never Ready, never restarted, and not part of the server, so no restart or Ready
    expectation applies to it."""
    return not any(o.get("kind") == "Job" for o in p["metadata"].get("ownerReferences") or [])


def hyperdx_should_roll(old_template, new_template):
    """(rolls, why): a Deployment rolls its pod iff its pod template changed."""
    if old_template != new_template:
        return True, "the Deployment's pod template differs between the old and the new release"
    return False, "the Deployment's pod template is identical in the old and the new release"


def forbidden_lines(log):
    """The watcher's log lines that report a refused (403) API call. Its lines are JSON with a
    microsecond `time` ("...:35.440374+00:00"), so a bare "403" substring matches timestamps by chance
    (one failing run, 2026-12-01, matched exactly that); only the message is searched, for the status
    as a whole word or the reason the API server gives."""
    out = []
    for line in log.splitlines():
        try:
            msg = str(json.loads(line).get("msg", ""))
        except (ValueError, AttributeError):
            msg = line
        if re.search(r"\b403\b|Forbidden", msg):
            out.append(line)
    return out


def pod_uids(kube):
    out = {}
    for p in kube.json("get", "pods")["items"]:
        if not is_server_pod(p):
            continue
        name = p["metadata"]["name"]
        for prefix in ("krateo-clickstack-clickhouse", "krateo-clickstack-keeper", "krateo-clickstack-mongodb"):
            if name.startswith(prefix):
                restarts = sum(c.get("restartCount", 0) for c in p["status"].get("containerStatuses", []))
                out[name] = (p["metadata"]["uid"], restarts)
    return out


def workload_of(name):
    """The watched workload a pod name belongs to (None: not watched). HyperDX's pod is found by label, not name."""
    for prefix, w in (("krateo-clickstack-clickhouse", "clickhouse"), ("krateo-clickstack-keeper", "keeper"),
                      ("krateo-clickstack-mongodb", "mongodb")):
        if name.startswith(prefix):
            return w
    return None


def pod_state(p):
    """(uid, per-container restartCounts, Ready) of a pod: what one poll sees of it."""
    rs = tuple(sorted((c["name"], c.get("restartCount", 0)) for c in p["status"].get("containerStatuses", [])))
    ready = any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))
    return (p["metadata"]["uid"], rs, ready)


def count_disruptions(states):
    """Disruptions in a sequence of (uid, restartCounts, ready) states of one workload's pod: every UID change
    (the pod was replaced) plus every restartCount increment on a container of a pod that kept its UID (an
    in-place restart) or that a replacement pod's containers have gone through since it started. A replacement
    starts its counts at 0 and does not count again for that; only increments above the previous state do."""
    n = 0
    for (u0, r0, _), (u1, r1, _) in zip(states, states[1:]):
        if u1 != u0:
            n += 1
            n += sum(v for _, v in r1)  # a new pod that has already restarted: each restart is a disruption
        else:
            old = dict(r0)
            n += sum(max(0, v - old.get(k, 0)) for k, v in r1)
    return n


def sequence_text(states):
    return " -> ".join(f"{u[:8]}(restarts {','.join(f'{k}={v}' for k, v in r) or '-'}{'' if ready else ', not Ready'})" for u, r, ready in states)


class Tracker:
    """Polls the watched pods every few seconds from a thread and keeps, per workload, every distinct state
    (uid, restartCounts, Ready) it passed through, so a restart in place that came before a replacement is seen
    (comparing pod UIDs before and after cannot see it)."""

    def __init__(self, kube, every=3):
        self.kube, self.every = kube, every
        self.seq = {}      # workload -> [(uid, restarts, ready)]
        self.at = {}       # workload -> [seconds since start of each state]
        self.last_change = time.time()
        self.t0 = time.time()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def poll(self):
        pods = self.kube.json("get", "pods")["items"]
        seen = {}
        for p in pods:
            if not is_server_pod(p):
                continue
            w = workload_of(p["metadata"]["name"])
            if w is None and (p["metadata"].get("labels") or {}).get("app") == "krateo-clickstack":
                w = "hyperdx"
            if w is None:
                continue
            # A Deployment rolls with old and new pod side by side: the newest pod is the one that stays.
            if w not in seen or p["metadata"]["creationTimestamp"] > seen[w]["metadata"]["creationTimestamp"]:
                seen[w] = p
        for w, p in seen.items():
            st = pod_state(p)
            seq = self.seq.setdefault(w, [])
            if not seq or seq[-1] != st:
                seq.append(st)
                self.at.setdefault(w, []).append(round(time.time() - self.t0))
                self.last_change = time.time()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:  # noqa: BLE001 -- the API server may blip during the roll; poll again
                pass
            self._stop.wait(self.every)

    def start(self):
        self.poll()
        self._t.start()

    def stop(self):
        self._stop.set()
        self._t.join(timeout=30)

    def disruptions(self, w):
        return count_disruptions(self.seq.get(w, []))

    def all_ready(self):
        return bool(self.seq) and all(s[-1][2] for s in self.seq.values())

    def report(self, w):
        seq, at = self.seq.get(w, []), self.at.get(w, [])
        return "; ".join(f"t+{t}s {sequence_text([s])}" for t, s in zip(at, seq))


RECEIVER_SCRIPT = r"""
import gzip, http.server, time
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        if (self.headers.get('transfer-encoding') or '').lower() == 'chunked':
            body = b''
            while True:
                size = int(self.rfile.readline().split(b';')[0].strip() or b'0', 16)
                if size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(size)
                self.rfile.readline()
        else:
            body = self.rfile.read(int(self.headers.get('content-length') or 0))
        if self.headers.get('content-encoding') == 'gzip':
            try:
                body = gzip.decompress(body)
            except Exception:
                pass
        print('POST %s t=%d n=%d name=%d next=%d' % (self.path, time.time(), len(body),
              int(b'krateo-observability' in body), int(b'krateo-observability-next' in body)), flush=True)
        self.send_response(200)
        self.send_header('content-type', 'application/x-protobuf')
        self.send_header('content-length', '0')
        self.end_headers()
    def log_message(self, *a):
        pass
print('listening', flush=True)
http.server.ThreadingHTTPServer(('0.0.0.0', 4318), H).serve_forever()
"""


RECEIVER_IMAGE = "python:3.12-alpine"


def preload_images(new_chart):
    """The receiver's image and the sidecar the NEW chart asks for (clickstack.hyperdx.dashboards.sidecarImage in its values), read from
    the chart and not written a second time here."""
    import re
    text = (pathlib.Path(new_chart) / "values.yaml").read_text()
    m = re.search(r"^\s+sidecarImage:\s*(\S+)\s*$", text, re.M)
    return [RECEIVER_IMAGE] + ([m.group(1).strip("\"'")] if m else [])


def load_into_node(img):
    """Load an image of the host into the kind node and print how it went. One platform only: `kind load docker-image` imports every platform an index
    names, and fails on those that were never pulled (Docker's containerd image store). A failed load stays a warning: the node pulls the image itself."""
    plat = run("docker", "image", "inspect", "-f", "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}", img).stdout.strip()
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory() as d:
        tar = str(pathlib.Path(d) / "image.tar")
        r = run("docker", "save", "--platform", plat, "-o", tar, img, check_=False, timeout=600)
        if r.returncode == 0:
            r = run("kind", "load", "image-archive", "--name", CLUSTER, tar, check_=False, timeout=900)
    if r.returncode == 0:
        print(f"     {img} ({plat}) is loaded into the node ({time.monotonic() - t0:.0f} s)", flush=True)
    else:
        print(f"WARN  could not load {img} ({plat}) into the node; the node will pull it itself: {(r.stderr or r.stdout).strip()[-600:]}", flush=True)


def preload(img):
    """Pull on the host (three tries) unless already there, then load into the kind node. A failed pull stays a warning: the node pulls the image itself."""
    for attempt in range(4):
        if run("docker", "image", "inspect", img, check_=False).returncode == 0:
            return load_into_node(img)
        if attempt == 3:
            break
        time.sleep(5 * attempt)
        r = run("docker", "pull", "-q", img, check_=False, timeout=600)
        if r.returncode != 0:
            print(f"     pull of {img} on the host, try {attempt + 1} of 3: {r.stderr.strip()[-300:]}", flush=True)
    print(f"WARN  could not pull {img} on the host; the node will pull it itself", flush=True)


def start_receiver(kube):
    """A stand-in for the node-local collector on hostPort 4318: logs each OTLP POST, answers 200."""
    kube.k("apply", "-f", "-", input_=json.dumps({
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": "otlp-receiver", "namespace": "default"},
        "spec": {"hostNetwork": True, "containers": [{
            "name": "r", "image": RECEIVER_IMAGE, "imagePullPolicy": "IfNotPresent", "command": ["python", "-u", "-c", RECEIVER_SCRIPT]}]}}))

    def report():
        pod_report(kube, "default", "otlp-receiver")
        r = run("docker", "exec", f"{CLUSTER}-control-plane", "crictl", "images", check_=False, timeout=30)
        repo = RECEIVER_IMAGE.split(":")[0]
        found = [" ".join(x.split()) for x in r.stdout.splitlines() if repo in x]
        print(f"     images in the node with {repo!r} in the name: {found or 'none'}{'' if r.returncode == 0 else ' (' + r.stderr.strip()[-200:] + ')'}", flush=True)

    wait("the OTLP receiver listens", lambda: "listening" in kube.k("logs", "otlp-receiver", "-n", "default", check_=False).stdout,
         timeout=300, report=report)


def receiver_posts(kube):
    """[(path, epoch, names_service, names_next)] for every POST the receiver logged."""
    out = []
    for line in kube.k("logs", "otlp-receiver", "-n", "default", check_=False).stdout.splitlines():
        m = re.match(r"POST (\S+) t=(\d+) n=\d+ name=(\d) next=(\d)", line)
        if m:
            out.append((m.group(1), int(m.group(2)), m.group(3) == "1", m.group(4) == "1"))
    return out


def cr_specs(kube):
    """The specs of the three CRs the stack runs on, as the API serves them."""
    out = {}
    for key, kind, name in (("clickhouse", "clickhouseclusters.clickhouse.com", "krateo-clickstack-clickhouse"),
                            ("keeper", "keeperclusters.clickhouse.com", "krateo-clickstack-keeper"),
                            ("mongodb", "mongodbcommunity.mongodbcommunity.mongodb.com", "krateo-clickstack-mongodb")):
        out[key] = json.loads(kube.kn("get", kind, name, "-o", "json").stdout)["spec"]
    return out


def spec_diff(old, new, path=""):
    """Leaf paths whose value differs, for the log when two specs are not identical."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for k in sorted(set(old) | set(new)):
            out += spec_diff(old.get(k), new.get(k), f"{path}.{k}")
        return out
    return [] if old == new else [f"{path}: {json.dumps(old)[:120]} -> {json.dumps(new)[:120]}"]


DEFAULT_USER_ENV = "CLICKHOUSE_USER_DEFAULT_SHA256_OPEN"
# ClickHouse's server logger, 0.1.70: the operator's own settings.logger, the single definition.
LOGGER = {"level": "information", "size": "100M", "count": 5}
# What the apiserver adds to a logger object from the CRD's own defaults (clickhouse-operator 0.0.7).
LOGGER_CRD_DEFAULTS = {"jsonLogs": False, "logToFile": True}
MONGOD_CONTAINER = {"name": "mongod", "resources": {"requests": {"memory": "512Mi"}, "limits": {"memory": "1Gi"}}}
CACHE_KEY = "storage.wiredTiger.engineConfig.cacheSizeGB"
# max(50% of (RAM - 1 GB), 256 MB) with RAM = the container's 1Gi cgroup limit (or the old 500M): the 256 MB floor.
WT_CACHE_BYTES = 256 * 1024 * 1024
WT_CACHE_TOLERANCE = 1024 * 1024
# No single quote anywhere in it: it travels inside sh -c '...'.
CACHE_SCRIPT = (
    'const { MongoClient } = require("mongodb");'
    "(async () => {"
    ' const c = new MongoClient(process.env.MONGO_URI, { serverSelectionTimeoutMS: 15000 });'
    ' try { await c.connect();'
    '  const s = await c.db("admin").command({ serverStatus: 1 });'
    '  console.log("CACHE_BYTES=" + s.wiredTiger.cache["maximum bytes configured"]);'
    ' } finally { await c.close().catch(() => {}); }'
    '})().catch((e) => { console.log("ERR " + (e.codeName || e.name)); process.exit(1); });')
assert "'" not in CACHE_SCRIPT


def parse_cache_bytes(text):
    """The number in a `CACHE_BYTES=<n>` line of the probe's output, or None."""
    m = re.search(r"(?m)^CACHE_BYTES=(\d+)\s*$", text or "")
    return int(m.group(1)) if m else None


def cache_problems(value):
    """Why a measured 'maximum bytes configured' is not the 256 MiB default; [] when it is (within 1 MiB)."""
    if value is None:
        return ["no CACHE_BYTES value read from the server"]
    if abs(value - WT_CACHE_BYTES) > WT_CACHE_TOLERANCE:
        return [f"maximum bytes configured is {value}, want {WT_CACHE_BYTES} (256 MiB) within {WT_CACHE_TOLERANCE}"]
    return []


def mongod_cache_bytes(kube):
    """mongod's WiredTiger cache size as the running server reports it, read with the app container's mongodb driver
    and the hyperdx user's MONGO_URI (it holds clusterMonitor on admin). Not a mongosh in the mongod container: that
    one is capped and a client there can OOM-kill mongod."""
    pod = hyperdx_pod(kube)[0]["metadata"]["name"]
    r = kube.kn("exec", pod, "-c", "app", "--", "sh", "-c", f"cd /app && node -e '{CACHE_SCRIPT}'", check_=False)
    if r.returncode != 0:
        raise RuntimeError(f"cache probe failed: {(r.stdout + r.stderr).strip()[-300:]}")
    return parse_cache_bytes(r.stdout)


def logger_problems(spec):
    """Why a ClickHouseCluster spec does not have exactly one logger definition (0.1.70); [] when it does."""
    st = spec.get("settings") or {}
    lg = st.get("logger")
    out = []
    if not isinstance(lg, dict):
        return [f"settings.logger is {lg!r}, want {LOGGER}"]
    if {k: lg.get(k) for k in LOGGER} != LOGGER:
        out.append(f"settings.logger is {lg}, want {LOGGER} (the CRD's own defaults aside)")
    extra = {k: v for k, v in lg.items() if k not in LOGGER}
    if any(LOGGER_CRD_DEFAULTS.get(k, object()) != v for k, v in extra.items()):
        out.append(f"settings.logger has fields beyond {sorted(LOGGER)} and the CRD defaults: {extra}")
    if "logger" in (st.get("extraConfig") or {}):
        out.append("settings.extraConfig.logger is still there: a second logger definition")
    return out


PREPROCESSED_CONFIG = "/var/lib/clickhouse/preprocessed_configs/config.xml"
EXTRA_CONFIG = "/etc/clickhouse-server/config.d/99-extra-config.yaml"
EFFECTIVE_LOGGER = {"console": "true", "level": "information", "size": "100M", "count": "5",
                    "log": "/var/log/clickhouse-server/clickhouse-server.log",
                    "errorlog": "/var/log/clickhouse-server/clickhouse-server.err.log"}


def effective_logger_problems(config_xml):
    """Why the server's merged config (preprocessed_configs/config.xml) does not hold exactly ONE <logger>
    section with EFFECTIVE_LOGGER's values; [] when it does. Pure: takes the file's text."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(config_xml)
    except ET.ParseError as e:
        return [f"config.xml does not parse: {e}"]
    loggers = root.findall("logger")
    if len(loggers) != 1:
        return [f"config.xml has {len(loggers)} <logger> sections, want exactly 1"]
    got = {c.tag: (c.text or "").strip() for c in loggers[0]}
    return [f"<logger><{k}> is {got.get(k)!r}, want {v!r}" for k, v in EFFECTIVE_LOGGER.items() if got.get(k) != v]


def extra_config_logger_problems(extra_yaml):
    """[] when config.d/99-extra-config.yaml (the operator's rendering of extraConfig) has no top-level `logger` key."""
    import re
    return ["99-extra-config.yaml still has a `logger` key (a second definition)"] if re.search(r"(?m)^[\"']?logger[\"']?\s*:", extra_yaml) else []


KEEPER_POD = "krateo-clickstack-keeper-keeper-0-0"
# Read from the source, not assumed: the operator (v0.0.7, internal/controller/keeper) sets KEEPER_CONFIG=/etc/clickhouse-keeper/config.yaml and the keeper's `path` to
# KeeperDataPath = /var/lib/clickhouse (internal/validation_constants.go); BaseDaemon.cpp:140 sets the main config directory to the config file's parent, and
# BaseDaemon.cpp:294 calls savePreprocessedConfig(loaded_config, ""), which (ConfigProcessor.cpp, v26.10.3.7-stable) writes <path>/preprocessed_configs/<name with .xml>:
# /var/lib/clickhouse/preprocessed_configs/config.xml, the merged result including config.d/00-config.yaml and 99-extra-config.yaml.
KEEPER_CONFIGS = "/var/lib/clickhouse/preprocessed_configs/config.xml"


def keeper_crash_report_problems(config_xml):
    """0.1.118. Keeper's FINISHED configuration must not send crash reports to the maker: no <send_crash_reports> at all (the server's code leaves it off when
    the block is missing, which is what is MEASURED here), or <enabled> false. Pure: takes the file's text; [] when it holds."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(config_xml)
    except ET.ParseError as e:
        return [f"keeper config does not parse: {e}"]
    blocks = root.findall(".//send_crash_reports")
    bad = [(b.findtext("enabled") or "").strip().lower() for b in blocks]
    return [f"keeper config has send_crash_reports with enabled={v!r}" for v in bad if v != "false"]


def _strip_default_user(old, new):
    """0.1.68. Remove from `new` (in place) what the change adds; return what is wrong with how it adds it."""
    problems = []
    old_env = (old.get("containerTemplate") or {}).get("env") or []
    new_env = (new.get("containerTemplate") or {}).get("env") or []
    old_names = [e.get("name") for e in old_env]
    added = [e for e in new_env if e.get("name") not in old_names]
    # Other named changes add their own env entries and users (an old chart before 0.1.47 gains several); whatever is
    # not claimed by a named change is caught by the final comparison, so only this change's own are required here.
    if DEFAULT_USER_ENV not in [e.get("name") for e in added]:
        problems.append(f"containerTemplate.env gained {[e.get('name') for e in added]}, want {DEFAULT_USER_ENV!r} among them")
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    gained = sorted(set(new_users) - set(old_users))
    if "default" not in gained:
        problems.append(f"settings.extraUsersConfig.users gained {gained}, want 'default' among them")
    if not problems:
        new["containerTemplate"]["env"] = [e for e in new_env if e.get("name") != DEFAULT_USER_ENV]
        del new["settings"]["extraUsersConfig"]["users"]["default"]
    return problems


def _strip_single_logger(old, new):
    """0.1.70. settings.logger set where there was none; settings.extraConfig.logger (LOGGER) gone."""
    problems = []
    old_st, new_st = old.get("settings") or {}, new.get("settings") or {}
    if "logger" in old_st:
        problems.append(f"the old spec already has settings.logger ({old_st['logger']}); not a release that sets it")
    problems += [p for p in logger_problems(new) if "extraConfig" not in p]
    if (old_st.get("extraConfig") or {}).get("logger") != LOGGER:
        problems.append(f"the old settings.extraConfig.logger is {(old_st.get('extraConfig') or {}).get('logger')}, want {LOGGER}")
    if "logger" in (new_st.get("extraConfig") or {}):
        problems.append("settings.extraConfig.logger is still there: a second logger definition")
    if not problems:
        del new["settings"]["logger"]
        new["settings"]["extraConfig"]["logger"] = old["settings"]["extraConfig"]["logger"]
    return problems


def _strip_mongo_memory(old, new):
    """0.1.70 (an upgrade from a release before it). statefulSet.spec.template gains the mongod container; the
    explicit cache size is NOT there before or after (0.1.73 dropped it), so additionalMongodConfig is untouched."""
    problems = []
    old_cfg, new_cfg = old.get("additionalMongodConfig") or {}, new.get("additionalMongodConfig") or {}
    if CACHE_KEY in old_cfg:
        problems.append(f"the old additionalMongodConfig already has {CACHE_KEY} (use mongo-cache-default)")
    if CACHE_KEY in new_cfg:
        problems.append(f"additionalMongodConfig has {CACHE_KEY} ({new_cfg.get(CACHE_KEY)!r}): a mongod config change "
                        f"restarts mongod in place before the pod roll, two disruptions")
    old_sts = (old.get("statefulSet") or {}).get("spec") or {}
    new_sts = (new.get("statefulSet") or {}).get("spec") or {}
    if "template" in old_sts:
        problems.append("the old statefulSet.spec already has a template")
    if new_sts.get("template") != {"spec": {"containers": [MONGOD_CONTAINER]}}:
        problems.append(f"statefulSet.spec.template is {json.dumps(new_sts.get('template'))[:200]}, want exactly the mongod "
                        f"container with requests.memory 512Mi and limits.memory 1Gi")
    if not problems:
        del new["statefulSet"]["spec"]["template"]
    return problems


def _strip_mongo_cache_default(old, new):
    """0.1.73 (an upgrade from 0.1.70-0.1.72). additionalMongodConfig loses cacheSizeGB 0.25 and nothing else, and the
    StatefulSet's template (the resources) is the same on both sides: one in-place mongod restart, no pod roll."""
    problems = []
    old_cfg, new_cfg = old.get("additionalMongodConfig") or {}, new.get("additionalMongodConfig") or {}
    if old_cfg.get(CACHE_KEY) != 0.25:
        problems.append(f"the old additionalMongodConfig {CACHE_KEY} is {old_cfg.get(CACHE_KEY)!r}, want 0.25")
    if CACHE_KEY in new_cfg:
        problems.append(f"additionalMongodConfig still has {CACHE_KEY} ({new_cfg.get(CACHE_KEY)!r})")
    old_tpl = ((old.get("statefulSet") or {}).get("spec") or {}).get("template")
    new_tpl = ((new.get("statefulSet") or {}).get("spec") or {}).get("template")
    if old_tpl != {"spec": {"containers": [MONGOD_CONTAINER]}} or new_tpl != old_tpl:
        problems.append(f"statefulSet.spec.template must be the mongod container's resources on both sides "
                        f"(old {json.dumps(old_tpl)[:120]}, new {json.dumps(new_tpl)[:120]})")
    if not problems:
        new["additionalMongodConfig"][CACHE_KEY] = old_cfg[CACHE_KEY]
    return problems


USAGE_COLLECTOR_ENV = "CLICKHOUSE_USER_USAGE_COLLECTOR_SHA256"
CMP_STARTUP = {"throw_on_error": False, "scripts": [{"query": "CREATE DATABASE IF NOT EXISTS cmp ENGINE = Atomic"}]}
ANALYST_CMP_GRANTS = ", SELECT ON cmp.health_records, SELECT ON showback.usage_records"
SNOWPLOW_SLO_GRANT = ", SELECT ON default.krateo_slo_daily"
OPS_USERS = ["chlog-writer", "chops", "exec_reader"]
OPS_ENVS = ["CLICKHOUSE_USER_CHLOG_WRITER_SHA256", "CLICKHOUSE_USER_CHOPS_SHA256"]


def _shape(v):
    """The key structure of a value, leaves collapsed: two profiles with the same shape differ only in leaf values."""
    return {k: _shape(x) for k, x in v.items()} if isinstance(v, dict) else None


def _strip_env(old, new, names, problems):
    """Remove the env entries `names` from `new`, which must have gained them (and the old must not have had them)."""
    old_names = [e.get("name") for e in (old.get("containerTemplate") or {}).get("env") or []]
    new_env = (new.get("containerTemplate") or {}).get("env") or []
    for n in names:
        if n in old_names:
            problems.append(f"the old containerTemplate.env already has {n}")
        if n not in [e.get("name") for e in new_env]:
            problems.append(f"containerTemplate.env did not gain {n}")
    if not problems:
        new["containerTemplate"]["env"] = [e for e in new_env if e.get("name") not in names]


def _strip_users(old, new, names, problems):
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    for n in names:
        if n in old_users:
            problems.append(f"the old settings.extraUsersConfig.users already has {n}")
        if n not in new_users:
            problems.append(f"settings.extraUsersConfig.users did not gain {n}")
    if not problems:
        for n in names:
            del new_users[n]


def _appended_grants(old, new, user, suffix, problems):
    """`user` differs between old and new in its grants only, and the one GRANT statement is the old one plus `suffix`."""
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get(user), new_users.get(user)
    if o is None or n is None:
        problems.append(f"user {user} missing (old {o is not None}, new {n is not None})")
        return
    og, ng = o.get("grants") or [], n.get("grants") or []
    if len(og) != 1 or len(ng) != 1 or ng[0].get("query") != og[0].get("query", "") + suffix:
        problems.append(f"{user}.grants is {json.dumps(ng)[:200]}, want the old statement plus {suffix!r}")
        return
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append(f"{user} differs beyond its grants")
        return
    n["grants"] = og


def _strip_usage_collector(old, new):
    """0.1.47 (from 0.1.45-0.1.46). ClickHouse gains the usage_collector user and its password variable, analyst reads
    cmp.health_records and showback.usage_records, and extraConfig.startup_scripts creates the `cmp` database. The new
    variable alone rolls ClickHouse once."""
    problems = []
    _strip_env(old, new, [USAGE_COLLECTOR_ENV], problems)
    _strip_users(old, new, ["usage_collector"], problems)
    _appended_grants(old, new, "analyst", ANALYST_CMP_GRANTS, problems)
    old_ex, new_ex = (old.get("settings") or {}).get("extraConfig") or {}, (new.get("settings") or {}).get("extraConfig") or {}
    if SCHEMA_JOB[0]:  # 0.1.99: the cmp database is made by the schema Job; schema-job checks that startup_scripts is gone
        return problems
    if "startup_scripts" in old_ex:
        problems.append("the old extraConfig already has startup_scripts")
    if new_ex.get("startup_scripts") != CMP_STARTUP:
        problems.append(f"extraConfig.startup_scripts is {json.dumps(new_ex.get('startup_scripts'))[:200]}, want only the cmp CREATE DATABASE")
    if not problems:
        del new_ex["startup_scripts"]
    return problems


PORTAL_ROLLUP_ENV = "CLICKHOUSE_USER_PORTAL_ROLLUP_SHA256"
PORTAL_ROLLUP_READS = "".join(f", SELECT ON default.krateo_portal_{t}" for t in ("error_1m", "usage_1m", "hist_1m", "log_stream", "log_services"))


def _strip_portal_rollup(old, new):
    """0.1.78 (from any older release). ClickHouse gains the portal_rollup user and its password variable, and snowplow_reader's
    one GRANT gains SELECT on the five krateo_portal_* rollup tables, at the END of the statement: name this change BEFORE
    ops-users, whose own suffix (krateo_slo_daily) sits before it. The new variable rolls ClickHouse once."""
    problems = []
    _strip_env(old, new, [PORTAL_ROLLUP_ENV], problems)
    _strip_users(old, new, ["portal_rollup"], problems)
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    og = (users(old).get("snowplow_reader") or {}).get("grants") or []
    ng = (users(new).get("snowplow_reader") or {}).get("grants") or []
    if len(og) != 1 or len(ng) != 1:
        problems.append("snowplow_reader must have one GRANT statement on both sides")
    elif "krateo_portal" in og[0].get("query", ""):
        problems.append("the old snowplow_reader statement already reads krateo_portal_* tables")
    elif not ng[0].get("query", "").endswith(PORTAL_ROLLUP_READS):
        problems.append(f"snowplow_reader.grants does not end with the five rollup SELECTs: {json.dumps(ng)[:200]}")
    elif not problems:
        ng[0]["query"] = ng[0]["query"][:-len(PORTAL_ROLLUP_READS)]
    return problems


GATEWAY_WRITER_ENV = "CLICKHOUSE_USER_GATEWAY_WRITER_SHA256"
GATEWAY_WRITER_GRANT = ("GRANT INSERT ON default.otel_metrics_gauge, INSERT ON default.otel_metrics_sum, "
                        "INSERT ON default.otel_metrics_histogram")


def _strip_gateway_writer(old, new):
    """0.1.85 (from any older release). ClickHouse gains the gateway-writer user and its password variable (Secret
    gateway-writer, key password_sha256_hex): the @from_env hash, profile ingest (the profile the billing views add, `default`
    plus materialized_views_ignore_errors, defined by that change), ONE grants item holding INSERT on the
    three metric tables, nothing more. No other user changes. The new variable rolls ClickHouse once."""
    problems = []
    new_env = (new.get("containerTemplate") or {}).get("env") or []
    added = [e for e in new_env if e.get("name") == GATEWAY_WRITER_ENV]
    if added:
        ref = (added[0].get("valueFrom") or {}).get("secretKeyRef") or {}
        if (ref.get("name"), ref.get("key")) != ("gateway-writer", "password_sha256_hex") and ref:
            problems.append(f"{GATEWAY_WRITER_ENV} reads {ref.get('name')}/{ref.get('key')}, want gateway-writer/password_sha256_hex")
    users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    u = users.get("gateway-writer")
    if u is not None:
        if u.get("password_sha256_hex") != {"@from_env": GATEWAY_WRITER_ENV} or u.get("profile") != "ingest":
            problems.append(f"users.gateway-writer password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        if u.get("grants") != [{"query": GATEWAY_WRITER_GRANT}]:
            problems.append(f"users.gateway-writer.grants is {json.dumps(u.get('grants'))[:200]}, want one item: {GATEWAY_WRITER_GRANT}")
        if set(u) - {"password_sha256_hex", "profile", "grants"}:
            problems.append(f"users.gateway-writer has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
    _strip_env(old, new, [GATEWAY_WRITER_ENV], problems)
    _strip_users(old, new, ["gateway-writer"], problems)
    return problems


LLM_USAGE_ENVS = ["CLICKHOUSE_USER_LLM_USAGE_WRITER_SHA256", "CLICKHOUSE_USER_LLM_USAGE_DDL_SHA256"]
LLM_USAGE_USERS = ["llm_usage_writer", "llm_usage_ddl"]
LLM_USAGE_STARTUP = [{"query": "CREATE DATABASE IF NOT EXISTS llm_usage ENGINE = Atomic"}]


def _strip_llm_usage_writer(old, new):
    """0.1.83 (from any older release). ClickHouse gains the users llm_usage_writer and llm_usage_ddl and their two password
    variables, and extraConfig.startup_scripts.scripts gains the llm_usage database at its END (after the cmp one, which an
    older release may not have either: name usage-collector as well, AFTER this one). The view is not created by ClickHouse.
    The new variables roll ClickHouse once."""
    problems = []
    _strip_env(old, new, LLM_USAGE_ENVS, problems)
    _strip_users(old, new, LLM_USAGE_USERS, problems)
    new_ex = (new.get("settings") or {}).get("extraConfig") or {}
    old_ex = (old.get("settings") or {}).get("extraConfig") or {}
    if SCHEMA_JOB[0]:  # 0.1.99: the llm_usage database is made by the schema Job
        return problems
    scripts = list((new_ex.get("startup_scripts") or {}).get("scripts") or [])
    if "llm_usage" in json.dumps(old_ex.get("startup_scripts") or {}):
        problems.append("the old extraConfig.startup_scripts already names llm_usage")
    if scripts[-len(LLM_USAGE_STARTUP):] != LLM_USAGE_STARTUP:
        problems.append(f"extraConfig.startup_scripts does not END with the llm_usage database: {json.dumps(scripts)[:300]}")
    elif not problems:
        scripts = scripts[:-len(LLM_USAGE_STARTUP)]
        if scripts:
            new_ex["startup_scripts"]["scripts"] = scripts
        else:
            del new_ex["startup_scripts"]
    return problems


SANDBOX_ENV = "CLICKHOUSE_USER_SANDBOX_READER_SHA256"
SANDBOX_GRANT = ("GRANT SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum, "
                 "SELECT ON default.otel_metrics_histogram")
SANDBOX_FILTER = {"default": {"otel_metrics_histogram": {"filter": "startsWith(MetricName, 'krateo.usage.')"}}}
_GiB = 1024 ** 3
SANDBOX_PROFILE = {"readonly": 2, "cancel_http_readonly_queries_on_client_close": 1, "max_execution_time": 10, "max_threads": 2,
                   "max_rows_to_read": 20000000, "max_bytes_to_read": 2 * _GiB, "max_memory_usage": _GiB // 2,
                   "max_concurrent_queries_for_user": 8,
                   "constraints": {"max_execution_time": {"max": 10}, "max_threads": {"max": 2}, "max_rows_to_read": {"max": 20000000},
                                   "max_bytes_to_read": {"max": 2 * _GiB}, "max_memory_usage": {"max": _GiB // 2},
                                   "max_concurrent_queries_for_user": {"const": True}}}
SANDBOX_HEADERS = {"Content-Type": "application/json; charset=UTF-8"}
SANDBOX_QUERY = None  # files/sandbox-verdict.sql of the chart under test (main sets it); None skips the byte comparison


def _strip_sandbox_verdict(old, new):
    """0.1.85 (the sandbox verdict, from any older release). containerTemplate.env gains CLICKHOUSE_USER_SANDBOX_READER_SHA256
    (Secret sandbox-reader, key password_sha256_hex); extraUsersConfig.users gains sandbox-reader (@from_env hash, profile
    sandbox_reader, ONE grants item: SELECT on the three metric tables, and the row filter on the histogram table);
    extraUsersConfig.profiles gains sandbox_reader; extraConfig.http_handlers.rule gains exactly ONE rule, right after the
    first (/events): GET /sandbox-verdict, a predefined_query_handler whose query is the chart's files/sandbox-verdict.sql.
    The rest of the rules keep their order, the catch-all `/` last. It rides the same ClickHouse restart as gateway-writer."""
    problems = []
    new_env = (new.get("containerTemplate") or {}).get("env") or []
    for e in new_env:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == SANDBOX_ENV and (ref.get("name"), ref.get("key")) != ("sandbox-reader", "password_sha256_hex"):
            problems.append(f"{SANDBOX_ENV} reads {ref.get('name')}/{ref.get('key')}, want sandbox-reader/password_sha256_hex")
    _strip_env(old, new, [SANDBOX_ENV], problems)
    ost, nst = old.get("settings") or {}, new.get("settings") or {}
    old_users = (ost.get("extraUsersConfig") or {}).get("users") or {}
    new_users = (nst.get("extraUsersConfig") or {}).get("users") or {}
    u = new_users.get("sandbox-reader")
    if u is None or "sandbox-reader" in old_users:
        problems.append("settings.extraUsersConfig.users must gain sandbox-reader")
    else:
        if u.get("password_sha256_hex") != {"@from_env": SANDBOX_ENV} or u.get("profile") != "sandbox_reader":
            problems.append(f"users.sandbox-reader password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        if u.get("grants") != [{"query": SANDBOX_GRANT}]:
            problems.append(f"users.sandbox-reader.grants is {json.dumps(u.get('grants'))[:200]}, want one item: {SANDBOX_GRANT}")
        if u.get("databases") != SANDBOX_FILTER:
            problems.append(f"users.sandbox-reader.databases is {json.dumps(u.get('databases'))[:200]}, want the krateo.usage. row filter on the histogram table")
        if set(u) - {"password_sha256_hex", "profile", "grants", "databases"}:
            problems.append(f"users.sandbox-reader has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants', 'databases'})}")
    old_prof = (ost.get("extraUsersConfig") or {}).get("profiles") or {}
    new_prof = (nst.get("extraUsersConfig") or {}).get("profiles") or {}
    if "sandbox_reader" in old_prof or "sandbox_reader" not in new_prof:
        problems.append("settings.extraUsersConfig.profiles must gain sandbox_reader")
    elif new_prof["sandbox_reader"] != SANDBOX_PROFILE:
        problems.append(f"profiles.sandbox_reader is {json.dumps(new_prof['sandbox_reader'])[:300]}, want the profile with its limits and constraints")
    old_rules = ((ost.get("extraConfig") or {}).get("http_handlers") or {}).get("rule") or []
    new_rules = ((nst.get("extraConfig") or {}).get("http_handlers") or {}).get("rule") or []
    rule_ok = len(new_rules) == len(old_rules) + 1 and len(old_rules) > 0 and new_rules[:1] == old_rules[:1] and new_rules[2:] == old_rules[1:]
    if not rule_ok:
        problems.append(f"http_handlers.rule is {[r.get('url') for r in new_rules]}, want {[r.get('url') for r in old_rules[:1]]} + ['/sandbox-verdict'] + "
                        f"{[r.get('url') for r in old_rules[1:]]}: the old rules unchanged, in order, plus one")
    else:
        r = new_rules[1]
        h = r.get("handler") or {}
        if r.get("url") != "/sandbox-verdict" or r.get("methods") != "GET" or set(r) != {"url", "methods", "handler"}:
            problems.append(f"the new rule is {json.dumps({k: v for k, v in r.items() if k != 'handler'})}, want GET /sandbox-verdict")
        if h.get("type") != "predefined_query_handler" or set(h) != {"type", "query", "http_response_headers"} or h.get("http_response_headers") != SANDBOX_HEADERS:
            problems.append(f"the new rule's handler is {json.dumps({k: v for k, v in h.items() if k != 'query'})}, want a predefined_query_handler with the JSON Content-Type header")
        q = h.get("query")
        if not isinstance(q, str) or "{deadline:DateTime('UTC')}" not in q or not q.rstrip().endswith("FORMAT JSONEachRow"):
            problems.append("the new rule's query is not the verdict statement (no typed deadline placeholder, or not ending in FORMAT JSONEachRow)")
        elif SANDBOX_QUERY is not None and q != SANDBOX_QUERY:
            problems.append("the new rule's query differs from the chart's files/sandbox-verdict.sql")
    if not problems:
        new["containerTemplate"]["env"] = [e for e in new_env if e.get("name") != SANDBOX_ENV]
        del new_users["sandbox-reader"]
        del new_prof["sandbox_reader"]
        del new["settings"]["extraConfig"]["http_handlers"]["rule"][1]
    return problems


BILLING_ENV = "CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256"
BILLING_GRANT = ("GRANT SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum, "
                 "INSERT ON showback.usage_records, INSERT ON cmp.health_records")
INGEST_PROFILE = {"profile": "default", "materialized_views_ignore_errors": 1}
BILLING_OBJECTS = ["DATABASE showback", "TABLE showback.usage_records", "TABLE cmp.health_records",
                   "MATERIALIZED VIEW showback.mv_otel_usage_gauge", "MATERIALIZED VIEW showback.mv_otel_usage_sum",
                   "MATERIALIZED VIEW cmp.mv_otel_health"]


def _strip_billing_views(old, new):
    """0.1.85 (the billing views, from any older release). containerTemplate.env gains CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256
    (Secret billing-mv-definer, key password_sha256_hex); extraUsersConfig.users gains billing-mv-definer (@from_env hash,
    profile default, networks ::1 and 127.0.0.1 as two ip items, ONE grants item: SELECT on the two source metric tables,
    INSERT on the two targets); extraUsersConfig.profiles gains ingest (`default` plus materialized_views_ignore_errors 1),
    which only gateway-writer runs under (checked by its own change); otel_writer keeps its profile (it also feeds the audit
    and trace views, whose failure must fail the insert); extraConfig.startup_scripts.scripts keeps the old list and gains
    exactly six CREATE ... IF NOT EXISTS after it: the showback database, the two target tables and the three views (each view
    DEFINER = billing-mv-definer SQL SECURITY DEFINER, gated by a condition, excluding run-tagged, sandbox-namespace
    (bp-sbx-*) and tenant-less rows). The statements' text is held by tests/billing-views-docker.py."""
    import re
    problems = []
    new_env = (new.get("containerTemplate") or {}).get("env") or []
    for e in new_env:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == BILLING_ENV and (ref.get("name"), ref.get("key")) != ("billing-mv-definer", "password_sha256_hex"):
            problems.append(f"{BILLING_ENV} reads {ref.get('name')}/{ref.get('key')}, want billing-mv-definer/password_sha256_hex")
    _strip_env(old, new, [BILLING_ENV], problems)
    ost, nst = old.get("settings") or {}, new.get("settings") or {}
    old_users = (ost.get("extraUsersConfig") or {}).get("users") or {}
    new_users = (nst.get("extraUsersConfig") or {}).get("users") or {}
    u = new_users.get("billing-mv-definer")
    if u is None or "billing-mv-definer" in old_users:
        problems.append("settings.extraUsersConfig.users must gain billing-mv-definer")
    else:
        if u.get("password_sha256_hex") != {"@from_env": BILLING_ENV} or u.get("profile") != "default":
            problems.append(f"users.billing-mv-definer password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        if u.get("grants") != [{"query": BILLING_GRANT}]:
            problems.append(f"users.billing-mv-definer.grants is {json.dumps(u.get('grants'))[:200]}, want one item: {BILLING_GRANT}")
        if u.get("networks") != {"ip": ["::1", "127.0.0.1"]}:
            problems.append(f"users.billing-mv-definer.networks is {json.dumps(u.get('networks'))}, want {{\"ip\": [\"::1\", \"127.0.0.1\"]}} (it never logs in)")
        if set(u) - {"password_sha256_hex", "profile", "grants", "networks"}:
            problems.append(f"users.billing-mv-definer has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants', 'networks'})}")
    old_prof = (ost.get("extraUsersConfig") or {}).get("profiles") or {}
    new_prof = (nst.get("extraUsersConfig") or {}).get("profiles") or {}
    if "ingest" in old_prof or "ingest" not in new_prof:
        problems.append("settings.extraUsersConfig.profiles must gain ingest")
    elif new_prof["ingest"] != INGEST_PROFILE:
        problems.append(f"profiles.ingest is {json.dumps(new_prof['ingest'])[:200]}, want {json.dumps(INGEST_PROFILE)}")
    if SCHEMA_JOB[0]:  # 0.1.99: the databases, tables and views are made by the schema Job (docs/billing-views.md); the user, env and profile above stay checked
        if not problems:
            del new_users["billing-mv-definer"]
            del new_prof["ingest"]
        return problems
    old_sc = ((ost.get("extraConfig") or {}).get("startup_scripts") or {}).get("scripts") or []
    new_sc = ((nst.get("extraConfig") or {}).get("startup_scripts") or {}).get("scripts") or []
    # The six come last. Before them: the old list, or (an old release with no startup_scripts at all, before 0.1.47) the one
    # script the usage-collector change adds, which that change strips next (name billing-views BEFORE usage-collector).
    n_b = len(BILLING_OBJECTS)
    has_old = "startup_scripts" in (ost.get("extraConfig") or {})
    # An old release from 0.1.83 on already ends with the llm_usage database script, and the new list keeps it LAST,
    # after the six: peel it off both sides (when llm-usage-writer is named, it was stripped from the new side before).
    llm_tail = []
    if old_sc[-len(LLM_USAGE_STARTUP):] == LLM_USAGE_STARTUP and new_sc[-len(LLM_USAGE_STARTUP):] == LLM_USAGE_STARTUP:
        llm_tail = [dict(x) for x in LLM_USAGE_STARTUP]
        old_sc, new_sc = old_sc[:-len(LLM_USAGE_STARTUP)], new_sc[:-len(LLM_USAGE_STARTUP)]
    head, tail = new_sc[:-n_b] if len(new_sc) >= n_b else None, new_sc[-n_b:] if len(new_sc) >= n_b else new_sc
    got = [re.match(r"CREATE (.+?) IF NOT EXISTS (\S+)", x.get("query", "")) for x in tail]
    got = [f"{m.group(1)} {m.group(2)}" if m else "?" for m in got]
    if head != (old_sc if has_old else CMP_STARTUP["scripts"]) or got != BILLING_OBJECTS:
        problems.append(f"startup_scripts.scripts is {len(new_sc)} scripts ending in {got}, want the old list "
                        f"({len(old_sc)} scripts{'' if has_old else ', or the cmp database script when the old spec has none'}) unchanged plus {BILLING_OBJECTS}")
    else:
        for x in tail:
            q = x.get("query", "")
            if "MATERIALIZED VIEW" in q and not ("DEFINER = `billing-mv-definer` SQL SECURITY DEFINER" in q and x.get("condition", "").startswith("SELECT count() = 1 FROM system.tables")
                                                  and "ResourceAttributes['krateo.sandbox.run_id'] = ''" in q and "NOT LIKE 'bp-sbx-%'" in q
                                                  and "ResourceAttributes['krateo.tenant'] != ''" in q):
                problems.append(f"the view script {q.split()[5] if len(q.split()) > 5 else '?'} lacks its DEFINER, condition or exclusions")
            if "MATERIALIZED VIEW" not in q and set(x) != {"query"}:
                problems.append(f"a non-view script carries keys {sorted(set(x))}, want only query")
        if (nst.get("extraConfig") or {}).get("startup_scripts", {}).get("throw_on_error") is not False:
            problems.append("startup_scripts.throw_on_error is not false")
    if not problems:
        del new_users["billing-mv-definer"]
        del new_prof["ingest"]
        new["settings"]["extraConfig"]["startup_scripts"]["scripts"] = head + llm_tail
    return problems


SHOWBACK_ENVS = ["CLICKHOUSE_USER_SHOWBACK_APP_SHA256"]
SHOWBACK_USERS = ["showback_app"]


def _strip_showback_user(old, new):
    """0.1.84 (from any older release). ClickHouse gains the user showback_app and its password variable, nothing else (no
    startup script: the showback service creates its own database). The new variable rolls ClickHouse once."""
    problems = []
    _strip_env(old, new, SHOWBACK_ENVS, problems)
    _strip_users(old, new, SHOWBACK_USERS, problems)
    return problems


DEDUP_TABLES = ["otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
                "otel_metrics_exponential_histogram", "otel_metrics_summary"]
DEDUP_WINDOW = "non_replicated_deduplication_window = 30000"
ADD_TS_COLUMN = "ALTER TABLE default.otel_logs ADD COLUMN IF NOT EXISTS TimestampTime DateTime DEFAULT toDateTime(Timestamp) AFTER Timestamp"


def _strip_otel_dedup_window(old, new):
    """0.1.87 (from any older release). extraConfig.startup_scripts gains, right after the first script (the cmp database), a block
    of fifteen entries, a CREATE TABLE IF NOT EXISTS and an ALTER TABLE ... MODIFY SETTING for each of the seven collector tables,
    all with the window 30000 and condition `SELECT 1` (0.1.89: the otel_logs CREATE has none, carries TimestampTime, and is followed by
    the unconditional ADD COLUMN IF NOT EXISTS script); nothing else changes. The block is removed from the new spec, so the other
    classes see the list they expect."""
    problems = []
    ost, nst = old.get("settings") or {}, new.get("settings") or {}
    old_sc = ((ost.get("extraConfig") or {}).get("startup_scripts") or {}).get("scripts") or []
    new_ex = (nst.get("extraConfig") or {}).get("startup_scripts") or {}
    new_sc = list(new_ex.get("scripts") or [])
    if SCHEMA_JOB[0]:  # 0.1.99: the window is applied by the schema Job; the cluster spec must carry no dedup statement at all
        if "non_replicated_deduplication_window" in json.dumps(nst.get("extraConfig") or {}):
            problems.append("the new extraConfig still carries the dedup window (the schema Job applies it)")
        return problems
    if "non_replicated_deduplication_window" in json.dumps(old_sc):
        problems.append("the old extraConfig.startup_scripts already carries the dedup window")
        return problems
    block = []
    for t in DEDUP_TABLES:
        block += [(f"CREATE TABLE IF NOT EXISTS", t), ("ALTER TABLE", t)]
        if t == "otel_logs":  # 0.1.89: the column script sits between the CREATE and the MODIFY SETTING
            block.insert(len(block) - 1, ("ALTER TABLE ADD COLUMN", t))
    start = next((i for i, x in enumerate(new_sc) if "non_replicated_deduplication_window" in x.get("query", "")), None)
    if start is None:
        problems.append("extraConfig.startup_scripts has no dedup script")
        return problems
    got = new_sc[start:start + len(block)]
    for (verb, t), x in zip(block, got):
        q = " ".join(x.get("query", "").split())
        if verb == "ALTER TABLE ADD COLUMN":
            ok = q == ADD_TS_COLUMN and set(x) == {"query"}
        elif verb.startswith("CREATE") and t == "otel_logs":
            ok = (q.startswith(verb) and q.endswith(DEDUP_WINDOW) and set(x) == {"query"}
                  and q.count("TimestampTime") == 1 and "`TimestampTime` DateTime DEFAULT toDateTime(Timestamp)," in q)
        else:
            ok = (q.startswith(verb) and re.search(r"[`\"]?default[`\"]?\.[`\"]?" + t + r"[`\"]?[ (]", q) is not None and q.endswith(DEDUP_WINDOW)
                  and x.get("condition") == "SELECT 1" and set(x) == {"query", "condition"})
        if not ok:
            problems.append(f"startup script {verb} {t} is not as expected (window 30000, condition SELECT 1): {q[:80]}...{q[-70:]}")
    if len(got) != len(block):
        problems.append(f"the dedup block is {len(got)} scripts, want {len(block)}")
    if start != (1 if new_sc and new_sc[0].get("query") == CMP_STARTUP["scripts"][0]["query"] else 0):
        problems.append(f"the dedup block starts at script {start}, want right after the cmp database script")
    if sum("non_replicated_deduplication_window" in x.get("query", "") for x in new_sc) != len(block) - 1:
        problems.append("a dedup script outside the block")
    if new_ex.get("throw_on_error") is not False:
        problems.append("startup_scripts.throw_on_error is not false")
    if not problems:
        new["settings"]["extraConfig"]["startup_scripts"]["scripts"] = new_sc[:start] + new_sc[start + len(block):]
    return problems


USAGE_DDL_OLD_GRANT = "GRANT CREATE VIEW ON llm_usage.*, SELECT(TimestampTime, ServiceName, LogAttributes) ON default.otel_logs"
USAGE_DDL_NEW_GRANT = ("GRANT CREATE VIEW, DROP VIEW ON llm_usage.*, "
                       "SELECT(TimestampTime, ServiceName, ScopeName, LogAttributes, TraceId, SpanId) ON default.otel_logs")


def _strip_usage_ddl_grant(old, new):
    """0.1.86 (from 0.1.83-0.1.85, which have llm_usage_ddl). llm_usage_ddl's ONE grants item changes from the old statement to
    exactly the new one; the user's other keys are identical. No env variable changes, so ClickHouse rolls only because another
    named change (gateway-writer) rolls it."""
    problems = []
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("llm_usage_ddl"), new_users.get("llm_usage_ddl")
    if o is None or n is None:
        return [f"user llm_usage_ddl missing (old {o is not None}, new {n is not None})"]
    if o.get("grants") != [{"query": USAGE_DDL_OLD_GRANT}]:
        problems.append(f"the old llm_usage_ddl.grants is {json.dumps(o.get('grants'))[:200]}, want one item: {USAGE_DDL_OLD_GRANT}")
    if n.get("grants") != [{"query": USAGE_DDL_NEW_GRANT}]:
        problems.append(f"llm_usage_ddl.grants is {json.dumps(n.get('grants'))[:200]}, want one item: {USAGE_DDL_NEW_GRANT}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("llm_usage_ddl differs beyond its grants")
    if not problems:
        n["grants"] = o["grants"]
    return problems


USAGE_DDL_TIMESTAMP_GRANT = USAGE_DDL_NEW_GRANT.replace("SELECT(TimestampTime, ", "SELECT(Timestamp, TimestampTime, ")


TRACE_TIMES_SUFFIX = ", SELECT ON default.otel_traces_trace_id_ts"


def _strip_timestamp_and_trace_times(old, new):
    """0.1.143 (from any release with snowplow_reader). snowplow_reader's ONE grants item gains TRACE_TIMES_SUFFIX at its end. llm_usage_ddl,
    where the old release has it (0.1.83 and later), has its statement gain the column Timestamp; where it does not, llm-usage-writer adds the
    user whole and is what compares it. Each user's other keys are identical. users.d only. Named FIRST, before every class that reads
    snowplow_reader's suffix and before usage-ddl-grant."""
    problems = _strip_end_suffix_grants(old, new, {"snowplow_reader": TRACE_TIMES_SUFFIX})
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("llm_usage_ddl"), new_users.get("llm_usage_ddl")
    if o is None:
        return problems
    if n is None:
        return problems + ["user llm_usage_ddl missing from the new spec"]
    if o.get("grants") not in ([{"query": USAGE_DDL_OLD_GRANT}], [{"query": USAGE_DDL_NEW_GRANT}]):
        problems.append(f"the old llm_usage_ddl.grants is {json.dumps(o.get('grants'))[:200]}, want one item without Timestamp")
    if n.get("grants") != [{"query": USAGE_DDL_TIMESTAMP_GRANT}]:
        problems.append(f"llm_usage_ddl.grants is {json.dumps(n.get('grants'))[:200]}, want one item: {USAGE_DDL_TIMESTAMP_GRANT}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("llm_usage_ddl differs beyond its grants")
    if not problems:
        # what the older change expects: usage-ddl-grant's new statement where the old spec is older, the old statement itself otherwise
        n["grants"] = [{"query": USAGE_DDL_NEW_GRANT}]
    return problems


SHOWBACK_OLD_GRANT = ("GRANT CREATE DATABASE, CREATE TABLE, CREATE DICTIONARY, DROP TABLE, DROP DICTIONARY, SELECT, INSERT, OPTIMIZE, "
                      "ALTER MODIFY TTL, dictGet, SYSTEM VIEWS ON showback.*, SYSTEM RELOAD DICTIONARY ON *.*")
SHOWBACK_NEW_GRANT = SHOWBACK_OLD_GRANT.replace("ALTER MODIFY TTL, ", "ALTER MODIFY TTL, ALTER ADD COLUMN, ")


def _strip_showback_alter_grant(old, new):
    """0.1.104 (from 0.1.84-0.1.103, which have showback_app). showback_app's ONE grants item changes from the old statement to exactly
    the new one (ALTER ADD COLUMN added); the user's other keys are identical. No env variable changes, so ClickHouse rolls only
    because another named change rolls it."""
    problems = []
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("showback_app"), new_users.get("showback_app")
    if o is None or n is None:
        return [f"user showback_app missing (old {o is not None}, new {n is not None})"]
    if o.get("grants") != [{"query": SHOWBACK_OLD_GRANT}]:
        problems.append(f"the old showback_app.grants is {json.dumps(o.get('grants'))[:300]}, want one item: {SHOWBACK_OLD_GRANT}")
    if n.get("grants") != [{"query": SHOWBACK_NEW_GRANT}]:
        problems.append(f"showback_app.grants is {json.dumps(n.get('grants'))[:300]}, want one item: {SHOWBACK_NEW_GRANT}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("showback_app differs beyond its grants")
    if not problems:
        n["grants"] = o["grants"]
    return problems


SHOWBACK_MIGRATE_GRANT = SHOWBACK_NEW_GRANT.replace("ALTER ADD COLUMN, ", "ALTER ADD COLUMN, ALTER MODIFY ORDER BY, ALTER VIEW MODIFY QUERY, ")


def _strip_showback_migrate_grants(old, new):
    """0.1.111 (from a release that has showback_app, 0.1.84-0.1.110). showback_app's ONE grants item becomes exactly the current statement
    (ALTER MODIFY ORDER BY and ALTER VIEW MODIFY QUERY added after ALTER ADD COLUMN: showback 0.13.x's migrations 019 and 016), nothing else of the
    user changes. The old statement is either the 0.1.84 one (a release before 0.1.104) or the 0.1.104-0.1.110 one; the new spec's item is
    put back to the 0.1.104-0.1.110 statement, so that with showback-alter-grant named AFTER this one (which then sees the statement it
    expects) an old 0.1.84-0.1.103 release composes, and an old 0.1.104-0.1.110 release has nothing left to explain. It is refused when the old spec
    has no showback_app (showback-user adds the user whole, with whatever statement it then has) or already has the new statement. It adds no
    env variable and users.d is reloaded live, so it rides another named change's restart."""
    problems = []
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("showback_app"), new_users.get("showback_app")
    if o is None or n is None:
        return [f"user showback_app missing (old {o is not None}, new {n is not None})"]
    if o.get("grants") == [{"query": SHOWBACK_MIGRATE_GRANT}]:
        problems.append("the old showback_app.grants already has the new statement")
    elif o.get("grants") not in ([{"query": SHOWBACK_OLD_GRANT}], [{"query": SHOWBACK_NEW_GRANT}]):
        problems.append(f"the old showback_app.grants is {json.dumps(o.get('grants'))[:300]}, want one item: {SHOWBACK_OLD_GRANT} (or the one with ALTER ADD COLUMN)")
    if n.get("grants") != [{"query": SHOWBACK_MIGRATE_GRANT}]:
        problems.append(f"showback_app.grants is {json.dumps(n.get('grants'))[:300]}, want one item: {SHOWBACK_MIGRATE_GRANT}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("showback_app differs beyond its grants")
    if not problems:
        n["grants"] = [{"query": SHOWBACK_NEW_GRANT}]
    return problems


AUDIT_IMM_ENV = "CLICKHOUSE_USER_AUDIT_EXPORTER_SHA256"
AUDIT_IMM_SECRET = "clickhouse-audit-exporter-credentials"
AUDIT_SEALER_OLD = ("GRANT SELECT ON default.krateo_audit, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_worm, "
                    "SELECT, INSERT, CREATE TABLE ON default.krateo_audit_seal, CREATE VIEW ON default.krateo_audit_worm_mv")
AUDIT_SEALER_SUFFIX = (", SELECT, INSERT, CREATE TABLE ON default.krateo_audit_checkpoint, "
                       "SELECT, INSERT, CREATE TABLE ON default.krateo_audit_signer_state")
AUDIT_VERIFIER_OLD = ("GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_worm, "
                      "SELECT ON default.krateo_audit_seal, SHOW TABLES ON default.krateo_audit_worm_mv")
AUDIT_VERIFIER_SUFFIX = (", SELECT ON default.krateo_audit_checkpoint, SELECT ON default.krateo_audit_signer_state, "
                         "SELECT ON default.krateo_audit_export")


def _strip_audit_immutability(old, new):
    """0.1.108 (from any release with audit_sealer and audit_verifier). ClickHouse gains the user audit_exporter and its password
    variable (Secret clickhouse-audit-exporter-credentials, key password_sha256_hex); audit_sealer's and audit_verifier's ONE grants
    item each becomes the old statement plus exactly the tables the next krateo-audit-worm releases use; nothing else of either user
    changes. The new variable rolls ClickHouse once."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == AUDIT_IMM_ENV and (ref.get("name"), ref.get("key")) != (AUDIT_IMM_SECRET, "password_sha256_hex"):
            problems.append(f"{AUDIT_IMM_ENV} reads {ref.get('name')}/{ref.get('key')}, want {AUDIT_IMM_SECRET}/password_sha256_hex")
    _strip_env(old, new, [AUDIT_IMM_ENV], problems)
    users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    u = users.get("audit_exporter")
    if u is not None and not any(AUDIT_IMM_ENV in p for p in problems):
        if u.get("password_sha256_hex") != {"@from_env": AUDIT_IMM_ENV} or u.get("profile") != "default":
            problems.append(f"users.audit_exporter password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get("audit_exporter")
        if u.get("grants") != want or not want or len(want) != 1:
            problems.append(f"users.audit_exporter.grants is {json.dumps(u.get('grants'))[:240]}, want the fixture's one item")
        if set(u) - {"password_sha256_hex", "profile", "grants"}:
            problems.append(f"users.audit_exporter has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
    _strip_users(old, new, ["audit_exporter"], problems)
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    for user, old_stmt, suffix in (("audit_sealer", AUDIT_SEALER_OLD, AUDIT_SEALER_SUFFIX),
                                   ("audit_verifier", AUDIT_VERIFIER_OLD, AUDIT_VERIFIER_SUFFIX)):
        if (old_users.get(user) or {}).get("grants") != [{"query": old_stmt}]:
            problems.append(f"the old {user}.grants is {json.dumps((old_users.get(user) or {}).get('grants'))[:300]}, want one item: {old_stmt}")
        _appended_grants(old, new, user, suffix, problems)
    return problems


CRASH_REPORTS = {"enabled": "false", "send_logical_errors": "false"}


def _strip_crash_reports(old, new):
    """0.1.116. ClickHouseCluster settings.extraConfig gains send_crash_reports with both keys "false" and nothing else changes; the
    server reads extraConfig at start, so ClickHouse rolls once."""
    problems = []
    old_ec = (old.get("settings") or {}).get("extraConfig") or {}
    new_ec = (new.get("settings") or {}).get("extraConfig") or {}
    if "send_crash_reports" in old_ec:
        problems.append(f"the old settings.extraConfig already has send_crash_reports ({old_ec['send_crash_reports']})")
    if new_ec.get("send_crash_reports") != CRASH_REPORTS:
        problems.append(f"settings.extraConfig.send_crash_reports is {json.dumps(new_ec.get('send_crash_reports'))}, want {json.dumps(CRASH_REPORTS)}")
    if not problems:
        del new["settings"]["extraConfig"]["send_crash_reports"]
    return problems


AUDIT_SEALER_SETTING = ", ALTER MODIFY SETTING ON default.krateo_audit_seal"


def _strip_audit_sealer_setting(old, new):
    """0.1.116 (from a release with audit_sealer). audit_sealer's ONE grants item becomes the 0.1.108 statement plus exactly
    ALTER MODIFY SETTING ON default.krateo_audit_seal; nothing else of the user changes. The new spec's item is put back to the 0.1.108
    statement, so that audit-immutability, named AFTER this one, composes for a release before 0.1.108, and has nothing left to explain
    for one that already has it. No variable changes and users.d is reloaded live, so it rides another named change's restart."""
    problems = []
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("audit_sealer"), new_users.get("audit_sealer")
    if o is None or n is None:
        return [f"user audit_sealer missing (old {o is not None}, new {n is not None})"]
    stmt_108 = AUDIT_SEALER_OLD + AUDIT_SEALER_SUFFIX
    if o.get("grants") == [{"query": stmt_108 + AUDIT_SEALER_SETTING}]:
        problems.append("the old audit_sealer.grants already has ALTER MODIFY SETTING")
    elif o.get("grants") not in ([{"query": AUDIT_SEALER_OLD}], [{"query": stmt_108}]):
        problems.append(f"the old audit_sealer.grants is {json.dumps(o.get('grants'))[:300]}, want one item: {AUDIT_SEALER_OLD} (or with the checkpoint tables)")
    if n.get("grants") != [{"query": stmt_108 + AUDIT_SEALER_SETTING}]:
        problems.append(f"audit_sealer.grants is {json.dumps(n.get('grants'))[:300]}, want one item: {stmt_108 + AUDIT_SEALER_SETTING}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("audit_sealer differs beyond its grants")
    if not problems:
        n["grants"] = [{"query": stmt_108}]
    return problems


MCP_READER_TELEMETRY = ("GRANT SELECT ON default.otel_logs, SELECT ON default.otel_traces, SELECT ON default.otel_metrics_gauge, "
                        "SELECT ON default.otel_metrics_sum, SELECT ON default.otel_metrics_histogram")
MCP_READER_AUDIT = ", SELECT ON default.krateo_audit"


def _strip_assistants_login_grant(old, new):
    """0.1.119 (from a release with mcp_reader). mcp_reader's ONE grants item loses exactly SELECT ON default.krateo_audit and nothing else of
    the user changes. The new spec's item is put back to the six-table statement, so the rest of the comparison sees no difference. No variable
    changes and users.d is reloaded live, so it rides another named change's restart."""
    problems = []
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = old_users.get("mcp_reader"), new_users.get("mcp_reader")
    if o is None or n is None:
        return [f"user mcp_reader missing (old {o is not None}, new {n is not None})"]
    if o.get("grants") != [{"query": MCP_READER_TELEMETRY + MCP_READER_AUDIT}]:
        problems.append(f"the old mcp_reader.grants is {json.dumps(o.get('grants'))[:300]}, want one item: {MCP_READER_TELEMETRY + MCP_READER_AUDIT}")
    if n.get("grants") != [{"query": MCP_READER_TELEMETRY}]:
        problems.append(f"mcp_reader.grants is {json.dumps(n.get('grants'))[:300]}, want one item: {MCP_READER_TELEMETRY}")
    if {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
        problems.append("mcp_reader differs beyond its grants")
    if not problems:
        n["grants"] = [{"query": MCP_READER_TELEMETRY + MCP_READER_AUDIT}]
    return problems


PORTAL_WAIT_END = {"http_wait_end_of_query": 1, "http_response_buffer_size": 4194304}
PORTAL_MAX_SECONDS = 9  # the third value of the class: max_execution_time and its constraint's max, which a page step of snowplow (10 s) must outlast


PORTAL_ERRORS = {"http_write_exception_in_output_format": 0, "timeout_overflow_mode": "throw"}


def _strip_portal_error_settings(old, new):
    """0.1.139 (from a release with portal_reader_snowplow). The profile gains exactly the two settings of PORTAL_ERRORS, the server's defaults
    written out; anything else in it is for the general comparison to find. No variable changes and users.d is reloaded live, so ClickHouse is not
    rolled by it."""
    problems = []
    prof = lambda x: (((x.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}).get("portal_reader_snowplow")
    o, n = prof(old), prof(new)
    if o is None or n is None:
        return [f"profile portal_reader_snowplow missing (old {o is not None}, new {n is not None})"]
    for key, want in PORTAL_ERRORS.items():
        if key in o:
            problems.append(f"the old portal_reader_snowplow already has {key} ({json.dumps(o[key])})")
        if n.get(key) != want or isinstance(n.get(key), bool):
            problems.append(f"portal_reader_snowplow.{key} is {json.dumps(n.get(key))}, want {json.dumps(want)}")
    if not problems:
        for key in PORTAL_ERRORS:
            del n[key]
    return problems


def _strip_portal_wait_end(old, new):
    """0.1.120 (from a release with portal_reader_snowplow). The profile gains exactly http_wait_end_of_query 1 and http_response_buffer_size
    4194304, and its max_execution_time and that setting's constraint max are both 9 (snowplow's page step waits 10 s); nothing else changes in
    it (a value or a key beyond them is for the general comparison to find). The new profile is put back to the old key set and the old time
    limits. No variable changes and users.d is reloaded live, so it rides another named change's restart."""
    problems = []
    old_prof = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}
    new_prof = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}
    o, n = old_prof.get("portal_reader_snowplow"), new_prof.get("portal_reader_snowplow")
    if o is None or n is None:
        return [f"profile portal_reader_snowplow missing (old {o is not None}, new {n is not None})"]
    for key, want in PORTAL_WAIT_END.items():
        if key in o:
            problems.append(f"the old portal_reader_snowplow already has {key} ({json.dumps(o[key])})")
        if n.get(key) != want or isinstance(n.get(key), bool):
            problems.append(f"portal_reader_snowplow.{key} is {json.dumps(n.get(key))}, want {json.dumps(want)}")
    cmax = lambda p: ((p.get("constraints") or {}).get("max_execution_time") or {}).get("max")
    if n.get("max_execution_time") != PORTAL_MAX_SECONDS or isinstance(n.get("max_execution_time"), bool):
        problems.append(f"portal_reader_snowplow.max_execution_time is {json.dumps(n.get('max_execution_time'))}, want {PORTAL_MAX_SECONDS}")
    if cmax(n) != PORTAL_MAX_SECONDS or isinstance(cmax(n), bool):
        problems.append(f"portal_reader_snowplow constraint max_execution_time max is {json.dumps(cmax(n))}, want {PORTAL_MAX_SECONDS}")
    if "max_execution_time" not in o or cmax(o) is None:
        problems.append("the old portal_reader_snowplow has no max_execution_time with a constraint max to compare")
    if not problems:
        for key in PORTAL_WAIT_END:
            del n[key]
        n["max_execution_time"] = o["max_execution_time"]
        n["constraints"]["max_execution_time"]["max"] = cmax(o)
    return problems


AEU = {"audit_export_verifier": ("CLICKHOUSE_USER_AUDIT_EXPORT_VERIFIER_SHA256", "clickhouse-audit-export-verifier-credentials", "default"),
       "audit_export_reader": ("CLICKHOUSE_USER_AUDIT_EXPORT_READER_SHA256", "clickhouse-audit-export-reader-credentials", "audit_readonly")}


def _strip_audit_export_users(old, new):
    """0.1.113 (from any release). ClickHouse gains the users audit_export_verifier (profile default) and audit_export_reader (profile
    audit_readonly), each with its password variable (Secret clickhouse-audit-export-<verifier|reader>-credentials, key password_sha256_hex),
    `@from_env`, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json holds for it. Nothing else changes (the
    grants of audit_exporter and backup change too, but those are the audit-immutability and backup-user classes' statements: the fixture).
    The new variables roll ClickHouse once."""
    problems = []
    for user, (env, secret, profile) in AEU.items():
        for e in (new.get("containerTemplate") or {}).get("env") or []:
            ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
            if e.get("name") == env and (ref.get("name"), ref.get("key")) != (secret, "password_sha256_hex"):
                problems.append(f"{env} reads {ref.get('name')}/{ref.get('key')}, want {secret}/password_sha256_hex")
        _strip_env(old, new, [env], problems)
        u = (((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}).get(user)
        if u is not None and not any(env in p for p in problems):
            if u.get("password_sha256_hex") != {"@from_env": env} or u.get("profile") != profile:
                problems.append(f"users.{user} password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}, want {profile}")
            want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get(user)
            if u.get("grants") != want or not want or len(want) != 1:
                problems.append(f"users.{user}.grants is {json.dumps(u.get('grants'))[:300]}, want the fixture's one item")
            if set(u) - {"password_sha256_hex", "profile", "grants"}:
                problems.append(f"users.{user} has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
        _strip_users(old, new, [user], problems)
    return problems


ACU = {"audit_comparer": ("CLICKHOUSE_USER_AUDIT_COMPARER_SHA256", "clickhouse-audit-comparer-credentials", "audit_readonly")}


def _strip_audit_comparer_user(old, new):
    """The user audit_comparer (krateo-audit-worm's compare job; profile audit_readonly): ClickHouse gains its password variable (Secret
    clickhouse-audit-comparer-credentials, key password_sha256_hex), `@from_env`, and ONE grants item that is exactly the statement
    tests/fixtures/clickhouse-users-grants.json holds for it (SELECT on the source, the copy and the seal table). Nothing else changes. The new
    variable rolls ClickHouse once."""
    problems = []
    for user, (env, secret, profile) in ACU.items():
        for e in (new.get("containerTemplate") or {}).get("env") or []:
            ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
            if e.get("name") == env and (ref.get("name"), ref.get("key")) != (secret, "password_sha256_hex"):
                problems.append(f"{env} reads {ref.get('name')}/{ref.get('key')}, want {secret}/password_sha256_hex")
        _strip_env(old, new, [env], problems)
        u = (((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}).get(user)
        if u is not None and not any(env in p for p in problems):
            if u.get("password_sha256_hex") != {"@from_env": env} or u.get("profile") != profile:
                problems.append(f"users.{user} password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}, want {profile}")
            want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get(user)
            if u.get("grants") != want or not want or len(want) != 1:
                problems.append(f"users.{user}.grants is {json.dumps(u.get('grants'))[:300]}, want the fixture's one item")
            if set(u) - {"password_sha256_hex", "profile", "grants"}:
                problems.append(f"users.{user} has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
        _strip_users(old, new, [user], problems)
    return problems


PP_APP_ENV, PP_APP_SECRET = "CLICKHOUSE_USER_APP_PASSWORD", "clickhouse-app-credentials"
PP_OTEL_ENV, PP_OTEL_SECRET = "CLICKHOUSE_USER_OTELCOLLECTOR_PASSWORD", "otel-clickhouse-credentials"
PP_DEFAULT_CLOSED = {"@replace": "replace", "password_sha256_hex": {"@from_env": "CLICKHOUSE_USER_DEFAULT_SHA256"}, "networks": {"ip": ["::1", "127.0.0.1"]},
                     "profile": "default", "quota": "default", "grants": [{"query": "GRANT ALL ON *.*"}]}


def _strip_published_passwords(old, new):
    """0.1.112 (from any release). ClickHouse's users app and otelcollector, upstream's, stop carrying a literal password: each `password` becomes
    {"@from_env": <variable>} (CLICKHOUSE_USER_APP_PASSWORD from Secret clickhouse-app-credentials, CLICKHOUSE_USER_OTELCOLLECTOR_PASSWORD from Secret
    otel-clickhouse-credentials, both key `password`), and the two variables join containerTemplate.env; nothing else of either user changes. When
    the old spec has the user `default` it is OPEN and the new one is exactly the CLOSED form (global.clickhouseDefaultUser.closed is true now). The
    new variables roll ClickHouse once. An old release before 0.1.68 has no `default`: name default-user as well."""
    problems = []
    refs = {PP_APP_ENV: (PP_APP_SECRET, "password"), PP_OTEL_ENV: (PP_OTEL_SECRET, "password")}
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        if e.get("name") in refs:
            ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
            if (ref.get("name"), ref.get("key")) != refs[e["name"]]:
                problems.append(f"{e['name']} reads {ref.get('name')}/{ref.get('key')}, want {refs[e['name']][0]}/{refs[e['name']][1]}")
    _strip_env(old, new, list(refs), problems)
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    new_users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    for user, var in (("app", PP_APP_ENV), ("otelcollector", PP_OTEL_ENV)):
        o, n = old_users.get(user), new_users.get(user)
        if o is None or n is None:
            problems.append(f"user {user} missing (old {o is not None}, new {n is not None})")
            continue
        if not isinstance(o.get("password"), str) or not o["password"]:
            problems.append(f"the old {user}.password is not a literal string ({type(o.get('password')).__name__})")
        if n.get("password") != {"@from_env": var}:
            problems.append(f"{user}.password is {json.dumps(n.get('password'))[:80]}, want {{\"@from_env\": \"{var}\"}}")
        elif not problems:
            n["password"] = o["password"]
    if "default" in old_users:
        if old_users["default"].get("password_sha256_hex") != {"@from_env": DEFAULT_USER_ENV}:
            problems.append("the old default user is not the OPEN form (hash from the _OPEN variable)")
        if new_users.get("default") != PP_DEFAULT_CLOSED:
            problems.append(f"default is {json.dumps(new_users.get('default'))[:300]}, want exactly the CLOSED form")
        elif not problems:
            new_users["default"] = old_users["default"]
    return problems


BK_ENV = "CLICKHOUSE_USER_BACKUP_SHA256"
BK_SECRET = "clickhouse-backup-credentials"
BK_PROFILE = {"readonly": 0, "max_execution_time": 21600, "max_threads": 4, "max_concurrent_queries_for_user": 8, "max_memory_usage": 2147483648,
              "constraints": {"max_execution_time": {"max": 21600}, "max_threads": {"max": 4}, "max_concurrent_queries_for_user": {"const": True},
                              "max_memory_usage": {"max": 2147483648}}}


def _strip_backup_user(old, new):
    """0.1.112 (from any release). ClickHouse gains the user backup, its password variable (Secret clickhouse-backup-credentials, key
    password_sha256_hex) and its settings profile `backup` (BACKUP_PROFILE: 6 h, 2 GiB, 4 threads, 8 queries); the user is `@from_env`, profile
    backup, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json holds for it. Nothing else changes. The new
    variable rolls ClickHouse once."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == BK_ENV and (ref.get("name"), ref.get("key")) != (BK_SECRET, "password_sha256_hex"):
            problems.append(f"{BK_ENV} reads {ref.get('name')}/{ref.get('key')}, want {BK_SECRET}/password_sha256_hex")
    _strip_env(old, new, [BK_ENV], problems)
    euc = (new.get("settings") or {}).get("extraUsersConfig") or {}
    u = (euc.get("users") or {}).get("backup")
    if u is not None and not any(BK_ENV in p for p in problems):
        if u.get("password_sha256_hex") != {"@from_env": BK_ENV} or u.get("profile") != "backup":
            problems.append(f"users.backup password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get("backup")
        if u.get("grants") != want or not want or len(want) != 1:
            problems.append(f"users.backup.grants is {json.dumps(u.get('grants'))[:300]}, want the fixture's one item")
        if set(u) - {"password_sha256_hex", "profile", "grants"}:
            problems.append(f"users.backup has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
    _strip_users(old, new, ["backup"], problems)
    old_pr = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}
    new_pr = euc.get("profiles") or {}
    if "backup" in old_pr or "backup" not in new_pr:
        problems.append("profiles.backup must be absent before and present after")
    elif new_pr["backup"] != BK_PROFILE:
        problems.append(f"profiles.backup is {json.dumps(new_pr['backup'])[:300]}, want {json.dumps(BK_PROFILE)[:300]}")
    if not problems:
        del new_pr["backup"]
    return problems


MW_ENV = "CLICKHOUSE_USER_MAINTENANCE_SYNC_SHA256"
MW_SECRET = "clickhouse-maintenance-sync-credentials"
MW_HYPERDX_SUFFIX = ", SELECT ON default.krateo_maintenance_windows"
MW_DDL_SUFFIX = ", CREATE TABLE ON default.krateo_maintenance_windows"


def _strip_maintenance_windows(old, new):
    """0.1.109 (from any release with hyperdx). ClickHouse gains the user maintenance_sync and its password variable (Secret
    clickhouse-maintenance-sync-credentials, key password_sha256_hex); hyperdx's ONE grants item gains SELECT on the windows table, and chart_ddl's
    (when the old spec has the user) gains CREATE TABLE on it; nothing else of either user changes. The new variable rolls ClickHouse once."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == MW_ENV and (ref.get("name"), ref.get("key")) != (MW_SECRET, "password_sha256_hex"):
            problems.append(f"{MW_ENV} reads {ref.get('name')}/{ref.get('key')}, want {MW_SECRET}/password_sha256_hex")
    _strip_env(old, new, [MW_ENV], problems)
    users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    u = users.get("maintenance_sync")
    if u is not None and not any(MW_ENV in p for p in problems):
        if u.get("password_sha256_hex") != {"@from_env": MW_ENV} or u.get("profile") != "default":
            problems.append(f"users.maintenance_sync password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get("maintenance_sync")
        if u.get("grants") != want or not want or len(want) != 1:
            problems.append(f"users.maintenance_sync.grants is {json.dumps(u.get('grants'))[:240]}, want the fixture's one item")
        if set(u) - {"password_sha256_hex", "profile", "grants"}:
            problems.append(f"users.maintenance_sync has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
    _strip_users(old, new, ["maintenance_sync"], problems)
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    _appended_grants(old, new, "hyperdx", MW_HYPERDX_SUFFIX, problems)
    if "chart_ddl" in old_users:
        _appended_grants(old, new, "chart_ddl", MW_DDL_SUFFIX, problems)
    return problems


PAGE_USERS = {"page_feed": ("CLICKHOUSE_USER_PAGE_FEED_SHA256", "clickhouse-page-feed-credentials", True),
              "page_view": ("CLICKHOUSE_USER_PAGE_VIEW_SHA256", "clickhouse-page-view-credentials", True),
              "page_ddl": ("CLICKHOUSE_USER_PAGE_DDL_SHA256", "clickhouse-page-ddl-credentials", False)}
PAGE_SNOWPLOW_SUFFIX = ", SELECT ON default.krateo_audit_page, SELECT ON default.page_check"
PAGE_HYPERDX_SUFFIX = ", SELECT ON default.page_check"


def _strip_audit_page_table(old, new):
    """0.1.129 (from any release with snowplow_reader and hyperdx). ClickHouse gains the users page_feed, page_view (the two DEFINERs of the audit
    page's views: localhost only, as billing-mv-definer) and page_ddl (the schema Job's second login) with their three password variables (Secrets
    clickhouse-page-feed-credentials, clickhouse-page-view-credentials, clickhouse-page-ddl-credentials, key password_sha256_hex); snowplow_reader's
    ONE grants item gains SELECT on the page's view and its check table at its end, hyperdx's gains SELECT on the check table; nothing else of any user
    changes, and chart_ddl is NOT touched (it has no right on krateo_audit). The new variables roll ClickHouse once. Name this change BEFORE
    slo-maintenance-grants, maintenance-windows, portal-rollup and ops-users: its two suffixes are the outermost."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        for user, (env_name, secret, _local) in PAGE_USERS.items():
            if e.get("name") == env_name and (ref.get("name"), ref.get("key")) != (secret, "password_sha256_hex"):
                problems.append(f"{env_name} reads {ref.get('name')}/{ref.get('key')}, want {secret}/password_sha256_hex")
    _strip_env(old, new, [v[0] for v in PAGE_USERS.values()], problems)
    users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    fixture = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]
    for user, (env_name, _secret, local) in PAGE_USERS.items():
        u = users.get(user)
        if u is None or any(env_name in p for p in problems):
            continue
        if u.get("password_sha256_hex") != {"@from_env": env_name} or u.get("profile") != "default":
            problems.append(f"users.{user} password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        want = fixture.get(user)
        if u.get("grants") != want or not want or len(want) != 1:
            problems.append(f"users.{user}.grants is {json.dumps(u.get('grants'))[:240]}, want the fixture's one item")
        if local and u.get("networks") != {"ip": ["::1", "127.0.0.1"]}:
            problems.append(f"users.{user}.networks is {json.dumps(u.get('networks'))}, want {{\"ip\": [\"::1\", \"127.0.0.1\"]}} (it never logs in)")
        extra = set(u) - {"password_sha256_hex", "profile", "grants"} - ({"networks"} if local else set())
        if extra:
            problems.append(f"users.{user} has other keys: {sorted(extra)}")
    _strip_users(old, new, list(PAGE_USERS), problems)
    problems += _strip_end_suffix_grants(old, new, {"snowplow_reader": PAGE_SNOWPLOW_SUFFIX, "hyperdx": PAGE_HYPERDX_SUFFIX})
    return problems


PAGE_STATE_SUFFIX = ", SELECT ON default.krateo_audit_page_state, SELECT ON default.page_check_3"   # snowplow_reader's
PAGE_STATE_HYPERDX = (", SELECT ON default.page_check_3", PAGE_HYPERDX_SUFFIX)   # what this version has, what 0.1.144 had
# the whole statements of 0.1.134 to 0.1.144 (page_ddl before 0.1.134: without the two DROP VIEW at the end, which security-log-table adds)
PAGE_STATE_BEFORE = {
    "page_ddl": ("GRANT SELECT ON default.krateo_audit, CREATE TABLE, SELECT, INSERT ON default.krateo_audit_page_data, CREATE TABLE, SELECT, INSERT ON default.page_check"
                 ", CREATE VIEW, DROP VIEW, ALTER VIEW MODIFY QUERY, ALTER MODIFY COMMENT ON default.krateo_audit_page, CREATE VIEW, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, ALTER MODIFY COMMENT ON default.rv_page, CREATE VIEW, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, ALTER MODIFY COMMENT ON default.rv_check"
                 ", SET DEFINER ON page_feed, SET DEFINER ON page_view, DROP VIEW ON default.rv_page, DROP VIEW ON default.rv_check"),
    "page_feed": "GRANT SELECT ON default.krateo_audit, SELECT, INSERT ON default.krateo_audit_page_data, SELECT, INSERT ON default.page_check",
    "page_view": "GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_page_data"}


def _strip_audit_page_state(old, new):
    """0.1.145, its names since 0.1.146 (from any release before 0.1.145 with snowplow_reader and hyperdx). snowplow_reader's ONE grants item gains its suffix at the end; hyperdx's reads page_check_3 in the
    place of page_check; page_ddl, page_feed and page_view, where the old release has them, hold exactly the fixture's statement, which is then compared as the one of
    0.1.144. Nothing else of the users changes. (Where the old release does not have the three, audit-page-table adds them and compares the whole statement with the
    fixture.) No variable, users.d only. Name this change FIRST: its suffix is the outermost."""
    problems = []
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    fixture = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]
    for user, before in PAGE_STATE_BEFORE.items():
        o, n = users(old).get(user), users(new).get(user)
        if o is None:
            continue
        if n is None or n.get("grants") != fixture.get(user) or "page_check_3" in json.dumps(o.get("grants")):
            problems.append(f"{user}.grants is {json.dumps((n or {}).get('grants'))[:300]}, want the fixture's, and the old one without page_check_3")
            continue
        n["grants"] = [{"query": before}]
    was, now = (((users(x).get("hyperdx") or {}).get("grants") or [{}]) for x in (old, new))
    if len(now) != 1 or now[0].get("query", "").count(PAGE_STATE_HYPERDX[0]) != 1 or "page_check_3" in json.dumps(was):
        problems.append(f"hyperdx.grants is {json.dumps(now)[:300]}, want SELECT on page_check_3 once, and the old one without it")
    else:
        now[0]["query"] = now[0]["query"].replace(*PAGE_STATE_HYPERDX)
    return problems + _strip_end_suffix_grants(old, new, {"snowplow_reader": PAGE_STATE_SUFFIX})


SECURITY_USERS = {"security_writer": ("CLICKHOUSE_USER_SECURITY_WRITER_SHA256", "clickhouse-security-writer-credentials", "default", False),
                  "security_reader": ("CLICKHOUSE_USER_SECURITY_READER_SHA256", "clickhouse-security-reader-credentials", "audit_readonly", False),
                  "security_check": ("CLICKHOUSE_USER_SECURITY_CHECK_SHA256", "clickhouse-security-check-credentials", "default", True)}
SECURITY_SUFFIXES = {
    "hyperdx": ", SELECT ON default.security_log_check",
    "backup": ", BACKUP, SELECT ON krateo_security.krateo_security_logs",
    "page_ddl": ", DROP VIEW ON default.rv_page, DROP VIEW ON default.rv_check",
    "chart_ddl": (", CREATE DATABASE ON krateo_security.*, CREATE TABLE, SELECT(Source, Timestamp) ON krateo_security.krateo_security_logs, "
                  "CREATE TABLE, SELECT, INSERT ON default.security_log_check, SELECT(Body, ResourceAttributes, ScopeName, Timestamp) ON default.otel_logs, "
                  "CREATE VIEW, ALTER VIEW MODIFY QUERY, ALTER VIEW MODIFY REFRESH, ALTER MODIFY COMMENT ON krateo_security.rv_security_log_check, "
                  "CREATE VIEW, DROP VIEW, SELECT ON krateo_security.v_security_rows, CREATE VIEW, DROP VIEW, SELECT ON krateo_security.v_otel_rows, "
                  "SET DEFINER ON security_check")}


def _strip_security_log_table(old, new):
    """0.1.134 (from any release with hyperdx). ClickHouse gains the users security_writer, security_reader and security_check (a DEFINER: localhost
    only) with their three password variables (Secrets clickhouse-security-*-credentials, key password_sha256_hex); the ONE grants item of hyperdx, and
    of backup, page_ddl and chart_ddl where the old release has them, gains its suffix at the end; nothing else of any user changes. (Where the old
    release does not have one of the three, the change that adds it compares the whole statement with the fixture.) The new variables roll ClickHouse
    once. Name this change FIRST: its suffixes are the outermost."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        for env_name, secret, _profile, _local in SECURITY_USERS.values():
            if e.get("name") == env_name and (ref.get("name"), ref.get("key")) != (secret, "password_sha256_hex"):
                problems.append(f"{env_name} reads {ref.get('name')}/{ref.get('key')}, want {secret}/password_sha256_hex")
    _strip_env(old, new, [v[0] for v in SECURITY_USERS.values()], problems)
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    fixture = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]
    for user, (env_name, _secret, profile, local) in SECURITY_USERS.items():
        u = users(new).get(user)
        if u is None:
            continue   # _strip_users names it
        want = {"password_sha256_hex": {"@from_env": env_name}, "profile": profile, "grants": fixture.get(user)}
        if local:
            want["networks"] = {"ip": ["::1", "127.0.0.1"]}
        if u != want:
            problems.append(f"users.{user} is {json.dumps(u)[:300]}, want {json.dumps(want)[:300]}")
    _strip_users(old, new, list(SECURITY_USERS), problems)
    problems += _strip_end_suffix_grants(old, new, {u: s for u, s in SECURITY_SUFFIXES.items() if u == "hyperdx" or u in users(old)})
    return problems


OTELCOLLECTOR_UPSTREAM = "GRANT SELECT,INSERT,CREATE,SHOW ON default.*"
COLLECTOR_VIEWS_SUFFIX = ", SHOW TABLES ON default.krateo_audit_worm_mv"


def _strip_collector_user_grants(old, new):
    """0.1.138 (from any release). otelcollector's ONE grants item, upstream's statement, becomes exactly the fixture's; chart_ddl's, where the old release
    has that user, gains SHOW TABLES on krateo_audit_worm_mv at its end (where it does not, schema-job compares the whole statement with the
    fixture). Nothing else of either user changes. No env variable changes and users.d is reloaded live, so ClickHouse is not rolled by it.
    Name this change FIRST: its suffix is the outermost."""
    problems = []
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    o, n = users(old).get("otelcollector"), users(new).get("otelcollector")
    if o is None or n is None:
        return [f"user otelcollector missing (old {o is not None}, new {n is not None})"]
    want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["otelcollector"]
    if o.get("grants") != [{"query": OTELCOLLECTOR_UPSTREAM}]:
        problems.append(f"the old otelcollector.grants is {json.dumps(o.get('grants'))[:300]}, want one item: {OTELCOLLECTOR_UPSTREAM}")
    if n.get("grants") != want:
        problems.append(f"otelcollector.grants is {json.dumps(n.get('grants'))[:300]}, want the fixture's: {json.dumps(want)[:300]}")
    if not problems:
        n["grants"] = [{"query": OTELCOLLECTOR_UPSTREAM}]   # its password is published-passwords' to compare; the final comparison holds the rest
    if "chart_ddl" in users(old):
        problems += _strip_end_suffix_grants(old, new, {"chart_ddl": COLLECTOR_VIEWS_SUFFIX})
    return problems


SLO_SNOWPLOW_SUFFIX = ", SELECT ON default.krateo_maintenance_windows"
SLO_ROLLUP_OLD = ("GRANT SELECT ON default.otel_metrics_sum, SELECT ON default.otel_metrics_histogram, SELECT, INSERT, CREATE TABLE, ALTER MODIFY TTL ON "
                  "default.krateo_slo_daily, CREATE VIEW ON default.krateo_slo_daily_mv")
SLO_ROLLUP_SUFFIX = (", SELECT ON default.krateo_maintenance_windows, ALTER ADD COLUMN, ALTER MODIFY ORDER BY ON default.krateo_slo_daily, "
                     "DROP VIEW ON default.krateo_slo_daily_mv")


def _strip_slo_maintenance_grants(old, new):
    """0.1.110 (from a release with slo_rollup and snowplow_reader). snowplow_reader's ONE grants item is the old statement plus SELECT on the
    windows table; slo_rollup's ONE grants item is exactly SLO_ROLLUP_OLD plus the migration and the maintenance read; nothing else of either
    user changes. No env variable changes, so ClickHouse rolls only because another named change rolls it."""
    problems = []
    # snowplow_reader: the suffix is stripped from the END of the new statement rather than compared with old + suffix, so that this
    # change composes with portal-rollup and ops-users, which also append to that statement. Name this change BEFORE them: its suffix
    # is the outermost. Whatever is left must then match the old statement (by those changes, or by the final spec comparison).
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    so, sn = users(old).get("snowplow_reader"), users(new).get("snowplow_reader")
    if so is None or sn is None:
        problems.append(f"user snowplow_reader missing (old {so is not None}, new {sn is not None})")
    else:
        og, ng = so.get("grants") or [], sn.get("grants") or []
        if len(og) != 1 or len(ng) != 1:
            problems.append("snowplow_reader must have one GRANT statement on both sides")
        elif "krateo_maintenance_windows" in og[0].get("query", ""):
            problems.append("the old snowplow_reader statement already reads krateo_maintenance_windows")
        elif not ng[0].get("query", "").endswith(SLO_SNOWPLOW_SUFFIX):
            problems.append(f"snowplow_reader.grants is {json.dumps(ng)[:200]}, want a statement that ends with {SLO_SNOWPLOW_SUFFIX!r}")
        elif {k: v for k, v in so.items() if k != "grants"} != {k: v for k, v in sn.items() if k != "grants"}:
            problems.append("snowplow_reader differs beyond its grants")
        else:
            ng[0]["query"] = ng[0]["query"][:-len(SLO_SNOWPLOW_SUFFIX)]
    old_users = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    if (old_users.get("slo_rollup") or {}).get("grants") != [{"query": SLO_ROLLUP_OLD}]:
        problems.append(f"the old slo_rollup.grants is {json.dumps((old_users.get('slo_rollup') or {}).get('grants'))[:300]}, want one item: {SLO_ROLLUP_OLD}")
    _appended_grants(old, new, "slo_rollup", SLO_ROLLUP_SUFFIX, problems)
    return problems


# 0.1.112: analyst reads the two SLO tables. users.d holds ONE grants item per user, so the statement grows at its END; the suffix is
# stripped from the end of the new statement (not compared with old + suffix), so this change composes with usage-collector, which also
# appends to analyst's statement: name this one BEFORE it, its suffix is the outermost. A later change that appends to a user's one statement
# at the end adds its (user, suffix) to a table like this one and a name to CHANGES; it does not touch this function.
ANALYST_SLO_SUFFIX = ", SELECT ON default.krateo_slo_daily, SELECT ON default.krateo_maintenance_windows"
ANALYST_SLO_GRANTS = {"analyst": ANALYST_SLO_SUFFIX}


def _granted(text):
    """{(privilege, table)} of a GRANT statement or of a part of one: "SELECT, INSERT ON a, CREATE TABLE ON b" is three pairs. A privilege is
    compared together with its table: a bare "SELECT" stands in every statement. Read piece by piece between the commas outside of brackets:
    the privileges collected so far belong to the next table named."""
    out, waiting = set(), []
    for piece in re.split(r",(?![^(]*\))", text):
        privilege, on, table = piece.strip().partition(" ON ")
        privilege = privilege.strip()
        if privilege.startswith("GRANT "):
            privilege = privilege[len("GRANT "):].strip()
        if privilege:
            waiting.append(privilege)
        if on and table.split():
            out.update((w, table.split()[0]) for w in waiting)
            waiting = []
    return out


def _strip_end_suffix_grants(old, new, suffixes):
    """For each user in suffixes: both specs have it, each with ONE grants item, the new statement ends with the suffix, the old one does not
    already hold what the suffix grants, and nothing else of the user changes. The suffix is stripped from the new statement."""
    problems = []
    users = lambda x: ((x.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    for user, suffix in suffixes.items():
        o, n = users(old).get(user), users(new).get(user)
        if o is None or n is None:
            problems.append(f"user {user} missing (old {o is not None}, new {n is not None})")
            continue
        og, ng = o.get("grants") or [], n.get("grants") or []
        if len(og) != 1 or len(ng) != 1:
            problems.append(f"{user} must have one GRANT statement on both sides")
        elif _granted(og[0].get("query", "")) & _granted(suffix):
            problems.append(f"the old {user} statement already holds part of {suffix!r}")
        elif not ng[0].get("query", "").endswith(suffix):
            problems.append(f"{user}.grants is {json.dumps(ng)[:200]}, want a statement that ends with {suffix!r}")
        elif {k: v for k, v in o.items() if k != "grants"} != {k: v for k, v in n.items() if k != "grants"}:
            problems.append(f"{user} differs beyond its grants")
        else:
            ng[0]["query"] = ng[0]["query"][:-len(suffix)]
    return problems


def _strip_analyst_slo_grants(old, new):
    """0.1.112 (from a release with analyst). analyst's ONE grants item gains SELECT on krateo_slo_daily and krateo_maintenance_windows at its
    end; nothing else of the user changes. No env variable changes, so ClickHouse rolls only because another named change rolls it."""
    return _strip_end_suffix_grants(old, new, ANALYST_SLO_GRANTS)


COLLECTOR_TABLES_SUFFIX = (", CREATE TABLE ON default.krateo_audit, CREATE TABLE ON default.otel_traces_trace_id_ts, "
                           "CREATE VIEW ON default.otel_traces_trace_id_ts_mv, SELECT ON default.otel_traces, SELECT, INSERT ON default.otel_traces_trace_id_ts")


def _strip_collector_tables(old, new):
    """0.1.122 (from a release with chart_ddl). chart_ddl's ONE grants item gains, at its end, what the schema Job needs to make krateo_audit and
    the trace-id lookup table and view; nothing else of the user changes. No env variable changes, so ClickHouse rolls only because another named
    change rolls it."""
    return _strip_end_suffix_grants(old, new, {"chart_ddl": COLLECTOR_TABLES_SUFFIX})


SEAL_COLUMNS_SUFFIX = ", ALTER ADD COLUMN(earlier, newest_ns, period_days, seal_form) ON default.krateo_audit_seal"


def _strip_seal_columns(old, new):
    """0.1.140 (from a release with chart_ddl). chart_ddl's ONE grants item gains, at its end, the right to add four named columns to the seal table;
    nothing else of the user changes. No env variable changes, so ClickHouse rolls only because another named change rolls it."""
    return _strip_end_suffix_grants(old, new, {"chart_ddl": SEAL_COLUMNS_SUFFIX})


def _strip_ops_users(old, new):
    """0.1.57-0.1.64 (from before 0.1.48). Users chops, chlog-writer (env variables for both) and the passwordless
    exec_reader with its profile; portal_reader_snowplow's profile limits change value (same keys); snowplow_reader reads
    default.krateo_slo_daily as well."""
    problems = []
    _strip_env(old, new, OPS_ENVS, problems)
    _strip_users(old, new, OPS_USERS, problems)
    _appended_grants(old, new, "snowplow_reader", SNOWPLOW_SLO_GRANT, problems)
    old_pr = ((old.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}
    new_pr = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("profiles") or {}
    if "exec_reader" in old_pr or "exec_reader" not in new_pr:
        problems.append("profiles.exec_reader must be absent before and present after")
    if "portal_reader_snowplow" not in old_pr or _shape(old_pr.get("portal_reader_snowplow")) != _shape(new_pr.get("portal_reader_snowplow")):
        problems.append("profiles.portal_reader_snowplow must exist on both sides with the same keys (only values change)")
    if not problems:
        del new_pr["exec_reader"]
        new_pr["portal_reader_snowplow"] = old_pr["portal_reader_snowplow"]
    return problems


SCHEMA_JOB = [False]  # True while change_problems runs with schema-job named: the startup-script parts of the older changes are the Job's now
CHART_DDL_ENV = "CLICKHOUSE_USER_CHART_DDL_SHA256"
CHART_DDL_SECRET = "clickhouse-chart-ddl-credentials"


def _strip_schema_job(old, new):
    """0.1.99 (from any older release). extraConfig.startup_scripts is REMOVED (an older release from 0.1.47 on had it; the schema it made is
    now applied by the schema Job and CronJob, which are not part of this CR); containerTemplate.env gains CLICKHOUSE_USER_CHART_DDL_SHA256
    (Secret clickhouse-chart-ddl-credentials, key password_sha256_hex) and extraUsersConfig.users gains chart_ddl: @from_env hash, profile
    default, no networks, ONE grants item that is exactly the statement tests/fixtures/clickhouse-users-grants.json holds for it. The older
    changes' startup-script parts are not checked while this one is named (SCHEMA_JOB); the old spec's startup_scripts is dropped from the
    comparison by change_problems. The new variable rolls ClickHouse once."""
    problems = []
    for e in (new.get("containerTemplate") or {}).get("env") or []:
        ref = ((e.get("valueFrom") or {}).get("secretKeyRef") or {})
        if e.get("name") == CHART_DDL_ENV and (ref.get("name"), ref.get("key")) != (CHART_DDL_SECRET, "password_sha256_hex"):
            problems.append(f"{CHART_DDL_ENV} reads {ref.get('name')}/{ref.get('key')}, want {CHART_DDL_SECRET}/password_sha256_hex")
    _strip_env(old, new, [CHART_DDL_ENV], problems)
    users = ((new.get("settings") or {}).get("extraUsersConfig") or {}).get("users") or {}
    u = users.get("chart_ddl")
    if u is not None:
        want = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"].get("chart_ddl")
        if u.get("password_sha256_hex") != {"@from_env": CHART_DDL_ENV} or u.get("profile") != "default":
            problems.append(f"users.chart_ddl password/profile is {json.dumps({k: u.get(k) for k in ('password_sha256_hex', 'profile')})}")
        if u.get("grants") != want or not want or len(want) != 1:
            problems.append(f"users.chart_ddl.grants is {json.dumps(u.get('grants'))[:200]}, want the fixture's one item")
        if set(u) - {"password_sha256_hex", "profile", "grants"}:
            problems.append(f"users.chart_ddl has other keys: {sorted(set(u) - {'password_sha256_hex', 'profile', 'grants'})}")
    _strip_users(old, new, ["chart_ddl"], problems)
    new_ex = (new.get("settings") or {}).get("extraConfig") or {}
    if "startup_scripts" in new_ex:
        problems.append(f"extraConfig.startup_scripts is still there: {json.dumps(new_ex['startup_scripts'])[:200]}")
    return problems


# The allow-list of intended changes: name -> (the CR it touches, the function that checks and strips it).
TLS_SECRET = "ch-server-tls"
TLS_EXPECT = {"enabled": True, "serverCertSecret": {"name": TLS_SECRET}}
TLS_SET = "clickstack.clickhouse.cluster.spec.settings.tls"


def _strip_clickhouse_tls(old, new):
    """TLS as an option (with --tls). ClickHouseCluster settings.tls is added with enabled true and the Secret's name, and
    `required` absent or false (the API server writes the CRD's default, false): the secure ports 9440 and 8443 open beside 9000 and 8123, and the pod rolls once."""
    problems = []
    if "tls" in (old.get("settings") or {}):
        problems.append(f"the old settings already has tls ({json.dumps(old['settings']['tls'])})")
    got = (new.get("settings") or {}).get("tls")
    if got not in (TLS_EXPECT, {**TLS_EXPECT, "required": False}):
        problems.append(f"settings.tls is {json.dumps(got)}, want {json.dumps(TLS_EXPECT)}")
    if not problems:
        del new["settings"]["tls"]
    return problems


CHANGES = {
    "clickhouse-tls": ("clickhouse", _strip_clickhouse_tls),
    "schema-job": ("clickhouse", _strip_schema_job),
    "showback-user": ("clickhouse", _strip_showback_user),
    "otel-dedup-window": ("clickhouse", _strip_otel_dedup_window),
    "llm-usage-writer": ("clickhouse", _strip_llm_usage_writer),
    "portal-rollup": ("clickhouse", _strip_portal_rollup),
    "gateway-writer": ("clickhouse", _strip_gateway_writer),
    "sandbox-verdict": ("clickhouse", _strip_sandbox_verdict),
    "billing-views": ("clickhouse", _strip_billing_views),
    "audit-page-state": ("clickhouse", _strip_audit_page_state),
    "timestamp-and-trace-times": ("clickhouse", _strip_timestamp_and_trace_times),
    "usage-ddl-grant": ("clickhouse", _strip_usage_ddl_grant),
    "showback-migrate-grants": ("clickhouse", _strip_showback_migrate_grants),
    "showback-alter-grant": ("clickhouse", _strip_showback_alter_grant),
    "crash-reports": ("clickhouse", _strip_crash_reports),
    "audit-sealer-setting": ("clickhouse", _strip_audit_sealer_setting),
    "assistants-login-grant": ("clickhouse", _strip_assistants_login_grant),
    "portal-wait-end": ("clickhouse", _strip_portal_wait_end),
    "portal-error-settings": ("clickhouse", _strip_portal_error_settings),
    "audit-immutability": ("clickhouse", _strip_audit_immutability),
    "maintenance-windows": ("clickhouse", _strip_maintenance_windows),
    "audit-page-table": ("clickhouse", _strip_audit_page_table),
    "security-log-table": ("clickhouse", _strip_security_log_table),
    "collector-user-grants": ("clickhouse", _strip_collector_user_grants),
    "slo-maintenance-grants": ("clickhouse", _strip_slo_maintenance_grants),
    "analyst-slo-grants": ("clickhouse", _strip_analyst_slo_grants),
    "collector-tables": ("clickhouse", _strip_collector_tables),
    "seal-columns": ("clickhouse", _strip_seal_columns),
    "backup-user": ("clickhouse", _strip_backup_user),
    "audit-export-users": ("clickhouse", _strip_audit_export_users),
    "audit-comparer-user": ("clickhouse", _strip_audit_comparer_user),
    "published-passwords": ("clickhouse", _strip_published_passwords),
    "usage-collector": ("clickhouse", _strip_usage_collector),
    "ops-users": ("clickhouse", _strip_ops_users),
    "default-user": ("clickhouse", _strip_default_user),
    "single-logger": ("clickhouse", _strip_single_logger),
    "mongo-memory": ("mongodb", _strip_mongo_memory),
    "mongo-cache-default": ("mongodb", _strip_mongo_cache_default),
}


def change_problems(cr, old, new, names):
    """Why `new` (the `cr` spec after the upgrade) is not `old` plus exactly the named changes that touch `cr`;
    [] when it is. With none named for `cr`, the two must be identical."""
    import copy
    rest, problems = copy.deepcopy(new), []
    SCHEMA_JOB[0] = "schema-job" in names and cr == "clickhouse"
    try:
        if SCHEMA_JOB[0]:
            # The old release's startup scripts are not carried into 0.1.99; _strip_schema_job holds that the new spec has none.
            old = copy.deepcopy(old)
            ((old.get("settings") or {}).get("extraConfig") or {}).pop("startup_scripts", None)
        # these two add keys to a profile that ops-users holds to its old key set, so they are taken out first, wherever they are named.
        for n in sorted(names, key=lambda n: n not in ("portal-wait-end", "portal-error-settings")):
            if CHANGES[n][0] == cr:
                problems += [f"{n}: {line}" for line in CHANGES[n][1](old, rest)]
        if problems:
            return problems
        return [f"beyond the intended changes ({', '.join(n for n in names if CHANGES[n][0] == cr) or 'none'}): {line}"
                for line in spec_diff(old, rest)]
    finally:
        SCHEMA_JOB[0] = False


def report_self_test():
    """A wait that runs out over a pod whose image cannot be pulled: the report names the reason, and no value of the environment or of a password. Returns the failures."""
    import contextlib
    import io
    pod = {"spec": {"nodeName": "node-1", "containers": [{"name": "r", "env": [{"name": "SOME_SETTING", "value": "env-value-not-shown"}]}]},
           "status": {"phase": "Pending", "conditions": [{"type": "Ready", "status": "False", "reason": "ContainersNotReady", "message": "containers with unready status: [r]"}],
                      "containerStatuses": [{"name": "r", "image": "example/r:1", "ready": False, "restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}]}}
    event = {"lastTimestamp": "2026-01-01T00:00:00Z", "type": "Warning", "reason": "Failed", "count": 3, "message": "failed to pull image: 429 Too Many Requests"}

    class Fake:
        def __init__(self, broken=False):
            self.broken, self.calls = broken, []

        def k(self, *a, **kw):
            self.calls.append(a)
            if self.broken:
                raise subprocess.TimeoutExpired("kubectl", 30)
            if "logs" in a:
                rc, out, err = (1, "", "no previous container") if "--previous" in a else (0, "[pod/r] login with password=log-value-not-shown\n", "")
            else:
                rc, out, err = 0, json.dumps({"items": [event]} if "events" in a else pod), ""
            return subprocess.CompletedProcess(a, rc, out, err)

    def ended(report):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                wait("a pod", lambda: False, timeout=0.01, every=0.01, report=report)
                end = ""
            except SystemExit as e:
                end = str(e)
        return out.getvalue(), end

    good, broken = Fake(), Fake(broken=True)
    text, end = ended(lambda: pod_report(good, "default", "r"))
    text2, end2 = ended(lambda: pod_report(broken, "default", "r"))
    text3, end3 = ended(lambda: 1 / 0)
    cases = [("the report names the phase, the container's reason, the event and the log", all(x in text for x in ("Pending", "ContainersNotReady", "ImagePullBackOff", "x3 Warning Failed", "429 Too Many", "login with password="))),
             ("no value of the environment or of a password is printed", "not-shown" not in text),
             ("the wait still ends with its own error", end.startswith("timed out waiting for a pod")),
             ("the report asks for the pod, its events and its log, nothing else", {x for a in good.calls for x in a if x in ("pod", "events", "logs", "secret", "describe", "exec")} == {"pod", "events", "logs"}),
             ("a cluster that gives no answer is said, and the wait ends with its own error", "gave no answer" in text2 and end2.startswith("timed out")),
             ("a report that fails does not hide the wait", "the report failed: ZeroDivisionError" in text3 and end3.startswith("timed out"))]
    for what, ok in cases:
        print(f"{'ok  ' if ok else 'FAIL'} report: {what}")
    return sum(not ok for _, ok in cases)


def self_test():
    """Planted controls for the spec comparison (change_problems, logger_problems) and for the report of a wait that runs out; no cluster needed."""
    import copy
    ch_old = {"containerTemplate": {"image": "x", "env": [{"name": "A", "value": "1"}]},
              "settings": {"extraUsersConfig": {"users": {"app": {"p": 1}}}, "extraConfig": {"logger": dict(LOGGER), "keep": 1}},
              "replicas": 1}
    mg_old = {"members": 1, "additionalMongodConfig": {"storage.wiredTiger.engineConfig.journalCompressor": "zlib"},
              "statefulSet": {"spec": {"persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Delete"}}}}

    def ch_new(fn=lambda n: None, user=True, logger=True):
        n = copy.deepcopy(ch_old)
        if user:
            n["containerTemplate"]["env"].append({"name": DEFAULT_USER_ENV, "valueFrom": {"secretKeyRef": {}}})
            n["settings"]["extraUsersConfig"]["users"]["default"] = {"password": {"@from_env": DEFAULT_USER_ENV}}
        if logger:
            n["settings"]["logger"] = {**LOGGER, **LOGGER_CRD_DEFAULTS}
            del n["settings"]["extraConfig"]["logger"]
        fn(n)
        return n

    def mg_new(fn=lambda n: None, memory=True):
        n = copy.deepcopy(mg_old)
        if memory:
            n["statefulSet"]["spec"]["template"] = {"spec": {"containers": [copy.deepcopy(MONGOD_CONTAINER)]}}
        fn(n)
        return n
    # A 0.1.45-shaped ClickHouse spec, and the one after the 0.1.47 and ops-user changes (default-user and logger apart).
    ch45_old = copy.deepcopy(ch_old)
    ch45_old["settings"]["extraUsersConfig"]["users"].update({
        "analyst": {"grants": [{"query": "GRANT SELECT ON default.otel_logs"}], "profile": "p"},
        "snowplow_reader": {"grants": [{"query": "GRANT SELECT ON default.krateo_audit"}], "profile": "p"}})
    ch45_old["settings"]["extraUsersConfig"]["profiles"] = {"portal_reader_snowplow": {"max_execution_time": 15, "max_threads": 2, "constraints": {"max_execution_time": {"max": 15}, "t": {"max": 2}}}}

    def ch45_new(fn=lambda n: None, uc=True, ops=True):
        n = copy.deepcopy(ch45_old)
        us, ex = n["settings"]["extraUsersConfig"]["users"], n["settings"]["extraConfig"]
        if uc:
            n["containerTemplate"]["env"].append({"name": USAGE_COLLECTOR_ENV, "valueFrom": {}})
            us["usage_collector"] = {"grants": [{"query": "GRANT INSERT, CREATE TABLE ON cmp.health_records"}]}
            us["analyst"]["grants"][0]["query"] += ANALYST_CMP_GRANTS
            ex["startup_scripts"] = copy.deepcopy(CMP_STARTUP)
        if ops:
            n["containerTemplate"]["env"] += [{"name": e, "valueFrom": {}} for e in OPS_ENVS]
            us.update({u: {"grants": [{"query": "GRANT x"}]} for u in OPS_USERS})
            us["snowplow_reader"]["grants"][0]["query"] += SNOWPLOW_SLO_GRANT
            n["settings"]["extraUsersConfig"]["profiles"]["exec_reader"] = {"max_threads": 1}
            n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"] = {"max_execution_time": 15, "max_threads": 4, "constraints": {"max_execution_time": {"max": 15}, "t": {"max": 4}}}
        fn(n)
        return n
    PR = ["portal-rollup"]

    def with_portal(n, fn=lambda n: None):
        n = copy.deepcopy(n)
        n["containerTemplate"]["env"].append({"name": PORTAL_ROLLUP_ENV, "valueFrom": {}})
        n["settings"]["extraUsersConfig"]["users"]["portal_rollup"] = {"grants": [{"query": "GRANT SELECT ON default.otel_logs"}]}
        n["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0]["query"] += PORTAL_ROLLUP_READS
        fn(n)
        return n
    GW = ["gateway-writer"]

    def with_gateway(n, fn=lambda n: None):
        n = copy.deepcopy(n)
        n["containerTemplate"]["env"].append({"name": GATEWAY_WRITER_ENV, "valueFrom": {"secretKeyRef": {
            "name": "gateway-writer", "key": "password_sha256_hex"}}})
        n["settings"]["extraUsersConfig"]["users"]["gateway-writer"] = {
            "password_sha256_hex": {"@from_env": GATEWAY_WRITER_ENV}, "profile": "ingest",
            "grants": [{"query": GATEWAY_WRITER_GRANT}]}
        fn(n)
        return n
    gw_users = lambda n: n["settings"]["extraUsersConfig"]["users"]["gateway-writer"]
    SB = ["sandbox-verdict"]
    global SANDBOX_QUERY
    SANDBOX_QUERY = "WITH {deadline:DateTime('UTC')} AS dl SELECT 1 FORMAT JSONEachRow\n"
    ch45_old["settings"]["extraConfig"]["http_handlers"] = {"rule": [
        {"url": "/events", "methods": "GET", "handler": {"type": "predefined_query_handler", "query": "SELECT 2"}},
        {"url": "/ping", "handler": {"type": "static"}},
        {"url": "/", "methods": "GET,POST", "handler": {"type": "dynamic_query_handler"}}]}

    def with_sandbox(n, fn=lambda n: None, env=True, user=True, profile=True, rule=True):
        n = copy.deepcopy(n)
        if env:
            n["containerTemplate"]["env"].append({"name": SANDBOX_ENV, "valueFrom": {"secretKeyRef": {
                "name": "sandbox-reader", "key": "password_sha256_hex"}}})
        if user:
            n["settings"]["extraUsersConfig"]["users"]["sandbox-reader"] = {
                "password_sha256_hex": {"@from_env": SANDBOX_ENV}, "profile": "sandbox_reader",
                "grants": [{"query": SANDBOX_GRANT}], "databases": copy.deepcopy(SANDBOX_FILTER)}
        if profile:
            n["settings"]["extraUsersConfig"]["profiles"]["sandbox_reader"] = copy.deepcopy(SANDBOX_PROFILE)
        if rule:
            n["settings"]["extraConfig"]["http_handlers"]["rule"].insert(1, {
                "url": "/sandbox-verdict", "methods": "GET",
                "handler": {"type": "predefined_query_handler", "http_response_headers": dict(SANDBOX_HEADERS), "query": SANDBOX_QUERY}})
        fn(n)
        return n
    rules = lambda n: n["settings"]["extraConfig"]["http_handlers"]["rule"]
    sbu = lambda n: n["settings"]["extraUsersConfig"]["users"]["sandbox-reader"]
    base_ = ch45_new(uc=False, ops=False)
    BL = ["billing-views"]
    # A release with the cmp database script (0.1.47 on), and one without startup_scripts at all (0.1.45).
    chb_old = copy.deepcopy(ch45_old)
    chb_old["settings"]["extraConfig"]["startup_scripts"] = copy.deepcopy(CMP_STARTUP)

    def bl_scripts():
        view = lambda name, src: {"query": f"CREATE MATERIALIZED VIEW IF NOT EXISTS {name} TO t DEFINER = `billing-mv-definer` SQL SECURITY DEFINER AS SELECT 1 FROM default.{src} "
                                            "WHERE ResourceAttributes['krateo.sandbox.run_id'] = '' AND ResourceAttributes['k8s.namespace.name'] NOT LIKE 'bp-sbx-%' "
                                            "AND ResourceAttributes['krateo.tenant'] != ''",
                                  "condition": f"SELECT count() = 1 FROM system.tables WHERE database = 'default' AND name = '{src}'"}
        return [{"query": "CREATE DATABASE IF NOT EXISTS showback ENGINE = Atomic"},
                {"query": "CREATE TABLE IF NOT EXISTS showback.usage_records (x UInt8) ENGINE = MergeTree ORDER BY x"},
                {"query": "CREATE TABLE IF NOT EXISTS cmp.health_records (x UInt8) ENGINE = MergeTree ORDER BY x"},
                view("showback.mv_otel_usage_gauge", "otel_metrics_gauge"), view("showback.mv_otel_usage_sum", "otel_metrics_sum"),
                view("cmp.mv_otel_health", "otel_metrics_gauge")]

    def bl_apply(n, env=True, user=True, profile=True, scripts=True):
        if env:
            n["containerTemplate"]["env"].append({"name": BILLING_ENV, "valueFrom": {"secretKeyRef": {
                "name": "billing-mv-definer", "key": "password_sha256_hex"}}})
        if user:
            n["settings"]["extraUsersConfig"]["users"]["billing-mv-definer"] = {
                "password_sha256_hex": {"@from_env": BILLING_ENV}, "networks": {"ip": ["::1", "127.0.0.1"]}, "profile": "default",
                "grants": [{"query": BILLING_GRANT}]}
        if profile:
            n["settings"]["extraUsersConfig"]["profiles"]["ingest"] = copy.deepcopy(INGEST_PROFILE)
        if scripts:
            n["settings"]["extraConfig"].setdefault("startup_scripts", copy.deepcopy(CMP_STARTUP))["scripts"].extend(bl_scripts())
        return n

    def bl_new(fn=lambda n: None, base=None, **kw):
        n = bl_apply(copy.deepcopy(base or chb_old), **kw)
        fn(n)
        return n
    blu = lambda n: n["settings"]["extraUsersConfig"]["users"]["billing-mv-definer"]
    scr = lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"]
    all_three = lambda fn=lambda n: None: bl_new(fn, base=with_sandbox(with_gateway(chb_old)))
    LU = ["llm-usage-writer"]

    def with_llm(n, fn=lambda n: None):
        n = copy.deepcopy(n)
        n["containerTemplate"]["env"] += [{"name": e, "valueFrom": {}} for e in LLM_USAGE_ENVS]
        n["settings"]["extraUsersConfig"]["users"].update({u: {"grants": [{"query": "GRANT x"}]} for u in LLM_USAGE_USERS})
        sc = n["settings"].setdefault("extraConfig", {}).setdefault("startup_scripts", {"throw_on_error": False, "scripts": []})
        sc["scripts"] = sc["scripts"] + copy.deepcopy(LLM_USAGE_STARTUP)
        fn(n)
        return n
    SBK = ["showback-user"]

    def with_sb(n, fn=lambda n: None):
        n = copy.deepcopy(n)
        n["containerTemplate"]["env"] += [{"name": e, "valueFrom": {}} for e in SHOWBACK_ENVS]
        n["settings"]["extraUsersConfig"]["users"].update({u: {"grants": [{"query": "GRANT x"}]} for u in SHOWBACK_USERS})
        fn(n)
        return n
    OD = ["otel-dedup-window"]

    def dedup_block(window=30000, cond="SELECT 1"):
        out = []
        for t in DEDUP_TABLES:
            logs = t == "otel_logs"
            col = "    `TimestampTime` DateTime DEFAULT toDateTime(Timestamp),\n" if logs else ""
            out.append({"query": f"CREATE TABLE IF NOT EXISTS `default`.`{t}` (\n{col}    x UInt8\n) ENGINE = MergeTree()\nORDER BY x\nSETTINGS index_granularity = 8192, non_replicated_deduplication_window = {window}",
                        **({} if logs else {"condition": cond})})
            if logs:
                out.append({"query": ADD_TS_COLUMN})
            out.append({"query": f"ALTER TABLE default.{t} MODIFY SETTING non_replicated_deduplication_window = {window}", "condition": cond})
        return out

    def with_od(n, fn=lambda n: None, at=1):
        n = copy.deepcopy(n)
        sc = n["settings"].setdefault("extraConfig", {}).setdefault("startup_scripts", {"throw_on_error": False, "scripts": []})["scripts"]
        sc[at:at] = dedup_block()
        fn(n)
        return n
    ch47 = ch45_new(uc=True, ops=False)
    UD = ["usage-ddl-grant"]
    ud_users = lambda n: n["settings"]["extraUsersConfig"]["users"]["llm_usage_ddl"]
    ud_old = with_llm(ch47, lambda n: ud_users(n).update({"profile": "default", "grants": [{"query": USAGE_DDL_OLD_GRANT}]}))

    def with_ud(fn=lambda n: None):
        n = copy.deepcopy(ud_old)
        ud_users(n)["grants"] = [{"query": USAGE_DDL_NEW_GRANT}]
        fn(n)
        return n
    UDT = ["timestamp-and-trace-times"]
    udt_users = lambda n: n["settings"]["extraUsersConfig"]["users"]

    def with_reader(base):
        n = copy.deepcopy(base)
        udt_users(n)["snowplow_reader"] = {"password_sha256_hex": {"@from_env": "P"}, "profile": "portal_reader_snowplow",
                                           "grants": [{"query": "GRANT SELECT ON default.otel_traces"}]}
        return n
    udt_old = with_reader(with_ud())  # llm_usage_ddl with usage-ddl-grant's new statement
    udt_older = with_reader(ud_old)  # llm_usage_ddl with the statement before it
    udt_none = with_reader(ud_old)  # a release before 0.1.83: no llm_usage_ddl
    del udt_users(udt_none)["llm_usage_ddl"]

    def with_udt(fn=lambda n: None, base=udt_old):
        n = copy.deepcopy(base)
        udt_users(n)["snowplow_reader"]["grants"][0]["query"] += TRACE_TIMES_SUFFIX
        if "llm_usage_ddl" in udt_users(n):
            ud_users(n)["grants"] = [{"query": USAGE_DDL_TIMESTAMP_GRANT}]
        fn(n)
        return n
    udt_reader = lambda n: udt_users(n)["snowplow_reader"]
    SAG = ["showback-alter-grant"]
    sag_users = lambda n: n["settings"]["extraUsersConfig"]["users"]["showback_app"]
    sag_old = with_sb(ch47, lambda n: sag_users(n).update({"profile": "default", "grants": [{"query": SHOWBACK_OLD_GRANT}]}))

    def with_sag(fn=lambda n: None):
        n = copy.deepcopy(sag_old)
        sag_users(n)["grants"] = [{"query": SHOWBACK_NEW_GRANT}]
        fn(n)
        return n
    SMG_ = ["showback-migrate-grants"]
    # 0.1.104-0.1.110's statement (old) -> the current one (new); 0.1.84's (sag_old) -> the current one, which needs showback-alter-grant too.
    sag_new = with_sag()

    def with_smg_(base, fn=lambda n: None):
        n = copy.deepcopy(base)
        sag_users(n)["grants"] = [{"query": SHOWBACK_MIGRATE_GRANT}]
        fn(n)
        return n
    AI = ["audit-immutability"]
    ai_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    exporter_grants = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["audit_exporter"]
    ai_old = copy.deepcopy(ch47)
    ai_users(ai_old).update({"audit_sealer": {"password_sha256_hex": {"@from_env": "S"}, "profile": "default", "grants": [{"query": AUDIT_SEALER_OLD}]},
                             "audit_verifier": {"password_sha256_hex": {"@from_env": "V"}, "profile": "audit_readonly", "grants": [{"query": AUDIT_VERIFIER_OLD}]}})

    def with_ai(fn=lambda n: None, base=None, env=True, user=True, grants=True):
        n = copy.deepcopy(base or ai_old)
        if env:
            n["containerTemplate"]["env"].append({"name": AUDIT_IMM_ENV, "valueFrom": {"secretKeyRef": {"name": AUDIT_IMM_SECRET, "key": "password_sha256_hex"}}})
        if user:
            ai_users(n)["audit_exporter"] = {"password_sha256_hex": {"@from_env": AUDIT_IMM_ENV}, "profile": "default", "grants": copy.deepcopy(exporter_grants)}
        if grants:
            ai_users(n)["audit_sealer"]["grants"][0]["query"] += AUDIT_SEALER_SUFFIX
            ai_users(n)["audit_verifier"]["grants"][0]["query"] += AUDIT_VERIFIER_SUFFIX
        fn(n)
        return n
    ASS = ["audit-sealer-setting"]
    ass_stmt = AUDIT_SEALER_OLD + AUDIT_SEALER_SUFFIX
    ass_old = with_ai()   # a release with the 0.1.108 statement

    def with_ass(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or ass_old)
        ai_users(n)["audit_sealer"]["grants"][0]["query"] = ass_stmt + AUDIT_SEALER_SETTING
        fn(n)
        return n
    ALG = ["assistants-login-grant"]
    alg_old = copy.deepcopy(ch47)
    ai_users(alg_old)["mcp_reader"] = {"password_sha256_hex": {"@from_env": "M"}, "profile": "mcp_reader",
                                       "grants": [{"query": MCP_READER_TELEMETRY + MCP_READER_AUDIT}]}

    def with_alg(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or alg_old)
        ai_users(n)["mcp_reader"]["grants"][0]["query"] = MCP_READER_TELEMETRY
        fn(n)
        return n
    PWE = ["portal-wait-end"]

    def with_pwe(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or ch47)
        n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"].update(PORTAL_WAIT_END)
        n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"]["max_execution_time"] = 9
        n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"]["constraints"]["max_execution_time"]["max"] = 9
        fn(n)
        return n
    pwe_prof = lambda n: n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"]
    ch47_noprof = copy.deepcopy(ch47)
    del ch47_noprof["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"]
    PES = ["portal-error-settings"]

    def with_pes(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or with_pwe())
        pwe_prof(n).update(PORTAL_ERRORS)
        fn(n)
        return n
    MW = ["maintenance-windows"]
    mw_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    mw_grants = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["maintenance_sync"]
    HYPERDX_OLD = ("GRANT SELECT ON default.otel_logs, SELECT ON default.otel_traces, SELECT ON default.otel_metrics_gauge, SELECT ON default.otel_metrics_sum, "
                   "SELECT ON default.otel_metrics_histogram, SELECT ON default.krateo_audit, SELECT ON system.data_skipping_indices")
    mw_old = copy.deepcopy(ch47)
    mw_users(mw_old).update({"hyperdx": {"password_sha256_hex": {"@from_env": "H"}, "profile": "hyperdx", "grants": [{"query": HYPERDX_OLD}]}})
    mw_old_ddl = copy.deepcopy(mw_old)
    mw_users(mw_old_ddl).update({"chart_ddl": {"password_sha256_hex": {"@from_env": "D"}, "profile": "default", "grants": [{"query": "GRANT CREATE DATABASE ON cmp.*"}]}})

    def with_mw(fn=lambda n: None, base=None, env=True, user=True, grants=True):
        n = copy.deepcopy(base or mw_old)
        if env:
            n["containerTemplate"]["env"].append({"name": MW_ENV, "valueFrom": {"secretKeyRef": {"name": MW_SECRET, "key": "password_sha256_hex"}}})
        if user:
            mw_users(n)["maintenance_sync"] = {"password_sha256_hex": {"@from_env": MW_ENV}, "profile": "default", "grants": copy.deepcopy(mw_grants)}
        if grants:
            mw_users(n)["hyperdx"]["grants"][0]["query"] += MW_HYPERDX_SUFFIX
            if "chart_ddl" in mw_users(n):
                mw_users(n)["chart_ddl"]["grants"][0]["query"] += MW_DDL_SUFFIX
        fn(n)
        return n
    APT = ["audit-page-table"]
    apt_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    apt_fixture = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]
    apt_old = copy.deepcopy(ch47)
    apt_users(apt_old).update({"hyperdx": {"password_sha256_hex": {"@from_env": "H"}, "profile": "hyperdx", "grants": [{"query": HYPERDX_OLD}]},
                               "snowplow_reader": {"password_sha256_hex": {"@from_env": "P"}, "profile": "portal_reader_snowplow",
                                                   "grants": [{"query": "GRANT SELECT ON default.otel_logs"}]},
                               "chart_ddl": {"password_sha256_hex": {"@from_env": "D"}, "profile": "default", "grants": [{"query": "GRANT CREATE DATABASE ON cmp.*"}]}})

    def with_apt(fn=lambda n: None, base=None, env=True, users=True, grants=True):
        n = copy.deepcopy(base or apt_old)
        for user, (env_name, secret, local) in PAGE_USERS.items():
            if env:
                n["containerTemplate"]["env"].append({"name": env_name, "valueFrom": {"secretKeyRef": {"name": secret, "key": "password_sha256_hex"}}})
            if users:
                u = {"password_sha256_hex": {"@from_env": env_name}, "profile": "default", "grants": copy.deepcopy(apt_fixture[user])}
                if local:
                    u["networks"] = {"ip": ["::1", "127.0.0.1"]}
                apt_users(n)[user] = u
        if grants:
            apt_users(n)["hyperdx"]["grants"][0]["query"] += PAGE_HYPERDX_SUFFIX
            apt_users(n)["snowplow_reader"]["grants"][0]["query"] += PAGE_SNOWPLOW_SUFFIX
        fn(n)
        return n
    SEC = ["security-log-table"]
    sec_old = with_apt()   # a release that has the audit page's logins; with chart_ddl and hyperdx, and a backup login
    apt_users(sec_old)["backup"] = {"password_sha256_hex": {"@from_env": "B"}, "profile": "backup", "grants": [{"query": "GRANT BACKUP, SELECT ON showback.*"}]}
    apt_users(sec_old)["page_ddl"]["grants"][0]["query"] = PAGE_STATE_BEFORE["page_ddl"].removesuffix(SECURITY_SUFFIXES["page_ddl"])
    APS = ["audit-page-state"]
    aps_old = with_apt()   # a release with the page's users, before the state
    for u_ in PAGE_STATE_BEFORE:
        apt_users(aps_old)[u_]["grants"][0]["query"] = PAGE_STATE_BEFORE[u_]

    def with_aps(fn=lambda n: None, base=None, leave=()):
        n = copy.deepcopy(base or aps_old)
        for user in PAGE_STATE_BEFORE:
            if user not in leave:
                apt_users(n)[user]["grants"] = copy.deepcopy(apt_fixture[user])
        for user, new_ in (("snowplow_reader", lambda q: q + PAGE_STATE_SUFFIX), ("hyperdx", lambda q: q.replace(*PAGE_STATE_HYPERDX[::-1]))):
            g = apt_users(n)[user]["grants"][0]
            if user not in leave and "page_check_3" not in g["query"]:
                g["query"] = new_(g["query"])
        fn(n)
        return n

    def with_sec(fn=lambda n: None, base=None, env=True, users=True, grants=True):
        n = copy.deepcopy(base or sec_old)
        for user, (env_name, secret, profile, local) in SECURITY_USERS.items():
            if env:
                n["containerTemplate"]["env"].append({"name": env_name, "valueFrom": {"secretKeyRef": {"name": secret, "key": "password_sha256_hex"}}})
            if users:
                u = {"password_sha256_hex": {"@from_env": env_name}, "profile": profile, "grants": copy.deepcopy(apt_fixture[user])}
                if local:
                    u["networks"] = {"ip": ["::1", "127.0.0.1"]}
                apt_users(n)[user] = u
        for user, suffix in SECURITY_SUFFIXES.items():
            if grants and user in apt_users(n):
                apt_users(n)[user]["grants"][0]["query"] += suffix
        fn(n)
        return n

    CUG = ["collector-user-grants"]
    cug_old = copy.deepcopy(sec_old)   # a release with chart_ddl
    apt_users(cug_old)["otelcollector"] = {"password": {"@from_env": PP_OTEL_ENV}, "profile": "default", "grants": [{"query": OTELCOLLECTOR_UPSTREAM}]}
    cug_noddl = copy.deepcopy(cug_old)
    apt_users(cug_noddl).pop("chart_ddl")

    def with_cug(fn=lambda n: None, base=None, ddl=True, otel=True):
        n = copy.deepcopy(base or cug_old)
        if otel:
            apt_users(n)["otelcollector"]["grants"] = copy.deepcopy(apt_fixture["otelcollector"])
        if ddl and "chart_ddl" in apt_users(n):
            apt_users(n)["chart_ddl"]["grants"][0]["query"] += COLLECTOR_VIEWS_SUFFIX
        fn(n)
        return n

    def sec_more(user, text):
        def fn(n):
            apt_users(n)[user]["grants"][0]["query"] += text
        return fn
    PP = ["published-passwords"]
    pp_euc = lambda n: n["settings"]["extraUsersConfig"]

    def with_pp(fn=lambda n: None, base=None, env=True, app=True, otel=True, closed=True):
        n = copy.deepcopy(base or pp_old)
        if env:
            n["containerTemplate"]["env"] += [{"name": PP_APP_ENV, "valueFrom": {"secretKeyRef": {"name": PP_APP_SECRET, "key": "password"}}},
                                              {"name": PP_OTEL_ENV, "valueFrom": {"secretKeyRef": {"name": PP_OTEL_SECRET, "key": "password"}}}]
        if app:
            pp_euc(n)["users"]["app"]["password"] = {"@from_env": PP_APP_ENV}
        if otel:
            pp_euc(n)["users"]["otelcollector"]["password"] = {"@from_env": PP_OTEL_ENV}
        if closed and "default" in pp_euc(n)["users"]:
            pp_euc(n)["users"]["default"] = copy.deepcopy(PP_DEFAULT_CLOSED)
        fn(n)
        return n
    pp_old = copy.deepcopy(ch47)
    pp_euc(pp_old)["users"].update({"app": {"password": "AAAA", "profile": "default", "grants": [{"query": "GRANT SHOW ON *.*"}]},
                                    "otelcollector": {"password": "BBBB", "profile": "default", "grants": [{"query": "GRANT SELECT ON default.*"}]},
                                    "default": {"@replace": "replace", "password_sha256_hex": {"@from_env": DEFAULT_USER_ENV}, "networks": {"ip": ["::/0", "::/0"]},
                                                "profile": "default", "quota": "default", "grants": [{"query": "GRANT ALL ON *.* WITH GRANT OPTION"}]}})
    pp_old_nodefault = copy.deepcopy(pp_old)
    del pp_euc(pp_old_nodefault)["users"]["default"]
    BK = ["backup-user"]
    bk_euc = lambda n: n["settings"]["extraUsersConfig"]
    bk_grants = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["backup"]

    def with_bk(fn=lambda n: None, base=None, env=True, user=True, profile=True):
        n = copy.deepcopy(base or ch47)
        if env:
            n["containerTemplate"]["env"].append({"name": BK_ENV, "valueFrom": {"secretKeyRef": {"name": BK_SECRET, "key": "password_sha256_hex"}}})
        if user:
            bk_euc(n)["users"]["backup"] = {"password_sha256_hex": {"@from_env": BK_ENV}, "profile": "backup", "grants": copy.deepcopy(bk_grants)}
        if profile:
            bk_euc(n).setdefault("profiles", {})["backup"] = copy.deepcopy(BK_PROFILE)
        fn(n)
        return n
    AEX = ["audit-export-users"]
    aex_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    aex_fx = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]

    def with_aex(fn=lambda n: None, base=None, env=True, user=True, only=None):
        n = copy.deepcopy(base or ch47)
        for who, (e_, s_, p_) in AEU.items():
            if only and who != only:
                continue
            if env:
                n["containerTemplate"]["env"].append({"name": e_, "valueFrom": {"secretKeyRef": {"name": s_, "key": "password_sha256_hex"}}})
            if user:
                aex_users(n)[who] = {"password_sha256_hex": {"@from_env": e_}, "profile": p_, "grants": copy.deepcopy(aex_fx[who])}
        fn(n)
        return n
    ACUX = ["audit-comparer-user"]

    def with_acu(fn=lambda n: None, base=None, env=True, user=True):
        n = copy.deepcopy(base or ch47)
        for who, (e_, s_, p_) in ACU.items():
            if env:
                n["containerTemplate"]["env"].append({"name": e_, "valueFrom": {"secretKeyRef": {"name": s_, "key": "password_sha256_hex"}}})
            if user:
                aex_users(n)[who] = {"password_sha256_hex": {"@from_env": e_}, "profile": p_, "grants": copy.deepcopy(aex_fx[who])}
        fn(n)
        return n
    ASG = ["analyst-slo-grants"]
    asg_users = lambda n: n["settings"]["extraUsersConfig"]["users"]

    def with_asg(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or ch47)
        asg_users(n)["analyst"]["grants"][0]["query"] += ANALYST_SLO_SUFFIX
        fn(n)
        return n
    CT = ["collector-tables"]
    ct_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    ct_old = copy.deepcopy(ch47)
    ct_users(ct_old).update({"chart_ddl": {"password_sha256_hex": {"@from_env": "D"}, "profile": "default",
                                           "grants": [{"query": "GRANT CREATE DATABASE ON cmp.*, SELECT, INSERT ON default.otel_logs, CREATE TABLE ON default.krateo_maintenance_windows"}]}})

    def with_ct(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or ct_old)
        ct_users(n)["chart_ddl"]["grants"][0]["query"] += COLLECTOR_TABLES_SUFFIX
        fn(n)
        return n

    def with_right(base, right):
        n = copy.deepcopy(base)
        ct_users(n)["chart_ddl"]["grants"][0]["query"] += right
        return n
    SCOL = ["seal-columns"]
    scol_new = with_right(ct_old, SEAL_COLUMNS_SUFFIX)
    SMG = ["slo-maintenance-grants"]
    smg_users = lambda n: n["settings"]["extraUsersConfig"]["users"]
    smg_old = copy.deepcopy(ch47)
    smg_users(smg_old).update({"snowplow_reader": {"password_sha256_hex": {"@from_env": "P"}, "profile": "portal_reader_snowplow",
                                                   "grants": [{"query": "GRANT SELECT ON default.otel_logs, SELECT ON default.krateo_slo_daily"}]},
                               "slo_rollup": {"password_sha256_hex": {"@from_env": "R"}, "profile": "default", "grants": [{"query": SLO_ROLLUP_OLD}]}})

    def with_smg(fn=lambda n: None, base=None, snow=True, roll=True):
        n = copy.deepcopy(base or smg_old)
        if snow:
            smg_users(n)["snowplow_reader"]["grants"][0]["query"] += SLO_SNOWPLOW_SUFFIX
        if roll:
            smg_users(n)["slo_rollup"]["grants"][0]["query"] += SLO_ROLLUP_SUFFIX
        fn(n)
        return n
    # A release from 0.1.70-0.1.72: the explicit cache size and the mongod container's resources.
    mg_172 = mg_new()
    mg_172["additionalMongodConfig"][CACHE_KEY] = 0.25
    bad = 0

    def cfg(n_loggers=1, **over):
        one = "".join(f"<{k}>{over.get(k, v)}</{k}>" for k, v in EFFECTIVE_LOGGER.items())
        return "<clickhouse><max_connections>4096</max_connections>" + f"<logger>{one}</logger>" * n_loggers + "</clickhouse>"
    for name, got_ok in (
            ("effective logger: one section, the right values", not effective_logger_problems(cfg())),
            ("effective logger: two logger sections fail", bool(effective_logger_problems(cfg(2)))),
            ("effective logger: no logger section fails", bool(effective_logger_problems(cfg(0)))),
            ("effective logger: count 50 fails", bool(effective_logger_problems(cfg(count="50")))),
            ("effective logger: level trace fails", bool(effective_logger_problems(cfg(level="trace")))),
            ("effective logger: size 1000M fails", bool(effective_logger_problems(cfg(size="1000M")))),
            ("effective logger: console false fails", bool(effective_logger_problems(cfg(console="false")))),
            ("effective logger: another log path fails", bool(effective_logger_problems(cfg(log="/tmp/x.log")))),
            ("effective logger: not XML fails", bool(effective_logger_problems("nope"))),
            ("keeper crash reports: no block is fine", not keeper_crash_report_problems("<clickhouse><logger/></clickhouse>")),
            ("keeper crash reports: enabled false is fine", not keeper_crash_report_problems("<clickhouse><send_crash_reports><enabled>false</enabled></send_crash_reports></clickhouse>")),
            ("keeper crash reports: enabled true fails", bool(keeper_crash_report_problems("<clickhouse><send_crash_reports><enabled>true</enabled></send_crash_reports></clickhouse>"))),
            ("keeper crash reports: a block with no enabled fails", bool(keeper_crash_report_problems("<clickhouse><send_crash_reports/></clickhouse>"))),
            ("keeper crash reports: not XML fails", bool(keeper_crash_report_problems("nope"))),
            ("extra config: no logger key passes", not extra_config_logger_problems("max_connections: 4096\nquery_log:\n  ttl: x\n")),
            ("extra config: a top-level logger key fails", bool(extra_config_logger_problems("max_connections: 4096\nlogger:\n  count: 5\n"))),
            ("extra config: a nested key named logger is not a second definition", not extra_config_logger_problems("a:\n  logger: 1\n"))):
        ok = got_ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
        bad += not ok
    for name, got_ok in (
            ("cache: parse reads CACHE_BYTES=268435456", parse_cache_bytes("noise\nCACHE_BYTES=268435456\n") == 268435456),
            ("cache: parse of an error line is None", parse_cache_bytes("ERR Unauthorized\n") is None),
            ("cache: parse of a mid-line match is None", parse_cache_bytes("x CACHE_BYTES=1") is None),
            ("cache: 268435456 passes", not cache_problems(268435456)),
            ("cache: within 1 MiB passes", not cache_problems(268435456 + 1024 * 1024)),
            ("cache: 0.25 GB written as 250 MB (262144000) fails", bool(cache_problems(262144000))),
            ("cache: 512 MiB (a 2Gi limit's default) fails", bool(cache_problems(536870912))),
            ("cache: 0.5 GB fails", bool(cache_problems(536870912 // 2 + 1024 * 1024 * 2))),
            ("cache: nothing read fails", bool(cache_problems(None)))):
        bad += not got_ok
        print(f"{'ok  ' if got_ok else 'FAIL'} {name}")
    DU, SL, MM, MCD = ["default-user"], ["single-logger"], ["mongo-memory"], ["mongo-cache-default"]
    UC, OU = ["usage-collector"], ["ops-users"]
    CRR = ["crash-reports"]

    def ch_with_cr(fn=lambda n: None, base=None):
        n = copy.deepcopy(base or ch_old)
        n.setdefault("settings", {}).setdefault("extraConfig", {})["send_crash_reports"] = dict(CRASH_REPORTS)
        fn(n)
        return n
    TLSC = ["clickhouse-tls"]

    def ch_with_tls(fn=lambda n: None, base=None, tls=None):
        n = copy.deepcopy(base or ch_old)
        n.setdefault("settings", {})["tls"] = copy.deepcopy(TLS_EXPECT if tls is None else tls)
        fn(n)
        return n
    cases = [
        # (name, cr, old, new, changes named, should be accepted)
        ("clickhouse-tls: exactly the new block", "clickhouse", ch_old, ch_with_tls(), TLSC, True),
        ("clickhouse-tls: beside the logger change", "clickhouse", ch_old, ch_with_tls(base=ch_new(user=False)), TLSC + SL, True),
        ("clickhouse-tls: changed, not named", "clickhouse", ch_old, ch_with_tls(), [], False),
        ("clickhouse-tls: named, no change", "clickhouse", ch_old, ch_old, TLSC, False),
        ("clickhouse-tls: the old spec already has it", "clickhouse", ch_with_tls(), ch_with_tls(), TLSC, False),
        ("clickhouse-tls: required false, as the API server writes it", "clickhouse", ch_old, ch_with_tls(tls={**TLS_EXPECT, "required": False}), TLSC, True),
        ("clickhouse-tls: required written too", "clickhouse", ch_old, ch_with_tls(tls={**TLS_EXPECT, "required": True}), TLSC, False),
        ("clickhouse-tls: another Secret", "clickhouse", ch_old, ch_with_tls(tls={"enabled": True, "serverCertSecret": {"name": "other"}}), TLSC, False),
        ("clickhouse-tls: enabled false", "clickhouse", ch_old, ch_with_tls(tls={"enabled": False, "serverCertSecret": {"name": TLS_SECRET}}), TLSC, False),
        ("clickhouse-tls: an extra change beside it", "clickhouse", ch_old, ch_with_tls(lambda n: n.update(replicas=2)), TLSC, False),
        ("default-user: exactly the two intended changes", "clickhouse", ch_old, ch_new(logger=False), DU, True),
        ("default-user: an extra env var", "clickhouse", ch_old, ch_new(lambda n: n["containerTemplate"]["env"].append({"name": "B", "value": "2"}), logger=False), DU, False),
        ("default-user: an extra user", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}}), logger=False), DU, False),
        ("default-user: an existing env var changed", "clickhouse", ch_old, ch_new(lambda n: n["containerTemplate"]["env"][0].update({"value": "9"}), logger=False), DU, False),
        ("default-user: an existing user changed", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["extraUsersConfig"]["users"]["app"].update({"p": 2}), logger=False), DU, False),
        ("default-user: an unrelated field changed", "clickhouse", ch_old, ch_new(lambda n: n.update({"replicas": 2}), logger=False), DU, False),
        ("default-user: the image changed", "clickhouse", ch_old, ch_new(lambda n: n["containerTemplate"].update({"image": "y"}), logger=False), DU, False),
        ("default-user: no change at all", "clickhouse", ch_old, ch_old, DU, False),
        ("default-user: only the env entry, no default user", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["extraUsersConfig"]["users"].pop("default"), logger=False), DU, False),
        ("single-logger: exactly the logger change", "clickhouse", ch_old, ch_new(user=False), SL, True),
        ("single-logger: without the CRD's own defaults on it", "clickhouse", ch_old, ch_new(lambda n: n["settings"].update({"logger": dict(LOGGER)}), user=False), SL, True),
        ("single-logger: the two together with default-user", "clickhouse", ch_old, ch_new(), DU + SL, True),
        ("single-logger: extraConfig.logger left in (two definitions)", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["extraConfig"].update({"logger": dict(LOGGER)}), user=False), SL, False),
        ("single-logger: count 10 (upstream's)", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["logger"].update({"count": 10}), user=False), SL, False),
        ("single-logger: level trace", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["logger"].update({"level": "trace"}), user=False), SL, False),
        ("single-logger: an unknown logger field", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["logger"].update({"x": 1}), user=False), SL, False),
        ("single-logger: jsonLogs true", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["logger"].update({"jsonLogs": True}), user=False), SL, False),
        ("single-logger: another extraConfig key changed", "clickhouse", ch_old, ch_new(lambda n: n["settings"]["extraConfig"].update({"keep": 2}), user=False), SL, False),
        ("single-logger: logger set but the old one stays out of the list (nothing named)", "clickhouse", ch_old, ch_new(user=False), [], False),
        ("single-logger: named, but no logger change", "clickhouse", ch_old, ch_old, SL, False),
        ("single-logger: default-user changes present but not named", "clickhouse", ch_old, ch_new(), SL, False),
        ("crash-reports: exactly the new key", "clickhouse", ch_old, ch_with_cr(), CRR, True),
        ("crash-reports: beside the logger change", "clickhouse", ch_old, ch_with_cr(base=ch_new(user=False)), CRR + SL, True),
        ("crash-reports: changed, not named", "clickhouse", ch_old, ch_with_cr(), [], False),
        ("crash-reports: named, no change", "clickhouse", ch_old, ch_old, CRR, False),
        ("crash-reports: the old spec already has it", "clickhouse", ch_with_cr(), ch_with_cr(), CRR, False),
        ("crash-reports: crash reports switched on", "clickhouse", ch_old, ch_with_cr(lambda n: n["settings"]["extraConfig"]["send_crash_reports"].update({"enabled": "true"})), CRR, False),
        ("crash-reports: an extra key under it", "clickhouse", ch_old, ch_with_cr(lambda n: n["settings"]["extraConfig"]["send_crash_reports"].update({"endpoint": "x"})), CRR, False),
        ("crash-reports: another extraConfig key changed", "clickhouse", ch_old, ch_with_cr(lambda n: n["settings"]["extraConfig"].update({"keep": 2})), CRR, False),
        ("mongo-memory: exactly the template gains the mongod container", "mongodb", mg_old, mg_new(), MM, True),
        ("mongo-memory: the cache size added as well (two disruptions)", "mongodb", mg_old, mg_new(lambda n: n["additionalMongodConfig"].update({CACHE_KEY: 0.25})), MM, False),
        ("mongo-memory: the old spec already has the cache size", "mongodb", mg_172, mg_new(lambda n: n["additionalMongodConfig"].update({CACHE_KEY: 0.25})), MM, False),
        ("mongo-memory: limit 2Gi", "mongodb", mg_old, mg_new(lambda n: n["statefulSet"]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].update({"memory": "2Gi"})), MM, False),
        ("mongo-memory: a cpu limit as well", "mongodb", mg_old, mg_new(lambda n: n["statefulSet"]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].update({"cpu": "1"})), MM, False),
        ("mongo-memory: the agent container as well", "mongodb", mg_old, mg_new(lambda n: n["statefulSet"]["spec"]["template"]["spec"]["containers"].append({"name": "mongodb-agent"})), MM, False),
        ("mongo-memory: journalCompressor changed", "mongodb", mg_old, mg_new(lambda n: n["additionalMongodConfig"].update({"storage.wiredTiger.engineConfig.journalCompressor": "snappy"})), MM, False),
        ("mongo-memory: members changed", "mongodb", mg_old, mg_new(lambda n: n.update({"members": 3})), MM, False),
        ("mongo-memory: not named", "mongodb", mg_old, mg_new(), [], False),
        ("mongo-memory: no change, none named", "mongodb", mg_old, mg_old, [], True),
        ("mongo-cache-default: exactly the cache size removed", "mongodb", mg_172, mg_new(), MCD, True),
        ("mongo-cache-default: cache size still 0.25", "mongodb", mg_172, mg_172, MCD, False),
        ("mongo-cache-default: cache size changed to 0.5 instead of removed", "mongodb", mg_172, mg_new(lambda n: n["additionalMongodConfig"].update({CACHE_KEY: 0.5})), MCD, False),
        ("mongo-cache-default: the resources changed as well (a pod roll, two disruptions)", "mongodb", mg_172, mg_new(lambda n: n["statefulSet"]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].update({"memory": "2Gi"})), MCD, False),
        ("mongo-cache-default: the resources removed as well", "mongodb", mg_172, mg_new(memory=False), MCD, False),
        ("mongo-cache-default: journalCompressor changed as well", "mongodb", mg_172, mg_new(lambda n: n["additionalMongodConfig"].update({"storage.wiredTiger.engineConfig.journalCompressor": "snappy"})), MCD, False),
        ("mongo-cache-default: members changed as well", "mongodb", mg_172, mg_new(lambda n: n.update({"members": 3})), MCD, False),
        ("mongo-cache-default: applied to a spec that never had the cache size", "mongodb", mg_new(), mg_new(), MCD, False),
        ("mongo-cache-default: not named", "mongodb", mg_172, mg_new(), [], False),
        ("mongo-cache-default: named alone, a ClickHouse logger change is beyond it", "clickhouse", ch_old, ch_new(user=False), MCD, False),
        ("usage-collector: exactly its changes", "clickhouse", ch45_old, ch45_new(ops=False), UC, True),
        ("usage-collector: alone, the ops users are beyond it", "clickhouse", ch45_old, ch45_new(), UC, False),
        ("usage-collector: another user as well", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}}), ops=False), UC, False),
        ("usage-collector: another env variable as well", "clickhouse", ch45_old, ch45_new(lambda n: n["containerTemplate"]["env"].append({"name": "B", "value": "2"}), ops=False), UC, False),
        ("usage-collector: analyst's grant widened beyond the two tables", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"]["analyst"]["grants"][0].update({"query": "GRANT SELECT ON *.*"}), ops=False), UC, False),
        ("usage-collector: analyst's profile changed as well", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"]["analyst"].update({"profile": "q"}), ops=False), UC, False),
        ("usage-collector: another startup script", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].append({"query": "DROP DATABASE x"}), ops=False), UC, False),
        ("usage-collector: startup scripts throw on error", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraConfig"]["startup_scripts"].update({"throw_on_error": True}), ops=False), UC, False),
        ("usage-collector: the old spec already has the user", "clickhouse", ch45_new(ops=False), ch45_new(ops=False), UC, False),
        ("usage-collector: named, no change", "clickhouse", ch45_old, ch45_old, UC, False),
        ("usage-collector: not named", "clickhouse", ch45_old, ch45_new(ops=False), [], False),
        ("ops-users: exactly its changes", "clickhouse", ch45_old, ch45_new(uc=False), OU, True),
        ("ops-users: alone, usage_collector is beyond it", "clickhouse", ch45_old, ch45_new(), OU, False),
        ("ops-users: both together, with default-user and single-logger", "clickhouse", ch45_old,
         (lambda n: (n["containerTemplate"]["env"].append({"name": DEFAULT_USER_ENV, "valueFrom": {}}),
                     n["settings"]["extraUsersConfig"]["users"].update({"default": {}}),
                     n["settings"].update({"logger": {**LOGGER, **LOGGER_CRD_DEFAULTS}}), n["settings"]["extraConfig"].pop("logger"), n)[-1])(ch45_new()),
         DU + SL + UC + OU, True),
        ("ops-users: the same with only default-user and single-logger named", "clickhouse", ch45_old,
         (lambda n: (n["containerTemplate"]["env"].append({"name": DEFAULT_USER_ENV, "valueFrom": {}}),
                     n["settings"]["extraUsersConfig"]["users"].update({"default": {}}),
                     n["settings"].update({"logger": {**LOGGER, **LOGGER_CRD_DEFAULTS}}), n["settings"]["extraConfig"].pop("logger"), n)[-1])(ch45_new()),
         DU + SL, False),
        ("ops-users: a fourth new user", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}}), uc=False), OU, False),
        ("ops-users: a missing one (no chops)", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"].pop("chops"), uc=False), OU, False),
        ("ops-users: snowplow_reader's grant widened beyond krateo_slo_daily", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0].update({"query": "GRANT SELECT ON *.*"}), uc=False), OU, False),
        ("ops-users: portal_reader_snowplow gains a key", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["profiles"]["portal_reader_snowplow"].update({"x": 1}), uc=False), OU, False),
        ("ops-users: another profile as well", "clickhouse", ch45_old, ch45_new(lambda n: n["settings"]["extraUsersConfig"]["profiles"].update({"other": {}}), uc=False), OU, False),
        ("ops-users: an unrelated field changed", "clickhouse", ch45_old, ch45_new(lambda n: n.update({"replicas": 2}), uc=False), OU, False),
        ("ops-users: not named", "clickhouse", ch45_old, ch45_new(uc=False), [], False),
        ("portal-rollup: exactly its changes", "clickhouse", ch45_old, with_portal(ch45_new(uc=False, ops=False)), PR, True),
        ("portal-rollup: with usage-collector and ops-users (named first, before ops-users)", "clickhouse", ch45_old, with_portal(ch45_new()), PR + UC + OU, True),
        ("portal-rollup: named after ops-users is refused (its suffix sits last)", "clickhouse", ch45_old, with_portal(ch45_new()), UC + OU + PR, False),
        ("portal-rollup: not named", "clickhouse", ch45_old, with_portal(ch45_new(uc=False, ops=False)), [], False),
        ("portal-rollup: named, no change", "clickhouse", ch45_old, ch45_old, PR, False),
        ("portal-rollup: snowplow_reader reads one table more", "clickhouse", ch45_old, with_portal(ch45_new(uc=False, ops=False), lambda n: n["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0].update({"query": n["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0]["query"] + ", SELECT ON default.krateo_portal_rollup_state"})), PR, False),
        ("portal-rollup: another user as well", "clickhouse", ch45_old, with_portal(ch45_new(uc=False, ops=False), lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), PR, False),
        ("portal-rollup: an unrelated field changed", "clickhouse", ch45_old, with_portal(ch45_new(uc=False, ops=False), lambda n: n.update({"replicas": 2})), PR, False),
        ("portal-rollup: the old spec already has the user", "clickhouse", with_portal(ch45_new(uc=False, ops=False)), with_portal(ch45_new(uc=False, ops=False)), PR, False),
        ("gateway-writer: exactly its changes", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False)), GW, True),
        ("gateway-writer: with portal-rollup", "clickhouse", ch45_old, with_gateway(with_portal(ch45_new(uc=False, ops=False))), PR + GW, True),
        ("gateway-writer: a second grants item", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: gw_users(n)["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), GW, False),
        ("gateway-writer: a broader grant", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: gw_users(n)["grants"][0].update({"query": GATEWAY_WRITER_GRANT + ", SELECT ON default.otel_metrics_sum"})), GW, False),
        ("gateway-writer: another profile", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: gw_users(n).update({"profile": "analyst"})), GW, False),
        ("gateway-writer: an inline hash instead of @from_env", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: gw_users(n).update({"password_sha256_hex": "abc"})), GW, False),
        ("gateway-writer: the env entry reads another Secret", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "chlog-writer"})), GW, False),
        ("gateway-writer: the env entry only", "clickhouse", ch45_old, (lambda n: (n["settings"]["extraUsersConfig"]["users"].pop("gateway-writer"), n)[1])(with_gateway(ch45_new(uc=False, ops=False))), GW, False),
        ("gateway-writer: another user as well", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), GW, False),
        ("gateway-writer: an unrelated field changed", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: n.update({"replicas": 2})), GW, False),
        ("gateway-writer: not named", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False)), [], False),
        ("gateway-writer: named, no change", "clickhouse", ch45_old, ch45_old, GW, False),
        ("sandbox-verdict: exactly its four changes", "clickhouse", ch45_old, with_sandbox(base_), SB, True),
        ("sandbox-verdict: together with gateway-writer", "clickhouse", ch45_old, with_sandbox(with_gateway(base_)), GW + SB, True),
        ("sandbox-verdict: both present, only gateway-writer named", "clickhouse", ch45_old, with_sandbox(with_gateway(base_)), GW, False),
        ("sandbox-verdict: both present, only sandbox-verdict named", "clickhouse", ch45_old, with_sandbox(with_gateway(base_)), SB, False),
        ("sandbox-verdict: with portal-rollup and gateway-writer", "clickhouse", ch45_old, with_sandbox(with_gateway(with_portal(base_))), PR + GW + SB, True),
        ("sandbox-verdict: the rule at the end", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n).append(rules(n).pop(1))), SB, False),
        ("sandbox-verdict: the rule first", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n).insert(0, rules(n).pop(1))), SB, False),
        ("sandbox-verdict: the query differs from the chart's file", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n)[1]["handler"].update({"query": SANDBOX_QUERY + " "})), SB, False),
        ("sandbox-verdict: another URL", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n)[1].update({"url": "/sandbox-verdict2"})), SB, False),
        ("sandbox-verdict: POST allowed too", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n)[1].update({"methods": "GET,POST"})), SB, False),
        ("sandbox-verdict: a dynamic handler", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n)[1]["handler"].update({"type": "dynamic_query_handler"})), SB, False),
        ("sandbox-verdict: an existing rule changed", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n)[0]["handler"].update({"query": "SELECT 3"})), SB, False),
        ("sandbox-verdict: a second new rule", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n).insert(2, {"url": "/x", "handler": {"type": "static"}})), SB, False),
        ("sandbox-verdict: an old rule removed", "clickhouse", ch45_old, with_sandbox(base_, lambda n: rules(n).pop(2)), SB, False),
        ("sandbox-verdict: the user without its row filter", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n).pop("databases")), SB, False),
        ("sandbox-verdict: a different row filter", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n)["databases"]["default"]["otel_metrics_histogram"].update({"filter": "1"})), SB, False),
        ("sandbox-verdict: a second grants item", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n)["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), SB, False),
        ("sandbox-verdict: a broader grant (otel_logs added)", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n)["grants"][0].update({"query": SANDBOX_GRANT + ", SELECT ON default.otel_logs"})), SB, False),
        ("sandbox-verdict: another profile", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n).update({"profile": "analyst"})), SB, False),
        ("sandbox-verdict: an inline hash instead of @from_env", "clickhouse", ch45_old, with_sandbox(base_, lambda n: sbu(n).update({"password_sha256_hex": "abc"})), SB, False),
        ("sandbox-verdict: the env entry reads another Secret", "clickhouse", ch45_old, with_sandbox(base_, lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "gateway-writer"})), SB, False),
        ("sandbox-verdict: a looser profile (max_execution_time 60)", "clickhouse", ch45_old, with_sandbox(base_, lambda n: n["settings"]["extraUsersConfig"]["profiles"]["sandbox_reader"].update({"max_execution_time": 60})), SB, False),
        ("sandbox-verdict: a profile without its constraints", "clickhouse", ch45_old, with_sandbox(base_, lambda n: n["settings"]["extraUsersConfig"]["profiles"]["sandbox_reader"].pop("constraints")), SB, False),
        ("sandbox-verdict: an extra user as well", "clickhouse", ch45_old, with_sandbox(base_, lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), SB, False),
        ("sandbox-verdict: an unrelated field changed", "clickhouse", ch45_old, with_sandbox(base_, lambda n: n.update({"replicas": 2})), SB, False),
        ("sandbox-verdict: no profile", "clickhouse", ch45_old, with_sandbox(base_, profile=False), SB, False),
        ("sandbox-verdict: no user", "clickhouse", ch45_old, with_sandbox(base_, user=False), SB, False),
        ("sandbox-verdict: no env entry", "clickhouse", ch45_old, with_sandbox(base_, env=False), SB, False),
        ("sandbox-verdict: the rule only", "clickhouse", ch45_old, with_sandbox(base_, env=False, user=False, profile=False), SB, False),
        ("sandbox-verdict: present but not named", "clickhouse", ch45_old, with_sandbox(base_), [], False),
        ("sandbox-verdict: named, no change", "clickhouse", ch45_old, ch45_old, SB, False),
        ("billing-views: exactly its changes", "clickhouse", chb_old, bl_new(), BL, True),
        ("billing-views: from 0.1.83, whose startup list ends with the llm_usage database: it stays last", "clickhouse",
         (lambda o: (o["settings"]["extraConfig"]["startup_scripts"]["scripts"].extend(copy.deepcopy(LLM_USAGE_STARTUP)), o)[1])(copy.deepcopy(chb_old)),
         (lambda n: (n["settings"]["extraConfig"]["startup_scripts"]["scripts"].extend(copy.deepcopy(LLM_USAGE_STARTUP)), n)[1])(bl_new()), BL, True),
        ("billing-views: with gateway-writer and sandbox-verdict, all three named", "clickhouse", chb_old, all_three(), GW + SB + BL, True),
        ("billing-views: all three present, billing-views not named", "clickhouse", chb_old, all_three(), GW + SB, False),
        ("billing-views: all three present, only billing-views named", "clickhouse", chb_old, all_three(), BL, False),
        ("billing-views: all three present, gateway-writer not named", "clickhouse", chb_old, all_three(), SB + BL, False),
        ("billing-views: from an old spec with no startup_scripts, named before usage-collector", "clickhouse", ch45_old,
         bl_new(base=ch45_new(ops=False)), BL + UC, True),
        ("billing-views: from an old spec with no startup_scripts, usage-collector named first", "clickhouse", ch45_old,
         bl_new(base=ch45_new(ops=False)), UC + BL, False),
        ("billing-views: from an old spec with no startup_scripts, usage-collector not named", "clickhouse", ch45_old, bl_new(base=ch45_new(ops=False)), BL, False),
        ("billing-views: a broader grant (the histogram table)", "clickhouse", chb_old, bl_new(lambda n: blu(n)["grants"][0].update({"query": BILLING_GRANT + ", SELECT ON default.otel_metrics_histogram"})), BL, False),
        ("billing-views: SELECT on a target as well", "clickhouse", chb_old, bl_new(lambda n: blu(n)["grants"][0].update({"query": BILLING_GRANT + ", SELECT ON showback.usage_records"})), BL, False),
        ("billing-views: a second grants item", "clickhouse", chb_old, bl_new(lambda n: blu(n)["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), BL, False),
        ("billing-views: another profile on the definer", "clickhouse", chb_old, bl_new(lambda n: blu(n).update({"profile": "ingest"})), BL, False),
        ("billing-views: an inline hash instead of @from_env", "clickhouse", chb_old, bl_new(lambda n: blu(n).update({"password_sha256_hex": "abc"})), BL, False),
        ("billing-views: the env entry reads another Secret", "clickhouse", chb_old, bl_new(lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "gateway-writer"})), BL, False),
        ("billing-views: the ingest profile without the setting", "clickhouse", chb_old, bl_new(lambda n: n["settings"]["extraUsersConfig"]["profiles"]["ingest"].update({"materialized_views_ignore_errors": 0})), BL, False),
        ("billing-views: the ingest profile with another setting", "clickhouse", chb_old, bl_new(lambda n: n["settings"]["extraUsersConfig"]["profiles"]["ingest"].update({"max_threads": 1})), BL, False),
        ("billing-views: otel_writer moved onto ingest (its audit and trace views would stop failing its inserts)", "clickhouse", chb_old,
         bl_new(lambda n: n["settings"]["extraUsersConfig"]["users"].update({"otel_writer": {"profile": "ingest"}})), BL, False),
        ("billing-views: the definer without its localhost-only networks", "clickhouse", chb_old, bl_new(lambda n: blu(n).pop("networks")), BL, False),
        ("billing-views: the definer open to every address", "clickhouse", chb_old, bl_new(lambda n: blu(n).update({"networks": {"ip": "::/0"}})), BL, False),
        ("billing-views: the definer with one ip item only", "clickhouse", chb_old, bl_new(lambda n: blu(n).update({"networks": {"ip": ["::1"]}})), BL, False),
        ("billing-views: a view without its DEFINER", "clickhouse", chb_old, bl_new(lambda n: scr(n)[5].update({"query": scr(n)[5]["query"].replace("SQL SECURITY DEFINER", "SQL SECURITY INVOKER")})), BL, False),
        ("billing-views: a view without its condition", "clickhouse", chb_old, bl_new(lambda n: scr(n)[5].pop("condition")), BL, False),
        ("billing-views: a view without the sandbox-namespace exclusion", "clickhouse", chb_old, bl_new(lambda n: scr(n)[6].update({"query": scr(n)[6]["query"].replace("NOT LIKE 'bp-sbx-%'", "NOT LIKE 'x%'")})), BL, False),
        ("billing-views: a view still excluding the old svc-sbx- namespaces", "clickhouse", chb_old, bl_new(lambda n: scr(n)[6].update({"query": scr(n)[6]["query"].replace("bp-sbx-", "svc-sbx-")})), BL, False),
        ("billing-views: a view without the run-id exclusion", "clickhouse", chb_old, bl_new(lambda n: scr(n)[5].update({"query": scr(n)[5]["query"].replace("run_id'] = ''", "run_id'] != 'x'")})), BL, False),
        ("billing-views: a view before its target table", "clickhouse", chb_old, bl_new(lambda n: scr(n).insert(2, scr(n).pop(5))), BL, False),
        ("billing-views: a seventh new script", "clickhouse", chb_old, bl_new(lambda n: scr(n).append({"query": "DROP TABLE IF EXISTS showback.usage_records"})), BL, False),
        ("billing-views: a script missing", "clickhouse", chb_old, bl_new(lambda n: scr(n).pop()), BL, False),
        ("billing-views: the old script changed", "clickhouse", chb_old, bl_new(lambda n: scr(n)[0].update({"query": "CREATE DATABASE IF NOT EXISTS cmp ENGINE = Replicated"})), BL, False),
        ("billing-views: throw_on_error true", "clickhouse", chb_old, bl_new(lambda n: n["settings"]["extraConfig"]["startup_scripts"].update({"throw_on_error": True})), BL, False),
        ("billing-views: no scripts", "clickhouse", chb_old, bl_new(scripts=False), BL, False),
        ("billing-views: no user", "clickhouse", chb_old, bl_new(user=False), BL, False),
        ("billing-views: no env entry", "clickhouse", chb_old, bl_new(env=False), BL, False),
        ("billing-views: no profile", "clickhouse", chb_old, bl_new(profile=False), BL, False),
        ("billing-views: an extra user as well", "clickhouse", chb_old, bl_new(lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), BL, False),
        ("billing-views: an extra profile as well", "clickhouse", chb_old, bl_new(lambda n: n["settings"]["extraUsersConfig"]["profiles"].update({"evil": {}})), BL, False),
        ("billing-views: an unrelated field changed", "clickhouse", chb_old, bl_new(lambda n: n.update({"replicas": 2})), BL, False),
        ("billing-views: present but not named", "clickhouse", chb_old, bl_new(), [], False),
        ("billing-views: named, no change", "clickhouse", chb_old, chb_old, BL, False),
        ("gateway-writer: on the default profile instead of ingest", "clickhouse", ch45_old, with_gateway(ch45_new(uc=False, ops=False), lambda n: gw_users(n).update({"profile": "default"})), GW, False),
        ("llm-usage-writer: exactly its changes, after the cmp startup script", "clickhouse", ch47, with_llm(ch47), LU, True),
        ("llm-usage-writer: from a release before 0.1.47, named with usage-collector", "clickhouse", ch45_old, with_llm(ch47), LU + UC, True),
        ("llm-usage-writer: named after usage-collector is refused (name it first: its startup list is checked whole)", "clickhouse", ch45_old, with_llm(ch47), UC + LU, False),
        ("llm-usage-writer: not named", "clickhouse", ch47, with_llm(ch47), [], False),
        ("llm-usage-writer: named, no change", "clickhouse", ch47, ch47, LU, False),
        ("llm-usage-writer: the old spec already has it", "clickhouse", with_llm(ch47), with_llm(ch47), LU, False),
        ("llm-usage-writer: another startup script after it", "clickhouse", ch47, with_llm(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].append({"query": "SELECT 1"})), LU, False),
        ("llm-usage-writer: the database script changed", "clickhouse", ch47, with_llm(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][-1].update({"query": "CREATE DATABASE x"})), LU, False),
        ("llm-usage-writer: only one of its two users", "clickhouse", ch47, with_llm(ch47, lambda n: n["settings"]["extraUsersConfig"]["users"].pop("llm_usage_ddl")), LU, False),
        ("llm-usage-writer: another user as well", "clickhouse", ch47, with_llm(ch47, lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), LU, False),
        ("llm-usage-writer: an unrelated field changed", "clickhouse", ch47, with_llm(ch47, lambda n: n.update({"replicas": 2})), LU, False),
        ("showback-user: exactly its changes", "clickhouse", ch47, with_sb(ch47), SBK, True),
        ("showback-user: beside llm-usage-writer", "clickhouse", ch47, with_sb(with_llm(ch47)), SBK + LU, True),
        ("otel-dedup-window: exactly its block, after the cmp script", "clickhouse", ch47, with_od(ch47), OD, True),
        ("otel-dedup-window: beside llm-usage-writer", "clickhouse", ch47, with_od(with_llm(ch47)), OD + LU, True),
        ("otel-dedup-window: beside billing-views, named first", "clickhouse", chb_old, with_od(bl_new()), OD + BL, True),
        ("otel-dedup-window: named after billing-views is refused (name it first)", "clickhouse", chb_old, with_od(bl_new()), BL + OD, False),
        ("otel-dedup-window: from a release before 0.1.47, named first", "clickhouse", ch45_old, with_od(ch47), OD + UC, True),
        ("otel-dedup-window: named after usage-collector is refused (name it first)", "clickhouse", ch45_old, with_od(ch47), UC + OD, False),
        ("otel-dedup-window: not named", "clickhouse", ch47, with_od(ch47), [], False),
        ("otel-dedup-window: named, no change", "clickhouse", ch47, ch47, OD, False),
        ("otel-dedup-window: the old spec already has it", "clickhouse", with_od(ch47), with_od(ch47), OD, False),
        ("otel-dedup-window: a table missing from the block", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].pop(4)), OD, False),
        ("otel-dedup-window: another window", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].__setitem__(slice(1, 16), dedup_block(window=5))), OD, False),
        ("otel-dedup-window: the ADD COLUMN script missing", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].pop(2)), OD, False),
        ("otel-dedup-window: the ADD COLUMN script has a condition", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][2].update({"condition": "SELECT 1"})), OD, False),
        ("otel-dedup-window: the otel_logs CREATE has a condition", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][1].update({"condition": "SELECT 1"})), OD, False),
        ("otel-dedup-window: the otel_logs CREATE lacks the column", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][1].update({"query": n["settings"]["extraConfig"]["startup_scripts"]["scripts"][1]["query"].replace("    `TimestampTime` DateTime DEFAULT toDateTime(Timestamp),\n", "")})), OD, False),
        ("otel-dedup-window: the ADD COLUMN script is another statement", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][2].update({"query": ADD_TS_COLUMN.replace("DateTime DEFAULT", "DateTime64 DEFAULT")})), OD, False),
        ("otel-dedup-window: a condition that is not SELECT 1", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][3].update({"condition": "SELECT 0"})), OD, False),
        ("otel-dedup-window: a krateo_audit script in the block", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"][4].update({"query": "ALTER TABLE default.krateo_audit MODIFY SETTING non_replicated_deduplication_window = 30000"})), OD, False),
        ("otel-dedup-window: the block is not right after cmp", "clickhouse", ch47, with_od(ch47, lambda n: None, at=1) if False else with_od(with_llm(ch47), at=2), OD + LU, False),
        ("otel-dedup-window: a user as well", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), OD, False),
        ("otel-dedup-window: an unrelated startup script as well", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].append({"query": "SELECT 1"})), OD, False),
        ("otel-dedup-window: throw_on_error true", "clickhouse", ch47, with_od(ch47, lambda n: n["settings"]["extraConfig"]["startup_scripts"].update({"throw_on_error": True})), OD, False),
        ("otel-dedup-window: an unrelated field changed", "clickhouse", ch47, with_od(ch47, lambda n: n.update({"replicas": 2})), OD, False),
        ("showback-user: not named", "clickhouse", ch47, with_sb(ch47), [], False),
        ("showback-user: named, no change", "clickhouse", ch47, ch47, SBK, False),
        ("showback-user: the old spec already has it", "clickhouse", with_sb(ch47), with_sb(ch47), SBK, False),
        ("showback-user: the variable is missing", "clickhouse", ch47, with_sb(ch47, lambda n: n["containerTemplate"]["env"].pop()), SBK, False),
        ("showback-user: another user as well", "clickhouse", ch47, with_sb(ch47, lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), SBK, False),
        ("showback-user: a startup script as well", "clickhouse", ch47, with_sb(ch47, lambda n: n["settings"].setdefault("extraConfig", {}).update({"startup_scripts": {"scripts": [{"query": "SELECT 1"}]}})), SBK, False),
        ("showback-user: an unrelated field changed", "clickhouse", ch47, with_sb(ch47, lambda n: n.update({"replicas": 2})), SBK, False),
        ("timestamp-and-trace-times: exactly the two new statements", "clickhouse", udt_old, with_udt(), UDT, True),
        ("timestamp-and-trace-times: named first, beside usage-ddl-grant", "clickhouse", udt_older, with_udt(base=udt_older), UDT + UD, True),
        ("timestamp-and-trace-times: a release without llm_usage_ddl", "clickhouse", udt_none, with_udt(base=udt_none), UDT, True),
        ("timestamp-and-trace-times: changed, not named", "clickhouse", udt_old, with_udt(), [], False),
        ("timestamp-and-trace-times: named, no change", "clickhouse", udt_old, udt_old, UDT, False),
        ("timestamp-and-trace-times: the old spec already has both", "clickhouse", with_udt(), with_udt(), UDT, False),
        ("timestamp-and-trace-times: snowplow_reader does not gain the table", "clickhouse", udt_old, with_udt(lambda n: udt_reader(n).update({"grants": udt_reader(udt_old)["grants"]})), UDT, False),
        ("timestamp-and-trace-times: the column is missing", "clickhouse", udt_old, with_udt(lambda n: ud_users(n).update({"grants": [{"query": USAGE_DDL_NEW_GRANT}]})), UDT, False),
        ("timestamp-and-trace-times: snowplow_reader also gains INSERT", "clickhouse", udt_old, with_udt(lambda n: udt_reader(n)["grants"][0].update({"query": "GRANT SELECT ON default.otel_traces, INSERT ON default.otel_traces" + TRACE_TIMES_SUFFIX})), UDT, False),
        ("timestamp-and-trace-times: a broader usage statement", "clickhouse", udt_old, with_udt(lambda n: ud_users(n)["grants"][0].update({"query": USAGE_DDL_TIMESTAMP_GRANT + ", DROP TABLE ON llm_usage.*"})), UDT, False),
        ("timestamp-and-trace-times: snowplow_reader's profile changed as well", "clickhouse", udt_old, with_udt(lambda n: udt_reader(n).update({"profile": "analyst"})), UDT, False),
        ("usage-ddl-grant: exactly the new statement", "clickhouse", ud_old, with_ud(), UD, True),
        ("usage-ddl-grant: beside gateway-writer", "clickhouse", ud_old, with_gateway(with_ud()), UD + GW, True),
        ("usage-ddl-grant: changed, not named", "clickhouse", ud_old, with_ud(), [], False),
        ("usage-ddl-grant: named, no change", "clickhouse", ud_old, ud_old, UD, False),
        ("usage-ddl-grant: the old spec already has the new statement", "clickhouse", with_ud(), with_ud(), UD, False),
        ("usage-ddl-grant: the old spec has another statement", "clickhouse", with_ud(), with_ud(lambda n: ud_users(n).update({"grants": [{"query": "GRANT x"}]})), UD, False),
        ("usage-ddl-grant: a broader statement (DROP TABLE)", "clickhouse", ud_old, with_ud(lambda n: ud_users(n)["grants"][0].update({"query": USAGE_DDL_NEW_GRANT + ", DROP TABLE ON llm_usage.*"})), UD, False),
        ("usage-ddl-grant: a narrower statement (no SpanId)", "clickhouse", ud_old, with_ud(lambda n: ud_users(n)["grants"][0].update({"query": USAGE_DDL_NEW_GRANT.replace(", SpanId", "")})), UD, False),
        ("usage-ddl-grant: a second grants item", "clickhouse", ud_old, with_ud(lambda n: ud_users(n)["grants"].append({"query": "GRANT SELECT ON default.otel_traces"})), UD, False),
        ("usage-ddl-grant: the profile changed as well", "clickhouse", ud_old, with_ud(lambda n: ud_users(n).update({"profile": "analyst"})), UD, False),
        ("usage-ddl-grant: the other llm user's grant changed as well", "clickhouse", ud_old, with_ud(lambda n: n["settings"]["extraUsersConfig"]["users"]["llm_usage_writer"].update({"grants": [{"query": "GRANT SELECT ON default.otel_logs"}]})), UD, False),
        ("usage-ddl-grant: the old spec has no llm_usage_ddl (with llm-usage-writer)", "clickhouse", ch47, with_ud(), UD, False),
        ("usage-ddl-grant: an unrelated field changed", "clickhouse", ud_old, with_ud(lambda n: n.update({"replicas": 2})), UD, False),
        ("slo-maintenance-grants: beside gateway-writer (the grants alone do not roll ClickHouse)", "clickhouse", smg_old, with_gateway(with_smg()), SMG + GW, True),
        ("published-passwords: exactly its changes", "clickhouse", pp_old, with_pp(), PP, True),
        ("published-passwords: from an old spec with no default user", "clickhouse", pp_old_nodefault, with_pp(base=pp_old_nodefault), PP, True),
        ("published-passwords: beside backup-user", "clickhouse", pp_old, with_bk(base=with_pp()), PP + BK, True),
        ("published-passwords: changed, not named", "clickhouse", pp_old, with_pp(), [], False),
        ("published-passwords: named, no change", "clickhouse", pp_old, pp_old, PP, False),
        ("published-passwords: no env entries", "clickhouse", pp_old, with_pp(env=False), PP, False),
        ("published-passwords: app still has a literal password", "clickhouse", pp_old, with_pp(app=False), PP, False),
        ("published-passwords: otelcollector still has a literal password", "clickhouse", pp_old, with_pp(otel=False), PP, False),
        ("published-passwords: default left OPEN", "clickhouse", pp_old, with_pp(closed=False), PP, False),
        ("published-passwords: default closed to another address list", "clickhouse", pp_old, with_pp(fn=lambda n: pp_euc(n)["users"]["default"]["networks"].update({"ip": ["::1"]})), PP, False),
        ("published-passwords: an env entry reads another Secret", "clickhouse", pp_old, with_pp(fn=lambda n: n["containerTemplate"]["env"][-2]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-chops-credentials"})), PP, False),
        ("published-passwords: an env entry reads the hash key", "clickhouse", pp_old, with_pp(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"key": "password_sha256_hex"})), PP, False),
        ("published-passwords: app's grants widened as well", "clickhouse", pp_old, with_pp(fn=lambda n: pp_euc(n)["users"]["app"]["grants"][0].update({"query": "GRANT ALL ON *.*"})), PP, False),
        ("published-passwords: otelcollector's profile changed as well", "clickhouse", pp_old, with_pp(fn=lambda n: pp_euc(n)["users"]["otelcollector"].update({"profile": "ingest"})), PP, False),
        ("published-passwords: another user as well", "clickhouse", pp_old, with_pp(fn=lambda n: pp_euc(n)["users"].update({"evil": {}})), PP, False),
        ("published-passwords: an unrelated field changed", "clickhouse", pp_old, with_pp(fn=lambda n: n.update({"replicas": 2})), PP, False),
        ("audit-comparer-user: exactly its changes", "clickhouse", ch47, with_acu(), ACUX, True),
        ("audit-comparer-user: beside audit-export-users", "clickhouse", ch47, with_acu(base=with_aex()), AEX + ACUX, True),
        ("audit-comparer-user: changed, not named", "clickhouse", ch47, with_acu(), [], False),
        ("audit-comparer-user: named, no change", "clickhouse", ch47, ch47, ACUX, False),
        ("audit-comparer-user: the old spec already has it", "clickhouse", with_acu(), with_acu(), ACUX, False),
        ("audit-comparer-user: no env entry", "clickhouse", ch47, with_acu(env=False), ACUX, False),
        ("audit-comparer-user: no user", "clickhouse", ch47, with_acu(user=False), ACUX, False),
        ("audit-comparer-user: the env entry reads another Secret", "clickhouse", ch47, with_acu(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-audit-verifier-credentials"})), ACUX, False),
        ("audit-comparer-user: it may also write the copy", "clickhouse", ch47, with_acu(fn=lambda n: aex_users(n)["audit_comparer"]["grants"][0].update({"query": aex_fx["audit_comparer"][0]["query"] + ", INSERT ON default.krateo_audit_worm"})), ACUX, False),
        ("audit-comparer-user: it may also alter the source", "clickhouse", ch47, with_acu(fn=lambda n: aex_users(n)["audit_comparer"]["grants"][0].update({"query": aex_fx["audit_comparer"][0]["query"] + ", ALTER UPDATE ON default.krateo_audit"})), ACUX, False),
        ("audit-comparer-user: a second grants item", "clickhouse", ch47, with_acu(fn=lambda n: aex_users(n)["audit_comparer"]["grants"].append({"query": "GRANT SELECT ON default.krateo_audit_checkpoint"})), ACUX, False),
        ("audit-comparer-user: another profile", "clickhouse", ch47, with_acu(fn=lambda n: aex_users(n)["audit_comparer"].update({"profile": "default"})), ACUX, False),
        ("audit-comparer-user: an inline hash instead of @from_env", "clickhouse", ch47, with_acu(fn=lambda n: aex_users(n)["audit_comparer"].update({"password_sha256_hex": "abc"})), ACUX, False),
        ("audit-export-users: exactly its changes", "clickhouse", ch47, with_aex(), AEX, True),
        ("audit-export-users: beside backup-user", "clickhouse", ch47, with_bk(base=with_aex()), AEX + BK, True),
        ("audit-export-users: changed, not named", "clickhouse", ch47, with_aex(), [], False),
        ("audit-export-users: named, no change", "clickhouse", ch47, ch47, AEX, False),
        ("audit-export-users: only the verifier is added", "clickhouse", ch47, with_aex(only="audit_export_verifier"), AEX, False),
        ("audit-export-users: the old spec already has them", "clickhouse", with_aex(), with_aex(), AEX, False),
        ("audit-export-users: no env entries", "clickhouse", ch47, with_aex(env=False), AEX, False),
        ("audit-export-users: no users", "clickhouse", ch47, with_aex(user=False), AEX, False),
        ("audit-export-users: the reader's env entry reads another Secret", "clickhouse", ch47, with_aex(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-backup-credentials"})), AEX, False),
        ("audit-export-users: the reader also reads krateo_audit", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_reader"]["grants"][0].update({"query": aex_fx["audit_export_reader"][0]["query"] + ", SELECT ON default.krateo_audit"})), AEX, False),
        ("audit-export-users: the reader has a second grants item", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_reader"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), AEX, False),
        ("audit-export-users: the verifier may write the export table", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_verifier"]["grants"][0].update({"query": aex_fx["audit_export_verifier"][0]["query"] + ", INSERT ON default.krateo_audit_export"})), AEX, False),
        ("audit-export-users: the verifier has ALTER", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_verifier"]["grants"][0].update({"query": aex_fx["audit_export_verifier"][0]["query"] + ", ALTER ON default.krateo_audit_export_verify"})), AEX, False),
        ("audit-export-users: the reader has another profile", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_reader"].update({"profile": "default"})), AEX, False),
        ("audit-export-users: an inline hash instead of @from_env", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n)["audit_export_verifier"].update({"password_sha256_hex": "abc"})), AEX, False),
        ("audit-export-users: another user as well", "clickhouse", ch47, with_aex(fn=lambda n: aex_users(n).update({"evil": {}})), AEX, False),
        ("audit-export-users: an unrelated field changed", "clickhouse", ch47, with_aex(fn=lambda n: n.update({"replicas": 2})), AEX, False),
        ("backup-user: exactly its changes", "clickhouse", ch47, with_bk(), BK, True),
        ("backup-user: beside gateway-writer", "clickhouse", ch47, with_gateway(with_bk()), BK + GW, True),
        ("backup-user: changed, not named", "clickhouse", ch47, with_bk(), [], False),
        ("backup-user: named, no change", "clickhouse", ch47, ch47, BK, False),
        ("backup-user: the old spec already has it", "clickhouse", with_bk(), with_bk(), BK, False),
        ("backup-user: no env entry", "clickhouse", ch47, with_bk(env=False), BK, False),
        ("backup-user: no user", "clickhouse", ch47, with_bk(user=False), BK, False),
        ("backup-user: no profile", "clickhouse", ch47, with_bk(profile=False), BK, False),
        ("backup-user: the env entry reads another Secret", "clickhouse", ch47, with_bk(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-chops-credentials"})), BK, False),
        ("backup-user: an inline hash instead of @from_env", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["users"]["backup"].update({"password_sha256_hex": "abc"})), BK, False),
        ("backup-user: a broader statement (INSERT)", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["users"]["backup"]["grants"][0].update({"query": bk_grants[0]["query"] + ", INSERT ON default.otel_logs"})), BK, False),
        ("backup-user: a second grants item", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["users"]["backup"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), BK, False),
        ("backup-user: another profile", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["users"]["backup"].update({"profile": "default"})), BK, False),
        ("backup-user: the profile has no time limit", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["profiles"]["backup"].update({"max_execution_time": 0})), BK, False),
        ("backup-user: another user as well", "clickhouse", ch47, with_bk(fn=lambda n: bk_euc(n)["users"].update({"evil": {}})), BK, False),
        ("backup-user: an unrelated field changed", "clickhouse", ch47, with_bk(fn=lambda n: n.update({"replicas": 2})), BK, False),
        ("analyst-slo-grants: beside gateway-writer (the grants alone do not roll ClickHouse)", "clickhouse", ch47, with_gateway(with_asg()), ASG + GW, True),
        ("analyst-slo-grants: named before usage-collector's own suffix (from 0.1.45)", "clickhouse", ch45_old, with_asg(base=ch45_new(ops=False)), ASG + UC, True),
        ("analyst-slo-grants: changed, not named", "clickhouse", ch47, with_asg(), [], False),
        ("analyst-slo-grants: named, no change", "clickhouse", ch47, ch47, ASG, False),
        ("analyst-slo-grants: the old spec already has them", "clickhouse", with_asg(), with_asg(), ASG, False),
        ("analyst-slo-grants: only one of the two tables", "clickhouse", ch47, with_asg(lambda n: asg_users(n)["analyst"]["grants"][0].update({"query": asg_users(n)["analyst"]["grants"][0]["query"].replace(", SELECT ON default.krateo_maintenance_windows", "")})), ASG, False),
        ("analyst-slo-grants: also INSERT", "clickhouse", ch47, with_asg(lambda n: asg_users(n)["analyst"]["grants"][0].update({"query": asg_users(n)["analyst"]["grants"][0]["query"] + ", INSERT ON default.krateo_slo_daily"})), ASG, False),
        ("analyst-slo-grants: a second grants item", "clickhouse", ch47, with_asg(lambda n: asg_users(n)["analyst"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), ASG, False),
        ("analyst-slo-grants: analyst changed beyond its grants", "clickhouse", ch47, with_asg(lambda n: asg_users(n)["analyst"].update({"profile": "other"})), ASG, False),
        ("analyst-slo-grants: another user widened as well", "clickhouse", ch47, with_asg(lambda n: asg_users(n)["snowplow_reader"]["grants"][0].update({"query": asg_users(n)["snowplow_reader"]["grants"][0]["query"] + ", SELECT ON default.krateo_slo_daily"})), ASG, False),
        ("analyst-slo-grants: the old spec has no analyst", "clickhouse", ch_old, with_asg(base=ch47), ASG, False),
        ("seal-columns: exactly its change", "clickhouse", ct_old, scol_new, SCOL, True),
        ("seal-columns: beside collector-tables, named first", "clickhouse", ct_old, with_right(with_ct(), SEAL_COLUMNS_SUFFIX), SCOL + CT, True),
        ("seal-columns: changed, not named", "clickhouse", ct_old, scol_new, [], False),
        ("seal-columns: named, no change", "clickhouse", ct_old, ct_old, SCOL, False),
        ("seal-columns: the old spec already has it", "clickhouse", scol_new, scol_new, SCOL, False),
        ("seal-columns: the whole table instead of the four columns", "clickhouse", ct_old, with_right(ct_old, ", ALTER ADD COLUMN ON default.krateo_audit_seal"), SCOL, False),
        ("seal-columns: also INSERT", "clickhouse", ct_old, with_right(ct_old, SEAL_COLUMNS_SUFFIX + ", INSERT ON default.krateo_audit_seal"), SCOL, False),
        ("collector-tables: exactly its changes", "clickhouse", ct_old, with_ct(), CT, True),
        ("collector-tables: beside gateway-writer (the grants alone do not roll ClickHouse)", "clickhouse", ct_old, with_gateway(with_ct()), CT + GW, True),
        ("collector-tables: changed, not named", "clickhouse", ct_old, with_ct(), [], False),
        ("collector-tables: named, no change", "clickhouse", ct_old, ct_old, CT, False),
        ("collector-tables: the old spec already has them", "clickhouse", with_ct(), with_ct(), CT, False),
        ("collector-tables: the old statement already holds one of the rights, on that table", "clickhouse",
         ct_with := with_right(ct_old, ", INSERT ON default.otel_traces_trace_id_ts"), with_ct(base=ct_with), CT, False),
        ("collector-tables: also DROP TABLE", "clickhouse", ct_old, with_ct(lambda n: ct_users(n)["chart_ddl"]["grants"][0].update({"query": ct_users(n)["chart_ddl"]["grants"][0]["query"] + ", DROP TABLE ON default.krateo_audit"})), CT, False),
        ("collector-tables: a second grants item", "clickhouse", ct_old, with_ct(lambda n: ct_users(n)["chart_ddl"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), CT, False),
        ("collector-tables: chart_ddl changed beyond its grants", "clickhouse", ct_old, with_ct(lambda n: ct_users(n)["chart_ddl"].update({"profile": "other"})), CT, False),
        ("collector-tables: the old spec has no chart_ddl", "clickhouse", ch47, with_ct(base=ct_old), CT, False),
        ("slo-maintenance-grants: changed, not named", "clickhouse", smg_old, with_smg(), [], False),
        ("slo-maintenance-grants: named, no change", "clickhouse", smg_old, smg_old, SMG, False),
        ("slo-maintenance-grants: the old spec already has them", "clickhouse", with_smg(), with_smg(), SMG, False),
        ("slo-maintenance-grants: snowplow_reader is not widened", "clickhouse", smg_old, with_smg(snow=False), SMG, False),
        ("slo-maintenance-grants: slo_rollup is not widened", "clickhouse", smg_old, with_smg(roll=False), SMG, False),
        ("slo-maintenance-grants: slo_rollup also gains DROP TABLE", "clickhouse", smg_old, with_smg(lambda n: smg_users(n)["slo_rollup"]["grants"][0].update({"query": smg_users(n)["slo_rollup"]["grants"][0]["query"] + ", DROP TABLE ON default.krateo_slo_daily"})), SMG, False),
        ("slo-maintenance-grants: snowplow_reader also gains INSERT", "clickhouse", smg_old, with_smg(lambda n: smg_users(n)["snowplow_reader"]["grants"][0].update({"query": smg_users(n)["snowplow_reader"]["grants"][0]["query"] + ", INSERT ON default.krateo_maintenance_windows"})), SMG, False),
        ("slo-maintenance-grants: a second slo_rollup grants item", "clickhouse", smg_old, with_smg(lambda n: smg_users(n)["slo_rollup"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), SMG, False),
        ("slo-maintenance-grants: the old slo_rollup statement is another one", "clickhouse", with_smg(lambda n: smg_users(n)["slo_rollup"]["grants"][0].update({"query": "GRANT SELECT ON default.otel_logs"}), snow=False, roll=False), with_smg(lambda n: smg_users(n)["slo_rollup"]["grants"][0].update({"query": "GRANT SELECT ON default.otel_logs" + SLO_ROLLUP_SUFFIX}), roll=False), SMG, False),
        ("slo-maintenance-grants: slo_rollup changed beyond its grants", "clickhouse", smg_old, with_smg(lambda n: smg_users(n)["slo_rollup"].update({"profile": "analyst"})), SMG, False),
        ("slo-maintenance-grants: the old spec has no slo_rollup", "clickhouse", ch47, with_smg(base=ch47, snow=False, roll=False), SMG, False),
        ("showback-alter-grant: exactly the new statement", "clickhouse", sag_old, with_sag(), SAG, True),
        ("showback-alter-grant: beside gateway-writer", "clickhouse", sag_old, with_gateway(with_sag()), SAG + GW, True),
        ("showback-alter-grant: changed, not named", "clickhouse", sag_old, with_sag(), [], False),
        ("showback-alter-grant: named, no change", "clickhouse", sag_old, sag_old, SAG, False),
        ("showback-alter-grant: the old spec already has the new statement", "clickhouse", with_sag(), with_sag(), SAG, False),
        ("showback-alter-grant: the old spec has another statement", "clickhouse", with_sag(), with_sag(lambda n: sag_users(n).update({"grants": [{"query": "GRANT x"}]})), SAG, False),
        ("showback-alter-grant: a broader statement (DROP DATABASE)", "clickhouse", sag_old, with_sag(lambda n: sag_users(n)["grants"][0].update({"query": SHOWBACK_NEW_GRANT + ", DROP DATABASE ON showback.*"})), SAG, False),
        ("showback-alter-grant: a second grants item", "clickhouse", sag_old, with_sag(lambda n: sag_users(n)["grants"].append({"query": "GRANT SELECT ON default.otel_traces"})), SAG, False),
        ("showback-alter-grant: the old spec has no showback_app", "clickhouse", ch47, with_sag(), SAG, False),
        ("showback-migrate-grants: from 0.1.104-0.1.110 (the statement with ALTER ADD COLUMN)", "clickhouse", sag_new, with_smg_(sag_new), SMG_, True),
        ("showback-migrate-grants: from 0.1.104-0.1.110, beside gateway-writer", "clickhouse", sag_new, with_gateway(with_smg_(sag_new)), SMG_ + GW, True),
        ("showback-migrate-grants: composed with showback-alter-grant, from 0.1.84 (this one first)", "clickhouse", sag_old, with_smg_(sag_old), SMG_ + SAG, True),
        ("showback-migrate-grants: composed with showback-alter-grant and gateway-writer", "clickhouse", sag_old, with_gateway(with_smg_(sag_old)), SMG_ + SAG + GW, True),
        ("showback-migrate-grants: composed, but showback-alter-grant first (it cannot see the statement it expects)", "clickhouse", sag_old, with_smg_(sag_old), SAG + SMG_, False),
        ("showback-migrate-grants: from 0.1.84 without showback-alter-grant (ALTER ADD COLUMN left unexplained)", "clickhouse", sag_old, with_smg_(sag_old), SMG_, False),
        ("showback-migrate-grants: changed, not named", "clickhouse", sag_new, with_smg_(sag_new), [], False),
        ("showback-migrate-grants: changed, only showback-alter-grant named", "clickhouse", sag_old, with_smg_(sag_old), SAG, False),
        ("showback-migrate-grants: named, no change", "clickhouse", sag_new, sag_new, SMG_, False),
        ("showback-migrate-grants: the old spec already has the new statement", "clickhouse", with_smg_(sag_new), with_smg_(sag_new), SMG_, False),
        ("showback-migrate-grants: the old spec has another statement", "clickhouse", with_smg_(sag_new, lambda n: sag_users(n).update({"grants": [{"query": "GRANT x"}]})), with_smg_(sag_new), SMG_, False),
        ("showback-migrate-grants: a broader statement (DROP DATABASE)", "clickhouse", sag_new, with_smg_(sag_new, lambda n: sag_users(n)["grants"][0].update({"query": SHOWBACK_MIGRATE_GRANT + ", DROP DATABASE ON showback.*"})), SMG_, False),
        ("showback-migrate-grants: only one of the two privileges", "clickhouse", sag_new, with_smg_(sag_new, lambda n: sag_users(n)["grants"][0].update({"query": SHOWBACK_MIGRATE_GRANT.replace("ALTER VIEW MODIFY QUERY, ", "")})), SMG_, False),
        ("showback-migrate-grants: a second grants item", "clickhouse", sag_new, with_smg_(sag_new, lambda n: sag_users(n)["grants"].append({"query": "GRANT SELECT ON default.otel_traces"})), SMG_, False),
        ("showback-migrate-grants: showback_app changed beyond its grants", "clickhouse", sag_new, with_smg_(sag_new, lambda n: sag_users(n).update({"profile": "analyst"})), SMG_, False),
        ("showback-migrate-grants: the old spec has no showback_app", "clickhouse", ch47, with_smg_(sag_new), SMG_, False),
        ("showback-migrate-grants: named beside showback-user (which adds the user whole, so nothing to migrate)", "clickhouse", ch47, with_sb(ch47, lambda n: sag_users(n).update({"profile": "default", "grants": [{"query": SHOWBACK_MIGRATE_GRANT}]})), SBK + SMG_, False),
        ("showback-user: the user is added with the current statement", "clickhouse", ch47, with_sb(ch47, lambda n: sag_users(n).update({"profile": "default", "grants": [{"query": SHOWBACK_MIGRATE_GRANT}]})), SBK, True),
        ("showback-migrate-grants: another user as well", "clickhouse", sag_new, with_smg_(sag_new, lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), SMG_, False),
        ("audit-sealer-setting: exactly the new statement", "clickhouse", ass_old, with_ass(), ASS, True),
        ("audit-sealer-setting: beside gateway-writer", "clickhouse", ass_old, with_gateway(with_ass()), ASS + GW, True),
        ("audit-sealer-setting: from a release before 0.1.108, named before audit-immutability", "clickhouse", ai_old, with_ass(base=ai_old, fn=lambda n: n["containerTemplate"]["env"].append({"name": AUDIT_IMM_ENV, "valueFrom": {"secretKeyRef": {"name": AUDIT_IMM_SECRET, "key": "password_sha256_hex"}}}) or ai_users(n).update({"audit_exporter": {"password_sha256_hex": {"@from_env": AUDIT_IMM_ENV}, "profile": "default", "grants": copy.deepcopy(exporter_grants)}}) or ai_users(n)["audit_verifier"]["grants"][0].update({"query": AUDIT_VERIFIER_OLD + AUDIT_VERIFIER_SUFFIX})), ASS + AI, True),
        ("audit-sealer-setting: changed, not named", "clickhouse", ass_old, with_ass(), [], False),
        ("audit-sealer-setting: named, no change", "clickhouse", ass_old, ass_old, ASS, False),
        ("audit-sealer-setting: the old spec already has it", "clickhouse", with_ass(), with_ass(), ASS, False),
        ("audit-sealer-setting: a broader statement (ALTER DELETE)", "clickhouse", ass_old, with_ass(lambda n: ai_users(n)["audit_sealer"]["grants"][0].update({"query": ass_stmt + AUDIT_SEALER_SETTING + ", ALTER DELETE ON default.krateo_audit_seal"})), ASS, False),
        ("audit-sealer-setting: on another table", "clickhouse", ass_old, with_ass(lambda n: ai_users(n)["audit_sealer"]["grants"][0].update({"query": ass_stmt + ", ALTER MODIFY SETTING ON default.krateo_audit_worm"})), ASS, False),
        ("audit-sealer-setting: a second grants item", "clickhouse", ass_old, with_ass(lambda n: ai_users(n)["audit_sealer"]["grants"].append({"query": "GRANT SELECT ON default.otel_traces"})), ASS, False),
        ("audit-sealer-setting: the sealer changed beyond its grants", "clickhouse", ass_old, with_ass(lambda n: ai_users(n)["audit_sealer"].update({"profile": "ingest"})), ASS, False),
        ("audit-sealer-setting: the old spec has no audit_sealer", "clickhouse", ch47, with_ass(), ASS, False),
        ("assistants-login-grant: exactly the new statement", "clickhouse", alg_old, with_alg(), ALG, True),
        ("assistants-login-grant: beside gateway-writer", "clickhouse", alg_old, with_gateway(with_alg()), ALG + GW, True),
        ("assistants-login-grant: changed, not named", "clickhouse", alg_old, with_alg(), [], False),
        ("assistants-login-grant: named, no change", "clickhouse", alg_old, alg_old, ALG, False),
        ("assistants-login-grant: the old spec already lacks it", "clickhouse", with_alg(), with_alg(), ALG, False),
        ("assistants-login-grant: a table dropped too (otel_traces)", "clickhouse", alg_old, with_alg(lambda n: ai_users(n)["mcp_reader"]["grants"][0].update({"query": MCP_READER_TELEMETRY.replace(", SELECT ON default.otel_traces", "")})), ALG, False),
        ("assistants-login-grant: a second grants item", "clickhouse", alg_old, with_alg(lambda n: ai_users(n)["mcp_reader"]["grants"].append({"query": "GRANT SELECT ON default.krateo_audit"})), ALG, False),
        ("assistants-login-grant: the user changed beyond its grants", "clickhouse", alg_old, with_alg(lambda n: ai_users(n)["mcp_reader"].update({"profile": "analyst"})), ALG, False),
        ("assistants-login-grant: the old spec has no mcp_reader", "clickhouse", ch47, with_alg(base=alg_old), ALG, False),
        ("portal-error-settings: exactly the two settings", "clickhouse", with_pwe(), with_pes(), PES, True),
        ("portal-error-settings: beside portal-wait-end", "clickhouse", ch47, with_pes(), PES + PWE, True),
        ("portal-error-settings: beside portal-wait-end, named after it", "clickhouse", ch47, with_pes(), PWE + PES, True),
        ("portal-error-settings: with ops-users and portal-wait-end, named last", "clickhouse", ch45_old, with_pes(base=with_pwe(base=ch45_new(uc=False))), OU + PWE + PES, True),
        ("portal-error-settings: changed, not named", "clickhouse", with_pwe(), with_pes(), [], False),
        ("portal-error-settings: named, no change", "clickhouse", with_pwe(), with_pwe(), PES, False),
        ("portal-error-settings: the old profile already has them", "clickhouse", with_pes(), with_pes(), PES, False),
        ("portal-error-settings: only one of the two", "clickhouse", with_pwe(), with_pes(lambda n: pwe_prof(n).pop("timeout_overflow_mode")), PES, False),
        ("portal-error-settings: errors in the answer's format (1)", "clickhouse", with_pwe(), with_pes(lambda n: pwe_prof(n).update({"http_write_exception_in_output_format": 1})), PES, False),
        ("portal-error-settings: a boolean instead of 0", "clickhouse", with_pwe(), with_pes(lambda n: pwe_prof(n).update({"http_write_exception_in_output_format": False})), PES, False),
        ("portal-error-settings: break instead of throw", "clickhouse", with_pwe(), with_pes(lambda n: pwe_prof(n).update({"timeout_overflow_mode": "break"})), PES, False),
        ("portal-error-settings: a third key in the profile", "clickhouse", with_pwe(), with_pes(lambda n: pwe_prof(n).update({"max_memory_usage": 1})), PES, False),
        ("portal-error-settings: the old spec has no portal_reader_snowplow", "clickhouse", ch47_noprof, with_pes(), PES, False),
        ("portal-wait-end: exactly the three values (two keys, 9 s)", "clickhouse", ch47, with_pwe(), PWE, True),
        ("portal-wait-end: with ops-users, from before both, named last", "clickhouse", ch45_old, with_pwe(base=ch45_new(uc=False)), OU + PWE, True),
        ("portal-wait-end: with ops-users, a further key in the profile", "clickhouse", ch45_old, with_pwe(lambda n: pwe_prof(n).update({"x": 1}), base=ch45_new(uc=False)), OU + PWE, False),
        ("portal-wait-end: with ops-users, itself not named", "clickhouse", ch45_old, with_pwe(base=ch45_new(uc=False)), OU, False),
        ("portal-wait-end: beside gateway-writer", "clickhouse", ch47, with_gateway(with_pwe()), PWE + GW, True),
        ("portal-wait-end: changed, not named", "clickhouse", ch47, with_pwe(), [], False),
        ("portal-wait-end: named, no change", "clickhouse", ch47, ch47, PWE, False),
        ("portal-wait-end: the old profile already has them", "clickhouse", with_pwe(), with_pwe(), PWE, False),
        ("portal-wait-end: only http_wait_end_of_query", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).pop("http_response_buffer_size")), PWE, False),
        ("portal-wait-end: only the buffer size", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).pop("http_wait_end_of_query")), PWE, False),
        ("portal-wait-end: another buffer size (8 MiB)", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"http_response_buffer_size": 8388608})), PWE, False),
        ("portal-wait-end: the setting is off (0)", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"http_wait_end_of_query": 0})), PWE, False),
        ("portal-wait-end: the time limit stays 15", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"max_execution_time": 15})), PWE, False),
        ("portal-wait-end: the constraint max stays 15", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n)["constraints"]["max_execution_time"].update({"max": 15})), PWE, False),
        ("portal-wait-end: the time limit is 10, not 9", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"max_execution_time": 10})), PWE, False),
        ("portal-wait-end: the time limit is a boolean", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"max_execution_time": True})), PWE, False),
        ("portal-wait-end: a boolean instead of 1", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"http_wait_end_of_query": True})), PWE, False),
        ("portal-wait-end: a third key in the profile (max_memory_usage)", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n).update({"max_memory_usage": 1})), PWE, False),
        ("portal-wait-end: a constraint on it too", "clickhouse", ch47, with_pwe(lambda n: pwe_prof(n)["constraints"].update({"http_wait_end_of_query": {"const": True}})), PWE, False),
        ("portal-wait-end: the old spec has no portal_reader_snowplow", "clickhouse", ch47_noprof, with_pwe(), PWE, False),
        ("portal-wait-end: the keys landed in another profile", "clickhouse", ch47, with_pwe(lambda n: (pwe_prof(n).pop("http_wait_end_of_query"), pwe_prof(n).pop("http_response_buffer_size"), n["settings"]["extraUsersConfig"]["profiles"].update({"exec_reader": dict(PORTAL_WAIT_END)}))), PWE, False),
        ("audit-immutability: exactly its changes", "clickhouse", ai_old, with_ai(), AI, True),
        ("audit-immutability: beside gateway-writer", "clickhouse", ai_old, with_gateway(with_ai()), AI + GW, True),
        ("audit-immutability: beside showback-user and llm-usage-writer", "clickhouse", ai_old, with_sb(with_llm(with_ai())), AI + SBK + LU, True),
        ("audit-immutability: changed, not named", "clickhouse", ai_old, with_ai(), [], False),
        ("audit-immutability: named, no change", "clickhouse", ai_old, ai_old, AI, False),
        ("audit-immutability: the old spec already has it", "clickhouse", with_ai(), with_ai(), AI, False),
        ("audit-immutability: the old sealer statement is another one", "clickhouse", with_ai(grants=False, user=False, env=False, fn=lambda n: ai_users(n)["audit_sealer"]["grants"][0].update({"query": "GRANT x"})), with_ai(), AI, False),
        ("audit-immutability: no env entry", "clickhouse", ai_old, with_ai(env=False), AI, False),
        ("audit-immutability: no exporter user", "clickhouse", ai_old, with_ai(user=False), AI, False),
        ("audit-immutability: the sealer statement is not widened", "clickhouse", ai_old, with_ai(grants=False, fn=lambda n: ai_users(n)["audit_verifier"]["grants"][0].update({"query": AUDIT_VERIFIER_OLD + AUDIT_VERIFIER_SUFFIX})), AI, False),
        ("audit-immutability: the sealer gains DELETE", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_sealer"]["grants"][0].update({"query": ai_users(n)["audit_sealer"]["grants"][0]["query"] + ", ALTER DELETE ON default.krateo_audit_seal"})), AI, False),
        ("audit-immutability: the verifier gains INSERT", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_verifier"]["grants"][0].update({"query": ai_users(n)["audit_verifier"]["grants"][0]["query"] + ", INSERT ON default.krateo_audit_export"})), AI, False),
        ("audit-immutability: a broader exporter statement", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_exporter"]["grants"][0].update({"query": exporter_grants[0]["query"] + ", INSERT ON default.krateo_audit_seal"})), AI, False),
        ("audit-immutability: a second exporter grants item", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_exporter"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), AI, False),
        ("audit-immutability: the env entry reads another Secret", "clickhouse", ai_old, with_ai(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "gateway-writer"})), AI, False),
        ("audit-immutability: an inline hash instead of @from_env", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_exporter"].update({"password_sha256_hex": "abc"})), AI, False),
        ("audit-immutability: the sealer changed beyond its grants", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n)["audit_sealer"].update({"profile": "ingest"})), AI, False),
        ("audit-immutability: another user as well", "clickhouse", ai_old, with_ai(fn=lambda n: ai_users(n).update({"evil": {}})), AI, False),
        ("audit-immutability: an unrelated field changed", "clickhouse", ai_old, with_ai(fn=lambda n: n.update({"replicas": 2})), AI, False),
        ("audit-immutability: the old spec has no audit_sealer", "clickhouse", ch47, with_ai(base=ch47, grants=False), AI, False),
        ("maintenance-windows: exactly its changes", "clickhouse", mw_old, with_mw(), MW, True),
        ("maintenance-windows: with chart_ddl in the old spec", "clickhouse", mw_old_ddl, with_mw(base=mw_old_ddl), MW, True),
        ("maintenance-windows: beside gateway-writer", "clickhouse", mw_old, with_gateway(with_mw()), MW + GW, True),
        ("maintenance-windows: changed, not named", "clickhouse", mw_old, with_mw(), [], False),
        ("maintenance-windows: named, no change", "clickhouse", mw_old, mw_old, MW, False),
        ("maintenance-windows: the old spec already has it", "clickhouse", with_mw(), with_mw(), MW, False),
        ("maintenance-windows: no env entry", "clickhouse", mw_old, with_mw(env=False), MW, False),
        ("maintenance-windows: no user", "clickhouse", mw_old, with_mw(user=False), MW, False),
        ("maintenance-windows: the env entry reads another Secret", "clickhouse", mw_old, with_mw(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-hyperdx-credentials"})), MW, False),
        ("maintenance-windows: an inline hash instead of @from_env", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n)["maintenance_sync"].update({"password_sha256_hex": "abc"})), MW, False),
        ("maintenance-windows: a broader maintenance_sync statement (ALTER DELETE)", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n)["maintenance_sync"]["grants"][0].update({"query": mw_grants[0]["query"] + ", ALTER DELETE ON default.krateo_maintenance_windows"})), MW, False),
        ("maintenance-windows: a second maintenance_sync grants item", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n)["maintenance_sync"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), MW, False),
        ("maintenance-windows: hyperdx gains more than the one table", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n)["hyperdx"]["grants"][0].update({"query": mw_users(n)["hyperdx"]["grants"][0]["query"] + ", SELECT ON default.otel_traces_trace_id_ts"})), MW, False),
        ("maintenance-windows: hyperdx is not widened at all", "clickhouse", mw_old, with_mw(grants=False), MW, False),
        ("maintenance-windows: chart_ddl is not widened", "clickhouse", mw_old_ddl, with_mw(base=mw_old_ddl, fn=lambda n: mw_users(n)["chart_ddl"]["grants"][0].update({"query": "GRANT CREATE DATABASE ON cmp.*"})), MW, False),
        ("maintenance-windows: chart_ddl gains DROP TABLE", "clickhouse", mw_old_ddl, with_mw(base=mw_old_ddl, fn=lambda n: mw_users(n)["chart_ddl"]["grants"][0].update({"query": mw_users(n)["chart_ddl"]["grants"][0]["query"] + ", DROP TABLE ON default.krateo_maintenance_windows"})), MW, False),
        ("maintenance-windows: hyperdx changed beyond its grants", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n)["hyperdx"].update({"profile": "analyst"})), MW, False),
        ("maintenance-windows: another user as well", "clickhouse", mw_old, with_mw(fn=lambda n: mw_users(n).update({"evil": {}})), MW, False),
        ("maintenance-windows: an unrelated field changed", "clickhouse", mw_old, with_mw(fn=lambda n: n.update({"replicas": 2})), MW, False),
        ("maintenance-windows: the old spec has no hyperdx", "clickhouse", ch47, with_mw(base=ch47, grants=False), MW, False),
        ("audit-page-state: exactly the five statements", "clickhouse", aps_old, with_aps(), APS, True),
        ("audit-page-state: from a release without the page's users, named before audit-page-table", "clickhouse", apt_old, with_aps(base=with_apt()), APS + APT, True),
        ("audit-page-state: named after audit-page-table is refused (name it first)", "clickhouse", apt_old, with_aps(base=with_apt()), APT + APS, False),
        ("audit-page-state: changed, not named", "clickhouse", aps_old, with_aps(), [], False),
        ("audit-page-state: named, no change", "clickhouse", aps_old, aps_old, APS, False),
        ("audit-page-state: the old spec already has it", "clickhouse", with_aps(), with_aps(), APS, False),
        *((f"audit-page-state: {u_} does not gain its rights", "clickhouse", aps_old, with_aps(leave=(u_,)), APS, False) for u_ in (*PAGE_STATE_BEFORE, "snowplow_reader", "hyperdx")),
        ("audit-page-state: page_ddl gains DROP TABLE as well", "clickhouse", aps_old,
         with_aps(lambda n: apt_users(n)["page_ddl"]["grants"][0].update({"query": "GRANT DROP TABLE ON default.page_check, " + apt_users(n)["page_ddl"]["grants"][0]["query"][6:]})), APS, False),
        ("audit-page-state: page_view becomes reachable from the network", "clickhouse", aps_old, with_aps(lambda n: apt_users(n)["page_view"].pop("networks")), APS, False),
        ("audit-page-table: exactly its changes", "clickhouse", apt_old, with_apt(), APT, True),
        ("audit-page-table: changed, not named", "clickhouse", apt_old, with_apt(), [], False),
        ("audit-page-table: named, no change", "clickhouse", apt_old, apt_old, APT, False),
        ("audit-page-table: the old spec already has page_ddl", "clickhouse", with_apt(), with_apt(), APT, False),
        ("audit-page-table: no env variable", "clickhouse", apt_old, with_apt(env=False), APT, False),
        ("audit-page-table: no users", "clickhouse", apt_old, with_apt(users=False), APT, False),
        ("audit-page-table: grants of the readers not widened", "clickhouse", apt_old, with_apt(grants=False), APT, False),
        ("audit-page-table: a variable reads another Secret", "clickhouse", apt_old,
         with_apt(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-chart-ddl-credentials"})), APT, False),
        ("audit-page-table: an inline hash instead of @from_env", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["page_ddl"].update({"password_sha256_hex": "abc"})), APT, False),
        ("audit-page-table: a definer reachable from the network", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["page_feed"].update({"networks": {"ip": ["::/0"]}})), APT, False),
        ("audit-page-table: a definer without networks", "clickhouse", apt_old, with_apt(fn=lambda n: apt_users(n)["page_view"].pop("networks")), APT, False),
        ("audit-page-table: page_ddl gains DROP TABLE", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["page_ddl"]["grants"][0].update({"query": apt_fixture["page_ddl"][0]["query"] + ", DROP TABLE ON default.krateo_audit_page_data"})), APT, False),
        ("audit-page-table: page_feed gains a second grants item", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["page_feed"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), APT, False),
        ("audit-page-table: chart_ddl gains SELECT on krateo_audit", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["chart_ddl"]["grants"][0].update({"query": "GRANT CREATE DATABASE ON cmp.*, SELECT ON default.krateo_audit"})), APT, False),
        ("audit-page-table: snowplow_reader gains more than the two tables", "clickhouse", apt_old,
         with_apt(fn=lambda n: apt_users(n)["snowplow_reader"]["grants"][0].update({"query": apt_users(n)["snowplow_reader"]["grants"][0]["query"] + ", SELECT ON default.otel_traces_trace_id_ts"})), APT, False),
        ("audit-page-table: hyperdx changed beyond its grants", "clickhouse", apt_old, with_apt(fn=lambda n: apt_users(n)["hyperdx"].update({"profile": "analyst"})), APT, False),
        ("audit-page-table: another user as well", "clickhouse", apt_old, with_apt(fn=lambda n: apt_users(n).update({"evil": {}})), APT, False),
        ("audit-page-table: an unrelated field changed", "clickhouse", apt_old, with_apt(fn=lambda n: n.update({"replicas": 2})), APT, False),
        ("security-log-table: exactly its changes", "clickhouse", sec_old, with_sec(), SEC, True),
        ("security-log-table: from a release without page_ddl, beside audit-page-table", "clickhouse", apt_old,
         with_sec(base=with_apt(), fn=lambda n: apt_users(n)["page_ddl"].update({"grants": copy.deepcopy(apt_fixture["page_ddl"])})), SEC + APT, True),
        ("security-log-table: changed, not named", "clickhouse", sec_old, with_sec(), [], False),
        ("security-log-table: named, no change", "clickhouse", sec_old, sec_old, SEC, False),
        ("security-log-table: the old spec already has the users", "clickhouse", with_sec(), with_sec(), SEC, False),
        ("security-log-table: no env variable", "clickhouse", sec_old, with_sec(env=False), SEC, False),
        ("security-log-table: no users", "clickhouse", sec_old, with_sec(users=False), SEC, False),
        ("security-log-table: grants not widened", "clickhouse", sec_old, with_sec(grants=False), SEC, False),
        ("security-log-table: a variable reads another Secret", "clickhouse", sec_old,
         with_sec(fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "clickhouse-chart-ddl-credentials"})), SEC, False),
        ("security-log-table: the definer reachable from the network", "clickhouse", sec_old, with_sec(fn=lambda n: apt_users(n)["security_check"].pop("networks")), SEC, False),
        ("security-log-table: the writer may also read", "clickhouse", sec_old, with_sec(fn=sec_more("security_writer", ", SELECT ON krateo_security.krateo_security_logs")), SEC, False),
        ("security-log-table: the reader in a profile that may write", "clickhouse", sec_old, with_sec(fn=lambda n: apt_users(n)["security_reader"].update({"profile": "default"})), SEC, False),
        ("security-log-table: chart_ddl gains the right to read a whole row", "clickhouse", sec_old, with_sec(fn=sec_more("chart_ddl", ", SELECT ON krateo_security.krateo_security_logs")), SEC, False),
        ("security-log-table: page_ddl gains DROP TABLE", "clickhouse", sec_old, with_sec(fn=sec_more("page_ddl", ", DROP TABLE ON default.krateo_audit_page_data")), SEC, False),
        ("security-log-table: another user as well", "clickhouse", sec_old, with_sec(fn=lambda n: apt_users(n).update({"evil": {}})), SEC, False),
        ("security-log-table: an unrelated field changed", "clickhouse", sec_old, with_sec(fn=lambda n: n.update({"replicas": 2})), SEC, False),
        ("collector-user-grants: exactly its changes", "clickhouse", cug_old, with_cug(), CUG, True),
        ("collector-user-grants: from a release without chart_ddl", "clickhouse", cug_noddl, with_cug(base=cug_noddl), CUG, True),
        ("collector-user-grants: beside security-log-table, named first", "clickhouse", cug_old, with_cug(base=with_sec(base=cug_old)), CUG + SEC, True),
        ("collector-user-grants: beside security-log-table, named after it", "clickhouse", cug_old, with_cug(base=with_sec(base=cug_old)), SEC + CUG, False),
        ("collector-user-grants: changed, not named", "clickhouse", cug_old, with_cug(), [], False),
        ("collector-user-grants: named, no change", "clickhouse", cug_old, cug_old, CUG, False),
        ("collector-user-grants: the old spec already has the statement", "clickhouse", with_cug(), with_cug(), CUG, False),
        ("collector-user-grants: otelcollector keeps upstream's statement", "clickhouse", cug_old, with_cug(otel=False), CUG, False),
        ("collector-user-grants: chart_ddl is not widened", "clickhouse", cug_old, with_cug(ddl=False), CUG, False),
        ("collector-user-grants: otelcollector may also insert elsewhere", "clickhouse", cug_old, with_cug(fn=sec_more("otelcollector", ", INSERT ON default.krateo_slo_daily")), CUG, False),
        ("collector-user-grants: a second grants item", "clickhouse", cug_old, with_cug(fn=lambda n: apt_users(n)["otelcollector"]["grants"].append({"query": "GRANT SELECT ON default.*"})), CUG, False),
        ("collector-user-grants: otelcollector in another profile", "clickhouse", cug_old, with_cug(fn=lambda n: apt_users(n)["otelcollector"].update({"profile": "ingest"})), CUG, False),
        ("collector-user-grants: chart_ddl gains SELECT as well", "clickhouse", cug_old, with_cug(fn=sec_more("chart_ddl", ", SELECT ON default.krateo_audit")), CUG, False),
        ("collector-user-grants: another user as well", "clickhouse", cug_old, with_cug(fn=lambda n: apt_users(n).update({"evil": {}})), CUG, False),
        ("collector-user-grants: an unrelated field changed", "clickhouse", cug_old, with_cug(fn=lambda n: n.update({"replicas": 2})), CUG, False),
        ("keeper-like: none named, identical", "keeper", {"replicas": 1}, {"replicas": 1}, SL + MM, True),
        ("keeper-like: none named, changed", "keeper", {"replicas": 1}, {"replicas": 3}, SL + MM, False),
        ("clickhouse with only mongo-memory named: a logger change is beyond it", "clickhouse", ch_old, ch_new(user=False), MM, False),
    ]
    fx = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["showback_app"]
    for name, got_ok in (("showback-migrate-grants: SHOWBACK_MIGRATE_GRANT is the chart's showback_app statement (the fixture's)", fx == [{"query": SHOWBACK_MIGRATE_GRANT}]),):
        bad += not got_ok
        print(f"{'ok  ' if got_ok else 'FAIL'} {name}")
    for name, got_ok in (("logger_problems: the one logger passes", not logger_problems(ch_new(user=False))),
                         ("logger_problems: the old spec (logger only in extraConfig) fails", bool(logger_problems(ch_old))),
                         ("logger_problems: both definitions fail", bool(logger_problems(ch_new(lambda n: n["settings"]["extraConfig"].update({"logger": dict(LOGGER)}), user=False))))):
        bad += not got_ok
        print(f"{'ok  ' if got_ok else 'FAIL'} {name}")
    POD_A, RESTARTED_ONCE = ("uid-a", (("mongod", 1),), True), ("uid-a", (("mongod", 2),), True)
    RESTARTED_NOT_READY, REPLACED = ("uid-a", (("mongod", 2),), False), ("uid-b", (("mongod", 0),), False)
    REPLACED_READY = ("uid-b", (("mongod", 0),), True)
    for name, states, want in (
            ("count_disruptions: no change is 0", [POD_A, POD_A], 0),
            ("count_disruptions: one replacement is 1", [POD_A, REPLACED, REPLACED_READY], 1),
            ("count_disruptions: one in-place restart is 1", [POD_A, RESTARTED_ONCE], 1),
            ("count_disruptions: readiness flapping on the same pod is 0", [RESTARTED_ONCE, RESTARTED_NOT_READY, RESTARTED_ONCE], 0),
            ("count_disruptions: in-place restart then replacement is 2 (UID-only comparison sees 1)", [POD_A, RESTARTED_ONCE, RESTARTED_NOT_READY, REPLACED, REPLACED_READY], 2),
            ("count_disruptions: a replacement that restarts once is 2", [POD_A, REPLACED, ("uid-b", (("mongod", 1),), True)], 2)):
        got = count_disruptions(states)
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}")
    job_pod = {"metadata": {"name": "x-version-probe-abc", "ownerReferences": [{"kind": "Job"}]}}
    sts_pod = {"metadata": {"name": "x-0", "ownerReferences": [{"kind": "StatefulSet"}]}}
    bare_pod = {"metadata": {"name": "y"}}
    t1 = {"metadata": {"annotations": {"checksum": "a"}}, "spec": {"containers": [{"image": "h:1"}]}}
    t2 = {"metadata": {"annotations": {"checksum": "b"}}, "spec": {"containers": [{"image": "h:1"}]}}
    for name, got, want in (
            ("a Job-owned pod is not a server pod", is_server_pod(job_pod), False),
            ("a StatefulSet pod is", is_server_pod(sts_pod), True),
            ("a pod without owners is", is_server_pod(bare_pod), True),
            ("HyperDX rolls when the template changed", hyperdx_should_roll(t1, t2)[0], True),
            ("HyperDX stays when the template is identical", hyperdx_should_roll(t1, dict(t1))[0], False)):
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    # schema-job (0.1.99): startup_scripts is gone, chart_ddl and its env variable are added; the older changes' startup parts are the Job's.
    SJ = ["schema-job"]
    ddl_grants = expected.fixture(pathlib.Path(__file__).resolve().parent.parent)["rendered"]["chart_ddl"]

    def sj_apply(n, env=True, user=True, startup=False, fn=lambda n: None):
        n = copy.deepcopy(n)
        if env:
            n["containerTemplate"]["env"].append({"name": CHART_DDL_ENV, "valueFrom": {"secretKeyRef": {
                "name": CHART_DDL_SECRET, "key": "password_sha256_hex"}}})
        if user:
            n["settings"]["extraUsersConfig"]["users"]["chart_ddl"] = {
                "password_sha256_hex": {"@from_env": CHART_DDL_ENV}, "profile": "default", "grants": copy.deepcopy(ddl_grants)}
        if not startup:
            n["settings"]["extraConfig"].pop("startup_scripts", None)
        fn(n)
        return n
    sju = lambda n: n["settings"]["extraUsersConfig"]["users"]["chart_ddl"]
    with_startup = lambda n: n["settings"]["extraConfig"].update({"startup_scripts": copy.deepcopy(CMP_STARTUP)})
    bl_no_startup = bl_apply(copy.deepcopy(chb_old), scripts=False)
    bl_no_startup["settings"]["extraConfig"].pop("startup_scripts", None)
    cases += [
        ("schema-job: from a release that had startup_scripts", "clickhouse", chb_old, sj_apply(chb_old), SJ, True),
        ("schema-job: from a release with none", "clickhouse", ch45_old, sj_apply(ch45_old), SJ, True),
        ("schema-job: with billing-views, whose startup scripts are the Job's now", "clickhouse", chb_old,
         sj_apply(bl_no_startup), BL + SJ, True),
        ("schema-job: with billing-views named first", "clickhouse", chb_old, sj_apply(bl_no_startup), SJ + BL, True),
        ("schema-job: billing-views alone does not accept the removal of the startup scripts", "clickhouse", chb_old, bl_no_startup, BL, False),
        ("schema-job: the startup scripts are still there", "clickhouse", chb_old, sj_apply(chb_old, startup=True), SJ, False),
        ("schema-job: the startup scripts changed instead of removed", "clickhouse", chb_old,
         sj_apply(chb_old, startup=True, fn=lambda n: n["settings"]["extraConfig"]["startup_scripts"]["scripts"].append({"query": "CREATE DATABASE x"})), SJ, False),
        ("schema-job: a dedup statement left in extraConfig", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: n["settings"]["extraConfig"].update({"x": "non_replicated_deduplication_window"})), SJ + ["otel-dedup-window"], False),
        ("schema-job: no env entry", "clickhouse", chb_old, sj_apply(chb_old, env=False), SJ, False),
        ("schema-job: no user", "clickhouse", chb_old, sj_apply(chb_old, user=False), SJ, False),
        ("schema-job: the env entry reads another Secret", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: n["containerTemplate"]["env"][-1]["valueFrom"]["secretKeyRef"].update({"name": "gateway-writer"})), SJ, False),
        ("schema-job: a broader grant", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: sju(n)["grants"][0].update({"query": ddl_grants[0]["query"] + ", DROP TABLE ON default.otel_logs"})), SJ, False),
        ("schema-job: a second grants item", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: sju(n)["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), SJ, False),
        ("schema-job: an inline hash instead of @from_env", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: sju(n).update({"password_sha256_hex": "abc"})), SJ, False),
        ("schema-job: a network limit nobody declared", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: sju(n).update({"networks": {"ip": ["::1"]}})), SJ, False),
        ("schema-job: another profile", "clickhouse", chb_old, sj_apply(chb_old, fn=lambda n: sju(n).update({"profile": "ingest"})), SJ, False),
        ("schema-job: an unrelated field changed", "clickhouse", chb_old, sj_apply(chb_old, fn=lambda n: n.update({"replicas": 2})), SJ, False),
        ("schema-job: an extra user as well", "clickhouse", chb_old,
         sj_apply(chb_old, fn=lambda n: n["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), SJ, False),
        ("schema-job: not named, the removal is refused", "clickhouse", chb_old, sj_apply(chb_old), [], False),
    ]
    for name, cr, old, new, names, want_ok in cases:
        probs = change_problems(cr, old, new, names)
        ok = (not probs) == want_ok
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name}: {'accepted' if not probs else 'refused (' + probs[0] + ')'}")
    bad += report_self_test()
    print(f"{bad} failure(s)")
    return 1 if bad else 0


# ---- TLS as an option: the certificates, the handshakes and the phase that runs after the upgrade (--tls) ----

def openssl(*args, input_=None):
    return run("openssl", *args, input_=input_).stdout


def tls_ca(tmp, name):
    """A CA that satisfies strict verification (basicConstraints, keyUsage, key identifier): (cert path, key path)."""
    crt, key = tmp / f"{name}.crt", tmp / f"{name}.key"
    run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(key), "-out", str(crt),
        "-days", "2", "-subj", f"/CN={name}", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash")
    return crt, key


def tls_leaf(tmp, name, ca, names, serial):
    """A server certificate for `names` signed by `ca`, with the serial `serial`: (cert path, key path)."""
    crt, key, csr, ext = tmp / f"{name}.crt", tmp / f"{name}.key", tmp / f"{name}.csr", tmp / f"{name}.ext"
    run("openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", str(key), "-out", str(csr), "-subj", "/CN=clickhouse")
    ext.write_text("basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\n"
                   "authorityKeyIdentifier=keyid\nsubjectAltName=" + ",".join(f"DNS:{n}" for n in names) + "\n")
    run("openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca[0]), "-CAkey", str(ca[1]), "-set_serial", str(serial), "-days", "2", "-out", str(crt), "-extfile", str(ext))
    return crt, key


def tls_names(chart):
    """The names of the server Certificate the chart would ask cert-manager for (the chart's own list, rendered here), so the test certificate
    has exactly those."""
    import yaml
    r = run("helm", "template", "obs", str(chart), "-n", NS, "--set", "defaultAlerts.enabled=false", "--set", f"{TLS_SET}.enabled=true",
            "--set", f"{TLS_SET}.serverCertSecret.name={TLS_SECRET}", "--set", "clickhouseTls.certificate.enabled=true",
            "--set", "clickhouseTls.certificate.issuerRef.name=test-issuer",
            # this render asks no cluster and comes before the Secret; the upgrades below do not set it, so the chart looks the Secret up there
            "--set", "clickhouseTls.serverSecretsExist=true")
    certs = [d for d in yaml.safe_load_all(r.stdout) if d and d.get("kind") == "Certificate"]
    return certs[0]["spec"]["dnsNames"]


def tls_secret(kube, leaf, ca):
    """(Re)write Secret TLS_SECRET: tls.crt, tls.key, ca.crt."""
    out = kube.kn("create", "secret", "generic", TLS_SECRET, f"--from-file=tls.crt={leaf[0]}", f"--from-file=tls.key={leaf[1]}",
                  f"--from-file=ca.crt={ca[0]}", "--dry-run=client", "-o", "yaml").stdout
    kube.kn("apply", "-f", "-", input_=out)


def serial_of(crt):
    return openssl("x509", "-in", str(crt), "-noout", "-serial").strip().split("=")[1].lstrip("0").upper()


def handshake(port, host, cafile=None):
    """A verified TLS handshake to 127.0.0.1:port (a port-forward), checking the certificate against `host` and, when given, only the CA in
    `cafile` (else the system roots). TLS 1.2 or later. Returns the peer certificate's serial and the protocol; raises ssl.SSLError when refused."""
    ctx = ssl.create_default_context(cafile=str(cafile) if cafile else None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s, ctx.wrap_socket(s, server_hostname=host) as t:
        der = t.getpeercert(binary_form=True)
        t.sendall(b"GET /ping HTTP/1.0\r\nHost: x\r\n\r\n")
        body = b""
        while True:
            c = t.recv(4096)
            if not c:
                break
            body += c
        pem = ssl.DER_cert_to_PEM_cert(der)
        serial = run("openssl", "x509", "-noout", "-serial", input_=pem).stdout.strip().split("=")[1].lstrip("0").upper()
        return serial, t.version(), body.split(b"\r\n\r\n", 1)[-1].decode(errors="replace").strip()


def refused(fn):
    """True when fn raises a TLS or connection error (the handshake was refused); the error's text, else None."""
    try:
        fn()
    except (ssl.SSLError, ConnectionError, OSError) as e:
        return str(e)[:160]
    return None


def secure_client(kube, host, port, ca_pem, password, secure=True):
    """clickhouse-client in the server pod, as otelcollector: (rc, stdout, stderr). Secure: --secure with only `ca_pem` as the CA."""
    if secure:
        kube.kn("exec", "-i", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                "cat > /tmp/tls-ca.crt && printf '%s' '<clickhouse><openSSL><client><caConfig>/tmp/tls-ca.crt</caConfig></client></openSSL></clickhouse>' > /tmp/tls-client.xml",
                input_=ca_pem)
    args = ["--config-file", "/tmp/tls-client.xml", "--secure"] if secure else []
    r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                'h=$1; p=$2; w=$3; shift 3; clickhouse-client "$@" --host "$h" --port "$p" --user otelcollector --password "$w" -q "SELECT currentUser()"',
                "sh", host, str(port), password, *args, check_=False)
    return r.returncode, r.stdout.strip(), r.stderr.strip()[-600:]


def port_open(kube, port):
    """Inside the server pod: does a TCP connect to 127.0.0.1:port succeed?"""
    r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "bash", "-c", f"exec 3<>/dev/tcp/127.0.0.1/{port}", check_=False)
    return r.returncode == 0


def roll_to(kube, uid_before, what):
    wait(f"{what}: a new ClickHouse pod, Ready", lambda: (lambda u: bool(u) and u[0] != uid_before and pod_ready(kube, CH_POD))(pod_uids(kube).get(CH_POD)), timeout=900, report=pods_of(kube, CH_POD))
    time.sleep(15)


def tls_phase(kube, new, values, tmp, ca, wrong_ca, names, leaf):
    """After the upgrade with tls.enabled (class clickhouse-tls): plain clients still work, a client with the right CA is accepted and one
    with a wrong or no CA is refused, a renewed certificate is served without a restart, `required` closes the plain ports, and the way back."""
    H = "krateo-clickstack-clickhouse-clickhouse-headless"
    pw = secret_password(kube, "otel-clickhouse-credentials")
    ca_pem = ca[0].read_text()
    upgrade = lambda *extra, **kw: kube.helm("upgrade", REL, str(new), "-n", NS, *values, *extra, "--timeout", "15m", **kw)
    on = ["--set", f"{TLS_SET}.enabled=true", "--set", f"{TLS_SET}.serverCertSecret.name={TLS_SECRET}"]

    spec_start = cr_specs(kube)["clickhouse"]
    step("TLS 1. enabled, required not set: plain clients keep working, both ports answer")
    check(bool(pw), "the otelcollector password is read from its Secret")
    uids = pod_uids(kube)[CH_POD]
    st = wait("ClickHouse ports", lambda: port_open(kube, 9440) and port_open(kube, 8443), timeout=300)
    check(port_open(kube, 9000) and port_open(kube, 8123), "9000 and 8123 are open (plain)")
    check(st and port_open(kube, 9440) and port_open(kube, 8443), "9440 and 8443 are open (TLS)")
    rc, out, err = secure_client(kube, H, 9000, ca_pem, pw, secure=False)
    check(rc == 0 and out == "otelcollector", f"a plain native client on 9000 as otelcollector (rc {rc}, {out or err})")
    pf_plain = PortForward(kube, f"pod/{CH_POD}", 8123)
    try:
        st_, body, _ = req(pf_plain.port, "GET", "/ping")
        check(st_ == 200, f"a plain HTTP client on 8123: /ping HTTP {st_}")
    finally:
        pf_plain.close()

    step("TLS 2. a client with the right CA is accepted")
    pf = PortForward(kube, f"pod/{CH_POD}", 8443)
    try:
        ca_file = ca[0]
        short, fqdn = H, f"{H}.{NS}.svc"
        pod_dns = f"{CH_POD}.{H}.{NS}.svc"
        for host in (short, f"{H}.{NS}", fqdn, f"{fqdn}.cluster.local", pod_dns, "localhost"):
            try:
                serial, ver, body = handshake(pf.port, host, ca_file)
                check(serial == serial_of(leaf[0]) and ver in ("TLSv1.2", "TLSv1.3") and body == "Ok.", f"HTTPS on 8443 as {host}: certificate {serial[:12]}, {ver}, /ping {body!r}")
            except (ssl.SSLError, OSError) as e:
                check(False, f"HTTPS on 8443 as {host}: refused ({str(e)[:140]})")
        rc, out, err = secure_client(kube, H, 9440, ca_pem, pw)
        check(rc == 0 and out == "otelcollector", f"clickhouse-client --secure on 9440 with the right CA, as otelcollector (rc {rc}, {out or err})")

        step("TLS 3. a client with a wrong CA, no CA or a wrong name is refused (each next to the positive control above)")
        e = refused(lambda: handshake(pf.port, H, wrong_ca[0]))
        check(e is not None and "verify" in e.lower(), f"HTTPS with a wrong CA is refused ({e})")
        e = refused(lambda: handshake(pf.port, H, None))
        check(e is not None and "verify" in e.lower(), f"HTTPS with the system roots only (no CA given) is refused ({e})")
        e = refused(lambda: handshake(pf.port, "other.example", ca_file))
        check(e is not None and ("hostname" in e.lower() or "verify" in e.lower()), f"HTTPS to a name the certificate does not carry is refused ({e})")
        rc, out, err = secure_client(kube, H, 9440, wrong_ca[0].read_text(), pw)
        check(rc != 0 and "verify" in err.lower(), f"clickhouse-client --secure with a wrong CA is refused (rc {rc}, {err[-160:]})")
        # NOT an assertion: does clickhouse-client check the NAME? (the certificate carries no IP: 127.0.0.1 is a name it does not carry)
        rc, out, err = secure_client(kube, "127.0.0.1", 9440, ca_pem, pw)
        print(f"     RESULT clickhouse-client --secure to 127.0.0.1 (the certificate carries no IP), right CA, the client's default verification: rc {rc} ({out or err[-140:]})")

        step("TLS 4. a renewed certificate is served without a restart")
        before = pod_uids(kube)[CH_POD]
        up0 = int(ch(kube, "SELECT uptime()").strip())
        leaf2 = tls_leaf(tmp, "server2", ca, names, 4242)
        tls_secret(kube, leaf2, ca)
        want = serial_of(leaf2[0])

        def served():
            try:
                return handshake(pf.port, H, ca_file)[0] == want
            except (ssl.SSLError, OSError):
                return False
        t0 = time.time()
        wait("the renewed certificate is presented on 8443", served, timeout=420, every=10)
        print(f"     the renewed certificate was presented {int(time.time() - t0)} s after the Secret changed")
        after = pod_uids(kube)[CH_POD]
        check(after == before, f"the ClickHouse pod did not restart (uid and restartCount {before[1]} -> {after[1]})")
        check(int(ch(kube, "SELECT uptime()").strip()) > up0, "the server's uptime kept counting (no restart)")
        old = refused(lambda: handshake(pf.port, H, wrong_ca[0]))
        check(old is not None, "a client that trusts another CA is still refused after the renewal")
        rc, out, err = secure_client(kube, H, 9440, ca_pem, pw)
        check(rc == 0 and out == "otelcollector", f"clickhouse-client --secure on 9440 with the CA after the renewal (rc {rc}, {out or err})")
    finally:
        pf.close()

    step("TLS 5. required: the plain ports close, TLS keeps working")
    uid = pod_uids(kube)[CH_POD][0]
    r = upgrade(*on, "--set", f"{TLS_SET}.required=true", check_=False)
    check(r.returncode == 0, "helm upgrade with required=true succeeds" + ("" if r.returncode == 0 else f": {r.stderr.strip()[-300:]}"))
    roll_to(kube, uid, "required=true")
    spec_now = cr_specs(kube)["clickhouse"]
    check((spec_now.get("settings") or {}).get("tls") == {**TLS_EXPECT, "required": True}, f"the CR holds tls.required true ({json.dumps((spec_now.get('settings') or {}).get('tls'))})")
    check(not port_open(kube, 9000) and not port_open(kube, 8123), "9000 and 8123 are closed")
    check(port_open(kube, 9440) and port_open(kube, 8443), "9440 and 8443 are open")
    rc, out, err = secure_client(kube, H, 9000, ca_pem, pw, secure=False)
    check(rc != 0, f"a plain native client on 9000 is refused (rc {rc}, {err[-120:]})")
    rc, out, err = secure_client(kube, H, 9440, ca_pem, pw)
    check(rc == 0 and out == "otelcollector", f"clickhouse-client --secure on 9440 with the right CA still works (rc {rc}, {out or err})")
    pf = PortForward(kube, f"pod/{CH_POD}", 8443)
    try:
        s2, v2, b2 = handshake(pf.port, H, ca[0])
        check(b2 == "Ok.", f"HTTPS on 8443 with the right CA: /ping {b2!r}")
    finally:
        pf.close()
    check(bool(pod_ready(kube, CH_POD)), "the pod is Ready with the plain ports closed (its probe moved to the secure port)")

    step("TLS 6. the way back: required off, then TLS off")
    uid = pod_uids(kube)[CH_POD][0]
    r = upgrade(*on, check_=False)
    check(r.returncode == 0, "helm upgrade without required succeeds")
    roll_to(kube, uid, "required off")
    check(port_open(kube, 9000) and port_open(kube, 8123) and port_open(kube, 9440) and port_open(kube, 8443), "all four ports are open again")
    rc, out, err = secure_client(kube, H, 9000, ca_pem, pw, secure=False)
    check(rc == 0 and out == "otelcollector", f"a plain native client on 9000 works again (rc {rc}, {out or err})")
    uid = pod_uids(kube)[CH_POD][0]
    r = upgrade(check_=False)
    check(r.returncode == 0, "helm upgrade with the TLS values removed succeeds")
    roll_to(kube, uid, "TLS off")
    spec_now = cr_specs(kube)["clickhouse"]
    check("tls" not in (spec_now.get("settings") or {}), "the CR has no settings.tls again")
    check(port_open(kube, 9000) and port_open(kube, 8123), "9000 and 8123 are open")
    check(not port_open(kube, 9440) and not port_open(kube, 8443), "9440 and 8443 are closed")
    import copy
    start_wo = copy.deepcopy(spec_start)
    del start_wo["settings"]["tls"]
    d = spec_diff(start_wo, spec_now)
    check(not d, f"the ClickHouseCluster spec is the one from before TLS was turned on ({d[:3] or 'no difference'})")

    step("TLS 7. the certificate first: the Secret NAME written with tls.enabled unset, then enabled (does the first change roll the pods?)")
    name_only = ["--set", f"{TLS_SET}.serverCertSecret.name={TLS_SECRET}"]
    uid0 = pod_uids(kube)[CH_POD]
    r = upgrade(*name_only, check_=False)
    check(r.returncode == 0, "helm upgrade with only serverCertSecret.name succeeds")
    time.sleep(120)
    uid1 = pod_uids(kube)[CH_POD]
    rolled = uid1[0] != uid0[0]
    print(f"     RESULT name only, enabled unset: the ClickHouse pod {'WAS REPLACED' if rolled else 'was not replaced'} (uid {uid0[0][:8]} -> {uid1[0][:8]}, restarts {uid0[1]} -> {uid1[1]})")
    print(f"     RESULT the CR holds settings.tls = {json.dumps((cr_specs(kube)['clickhouse'].get('settings') or {}).get('tls'))}; ports 9440/8443 open: {port_open(kube, 9440)}/{port_open(kube, 8443)}")
    check(not port_open(kube, 9440) and not port_open(kube, 8443), "with the name only, the secure ports stay closed (the operator's default: no TLS)")
    check(bool(pod_ready(kube, CH_POD)), "the pod is Ready")
    if rolled:
        roll_to(kube, uid0[0], "name only")
    uid = pod_uids(kube)[CH_POD][0]
    r = upgrade(*on, check_=False)
    check(r.returncode == 0, "helm upgrade with enabled true succeeds")
    roll_to(kube, uid, "enabled after the name")
    check(port_open(kube, 9440) and port_open(kube, 8443), "enabled after the name: 9440 and 8443 open")

    step("TLS 8. enabled with a Secret that does not exist (what happens to the running pod?)")
    uid = pod_uids(kube)[CH_POD]
    r = upgrade("--set", f"{TLS_SET}.enabled=true", "--set", f"{TLS_SET}.serverCertSecret.name=ch-missing-tls", check_=False)
    check(r.returncode != 0 and "does not exist in namespace" in (r.stderr or r.stdout or ""), "helm upgrade with a Secret name that does not exist is refused by the chart (the lookup finds no Secret)")
    # The measurement itself stays: what the server does when the name is wrong anyway (the chart told it is there), as it was measured before the guard.
    r = upgrade("--set", f"{TLS_SET}.enabled=true", "--set", f"{TLS_SET}.serverCertSecret.name=ch-missing-tls", "--set", "clickhouseTls.serverSecretsExist=true", check_=False)
    check(r.returncode == 0, "helm upgrade with a Secret name that does not exist succeeds once clickhouseTls.serverSecretsExist is set")
    for t in (60, 120, 240):
        time.sleep(t if t == 60 else t // 2)
        pods = kube.json("get", "pods")["items"]
        ch_p = [p for p in pods if p["metadata"]["name"].startswith(CH_POD[:-2])]
        print(f"     RESULT t+{t}s: " + "; ".join(f"{p['metadata']['name']} uid {p['metadata']['uid'][:8]} phase {p['status'].get('phase')} ready {pod_ready(kube, p['metadata']['name']) and 'True' or 'False'} "
              f"({[ (c.get('state') or {}).get('waiting', {}).get('reason') for c in p['status'].get('containerStatuses', [])] or [w.get('reason') for w in p['status'].get('conditions', []) if w.get('status') == 'False'][:1]})" for p in ch_p))
    print("     RESULT the running pod's secure ports: 9440 open: %s, 8443 open: %s, 9000 open: %s" % (port_open(kube, 9440), port_open(kube, 8443), port_open(kube, 9000)))
    ev = kube.kn("get", "events", "--sort-by=.lastTimestamp", check_=False).stdout.strip().splitlines()[-12:]
    print("     RESULT last events:\n       " + "\n       ".join(e[:200] for e in ev))
    r = upgrade(*on, check_=False)
    check(r.returncode == 0, "helm upgrade back to the right Secret succeeds")
    wait("ClickHouse Ready with the right Secret again", lambda: pod_ready(kube, CH_POD) and port_open(kube, 9440), timeout=900, report=pods_of(kube, CH_POD))
    check(True, "the server is back with the right Secret")
    r = upgrade(check_=False)
    check(r.returncode == 0, "helm upgrade with the TLS values removed succeeds")
    uid = pod_uids(kube)[CH_POD][0]
    wait("ClickHouse Ready, plain", lambda: pod_ready(kube, CH_POD) and port_open(kube, 9000) and not port_open(kube, 9440), timeout=900, report=pods_of(kube, CH_POD))


def wait_stack(kube):
    wait("ClickHouse Ready", lambda: pod_ready(kube, CH_POD), report=pods_of(kube, CH_POD))
    wait("Keeper Ready", lambda: pod_ready(kube, KEEPER_POD), report=pods_of(kube, KEEPER_POD))
    wait("MongoDB Ready", lambda: pod_ready(kube, "krateo-clickstack-mongodb-0"), report=pods_of(kube, "krateo-clickstack-mongodb-0"))
    wait("HyperDX rolled out", lambda: kube.kn("rollout", "status", "deploy/krateo-clickstack", "--timeout=10s",
                                               check_=False).returncode == 0, timeout=900,
         report=lambda: pods_of(kube, *[p["metadata"]["name"] for p in hyperdx_pod(kube)])())


def page_view(kube):
    """The audit page's view as it is: (reads the prepared table of 0.1.146, reads any prepared table, its columns)."""
    q = ch(kube, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page'")
    cols = ch(kube, "SELECT arrayStringConcat(groupArray(name), ',') FROM (SELECT name FROM system.columns WHERE database = 'default' AND table = 'krateo_audit_page' ORDER BY position)")
    return "krateo_audit_page_data_3" in q, "krateo_audit_page_data" in q, cols.strip()


def schema_runs_until(kube, label, done):
    """Runs the schema CronJob's Job by hand, again and again, until done(); the switch of the page's view waits for three clean checks."""
    for i in range(12):
        name = f"schema-by-hand-{secrets.token_hex(4)}"
        kube.kn("create", "job", name, "--from=cronjob/krateo-observability-clickhouse-schema")
        end = wait(f"{label}: the Job {name} to end", lambda: (lambda s: "ok" if s.get("succeeded") == 1 else "failed" if any(
            c["type"] == "Failed" and c["status"] == "True" for c in s.get("conditions", [])) else None)(kube.json("get", "job", name).get("status") or {}), timeout=900)
        if end == "failed":
            print("\n".join("       | " + _MASK.sub(lambda m: m.group(1) + "***", x)[:300] for x in kube.kn("logs", f"job/{name}", "--tail=30", check_=False).stdout.splitlines()))
            return check(False, f"{label}: the schema CronJob's run ends green")
        if done():
            return True
        time.sleep(30)
    return False


def and_back(kube, old, new, values, no_roll):
    """After every other check: the old chart over the new one, and the new one again, each with `helm upgrade`. The page's view is each time the one of the
    chart that is there, it answers, and the collected rows stay as they are."""
    data = lambda: ch_snapshot(kube)["data"]
    rows = lambda: ch(kube, "SELECT (SELECT count() FROM default.krateo_audit_page), (SELECT count() FROM default.krateo_audit)").split()
    before, seen = data(), {}
    # whether a chart makes the table of 0.1.146 or an older one
    second = lambda chart: "krateo_audit_page_data_3" in (pathlib.Path(chart) / "files" / "clickhouse-schema.yaml").read_text()
    schema_runs_until(kube, "before the way back", lambda: page_view(kube)[0])
    seen["new"] = page_view(kube)
    check(seen["new"][0] and "c_gap_" not in seen["new"][2], f"before the way back: the page's view names the table's columns ({seen['new']})")
    for side, chart in (("old", old), ("new", new)):
        label = f"helm upgrade to the {side} chart ({chart})"
        step(label)
        uid = pod_uids(kube).get(CH_POD)
        spec = cr_specs(kube)["clickhouse"]
        r = kube.helm("upgrade", REL, str(chart), "-n", NS, *values, "--timeout", "15m", check_=False)
        check(r.returncode == 0, f"{label} succeeds" + ("" if r.returncode == 0 else f": {r.stderr.strip()[-400:]}"))
        time.sleep(10)
        wait_stack(kube)
        envs = lambda s: json.dumps(((s.get("containerTemplate") or {}).get("env")), sort_keys=True)
        if envs(spec) != envs(cr_specs(kube)["clickhouse"]):   # other password variables: the pod is replaced once
            roll_to(kube, uid[0], label)
            wait_stack(kube)
        wait(f"{label}: the chart's own schema Job complete", lambda: any((j.get("status") or {}).get("succeeded") == 1 for j in kube.json(
            "get", "job", "-l", "app.kubernetes.io/component=clickhouse-schema")["items"] if not j["metadata"].get("ownerReferences")), timeout=900, every=10)
        computed = "c_gap_count" in (pathlib.Path(chart) / "files" / "clickhouse-schema.yaml").read_text().split("- name: view-krateo_audit_page-table", 1)[-1]
        ok = schema_runs_until(kube, label, lambda: (lambda v: v[1] and v[0] == second(chart) and ("c_gap_count" in v[2]) == computed)(page_view(kube)))
        seen[side] = page_view(kube)
        check(ok, f"{label}: the page's view is the one of this chart, over the table ({seen[side]})")
        a, b = rows()
        check(a == b != "0", f"{label}: the view gives every record ({a} of {b})")
        check(data() == before, f"{label}: otel_logs, otel_traces and krateo_audit are as they were")
        if no_roll:
            time.sleep(60)
            check(pod_uids(kube).get(CH_POD) == uid and pod_ready(kube, CH_POD), f"{label}: ClickHouse is not restarted ({uid} -> {pod_uids(kube).get(CH_POD)})")


def main():
    if "--self-test" in sys.argv:
        return self_test()
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    ap.add_argument("--from", dest="old", required=True)
    ap.add_argument("--to", dest="new")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--old-tag", default="2.35.0", help="the HyperDX app tag the old chart runs")
    ap.add_argument("--expect-no-restart", action="store_true",
                    help="assert ClickHouse, Keeper and MongoDB are not restarted and their CR specs are unchanged")
    ap.add_argument("--expect-change", action="append", default=[], choices=sorted(CHANGES), metavar="NAME",
                    help="an intended change of the old release's CR specs, from the allow-list CHANGES "
                         f"({', '.join(sorted(CHANGES))}); repeatable. The CR it touches must restart once and its spec must be "
                         "the old one plus exactly the named changes; every other CR must not restart or change. "
                         "(--self-test: run the spec-comparison controls, no kind)")
    ap.add_argument("--expect-no-roll", action="store_true",
                    help="with --expect-change: the named changes must NOT restart the CR they touch (users.d is reloaded live): the pod is not "
                         "replaced, no container restarts, 0 disruptions are observed, and the spec still equals the old one plus exactly the named changes")
    ap.add_argument("--tls", action="store_true",
                    help="turn ClickHouse's TLS option on in the upgrade (settings.tls.enabled with a Secret this run makes) and run the TLS phase after the "
                         "other checks: plain clients keep working, the right CA is accepted, a wrong or missing one refused, a renewed certificate served "
                         "without a restart, `required` closes the plain ports, and the way back. Needs --expect-change clickhouse-tls, and the reverse.")
    ap.add_argument("--and-back", action="store_true",
                    help="after the other checks: helm upgrade to the old chart and to the new one again; the audit page's view follows each time and no row changes. "
                         "For an old chart with that view (0.1.129 and later)")
    a = ap.parse_args()
    if a.expect_no_roll and not a.expect_change:
        ap.error("--expect-no-roll needs --expect-change")
    if a.tls != ("clickhouse-tls" in a.expect_change):
        ap.error("--tls and --expect-change clickhouse-tls go together")
    if a.expect_no_restart and a.expect_change:
        ap.error("--expect-no-restart and --expect-change exclude each other")
    if len(set(a.expect_change)) != len(a.expect_change):
        ap.error("--expect-change names a change twice")
    root = pathlib.Path(a.root)
    old, new = pathlib.Path(a.old), pathlib.Path(a.new or root / "charts" / "krateo-observability")
    global SANDBOX_QUERY
    if "sandbox-verdict" in a.expect_change:
        SANDBOX_QUERY = (new / "files" / "sandbox-verdict.sql").read_text()  # the live rule's query must be this file, byte for byte
    tmp = pathlib.Path(tempfile.mkdtemp())
    kubeconfig = tmp / "kubeconfig"
    values = ["--set", "defaultAlerts.enabled=false"]

    step("kind cluster, operators")
    run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", str(kubeconfig), "--wait", "180s")
    kube = Kube(kubeconfig)
    hx = None
    try:
        for img in (f"docker.hyperdx.io/hyperdx/hyperdx:{a.old_tag}", f"docker.hyperdx.io/hyperdx/hyperdx:{NEW_TAG}"):
            if run("docker", "image", "inspect", img, check_=False).returncode == 0:
                load_into_node(img)
        kube.k("create", "namespace", NS)
        for op in ("clickhouse-operator", "mongodb-operator"):
            require_vendored(str(root / "charts" / op))
            kube.helm("upgrade", "--install", op, str(root / "charts" / op), "-n", NS, "--wait", "--timeout", "10m")
        for c in (old, new):
            require_vendored(str(c))
        # Images the pods use that are not the operators', loaded into the node the same way, so no pod depends on an anonymous pull from
        # inside the cluster (those have been flaky): the stand-in OTLP receiver's, and the dashboard watcher sidecar's, read from the new chart.
        for img in preload_images(new):
            preload(img)
        start_receiver(kube)

        step(f"install the old chart ({old})")
        kube.helm("upgrade", "--install", REL, str(old), "-n", NS, *values, "--timeout", "15m")
        wait_stack(kube)
        old_hx = hyperdx_pod(kube)
        check(len(old_hx) == 1 and old_hx[0]["spec"]["containers"][0]["image"].endswith(":" + a.old_tag),
              f"old chart: one HyperDX pod on {a.old_tag}")
        cache_before = wait("mongod reports its WiredTiger cache (old chart)", lambda: mongod_cache_bytes(kube), timeout=300, every=10)
        cp = cache_problems(cache_before)
        check(not cp, f"old chart: mongod's WiredTiger cache is {cache_before} bytes, the 256 MiB default ({'; '.join(cp) or 'ok'})")
        sa_before = old_hx[0]["spec"].get("serviceAccountName")
        can_before = can_i(kube, sa_before)
        print(f"     before: HyperDX runs as ServiceAccount {sa_before}; can-i {can_before}")

        step("seed ClickHouse")
        wait("ClickHouse answers", lambda: ch(kube, "SELECT 1").strip() == "1", timeout=300)
        ch(kube, OTEL_LOGS_DDL)
        for f in ("otel_traces.sql", "krateo_audit.sql"):
            ddl = (root / "tests" / "fixtures" / f).read_text().replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS default.", 1)
            ch(kube, ddl)
        ch(kube, "INSERT INTO default.otel_logs (Timestamp, ServiceName, SeverityText, Body, ResourceAttributes, LogAttributes) "
                 "SELECT now64(9) - toIntervalSecond(number), 'e2e-' || toString(number % 7), 'INFO', 'line ' || toString(number), "
                 "map('telemetry.source', ''), map('n', toString(number)) FROM numbers(5000)")
        ch(kube, "INSERT INTO default.otel_traces (Timestamp, TraceId, SpanId, SpanName, ServiceName, Duration, StatusCode) "
                 "SELECT now64(9) - toIntervalSecond(number), hex(number), hex(number * 7), 'GET /x', 'e2e', number * 1000, 'Ok' "
                 "FROM numbers(3000)")
        ch(kube, "INSERT INTO default.krateo_audit (Timestamp, ServiceName, Body) "
                 "SELECT now64(9) - toIntervalSecond(number), 'audit', 'event ' || toString(number) FROM numbers(1000)")
        before = ch_snapshot(kube)
        pw_before = {u: user_secret(kube, u) for u in before["users"]}
        otel_pw_before = secret_password(kube, "otel-clickhouse-credentials")
        if "usage-collector" in a.expect_change:  # an old chart before 0.1.47: no cmp database, no usage_collector user
            check(before["cmp"] == "" and "usage_collector" not in before["users"],
                  f"before: no database cmp and no user usage_collector, as before 0.1.47 ({before['cmp'] or 'no cmp'})")
        else:
            check(before["cmp"] == "cmp\tAtomic", f"before: database cmp exists ({before['cmp'] or 'missing'})")
        have = [u for u in USERS if not ("usage-collector" in a.expect_change and u == "usage_collector")
                and not (u == "portal_rollup" and "portal_rollup" not in before["users"] and not a.expect_no_restart)
                and not (u in LLM_USAGE_USERS + SHOWBACK_USERS + ["chart_ddl"] and u not in before["users"] and not a.expect_no_restart)
                and not (u in ("gateway-writer", "sandbox-reader", "audit_exporter") and u not in before["users"] and not a.expect_no_restart)]
        # portal_rollup (0.1.78), llm_usage_* (0.1.83), showback_app (0.1.84), gateway-writer and sandbox-reader (0.1.85), chart_ddl (0.1.99), audit_exporter (0.1.108) are absent from every older release; the report-only run (no flags) has no allow-list to name it in
        check(all(before["grants"][u] for u in have), f"before: SHOW GRANTS answers for all {len(have)} users")
        uids_before = pod_uids(kube)
        specs_before = cr_specs(kube)
        hx_template_before = kube.json("get", "deploy", "krateo-clickstack")["spec"]["template"]

        step("seed HyperDX (MongoDB)")
        email, password = "e2e-admin@example.com", "Aa1!" + secrets.token_urlsafe(18)
        hx = HyperDX(kube, email, password)
        wait("HyperDX answers /api/installation", lambda: req(hx.app.port, "GET", "/api/installation")[0] == 200, timeout=300)
        st, ok = hx.register_or_login(register=True)
        check(ok, f"register the first admin and team (HTTP {st}, session cookie {'set' if ok else 'missing'})")
        team, me = hx.keys()
        key = (me or {}).get("accessKey", "")
        team_id = (team or {}).get("_id") or (team or {}).get("id")
        check(bool(key) and bool(team_id), f"team {team_id} and the admin's access key (sha {sha(key)})")
        st, srcs = hx.v2("GET", "/sources", key=key)
        logs = next((s for s in srcs if s.get("kind") == "log"), None) if st == 200 else None
        check(logs is not None, f"GET /api/v2/sources: {len(srcs) if st == 200 else st} sources, one of kind log")
        st, wh = hx.v2("POST", "/webhooks", {"name": "e2e-alert-provider", "service": "generic",
                                             "url": "http://alert-provider.krateo-system.svc:8080/hook",
                                             "description": "e2e", "body": '{"text": "{{title}}"}'}, key=key)
        check(st == 200 and wh.get("id"), f"POST /api/v2/webhooks (HTTP {st})")
        st, d1 = hx.v2("POST", "/dashboards", {"name": "e2e-alert-tile", "tags": [],
                                               "tiles": [tile("e2e-alert-tile", logs["id"], "ServiceName = 'e2e-1'")]}, key=key)
        check(st == 200 and d1.get("id"), f"POST /api/v2/dashboards, alert-provider's tile shape (HTTP {st})")
        st, d2 = hx.v2("POST", "/dashboards", {"name": "e2e-user-dashboard", "tags": ["mine"],
                                               "tiles": [tile("errors", logs["id"], "SeverityText = 'ERROR'")]}, key=key)
        check(st == 200 and d2.get("id"), f"POST /api/v2/dashboards, a user's dashboard (HTTP {st})")
        tile_id = d1["tiles"][0]["id"]
        st, al = hx.v2("POST", "/alerts", alert_body("e2e-alert", d1["id"], tile_id, wh["id"]), key=key)
        check(st == 200 and al.get("id"), f"POST /api/v2/alerts, alert-provider's body (HTTP {st})")
        mongo_before = {"sources": srcs, "dashboards": hx.v2("GET", "/dashboards", key=key)[1],
                        "alerts": hx.v2("GET", "/alerts", key=key)[1], "webhooks": hx.v2("GET", "/webhooks", key=key)[1]}
        hx.close()
        hx = None

        tls_state = None
        up_values = list(values)
        if a.tls:
            step("TLS material: a CA, a server certificate with the names the chart's Certificate carries, a wrong CA")
            names = tls_names(new)
            ca, wrong_ca = tls_ca(tmp, "test-ca"), tls_ca(tmp, "wrong-ca")
            leaf = tls_leaf(tmp, "server1", ca, names, 4141)
            tls_secret(kube, leaf, ca)
            print(f"     {len(names)} names: {', '.join(names)}")
            up_values += ["--set", f"{TLS_SET}.enabled=true", "--set", f"{TLS_SET}.serverCertSecret.name={TLS_SECRET}"]
            tls_state = (ca, wrong_ca, names, leaf)

        step(f"upgrade to the new chart ({new})")
        tracker = Tracker(kube)
        tracker.start()
        r = kube.helm("upgrade", REL, str(new), "-n", NS, *up_values, "--timeout", "15m", check_=False)
        check(r.returncode == 0, "helm upgrade succeeds" + ("" if r.returncode == 0 else f": {r.stderr.strip()[-400:]}"))
        t_applied = time.time()
        reload_seen = []
        if a.expect_no_roll:
            # How long does ClickHouse take to load the new users.d after the CR changed? Read by SHOW GRANTS FOR otelcollector (the wildcard
            # on default is gone), every 3 s, from the moment helm returned until it shows or 10 minutes pass.
            def _poll_reload():
                while time.time() - t_applied < 600 and not reload_seen:
                    try:
                        shown = ch(kube, "SHOW GRANTS FOR otelcollector")
                        if "default.otel_logs" in shown and "default.*" not in shown:
                            reload_seen.append(time.time() - t_applied)
                            return
                    except Exception:
                        pass
                    time.sleep(3)
            threading.Thread(target=_poll_reload, daemon=True).start()
        time.sleep(10)
        wait_stack(kube)
        # A CR with an intended change rolls its pod: wait for the roll to have happened and the pod to be Ready
        # again, so the checks below do not read the old pod while the operator has not started yet.
        for n, (uid, rs) in sorted(uids_before.items()):
            cr_key = "clickhouse" if n.startswith("krateo-clickstack-clickhouse") else "mongodb" if n.startswith("krateo-clickstack-mongodb") else "keeper"
            if any(CHANGES[c][0] == cr_key for c in a.expect_change) and not a.expect_no_roll:
                wait(f"{n} restarted by the upgrade and Ready again",
                     lambda n=n, uid=uid, rs=rs: (lambda now: bool(now) and (now[0] != uid or now[1] != rs) and pod_ready(kube, n))(pod_uids(kube).get(n)),
                     timeout=900)
        # Ready again is not the end: an in-place restart can come before a replacement (or after). Keep polling until
        # every named workload has had its expected disruptions, all are Ready and nothing has moved for a quiet period.
        want_disruptions = {"clickhouse": 0, "keeper": 0, "mongodb": 0}
        for w in want_disruptions:
            want_disruptions[w] = 1 if any(CHANGES[c][0] == w for c in a.expect_change) and not a.expect_no_roll else 0
        # --expect-no-roll: a roll that the operator starts late must not be missed, so the quiet period is longer.
        quiet = 240 if a.expect_no_roll else 60
        wait(f"every watched pod Ready with its expected disruptions and no movement for {quiet} s",
             lambda: tracker.all_ready() and time.time() - tracker.last_change >= quiet
             and all(tracker.disruptions(w) >= e for w, e in want_disruptions.items()), timeout=900, every=5)
        tracker.stop()
        # 0.1.99: the schema (databases, collector tables with the dedup window, billing tables and views) is applied by a Job, not at server
        # start. It runs against the rolled ClickHouse; wait for it before reading any of it.
        wait("the schema Job complete", lambda: any((j.get("status") or {}).get("succeeded") == 1 for j in kube.json(
            "get", "job", "-l", "app.kubernetes.io/component=clickhouse-schema")["items"]), timeout=900, every=10)
        if a.expect_no_roll:
            print(f"     ClickHouse disrupted: {tracker.disruptions('clickhouse')} time(s) (UID changes plus restartCount increments); sequence: {tracker.report('clickhouse')}")
            print("     users.d reload: otelcollector's new rights showed " + (f"{reload_seen[0]:.0f} s after helm upgrade returned" if reload_seen else "NOT within 10 minutes (or the poll never succeeded)"))
            for j in kube.json("get", "job", "-l", "app.kubernetes.io/component=clickhouse-schema")["items"]:
                st = j.get("status") or {}
                print(f"     schema Job {j['metadata']['name']}: succeeded {st.get('succeeded', 0)}, failed pods {st.get('failed', 0)}, started {st.get('startTime')}, completed {st.get('completionTime')}")
        schema_job_logs(kube)
        cjs = [c["metadata"]["name"] for c in kube.json("get", "cronjob", "-l", "app.kubernetes.io/component=clickhouse-schema")["items"]]
        check(cjs == ["krateo-observability-clickhouse-schema"], f"the self-healing schema CronJob exists ({cjs})")
        for w in ("hyperdx", "clickhouse", "keeper", "mongodb"):
            print(f"     {w}: {tracker.disruptions(w)} disruption(s); {tracker.report(w)}")
        pods = wait("one HyperDX pod", lambda: (lambda p: p if len(p) == 1 else None)(hyperdx_pod(kube)), timeout=300)
        p = pods[0]
        name = p["metadata"]["name"]
        wait("HyperDX Ready", lambda: pod_ready(kube, name), timeout=600, report=pods_of(kube, name))
        cache_after = wait("mongod reports its WiredTiger cache (new chart)", lambda: mongod_cache_bytes(kube), timeout=300, every=10)
        cp = cache_problems(cache_after)
        check(not cp, f"new chart: mongod's WiredTiger cache is {cache_after} bytes, the 256 MiB default ({'; '.join(cp) or 'ok'})")
        p = kube.json("get", "pod", name)
        cs = {c["name"]: c for c in p["spec"]["containers"]}

        step("1. HyperDX up")
        hx_template_after = kube.json("get", "deploy", "krateo-clickstack")["spec"]["template"]
        should_roll, why = hyperdx_should_roll(hx_template_before, hx_template_after)
        rolled = p["metadata"]["uid"] != old_hx[0]["metadata"]["uid"]
        print(f"     HyperDX pod expected to {'roll' if should_roll else 'stay'}: {why}")
        check(rolled == should_roll, f"the HyperDX pod {'rolled' if rolled else 'did not roll'}, "
              f"as expected ({why})")
        check(list(cs) == ["app", "dashboard-watcher"], f"containers: {list(cs)}")
        check(cs["app"]["image"].endswith(":" + NEW_TAG), f"app image {cs['app']['image']}")
        check(all(c["ready"] for c in p["status"]["containerStatuses"]), "every container Ready")
        check(cs["app"]["readinessProbe"]["httpGet"]["path"] == "/ready", "readiness reads /ready")
        check(p["spec"].get("serviceAccountName") == SA,
              f"the pod runs as ServiceAccount {SA}, not {sa_before} as before ({p['spec'].get('serviceAccountName')})")
        env = {e["name"]: e for e in cs["app"].get("env", [])}
        check(env.get("DASHBOARD_PROVISIONER_ALL_TEAMS", {}).get("value") == "true"
              and env.get("DASHBOARD_PROVISIONER_DIR", {}).get("value") == "/dashboards", "DASHBOARD_PROVISIONER_DIR and ALL_TEAMS are set")

        step("2. the dashboard provisioner is confined to krateo-dashboards")
        sas = [x["metadata"]["name"] for x in kube.json("get", "serviceaccounts")["items"]]
        check(SA in sas, f"ServiceAccount {SA} exists")
        ns_obj = json.loads(kube.k("get", "namespace", "krateo-dashboards", "-o", "json").stdout)
        check(ns_obj["metadata"].get("annotations", {}).get("helm.sh/resource-policy") == "keep",
              "Namespace krateo-dashboards exists with helm.sh/resource-policy: keep")
        rbac = sorted(f"{x['kind']}/{x['metadata'].get('namespace', '-')}" for x in
                      json.loads(kube.k("get", "roles,rolebindings,clusterroles,clusterrolebindings", "-A", "-o", "json").stdout)["items"]
                      if "dashboard-provisioner" in x["metadata"]["name"])
        check(rbac == ["Role/krateo-dashboards", "RoleBinding/krateo-dashboards"],
              f"a Role and RoleBinding in krateo-dashboards and no other, no ClusterRole(Binding) ({rbac or 'none'})")
        can_after = can_i(kube, SA)
        print(f"     after: can-i {can_after}")
        check(can_after["list configmaps -n krateo-dashboards"] == "yes" and can_after["watch configmaps -n krateo-dashboards"] == "yes",
              "the ServiceAccount can list and watch configmaps in krateo-dashboards")
        check(can_after["list configmaps -n krateo-system"] == "no" and can_after["watch configmaps -n krateo-system"] == "no"
              and can_after["list configmaps -n default"] == "no" and can_after["get secrets -n krateo-system"] == "no"
              and can_after["get secrets -n krateo-dashboards"] == "no",
              "and can't list or watch configmaps in krateo-system or default, or get secrets anywhere")
        kube.kn("apply", "-f", "-", input_=json.dumps({
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "e2e-dashboard", "namespace": NS, "labels": {"hyperdx.io/dashboard": "true"}},
            "data": {"e2e-provisioned.json": json.dumps({"name": "e2e-provisioned", "tiles": [], "tags": ["e2e"]})}}))
        # The real condition is the dashboard in HyperDX, not a log line in THIS pod: the old release
        # (0.1.67 on) ran the same provisioner, and the team is registered seconds before the upgrade, so
        # the old pod, still serving while the new one starts (about two minutes), can create the dashboard
        # in a tick of its own, and the new pod then has nothing to "Create". (Run 46986599979 waited
        # 420 s for a "Created" line that this pod was never going to log.) So: wait for the dashboard to
        # exist (bound: watcher sync + one minute tick + slack, with the pod already Ready); delete it; and
        # require THIS pod to create it again, within one tick + the same slack. That proves this pod's
        # watcher and provisioner whoever created it first.
        def dump(why):
            print(f"     {why}: diagnostics")
            for c in ("app", "dashboard-watcher"):
                r = kube.kn("logs", name, "-c", c, check_=False)
                lines = (r.stdout or r.stderr).splitlines()
                print(f"     {c} log, {len(lines)} lines, last 60:")
                for l in lines[-60:]:
                    print(f"       | {l[:300]}")
            print(f"     pod {name} started {p['status'].get('startTime')}, now {time.strftime('%H:%M:%S', time.gmtime())}Z")

        hxp = HyperDX(kube, email, password)
        try:
            hxp.register_or_login(register=False)

            def slo_dashboards():
                st, ds = hxp.v2("GET", "/dashboards", key=key)
                return [d for d in ds if d["name"] == "CMP performance SLOs"] if st == 200 else False

            try:
                wait("the dashboard CMP performance SLOs to exist in HyperDX", slo_dashboards, timeout=240, every=10)
            except SystemExit:
                dump("the dashboard never appeared")
                raise
            def created_lines():
                # pino logs {"name":"CMP performance SLOs","msg":"Created provisioned dashboard"}
                return sum(1 for l in kube.kn("logs", name, "-c", "app").stdout.splitlines()
                           if "Created provisioned dashboard" in l and "CMP performance SLOs" in l)

            created_before = created_lines()
            print(f"     the dashboard exists; this pod has logged Created {created_before} time(s) so far")
            for d in slo_dashboards():
                st, _ = hxp.v2("DELETE", f"/dashboards/{d['id']}", key=key)
                check(st in (200, 204), f"deleted the provisioned dashboard {d['id']} (HTTP {st})")
            try:
                wait("this pod's provisioner to create the deleted dashboard again",
                     lambda: created_lines() > created_before and slo_dashboards(),
                     timeout=150, every=5)
            except SystemExit:
                dump("the provisioner did not re-create the dashboard")
                raise
        finally:
            hxp.close()
        time.sleep(90)
        log = kube.kn("logs", name, "-c", "app").stdout
        check(created_lines() >= 1, "the provisioner logged Created provisioned dashboard for CMP performance SLOs")
        check("Skipping invalid dashboard file" not in log, "and skipped no dashboard file as invalid")
        ps = kube.kn("exec", name, "-c", "app", "--", "sh", "-c", "ps -eo args 2>/dev/null || ps").stdout
        check("provision-dashboards" in ps, "the provision-dashboards process runs")
        # A fresh read: `p` was fetched minutes ago, before the sleeps above, so its restartCount
        # could not show a restart that happened since.
        fresh = kube.json("get", "pod", name)
        wst = next(c for c in fresh["status"]["containerStatuses"] if c["name"] == "dashboard-watcher")
        wlog = kube.kn("logs", name, "-c", "dashboard-watcher").stdout
        term = (wst.get("lastState") or {}).get("terminated") or {}
        print(f"     watcher: restartCount {wst['restartCount']}, lastState.terminated "
              f"{ {k: term.get(k) for k in ('reason', 'exitCode', 'startedAt', 'finishedAt')} or 'none' }, "
              f"started {(wst.get('state') or {}).get('running', {}).get('startedAt')}")
        hits_403 = forbidden_lines(wlog)
        print(f"     watcher log: {len(wlog.splitlines())} lines, {len(hits_403)} reporting a 403; last 50:")
        for l in wlog.splitlines()[-50:]:
            print(f"       | {l[:300]}")
        for l in hits_403:
            print(f"     403 line: {l[:300]}")
        # Controls: the matcher must catch a real refusal and must not read a timestamp as one.
        check(len(forbidden_lines('{"time": "2026-12-01T08:37:35.440374+00:00", "level": "INFO", "msg": "Loading"}')) == 0
              and len(forbidden_lines('{"time": "2026-12-01T08:37:35.1+00:00", "level": "ERROR", "msg": "ApiException: (403) Reason: Forbidden"}')) == 1
              and len(forbidden_lines("Reason: Forbidden")) == 1, "control: the 403 matcher reads messages, not timestamps")
        check(not hits_403 and wst["restartCount"] == 0, "the watcher saw no 403 and has not restarted")

        step("3. HyperDX's MongoDB credential")
        check(env.get("MONGO_URI", {}).get("valueFrom") == {"secretKeyRef": {"name": "mongodb-hyperdx-credentials", "key": "uri"}},
              "app container: MONGO_URI from secretKeyRef mongodb-hyperdx-credentials/uri")
        refs = sorted({e["valueFrom"]["secretKeyRef"]["name"] for c in p["spec"]["containers"] + p["spec"]["initContainers"]
                       for e in c.get("env", []) if "secretKeyRef" in e.get("valueFrom", {})})
        # 0.1.112 adds hyperdx-clickhouse-connections (DEFAULT_CONNECTIONS and the init container that rewrites the stored connection).
        check(refs == ["hyperdx-clickhouse-connections", "mongodb-hyperdx-credentials"],
              f"the pod's only secretKeyRefs are mongodb-hyperdx-credentials and hyperdx-clickhouse-connections ({refs})")
        check(env.get("DEFAULT_CONNECTIONS", {}).get("valueFrom") == {"secretKeyRef": {"name": "hyperdx-clickhouse-connections", "key": "connections.json"}}
              and not any("password" in (e.get("value") or "").lower() for e in p["spec"]["containers"][0].get("env", [])),
              "app container: DEFAULT_CONNECTIONS from secretKeyRef hyperdx-clickhouse-connections/connections.json, and no literal password in the pod's env")
        cm = cm_after = kube.json("get", "configmap", "clickstack-config")["data"]
        check(not cm.get("MONGO_URI"), "clickstack-config still has no MONGO_URI value (absent, or empty from 0.1.54)")

        step("4. MongoDB data")
        hx = HyperDX(kube, email, password)
        st, ok = hx.register_or_login(register=False)
        check(ok, f"the seeded admin logs in on {NEW_TAG} (HTTP {st})")
        team2, me2 = hx.keys()
        check(((team2 or {}).get("_id") or (team2 or {}).get("id")) == team_id, "the same team")
        check(sha((me2 or {}).get("accessKey", "")) == sha(key), "the same access key (hash)")
        st, dash = hx.v2("GET", "/dashboards", key=key)
        by = {d["id"]: d for d in dash} if st == 200 else {}
        check(d1["id"] in by and by[d1["id"]]["tiles"][0]["id"] == tile_id, "alert-provider's dashboard, same id and tile id")
        check(d2["id"] in by and by[d2["id"]]["name"] == "e2e-user-dashboard", "the user's dashboard, same id")
        check(not [d for d in dash if d["name"] == "e2e-provisioned"],
              "the labelled ConfigMap in krateo-system was NOT provisioned (control: the provisioner reads krateo-dashboards only)")
        slo = [d for d in dash if d["name"] == "CMP performance SLOs"]
        check(len(slo) == 1 and len(slo[0]["tiles"]) == 19
              and slo[0]["tiles"][0]["config"].get("displayType") == "markdown" and sorted(slo[0]["tags"]) == ["cmp", "slo"],
              f"the dashboard CMP performance SLOs is provisioned once, with 19 tiles (a markdown one first, six of them the maintenance tiles) and its tags ({len(slo)})")
        st, alerts = hx.v2("GET", "/alerts", key=key)
        live = next((x for x in alerts if x["id"] == al["id"]), None) if st == 200 else None
        old_al = next(x for x in mongo_before["alerts"] if x["id"] == al["id"])
        diff = [f for f in ALERT_FIELDS if (live or {}).get(f) != old_al.get(f)]
        check(live is not None and not diff, f"the alert, same id, fields unchanged ({diff or 'none differ'})")
        print(f"     alert fields added by the new app: {sorted(set(live or {}) - set(old_al))}")
        st, srcs2 = hx.v2("GET", "/sources", key=key)
        strip = lambda ss: sorted((json.dumps({k: v for k, v in s.items() if k not in ("updatedAt",)}, sort_keys=True) for s in ss))  # noqa: E731
        check(st == 200 and strip(srcs2) == strip(mongo_before["sources"]), "the sources, unchanged (new default sources apply to new installs only)")
        st, whs = hx.v2("GET", "/webhooks", key=key)
        check(st == 200 and [w["id"] for w in whs] == [w["id"] for w in mongo_before["webhooks"]], "the webhook, same id")

        step(f"5. alert-provider's calls on {NEW_TAG}")
        st, _ = hx.v2("PUT", f"/alerts/{al['id']}", alert_body("e2e-alert", d1["id"], tile_id, wh["id"]), key=key)
        check(st == 200, f"PUT /api/v2/alerts/:id with the same body (HTTP {st})")
        st, upd = hx.v2("PUT", f"/dashboards/{d1['id']}", {"name": "e2e-alert-tile", "tags": [],
                        "tiles": [tile("e2e-alert-tile", logs["id"], "ServiceName = 'e2e-2'", tile_id)]}, key=key)
        check(st == 200 and upd["tiles"][0]["id"] == tile_id, f"PUT /api/v2/dashboards/:id keeps the tile id (HTTP {st})")
        st, alerts = hx.v2("GET", "/alerts", key=key)
        check(st == 200 and any(x["id"] == al["id"] for x in alerts), "the alert survives the tile update")
        st, d3 = hx.v2("POST", "/dashboards", {"name": "e2e-new-tile", "tags": [],
                                               "tiles": [tile("e2e-new-tile", logs["id"], "ServiceName = 'e2e-3'")]}, key=key)
        st2, al3 = hx.v2("POST", "/alerts", alert_body("e2e-alert-new", d3.get("id", ""), d3["tiles"][0]["id"] if st == 200 else "",
                                                       wh["id"]), key=key)
        check(st == 200 and st2 == 200, f"a new dashboard and alert (HTTP {st}, {st2})")
        end = int(time.time() * 1000)
        st, series = hx.v2("POST", "/charts/series", {"startTime": end - 3 * 3600_000, "endTime": end, "granularity": "5m",
                           "series": [{"sourceId": logs["id"], "aggFn": "count", "where": "ServiceName = 'e2e-1'",
                                       "whereLanguage": "sql", "groupBy": ["ServiceName"]}]}, key=key)
        total = sum(int(b.get("series_0.data") or 0) for b in series) if st == 200 and isinstance(series, list) else -1
        # Three hours hold every seeded row (5000 s, written minutes ago), so neither edge cuts one.
        want = int(ch(kube, "SELECT count() FROM default.otel_logs WHERE ServiceName = 'e2e-1'").strip())
        check(st == 200 and total == want, f"POST /api/v2/charts/series counts what ClickHouse counts ({total} vs {want})")

        step("6. ClickHouse")
        after = ch_snapshot(kube)
        # The users and grants are the checkout's, not the old release's: the chart added users
        # (portal login 0.1.57, exec_reader 0.1.58, chops 0.1.59) and narrowed grants (the lockdown
        # releases) since 0.1.48. Say what moved, then hold the cluster to what the checkout declares.
        # `operator` is the ClickHouse operator's own management user: not the chart's, present before
        # and after (run 46135794572), so it is named here and held to "unchanged", not left unexplained.
        want_users = sorted(set(expected.declared_users(root)) | OPERATOR_USERS)
        added, removed = sorted(set(after["users"]) - set(before["users"])), sorted(set(before["users"]) - set(after["users"]))
        print(f"     drift since the old release: users added {added or 'none'}, removed {removed or 'none'}")
        for u in sorted(set(before["grants"]) & set(after["grants"])):
            if before["grants"][u] != after["grants"][u]:
                print(f"     drift: SHOW GRANTS FOR {u} changed")
                for l in grant_diff(before["grants"][u], after["grants"][u]):
                    print(f"       {l}")
        for u in added:
            print(f"     drift: new user {u}: " + "; ".join(after["grants"][u].splitlines()))
        check(after["users"] == want_users,
              f"the ClickHouse users are exactly the {len(want_users)} the checkout declares"
              + ("" if after["users"] == want_users else
                 f" (extra {sorted(set(after['users']) - set(want_users))}, missing {sorted(set(want_users) - set(after['users']))})"))
        want_grants = expected.declared_grants(root)
        for u in want_users:
            got = after["grants"].get(u, "").splitlines()
            if u in want_grants:
                if u == "default":
                    # The fixture holds the OPEN grant; 0.1.112 closes it by default (no WITH GRANT OPTION).
                    want_grants = {**want_grants, u: [l.replace(" WITH GRANT OPTION", "") for l in want_grants[u]]}
                ok = sorted(got) == sorted(want_grants[u])
                check(ok, f"SHOW GRANTS FOR {u}: equals the checkout's fixture ({len(want_grants[u])} lines)"
                      + ("" if ok else f" (got {got}, want {want_grants[u]})"))
            elif u == "default" or u in OPERATOR_USERS:
                # Not declared by the chart (the built-in, and the operator's own): they must not have moved.
                if u == "default" and "published-passwords" in a.expect_change and "default" in before["users"]:
                    # 0.1.112 CLOSES it: the grant loses WITH GRANT OPTION, nothing else.
                    want_d = "\n".join(l.replace(" WITH GRANT OPTION", "") for l in before["grants"][u].splitlines())
                    check(after["grants"][u] == want_d, "SHOW GRANTS FOR default: the same without WITH GRANT OPTION (CLOSED, 0.1.112)")
                    continue
                check(u in before["grants"] and after["grants"][u] == before["grants"][u],
                      f"SHOW GRANTS FOR {u}: unchanged (the chart declares no grants for it)")
            else:
                # exec_reader: passwordless, so the fixture has no SHOW GRANTS for it; its rendered statement decides.
                want_p, got_p = expected.declared_privileges(root, u), expected.lines_to_privileges(got)
                check(want_p is not None and got_p == want_p, f"SHOW GRANTS FOR {u}: its privileges equal the rendered grants"
                      + ("" if got_p == want_p else f" (got {got_p}, want {want_p})"))
        kept = [u for u in before["users"] if u in want_users and pw_before.get(u)]
        check(len(kept) >= 10, f"{len(kept)} users with a Secret before the upgrade are still declared")
        for u in kept:
            check(login_as(kube, u, pw_before[u]), f"{u}: logs in after the upgrade with the password it had before")
        check(after["cmp"] == "cmp\tAtomic", "database cmp present")
        ddl_pw = user_secret(kube, "chart_ddl")
        check(bool(ddl_pw) and login_as(kube, "chart_ddl", ddl_pw), "chart_ddl: logs in with the password in Secret clickhouse-chart-ddl-credentials")
        if "audit-sealer-setting" in a.expect_change and os.environ.get("AUDIT_WORM_CHART"):
            audit_sealer_run(kube, os.environ["AUDIT_WORM_CHART"])
        if "audit-immutability" in a.expect_change:
            exp_pw = user_secret(kube, "audit_exporter")
            check(bool(exp_pw) and login_as(kube, "audit_exporter", exp_pw),
                  "audit_exporter: logs in with the password in Secret clickhouse-audit-exporter-credentials")
        if "audit-export-users" in a.expect_change:
            for who, (_e, secret, _p) in AEU.items():
                pw_ = user_secret(kube, who)
                check(bool(pw_) and login_as(kube, who, pw_), f"{who}: logs in with the password in Secret {secret}")
        if "published-passwords" in a.expect_change:
            pub = {k: v for k, v in published_secrets(root / "charts/krateo-observability").items() if k != "HYPERDX_API_KEY"}
            words = sorted(set(pub.values()))
            app_pw, otel_pw = secret_password(kube, "clickhouse-app-credentials"), secret_password(kube, "otel-clickhouse-credentials")
            for who, pw in (("app", app_pw), ("otelcollector", otel_pw)):
                check(bool(pw) and len(pw) == 32 and pw not in words, f"{who}: the Secret holds a generated password, not a published one")
                check(bool(pw) and login_as(kube, who, pw), f"{who}: logs in with the password in its Secret")
                bad = [k for k, w in sorted(pub.items()) if login_as(kube, who, w)]
                check(not bad, f"{who}: every published default is refused" + ("" if not bad else f" (ACCEPTED: {bad})"))
            if otel_pw_before in words:
                check(otel_pw != otel_pw_before, "otel-clickhouse-credentials: the published password it held before the upgrade was ROTATED")
            else:
                check(otel_pw == otel_pw_before, "otel-clickhouse-credentials: a password that was not published is kept")
            r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                        'clickhouse-client --user default --password "$0" -q "SELECT 1"', "", check_=False)
            check(r.returncode != 0, "default: the empty password is refused (CLOSED)")
            r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c", 'clickhouse-client --user default -q "SELECT 1"', check_=False)
            check(r.returncode != 0, "default: no password is refused (CLOSED)")
            # HyperDX's stored connection holds the new `app` password (rewritten by its init container; HyperDX created the connection
            # with the published one before the upgrade). POST /api/v2/charts/series below queries through it.
            conns = stored_connection_hashes(kube)
            want_h = hashlib.sha256((app_pw or "").encode()).hexdigest()
            check(bool(conns.get("app")) and set(conns["app"]) == {want_h}, f"HyperDX's stored connection(s) as app hold the new password ({len(conns.get('app', []))} found)")
        if "backup-user" in a.expect_change:
            bk_pw = user_secret(kube, "backup")
            check(bool(bk_pw) and login_as(kube, "backup", bk_pw), "backup: logs in with the password in Secret clickhouse-backup-credentials")
            r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                        'clickhouse-client --user backup --password="$0" -q "SELECT getSetting(\'max_execution_time\'), (SELECT count() FROM system.backups) >= 0, '
                        'hasColumnInTable(\'system\', \'backups\', \'status\') FORMAT TSV"', bk_pw or "", check_=False)
            check(r.returncode == 0 and r.stdout.split() == ["21600", "1", "1"], "backup: profile backup applies (max_execution_time 21600) and system.backups is readable")
            r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "sh", "-c",
                        'clickhouse-client --user backup --password="$0" -q "SELECT count() FROM default.otel_logs"', bk_pw or "", check_=False)
            check(r.returncode != 0, "backup: cannot read otel_logs")
        # The schema Job's outcome, read from the server: the showback database and its table, and the views the sources allow.
        check(ch(kube, "SELECT count() FROM system.tables WHERE (database, name) IN (('showback', 'usage_records'), ('cmp', 'health_records'))").strip() == "2",
              "showback.usage_records and cmp.health_records exist (made by the schema Job)")
        # 0.1.109: the schema applier creates krateo_maintenance_windows (it can be refused until ClickHouse has rolled, and the 15-minute CronJob then makes it), and
        # the sync CronJob's pass succeeds against the upgraded server: on this cluster the MaintenanceWindow kind is not served, so the pass logs that and writes nothing.
        wait("krateo_maintenance_windows exists", lambda: ch(kube, "SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_maintenance_windows'").strip() == "1",
             timeout=1500, every=15)
        check(True, "default.krateo_maintenance_windows exists after the upgrade (made by the schema applier)")
        mw_cj = [c["metadata"]["name"] for c in kube.json("get", "cronjob", "-l", "app.kubernetes.io/component=maintenance-sync")["items"]]
        check(len(mw_cj) == 1, f"the maintenance-window sync CronJob exists ({mw_cj})")
        mw_ok, mw_log = False, ""
        for attempt in range(3):
            jn = f"mw-sync-check-{attempt}"
            kube.kn("create", "job", jn, f"--from=cronjob/{mw_cj[0]}")
            def mw_done(jn=jn):
                st = kube.json("get", "job", jn).get("status") or {}
                return "ok" if st.get("succeeded") == 1 else ("failed" if st.get("failed") else None)
            res = wait(f"the sync Job {jn} to finish", mw_done, timeout=300, every=5)
            mw_log = kube.kn("logs", f"job/{jn}", check_=False).stdout
            if res == "ok":
                mw_ok = True
                break
            time.sleep(60)
        check(mw_ok and "not served" in mw_log, f"one sync pass succeeds after the upgrade and finds the kind not served ({mw_log.strip()[-200:]})")
        # 0.1.83: the schema Job creates the llm_usage database (the view is created later, by the writer chart's initContainer).
        check(ch(kube, "SELECT engine FROM system.databases WHERE name = 'llm_usage'").strip() == "Atomic", "database llm_usage exists (Atomic)")
        # 0.1.87: the schema Job gives the seven collector tables the dedup window: the two the test made from the fixtures (ALTER) and the
        # five metric and summary tables it made. krateo_audit, made from its fixture, has none. Read from the real operator's server.
        if "otel-dedup-window" in a.expect_change:
            for t in DEDUP_TABLES:
                eng = ch(kube, f"SELECT engine_full FROM system.tables WHERE database = 'default' AND name = '{t}'")
                check(DEDUP_WINDOW in eng, f"default.{t} has the dedup window after the upgrade ({'yes' if DEDUP_WINDOW in eng else (eng.strip()[-100:] or 'no such table')})")
            check("non_replicated_deduplication_window" not in ch(kube, "SELECT engine_full FROM system.tables WHERE database = 'default' AND name = 'krateo_audit'"),
                  "default.krateo_audit has no dedup window")
        for t in ("otel_logs", "otel_traces", "krateo_audit"):
            check(after["data"][t] == before["data"][t], f"{t}: count and content hash unchanged ({after['data'][t]})")
        uids_after = pod_uids(kube)
        for n, (uid, rs) in sorted(uids_before.items()):
            now = uids_after.get(n)
            print(f"     {n}: {'NOT restarted' if now and now[0] == uid and now[1] == rs else 'RESTARTED/replaced'}"
                  f" (restarts {rs} -> {now[1] if now else '?'})")
        specs_after = cr_specs(kube)
        cr = specs_after["clickhouse"]
        lp = logger_problems(cr)
        check(not lp, f"ClickHouseCluster has ONE logger definition: spec.settings.logger {LOGGER}, none in extraConfig ({'; '.join(lp) or 'ok'})")
        # The effective outcome, read from the server (cat only): ONE <logger> in the merged config, none in extraConfig.
        wait("ClickHouse Ready for the config read", lambda: pod_ready(kube, CH_POD), timeout=600, report=pods_of(kube, CH_POD))
        for what, path, fn in (("merged config", PREPROCESSED_CONFIG, effective_logger_problems),
                               ("extraConfig file", EXTRA_CONFIG, extra_config_logger_problems)):
            r = kube.kn("exec", CH_POD, "-c", "clickhouse-server", "--", "cat", path, check_=False)
            lp2 = fn(r.stdout) if r.returncode == 0 else [f"cannot read {path}: {r.stderr.strip()[-200:]}"]
            check(not lp2, f"ClickHouse {what} ({path}): " + ("one logger " + str(EFFECTIVE_LOGGER) if fn is effective_logger_problems
                                                              else "no logger key") + ("" if not lp2 else f" ({'; '.join(lp2)})"))
        # 0.1.118: Keeper's FINISHED configuration on the running pod, read only (cat): no send_crash_reports there, or enabled false. By the source it is
        # off when the block is missing; this measures it. A file that cannot be read is a failure, not a pass.
        wait("Keeper Ready for the config read", lambda: pod_ready(kube, KEEPER_POD), timeout=600, report=pods_of(kube, KEEPER_POD))
        r = kube.kn("exec", KEEPER_POD, "--", "sh", "-c", f"for f in {KEEPER_CONFIGS}; do [ -f \"$f\" ] && cat \"$f\" && exit 0; done; exit 3", check_=False)
        kp = keeper_crash_report_problems(r.stdout) if r.returncode == 0 else [f"cannot read Keeper's finished configuration ({KEEPER_CONFIGS}): {r.stderr.strip()[-200:] or 'no such file'}"]
        check(not kp, "Keeper's finished configuration sends no crash reports (no send_crash_reports, or enabled false)" + ("" if not kp else f" ({'; '.join(kp)})"))
        if a.expect_no_restart:
            for n, (uid, rs) in sorted(uids_before.items()):
                now = uids_after.get(n)
                check(bool(now) and now[0] == uid and now[1] == rs, f"{n}: not restarted by the upgrade")
            for k in sorted(specs_before):
                same = specs_after[k] == specs_before[k]
                check(same, f"the {k} CR spec is identical before and after the upgrade")
                if not same:
                    for line in spec_diff(specs_before[k], specs_after[k]):
                        print(f"       {line}")
        if a.expect_change:
            print(f"     intended changes named: {a.expect_change}")
            for n, (uid, rs) in sorted(uids_before.items()):
                now = uids_after.get(n)
                moved = bool(now) and (now[0] != uid or now[1] != rs)
                cr_key = "clickhouse" if n.startswith("krateo-clickstack-clickhouse") else "mongodb" if n.startswith("krateo-clickstack-mongodb") else "keeper"
                named = [c for c in a.expect_change if CHANGES[c][0] == cr_key]
                if named and a.expect_no_roll:
                    # The named changes are users.d content only: the operator reloads it live, so the pod must stay as it is.
                    check(bool(now) and not moved and tracker.disruptions(cr_key) == 0,
                          f"{n}: NOT restarted by the upgrade although its spec changes ({', '.join(named)}): {tracker.disruptions(cr_key)} disruption(s) observed; "
                          f"pod UID {uid} -> {now[0] if now else '?'}, restartCount {rs} -> {now[1] if now else '?'}; sequence: {tracker.report(cr_key)}")
                    check(pod_ready(kube, n), f"{n}: Ready")
                elif named:
                    # A StatefulSet roll replaces the pod (new UID); an in-place restart raises restartCount. Once, not more.
                    check(moved, f"{n}: restarted by the upgrade ({', '.join(named)})")
                    d = tracker.disruptions(cr_key)
                    check(d == 1, f"{n}: disrupted exactly once by the upgrade ({', '.join(named)}): {d} observed "
                                  f"(UID changes plus restartCount increments); sequence: {tracker.report(cr_key)}")
                    check(pod_ready(kube, n), f"{n}: Ready again")
                else:
                    check(bool(now) and not moved and tracker.disruptions(cr_key) == 0,
                          f"{n}: not restarted by the upgrade ({tracker.disruptions(cr_key)} disruption(s) observed; "
                          f"sequence: {tracker.report(cr_key)})")
            for k in sorted(specs_before):
                probs = change_problems(k, specs_before[k], specs_after[k], a.expect_change)
                named = [c for c in a.expect_change if CHANGES[c][0] == k]
                check(not probs, f"the {k} CR spec is the old one plus exactly: {', '.join(named) or 'nothing'}")
                for line in probs:
                    print(f"       {line}")

        step("7. HyperDX's own telemetry")
        check(cm_after.get("HDX_EXPORTER_ENABLED") == "false", f"clickstack-config: HDX_EXPORTER_ENABLED {cm_after.get('HDX_EXPORTER_ENABLED')!r}")
        st, cfg, _ = req(hx.app.port, "GET", "/api/config")
        key_val = cfg.get("apiKey") if isinstance(cfg, dict) else "unreadable"
        check(st == 200 and isinstance(cfg, dict) and not key_val,
              f"GET /api/config does not serve the HyperDX API key to the browser (HTTP {st}, keys {sorted(cfg) if isinstance(cfg, dict) else cfg})")
        started = calendar.timegm(time.strptime(p["status"]["startTime"], "%Y-%m-%dT%H:%M:%SZ"))
        # hx is the admin session opened in step 4 and still open.
        # Sampled 1 in 20 (OTEL_TRACES_SAMPLER_ARG 0.05): 400 requests leave about 20 traces, and
        # the chance of none is 0.95^400, about 1e-9. Metrics export every 60 s.
        for _ in range(400):
            req(hx.app.port, "GET", "/api/installation")
            req(hx.api.port, "GET", "/health")
        want_paths = {"/v1/traces", "/v1/metrics"}
        deadline = time.time() + 240
        got = receiver_posts(kube)
        while time.time() < deadline and not want_paths <= {x[0] for x in got if x[1] >= started and x[2]}:
            time.sleep(10)
            got = receiver_posts(kube)
        summary = {}
        for path, t, names, nxt in got:
            k = (path, "after" if t >= started else "before", "names krateo-observability" if names else "does not")
            summary[k] = summary.get(k, 0) + 1
        print("     receiver log, by (path, vs the pod start, body):")
        for k, n in sorted(summary.items()):
            print(f"       {n:4d}  {k}")
        if not got:
            hxpod = kube.kn("logs", name, "-c", "app", "--tail=40", check_=False).stdout
            print("     the receiver logged nothing; HyperDX's last log lines:")
            print("\n".join("       " + l[:200] for l in hxpod.splitlines()[-40:]))
        fresh = [x for x in got if x[1] >= started and x[2]]
        for path in ("/v1/traces", "/v1/metrics"):
            n = len([x for x in fresh if x[0] == path])
            check(n > 0, f"the receiver took {n} POST {path} naming krateo-observability, after the pod started (epoch {started})")
        nxt = [x for x in got if x[1] >= started and x[3]]
        check(not nxt, f"no krateo-observability-next traffic after the pod started ({len(nxt)} POSTs)")

        step("8. PromQL is off")
        check(cm_after.get("ENABLE_PROMQL") == "false" and cm_after.get("NEXT_PUBLIC_ENABLE_PROMQL") == "false",
              f"clickstack-config: ENABLE_PROMQL {cm_after.get('ENABLE_PROMQL')!r}, NEXT_PUBLIC_ENABLE_PROMQL {cm_after.get('NEXT_PUBLIC_ENABLE_PROMQL')!r}")
        flat = json.dumps(cr)
        for needle in ("prometheus_api_v1", "allow_experimental_time_series_table", "remote_write", "remote_read", "metrics_ts"):
            check(needle not in flat, f"the ClickHouseCluster spec holds no {needle}")
        check("prometheus" not in (cr.get("settings", {}).get("extraConfig") or {}), "extraConfig has no prometheus element")
        check("CREATE TEMPORARY TABLE" not in after["grants"].get("app", ""), "`app` has no CREATE TEMPORARY TABLE grant")
        check(not [x for x in srcs2 if x.get("kind") == "promql" or x.get("name") == "PromQL"], "no PromQL source appeared")

        if tls_state:
            tls_phase(kube, new, values, tmp, *tls_state)

        if a.and_back:
            and_back(kube, old, new, values, a.expect_no_roll)

    finally:
        if hx:
            hx.close()
        if not a.keep:
            run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(kubeconfig), check_=False)
        else:
            print(f"kept: kind cluster {CLUSTER}, kubeconfig {kubeconfig}")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
