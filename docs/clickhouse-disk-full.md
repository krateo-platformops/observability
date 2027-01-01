---
type: Runbook
title: observability — recovery when the ClickHouse disk is full
description: >-
  Recovery for issue #80: a log flood fills the ClickHouse data volume and TTL cannot reclaim at
  zero free space, because ttl_only_drop_parts drops whole parts only once every row in them has
  expired and the merge that would consolidate them needs free space to write its output. Says
  which user runs which step, from which chart version its rights apply, what needs the owner's
  consent first, and what must never be deleted.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [runbook, clickhouse, disk, retention, ttl, rbac, grants, sre, observability]
timestamp: 2027-01-01T00:00:00Z
---

# Runbook: ClickHouse disk full

For the failure in [#80](https://github.com/krateo-platformops/observability/issues/80): a log flood
fills the ClickHouse data volume, and **TTL cannot reclaim space once free space reaches zero**.

The commands use the namespace `krateo-system`, the default. If the chart is installed in another one, use
that. `tests/runbook-queries-docker.py` runs every SQL statement of this page on the chart's ClickHouse
version, with the user it is meant for.

## Three rules

1. **Ask the owner of the platform first, before anything that deletes, stops or restarts.** That is
   dropping a partition, stopping a workload that writes too much, and restarting ClickHouse. While
   ClickHouse is away nothing is stored, and what the senders cannot hold until it is back is lost,
   audit records included.
2. **Never delete audit data**: no partition and no row of a table whose name begins with `krateo_audit`.
   If the audit tables filled the disk, that is a case to escalate, not to reclaim.
3. **Look before you act**: sections A and B only read.

## Which user, from which version

| User | What it is for here | Rights apply from |
|---|---|---|
| `exec_reader` | every read on this page: `SELECT` on `system.*` and `default.*`; no password, accepted only from inside the pod | krateo-observability **0.1.58** |
| `chops` | dropping partitions of five telemetry tables (section D), nothing else | krateo-observability **0.1.59** |
| `otelcollector` | the collectors; not for a person. It cannot read `system.disks` or `system.parts` (code 497) | per table from **0.1.138**; before that on all of `default` |

`helm list -n krateo-system` shows the chart version that is installed.

With `otelcollector`, `system.tables` succeeds while the two tables that matter are refused, because a right
on a table lets a user see that table there. **A successful `system.tables` query says nothing about the
others.**

The password of `chops` is in Secret `clickhouse-chops-credentials` in the release namespace (keys `username`
and `password`). Do not print it: the command in section D passes it on without showing it. The rights of
`chops`, in `values.yaml` beside the other users, are:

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
reads only the first. So eight items give the user one privilege, with no error and no log line. One
`GRANT` with several `privilege ON target` pairs is standard syntax, and every pair lands. After any
change, check as `exec_reader` with `SHOW GRANTS FOR chops`, never by reading the values or the
ClickHouseCluster CR, which both look correct when only the first item was applied.

**Grant per table, never `ON system.*` or `ON default.*`, to a user for changes.** A right on `default.*`
includes the audit tables, which nobody changes by hand. `ALTER DELETE` also covers `DROP PARTITION`, so the
grants above are all section D needs. An inline hash for a chart user fails the render: the password comes
from the Secret.

## A. Confirm that the disk is the problem

```bash
kubectl get pods -n krateo-system -l clickhouse.com/role=clickhouse-server
kubectl describe pod -n krateo-system -l clickhouse.com/role=clickhouse-server \
  | grep -iE 'no space|evicted|disk|Warning'
kubectl logs -n krateo-system -l clickhouse.com/role=clickhouse-server --tail=200 \
  | grep -iE 'DISK_FULL|Not enough space|Cannot reserve|Code: 243'
```

The operator sets the label `clickhouse.com/role=clickhouse-server` on the pods and on their claims. The first
command must list a pod; if it lists none, the empty answers of the other two say nothing.

`Code: 243` / `Not enough space` in the ClickHouse log is the definitive symptom. `kubectl top` tells
you nothing about disk, and a ClickHouse pod stays `Ready` with a full data volume: **a Ready pod is
not evidence of a healthy disk.**

For the queries, open a client in the pod as `exec_reader` (POD is the name from the first command):

```bash
kubectl exec -it -n krateo-system POD -c clickhouse-server -- clickhouse-client --user exec_reader
```

How full is it, and which tables are the big ones?

```sql
SELECT name, formatReadableSize(free_space) AS free,
       formatReadableSize(total_space) AS total,
       round(100 * (1 - free_space / total_space), 1) AS pct_used
FROM system.disks;

SELECT database, table, formatReadableSize(sum(bytes_on_disk)) AS size, sum(rows) AS rows
FROM system.parts
WHERE active
GROUP BY database, table ORDER BY sum(bytes_on_disk) DESC LIMIT 15;
```

## B. Find what writes so much, or you will do this again in an hour

Making room without ending the flood buys minutes.

```sql
SELECT ServiceName, count() AS rows
FROM default.otel_logs
WHERE Timestamp > now() - INTERVAL 1 HOUR
GROUP BY ServiceName ORDER BY rows DESC LIMIT 10;
```

Then ask the owner of that workload to quieten it. **Do not stop or scale it down yourself without their yes.**

One source to rule out explicitly: **your own diagnostics**. The filelog receiver reads pod logs,
so query Jobs run in `krateo-system` write their own output back into `otel_logs`. If the top
`ServiceName` is a diagnostic Job, the flood is partly self-inflicted; keep probe output small and
delete your own Jobs when done.

## C. Enlarge the volume: the first choice, nothing is deleted

Check that the StorageClass allows it:

```bash
kubectl get pvc -n krateo-system -l clickhouse.com/role=clickhouse-server \
  -o custom-columns='NAME:.metadata.name,SIZE:.spec.resources.requests.storage,SC:.spec.storageClassName'

kubectl get storageclass SC -o jsonpath='{.allowVolumeExpansion}{"\n"}'
```

If that prints `true`, tell the owner (it costs money and cannot be taken back), then raise the request **in the
Installer CR (`spec.componentValues`), not on the claim and not with `helm upgrade`**. The claim belongs to the
ClickHouse operator, which sets it from there. Change only this value: another change in the same step can
restart ClickHouse.

```yaml
spec:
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

Expansion is **one-way**: you cannot shrink the volume afterwards. The operator changes the claim in place and
does not restart ClickHouse for it. Then watch the claim (PVC is the name from the first command):

```bash
kubectl get pvc -n krateo-system PVC -o jsonpath='{.status.capacity.storage}{"\n"}'
kubectl get pvc -n krateo-system PVC -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}'
```

`FileSystemResizePending` means the volume has grown and the file system on it has not yet. Many storage
drivers finish this while the pod runs: wait, and look at section A's first query again. If it stays, the
driver needs the volume to be mounted again, which takes ClickHouse away for a while: **ask the owner first**
and let them choose the moment.

## D. Drop the oldest partitions: only with the owner's yes

Faster than enlarging, and it cannot be undone: the data is gone, not archived. **Ask the owner of the
platform first**, and name the table and the days.

Choose the target as `exec_reader`: the oldest partitions of the biggest **telemetry** table (`otel_logs`,
`otel_traces`, `otel_metrics_gauge`, `otel_metrics_sum` or `otel_metrics_histogram`):

```sql
SELECT partition, sum(rows) AS rows, formatReadableSize(sum(bytes_on_disk)) AS size
FROM system.parts
WHERE active AND database = 'default' AND table = 'otel_logs'
GROUP BY partition ORDER BY partition ASC;
```

Look at the sizes: after a flood the oldest day can be small and free almost nothing, and the day of the flood
is usually the big one.

The statement, with the day the owner agreed to:

```sql
ALTER TABLE default.otel_logs DROP PARTITION '<day>';
```

It needs the user `chops`. This passes the password from the Secret to the client without showing it on the
screen or putting it on a command line:

```bash
kubectl get secret -n krateo-system clickhouse-chops-credentials -o jsonpath='{.data.password}' | base64 -d \
  | kubectl exec -i -n krateo-system POD -c clickhouse-server -- sh -c \
    'CLICKHOUSE_PASSWORD="$(cat)" clickhouse-client --user chops --query "$1"' sh \
    "ALTER TABLE default.otel_logs DROP PARTITION '<day>'"
```

`DROP PARTITION` needs very little free space (about 1 MiB for each small part it writes in place of the old
ones), far less than a merge. If it is refused with `Code: 243`, the disk is completely full: enlarge the
volume (section C). After a drop it can take some minutes until the files are gone.

A partition above 50 GB is refused (`Code: 359`). Do not change the server for it. With the owner's yes for
that size too, add the setting to this one statement, inside the same command:

```sql
ALTER TABLE default.otel_logs DROP PARTITION '<day>' SETTINGS max_partition_size_to_drop = 0;
```

**Never drop a partition of `krateo_audit`, `krateo_audit_seal`, `krateo_audit_worm` or any other table whose
name begins with `krateo_audit`.** The audit trail is sealed, and a removed row cannot be told from tampering.
`chops` has no right on them. Their long TTL is deliberate (`krateo_audit`: 730 days for a table created by
otel-collector-daemonset 0.1.56 to 0.1.61, 732 for 0.1.62 or later; 365 for an older one until it is altered,
see docs/configuration.md).

## Afterwards: the incident

From krateo-observability 0.1.142, with alert-provider 0.2.110 or later, `sre-clickhouse-disk-headroom` and
`sre-volume-almost-full` open an incident. An alert that is `OK` again does not close it: close it by hand once
the alert is `OK`. If you close it while the alert still fires, the next evaluation opens a new one.

## Why TTL does not save you

TTL **is** configured and is not the gap:

```
otel_logs                           TTL toDateTime(Timestamp) + toIntervalDay(7)   (TimestampTime in an older table)
otel_traces                         TTL toDateTime(Timestamp) + toIntervalDay(7)
otel_metrics_*  (5 tables)          TTL toDateTime(TimeUnix)  + toIntervalDay(7)
krateo_audit                        TTL toDateTime(Timestamp) + toIntervalDay(365)   (730 for a table created by otel-collector-daemonset 0.1.56 to 0.1.61, 732 for 0.1.62 or later)

all with  ttl_only_drop_parts = 1
```

`ttl_only_drop_parts = 1` is the right setting and is also **why TTL cannot rescue a full disk**: it
drops whole parts only when every row in the part has expired. Under a flood the newest parts are
large and entirely unexpired, so there is nothing eligible to drop. Worse, the merge that would
normally consolidate and expire parts **needs free space to write its output**. At zero free space
merges fail, so the mechanism that reclaims space is the first thing the full disk disables.

So: TTL bounds steady-state growth. It does not recover from a flood, and adding more TTL during an
incident does nothing.

## What is NOT in this runbook

- **An enforced size cap.** #80's remaining ask is a bounded-growth guarantee — a `max_size` on the
  volume or a size-based retention policy — so a flood cannot reach zero free in the first place.
  This runbook is recovery, not prevention, and recovery is the weaker half.
- **Widening `otelcollector`.** It is the path the data comes in by and has only the rights that needs. Do not
  add `system.*` to it: `exec_reader` reads those tables.
