---
type: Runbook
title: observability — recovery when the ClickHouse disk is full
description: >-
  Recovery for issue #80: a log flood fills the ClickHouse data volume and TTL cannot reclaim at
  zero free space, because ttl_only_drop_parts drops whole parts only once every row in them has
  expired and the merge that would consolidate them needs free space to write its output. States
  which steps work with the shipped otelcollector credentials and which require a separate ops
  principal first — otelcollector is granted only ON default.* and gets ACCESS_DENIED on both
  system.disks and system.parts, while system.tables succeeds, so a probe touching only
  system.tables reports healthy credentials that cannot see the disk or choose a partition to drop.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [runbook, clickhouse, disk, retention, ttl, rbac, grants, sre, observability]
timestamp: 2026-10-31T00:00:00Z
---

# Runbook: ClickHouse disk full

For the failure in [#80](https://github.com/krateo-platformops/observability/issues/80): a log flood
fills the ClickHouse data volume, and **TTL cannot reclaim space once free space reaches zero**.

Every command below was run against a production cluster (ClickHouse **26.8.3**) while writing this. Where a
command does **not** work with the credentials the platform ships, that is stated rather than left
for you to discover during the incident.

## Read this first: the prerequisite you probably do not have

**From krateo-observability `0.1.115` the shipped `otel-clickhouse-credentials` principal is `otel_writer`**, which holds per-table grants on the `otel_*` tables and `krateo_audit` and reads no `system.*` table: what this section says about `otelcollector` holds for it a fortiori (`SELECT` on `otel_logs` is granted, so the `otel_logs` query below runs; `system.disks` and `system.parts` are refused). `otelcollector` stays for one release for collector pods that have not restarted. Up to `0.1.112` the principal was **`otelcollector`**, and its grants are:

```
GRANT SHOW, SELECT, INSERT, CREATE DATABASE, CREATE TABLE, CREATE VIEW, CREATE DICTIONARY
  ON default.*
```

Scoped to `default.*`. It therefore **cannot read the two system tables this incident needs**:

```
SELECT name, free_space, total_space FROM system.disks
  -> Code: 497 ACCESS_DENIED, needs SELECT ON system.disks

SELECT count() FROM system.parts WHERE active
  -> Code: 497 ACCESS_DENIED, needs SELECT ON system.parts

SELECT name, engine FROM system.tables WHERE database='default'   <- CONTROL: this WORKS
  otel_logs   MergeTree
```

The control matters: `system.tables` succeeds because the `SHOW` grant covers it. So a probe that
only touches `system.tables` will tell you your credentials are fine, and they are not fine for the
two tables that matter. **Do not infer system-table access from a successful `system.tables` query.**

**Consequence, stated plainly: with only the shipped credentials you can neither see how full the
disk is nor choose a partition to drop.** Section A (expand the volume) works without any new
principal. Sections B and C **require an ops principal** and are not actionable until one exists.

Since krateo-observability **0.1.59** that principal exists wherever the chart is installed: the
chart's own ClickHouse user `chops`, with the grants below. Its password is in Secret
`clickhouse-chops-credentials` in the release namespace (keys `username` and `password`; the hash
reaches ClickHouse through `@from_env`, never through values or the ClickHouseCluster CR):

```sh
kubectl -n krateo-system get secret clickhouse-chops-credentials -o jsonpath='{.data.password}' | base64 -d
```

Before 0.1.59 the installer added `chops` through componentValues with an inline
`password_sha256_hex`, which kept the hash in the Installer CR. The chart now refuses that: an inline
hash for any chart user fails the render. Its grants, in `values.yaml` beside the other users, are:

```yaml
chops:
  password_sha256_hex:
    "@from_env": CLICKHOUSE_USER_CHOPS_SHA256
  profile: default
  grants:
    - query: >-
        GRANT SELECT ON system.disks, SELECT ON system.parts, SELECT ON system.tables,
        ALTER DELETE, ALTER MATERIALIZE TTL ON default.otel_logs,
        ALTER DELETE, ALTER MATERIALIZE TTL ON default.otel_traces,
        ALTER DELETE, ALTER MATERIALIZE TTL ON default.otel_metrics_gauge,
        ALTER DELETE, ALTER MATERIALIZE TTL ON default.otel_metrics_sum,
        ALTER DELETE, ALTER MATERIALIZE TTL ON default.otel_metrics_histogram
```

**Every grant is in ONE `query`. ClickHouse applies only the first `grants` list item.** Each
`- query:` item becomes its own `<grants>` element in the preprocessed `users.xml`, and ClickHouse
reads only the first. So eight items give the user one privilege, with no error and no log line.
This is what happened on a production cluster on 2026-11-08 (installer 0.3.532): `chops` could log in, but
`SHOW GRANTS FOR chops` listed only `SELECT ON system.disks`. One `GRANT` with several
`privilege ON target` pairs is standard syntax, and every pair lands. After any change, check with
`SHOW GRANTS FOR chops` (as `exec_reader`, or as `default` while it is open), never by reading the values or the
ClickHouseCluster CR, which both look correct when only the first item was applied.

**Grant per table, never `ON system.*` or `ON default.*` for a human principal.** `INSERT ON
default.*` reaches `default.krateo_audit`, whose `krateo_audit_worm_mv` hashes and seals rows as
genuine — a writer with that grant can forge audit history through the tamper-evidence the trail
exists to provide. `ALTER DELETE ON default.*` is as bad: it reaches `krateo_audit`, whose rows must
never be removed. `ALTER DELETE` also covers `DROP PARTITION`, so the grants above are all section B
needs. They carry no `INSERT` and no `SELECT` on `default`, and refuse the audit tables. Tested on
ClickHouse 24.8 with the single-statement form above: all eight privileges land in `SHOW GRANTS`,
`DROP PARTITION` passes on `otel_logs`, and it is refused (code 497) on `krateo_audit`, as are
`INSERT` into `krateo_audit` and `SELECT` on `otel_logs`. On a live cluster, check privileges
without executing anything: `CHECK GRANT ALTER DELETE ON default.krateo_audit` as `chops` must
return 0, and `CHECK GRANT ALTER DELETE ON default.otel_logs` must return 1.

## Why TTL does not save you

TTL **is** configured and is not the gap. Measured on both a production cluster and a demo cluster:

```
otel_logs                           TTL TimestampTime        + toIntervalDay(7)
otel_traces                         TTL toDateTime(Timestamp) + toIntervalDay(7)
otel_metrics_*  (5 tables)          TTL toDateTime(TimeUnix)  + toIntervalDay(7)
krateo_audit                        TTL toDateTime(Timestamp) + toIntervalDay(365)   (730 for a table created by otel-collector-daemonset 0.1.56 or later)

all with  ttl_only_drop_parts = 1
```

`ttl_only_drop_parts = 1` is the right setting and is also **why TTL cannot rescue a full disk**: it
drops whole parts only when every row in the part has expired. Under a flood the newest parts are
large and entirely unexpired, so there is nothing eligible to drop. Worse, the merge that would
normally consolidate and expire parts **needs free space to write its output**. At zero free space
merges fail, so the mechanism that reclaims space is the first thing the full disk disables.

So: TTL bounds steady-state growth. It does not recover from a flood, and adding more TTL during an
incident does nothing.

## A. Expand the volume — works today, no new principal

The only path fully actionable with what the platform ships. Check the StorageClass allows it:

```bash
kubectl get pvc -n krateo-system -l clickhouse.altinity.com/chi=krateo-clickstack-clickhouse \
  -o custom-columns='NAME:.metadata.name,SIZE:.spec.resources.requests.storage,SC:.spec.storageClassName'

kubectl get storageclass <SC> -o jsonpath='{.allowVolumeExpansion}{"\n"}'
```

If that prints `true`, raise the request **in the chart values, not on the PVC**. A hand-edited PVC
is reverted by the cdc reconciler, and on this platform a manual edit to a cdc-managed resource can
wedge the composition's dependency gate:

```yaml
componentValues:
  krateo-observability:
    clickstack:
      clickhouse:
        cluster:
          spec:
            dataVolumeClaimSpec:
              resources:
                requests:
                  storage: <new size>
```

Then watch the condition rather than assuming:

```bash
kubectl get pvc -n krateo-system <pvc> -o jsonpath='{.status.capacity.storage}{"\n"}'
kubectl get pvc -n krateo-system <pvc> -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}'
```

`FileSystemResizePending` means the volume grew but the filesystem has not; that clears when the pod
restarts. Expansion is **one-way** — you cannot shrink it back afterwards.

## B. Drop the oldest partitions — REQUIRES the ops principal

Faster than expansion and the usual choice under pressure, but destructive and unrecoverable: the
data is gone, not archived.

```sql
-- pick the target: oldest partitions of the biggest table
SELECT partition, sum(rows) AS rows, formatReadableSize(sum(bytes_on_disk)) AS size
FROM system.parts
WHERE active AND database = 'default' AND table = 'otel_logs'
GROUP BY partition ORDER BY partition ASC;

ALTER TABLE default.otel_logs DROP PARTITION '<oldest>';
```

**Never drop a partition of `krateo_audit`, `krateo_audit_seal` or `krateo_audit_worm`.** The audit
trail is sealed and tamper-evident; removing rows is indistinguishable from tampering and destroys
the property the trail exists to provide. Its TTL is long deliberately (730 days for a table created by otel-collector-daemonset 0.1.56 or later; 365 for an older one until it is altered, see docs/configuration.md). If the audit tables are
what filled the disk, that is an incident to escalate, not to reclaim.

`DROP PARTITION` on a MergeTree table frees space immediately without needing scratch space, which
is why it works at zero free where a merge does not.

## C. Confirm the disk is actually the problem — REQUIRES the ops principal

```sql
SELECT name, formatReadableSize(free_space) AS free,
       formatReadableSize(total_space) AS total,
       round(100 * (1 - free_space / total_space), 1) AS pct_used
FROM system.disks;
```

Without the ops principal, the substitute signal is the pod itself — not equivalent, but available:

```bash
kubectl describe pod -n krateo-system -l clickhouse.altinity.com/chi=krateo-clickstack-clickhouse \
  | grep -iE 'no space|evicted|disk|Warning'
kubectl logs -n krateo-system -l clickhouse.altinity.com/chi=krateo-clickstack-clickhouse --tail=200 \
  | grep -iE 'DISK_FULL|Not enough space|Cannot reserve|Code: 243'
```

`Code: 243` / `Not enough space` in the ClickHouse log is the definitive symptom. `kubectl top` tells
you nothing about disk, and a ClickHouse pod stays `Ready` with a full data volume — **a Ready pod is
not evidence of a healthy disk.**

## D. Stop the flood, or you will do this again in an hour

Reclaiming space without stopping the source buys minutes. Find the source first:

```sql
SELECT ServiceName, count() AS rows
FROM default.otel_logs
WHERE Timestamp > now() - INTERVAL 1 HOUR
GROUP BY ServiceName ORDER BY rows DESC LIMIT 10;
```

That query runs with the **shipped** `otelcollector` credentials — it is in `default.*`.

One source to rule out explicitly: **your own diagnostics**. The filelog receiver scrapes pod logs,
so query Jobs run in `krateo-system` write their own output back into `otel_logs`. If the top
`ServiceName` is a diagnostic Job, the flood is partly self-inflicted; keep probe output small and
delete Jobs when done.

## What is NOT in this runbook

- **An enforced size cap.** #80's remaining ask is a bounded-growth guarantee — a `max_size` on the
  volume or a size-based retention policy — so a flood cannot reach zero free in the first place.
  This runbook is recovery, not prevention, and recovery is the weaker half.
- **Widening `otelcollector`.** Do not add `system.*` grants to the collector principal to make
  sections B and C work. It is the ingest path, it holds `INSERT ON default.*`, and broadening a
  principal that can already write the audit tables is the wrong trade. Mint a separate ops user.
