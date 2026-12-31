---
type: Runbook
title: observability — how long audit records are kept
description: >-
  How to see how many days krateo_audit keeps its records, what the schema Job's line about its expiry
  means, and how to raise the limit by hand on a table that was made with a shorter one.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [runbook, clickhouse, audit, retention, ttl]
timestamp: 2026-12-29T00:00:00Z
---

# How long audit records are kept

`global.otelRetention.auditDays` (default 732, two full years) is the number of days `krateo_audit` keeps its records.
It is used when the table is **created**. A table that exists already keeps the limit it was made with: the chart
reports a difference and does not change it.

## The line in the log

The schema Job, and its daily run, write one line when the table's limit differs from the setting:

| The line begins with | Meaning | What to do |
|---|---|---|
| `schema: WARN table default.krateo_audit: expiry too short` | records are deleted earlier than set | raise the limit, see below |
| `... expiry not as expected` | there is a limit, in another form (months, for example) | look at the table's definition first |
| `... expiry too long` | records are kept longer than set | nothing to do. Do not lower the limit without a decision: lowering deletes records |
| `... expiry missing` | the table has no limit, so nothing is deleted by age | watch the disk; set a limit only after a decision |

There is no line when the limit is as set, and none with `auditPage.enabled: false`, because the login that looks belongs to the audit page.
The daily line stands in the CronJob's first run of a UTC day; its other runs only count it.

## The alert

`sre-audit-retention-too-short` (Medium) fires for the first two lines of the table, and for the same words about `krateo_security_logs`
([security-log-table](security-log-table.md)). It fires at once on an installation whose table was made with a shorter limit, for example with 365
or 730 days. After the limit was raised it goes quiet up to 49 hours later. The alert needs container logs, the schema applier with its CronJob
and, for `krateo_audit`, `auditPage.enabled`. The query below shows the limit on every installation.

## See the limit

As a login that may read the table's definition and `system.parts`, such as `exec_reader`:

```sql
SELECT extract(engine_full, ' TTL (.+?)(?: SETTINGS |$)') AS limit_now
FROM system.tables WHERE database = 'default' AND name = 'krateo_audit';
```

## Raise the limit

**Only raise it. Lowering the limit deletes every older record, and that cannot be undone.**

Before: note the number of records and the oldest one, and check that at least the size of the table is free on the
disk. Do not do this during an upgrade. The statement needs the right `ALTER MODIFY TTL` on the table, which the
chart gives to none of its own programs' logins; an administrator of the database runs it, once:

```sql
ALTER TABLE default.krateo_audit MODIFY TTL toDateTime(Timestamp) + toIntervalDay(732);
```

If `auditDays` has another value, use that number here and below. Send the statement without extra settings. It
returns when the existing data has been worked through, which can take minutes on a large table. If the connection
ends before that, do not send it again; look at the state first.

## Check the older data

Every part of the table carries its own expiry date, and ClickHouse deletes by that date. The table's definition
alone therefore does not show that the older data is safe. Ask both:

```sql
SELECT count() AS open, any(latest_fail_reason) AS reason FROM system.mutations
WHERE database = 'default' AND table = 'krateo_audit' AND NOT is_done;

SELECT countIf(delete_ttl_info_max < toDateTime(toDate(partition)) + INTERVAL 732 DAY) AS old_date, count() AS parts
FROM system.parts WHERE database = 'default' AND table = 'krateo_audit' AND active AND rows > 0;
```

| Answer | Meaning |
|---|---|
| `open` 0, `old_date` 0, `parts` above 0 | done |
| `open` above 0, no `reason` | still working; ask again later |
| `open` above 0 with a `reason` | the work is stuck; solve the reason first |
| `open` 0, `old_date` above 0 | older data still has the old date: run the statement below, then ask again |

```sql
ALTER TABLE default.krateo_audit MATERIALIZE TTL;
```

This one needs the right `ALTER MATERIALIZE TTL`. At the end, the number of records must not be smaller than before,
and the oldest record must still be there.
