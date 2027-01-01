---
type: Configuration
title: The Audit page's prepared table
description: A narrow copy of krateo_audit that the portal's Audit page reads, kept current by two refreshable views, with a view that switches by itself, three alerts and a way back.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [audit, clickhouse, schema, alerts]
timestamp: 2026-12-25T00:00:00Z
---

# The Audit page's prepared table

`krateo_audit` holds every audit record with all its attributes in maps. The Audit page needs about forty of them, for a range of up to thirty
days, for several people at once. Since 0.1.129 the schema applier also makes a narrow copy,
about a tenth of the size, and a view that the page reads.

The table is a **copy**. `krateo_audit` is not changed by this. The audit log stays `krateo_audit`, and the page can read it again at any time, whatever state the table is in.

## What is made

All of it in the database `default`, by the schema Job and CronJob (`templates/clickhouse-schema.yaml`), with `auditPage.enabled` (default true).

| Object | What it is |
|---|---|
| `krateo_audit_page_data` | the copy: `Timestamp`, `ScopeName`, `TraceId`, the 41 columns the page's statements read (named `c_<name>`), and `c_hash` / `c_rn`, a row's identity (so that identical records without a request id keep distinct rows). Partitioned by day. TTL `auditPage.depthDays` + 2 days. |
| `krateo_audit_page` | the view the page reads. `DEFINER = page_view`, so the portal's login needs no right on the table behind it. It reads `krateo_audit` until the table is complete and checked, then the table. Over the table it names columns only, see [What a question reads](#what-a-question-reads). |
| `page_check` | one row per day and per check: the rows of the source, the rows of the table, the difference. TTL 3 days. |
| `rv_page` | refreshable materialized view (`REFRESH EVERY auditPage.refreshSeconds SECOND APPEND`, definer `page_feed`): copies what is new, and heals a day that has differed in three checks in a row (a late record). |
| `rv_check` | refreshable materialized view (same interval, definer `page_feed`): counts the rows per day of the last eight days in the source and in the table, leaving out records younger than two minutes, into `page_check`. |

**Records that could not be sent.** A record with the action `audit.gap` says how many audit records a program could not send, since when and why. The table keeps these four values together
(since 0.1.138), as a JSON list of texts in `c_changed_fields`, which such a record never uses: the number, the first and the last time (Unix time in nanoseconds) and the reason. So the table keeps its columns, an
existing table needs no change and `page_ddl` no further right, and an older version of the chart can still fill it. The view gives the column as it is, and whoever reads it takes the list apart:

```sql
SELECT Timestamp, JSONExtractString(c_changed_fields, 1) AS gap_count, JSONExtractString(c_changed_fields, 2) AS gap_first,
       JSONExtractString(c_changed_fields, 3) AS gap_last, JSONExtractString(c_changed_fields, 4) AS gap_reason
FROM krateo_audit_page WHERE c_action = 'audit.gap' AND Timestamp >= now() - INTERVAL 1 DAY
```

A page must not show that list as the changed fields of a gap record. A gap record copied before 0.1.138 has an empty text there until its day leaves the table; `krateo_audit` has its values.
From 0.1.138 to 0.1.142 the view had four columns of its own for them (`c_gap_count`, `c_gap_first`, `c_gap_last`, `c_gap_reason`) and an empty `c_changed_fields`. 0.1.143 takes the four columns out, because
with them every question read the whole table. Where the view still reads `krateo_audit` when the chart is updated (the first fill is not finished), this happens with the switch to the table.

## What a question reads

A question about the last day should read the last day. With `SQL SECURITY DEFINER`, ClickHouse 26.10 hands the reader's time range on to the table behind a view only if the view does nothing but name columns. One
computed column, a constant, a `WHERE`, `SETTINGS`, `ORDER BY` or `LIMIT` in the view, and every question reads the whole table (`EXPLAIN` shows `ReadFromSealedView`). On 3 million records of 35 days an
administrator's opening of the page with a range of 24 hours cost 18.3 CPU seconds with the view of 0.1.142, 6.4 on `krateo_audit` itself and 2.1 with a view of columns only. So:

- what has to be computed is computed by the reader, never in this view;
- while the view reads `krateo_audit` (the first fill, or `auditPage.read: source`) it has to take its columns out of a map, and every question reads all of `krateo_audit`: 69 CPU seconds in the same measurement, and more with
  every month kept;
- the view has no `ServiceName`, because the table has none. `ScopeName` names the program that wrote the record.

The copy is a refresh, never part of an insert into `krateo_audit`: a broken table, a dropped target or a poison record can only make the page stale. An
audit insert is not slowed, refused or written twice because of it.

## The order of the steps, and why

1. the table and `page_check` (login `page_ddl`);
2. the view, over `krateo_audit`: from here the page's statements work;
3. the newest nine days are filled, one INSERT per day, newest first. A row already in the table is not copied again, so a repeat is harmless. This runs
   only while `rv_page` does not exist: afterwards the refresh heals those days itself and a second writer would copy rows twice;
4. `rv_page` and `rv_check` are created, only when step 3 left no differing day, so `page_check` shows real differences from its first row and the alerts
   are quiet during the roll;
5. the older days, from nine days back to `auditPage.depthDays`, one INSERT per day. The refresh does not write those days (see "Who writes which day");
6. the switch: `CREATE OR REPLACE VIEW krateo_audit_page ... FROM krateo_audit_page_data`, atomic. With `auditPage.read: auto` only when every day is filled,
   both refreshable views exist and the newest three checks show no difference.
7. the report (CronJob runs only): a day whose table holds more rows than the audit log. It changes nothing. The run ends red with the day, both numbers and the
   name of the runbook (see `sre-audit-page-table-doubled`), after every other step has run; the whole `auditPage.depthDays` is looked at, not only the newest eight
   days. The install/upgrade Job does not look at it (`SCHEMA_RUN` is `job` there, `cronjob` in the CronJob's pod).

Every step has a guard (a SELECT that says whether it still has to run), so a run against a complete schema issues no DDL. The CronJob repeats the run, so a
stopped fill resumes by itself and the switch happens by itself, at most one schedule interval after the table is complete. After the days of its list are filled, a run
asks the guard again and fills what differs by then: records that arrived meanwhile, or that have turned two minutes old, would otherwise hold back the creation of
`rv_page` until the next run. The last line of a run's log counts what it leaves open: `not finished` (days that still differ after two passes over the same list, or five
passes in all), `not yet` (a view whose condition does not hold, normal for the switch in the first run) and `left to another run`. These are not failures. A fill that times out is not
repeated within the same run (the server may still be running it); the statements are idempotent and the next run starts from the days that still differ.

### Two runs at the same time

The Job of an install or upgrade and the CronJob can run at the same moment (`concurrencyPolicy: Forbid` only keeps the CronJob from overlapping itself). The
INSERTs of steps 3 and 5 and the creation of `rv_page` therefore carry one fixed query id, `krateo-audit-page-fill`. ClickHouse refuses a second query with the id
of a query that is still running (`Code: 216`), so it runs one of these statements at a time, and each INSERT compares with a table that already holds everything the
one before it wrote. The recent fill also looks for `rv_page` in the statement itself, because a run may have asked its guard before another run created the view.

Since `0.1.140` every other step of the schema that changes something carries an id too, `krateo-schema-change`, shared by all of them: see
[configuration](configuration.md), "The ClickHouse schema".

A run that is refused waits five seconds and asks the step's guard again: what the other run has filled meanwhile is no longer in its list. After 600 seconds of
waiting in all it leaves the step to the other run, says so in its log and ends green; the next run of the CronJob looks again. The id needs no release and no expiry
time: it is free when the query has ended, also when the client or the pod that sent it is gone. It needs no table and no right either. It holds on one ClickHouse
server, as the table does (a plain `MergeTree`, also where the database `default` is Replicated).

### Who writes which day

Every day of the table has one writer at a time. The limits are set in one place (`templates/clickhouse-schema.yaml`); days and hours are those of the server's clock.

| Days | Writer |
|---|---|
| today and the eight days before, while `rv_page` does not exist | the fill of step 3 (one statement at a time, see the query id above) |
| the same days, once `rv_page` exists | the refresh (`rv_page`) |
| nine days back and older, down to `auditPage.depthDays` | the fill of step 5 |

A day passes from the refresh to the fill like this. At 23:00, one hour before it becomes nine days old, `rv_page` and `rv_check` let go of it: a refresh that starts
from then on does not touch it, and one that started before has the hour to end. From midnight on it belongs to the fill, and the next run of the CronJob (at most 15
minutes later) copies whatever the table lacks of it. In the hour between nobody writes the day: a record that arrives eight days late in that hour is in `krateo_audit`,
is not counted by the check, and reaches the table with that run. The check and the refresh use the same limit, so a day in that hour raises no alert.

After a pause of more than nine days the same rule holds: the fill completes the days up to the pause, and the refresh goes on with the first new record.
The hour is enough because the server stops a refresh of `rv_page` after 30 minutes (`max_execution_time` in the view); the next refresh copies what is still missing.
The fill never copies a day again: its INSERT takes only the records whose pair of content hash and number (`c_hash`, `c_rn`) the table does not hold for that day.
Between 23:00 and midnight a run that has not yet switched the page's view to the table can end with `not yet 1` because of such a late record. That is not an error: the
first run after midnight fills the day and goes on.
A day that holds rows twice for any reason is named by the CronJob's report, see above.

A server restarted onto an empty volume starts again at step 1 and the view returns to `krateo_audit`: the page never reads an empty table.

Records younger than two minutes do not count as a difference and a fill does not wait for them: `rv_page` brings them with its first refresh.

While the view reads `krateo_audit`, records that are identical in all their values and in the nanosecond, with no request id, have the same row identity and
`c_rn = 0`: the page cannot tell them apart. The table numbers them.

## Values

| Value | Default | Meaning |
|---|---|---|
| `auditPage.enabled` | `true` | `false`: the applier makes none of it and removes the three views (since 0.1.134); the two tables stay. Needs `schemaApplier.enabled`. See "The way back". |
| `auditPage.read` | `auto` | `auto`: switch when the table is complete and checked. `source`: the view reads `krateo_audit`, at the cost described under [What a question reads](#what-a-question-reads); not a way back for a page. `table`: switch as soon as the table is complete, without the checks (tests). |
| `auditPage.depthDays` | `35` | how many days back the table is filled: the page's longest range (30) plus five. |
| `auditPage.refreshSeconds` | `30` | how often the two views run. The alerts' times scale with it (ten runs). |
| `auditPage.firstFillMinutes` | `60` | how long an empty `page_check` stays quiet in `sre-audit-page-check-stopped`, counted from the creation of the table: the first fill takes this long at most. |

## Logins and rights

One roll of ClickHouse (four new password variables with the read-only comparer login that rides the same release: `page_ddl`, `page_feed`, `page_view`, `audit_comparer`). The four logins and their Secrets exist also with `auditPage.enabled: false`, because they are part of the ClickHouse spec, not of the page's objects. All grants are one statement per login, by table name, with no wildcard and no grant option.

| Login | Rights |
|---|---|
| `page_ddl` | the schema Job's second login, for the page's steps only: SELECT on `krateo_audit`; SELECT, INSERT and CREATE TABLE on the table and `page_check`; CREATE VIEW, ALTER VIEW MODIFY QUERY and ALTER MODIFY COMMENT on the three views, ALTER VIEW MODIFY REFRESH on the two refreshable views; DROP VIEW on `krateo_audit_page` (ClickHouse demands it for `CREATE OR REPLACE VIEW`, the atomic switch of the view's definition) and, since 0.1.134, on the two refreshable views (for `auditPage.enabled: false`); SET DEFINER on `page_feed` and `page_view`. No DROP on any other object, no TRUNCATE, ALTER DELETE or UPDATE; nothing on `system`. If the view were ever dropped, the page's statements fail until the next run of the schema CronJob (at most 15 minutes), which creates the view again over `krateo_audit` and, when the table is complete and checked, switches it back. |
| `page_feed` | the definer of `rv_page` and `rv_check`: SELECT on `krateo_audit`; SELECT and INSERT on the table and `page_check`. Localhost only, never logs in. |
| `page_view` | the definer of the view: SELECT on `krateo_audit` and the table. Localhost only, never logs in. |
| `chart_ddl` | unchanged: it still has no right on `krateo_audit` other than CREATE TABLE. |
| `snowplow_reader` | gains SELECT on `krateo_audit_page` and `page_check` (the page's "as of" line). SELECT on `krateo_audit` stays: it is the portal's way back. |
| `hyperdx` | gains SELECT on `page_check`, for the three alerts. |

## Alerts

All three read `page_check` only, return one row whichever state the table is in, and set `maintenancePolicy: Ignore`. They render with the page (gate `auditPage`).

Like the other alerts that gate on a table or a counter (the maintenance-window reminder, the collectors' counter alerts), each is a log alert: HyperDX counts the log rows of the container-log source while the gate over `page_check` holds, so the three carry `signal: containerLogs` and are not rendered where `defaultAlerts.containerLogs` is false (a collector that collects no container logs has no such rows and the alert could only be blind). Before an incident of these alerts closes, container-log rows must be present in the judged window, which on a platform that collects them always holds.

| Alert | Fires when |
|---|---|
| `sre-audit-page-table-behind` | a day differs between the source and the table in each of the newest ten checks. A stopped refresh makes the difference grow, so this also covers a stopped `rv_page`. Healing of a late record needs about three checks, so ten leave room. |
| `sre-audit-page-table-doubled` | in a check of the last ten intervals the table holds more rows than the source for some day. Nothing heals this. |
| `sre-audit-page-check-stopped` | the newest check is older than ten intervals, or there is none and the table is older than `auditPage.firstFillMinutes`. |

Never repair a difference by deleting rows from `krateo_audit`, and never rebuild a day before the comparison. A day is rebuilt only if rows were copied twice (`count()` is higher than `uniqExact((c_hash, c_rn))` by exactly the difference) and a comparison of
krateo-audit-worm that ran after the alert fired covers the whole day and says `ok` with 0 acknowledged and 0 skipped. The slice `k/n` that belongs to a day is the one with `k = toUInt32(toDate('<day>')) % n`; `fast` and `full` cover every hour of their range. Otherwise change neither table. The rebuild touches only the table: stop `rv_page` (`SYSTEM STOP VIEW`), drop the day's partition of
`krateo_audit_page_data`, start the view again; the refresh compares whole days that differ and copies the day back. A day older than the newest nine is filled by the
next run of the schema CronJob.

## The way back, piece by piece

Each alone; `krateo_audit` is not changed by any of them.

- the page reads `krateo_audit` itself instead of the view. This is the way back for a page that reads the view, and a change of the page, not of this chart: the columns are keys of the map `LogAttributes` there, and its login has
  the right (`snowplow_reader` keeps SELECT on `krateo_audit`);
- `auditPage.read: source` is **not** that way back. The schema Job puts the view back over `krateo_audit` and the answers are right, but every question then reads all of `krateo_audit` whatever its time range, see
  [What a question reads](#what-a-question-reads). Use it only to compare answers, or for a short time on a small audit log;
- stop the feed: `SYSTEM STOP VIEW rv_page` and `rv_check`, as an operator (`page_ddl` has no right to). The first two alerts fire, and the view goes stale: let the page read `krateo_audit` first;
- remove the three views: `auditPage.enabled: false` (since 0.1.134). The schema Job drops `rv_page`, `rv_check` and `krateo_audit_page`, the refreshable ones first. **Whatever
  reads `krateo_audit_page` must read `krateo_audit` before**, or its statements fail. `krateo_audit_page_data`, `page_check` and `krateo_audit` stay as they are, and
  `auditPage.enabled: true` makes the views again and fills what is missing;
- remove the two tables as well: the step before, then DROP by an operator. `helm uninstall` does not remove the objects (they are made by SQL, not by
  the manifest); a reinstall finds them in place.

## Tests

`tests/audit-page-table-docker.py` (a step of the `check-billing-views` workflow) renders the chart, runs its schema on ClickHouse 26.10.3.7 and proves: the
fill and the switch, equality with the source row for row, a late and a new record, no DDL on a complete schema, the way back and forth, that a question about 24 hours reads few of the table's
blocks (and does not with the view of 0.1.142), the rights, and
the three alerts as rendered, healthy and broken. With `AUDIT_PAGE_CONCURRENT=K` it proves instead that overlapping runs leave no row twice, each case with a control
without the query id that does; `AUDIT_PAGE_REPLICATED=1` makes `default` a Replicated database for either. `tests/clickstack-upgrade-kind.py` names the one roll as the change `audit-page-table`.
