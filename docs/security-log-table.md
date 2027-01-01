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
| `global.otelRetention.securityLogOrdinaryDays` | `366` | how long rows of class B are kept. Not longer than `securityLogDays`: the chart refuses to render. |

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
| `security_reader` | SELECT on the table, in a read-only profile. No program of this chart uses it. |
| `security_check` | the definer of the check view: the columns `Timestamp` and `Source` of the table, four columns of `otel_logs`, the two narrow views, SELECT and INSERT on the check table. Localhost only, never logs in. |
| `chart_ddl` | gains CREATE on these objects, and what ClickHouse demands of whoever creates the views: the same columns to read, which include the text (`Body`) of `otel_logs` because `excludeText` compares it. It cannot read a text of the security table, change it or drop it. |
| `backup` | gains BACKUP and SELECT on the table. |
| `hyperdx` | gains SELECT on the check table. |

ClickHouse demands SELECT on a whole table of whoever creates a materialized view over it; column rights are enough for a plain view. So the check reads the two
narrow views, and no login needs the whole table. `v_otel_rows` carries the setting `optimize_functions_to_subcolumns = 0`, which keeps its query to the granted
columns. It holds the rows of the last 80 minutes only (since 0.1.143): ClickHouse does not hand the check's own time range on to the table behind a view that computes a column or has a setting, so each check
read all of `otel_logs` before. The check asks for the time from 70 to 10 minutes ago. In an `otel_logs` that is partitioned and ordered by `TimestampTime` (made by an old collector), that condition skips little, and the check still reads most of it.

No other login of the chart reads the table. `default`, when it is open, reads everything (`global.clickhouseDefaultUser`).

## Another expiry

A table that exists is not altered, because a shorter period deletes rows. When its expiry is not the one in the values, the schema Job, and the CronJob once a
day, write one line that begins with `schema: WARN` and holds the statement to set it by hand. The word after `expiry` says what is wrong (`0.1.139`): `too short`, `too long`,
`not as expected` (another form) or `missing`. The first and the third set off the alert `sre-audit-retention-too-short`.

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

`tests/security-log-table-docker.py` (a step of the `check-billing-views` workflow) runs the chart's schema on ClickHouse 26.10.3.7 and tries every login against the
table, the two classes, their expiry, the check with the definer's real rights and a source that never wrote, what its read of `otel_logs` costs, a second run without DDL, and switching it off. `SECURITY_LOG_REPLICATED=1` makes
`default` a Replicated database first. `tests/clickstack-upgrade-kind.py` names the one restart as the change `security-log-table`.
