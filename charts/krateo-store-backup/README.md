# krateo-store-backup

Native backups of named sets of ClickHouse tables or databases to any S3-compatible object store, with ClickHouse's own
`BACKUP ... TO S3`. This release covers ClickHouse. Nothing in the chart names a cloud, a region, an endpoint, a bucket
or a storage class: with `sets: []` (the default) it renders one ConfigMap and nothing that runs, so it installs on any
cluster and does nothing. `audit` and `showback` below are only example set names; no logic depends on a name.

## What it deploys

| object | purpose |
|---|---|
| `...-scripts` ConfigMap | the three stage scripts and their library |
| `...-<set>` CronJob, one per set | a run of three containers in one pod (`concurrencyPolicy: Forbid`, `backoffLimit: 0`) |
| `...-s3`, `...-<set>-s3` ExternalSecret | only when `credentials.externalSecret.enabled`, or a set has its own: syncs the key pair into a Secret |
| `...` NetworkPolicy | egress for DNS, ClickHouse and the object store, nothing else; no ingress |
| `...-<set>-failed`, `...-<set>-stale` Alerts | per set that is not suspended, `alerting.enabled` (default true) |

A run is three containers that share an `emptyDir` at `/work`:

- **plan** (AWS CLI image) reads the store and chooses a full backup, or an incremental against the latest FULL.
- **backup** (ClickHouse image, the server version `krateo-observability` pins) counts the set's tables, runs `BACKUP`,
   waits until `system.backups` says `BACKUP_CREATED`, counts again.
- **finalize** (AWS CLI image) writes `metadata.json`, prunes expired chains, logs the run's JSON line, and exits non-zero
   unless the run succeeded.

The plan and backup containers never exit non-zero: a failure is a word in a file, so finalize always runs, always logs the line, and is
what fails the Job. The AWS CLI is used because it is the one tool that lists, reads, writes and deletes objects the same
way on every S3-compatible store; ClickHouse can write them but cannot delete one.

## Values

```yaml
s3:                       # the object store; every key may be overridden per set
  endpoint: ""            # scheme and host: https://s3.example.net  or  http://minio.minio.svc:9000
  bucket: ""
  prefix: ""              # objects are <prefix>/<set>/<chain>/<backup>/
  region: ""              # only for a store that wants one in the request signature
  pathStyle: true         # <endpoint>/<bucket>/<key>; false = <bucket>.<host>/<key>
credentials:              # the key pair: never inline
  existingSecret: {name: "", accessKeyIdKey: accessKeyId, secretAccessKeyKey: secretAccessKey}
  externalSecret:         # a Secret <fullname>-s3 (external-secrets.io/v1); property is left out when empty
    enabled: false
    storeRef: {name: "", kind: ClusterSecretStore}
    refreshInterval: 1h
    accessKeyId: {remoteRef: {key: "", property: ""}}
    secretAccessKey: {remoteRef: {key: "", property: ""}}
clickhouse:
  host: ...clickhouse-headless.krateo-system.svc
  port: 9000              # the native port
  user: ""                # a name here is used as it is and only the password comes from the Secret
  credentialsSecret: {name: "", usernameKey: username, passwordKey: password}
sets: []                  # a LIST, empty by default
fullEvery: 7d             # what an incremental set uses when it has no fullEvery
alerting: {enabled: true, maxAge: 26h, failedWindow: 1d}
networkPolicy: {enabled: true, dnsPeers: [], clickhousePeers: [], egress: []}
image: {clickhouse: {...}, s3cli: {...}, pullPolicy: IfNotPresent}
pollSeconds: 10           # between two reads of system.backups
activeDeadlineSeconds: 21600
```

A set:

```yaml
sets:
  - name: audit               # lowercase, digits, '-'; at most 32 characters; unique
    databases: [mydb]         # whole databases
    tables: [otherdb.events]  # and/or single tables, database.table. At least one of the two.
    schedule: "0 * * * *"
    mode: incremental         # full (default): every run is a full backup
    fullEvery: 7d             # incremental: a full when the latest full is older than this (m, h or d)
    retentionDays: 730        # required
    maxAge: 2h                # the stale alert's age; default alerting.maxAge
    suspend: false
    s3: {bucket: other, prefix: other}                          # any subset of the s3 block
    credentials: {existingSecret: {name: other-keys}}           # or an externalSecret block
```

The refusals are guards in the templates (the schema holds no conditional and no nested `required`, because a custom resource
built from it is sparse): a set with neither databases nor tables, without a schedule or `retentionDays`, a name used
twice, a set with no endpoint, bucket or credentials, an ExternalSecret without its store and remote keys, and the
NetworkPolicy enabled with sets but without `networkPolicy.clickhousePeers` and `networkPolicy.egress` (it would block every backup).

## Object layout, chains and what makes a backup good

```
<prefix>/<set>/<chain>/<backup>/   the backup's files, written by ClickHouse, and metadata.json written after it
```

A **chain** is one full backup and the incrementals taken on it. An incremental's `base_backup` is the latest FULL only,
never the previous incremental, so any one backup restores with two reads at most, and losing an incremental loses only
the incrementals after it. Ids sort in time order; a full's chain id is its own backup id.

A backup counts as good when `system.backups` says `BACKUP_CREATED` **and** its `metadata.json` was written. Only a
backup with a `metadata.json` is ever a base. A failed backup exits non-zero, has its partial objects removed (best
effort: a bucket lock may refuse), and the next run ignores whatever it left. `error` from `system.backups` is printed.

## `metadata.json`

```json
{"set":"audit","chain":"20261221T030000Z-1a2b3c4d","id":"20261221T040000Z-5e6f7a8b","kind":"incremental",
 "base":"20261221T030000Z-1a2b3c4d","start_time":"...Z","end_time":"...Z","clickhouse_version":"26.10.3.7",
 "size_bytes":123456,"rows":1750,
 "tables":{"mydb.events":{"rows_before":1750,"rows_after":1750,"exact":true}}}
```

**What a verifier may assert.** A backup is not one instant: each table is snapshotted when the backup reaches it, and a
table still being written keeps changing. So no single count can be compared with a restore, and the chart takes two,
`count()` of every MergeTree-family and Log-family table of the set just before the backup and just after it.

- `exact: true` (the two counts are equal: the table was not written during the backup): a restore holds **exactly**
  `rows_after` rows. Assert equality. Measured in `tests/backup-flow-docker.py`.
- `exact: false`: a restore holds a number from `rows_before` to `rows_after`, **inclusive**, provided the table was only
  appended to meanwhile. Assert `rows_before <= restored <= rows_after`, never equality. Measured: a table written to during
  the backup restored to a value in the bracket.
- Not covered: a table with a collapsing engine (Replacing, Summing, Aggregating, Collapsing) whose count changes as parts
  merge, a table that has rows deleted by TTL or mutations during the backup, and tables of other engines, views,
  materialized views and dictionaries (no rows of their own; a view's `TO` table is counted as itself). `rows` is the sum of
  `rows_after`. A verifier should assert only what is in `tables`.

## The run line

One JSON line on stdout per run, which the node collector ships to `otel_logs`:

```json
{"event":"krateo.backup.run","set":"audit","result":"success","reason":"","kind":"incremental","backup_id":"...","rows":1750,"bytes":123456,"duration_seconds":14}
```

`result` is `success` or `failed`. `reason` is empty on success and on failure one of `store_unreachable`,
`store_credentials`, `clickhouse_unreachable`, `backup_failed`, `metadata_failed`. `rows` and `bytes` are 0 on a failure.

## Time limit

The backup stage has its own limit, `backupTimeoutSeconds` (chart level, or per set; by default `activeDeadlineSeconds` minus 1800).
The server's S3 client retries a store it cannot reach, or whose certificate it does not trust, for a very long time: such a
backup does not fail, it stays in `CREATING_BACKUP`. Past the limit the stage cancels it on the server (`KILL QUERY` with the
backup's id, then reads `system.backups` once more and logs what it says), and the run logs a failed line with reason
`backup_timeout` and exits non-zero, so the failed alert fires. `activeDeadlineSeconds` stays as the last resort (it kills the pod
before a line can be written), so the render refuses a limit within 900 s of it. Not every stage is bounded: a hung plan or
finalize stage still ends at the deadline with no line.

## One server per run

`clickhouse.host` may be a headless service that answers with every replica, while `system.backups` is per server. The backup
stage resolves the name once, at its start, and uses that one address for every call of the run.

## One destination per set

A set writes to one object store, one bucket and one prefix. There is deliberately no second destination, replica or region setting.

## Pruning

At the end of a successful run, oldest chain first: a chain is deleted, whole, only when its **newest** backup's `end_time`
is older than `retentionDays`; its data first and `metadata.json` last, so a chain that could not be fully deleted still
looks like a chain. The newest complete chain is never deleted, whatever its age. Objects of other sets and other
prefixes are never listed. Leftovers of a failed full (a chain with no `metadata.json` at all) go after two days.

A chain is deleted by one `aws s3 rm --recursive` process (a plain DeleteObject per key, as every S3-compatible store has it;
no multi-delete, no version id, never a governance bypass), data first and then the `metadata.json` files. The CLI's exit status
is not trusted (it exits 255 on some client-side errors): the listing afterwards decides, and what is left is deleted again, three times at most.

A store may refuse a delete (a bucket retention lock answers 403): that is logged
(`prune: chain <id>: a delete was refused ...`), the run still succeeds, the chain is left as it was, and the next run tries again.

**Versioned buckets and Object Lock.** On a versioned bucket (every Object Lock bucket is one) a delete without a version id
succeeds by writing a delete marker, and the version, with its space, stays. The key is no longer listed, so the planner and the
pruner treat the chain as gone, and ClickHouse itself leaves one marker per backup (it deletes its own lock file). The prune line
therefore says `objects no longer listed` and not `freed`, and reports `versions_kept=<n>`: the noncurrent versions still stored
under the chain (`unknown` if the writer may not list versions). The space comes back only when the bucket has a lifecycle
rule that expires noncurrent versions, and for a locked bucket that rule has to expire them after the lock period ends: a chain
deleted at `retentionDays` and locked for the same time is released by the rule some days later. Set the rule's age to the lock
period, never below `retentionDays` plus the full interval. The chart never lists or deletes by version, so the writer needs
neither `s3:DeleteObjectVersion` nor `s3:BypassGovernanceRetention`.

Only a plain bucket has been tested so far (see the pull request for what is still open on versioned and locked ones).

## Secrets

Credentials come from an existing Secret by reference, or from an ExternalSecret the chart renders from values (a store reference
and two remote entries with an optional property each, `apiVersion: external-secrets.io/v1`). They reach a container as environment variables only.

- **To ClickHouse:** the BACKUP statement carries the keys, `S3('url', 'key', 'secret')`, and goes to the client on standard
  input, written by shell builtins. The client reads its user and password from `CLICKHOUSE_USER` and
  `CLICKHOUSE_PASSWORD`. No key is ever an argument.
- **Named collection, not used.** A named collection would keep the keys out of the statement, but a collection comes
  from server configuration this chart does not own, or from `CREATE NAMED COLLECTION`, which stores the keys on the server's disk.
  Keys in the statement are used instead because ClickHouse masks them, and the masking is measured:
  `tests/backup-secrets-docker.py` finds `'<access key id>', '[HIDDEN]'` in `system.query_log`, finds the secret key and the
  ClickHouse password nowhere (stage output, the server's stdout and log files, every `system` table including `query_log`,
  `text_log`, `backups`, `backup_log`, every object in the bucket, and the argument vector of every `clickhouse-client` and
  `aws` call), including the wrong ones given to the failing runs, and finds a planted string in each of those places so a
  silent scan cannot pass. Only the secret key is masked. The access key **id** is not: it appears in clear in `system.query_log`,
  in `system.backups` and in error messages (the error text of a failed backup is logged by the run); it cannot authenticate alone.
- **A named collection later:** if the server is given one (for example `backup_s3`), the statement becomes `S3(backup_s3, ...)`
  and the keys leave the statement altogether; that is a change to the chart that owns ClickHouse's configuration.

## The ClickHouse user

The user holds exactly this, one statement (a `users.d` user reads one `grants` item), shown for a set with one database and one
table. Repeat the `BACKUP, SELECT ON ...` pair for each database and table of every set:

```sql
GRANT BACKUP, SELECT ON mydb.*, BACKUP, SELECT ON otherdb.events,
      READ, WRITE ON S3, SELECT ON system.backups
```

Measured on ClickHouse 26.10.3.7 (`tests/backup-failures-docker.py`, a `users.d` user loaded the way `krateo-observability`
defines its users, then one SQL user per missing element):

| element | why | without it |
|---|---|---|
| `BACKUP ON <db>.*` or `<db>.<table>` | the backup of that object | refused (ACCESS_DENIED) |
| `WRITE ON S3` | `BACKUP ... TO S3` | refused: `it's necessary to have the grant WRITE ON S3` |
| `READ ON S3` | an incremental reads its `base_backup` | an incremental is refused; a full works |
| `SELECT ON system.backups` | the run reads its own backup's status | the status cannot be read |
| `SELECT ON <db>.*` or the table | this chart's row counts | `count()` is refused; **`BACKUP` itself does not need it** |

It cannot drop, insert into or alter anything (tested). Not measured: a `DatabaseReplicated` database (the operator's `default`), which may need
more; measure it on the cluster before the first backup of one.

## Restore

The restore check itself is separate work; this is the command. Pick the backup: the newest chain is the greatest id under
`<prefix>/<set>/`; its newest backup is the greatest id under that, which has a `metadata.json`. The backup's
`<url>` is `<endpoint>/<bucket>/<prefix>/<set>/<chain>/<backup>`. An incremental restores the full state in ONE `RESTORE`
(ClickHouse reads its base itself); never restore the full and then the incrementals on top of it.

```sql
-- into a scratch database
CREATE DATABASE scratch;
RESTORE DATABASE mydb AS scratch FROM S3('<url>', '<access key id>', '<secret key>');
RESTORE TABLE otherdb.events AS scratch.events FROM S3('<url>', '<access key id>', '<secret key>');

-- into an empty target: the database does not exist (dropped, or a new server)
RESTORE DATABASE mydb FROM S3('<url>', '<access key id>', '<secret key>');
```

The restoring user needs `READ ON S3` and the restore privileges; it writes nothing to the store. Then compare each table's
`count()` with `metadata.json` as above.

- **Restoring again on top appends.** `allow_non_empty_tables = 1` adds the backup's rows to what is there, so a second restore of the
  same backup doubles them (measured). Restore into a database that does not exist, or drop it first.
- **Materialized views must not fire on restored data, and a view must not write to a live table.** `RESTORE` writes parts,
  it does not insert, so restored rows are not run through a view (measured: the scratch target held the events counted once).
  `RESTORE DATABASE a AS b` rewrites a view whose `TO` table is in the same database to point at `b`'s table (measured).
  A view whose `TO` table is in ANOTHER database keeps pointing at the live one, so any later insert into the restored source
  table in the scratch database lands in a live table (measured). Restore into a scratch database only the tables a check needs,
  or `DROP VIEW` such views in the scratch database before anything writes to it.
- A dictionary restores with its database and answers (measured); one with a `SOURCE` that names a live table reads the live table.

## The alerts

Two per set that is not suspended, over the run line (container logs must reach `otel_logs`; the Alert CRD comes from
alert-provider-crd, so install after it or set `alerting.enabled: false`):

- `<set>-failed`: a `result=failed` line with no `success` line after it, in `alerting.failedWindow`. A later success clears it.
- `<set>-stale`: no `success` line within the set's `maxAge`, **including none ever and a job that never ran**.

Why the second one is built the way it is. An alert that counts success lines (`below 1`) can only look as far back as its
HyperDX interval, which is at most a day, so a `maxAge` of 26 hours or three days cannot be expressed that way. And it must
fire when no line has ever existed, which a rule that waits for a line to go missing cannot do. So the Alert counts the log
pipeline's own rows (`below 1`, 15 minutes), gated by one sentence in its `where`: "a success line of this set exists in the
last `maxAge`":

```
(SELECT count() FROM otel_logs WHERE <this set's success line> AND Timestamp >= now() - INTERVAL <maxAge> SECOND) > 0
```

With such a line the gate is true, the rows count, and the alert is quiet. With none, however it came about (the job never
ran, its pod never started, every run failed, the CronJob is suspended, deleted or was never installed), the gate is false,
the count is 0 and `below 1` fires. HyperDX reads a window with no rows as 0 (docs/alerts.md, "No data"), which is what
turns the empty window into the alarm. `tests/backup-alerts-docker.py` runs both `where`s in ClickHouse over an empty table, a table
with the pipeline's other rows, one with only failed runs, a success older and younger than `maxAge`, another set's success,
another service's line, and a `maxAge` of three days. Limits: the same rows are absent when the log pipeline itself is down,
and then every `stale` alert fires together with `sre-telemetry-pipeline-stalled`, as every `below` rule on logs does;
the `where` matches `ServiceName` to the chart's name label as the sibling charts do and that is not verified against a live
collector here.

## Network

The object store is reached by the ClickHouse **server**, not only by the Job: the BACKUP and RESTORE statements run there. Egress
from the ClickHouse pods to the store must be allowed too (this chart's NetworkPolicy covers the Job pods only), and a certificate
the server does not trust shows up there, as a backup that stays in `CREATING_BACKUP` until the time limit cancels it.

## Alert limits on log retention

The stale alert looks back `maxAge` in `otel_logs`. A `maxAge` that is not shorter than `alerting.logRetention` (default 7d, keep it
equal to the real table TTL) would fire for ever on a healthy set, so the render refuses it for every set that is not suspended.

## Not covered by this release

MongoDB dumps, the security-log table, the retention change of the audit table, and the restore check. The ClickHouse user
and the TTL of the tables belong to `krateo-observability`: the grant above is documented, not created.
