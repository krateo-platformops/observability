---
type: Configuration
title: A table of its own for security logs
description: An optional ClickHouse table for security logs with its own database, logins and expiry, made by the schema applier, and a check that writes one row per expected source.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [security, logs, clickhouse, schema]
timestamp: 2027-01-01T00:00:00Z
---

# A table of its own for security logs

Since 0.1.134 the schema applier can make a table for security logs, beside `otel_logs`, with its own logins and its own expiry. It is **off by
default** (`securityLogs.enabled: false`), and nothing in this chart writes into it: a collector does, as the login `security_writer`. The node agent of
otel-collector-daemonset does it since 0.1.76, see [The collector](#the-collector-otel-collector-daemonset-0176).

## What it makes

| Object | What it is |
|---|---|
| `krateo_security` | a database of its own, so that no login with a right on `default.*` reads the table. |
| `krateo_security.krateo_security_logs` | the table: the columns of `otel_logs` and two computed ones, `Source` and `Class`. One partition per day and class. |
| `default.security_log_check` | the check table: one row per expected source and run, kept 30 days. Names, times and counts, no text of a log. |
| `krateo_security.v_security_rows`, `krateo_security.v_otel_rows` | two narrow views that the check reads: times and names of sources, no text of a log. Definer `security_check`. |
| `krateo_security.rv_security_log_check` | the refreshable view that writes it, every `securityLogs.checkSeconds`, definer `security_check`. |

The two computed columns come from the row's attributes. The writer cannot set them itself.

| Column | From the attribute | Value |
|---|---|---|
| `Source` | `krateo.security.source` | the name of the source, as in `securityLogs.sources` |
| `Class` | `krateo.security.class` | `B` when the attribute is exactly `B`, else `A` (also when it is missing) |

## Values

| Value | Default | Meaning |
|---|---|---|
| `securityLogs.enabled` | `false` | makes the objects above. Needs `schemaApplier.enabled` and at least one source: the chart refuses to render otherwise. |
| `securityLogs.checkSeconds` | `300` | how often the check runs. |
| `securityLogs.sources` | `[]` | the expected sources, below. |
| `global.otelRetention.securityLogDays` | `732` | how long rows of class A are kept. |
| `global.otelRetention.securityLogOrdinaryDays` | `180` (`366` before 0.1.144) | how long rows of class B are kept. Not longer than `securityLogDays`: the chart refuses to render. |

Each source has a `name`, `maxSilenceMinutes` (how long it may be silent; 0 = no limit) and, if it is to be compared with `otel_logs`, `otelLogs`: either
`scopeNames`, or `namespace` and `container`, and `excludeText` for the lines the collector leaves out.

```yaml
securityLogs:
  enabled: true
  sources:
    - name: gateway
      maxSilenceMinutes: 1560
      otelLogs:
        scopeNames: [request, agentgateway.access]
    - name: sign-in
      maxSilenceMinutes: 4440
      otelLogs:
        namespace: my-namespace
        container: my-container
        excludeText: ["a line that is left out"]
```

## The check

Every run writes one row per expected source, also for a source that has never written:

| Column | Meaning |
|---|---|
| `max_silence_seconds` | the source's `maxSilenceMinutes`, in seconds |
| `last_row` | the newest row in the table; `1970-01-01` = none in the time searched (the longest `maxSilenceMinutes` plus a day, at least two days) |
| `rows_security`, `rows_otel_logs` | the rows of one hour in the two tables. The hour ends ten minutes ago, so that a row still on its way is not counted as missing |

The newest result:

```sql
SELECT source, last_row, rows_security, rows_otel_logs FROM default.security_log_check
WHERE checked_at = (SELECT max(checked_at) FROM default.security_log_check) ORDER BY source
```

## The collector (otel-collector-daemonset 0.1.76)

Off by default (`opentelemetry-collector.config.securityLogs.enabled: false`): without it nothing of it is rendered. On, the
node agent writes the listed sources to the table **as well**. `otel_logs` and `krateo_audit` are written as before.

Switch on the store first (`securityLogs` of krateo-observability, above), then the collector. The name of a source is the same in both charts.

```yaml
opentelemetry-collector:
  config:
    securityLogs:
      enabled: true
      adminGroups: [my-admins]            # every group that gives administrators' rights, as in the token
      sources:
        - name: gateway
          from: gatewayAccessLog          # the access log the gateway sends over OTLP
        - name: sign-in
          from: containerLog              # the log files of one container
          namespace: my-namespace
          container: my-container
          format: keycloak                # authn or keycloak
          excludeText: ["a line that is left out"]   # keycloak only
  extraEnvs:                              # a list replaces the chart's list: all three
    - {name: CH_USERNAME, valueFrom: {secretKeyRef: {name: otel-clickhouse-credentials, key: username}}}
    - {name: CH_PASSWORD, valueFrom: {secretKeyRef: {name: otel-clickhouse-credentials, key: password}}}
    - {name: CH_SECURITY_PASSWORD, valueFrom: {secretKeyRef: {name: clickhouse-security-writer-credentials, key: password, optional: true}}}
```

The Secret `clickhouse-security-writer-credentials` has to be in the collector's namespace.

**What a row holds.** Only the fields in the lists of `templates/_security-logs.tpl`. Every other field is left out, and a text that is left out reads
`text dropped (N characters)`. An address is stored as its network (`/24`, `/48`), internal addresses too. Query strings are left out. A session id is stored as
its fingerprint, or not at all. Whoever has a session id finds its rows with `concat('sha256:', substring(lower(hex(SHA256(id))), 1, 16))`.

| Source | Kept | Class |
|---|---|---|
| gateway | who (user, kind of caller, tenant, team), what (route, agent, tool, method, path, host), the result, the reason of a refusal; the groups only on a refusal | B for a successful call of a signed-in person, or of an agent for one, whose list of groups is readable and holds none of `adminGroups`. Else A, also when the list writes a letter as an escape (`\u0041`). |
| `authn` | level, message, strategy, refusal, outcome, code, cause, policyCode, audience, the fingerprint of session.id, version, kid, keyThumbprint, uptimeSeconds; `name` in the form of a Kubernetes name | A |
| `keycloak` | of an event: type, error, realm, client, user id, sign-in method, network, host of the redirect address; the username only of an account that exists. Of another line at WARN or above: its first line up to the first quote, apostrophe, `=`, `: ` or opening bracket, without addresses. Else time, level and logger | A |

For Keycloak: do not set the category `org.keycloak.events` to TRACE, and leave its settings `sanitize` and `quotes` at their defaults. An event that does not
read from its first to its last character is stored without its fields. In the text of another line a name that stands there as a plain word, with none of these signs
before it, is stored.

**`excludeText`** is for the format `keycloak`. A line of the logger `org.keycloak.events` is never left out, whatever it holds: a name in it is what somebody typed.
The store's check leaves out the same texts from `otel_logs` by the text alone, so it can count more rows here than there, which it does not report. To leave out the
lines of a stack trace, put their text (a tab, `at` and a blank) into `excludeText` in both charts: `excludeText: ["\tat "]`. In one chart only, the check
reports a difference.

**Who sent a gateway row.** The gateway's rows come over OTLP, like those of `otel_logs`, and the agent takes them from every pod that reaches it. `k8s.pod.name` and
`krateo.identity.unverified` in the row name the sender. Source and class are always set by the collector.

**When the store does not answer.**

- The lines of a container wait in their log files: the reader goes on when the store has confirmed them. What the node rotates away in the meantime is not read.
  The lines it has read and not yet stored (some hundred at most) are in memory and are gone when the pod ends in that time. The repeats do not count as records
  that were not delivered, so `sre-collector-losing-data` stays off. The first time it is switched on, the reader takes the files from their start.
- The gateway's rows wait in a queue of their own, 3 MiB in memory, for 6 hours at most; then they are given up and counted. They are gone when the pod ends.
- With `queue.onDisk: true` both wait in files on the node, without a time limit, and survive the end of the pod. See [The queue on disk](#the-queue-on-disk).
- With `auditCollector.enabled` the gateway's rows go through that pod. Their queue is in memory there, also with `auditCollector.queue.disk`: a damaged file would
  keep the pod from starting, and the audit records come first.
- A full queue, a refused insert, a wrong password or a missing table does not hold up or refuse a row of `otel_logs` or `krateo_audit`. What does not fit into the
  gateway's queue is missing in the security table; the check above shows the difference.
- A row can be there twice when an insert was not confirmed in time, and when `otel_logs` refuses a request (its queue is full): the gateway sends the request again, and
  its rows are here already.
- A following line of a text with several lines is a row of its own here, without its text.

### The queue on disk

`queue.onDisk: true` is for an installation where rows of the time of an outage must survive the end of the agent's pod. It is off by default, because it has a price:

- The files are `/var/lib/otelcol/security-queue/exporter_clickhouse_security_logs` and `..._security-files_logs` on the node. Only root reads them. They hold rows
  with the permitted fields: names, and addresses as networks.
- The agent does not start on a file whose header is damaged, and on most other damages. Then no log of that node is collected until somebody removes the
  folder `security-queue` on the node; the rows in it are gone, `otel_logs` goes on where it stopped. `sre-pod-crashloop` reports it.
- A damage that the collector finds in its first step is moved aside, as `<file>.<time>.backup` in the same folder. That copy has no expiry. Delete it when nobody needs it.
- Every write goes through to the disk (`fsync`), so a slow disk slows the gateway's rows of `otel_logs` too.

The config grows by about 50,000 bytes with three sources. The chart refuses to render a config above its size limit. In child mode, and for a forward-only collector, it refuses `enabled: true`.

## Logins and rights

Three logins, each with a Secret `clickhouse-security-<writer|reader|check>-credentials`. They exist also while `securityLogs` is off, because they are part
of the ClickHouse spec: 0.1.134 restarts ClickHouse once, and switching the table on later restarts nothing.

| Login | Rights |
|---|---|
| `security_writer` | INSERT on the table, and nothing else. |
| `security_reader` | SELECT on the table, in a read-only profile. No program of this chart uses it. With [the record of reads](#who-read-the-table) it reads the check table only. |
| `security_check` | the definer of the check view: the columns `Timestamp` and `Source` of the table, four columns of `otel_logs`, the two narrow views, SELECT and INSERT on the check table. Localhost only, never logs in. |
| `chart_ddl` | gains CREATE on these objects, and what ClickHouse demands of whoever creates the views: the same columns to read, which include the text (`Body`) of `otel_logs` because `excludeText` compares it. It cannot read a text of the security table, change it or drop it. |
| `backup` | gains BACKUP and SELECT on the table. |
| `hyperdx` | gains SELECT on the check table. |

ClickHouse demands SELECT on a whole table of whoever creates a materialized view over it; column rights are enough for a plain view. So the check reads the two
narrow views, and no login needs the whole table. `v_otel_rows` carries the setting `optimize_functions_to_subcolumns = 0`, which keeps its query to the granted
columns. It holds the rows of the last 80 minutes only (since 0.1.143): ClickHouse does not hand the check's own time range on to the table behind a view that computes a column or has a setting, so each check
read all of `otel_logs` before. The check asks for the time from 70 to 10 minutes ago. In an `otel_logs` that is partitioned and ordered by `TimestampTime` (made by an old collector), that condition skips little, and the check still reads most of it.

No other login of the chart reads the table. `default`, when it is open, reads everything (`global.clickhouseDefaultUser`).

## Who read the table

Since 0.1.144, off by default (`global.securityLogReads.enabled: false`). On, ClickHouse keeps a record of the statements about the table, and a person reads the table with a
login of their own that ends by itself. What it contains, and what to do as its operator: [Scope of the record](#scope-of-the-record).

| Object | What it is |
|---|---|
| `krateo_security.krateo_security_reads` | the record: time, event, login, text of the statement as it was sent and as it ran, the settings it ran with, whether the text is incomplete, number of rows of the answer, number of rows read, error code. Of the answer only the number of rows, and no address. Kept `securityLogDays`. |
| `krateo_security.v_security_read_log` | the statements of `system.query_log` that count. It runs with the rights of whoever asks: a right on the view alone reads nothing. |
| `krateo_security.rv_security_reads` | the refreshable view that copies them every five minutes, over the last six hours, each event once. |
| `default.security_reads_check` | one row every five minutes: when the last good copy began, the newest line of the server's log, the expiry of the record, how many statements differ between the record and the server's log, and the server's count of failed writes of its own logs. No statement. Kept 30 days. |
| `krateo_security.v_security_reads_check`, `krateo_security.rv_security_reads_check` | the narrow view and the refreshable view that fill it. |
| role `security_log_reader` | SELECT on the table. |
| role `security_reads_reader` | SELECT on the record. |
| profile `security_read` | read only (`readonly: 1`), with the settings for the server's log of statements. A statement is stopped after five minutes. A request may carry the settings that shape it (`filter`, `select`, `order`, `limit`, `database`, `format` and a few more); what they do stands in `AsRun`. |

**What is recorded.** The record is made from ClickHouse's own log of statements, `system.query_log`; a statement that is not in that log is not in the record. It takes the statements of the logins whose name begins with `security-read-`; the statements of other logins about the table or the record, found by the tables in them or by a name in their text; `BACKUP` and `RESTORE`; and the
changes of the check table. That includes the statements that make a login or change the table, and a statement refused for a missing right, with its error code. The routine statements of the chart's own programs are not part of it. A
statement has two rows as a rule, `QueryStart` and `QueryFinish`. `Statement` is the text as it was sent. `AsRun` is the same statement as the server ran it: a filter, an order or a limit sent beside it, as an option or
in the address of an HTTP request, and the values of parameters are put in. It is there for logins with the profile. `Settings` holds the settings it ran with.

**`Incomplete = 1` means: query text incomplete.** The row says who asked and when, and the text does not show all that was asked for. It can be set for a harmless statement. Ask its author.

`ResultRows` is the number of rows of the answer, of a statement that finished (`QueryFinish`). `ReadRows` is the number of rows the server had read until the event, also of a statement that did not finish.

### Switching it on

1. **The node agent first** (otel-collector-daemonset 0.1.78 or later). Set `opentelemetry-collector.config.scriptOutput.clickhouseErrorContainers: [clickhouse-server]`: of an error of ClickHouse the code is stored
   with the pod logs, and not its text ([configuration](configuration.md#texts-that-are-not-stored-with-the-pod-logs-scriptoutput-0172)). Check it in the values of that chart.
2. **Then the record**, with the values below. It needs `securityLogs.enabled` and `global.clickhouseDefaultUser.closed`. ClickHouse reloads its users and does not restart.

The chart refuses to render when a role is missing or has another grant; when one of the settings of the profile is missing or has another value; when the limit of time or memory is missing, 0 (no limit) or longer than five minutes;
when the profile has an entry that is not below; and when the values give another login or role one of the two roles, a right on `krateo_security`, or, on all databases or a part of their names with a `*`, any other right than SHOW, SYSTEM or CREATE TEMPORARY TABLE. Check the logins made with
a statement with the query [below](#a-login-for-one-person). The grants of the two roles name the tables by a template of this chart: keep them as they are here. Keep `defaultAlerts.enabled: true`, for the two alerts.

<!-- BEGIN reads-values -->
```yaml
global:
  securityLogReads:
    enabled: true
clickstack:
  clickhouse:
    cluster:
      spec:
        settings:
          extraUsersConfig:
            roles:
              security_log_reader:
                grants:
                  - query: 'GRANT SELECT ON {{ include "krateo-observability.recordOfReads.table" . }}'
              security_reads_reader:
                grants:
                  - query: 'GRANT SELECT ON {{ include "krateo-observability.recordOfReads.record" . }}'
            profiles:
              security_read:
                readonly: 1                         # the login changes no setting
                log_queries: 1
                log_queries_min_type: QUERY_START
                log_queries_min_query_duration_ms: 0
                log_queries_probability: 1
                log_queries_cut_to_length: 0        # 0 = a statement is not shortened
                log_query_settings: 1
                log_formatted_queries: 1
                max_query_size: 65536
                max_execution_time: 300
                max_memory_usage: 2147483648
```
<!-- END reads-values -->

### A login for one person

**What the reader notices.** `clickhouse-client` and HTTP work, with parameters, `filter` and every `FORMAT`. `SET`, a clause `SETTINGS`, and an option or a URL parameter that is a setting are refused with code 164, except for the few above, also when it is harmless (`max_threads`, `session_timezone`,
`output_format_...`). A program that sends settings of its own with each statement, as some database tools and drivers do, cannot be used.

One login for one person, never shared. The reader takes a long random password, for example from `openssl rand -base64 32`, and hands over only its fingerprint: `printf %s "$PASSWORD" | sha256sum`. An operator makes the login as
`default`, whose password is in the Secret `clickhouse-default-password`, inside the ClickHouse pod. The name begins with `security-read-`.

```sql
-- BEGIN login-create
CREATE USER `security-read-<person>` IDENTIFIED WITH sha256_hash BY '<fingerprint>' VALID UNTIL '<2027-01-31T18:00:00Z>' HOST LOCAL DEFAULT ROLE security_log_reader SETTINGS PROFILE 'security_read'
-- END login-create
```

`VALID UNTIL` belongs to the password and stands directly behind it; in another place ClickHouse refuses the statement. `HOST LOCAL`: the login works only inside the pod, or through `kubectl port-forward`, so its owner also needs that right in Kubernetes. Whoever is to read the record gets the role
`security_reads_reader` in the same way. ClickHouse keeps the login in Keeper: it survives a restart and holds on every replica. Each replica records the statements it was asked itself.

**How it ends.** After `VALID UNTIL` ClickHouse refuses the login, and the next statement of a session that is still open. Remove the entry afterwards. To end a login earlier, and what it is running:

```sql
-- BEGIN login-end
DROP USER IF EXISTS `security-read-<person>`
-- END login-end
-- BEGIN login-stop
KILL QUERY WHERE user = 'security-read-<person>' SYNC
-- END login-stop
```

Every login with one of the roles, when it ends (UTC), and whether it has the profile. A `0` in the last column is a login made without the profile: remove it and make it again with the statement above. Give a person the two roles and no right beside them:

```sql
-- BEGIN login-list
SELECT r.user_name AS login, r.granted_role_name AS role, arrayMap(x -> toTimeZone(x, 'UTC'), u.valid_until) AS ends_utc, countIf(p.inherit_profile = 'security_read') > 0 AS has_profile
FROM system.role_grants AS r
LEFT JOIN system.users AS u ON u.name = r.user_name
LEFT JOIN system.settings_profile_elements AS p ON p.user_name = r.user_name
WHERE r.granted_role_name IN ('security_log_reader', 'security_reads_reader') GROUP BY login, role, ends_utc ORDER BY login, role
-- END login-list
```

Who read, newest first:

```sql
-- BEGIN reads-list
SELECT EventTime, SignedInAs, User, Event, Kind, if(Event = 'QueryFinish', toString(ResultRows), 'not known') AS result_rows, ReadRows, ErrorCode,
    arrayStringConcat(arrayFilter(x -> x != '', [if(Event = 'QueryStart', 'NO END LOGGED', ''), if(Incomplete, 'QUERY TEXT INCOMPLETE', '')]), ', ') AS note,
    if(AsRun = '', Statement, AsRun) AS statement_as_run, Statement, QueryId, Settings
FROM krateo_security.krateo_security_reads
WHERE Event != 'QueryStart' OR (SignedInAs, QueryId, cityHash64(Statement)) NOT IN
    (SELECT SignedInAs, QueryId, cityHash64(Statement) FROM krateo_security.krateo_security_reads WHERE Event != 'QueryStart')
ORDER BY EventTime DESC LIMIT 100
-- END reads-list
```

`NO END LOGGED`: the statement began and no end of it is in the record. It is still running, or its end was not copied yet; if it stays so, look at the times in `default.security_reads_check`. `not known`: the statement did not finish; `ReadRows` says how far it came.

### The two alerts

`sre-security-reads-not-recorded` fires when no copy has succeeded for 60 minutes, when the record differs from the server's log, and when the server has counted a failed write of one of its own logs.
`sre-security-reads-expiry-too-short` fires when the record is kept for less than class A. What to check and how to repair it: [alerts](alerts.md#sre-security-reads-not-recorded-and-sre-security-reads-expiry-too-short-01144). That nobody reads the table sets off neither of them. Keep
`sre-clickhouse-disk-headroom` and the alerts of the collectors on beside them.

#### Copying a longer time by hand

A copy takes the last six hours by itself. For a longer time without a copy an operator runs this as `default`, once the copies run again and within three days of its beginning. It adds only what is not there yet, so it may
be run twice, but not while another copy runs:

```sql
-- BEGIN reads-fill
INSERT INTO krateo_security.krateo_security_reads
SELECT EventTime, Event, User, SignedInAs, QueryId, Kind, Statement, ResultRows, ReadRows, ErrorCode, UsedSettings, AsRun, Incomplete FROM krateo_security.v_security_read_log
WHERE EventDay >= today() - 4 AND (EventTime, QueryId, Event) NOT IN (SELECT EventTime, QueryId, toString(Event) FROM krateo_security.krateo_security_reads WHERE EventTime >= now() - INTERVAL 5 DAY)
-- END reads-fill
```

**Before ClickHouse is upgraded or restarted**, run this as `default`, so that the record is up to date:

```sql
-- BEGIN reads-before-restart
SYSTEM FLUSH LOGS;
SYSTEM REFRESH VIEW krateo_security.rv_security_reads;
SYSTEM WAIT VIEW krateo_security.rv_security_reads
-- END reads-before-restart
```

When a new version, or another expiry, changes the query log's table, ClickHouse gives the old one another name (`query_log_0`, `query_log_1`, ...) and begins an empty one. Look for one after each upgrade:
`SELECT name FROM system.tables WHERE database = 'system' AND name LIKE 'query\_log\_%'`. Copy it with this statement, which may be run twice as well:

```sql
-- BEGIN reads-fill-renamed
INSERT INTO krateo_security.krateo_security_reads
SELECT toTimeZone(event_time_microseconds, 'UTC'), toString(type), user, authenticated_user, query_id, query_kind, query, result_rows, read_rows, exception_code, CAST(Settings, 'Map(String, String)'), formatted_query,
    toUInt8((formatted_query = '' AND length(query) >= 100000) OR (query_kind IN ('Select', 'Insert') OR (query_kind = 'Create' AND match(query, '(?i)select|from')) OR hasAny(tables, ['krateo_security.krateo_security_logs', 'krateo_security.krateo_security_reads'])
        OR startsWith(user, 'security-read-') OR startsWith(authenticated_user, 'security-read-')) AND (position(query, '[HIDDEN]') > 0 OR position(formatted_query, '[HIDDEN]') > 0
        OR match(concat(query, ' ', formatted_query), '(?i)currentRequestURL|getClientHTTPHeader|query_id|queryid[[:space:]]*[(]|initial_?query_?(id|start)|getSetting|__getScalar')
        OR (type != 'ExceptionBeforeStart' AND formatted_query = '')
        OR arrayExists(t -> t NOT IN ('krateo_security.krateo_security_logs', 'krateo_security.krateo_security_reads'), tables)))
FROM system.<query_log_0>
WHERE event_date >= today() - 4 AND (event_time_microseconds, query_id, toString(type)) NOT IN (SELECT EventTime, QueryId, toString(Event) FROM krateo_security.krateo_security_reads WHERE EventTime >= now() - INTERVAL 5 DAY)
    AND NOT (user = 'chart_ddl' AND authenticated_user IN ('chart_ddl', '') AND query_kind = 'Select'
        AND NOT hasAny(tables, ['krateo_security.krateo_security_logs', 'krateo_security.krateo_security_reads']))
    AND NOT (user = 'hyperdx' AND authenticated_user IN ('hyperdx', '') AND query_kind = 'Select' AND notEmpty(tables) AND NOT hasAny(tables, ['krateo_security.krateo_security_logs', 'krateo_security.krateo_security_reads']))
    AND NOT (user = '' AND authenticated_user = '' AND match(log_comment, '^refresh of krateo_security[.]rv_security_(reads|reads_check|log_check)( |$)'))
    AND NOT (user = 'security_writer' AND query_kind IN ('Insert', 'AsyncInsertFlush'))
    AND (startsWith(user, 'security-read-') OR startsWith(authenticated_user, 'security-read-')
        OR query_kind IN ('Backup', 'Restore')
        OR (query_kind != 'Select' AND (has(tables, 'default.security_reads_check') OR position(query, 'security_reads_check') > 0))
        OR hasAny(tables, ['krateo_security.krateo_security_logs', 'krateo_security.krateo_security_reads'])
        OR multiSearchAny(query, ['krateo_security', 'security_log_reader', 'security_reads_reader', 'security-read-'])
        OR (user = 'default' AND match(query, '(?i)merge[[:space:]]*[(]')))
-- END reads-fill-renamed
```

### Scope of the record

- **What it contains.** The statements named under [Who read the table](#who-read-the-table), from the moment ClickHouse begins to process them. What was searched for, a person's name for example, is kept as long as the record.
- **Administration.** Statements that make or change a login, a view or one of the tables are recorded. Give the password of `default` to as few people as possible.
- **`default` and `backup`** are recorded by these names; the audit log of Kubernetes says who used them. People read the table with [a login of their own](#a-login-for-one-person). Reads of these two are marked `Incomplete`.
- **After an outage or a restart of ClickHouse,** compare the times in the check table, `default.security_reads_check`, with the time of the outage. More than six hours without a copy, and an older query log under another name after an upgrade, are copied by hand:
  [Copying a longer time by hand](#copying-a-longer-time-by-hand).
- **Rows marked `Incomplete`.** Ask the author of the statement. Review the rule for the mark with each upgrade of ClickHouse.
- **Disk.** The text of a statement is stored up to four times: at its start and at its end, as sent and as run. Look at the size of `krateo_security_reads` when the disk fills. When `sre-clickhouse-disk-headroom` fires, make room first, then check
  `default.security_reads_check`.
- **Backups and volumes:** protect them by the rights on the object store and the cluster.
- **ClickHouse keeps statements and error texts in its own tables too.** Give `error_log` and `opentelemetry_span_log` the same expiry as `query_log`: `ttl: "event_date + INTERVAL 3 DAY DELETE"` under
  `clickstack.clickhouse.cluster.spec.settings.extraConfig`, together with a planned restart.

### The rights it adds

| Login | Rights |
|---|---|
| `security_check` | sixteen columns of `system.query_log` (the text and the settings of the statements are among them), the state of the view that copies (`system.view_refreshes`), the server's counters (`system.events`), SELECT on the two narrow views, SELECT and INSERT on the record and on the check table. Localhost only, never logs in. |
| `chart_ddl` | CREATE on the six objects, DROP VIEW on the two narrow views, and what ClickHouse demands of whoever creates them: the same columns of the three system tables, SELECT and INSERT on the record and on the check table. |
| `backup` | BACKUP and SELECT on the record. |
| `hyperdx` | SELECT on the check table, for the two alerts. |
| `security_reader` | reads the check table only, in place of the table: people get a login of their own. |

**Switching it off**, in this order:

1. Remove the logins with one of the two roles. The list above names them; `DROP USER` and `KILL QUERY` are in [A login for one person](#a-login-for-one-person).
2. Take the two roles out of the values together with the switch, and the profile too. The chart refuses to render with the record off and a role still there.
3. When the users are reloaded, drop the views as `default`, in this order. The record and the check table stay:

```sql
-- BEGIN reads-drop-views
DROP VIEW IF EXISTS krateo_security.rv_security_reads SYNC;
DROP VIEW IF EXISTS krateo_security.rv_security_reads_check SYNC;
DROP VIEW IF EXISTS krateo_security.v_security_reads_check SYNC;
DROP VIEW IF EXISTS krateo_security.v_security_read_log SYNC
-- END reads-drop-views
```

`security_reader` then has its right on the table again. The rows of the record stay until they expire.

### Going back to an earlier version

An earlier version of this chart has no record of reads. With the record off, go back as from any other version. With the record on, switch it off on this version first, by the three steps above, and let that roll; then go back. An earlier
version does not render while the values hold the two roles: `helm` ends with `no template "krateo-observability.recordOfReads..."`, and the platform stays as it is. Then follow the three steps. Of the node agent
take `clickhouseErrorContainers` out of its values before you go back to a version before 0.1.78, which does not render with it either.

## A backup of the table

krateo-store-backup makes it with values alone: one more entry of its `sets`. Without `securityLogReads` leave the second table out, or the run fails with `table_missing`.

<!-- BEGIN backup-values -->
```yaml
sets:
  - name: security
    tables: [krateo_security.krateo_security_logs, krateo_security.krateo_security_reads]
    schedule: "40 1 * * *"
    mode: incremental
    fullEvery: 7d
    retentionDays: 35
    maxAge: 26h
```
<!-- END backup-values -->

- **Name the tables, not the database.** The login `backup` holds BACKUP and SELECT on the tables and on no view, so `databases: [krateo_security]` is refused. The views hold no rows; the schema applier makes them again.
- **Restoring needs another login.** `backup` cannot create or insert. An operator restores as `default`. The two computed columns are in the backup as they were stored. The logins of persons are not in it.
- **Into a new platform:** install the chart first, so that the schema applier has made the tables, the views and their definer, then follow "Restoring a backup made with a shorter
  retention period" in the README of krateo-store-backup for each of the two tables (hold merges and expiry, `create_table = 'must-exist'`). Its question about old dates does not fit the log table, which
  has a partition for each day and class; ask this one in its place, with the two periods of the table. `old_dates` must be 0:

```sql
-- BEGIN restore-check
SELECT countIf(delete_ttl_info_max < toDateTime(toDate(extract(partition, '[0-9]+-[0-9]+-[0-9]+'))) + toIntervalDay(if(position(partition, '\'B\'') > 0, 180, 732))) AS old_dates, count() AS parts
FROM system.parts WHERE database = 'krateo_security' AND table = 'krateo_security_logs' AND active AND rows > 0
-- END restore-check
```

- **How long a deleted row lives on.** A chain is one full backup and its incrementals, and is removed whole, 35 days after its newest backup. With a run a day and `fullEvery: 7d` the newest backup of a chain is
  at most 7 days younger than its full one, and removal comes with the next good run: **43 days after the row left the table** at most, as long as the full backups succeed. Counted from the row's own time, with one day for the
  partition: about 776 days for class A and the record, 224 for class B. With `mode: full` it is 36 days instead of 43, at the price of a whole copy every day. Object versions that the store keeps come on top.

## Another expiry

A table that exists is not altered, because a shorter period deletes rows. When its expiry is not the one in the values, the schema Job, and the CronJob once a
day, write one line that begins with `schema: WARN` and holds the statement to set it by hand. The word after `expiry` says what is wrong (`0.1.139`): `too short`, `too long`,
`not as expected` (another form) or `missing`. The first and the third set off the alert `sre-audit-retention-too-short`; for
the record of reads it is `sre-security-reads-expiry-too-short`, which reads the table itself and not the line.

## Switching it off

`securityLogs.enabled: false` makes nothing any more and removes nothing: the table, its rows and the check view stay, and the rows expire as before. To remove
them, an operator drops the check view, the two narrow views, then the tables, then the database.

## Going back to a release before 0.1.134

The login `security_check` leaves with the release, and the check view that runs as it stays in the database: every run then fails, which adds an error to
ClickHouse's log and to `system.errors` and changes no data. While `securityLogs` was never on, there is no such view and nothing to do. Otherwise an operator removes
the three views, the refreshable one first. The table, its rows and the check table stay:

```sql
DROP VIEW IF EXISTS krateo_security.rv_security_log_check SYNC;
DROP VIEW IF EXISTS krateo_security.v_security_rows SYNC;
DROP VIEW IF EXISTS krateo_security.v_otel_rows SYNC;
```

Back on 0.1.134 or later with `securityLogs.enabled: true`, the schema applier makes the views again over the same rows. Nothing writes into the table in between.

## Tests

`tests/security-log-collector-docker.py` (the job `security-logs` of the `check-otlp-log-routing` workflow) runs the rendered collector against the store's schema and logins: the classes, a marker in every field that
is left out, the masks, sign-ins on a real Keycloak, an outage, a killed collector, a restart of ClickHouse with `sre-collector-losing-data`, damaged queue files, a stop while the
table refuses, a table that refuses or is missing, and the bytes of a row. `tests/security-log-collector-render.py` is a static check.

`tests/security-log-reads-docker.py` (a step of the `check-billing-views` workflow) runs the record of reads and the backup set of this page on ClickHouse 26.10.3.7: logins made with the statements above, the settings of a login, its
end, a restart, and a restore into an empty server and into a new platform.

`tests/security-log-table-docker.py` (a step of the `check-billing-views` workflow) runs the chart's schema on ClickHouse 26.10.3.7 and tries every login against the
table, the two classes, their expiry, the check with the definer's real rights and a source that never wrote, what its read of `otel_logs` costs, a second run without DDL, and switching it off. `SECURITY_LOG_REPLICATED=1` makes
`default` a Replicated database first. `tests/clickstack-upgrade-kind.py` names the one restart as the change `security-log-table`.
