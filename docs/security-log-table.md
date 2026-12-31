---
type: Configuration
title: A table of its own for security logs
description: An optional ClickHouse table for security logs with its own database, logins and expiry, made by the schema applier, and a check that writes one row per expected source.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [security, logs, clickhouse, schema]
timestamp: 2026-12-26T00:00:00Z
---

# A table of its own for security logs

Since 0.1.134 the schema applier can make a table for security logs, beside `otel_logs`, with its own logins and its own expiry. It is **off by
default** (`securityLogs.enabled: false`), and nothing in this chart writes into it: a collector does, as the login `security_writer`.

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
columns.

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

`tests/security-log-table-docker.py` (a step of the `check-billing-views` workflow) runs the chart's schema on ClickHouse 26.10.3.7 and tries every login against the
table, the two classes, their expiry, the check with the definer's real rights and a source that never wrote, what its read of `otel_logs` costs, a second run without DDL, and switching it off. `SECURITY_LOG_REPLICATED=1` makes
`default` a Replicated database first. `tests/clickstack-upgrade-kind.py` names the one restart as the change `security-log-table`.
