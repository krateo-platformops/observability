---
type: Configuration
title: The Audit page's prepared table
description: A narrow copy of krateo_audit that the portal's Audit page reads, kept current by two refreshable views, with a view that switches by itself, a view that says from when the copy is complete, three alerts and a way back.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [audit, clickhouse, schema, alerts]
timestamp: 2027-01-02T00:00:00Z
---

# The Audit page's prepared table

`krateo_audit` holds every audit record with all its attributes in maps. The Audit page needs about forty of them, for a range of up to thirty
days, for several people at once. Since 0.1.129 the schema applier also makes a narrow copy,
about a tenth of the size, and a view that the page reads. 0.1.145 adds 24 columns and 0.1.146 six more, in a second table: see [The two tables](#the-two-tables).

The table is a **copy**. `krateo_audit` is not changed by this. The audit log stays `krateo_audit`, and the page can read it again at any time, whatever state the table is in.

## What is made

All of it in the database `default`, by the schema Job and CronJob (`templates/clickhouse-schema.yaml`), with `auditPage.enabled` (default true).

| Object | What it is |
|---|---|
| `krateo_audit_page_data_3` | the copy: `Timestamp`, `ScopeName`, `TraceId`, the 71 columns the page's statements read (named `c_<name>`), and `c_hash` / `c_rn`, a row's identity (so that identical records without a request id keep distinct rows). `c_hash` covers every other column, so it also shows whether a row holds what was copied. Partitioned by day. TTL `auditPage.depthDays` + 2 days. |
| `krateo_audit_page` | the view the page reads. `DEFINER = page_view`, so the portal's login needs no right on the table behind it. It reads `krateo_audit` until the table is complete and checked, then the table. Over the table it names columns only, see [What a question reads](#what-a-question-reads). |
| `krateo_audit_page_state` | one row that tells a reader which of the two to ask (since 0.1.145), see [Which of the two a reader asks](#which-of-the-two-a-reader-asks). `DEFINER = page_view`. |
| `page_check_3` | one row per day and per check: the rows of the source, the rows of the table, the difference. TTL 3 days. |
| `rv_page_3` | refreshable materialized view (`REFRESH EVERY auditPage.refreshSeconds SECOND`, half an interval after the full one, `APPEND`, definer `page_feed`): copies what is new, and heals a day that has differed in three checks in a row (a late record). |
| `rv_check_3` | refreshable materialized view (same interval, definer `page_feed`): counts the rows per day of today and the eight days before, each day from its first moment, in the source and in the table, leaving out records younger than two minutes, into `page_check_3`. |

**The columns in one place.** `charts/krateo-observability/files/audit-page-table.yaml` has the order key, the indexes and the list of columns: name, type, the expression in `krateo_audit`, and the number of `columns_version` from which the view
offers it. The table, both fills, the refresh, the two views and the state are made of that list. An existing table is not altered: a changed key, index or column needs a table with another name.

**The 24 columns of 0.1.145** (`columns_version` 2):

| Column | What it holds: the attribute of this name in `krateo_audit`, with `krateo.audit.` before it |
|---|---|
| `c_access_basis` | `access.basis` |
| `c_access_recipients` | `access.recipients` |
| `c_access_recipients_before` | `access.recipients_before` |
| `c_access_recipients_before_count` | `access.recipients_before_count` |
| `c_access_recipients_count` | `access.recipients_count` |
| `c_access_role_kind` | `access.role_kind` |
| `c_access_role_name` | `access.role_name` |
| `c_access_rules_added_count` | `access.rules_added_count` |
| `c_access_rules_removed_count` | `access.rules_removed_count` |
| `c_account_groups` | `account.groups` |
| `c_account_groups_before` | `account.groups_before` |
| `c_account_groups_before_count` | `account.groups_before_count` |
| `c_account_groups_count` | `account.groups_count` |
| `c_acted_by_name` | `acted_by.name` |
| `c_acted_by_program` | `acted_by.program` |
| `c_actor_class` | `actor_class` |
| `c_approval_state` | `approval.state` |
| `c_decision` | `decision` |
| `c_grant_expires_at` | `grant.expires_at` |
| `c_grant_not_before` | `grant.not_before` |
| `c_grant_scope` | `grant.scope` |
| `c_grant_scope_name` | `grant.scope_name` |
| `c_grant_target_namespace` | `grant.target_namespace` |
| `c_decision_text` | the record's text (`Body`), if it is `access request approved` or `access request rejected`; otherwise empty |

**The six columns of 0.1.146** (`columns_version` 3). Each is a raw fact of the record; who acted is for the reader to decide. Names of attributes without `krateo.audit.`, except `user.id`, which is the whole name:

| Column | What it holds |
|---|---|
| `c_idp_impersonated` | `1` if the record has any attribute whose name begins with `identity_provider.impersonator.`, also one with an empty value; otherwise empty |
| `c_idp_impersonator_name` | the attribute `identity_provider.impersonator.name` |
| `c_idp_impersonator_id` | the attribute `identity_provider.impersonator.id` |
| `c_user_id` | the attribute `user.id` |
| `c_decision_reason` | the attribute `decision_reason` |
| `c_idp_resource_path` | the attribute `identity_provider.resource_path` |

## The two tables

Up to 0.1.144 the table was `krateo_audit_page_data`, with `page_check`, `rv_page` and `rv_check` (the older set). From 0.1.146 on it is `krateo_audit_page_data_3`, with `page_check_3`, `rv_page_3` and `rv_check_3` (the second set).
A new installation has the second set only. 0.1.145 alone has a set of its own, the same names with `_2`: see [From 0.1.145](#from-01145).

On an update the schema Job fills the second table beside the older one. Until every day of it is filled and checked, `krateo_audit_page` reads the older table as before and has the older columns. Then one statement changes the view, and
with it what `krateo_audit_page_state` says. A question for a new column fails until then; it never returns an empty value in its place.

While the page reads the older table, the schema CronJob goes on filling its older days. `rv_page` and `rv_check` run on, also after the switch, so that an earlier version of the chart finds its table current. This costs a second refresh and the
disk of a second table: about as much as the first takes, a little more with the new columns filled. Merges need room too. Before the update, twice the size of the older table plus 3 GiB should be free. Without an older table, count a
tenth of the last 36 days of `krateo_audit` as its size. The size of the older table and the free space:

```sql
SELECT table, formatReadableSize(sum(bytes_on_disk)) FROM system.parts WHERE active AND database = 'default' AND table LIKE 'krateo_audit_page_data%' GROUP BY table
SELECT name, formatReadableSize(free_space) FROM system.disks
```

If the disk is short all the same, the second table stops before `krateo_audit` does: see [Memory and disk](#memory-and-disk).

The alerts and the CronJob's reports look at the second set.

### From 0.1.145

0.1.145 keeps its 24 columns in `krateo_audit_page_data_2`, with `page_check_2`, `rv_page_2` and `rv_check_2`. This version does not read or fill them, and none of its logins has a right on them. The schema Job fills `krateo_audit_page_data_3` from
`krateo_audit`, as on a new installation. From the moment the server has loaded this version's users until the switch, every question to `krateo_audit_page` fails (error 497) where the view reads the table of 0.1.145, and `krateo_audit_page_state`
fails too or says "not complete": a reader that keeps [the rule](#which-of-the-two-a-reader-asks) asks `krateo_audit` and has every record. To keep the view answering meanwhile set `auditPage.read: source` on 0.1.145 first and
wait for its schema Job; the view then reads `krateo_audit` until the switch, at the cost described under [What a question reads](#what-a-question-reads). Where 0.1.145 had not made its own switch yet, the view goes on answering from what it
reads, and the state says "not complete" or speaks of the older table.

Count the disk of one more table for the time until the four objects are removed.

### Removing the older table

The chart never removes it. A person does, when no way back to 0.1.144 or earlier is wanted any more. Before that, both lines must be `1`:

```sql
SELECT position(create_table_query, 'krateo_audit_page_data_3') > 0 FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page'
SELECT match(create_table_query, 'default\\.page_check( |\\))') = 0 FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page_state'
```

The second one is `1` from the run of the schema that made the switch. Then, as an operator, in this order:

```sql
DROP VIEW IF EXISTS default.rv_page SYNC;
DROP VIEW IF EXISTS default.rv_check SYNC;
DROP TABLE IF EXISTS default.krateo_audit_page_data SYNC;
DROP TABLE IF EXISTS default.page_check SYNC;
```

`krateo_audit` is not touched, and nothing makes the four objects again.

### Removing the objects of 0.1.145

Only where 0.1.145 has run. The chart never removes them, `auditPage.enabled: false` does not either, and the two refreshable views go on trying: each refresh ends with an error and copies nothing. When no way back to 0.1.145 is wanted any more, this must be `1`:

```sql
SELECT position(create_table_query, 'krateo_audit_page_data_3') > 0 FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_page'
```

Then, as an operator, in this order:

```sql
DROP VIEW IF EXISTS default.rv_page_2 SYNC;
DROP VIEW IF EXISTS default.rv_check_2 SYNC;
DROP TABLE IF EXISTS default.krateo_audit_page_data_2 SYNC;
DROP TABLE IF EXISTS default.page_check_2 SYNC;
```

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
audit insert is not refused or written twice because of it. The two share the server's memory and disk, which is why the copy has limits:

### Memory and disk

| Limit | Where | What happens at the limit |
|---|---|---|
| 2 GiB of memory (`max_memory_usage`) | each fill of a day, each refresh of `rv_page_3` | the statement ends with error 241; what it has written stays, and the next refresh or the next run tries again. A sort of more than 512 MiB goes on on the disk first. If one day alone needs more than 2 GiB, each try ends the same way: the refresh then copies nothing, or the fill goes no further back than that day. No value changes the limit |
| 3 GiB of free disk (`min_free_disk_bytes_to_perform_insert`) | inserts into `krateo_audit_page_data_3`; a sort on the disk keeps the same room free | the insert ends with error 243. `krateo_audit` has no such limit and goes on. It is the number at which `sre-clickhouse-disk-headroom` fires |

In both cases the table lacks records. `krateo_audit_page_state` moves `complete_from` behind them with the next check. For the newest nine days `sre-audit-page-table-behind` fires after ten checks; for older days, and before the two views exist, the sign is the run of
the schema: a fill that ends in this way leaves it red (`sre-job-failed`), after twelve tries of about eight minutes together, and the state stays "not complete" until every older day is equal. `rv_page_3` runs half an interval after `rv_page` of the older set, so the two do not begin to heal the same day at the same moment; a healing that takes longer than half an interval
still overlaps with the other.

## Which of the two a reader asks

The table holds the last `auditPage.depthDays` days, and less than that while it is being filled. `krateo_audit` holds everything. Since 0.1.145 the view `krateo_audit_page_state` says what can be asked of
`krateo_audit_page` now. It always has one row:

| Column | Type | Meaning |
|---|---|---|
| `reads_table` | `UInt8` | `1`: `krateo_audit_page` reads a prepared table, the second one or, until the switch, the older one. `0`: it reads `krateo_audit`, or it is not there. |
| `complete_from` | `DateTime64(9, 'UTC')` | from this moment on that table holds every record that `krateo_audit` holds. `2200-01-01 00:00:00` means: not complete, also always when `reads_table` is `0`. |
| `columns_version` | `UInt16` | which set of columns `krateo_audit_page` offers, by its definition in the database. `1`: 46 columns (`Timestamp`, `ScopeName`, `TraceId` and the `c_` columns), those of 0.1.143 and 0.1.144. `2`: these and [the 24 of 0.1.145](#what-is-made), the view of 0.1.145. `3`: these and [the six of 0.1.146](#what-is-made). `0`: the view is missing, or its set has no number here. A number keeps its meaning, and a higher one has all columns of the lower ones. |

**The rule.** Read the state for each question, then:

- ask `krateo_audit_page` only if `reads_table` is `1` **and** the start of the period is not before `complete_from` **and** `columns_version` is at least the number that the question
  needs: `3` for the six columns of 0.1.146, `2` for the 24 of 0.1.145. `1` is the older table during an update: ask `krateo_audit` then;
- otherwise ask `krateo_audit`. Also when the state is missing or cannot be read, and when the question to `krateo_audit_page` fails.

```sql
SELECT reads_table, complete_from, columns_version FROM krateo_audit_page_state
```

An empty answer from `krateo_audit_page` means "no records" only under this rule. Without it, it can mean that the table does not reach that far.

`complete_from` is the start of a day by the server's clock, given in UTC. Ask without a `session_timezone` of your own, because the days would then be other ones. It is the latest of these:

- the day `auditPage.depthDays` back, or two days before the table drops a day, whichever is later. The table keeps the expiry it was made with: a larger `depthDays` reaches further back only after the table is made anew;
- the day after the newest day older than eight days that has no row in the table. A day without any audit record looks the same: a period that starts before it is then read from `krateo_audit`, until that day is older
  than the table. So on a new audit log it is the first day with records, or eight days back where that is earlier;
- the day after the newest day whose last check found a difference, in either direction, or of which the table now holds fewer rows than that check counted. If that day is today, `complete_from` is tomorrow: no period qualifies.
  The check stops counting a day at the midnight that makes it nine days old, and its last result holds for two hours more. So after a difference shortly before that midnight, `complete_from` can stay after that day until two hours later, although the day
  is filled by then.

It is "not complete" when the newest check is older than three intervals, at least one minute (also when the audit log has had no record for eight days), when the table's expiry cannot be read, and while an older day is being filled.

**Why it follows the switch.** `reads_table` and `columns_version` are not stored: the state looks at the definition of `krateo_audit_page` each time. Its second text, the one that can name a day, is made before the switch and says "not complete"
until then, so the one statement of the switch changes all three values together. While the page reads the older table, the state has a third text that looks at both tables and speaks of the one the view names: during an update it
says `1`, the day from which the older table is complete, and columns `1`; after the switch `1`, the day of the second table, and `3`. It speaks of these two tables only: while the view names the one of 0.1.145 it says "not complete". The state has more than one text, because a day that is being filled holds rows but not all of them: a run of the schema Job puts the first text back
(always "not complete") before it fills an older day, and the second one again when every older day is equal. The state reads the days of the table, its check table and `system.tables`, never `krateo_audit`.

**When the two can disagree for a moment.**

| What happens | What a reader gets |
|---|---|
| the view is switched, switched back or removed between the two questions | the right records: a view switched back reads `krateo_audit`, a missing one fails and the rule asks `krateo_audit` |
| the view is switched from the older table to the second one between the two questions | the right records: the second table has all columns of the older one and the same days |
| an earlier version of the chart comes back between the two questions | the question fails, and the rule asks `krateo_audit`: see [the way back](#the-way-back-piece-by-piece) |
| midnight passes between the two questions | the right records: a day is dropped two days after `complete_from` has left it |
| a record arrives late for today or one of the eight days before, at any time of that day | it is missing in `krateo_audit_page` until the next check sees it (`auditPage.refreshSeconds`; if the checks have just stopped, three intervals at most); then `complete_from` is after that day until the record is copied: by the refresh, or, for the oldest of these days between 23:00 and midnight, by the first run of the schema CronJob after midnight |
| rows are in the table twice, on one of these days | the same: until the next check, then `complete_from` is after that day until a person has repaired it (see [Alerts](#alerts)) |
| a record arrives for a day older than that, or for the oldest of the nine days after its last check before midnight | it is in `krateo_audit` only until the next run of the schema CronJob has copied it. `complete_from` does not show it before that run has begun. By default this takes 15 minutes at most, plus the time of the run. If the CronJob is off (`schemaApplier.cronjob.enabled: false`) or its runs fail, there is no such limit: a failed run is a red Job. The same holds for a difference that the checks had already seen on the oldest of the nine days: without a run of the CronJob `complete_from` leaves that day out for two hours after midnight and then takes it in again. So keep the CronJob on while a reader uses this view; a suspended CronJob makes no red Job. A record for a day older than `auditPage.depthDays` is never copied |
| a day lacks exactly as many records as it holds rows too many | the check and the fill compare numbers of rows, so this day shows no difference. Rows too many raise `sre-audit-page-table-doubled` before that: repair the day then, and read `krateo_audit` for it until it is done |
| rows of an older day are in the table twice | the next run of the CronJob puts the state back to "not complete", ends red and names the day |
| somebody removes a part of an older day's rows from the table by hand | the same: the next run fills the day. Removing the whole day shows at once |

**The newest records are never part of the promise.** A check leaves out the last two minutes, and its result holds until the next one. While both views run, the records of the last two minutes, one interval and the time of a check can still be
on their way. If both stop at the same moment, nothing counts any more, and the state says "not complete" when the newest check is three intervals old. So the limit that always holds is **two minutes and three intervals, which is 3.5 minutes at the
default of 30 seconds** (three intervals count as one minute where they are shorter). A record older than that is in the table, or the state says that it may not be, with the exception of the late records in the table above. A reader that
needs the newest minutes asks `krateo_audit` for them. `page_check_3` has the time of the newest check.

## The order of the steps, and why

1. the table and `page_check_3` (login `page_ddl`);
2. the view, over `krateo_audit`: from here the page's statements work;
   After it `krateo_audit_page_state` is made with the text that says "not complete"; where it exists already it gets that text back only if an older day has to be filled;
   An existing view is left as it is until step 6, also one over the table of 0.1.145, which then answers nothing. Where it reads the older table, that table's older days are filled first, and the state gets the text that looks at both tables;
3. the newest nine days are filled, one INSERT per day, newest first. A row already in the table is not copied again, so a repeat is harmless. This runs
   only while `rv_page_3` does not exist: afterwards the refresh heals those days itself and a second writer would copy rows twice;
4. `rv_page_3` and `rv_check_3` are created, only when step 3 left no differing day, so `page_check_3` shows real differences from its first row and the alerts
   are quiet during the roll;
5. the older days, from nine days back to `auditPage.depthDays`, one INSERT per day. The refresh does not write those days (see "Who writes which day");
   When every older day is equal, `krateo_audit_page_state` gets its other text;
6. the switch: `CREATE OR REPLACE VIEW krateo_audit_page ... FROM krateo_audit_page_data_3`, atomic. With `auditPage.read: auto` only when every day is filled,
   both refreshable views exist, every row holds what was copied (its columns give its `c_hash`) and the newest three checks show no difference.
   If the view read the older table, `krateo_audit_page_state` gets its text for the second table alone right after it, in the same run;
7. the report (CronJob runs only): a day whose table holds more rows than the audit log. It changes nothing. The run ends red with the day, both numbers and the
   name of the runbook (see `sre-audit-page-table-doubled`), after every other step has run; the whole `auditPage.depthDays` is looked at, not only the newest nine
   days. The install/upgrade Job does not look at it (`SCHEMA_RUN` is `job` there, `cronjob` in the CronJob's pod).
   A second report names a day with rows whose columns do not give their `c_hash`, see [Rows with wrong contents](#rows-with-wrong-contents). It looks at the whole table until the page reads it, then at the newest two days.

Every step has a guard (a SELECT that says whether it still has to run), so a run against a complete schema issues no DDL. The CronJob repeats the run, so a
stopped fill resumes by itself and the switch happens by itself, at most one schedule interval after the table is complete. After the days of its list are filled, a run
asks the guard again and fills what differs by then: records that arrived meanwhile, or that have turned two minutes old, would otherwise hold back the creation of
`rv_page_3` until the next run. The last line of a run's log counts what it leaves open: `not finished` (days that still differ after two passes over the same list, or five
passes in all), `not yet` (a view whose condition does not hold, normal for the switch in the first run) and `left to another run`. These are not failures. A fill that times out is not
repeated within the same run (the server may still be running it); the statements are idempotent and the next run starts from the days that still differ.

### Two runs at the same time

The Job of an install or upgrade and the CronJob can run at the same moment (`concurrencyPolicy: Forbid` only keeps the CronJob from overlapping itself). The
INSERTs of steps 3 and 5 and the creation of `rv_page_3` therefore carry one fixed query id, `krateo-audit-page-fill`. ClickHouse refuses a second query with the id
of a query that is still running (`Code: 216`), so it runs one of these statements at a time, and each INSERT compares with a table that already holds everything the
one before it wrote. The recent fill also looks for `rv_page_3` in the statement itself, because a run may have asked its guard before another run created the view.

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
| today and the eight days before, while `rv_page_3` does not exist | the fill of step 3 (one statement at a time, see the query id above) |
| the same days, once `rv_page_3` exists | the refresh (`rv_page_3`) |
| nine days back and older, down to `auditPage.depthDays` | the fill of step 5 |

A day passes from the refresh to the fill like this. At 23:00, one hour before it becomes nine days old, `rv_page_3` lets go of it: a refresh that starts
from then on does not touch it, and one that started before has the hour to end. From midnight on it belongs to the fill, and the next run of the CronJob (at most 15
minutes later) copies whatever the table lacks of it. In the hour between nobody writes the day: a record that arrives eight days late in that hour is in `krateo_audit`,
and reaches the table with that run. `rv_check_3` only counts, so it goes on until midnight, and `complete_from` is after that day from the next check on. `sre-audit-page-table-behind` leaves the day out in
that hour.

A refresh decides at its start which days it copies, and compares them with the rows that the table has. A check can be written between the two. So the refresh copies a day after three differing checks, and compares with the rows of
every day that differed in at least one check of the last ten intervals: what it compares with always covers what it copies, and no row is copied a second time.

After a pause of more than nine days the same rule holds: the fill completes the days up to the pause, and the refresh goes on with the first new record.
The hour is enough because the server stops a refresh of `rv_page_3` after 30 minutes (`max_execution_time` in the view); the next refresh copies what is still missing.
The fill never copies a day again: its INSERT takes only the records whose pair of content hash and number (`c_hash`, `c_rn`) the table does not hold for that day.
Between 23:00 and midnight a run that has not yet switched the page's view to the table can end with `not yet 1` because of such a late record. That is not an error: the
first run after midnight fills the day and goes on.
A day that holds rows twice for any reason is named by the CronJob's report, see above.

A server restarted onto an empty volume starts again at step 1 and the view returns to `krateo_audit`: the page never reads an empty table.

Records younger than two minutes do not count as a difference and a fill does not wait for them: `rv_page_3` brings them with its first refresh.

While the view reads `krateo_audit`, records that are identical in all their values and in the nanosecond, with no request id, have the same row identity and
`c_rn = 0`: the page cannot tell them apart. The table numbers them.

## Values

| Value | Default | Meaning |
|---|---|---|
| `auditPage.enabled` | `true` | `false`: the applier makes none of it and removes the views (since 0.1.134); the two tables stay. Needs `schemaApplier.enabled`. See "The way back". |
| `auditPage.read` | `auto` | `auto`: switch when the table is complete and checked. `source`: the view reads `krateo_audit`, at the cost described under [What a question reads](#what-a-question-reads); not a way back for a page. `table`: switch as soon as the table is complete, without the checks (tests). |
| `auditPage.depthDays` | `35` | how many days back the table is filled: the page's longest range (30) plus five. |
| `auditPage.refreshSeconds` | `30` | how often the two views run, 10 to 120 (up to 600 before 0.1.145: lower a higher value before the update). A check leaves out the newest two minutes, and the copy has to come inside them. The alerts' times scale with it (ten runs). |
| `auditPage.firstFillMinutes` | `60` | how long an empty `page_check_3` stays quiet in `sre-audit-page-check-stopped`, counted from the creation of the table: the first fill takes this long at most. |

## Logins and rights

One roll of ClickHouse (four new password variables with the read-only comparer login that rides the same release: `page_ddl`, `page_feed`, `page_view`, `audit_comparer`). The four logins and their Secrets exist also with `auditPage.enabled: false`, because they are part of the ClickHouse spec, not of the page's objects. All grants are one statement per login, by table name, with no wildcard and no grant option.

| Login | Rights |
|---|---|
| `page_ddl` | the schema Job's second login, for the page's steps only: SELECT on `krateo_audit`; SELECT, INSERT and CREATE TABLE on the table and `page_check_3`; of the older set only what an update needs: SELECT and INSERT on `krateo_audit_page_data`, SELECT on `page_check`, DROP VIEW on `rv_page` and `rv_check` (since 0.1.145); CREATE VIEW, ALTER VIEW MODIFY QUERY and ALTER MODIFY COMMENT on the three views, ALTER VIEW MODIFY REFRESH on the two refreshable views; DROP VIEW on `krateo_audit_page` (ClickHouse demands it for `CREATE OR REPLACE VIEW`, the atomic switch of the view's definition) and, since 0.1.134, on the two refreshable views (for `auditPage.enabled: false`); CREATE VIEW and DROP VIEW on `krateo_audit_page_state` (since 0.1.145); SET DEFINER on `page_feed` and `page_view`. No DROP on any other object, no TRUNCATE, ALTER DELETE or UPDATE; nothing on `system`. If the view were ever dropped, the page's statements fail until the next run of the schema CronJob (at most 15 minutes), which creates the view again over `krateo_audit` and, when the table is complete and checked, switches it back. |
| `page_feed` | the definer of `rv_page_3` and `rv_check_3`: SELECT on `krateo_audit`; SELECT and INSERT on the two tables and their check tables. Localhost only, never logs in. |
| `page_view` | the definer of `krateo_audit_page` and of its state: SELECT on `krateo_audit` and the two tables; since 0.1.145 SELECT on `page_check` and SHOW TABLES on `krateo_audit_page` (its definition, no row), since 0.1.146 SELECT on `page_check_3`. Localhost only, never logs in. |
| `chart_ddl` | unchanged: it still has no right on `krateo_audit` other than CREATE TABLE. |
| `snowplow_reader` | gains SELECT on `krateo_audit_page` and `page_check` (the page's "as of" line), since 0.1.145 on `krateo_audit_page_state` and since 0.1.146 on `page_check_3`. SELECT on `krateo_audit` stays: it is the portal's way back. |
| `hyperdx` | gains SELECT on `page_check_3` (up to 0.1.144 on `page_check`, in 0.1.145 on `page_check_2`), for the three alerts. |

The rights of 0.1.145 and 0.1.146 are users.d text and need no restart. The schema Job can start before the server has loaded them: it then waits for them, two minutes at most, as for any right of the same release. If they come later, that run ends
red and names the steps that wait for them; every other step has run, and the next run of the CronJob goes on. Until then the page reads what it read before, and without the state the rule asks `krateo_audit`.

## Alerts

**During an update** the three alerts can be there before the schema Job has made `page_check_3`, and while the Job waits for its rights. Their question then ends with an error. HyperDX 2.46.0 records the error on the alert, leaves the
alert's state as it is, and asks again in the next window: no incident opens, and none closes. Wait for the first run of the schema before reading anything into it. From then on an empty `page_check_3` is quiet for `auditPage.firstFillMinutes`. If the
first fill of the newest nine days takes longer, `sre-audit-page-check-stopped` fires while the page still reads what it read before: raise the value before the update of a large audit log.

All three read `page_check_3` only, return one row whichever state the table is in, and set `maintenancePolicy: Ignore`. They render with the page (gate `auditPage`).

Like the other alerts that gate on a table or a counter (the maintenance-window reminder, the collectors' counter alerts), each is a log alert: HyperDX counts the log rows of the container-log source while the gate over `page_check_3` holds, so the three carry `signal: containerLogs` and are not rendered where `defaultAlerts.containerLogs` is false (a collector that collects no container logs has no such rows and the alert could only be blind). Before an incident of these alerts closes, container-log rows must be present in the judged window, which on a platform that collects them always holds.

| Alert | Fires when |
|---|---|
| `sre-audit-page-table-behind` | a day differs between the source and the table in each of the newest ten checks (from 23:00 on without the oldest of the nine days, see [Who writes which day](#who-writes-which-day)). A stopped refresh makes the difference grow, so this also covers a stopped `rv_page_3`. Healing of a late record needs about three checks, so ten leave room. |
| `sre-audit-page-table-doubled` | in a check of the last ten intervals the table holds more rows than the source for some day. Nothing heals this. |
| `sre-audit-page-check-stopped` | the newest check is older than ten intervals, or there is none and the table is older than `auditPage.firstFillMinutes`. |

Never repair a difference by deleting rows from `krateo_audit`, and never rebuild a day before the comparison. A day is rebuilt only if rows were copied twice (`count()` is higher than `uniqExact((c_hash, c_rn))` by exactly the difference) and a comparison of
krateo-audit-worm that ran after the alert fired covers the whole day and says `ok` with 0 acknowledged and 0 skipped. The slice `k/n` that belongs to a day is the one with `k = toUInt32(toDate('<day>')) % n`; `fast` and `full` cover every hour of their range. Otherwise change neither table. The rebuild touches only the table: stop `rv_page_3` (`SYSTEM STOP VIEW`), drop the day's partition of
`krateo_audit_page_data_3`, start the view again; the refresh compares whole days that differ and copies the day back. A day older than the newest nine is filled by the
next run of the schema CronJob.

### Rows with wrong contents

The CronJob's run ends red with the step `report-page-contents` and names a day and a number of rows: their columns do not give their `c_hash`. Before the switch the page does not read these rows and the switch waits. No difference of counts shows
them, and nothing repairs them by itself. If the audit log's own comparison is in order for that day (see above), drop the day's partition of `krateo_audit_page_data_3`, with `rv_page_3` stopped if it is one of the newest nine days; it is copied again as
described above. Meanwhile a page that already reads the second table must read `krateo_audit` for that day.

## The way back, piece by piece

Each alone; `krateo_audit` is not changed by any of them.

- the page reads `krateo_audit` itself instead of the view. This is the way back for a page that reads the view, and a change of the page, not of this chart: the columns are keys of the map `LogAttributes` there, and its login has
  the right (`snowplow_reader` keeps SELECT on `krateo_audit`);
- `auditPage.read: source` is **not** that way back. The schema Job puts the view back over `krateo_audit` and the answers are right, but every question then reads all of `krateo_audit` whatever its time range, see
  [What a question reads](#what-a-question-reads). Use it only to compare answers, or for a short time on a small audit log;
- stop the feed: `SYSTEM STOP VIEW rv_page_3` and `rv_check_3`, as an operator (`page_ddl` has no right to). The first two alerts fire, and the view goes stale: let the page read `krateo_audit` first;
- remove the views: `auditPage.enabled: false` (since 0.1.134). The schema Job drops `krateo_audit_page_state` first, then `rv_page_3`, `rv_check_3`, `rv_page`, `rv_check` and `krateo_audit_page`. **Whatever
  reads `krateo_audit_page` must read `krateo_audit` before**, or its statements fail. The tables and `krateo_audit` stay as they are, and
  `auditPage.enabled: true` makes the views of the second set again and fills what is missing. An older table is then no longer kept current: remove it, unless a way back to an earlier version is wanted;
- a chart version before 0.1.145, with the older table still there: that version's schema puts its own view over its own table back, which was kept current, under its own condition: every day is equal and the newest three checks
  in `page_check` found no difference. If that holds, the schema Job's first run does it. If a record has arrived late shortly before, the first run says `not yet` for `view-krateo_audit_page-table` and the view stays as it is; a later run of the
  CronJob does it (every 15 minutes by default), once the older table has copied the record and three checks agree. From the moment the server has loaded that version's users until
  then, **every question to `krateo_audit_page` fails** (error 497: its definer has no right on the second table). It never gives an old or a short answer, and the rule asks `krateo_audit`, which has every record. A reader without the rule gets
  the error for that time. To avoid the gap set `auditPage.read: source` first and wait for the schema Job. `krateo_audit_page_state` stays where it is; the
  portal's login has no right to read it there, so the rule asks `krateo_audit`. `rv_page_3` and `rv_check_3` stay too, and every refresh of theirs ends with an error. After an update to this version they go on by themselves. If there will be none, remove them, then the tables
  `krateo_audit_page_data_3` and `page_check_3` and the view `krateo_audit_page_state`;
- 0.1.145: it goes back to its own table, which has stood still meanwhile and is filled up, or is filled anew where it was removed. From the moment the server has loaded that version's users until its schema has switched the view,
  **every question to `krateo_audit_page` fails** (error 497), and the rule asks `krateo_audit`. `krateo_audit_page_state` fails too, or, where the older table is still there, speaks of that one with `columns_version` `0`, which no reader accepts.
  `auditPage.read: source` before the way back avoids the gap. The second set stays; its two refreshable views end with an error until an update to this version;
  After a change between these two versions `sre-audit-page-check-stopped` can fire once, until the first new check has run: look again after one interval (`auditPage.refreshSeconds`).
- a version before 0.1.145 with the older table removed: set `auditPage.read: source` first and wait for the schema Job, then go back. That version fills its table anew and its view reads `krateo_audit` until then. Without that step `krateo_audit_page` fails until the table is full;
- remove the tables as well: `auditPage.enabled: false`, then DROP by an operator. `helm uninstall` does not remove the objects (they are made by SQL, not by
  the manifest); a reinstall finds them in place.

## Tests

`tests/audit-page-table-docker.py` (a step of the `check-billing-views` workflow) renders the chart, runs its schema on ClickHouse 26.10.3.7 and proves: the
fill and the switch, equality with the source row for row (a row that is there twice counts as a difference), a late and a new record, no DDL on a complete schema, the way back and forth, that a question about 24 hours reads few of the table's
blocks (and does not with the view of 0.1.142), the rights, and
the three alerts as rendered, healthy and broken. With `AUDIT_PAGE_CONCURRENT=K` it proves instead that overlapping runs leave no row twice, each case with a control
without the query id that does, and that a check written while a refresh starts makes it copy nothing twice. With `AUDIT_PAGE_STATE=UTC,Asia/Kolkata` (a job of its own in the same workflow) it
proves `krateo_audit_page_state` in every state of the table, on a server in each of the two time zones: each `complete_from` is compared with both tables, a reader that keeps the rule gets the rows of `krateo_audit`, and a
chart whose text is one day early is found. Near midnight, when the refresh has let go of the oldest of its days, two cases copy that day by hand. There too: late and doubled rows at the first moment of the oldest day that the check counts, both refreshes stopped together, and the limits of memory and disk. The six columns of 0.1.146 are compared with planted records whose values stand in the test: an attribute with an empty value, a name that only looks alike, the name or the id alone, and none; a chart that takes one of them from another
expression is found. With `AUDIT_PAGE_FROM=<folder of a chart from 0.1.129 to 0.1.144>` it goes from that chart's table to this one, back and forward, stopped after every step once, and compares every answer of the page's view with
`krateo_audit` meanwhile; a missing day, a row with empty new columns, a switch made too early and a state that names the wrong columns are planted and must be found. Two people with different rights must each get exactly their rows of
`krateo_audit` through the page's view, after every step. The way back is made with a late record in the older table's way and without one: in between every question to the view must be refused, and the rule must give every record. With the chart of 0.1.145 in that place it proves the update from there, the way back and the removal of its objects (`AUDIT_PAGE_BEFORE=<folder of an older chart>`: 0.1.145 came from that one): no answer is wrong at any moment, and
until each switch the view is refused or the state says "not complete". `AUDIT_PAGE_REPLICATED=1` makes `default` a Replicated database for any of them. `tests/clickstack-upgrade-kind.py` names the one roll as the change `audit-page-table`.
