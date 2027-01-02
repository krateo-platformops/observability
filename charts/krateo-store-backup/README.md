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
| `...-<set>-copies-missing` Alert | only with `copiesCheck.enabled` (default false) and `alerting.enabled`, per set that is not suspended: its earlier copies are not listed any more |
| `...-<set>-failed`, `...-<set>-stale` Alerts | per set that is not suspended, `alerting.enabled` (default true) |
| `...-<set>-cleanup` CronJob and Alert, `...-scripts-frequent` ConfigMap | only with a set of `mode: frequent` ("A frequent set") |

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
  pathStyle: true         # <endpoint>/<bucket>/<key>; false = <bucket>.<host>/<key> (bucket must be a DNS label)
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
alerting: {enabled: true, maxAge: 26h, failedWindow: 1d}   # failedWindow has no effect since 0.1.2
networkPolicy: {enabled: true, dnsPeers: [], clickhousePeers: [], egress: []}   # egress: [{cidr: 203.0.113.0/24, ports: [443]}]
image: {clickhouse: {...}, s3cli: {...}, pullPolicy: IfNotPresent}
pollSeconds: 10           # between two reads of system.backups
timeZone: Etc/UTC         # the zone every set's `schedule` is read in (CronJob spec.timeZone, an IANA name)
activeDeadlineSeconds: 21600
```

A set:

```yaml
sets:
  - name: audit               # lowercase, digits, '-'; at most 32 characters; unique
    databases: [mydb]         # whole databases
    tables: [otherdb.events]  # and/or single tables, database.table. At least one of the two.
    exceptTables: [mydb.a_dictionary]   # left out of a whole database of `databases` (BACKUP ... EXCEPT TABLES); the database must be in `databases`, and at most one database may have entries
    schedule: "0 * * * *"
    mode: incremental         # full (default): every run is a full backup; frequent: a second set beside another, see "A frequent set"
    fullEvery: 7d             # incremental: a full when the latest full is older than this (m, h or d)
    retentionDays: 35         # required; a recovery window, see "How long to keep backups"
    maxAge: 2h                # the stale alert's age; default alerting.maxAge
    suspend: false
    copiesConfirmedAt: "2027-01-05T10:00:00Z"   # only with copiesCheck, after an alert: see "When earlier copies are not listed any more"
    s3: {bucket: other, prefix: other}                          # any subset of the s3 block
    credentials: {existingSecret: {name: other-keys}}           # or an externalSecret block
```

The refusals are guards in the templates (the schema holds no conditional and no nested `required`, because a custom resource
built from it is sparse): a set with neither databases nor tables, without a schedule or `retentionDays`, a name used
twice, a set with no endpoint, bucket or credentials, an ExternalSecret without its store and remote keys, and the
NetworkPolicy enabled with sets but without `networkPolicy.clickhousePeers` and `networkPolicy.egress` (it would block every backup).

**All times are in this time zone; the default is UTC** (`timeZone: Etc/UTC`, the CronJobs' `spec.timeZone`, Kubernetes 1.27 or later). Without it the clock of the control plane decides when `"0 2 * * *"` is.

## Address style

`pathStyle: true` (the default) addresses an object as `<endpoint>/<bucket>/<key>` and suits MinIO and most self-hosted stores. A
virtual-hosted-style store (`<bucket>.<host>/<key>`) needs `pathStyle: false`, per chart or per set. Two programs address the
store, and the chart gives both the same style: ClickHouse is given the URL (`<scheme>://<bucket>.<host>/<key>`), and the AWS CLI
is configured with `addressing_style = virtual`. They could still disagree on one thing: the CLI falls back to path style for a
bucket name that is not a DNS label (a dot, an upper-case letter, an underscore, under three characters), while ClickHouse
keeps the bucket in the host name. The render therefore **refuses `pathStyle: false` with such a bucket**. Tested without a
cluster in `tests/pathstyle-render.py`: for each style the URL ClickHouse is given is the request line the CLI sends.

## Object layout, chains and what makes a backup good

```
<prefix>/<set>/<chain>/<backup>/   the backup's files, written by ClickHouse, and metadata.json written after it
```

A **chain** is one full backup and the incrementals taken on it. An incremental's `base_backup` is the latest FULL only,
never the previous incremental, so any one backup restores with two reads at most, and losing an incremental loses only
the incrementals after it. Ids sort in time order; a full's chain id is its own backup id.

A backup counts as good when `system.backups` says `BACKUP_CREATED` **and** its `metadata.json` was written.
**What that proves, and what it does not.** It proves that ClickHouse wrote the backup and that the chart recorded it. It does **not** prove
that every byte in the store is the byte that was written, or that the source table was undamaged when it was copied: the backup copies a
table's files as they are, without reading them back, and a `RESTORE` that says success does not read them either (measured below). The proof that
a backup can be read is the step "After a restore" in the next section. **The backup job does not check the source either:** a table with one damaged byte in its data
file was backed up with `result: success` (measured, the same suite); `CHECK TABLE` on that live table does find it. **The backup job does not notice a damaged source, and no check runs before it:**
that would read every table once more every night, and on a damaged table it would hang for minutes. What finds a damaged source instead is the weekly
restore test, which restores every set and runs the step "After a restore" (`CHECK TABLE` and the full read) on each table, and for the audit tables the hourly verifier,
which reads every row anyway. So a damaged source is found within a week, and **the retention of the backups must be longer than the time between two restore tests**:
otherwise the last good backup can be pruned before the damage is found. Only a
backup with a `metadata.json` is ever a base. A failed backup exits non-zero, has its partial objects removed (best
effort: a bucket lock may refuse), and the next run ignores whatever it left. `error` from `system.backups` is printed.

## `metadata.json`

A real one, written by `tests/backup-replicated-docker.py` for an incremental backup of two ReplicatedMergeTree tables in a
DatabaseReplicated database (the `count_semantics` object, which defines every field in words, is left out here; it is in the file):

```json
{
  "set": "audit",
  "chain": "20261221T225807Z-3fa108ba",
  "id": "20261221T225812Z-2aa262be",
  "kind": "incremental",
  "base": "20261221T225807Z-3fa108ba",
  "start_time": "2026-12-21T22:58:13Z",
  "end_time": "2026-12-21T22:58:13Z",
  "clickhouse_version": "26.10.3.7",
  "size_bytes": 17961,
  "rows": 775,
  "tables": {
    "rdb.events": {"engine": "ReplicatedMergeTree", "row_ttl": false, "merges_rows": false,
                   "rows_before": 750, "rows_after": 750, "exact": true,
                   "rows_final_before": null, "rows_final_after": null, "final_exact": null, "note": null},
    "rdb.names":  {"engine": "ReplicatedMergeTree", "row_ttl": false, "merges_rows": false,
                   "rows_before": 25, "rows_after": 25, "exact": true,
                   "rows_final_before": null, "rows_final_after": null, "final_exact": null, "note": null}
  }
}
```

A backup is not one instant: each table is snapshotted when the backup reaches it, and a table still being written keeps changing.
So no single count can be compared with a restore, and the chart takes two, `count()` of every MergeTree-family and Log-family
table of the set just before the backup and just after it. A table of a merging engine, or with a row TTL, changes its own row
count when a merge runs, so a plain count is not comparable either. What a verifier may assert, per table, in this order:

| the table | assert | measured in |
|---|---|---|
| `exact: true` (MergeTree, Log and Replicated forms; no row TTL; the two counts equal) | the restore holds **exactly** `rows_after` | flow, replicated |
| `exact: false`, `merges_rows: false`, `row_ttl: false` (written during the backup) | `rows_before <= restored <= rows_after`, only if the table was only appended to meanwhile; never equality | flow |
| `merges_rows: true` (Replacing, Summing, Aggregating, Collapsing, VersionedCollapsing, and their Replicated and Shared forms) | `count() FINAL` of the restore equals `rows_final_after` when `final_exact` is true, else lies from `rows_final_before` to `rows_final_after`; the plain count only if merges are stopped (below) | counts |
| `row_ttl: true` | no count is exact while TTL merges can run; with `SYSTEM STOP TTL MERGES` before the restore the plain count equals `rows_after` | counts |
| any count `null` | nothing: `note` says why (a count failed, or FINAL was skipped above `finalCountMaxRows`) | counts |

`exact` is **false** for every merging engine and every table with a row TTL, even when the two counts are equal, because a merge can
change the number on the source or on a restored copy at any time. `final_exact` is true only where both FINAL counts exist and are
equal, and the table has no row TTL. The `engine` and `row_ttl` fields tell the verifier which row of the table applies without
looking at the server. `rows_final_*` is `null` for engines where FINAL means nothing.

**Stop merges first, on the tables.** Nothing may merge between the restore and the count. A `SYSTEM STOP MERGES` with no table, run on the
empty throwaway server, did NOT hold in CI (an AggregatingMergeTree came back with its merged 40 rows instead of 80: it only reaches tables that
exist when it runs, and RESTORE creates them afterwards). The way that holds, measured (`tests/backup-counts-docker.py`): create the tables
first (the source's `SHOW CREATE TABLE`), run `SYSTEM STOP MERGES db.t` for each (it also stops the TTL merges of a row-TTL table; add
`SYSTEM STOP TTL MERGES db.t` to be sure), then restore each with `SETTINGS create_table = 'must-exist'` (add `allow_different_table_def = 1` if the
engine differs, as for a Replicated table on a server without Keeper). With that, a ReplacingMergeTree with 3 duplicate parts, an
AggregatingMergeTree and a table with expired TTL rows restore to exactly the recorded `rows_after` (300, 80, 50) and their FINAL counts equal
`rows_final_after` (100, 40). Without the stop an `OPTIMIZE` on the restored Replacing table brings the plain count from 300 to 100.

**Bounds.** Each count runs with its own `max_execution_time` (`counts.maxSeconds`) and `max_memory_usage` (`counts.maxMemoryBytes`),
so it cannot hurt the server, and a count that fails is `null` with a `note`, never a failed backup. `count() FINAL` is skipped above
`counts.finalMaxRows` rows (a set may set `finalCountMaxRows`; 0 never counts FINAL). The default, 10,000,000, is a provisional bound and
not a measurement: how long FINAL takes and how much memory it needs at 10, 50 and 70 million rows has not been measured yet. For a table
too large to FINAL, a set can name a time column, `dayColumns: {db.table: column}` (a time column of that table); the metadata then also carries `day` (the UTC day BEFORE the last complete one, because
rows can still arrive for yesterday) with `rows_day_before`, `rows_day_after` (count of that day's rows, FINAL for a merging engine) and
`day_comparable`, true when the two are equal. If they differ, rows arrived for that day during this backup: the day count is not comparable for
this run, which is recorded and never a failure. A table without a `dayColumns` entry gets the FINAL count of the whole table, within `finalMaxRows`.

## The run line

One JSON line on stdout per run, which the node collector ships to `otel_logs`:

```json
{"event":"krateo.backup.run","set":"audit","result":"success","reason":"","kind":"incremental","backup_id":"...","rows":1750,"bytes":123456,"duration_seconds":14,"store_retries":0}
```

`result` is `success` or `failed`. `reason` is empty on success and on failure one of `store_unreachable`,
`store_credentials`, `clickhouse_unreachable`, `backup_failed`, `backup_timeout`, `query_limit`, `metadata_failed`, `secret_in_definition`, `table_missing`, `deadline`. `rows` and `bytes` are 0 on a failure. `store_retries` counts the repeats of store calls in the run (see "Store retries"). Reason `deadline`: the Job's time limit (`activeDeadlineSeconds`) stopped the run; the stage that was running writes this line itself when the pod gets TERM (the log says which stage). A backup that ClickHouse was still writing is not cancelled by that; the next run starts from the store's own state.

## The copies lines

With `copiesCheck.enabled: true` (off by default) every run of a full or incremental set also writes what it finds in the store before it does anything, and what it leaves there:

```json
{"event":"krateo.backup.copies","set":"audit","at":"start","place":"https://s3.example.net/backups/pre/audit","chains":6,"newest":"20261221T030000Z-1a2b3c4d"}
```

`at` is `start` (written by the plan stage, in every run that could read the store) or `end` (only in a successful run: after the backup, and once more before each chain that pruning removes).
`chains` counts the chains up to the newest complete one of which something is still listed (some stores keep naming a folder whose objects are all hidden; such a folder isn't counted, at the price of one short listing for each chain), `newest` is that chain's id, empty when there is none, and `place` is the address the set writes to.
The job itself compares nothing: it has no memory of earlier runs, and its ClickHouse user may not read the logs. The alert `<set>-copies-missing` compares the lines.

For a set with `mode: frequent` the **clean-up job** writes the lines, not each copy: once at its start, before each good copy it removes, and at its end. There `chains` is the number of good copies (each has a
`metadata.json` and stands alone), and `newest` is the newest of them. What the clean-up removes by the set's own `retentionDays` is counted, so a copy that has reached its age does not fire the alert. The set has its own path, or its own
bucket, and so its own `place`: the lines of the two sets are never compared with each other. The comparison happens once per clean-up, so within about an hour with the default `cleanupSchedule`.

## When earlier copies are not listed any more

The alert `<set>-copies-missing` fires when a run finds fewer chains than the line before it says were there, or a newest complete chain that is older (or none at all). For a frequent set read "clean-up" for run and "good copy" for
chain. What the set itself clears is counted. The run takes its backup as usual, a full one if it finds no base.

**What doesn't fire it:** the first run ever, a new set, and a set that was given another store, bucket or prefix: there is no earlier line for that place, so there is nothing to compare. To confirm
that a changed place is the wanted one, look at the lines after the next run:
`SELECT Timestamp, JSONExtractString(Body, 'at') AS step, JSONExtractInt(Body, 'chains') AS chains, JSONExtractString(Body, 'place') AS place FROM otel_logs WHERE ServiceName = 'krateo-store-backup' AND JSONExtractString(Body, 'event') = 'krateo.backup.copies' AND JSONExtractString(Body, 'set') = '<set>' ORDER BY Timestamp DESC`
shows the new `place` with `chains` 0 at its first start and 1 at its first end. The copies at the old place stay there; no set clears them any more.

**If it was wanted** (somebody cleared the place by hand), set the set's `copiesConfirmedAt` to the time of now, in UTC. What went missing before it is left out; what goes missing later still fires. Without it the
alert stays until the finding is 7 days old (or older than `alerting.logRetention`).

**Limits.** The comparison starts with the second run after `copiesCheck` was turned on. If it was off for a while and is turned on again within `alerting.logRetention`, chains cleared in between count as missing: set
`copiesConfirmedAt` to a time after the first run. A line that never reached `otel_logs` can matter: if the last line of a run that cleared a chain is lost, the next run seems to have
lost that chain. Two runs of one set at the same time (a Job started by hand beside the schedule) can do the same when both clear. For the same reason don't start a frequent set's clean-up by hand while its own one runs. Chains younger than the newest complete one are not counted.

**Bringing hidden copies back.** A store that keeps old versions answers a delete with a delete marker: the file is no longer listed, and its content stays until the store's own rule for old versions removes it. So first of
all leave that rule alone, or lengthen it. Then, with a key of whoever administers the store (it needs `s3:ListBucketVersions` and `s3:DeleteObjectVersion`; the keys of the sets have no use for the second),
count what was hidden since the last time everything was there (`AT`, UTC; `P` is `<prefix>/<set>/`):

```sh
# BEGIN hidden-count
aws --endpoint-url "$ENDPOINT" s3api list-object-versions --bucket "$BUCKET" --prefix "$P" --output text --query "DeleteMarkers[?LastModified>='$AT'].[Key, VersionId]" | grep -v '/\.lock' | grep -vc '^None$'
# END hidden-count
```

and remove those markers. This deletes no content: each file is listed again with the content it had.

```sh
# BEGIN hidden-back
aws --endpoint-url "$ENDPOINT" s3api list-object-versions --bucket "$BUCKET" --prefix "$P" --output text --query "DeleteMarkers[?LastModified>='$AT'].[Key, VersionId]" | grep -v '/\.lock' |
  while read -r key version; do
    [ -z "$version" ] || aws --endpoint-url "$ENDPOINT" s3api delete-object --bucket "$BUCKET" --key "$key" --version-id "$version" >/dev/null || echo "not brought back: $key"
  done
# END hidden-back
```

The `.lock` files are left out: each backup removes its own when it ends. Chains that the set had cleared since `AT` come back too, and the next successful run (for a frequent set: the next clean-up) clears them again. Then restore the newest of the copies that came back
("Restore") before you call it done; the reader's key is enough for that. A file that was written over since `AT` has its old content as an older version, which has to be copied on top
(`aws s3api copy-object --copy-source "<bucket>/<key>?versionId=<old version>"`, files up to 5 GB). `tests/backup-copies-docker.py` runs both blocks above as they stand here, on MinIO; on another store try them
with made-up data first.

## A table or database that is not there

Before anything is started, the backup stage checks that every database and every table named by the set exists. If one does not, the run fails
with the reason `table_missing`, **all** missing objects named in one line of the pod's log (`table default.krateo_audit_checkpoint doesn't exist; database foo doesn't exist`), and nothing is written to the store.
`system.tables` lists only what the ClickHouse user may see, so an object the user has no grant on is reported the same way (the text says so). The usual cause is a set that names a table of a later release
of another chart: a set that names the checkpoint table fails until `krateo-audit-worm` 0.2.0 is installed **with `checkpoint.enabled: true`**.

| table | created by | from release |
|---|---|---|
| `default.krateo_audit` | the audit exporter of `otel-collector-daemonset`, at its start | 0.1.11 |
| `default.krateo_audit_worm` and its materialized view | `krateo-audit-worm` | 0.1.0 |
| `default.krateo_audit_seal` | `krateo-audit-worm` | 0.1.0 |
| `default.krateo_audit_checkpoint` | `krateo-audit-worm`, only when `checkpoint.enabled` is true (without it the seal script returns before it creates the table) | 0.2.0 with `checkpoint.enabled: true` |
| the `showback` database (all its tables) | the showback program at its start (`MIGRATE=true`) | the first showback that has the table; see the version rule in the restore recipe |

A set that is to survive an older audit-worm lists only the tables that exist there; add the checkpoint table only when 0.2.0 is installed with `checkpoint.enabled: true`. **The default set of audit tables has three: `krateo_audit`, `_seal` and `_worm`**; copy a set with four only on an installation whose signed head is on, or it fails with `table_missing`. A backup made without a table does not hold it, and the restore names only what the backup holds (step 5).

## Store retries

Requests the store refuses for a short time are repeated for at least `s3.retry.seconds` (default 60). Every call the chart makes with the AWS CLI (the plan stage's reads, the write of `metadata.json`, the prune) that fails with an error that may pass (HTTP 500, 502, 503 or 504, SlowDown, ServiceUnavailable, InternalError, a timeout, a refused or reset connection) is tried again every `s3.retry.pauseSeconds` (default 3) until that time has passed since the call began; then it fails with the store's own error. Inside each attempt the CLI makes `s3.retry.maxAttempts` of its own (default 3, the CLI's standard mode; its legacy mode was measured not to repeat a 503 at all, so the mode is not a value), each with a read timeout of `s3.retry.readTimeoutSeconds` (30) and a connect timeout of `s3.retry.connectTimeoutSeconds` (10). The longest one call can take is `seconds` + `pauseSeconds` + `maxAttempts` x (`readTimeoutSeconds` + `connectTimeoutSeconds`) + 10 s, 193 s with the defaults, 10 s of it an allowance for the CLI's own waits between its attempts (measured at most 2.08 s for three attempts against a store answering 503 SlowDown, 0.22 s against 503 ServiceUnavailable, ten runs each); the render refuses values that allow 900 s or more, the room kept before `activeDeadlineSeconds`.

A refusal (`AccessDenied`, an invalid key, a bad signature), a key that is not there and any other 4xx are final answers and are never repeated. When a call fails the reason is `store_unreachable` (a read) or `metadata_failed` (the put), or `store_credentials` for a refusal, and the failure is logged once with the CLI's error (`store: the call failed (exit 255): ...`). Every repeat is logged (`store: attempt N failed ...`) and counted: the run line's `store_retries` is the number of repeats in the run, a true count.

Before 0.1.7 the chart wrapped these calls in three attempts of its own, with pauses of 2 s and 6 s; they are now the time loop above.

What bounds a backup's data upload is not a value of the CLI's: it is `backupTimeoutSeconds` (the chart cancels the backup and logs `backup_timeout`) and, last, `activeDeadlineSeconds`, which ends the Job with a last line (`deadline`).

The data upload of a backup (`BACKUP ... TO S3`) is not the CLI. It is ClickHouse's own S3 client, which reads none of these values and has its own retry settings. `tests/store-refusal-docker.py` lists the server's settings whose names contain `retry` and shows what a real small backup does when the store refuses for 12 s; read its output before relying on either. `tests/backup-retry-docker.py` fails the calls of a shimmed client.

## Time limit

Two limits can stop a backup. The chart's own, below, logs `backup_timeout`. The ClickHouse user's profile may carry a
`max_execution_time` too, and the server stops even an `async` backup with it (code 159, `TIMEOUT_EXCEEDED`); that also logs
`backup_timeout`, and the detail of the failed line says that the user's profile stopped it, so the fix is the profile and not the
store. The platform's `backup` profile allows 6 hours.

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

## How long to keep backups

Keep backups for a **short recovery window** (35 days in the examples), not as long as the data. A backup is a full copy of the
table, so a row deleted from the table by its row TTL after N days is still in every backup taken before that, for as long as the
backup is kept: a row can live up to **N + `retentionDays` + the length of one chain** ("up to six weeks" with the examples' 35 days
is not a fixed number, it is that sum). A chain is pruned whole, when its **newest** backup is older than `retentionDays`, so the
last copy of a row leaves the store only when the chain holding it has ended and then aged out. The length of a chain is the set's
`fullEvery` (7 days by default: a new full starts a new chain) plus any delay before a full succeeds; with the example's 35 days and the default weekly `fullEvery` a row is
gone from the backups at the latest N + 35 + 7 = N + 42 days after it was written, plus up to one schedule interval, because
pruning runs only at the end of a successful run. **What makes it longer:** a full backup that fails. The old chain then keeps
growing and is the newest complete chain, which pruning never deletes whatever its age, and nothing in the chart sets an upper limit:
the bound above holds only while full backups succeed (the `failed` and `maxAge` alerts are what tell you when they do not). The
leftovers of a failed full (no `metadata.json`) are removed after two days and do not count.
A long `retentionDays`, or a bucket lock for as long as the data's own retention, therefore does not
shorten anything, it lengthens how long data that should be gone can still be read. Rows that must be kept longer than their retention belong in
the audit-worm export, not in backups. Choose `retentionDays` for the longest time back you would restore to
(plus `fullEvery`, because a chain is only pruned whole), and lock a bucket, if at all, for that time.

## One destination per set

A set writes to one object store, one bucket and one prefix. There is deliberately no second destination, replica or region setting.

## A frequent set

An ordinary set runs once an hour or once a night. `mode: frequent` adds a second set beside it, with a copy every few minutes that is kept for a few days. It is off until a set names it:

```yaml
sets:
  - {name: audit, tables: [default.krateo_audit, default.krateo_audit_seal, default.krateo_audit_worm], schedule: "25 * * * *", mode: incremental, fullEvery: 1d, retentionDays: 35, maxAge: 2h}
  - {name: billing, databases: [showback], schedule: "42 * * * *", mode: incremental, fullEvery: 1d, retentionDays: 35, maxAge: 2h}
  - {name: audit-recent, mode: frequent, schedule: "1-59/5 * * * *", retentionDays: 3, frequent: {baseSet: audit}}
  - {name: billing-recent, mode: frequent, schedule: "4-59/5 * * * *", retentionDays: 3, frequent: {baseSet: billing}}
```

**What a copy is.** Every run is an incremental on the **newest good backup of the base set**, a full or an incremental. It never takes a full backup of its own, and never builds on another frequent copy. So
a restore reads at most three backups (the copy, the base set's incremental, its full), a copy that failed or was skipped changes nothing for the next one, and a copy holds only what is newer than the base set's last run.
Tables, store and key pair are the base set's; only `s3.bucket` and `s3.prefix` may differ, for a bucket with a shorter retention lock. The copies lie under `<prefix>/<set>/<day>/<backup>/`.

**Run the base set every hour.** The size of a copy is what was written, or merged into new files, since the base set's last backup. With an hourly base that is half an hour of data on average; with a nightly one half a day, and a large
merge then makes every copy until the next night as large as the merged file.

**What a merge does to a copy.** An incremental knows files, not rows: ClickHouse merges small parts into a larger one all the time, and the merged part is a new file with old rows. A copy after a merge stores the whole merged part again, and so does every further copy until
the base set has run. In a test of some hours under a steady load, with an hourly base, most copies were a few percent of the tables' size, and some, after a merge, a quarter to a half of it. In a table without partitions, such as
`krateo_audit_worm`, one merge can rewrite the whole table (ClickHouse's own limit is 150 GiB a merge); `krateo_audit` has one partition a day, so a merge there is at most one day.

**Will the largest copy fit?** It has `backupSeconds` (120 s): store speed x 120 must be more than the largest merge, for example 6 GB at 50 MB/s. A copy that does not fit ends with `backup_timeout`, and so do the next ones until the base set has run, which has its own, longer limit: the newest copy is then
up to an hour old, plus the time that backup takes, and `<set>-stale` fires. Compare `stored_bytes` in the run lines with that product. If a merge can become too large, limit it on the table: `ALTER TABLE default.krateo_audit_worm MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = <bytes>`
(automatic merges only; parts that are already larger stay as they are; the table keeps more parts). The value must be **many times the size of a usual part** of that table: when only one or two parts fit under it, ClickHouse joins none of them, and the parts pile up.
Look at `SELECT quantile(0.5)(bytes_on_disk), max(bytes_on_disk), count() FROM system.parts WHERE active AND database = '<db>' AND table = '<table>'` before, and at the number of parts for a few days after.

**How much is missing after a loss.** One interval plus the time a copy takes: what was written after the start of the last good copy. With `1-59/5` that is a little over 5 minutes. Two things lengthen it. A large merge that meets a slow store makes the copies too large to end in
`backupSeconds`; `max_bytes_to_merge_at_max_space_in_pool` above bounds that. And while a backup of the base set, or of any other set, runs longer than `waitSeconds`, the frequent runs give up until it has ended: keep the base set's full shorter than the time you can afford to miss
(its `duration_seconds` is in the run line), and give the sets different minutes.

| setting of `frequent` | default | what it limits |
|---|---|---|
| `runSeconds` | 240 | the whole run, all steps. With the 30 s a pod has to end it must fit between two runs (the render refuses it otherwise), so a run never makes the next one drop out |
| `backupSeconds` | 120 | the copy itself; past it the copy is stopped on the server and the run fails with `backup_timeout` |
| `waitSeconds` | 45 | how long a run waits while ANY other backup or a restore runs on the server; then it gives up with `other_backup_running` |
| `alertInterval` | `5m` | how often `<set>-stale` is evaluated |
| `cleanupSchedule`, `cleanupSeconds` | `23 * * * *`, 1200 | when the clean-up job runs (every hour, every 2 or every 3 hours) and how long it may delete |

`clickhouse.queryTimeoutSeconds`, `clickhouse.connectTimeoutSeconds` and `s3.retry` are capped for such a set (20 s, 10 s, and 58 s for one store call), and `pollSeconds` is 2.

**No two runs at once.** One set never runs twice at a time (`Forbid`). Before its copy a frequent run looks into `system.backups` and waits for every other backup. The base set does not look: give it a minute at which no frequent run starts. The seal job of
`krateo-audit-worm` starts at minutes 0, 15, 30 and 45, its verifier at 7 and its comparison at 13, so `1-59/5` starts next to none of them and, with 240 s, ends before the next seal. Should a copy and a seal meet all the same, the copy is still sound: a seal covers rows that were
at least `seal.lagSeconds` (300 s) old when it was written, and the tables of one copy are read within seconds of each other. With signed heads (`checkpoint.enabled`) keep the minutes apart: a head is written right after its seal.

**When a run is missed, fails or is stopped.** Nothing has to be repeated: the next run holds everything. A run that could not start within `runSeconds` is left out. A copy whose job was killed has no `metadata.json`, is never chosen by a restore or as a base, and goes with the clean-up; if the server is still writing it, the next run stops it first.
More reasons in the run line: `no_base` (the base set has no complete backup yet), `base_version` (the ClickHouse server was upgraded since the base set's last backup: start the base set once after an upgrade), `other_backup_running`.
The line also carries `base`, `stored_bytes` and `stored_files`: what this copy put into the store. `bytes` is, for every set, what a restore of it writes.

**Alerts.** `<set>-stale` fires when no good copy has ended within `maxAge` (default `12m` for such a set), evaluated every `alertInterval`: with 5-minute runs one missed run is quiet, after two it fires 12 to 17 minutes after the last good copy ended.
`<set>-cleanup` fires when no clean-up has ended well for 6 hours. There is no `<set>-failed`. With `copiesCheck.enabled` there is `<set>-copies-missing` too, over the clean-up's lines ("The copies lines").

**Clean-up.** The CronJob `...-<set>-cleanup` deletes each copy by its own age, which its id carries, `metadata.json` first. The newest good copy always stays. It lists the objects of each day once, and skips a copy of which nothing is listed any more. It logs `{"event":"krateo.backup.cleanup","set":"...","result":"success|partial|failed","reason":"...","deleted":12,"refused":0,"duration_seconds":40}`.
On a bucket with versioning or a lock see "Pruning": the space comes back with the store's own rule.

**Row counts.** `metadata.json` has the same fields; `rows_before` and `rows_after` come from `system.tables` in one query and no table is read. `rows_final_*` is null: for a merging engine compare the number of distinct keys, or restore the base set's backup too.

### Which of the two to restore

Both sets hold the whole tables, not a part: **restore ONE copy, never one on top of the other.**

1. List the newest copy with a `metadata.json` of the frequent set (`<prefix>/<set>/<greatest day>/<greatest backup>`) and of its base set (`<prefix>/<base set>/<greatest chain>/<greatest backup>`), and read `start_time` in both files. **Take the one with the later `start_time`.** That is the newest state there is; it ends at that time.
   Look at the day before too when the greatest day has no copy with a `metadata.json`.
2. To go back to an earlier moment within `retentionDays` of the frequent set, take its last copy with a `start_time` before that moment; for anything older, the base set's.
3. If a copy of the frequent set cannot be read, take the one before it, and then the base set's newest: the base set does not depend on the frequent one.
4. The `RESTORE` statement is the one below with the chosen copy's URL. ClickHouse reads the backups it builds on by itself, so the key has to read both sets' paths (and both buckets).
5. **Room:** about 1.5 times `size_bytes` of the ONE copy you restore, plus 1 GiB. `size_bytes` already counts what the copy takes from the backups below it, so do not add those.
6. Follow "The whole cluster is gone" with that URL. Its step 2 suspends the jobs of both sets (`-l krateo.io/backup-set`). In step 9 run the **base set first**: until it has run, the frequent copies build on a backup of the old tables and are as large as the tables. Run it **once more when the merges of step 8 are finished**, for the same reason.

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

Measured on MinIO (`tests/backup-buckets-docker.py`) on a plain bucket, a versioned bucket and buckets with Object Lock and a one-day default retention, GOVERNANCE and COMPLIANCE, with the writer policy below and not the root key: ClickHouse's own writes succeed on all four (full and incremental), a restore with the read-only
key works on all three, pruning leaves 0 listed keys, and on the versioned and locked buckets reports the kept versions (48 and 52 in the test) and the
planner's next run is an incremental on the newest real chain, not on the hidden one. Other stores (a managed one, a different MinIO version) are not tested.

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

**Prerequisite: `krateo-observability` 0.1.113 or later.** That release gives the `backup` user's profile a
`max_concurrent_queries_for_user` of 8 (0.1.112 has 2, which allows one running set at a time). Sets that overlap on a user at its limit
fail with reason `query_limit` (ClickHouse code 202, `TOO_MANY_SIMULTANEOUS_QUERIES`), and the detail names the setting: stagger the
schedules or raise the limit. Tested with the platform's profile, two sets at once, in `tests/backup-profile-docker.py`.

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

It cannot drop, insert into or alter anything (tested). Measured on a `DatabaseReplicated` database with one replica and an embedded Keeper (`tests/backup-replicated-docker.py`): the same
statement is enough for a full and an incremental backup of its Replicated tables. Not measured: a Replicated database with more than one
replica.

## After a restore: prove the data can be read

`RESTORE` returning success is **not** proof. It writes the parts back; it does not read every column. A byte changed in the store
(or damaged in the source before the backup) was restored without a word (measured, `tests/backup-restore-fresh-docker.py`, one byte flipped in
the largest object of a backup in MinIO): `RESTORE` said success, `count()` equalled the number in `metadata.json`, and only a read of the column failed,
with `CHECKSUM_DOESNT_MATCH`. So every restore, and the weekly automatic one above all, ends with these steps for **each restored table**:

```sql
-- BEGIN verify-check
CHECK TABLE <db>.<table> SETTINGS check_query_single_value_result = 0
-- END verify-check
```
```sql
-- BEGIN verify-read
SELECT count(), sum(cityHash64(*)) FROM <db>.<table>
-- END verify-read
```

1. `CHECK TABLE ... SETTINGS check_query_single_value_result = 0` returns **one row per part** (`part_path`, `is_passed`, `message`); every `is_passed` must be 1.
   A part that does not pass is the damaged one, named.
2. The second statement reads **every column of every row** (`cityHash64(*)` hashes all of them), so a damaged block fails the statement; its `count()` is compared with `metadata.json`
   under the table of the previous section (`exact`: equal to `rows_after`; the other kinds: within their bounds).
3. The weekly check passes only if **both** end without an error and the count is the one `metadata.json` allows.

What each one finds, measured on one flipped byte in the store (ClickHouse 26.10.3.7, MinIO; `tests/backup-restore-fresh-docker.py`):

| step | finds the changed byte? | how it shows | time, 96 MB table, one part |
|---|---|---|---|
| `RESTORE` itself | no | says success | |
| `count()` against `metadata.json` | **no** | the count is the same | |
| `CHECK TABLE ... check_query_single_value_result = 0` | **yes** | the statement succeeds; the part's row has `is_passed` 0 and the checksum message | 0.2 s intact, 8.8 s with the damage |
| the full read (`sum(cityHash64(*))`) | **yes** | the statement fails with code 40, "Checksum doesn't match: corrupted data" | 0.2 s intact, 8.6 s with the damage |

The times are from a small test machine with the file in the page cache: about 2 s per GB for an intact table, which is a floor. A cold read goes at the disk's speed, and
on damaged data ClickHouse retries the read, so a damaged table is much slower than an intact one (8.8 s for the 96 MB above; 235 s for `CHECK TABLE` on a damaged live table). Give both statements a
`max_execution_time` (a throwaway server can take hours for a large table) and treat a timeout as a failure to investigate, not as a pass. Read the `is_passed` column: the `CHECK TABLE` statement itself does not fail when a part does not pass.


A hash taken at backup time would also find a table that was restored intact but differs from the source; `metadata.json` carries counts, not
hashes, so the read step cannot compare content with the source, only prove it can be read. What it cannot find: a change that keeps every checksum valid
(someone who rewrites a block and its checksum), or rows that were never in the backup (the counts catch some of those).

## Restore

Pick the backup: the newest chain is the greatest id under `<prefix>/<set>/`; its newest backup is the greatest id under that which has a
`metadata.json`. The backup's `<url>` is `<endpoint>/<bucket>/<prefix>/<set>/<chain>/<backup>`. An incremental restores the full
state in ONE `RESTORE` (ClickHouse reads its base itself, so the store key needs to read both); never restore the full and then the
incrementals on top of it. A restore needs only a store key that can **list and read** (the policy below); it was measured with such a key.

Three things a restore script must get right (each was a real fault in a first version of the restore test, which a green count did not show):

1. **Reading `metadata.json` into a query.** The file is pretty-printed JSON. Handed to ClickHouse as a query parameter it is read in the escaped
   text form, where a raw line break ends the value, so the query answers "lists no table" and nothing is restored. Double the backslashes and turn
   line breaks and tabs into spaces first (outside a JSON string they mean nothing; inside one JSON writes them as `\n` and `\t`), then check
   `isValidJSON` before reading any field, and stop with a message if it is not valid.
2. **Room, checked before the restore and never skipped silently.** The need is about 1.5 times the sum of `size_bytes` of the chain's `metadata.json`
   files up to the backup being restored, plus 1 GiB. Compare it with the volume's limit and with the free space of the node's volume, print all three, and stop
   with a code of its own when it does not fit. If a number cannot be worked out (the free space came out empty, or awk printed a large product as `9.4e+10`), stop:
   a check that cannot run must not read as a check that passed. Multiply in the shell, not in awk.
3. **Read the whole log of the good case.** A summary of "N of N checks passed" proves only that the checks ran; the good case's log shows what was restored
   (tables, rows against `metadata.json`, first and last record, parts that did not pass `CHECK TABLE`) and is read by a person once, top to bottom.

The restore the weekly check does is on its OWN throwaway server, never the platform's. Two cases, both measured
(`tests/backup-replicated-docker.py`, ClickHouse 26.10.3.7) on tables of a DatabaseReplicated database with Replicated engines:

**1. A bare server without Keeper (and without macros)** cannot create a Replicated table or database: `RESTORE DATABASE` and
`RESTORE TABLE` fail with "No macro 'shard' in config". It works if the tables exist first, with a plain engine and the same columns,
and the restore is told to use them and to accept the different engine:

```sql
CREATE DATABASE rdb;
CREATE TABLE rdb.events (ts DateTime, k UInt32, v String) ENGINE = MergeTree ORDER BY ts;   -- the source's columns and ORDER BY
SYSTEM STOP MERGES rdb.events;                                                              -- before the data arrives
RESTORE TABLE rdb.events FROM S3('<url>', '<read key>', '<read secret>')
  SETTINGS create_table = 'must-exist', allow_different_table_def = 1;
```

Without `allow_different_table_def` the restore stops with "The table has a different definition". The restored table is a plain
MergeTree with the source's data (full and incremental both measured, counts equal). The column list and ORDER BY come from the source
(`SHOW CREATE TABLE` on the source, or the backup's own definition file, see below); the restore check has to carry them. A table with
`PARTITION BY toDate(ts)` was restored this way with the same partitions and rows (`tests/backup-counts-docker.py`); a different primary key
than the one you give was not tested.

**The definition file lies in the backup that first contained it.** A backup holds each table's definition as
`<url>/metadata/<db>/<table>.sql`, but an incremental has that file only when the definition changed since its base: for the others it
is further down the chain, and reading it from the increment gives a 404. (`RESTORE` itself is not affected: it reads the chain.) Measured on a chain of one full and two increments (the table unchanged): `metadata/<db>/<table>.sql` was in the full only, and the two commands below found it from the last increment. So a restore
that creates the tables first looks in the base, which the increment's `metadata.json` names:

```sh
base=$(aws s3 cp s3://<bucket>/<prefix>/<set>/<chain>/<backup>/metadata.json - | jq -r .base)       # a full backup has no base: it is the id itself
aws s3 cp s3://<bucket>/<prefix>/<set>/<chain>/$base/metadata/<db>/<table>.sql -                    # not there: look in the later increments of the chain, newest first
```

**2. A server with an embedded Keeper** (`<keeper_server>` and `<zookeeper>` on localhost in `config.d`, and the `shard` and `replica` macros) can
restore the Replicated tables as they were:

```sql
RESTORE DATABASE rdb FROM S3('<url>', '<read key>', '<read secret>');          -- measured: the tables keep ReplicatedMergeTree
RESTORE DATABASE rdb AS scratch FROM S3('<url>', '<read key>', '<read secret>');   -- measured
```

A server with the macros but **no** Keeper fails with "Can't create replicated database without ZooKeeper" for `RESTORE DATABASE`, and works
only with the plain-tables-first form of case 1.

**On the platform's own server** (a person restoring by hand): `RESTORE DATABASE rdb AS rdb_copy` of a Replicated database FAILS with
"Replica r1 of shard 01 of replicated database at /clickhouse/databases/rdb already exists": it would join the source's replica set. Restore
table by table into an Atomic scratch database instead (measured, the source untouched):

```sql
CREATE DATABASE scratch;
RESTORE TABLE rdb.events AS scratch.events FROM S3('<url>', '<read key>', '<read secret>');
```

For a set of a plain (non-Replicated) database, the same two statements work for a whole database (`RESTORE DATABASE appdb AS scratch`) and
into an empty target (`RESTORE DATABASE appdb`).

- **Restoring again on top appends.** `allow_non_empty_tables = 1` adds the backup's rows to what is there, so a second restore of the
  same backup doubles them (measured). Restore into a database that does not exist, or drop it first.
- **Materialized views must not fire on restored data, and a view must not write to a live table.** `RESTORE` writes parts,
  it does not insert, so restored rows are not run through a view (measured). `RESTORE DATABASE a AS b` rewrites a view whose `TO`
  table is in the same database to point at `b`'s table (measured). A view whose `TO` table is in ANOTHER database keeps pointing at the
  live one, so any later insert into the restored source table in the scratch database lands in a live table (measured). Restore into a
  scratch database only the tables a check needs, or `DROP VIEW` such views before anything writes to it.
- A dictionary restores with its database and answers (measured); one with a `SOURCE` that names a live table reads the live table.
- **A table with an expiry (a row TTL): renew the expiry dates before expiry runs.** See the next section.

## Restoring a backup made with a shorter retention period: renew the expiry dates first

ClickHouse stores each part's expiry date in the part. A restore brings the parts back **with the dates they had in the backup**; it does not compute them again from the table they
are restored into. So when the table keeps its rows longer than it did when the backup was made (365 days then, 732 now), the restored rows still expire after 365 days, and the first
run of the expiry removes the older ones at once, although the table's definition says 732.

**The order that keeps every row the table's own period still covers** (measured on `krateo_audit`, ClickHouse 26.10.3.7; `tests/backup-restore-expiry-docker.py` cuts these statements out of this file and runs them in the order they have here).
The table exists already, with the retention period it is to have.

1. **Hold merges and expiry on the table:**
```sql
-- BEGIN expiry-hold
SYSTEM STOP MERGES default.krateo_audit;
SYSTEM STOP TTL MERGES default.krateo_audit
-- END expiry-hold
```
2. **Restore into it:**
```sql
-- BEGIN expiry-restore
RESTORE TABLE default.krateo_audit FROM S3('<url>', '<read key>', '<read secret>') SETTINGS create_table = 'must-exist', allow_different_table_def = 1, allow_non_empty_tables = 1
-- END expiry-restore
```
3. **Start the merges, not the expiry, and renew the dates** (the renewal is a change of the parts, which waits while merges are stopped):
```sql
-- BEGIN expiry-renew
SYSTEM START MERGES default.krateo_audit;
ALTER TABLE default.krateo_audit MATERIALIZE TTL
-- END expiry-renew
```
4. **Wait until it has ended.** Repeat until this prints **0**; if it does not get there, read `latest_fail_reason` in `system.mutations`:
```sql
-- BEGIN expiry-wait
SELECT count() FROM system.mutations WHERE database = 'default' AND table = 'krateo_audit' AND NOT is_done
-- END expiry-wait
```
5. **Ask for old dates.** `<days>` is the number in the table's own definition (`SHOW CREATE TABLE`). `old_dates` must be **0**. Anything else: do not go on, repeat from step 3:
```sql
-- BEGIN expiry-check
SELECT countIf(delete_ttl_info_max < toDateTime(toDate(partition)) + INTERVAL <days> DAY) AS old_dates, count() AS parts FROM system.parts WHERE database = 'default' AND table = 'krateo_audit' AND active AND rows > 0
-- END expiry-check
```
6. **Only now start the expiry:**
```sql
-- BEGIN expiry-start
SYSTEM START TTL MERGES default.krateo_audit
-- END expiry-start
```

- **A server restart ends the hold.** `SYSTEM STOP MERGES` and `SYSTEM STOP TTL MERGES` are not stored: after a restart, merges and expiry run. Do not restart ClickHouse between steps 1 and 6, and do nothing that
  makes its operator restart it. If it happens before step 5 has printed 0, run step 1 again at once and compare the row count with `metadata.json`. If no row is missing, go on from step 3. If rows are missing, **stop**: leave the table as it is
  and restore the backup into a second table (created first, with the right period, the same steps) to compare. Restoring on top would double the rows that are still there. Empty the table and begin again **only** if it held nothing of its own before the restore;
  in the recipe for a whole cluster `krateo_audit` does hold the fresh platform's own records, so it must not be emptied there. This is read in ClickHouse's source, not measured. The hold is also per server: with more than one replica, set it on each (not measured).
- **The renewal itself removes rows that are past the table's own, new period,** also while expiry is held (measured, `tests/backup-restore-fresh-docker.py`); all others stay. So compare the row count with `metadata.json` **before** step 3.
- **If the table does not exist,** `RESTORE` makes it with the retention period **of the backup**, and expiry runs before anybody can hold it (measured). So create the table first, with the period it is to have.
- **A backup made after the renewal** carries the new dates (measured).
- **Room and time.** The renewal works through every part of the table, and the next incremental backup may hold the changed parts again. How long it takes and how much room it needs on a large table was not measured.
- **Other tables with an expiry** (`otel_logs`, `otel_traces`, the metrics tables, a security log table, a table of your own): the date is stored in the part for them too, so use the same order. **Not measured** for them. The question of step 5
  fits a table that is partitioned by `toDate` of the time its expiry counts from and has **one** period; a table with another partition key or with several periods needs a question of its own. A table without an expiry needs none of this.
- **A throwaway server for a check** needs steps 1 and 2 only, as long as expiry is never started there: hold it on each table before the restore, count, read, throw it away.

## The whole cluster is gone

**Every database statement runs in CI; the `kubectl` lines and the pausing of compositions have not been rehearsed on a cluster yet.**

A platform is installed fresh. It creates its own tables, empty (the collector's exporter makes `krateo_audit` with its TTL;
`krateo-audit-worm` makes the WORM table, its view and the seal table; the platform makes `showback`), and the backup of the old cluster has to
come back **into** them. Everything below was run by `tests/backup-restore-fresh-docker.py` against real servers: the real `seal.sh` and
`verify.sh` of `charts/krateo-audit-worm`, this chart's own backup runs, MinIO, and a server with an embedded Keeper whose `platdb` database is
Replicated (`default` on the platform) and whose `showback` is its own database. The `kubectl` lines are the exception: the suite has no cluster.
Every ClickHouse statement in it has run against a real server; not run are the `kubectl` lines, the names of the real cluster's Secrets and CronJobs, or the real platform's grants.

**What the restore needs.** A ClickHouse login that may INSERT, CREATE, DROP and TRUNCATE (the `backup` user cannot) and the **reader** store key.
**Nothing secret goes into an argument**: a command line is visible in the process list, and the arguments of `kubectl exec` are in the API server's audit log. The function below takes the statement as ITS OWN argument (arguments of a shell function are not process arguments, and `printf` is a builtin);
the password and the statement travel on stdin, the first line being the password:

```sh
# BEGIN ch
ch() { { kubectl -n krateo-system get secret clickhouse-default-password -o jsonpath='{.data.password}' | base64 -d; echo; printf '%s;\n' "$1"; } | kubectl -n krateo-system exec -i "$POD" -- sh -c 'IFS= read -r CLICKHOUSE_PASSWORD; export CLICKHOUSE_PASSWORD; exec clickhouse-client --user default --multiquery'; }
# END ch
```

Use it as `ch "SELECT 1"`; every command below is copyable as written. The suite runs exactly this text (it cuts it out of this file and replaces only the `kubectl` parts, `docker exec` for the exec and the lab's login for `default`), so the text and the test cannot drift apart.
Type the store key without the shell history: `read -r KEY; read -rs SECRET; SRC="'$KEY', '$SECRET'"` (`SRC` is used inside statements, which `ch` sends on stdin).
**What is known and what is not:** krateo-observability's values say that the `default` user is closed to the network and open to the pod itself (`::1`, `127.0.0.1`) with `GRANT ALL`, its password in the Secret `clickhouse-default-password` (key `password`), once `global.clickhouseDefaultUser.closed` is true (the default since 0.1.112).
**Not checked on a cluster:** that this Secret exists under that name in your release, that the pod's shell is `sh` with `read`, and whether the platform has a named admin besides `default`; use whichever login has GRANT ALL, the same way.
The audit tables are `default.krateo_audit`, `_seal`, `_worm` and, with `krateo-audit-worm`'s `checkpoint.enabled: true`, `_checkpoint` (write `platdb` for `default` on a test). **Which of them a backup holds depends on the audit-worm release that was installed when it was taken** (the table above: the checkpoint table exists from 0.2.0 and only with `checkpoint.enabled: true`). The tables a backup holds are the keys of `tables` in its `metadata.json`: `aws s3 cp <backup url>/metadata.json - | jq -r '.tables | keys[]'`; steps 3, 4 and 5 name only those.

1. **Choose the backups and write their URLs down.** The newest chain of a set is the greatest id under `<prefix>/<set>/`, its newest backup the
   greatest id with a `metadata.json`; read its `end_time` (`END`, a UTC time) from that file. `AUDIT=<endpoint>/<bucket>/<prefix>/audit/<chain>/<backup>`, `BILLING=<endpoint>/<bucket>/<prefix>/billing/<chain>/<backup>`,
   and `SRC` as above. Fresh platform, **before anything else is done to it.**
   **The version rule:** the showback that is started at the end of step 6 must be **at least as new as the one that wrote the backup**; started the other way round (0.14.0 on a database that 0.15.0 has migrated) it does not start.
   How to find the version that wrote the backup: `metadata.json` does not carry it (it has the ClickHouse version), and showback keeps **no table of applied migrations** (its migrations check the schema and are idempotent; read in its code at 0.13.3 and 0.15.0).
   What the restored database itself shows, **before showback is started**, is a fingerprint of the one boundary that matters here: `ch "SELECT toUInt8(position(create_table_query, 'dictGet') > 0) FROM system.tables WHERE database = 'showback' AND name = 'mv_usage_to_showback'"`
   prints **1** when the rating view still looks prices up in the dictionary (a database written by showback up to 0.14.0; start the version that wrote it or a newer one) and **0** when it reads the price list itself (written or migrated by 0.15.0 or later: start 0.15.0 or later, never an older one).
   The suite measures the fingerprint on both backups, before and after the start. For any other boundary the version is the one the installer had pinned on the day the backup was taken.
2. **Pause, in this order (read in core-provider's code, not rehearsed on a cluster; the rehearsal is the owner's):**
   A. **Pause the compositions.** Put the annotation `krateo.io/paused: "true"` (exactly this; not `krateo.io/gracefully-paused`, not the controller scaled to 0) on each **composition** whose objects write or read these tables
   (`composition.krateo.io/...`, not the CompositionDefinition, not the CronJob): audit-worm, store-backup, showback, the usage writers, and the collectors if they are to be still. It is not inherited: one annotation per composition. No installer change during the restore.
   B. **Recognise that it took.** First check that the condition is **not** there yet, set the annotation, and wait (about 60 s) for it:
   `kubectl get <kind> <name> -n <ns> -o json | jq -r '.status.conditions[]|select(.type=="Synced")|"\(.status) \(.reason)"'` must print `False ReconcilePaused` (Ready stays True).
   C. **Only then** suspend and scale (below). `suspend` does not stop a running Job: check for active Jobs and terminating pods.
   D. **To resume,** remove the annotation; the next pass puts back what the chart **renders**.
   E. **The trap:** a field the chart does not render (`suspend`, `replicas`) KEEPS the manual value after the annotation is gone, and the job stays silently off. This chart renders `suspend` on every CronJob (from the set's `suspend`, default false), so it comes back by itself;
   for a chart that does not, note the value beforehand and put it back by hand (the list of what was suspended and the old replica counts is part of the incident record). **Today that means `krateo-audit-worm` up to 0.1.x and `krateo-llm-usage-writer` up to 0.3.2**: their CronJobs do not render `suspend`, so after the resume `suspend: false` must be put back on each by hand and checked in F.
   F. **At the end:** every CronJob `suspend` false or absent, every Deployment at its old count, every composition `Synced=True`, and one successful run of each job.
   **The rest check**, run immediately before each of steps 4, 5 and 6b, and the recipe stops if any line differs: the pause condition of B is still `False ReconcilePaused` on each composition, the audit-worm and backup-set CronJobs all print `true` for `.spec.suspend`
   (`kubectl -n krateo-system get cronjob -l app.kubernetes.io/component=audit-worm -o jsonpath='{range .items[*]}{.metadata.name}={.spec.suspend}{"\n"}{end}'`, and the same with `-l krateo.io/backup-set`), showback's Deployment has `.spec.replicas` 0
   and no ready pod, and no Job is active and no pod terminating (`kubectl -n krateo-system get job,pod`). Not run by the suite.
   Suspend what writes or reads these tables, so that nothing seals, verifies, exports or backs up while the data is half back:
   `kubectl -n krateo-system get cronjob -l app.kubernetes.io/component=audit-worm -o name | xargs -I{} kubectl -n krateo-system patch {} -p '{"spec":{"suspend":true}}'`
   (the seal and the verify jobs), the same for `-l krateo.io/backup-set` (this chart's sets, so that no backup runs of the half-restored tables),
   the evidence export if it is switched on, and showback's writers (`krateo-llm-usage-writer` and the other jobs that insert into `showback`). The
   collectors may keep writing `krateo_audit`: their rows are kept (step 5 adds, it never replaces). **A collector writing while the restore runs is allowed but was not run by the suite**; suspend the collectors too if you can afford the gap.
   The labels `app.kubernetes.io/component=audit-worm` (the seal, verify and export CronJobs of `krateo-audit-worm`) and `krateo.io/backup-set` (this chart's CronJobs) are set by those charts' templates.
3. **Check that this is a fresh platform, and stop the merges.** The guard, computed from a time that comes from OUTSIDE the tables, the backup's own `END` (a fresh platform started after the backup ended):
   `ch "SELECT (SELECT count() FROM default.krateo_audit_worm WHERE ingested_at <= parseDateTime64BestEffort('<END>', 9, 'UTC')) + (SELECT count() FROM default.krateo_audit_seal WHERE window_end <= parseDateTime64BestEffort('<END>', 9, 'UTC'))"`
   must print **0**. Anything else means rows of the old cluster are already back (a second run), or the platform's clock is behind the backup's, and the recipe **stops here**: a second run doubles the rows. Then, for each audit table the backup holds, `SYSTEM STOP MERGES default.<table>`, and `SYSTEM STOP TTL MERGES default.krateo_audit`: with the TTL running, the first merge after the rows arrive
   removes every row older than the table's TTL, and the restored count is short by those rows. From here to the end of step 8 ClickHouse must not restart: a restart ends the hold ("Restoring a backup made with a shorter retention period" says what to do then).
4. **Remove the fresh platform's seals, and only those.** Run the step 3 guard **again, immediately before** this step: it must still print 0, which is what says that `krateo_audit_seal` is the fresh platform's and not the restored one. Then `ch "TRUNCATE TABLE default.krateo_audit_seal"`.
   This deletes seal rows, so what is lost and what is not: the fresh platform's seals only describe its own WORM rows, which **stay** and are sealed again in seal N+1 (step 7); nothing else is touched. If you want a record of them first, `SELECT * FROM default.krateo_audit_seal FORMAT CSV` into a file kept with the incident.
   The seal and the WORM table are one hash chain: the restored seals 1..N and the fresh platform's own seals 1..k cannot both stay (verify reports `tampered`, `sequence`/`linkage`, shown in the suite).
5. **Restore the audit tables the backup holds** into the owners' tables (the four below, or the three when the signed head isn't on, which is also every backup taken before `krateo-audit-worm` 0.2.0: drop `TABLE default.krateo_audit_checkpoint` from the statement when the backup's `metadata.json` does not list it; naming a table the backup does not hold makes the RESTORE fail), after the guard a third time (the suite checks it before the TRUNCATE and before the restore):
   `ch "RESTORE TABLE default.krateo_audit, TABLE default.krateo_audit_seal, TABLE default.krateo_audit_worm, TABLE default.krateo_audit_checkpoint FROM S3('$AUDIT', $SRC) SETTINGS create_table = 'must-exist', allow_different_table_def = 1, allow_non_empty_tables = 1"`.
   `must-exist` uses the table that is there. `allow_different_table_def = 1` is needed whenever the platform's definition is not identical to the old one (a different TTL, or a Replicated
   engine for a plain backup: without it ClickHouse refuses with "The table has a different definition", measured for both `must-exist` and `if-not-exists`); the **platform's definition is kept**
   (its TTL, its engine), **but the restored parts keep the expiry dates of the backup** until step 8 renews them. `allow_non_empty_tables = 1` is needed because `krateo_audit` and the WORM table already hold the fresh platform's rows: they are **added**, each once.
   The restore does not run the WORM table's materialized view, so no row is mirrored twice.
6. **Restore showback, whole.** Every ClickHouse step is run by the suite on the real showback program; the `kubectl` lines (Charge objects, PriceList objects, pause and resume) are not rehearsed on a cluster.
   a. **First check that the fresh database holds nothing**, with showback's Deployment and its writers at 0 (step 2; `cmp-usage-collector` too):
   `ch "SELECT (SELECT count() FROM showback.showback_records) + (SELECT count() FROM showback.usage_records)"` must print **0**, and **no Charge object may exist** (a charge is an object, `kubectl get charges.showback.krateo.io -A`,
   and only its closed hours are rows of `usage_records`; not run by the suite). Anything else means showback is in use or already restored, and the recipe **stops**: the next command destroys the database.
   The other tables (`feed_state`, `tenant_roster`, `resource_revisions`, `usage_observed`, the samples) come back with the backup or do not matter on a fresh platform.
   b. `ch "DROP DATABASE showback SYNC"` and `ch "RESTORE DATABASE showback FROM S3('$BILLING', $SRC)"` (no settings). A fresh showback holds only what its start made (its tables, empty, and the prices of the PriceList objects), so dropping loses nothing, and the restore then brings everything as it was, with no second price list, no half-filled table and no table that must already exist. Measured with the real showback program (image 0.13.3 and 0.15.0, MIGRATE=true, no Kubernetes API):
   every table and the total cost equal the backup's, so the materialized views (`mv_usage_to_showback`, `mv_usage_fence_candidates`) did **not** fire on the restore; the price list is the backup's alone;
   the two refreshable views are scheduled again at once (every 5 minutes) and a refresh changes nothing; the grants that name the database survive the drop (a grant is by name); a Replicated database drops and restores with its Keeper path (removed by `DROP ... SYNC`, created again by the restore, twice in a row).
   **A price dictionary is not in the backup** (see the paragraph below); showback up to 0.14.0 creates it at its start, 0.15.0 and later have none and drop the old one in their migration. The recipe is the same for both.
   The alternative (restore INTO the existing tables with `allow_non_empty_tables = 1`) leaves **both** prices valid together (measured), which is why this recipe drops.
   c. **The prices.** showback reconciles its price list with the PriceList objects at every start and change and writes only the differences. So **before showback starts**: (i) see which price set was active in the backup:
   `ch "SELECT price_list_id, blueprint, metric, class, unit_price, currency, valid_from, valid_to FROM showback.price_list FINAL WHERE valid_to > now() ORDER BY price_list_id, valid_from"`, and install **the same set** as PriceList objects;
   The query is for **comparing**: the PriceList objects come from the platform's own settings, not typed from its output. A period that ended between `END` and now is missing from that list (it is no longer open) and is still in the table, which is right.
   (ii) the PriceList objects must exist **before** showback starts: otherwise it first closes every open period whose `price_list_id` starts with `pricelist/`, and usage stays unpriced until the objects are back.
   d. **End the open rows, before showback starts** (showback and the writers at 0; the statements come from showback's owners and are to move to `hack/restore/` of the showback repository with a tag).
   `resource_revisions` comes back with rows that are still OPEN. When a tenant of the same name exists again, the reader ends them only at its first poll after the restore, and showback derives hourly usage for the whole outage, hours in which nothing ran.
   The step ends every open row at the time its feed last saw it (neither `END` nor now), marks it `ended_estimated = 1` and `source = 'restore-close'` (the only thing that tells it from a normal end), and is **safe to run twice**.
   First the check, which must print one line per tenant, then the step, then the check again, which must print **nothing**:
```sql
-- BEGIN open-rows-check
SELECT tenant, count() FROM (SELECT * FROM showback.resource_revisions FINAL ORDER BY revision_start DESC LIMIT 1 BY tenant, composition_id, resource_id, metric) WHERE ended_at IS NULL GROUP BY tenant ORDER BY tenant
-- END open-rows-check
```
```sql
-- BEGIN open-rows-step
INSERT INTO showback.resource_revisions (tenant, org, composition_id, resource_id, type, blueprint, blueprint_version, metric, attributes, quantity, unit, started_at, ended_at, ended_estimated, revision_start, source) SELECT r.tenant, r.org, r.composition_id, r.resource_id, r.type, r.blueprint, r.blueprint_version, r.metric, r.attributes, r.quantity, r.unit, r.started_at, greatest(f.last_observed_at, r.revision_start, r.started_at), 1, r.revision_start, 'restore-close' FROM (SELECT * FROM showback.resource_revisions FINAL ORDER BY revision_start DESC LIMIT 1 BY tenant, composition_id, resource_id, metric) AS r LEFT JOIN (SELECT tenant, last_observed_at FROM showback.feed_state FINAL WHERE feed = 'external' AND last_observed_at > toDateTime64(0, 3, 'UTC')) AS f ON f.tenant = r.tenant WHERE r.ended_at IS NULL SETTINGS join_use_nulls = 0
-- END open-rows-step
```
   Each statement is sent as `ch "<the statement>"`. **What it costs, measured by its author:** (1) usage between the feed's last complete report and the end of the backup is not billed (about 70 s with a healthy feed); (2) a resource outside the cluster that really kept running is not billed from the end until the new cluster's
   first report, and not twice either: nothing connects the old and the new cluster, so list such resources by hand; (3) the last partial hour before the backup is missing unless that hour is remetered. A later remeter does not bring the outage back.
   Feed 'external' is the watermark of every row in this table (see derive.go); compositions included. A tenant without that entry was never billed, so ending its rows at their own `revision_start` (an empty row) is right. The suite shows this, and shows usage for the outage appearing when the step is left out.
   e. Then start showback: its DDL at start changes nothing.
7. **Prove the chain, then let it continue**, with the chart's own scripts: `kubectl -n krateo-system create job --from=cronjob/<release>-krateo-audit-worm-verify restore-verify`
   must end `ok` with the old cluster's N seals checked and its head N (the fresh platform's rows wait, unsealed, past the last window). Then `... --from=cronjob/<release>-krateo-audit-worm-seal restore-seal`
   prints `sealed seq=N+1 rows=<the fresh platform's rows>`: sealing continues on the restored chain's last seal, and the verify job is `ok` again with N+1 seals. (`restore-verify` before the seal is `ok`,
   not `unsealed`, only while the fresh rows are younger than `verify.staleAfterSeconds`: do not wait.)
8. **Start the merges again, renew the expiry dates, and only then start the expiry.** In this order, with the statements of "Restoring a backup made with a shorter retention period: renew the expiry dates first":
   a. `SYSTEM START MERGES default.<table>` for each audit table the backup holds. **Not** `START TTL MERGES` yet: `krateo_audit` may hold parts whose expiry dates come from a shorter period.
   b. `ALTER TABLE default.krateo_audit MATERIALIZE TTL`, then wait until its question about unfinished changes prints 0. The renewal removes the rows of `krateo_audit` that are older than its own TTL, also while expiry is held (measured: exactly the
   five rows older than it), and no others; the WORM table has no TTL and keeps them, and the chain still verifies.
   c. The question about old dates must print `old_dates` **0**. If it does not, the recipe **stops here**.
   d. `SYSTEM START TTL MERGES default.krateo_audit`. From here its TTL works as always.
9. **Resume the jobs** (`"suspend":false` for everything step 2 suspended) and run each set once: `kubectl -n krateo-system create job --from=cronjob/<set cronjob> restore-first-backup`. The chart finds the old chain
   in the bucket. If the old full is younger than `fullEvery` the run is an **incremental** on it (measured: it succeeds, and a restore of it holds exactly the platform's rows); otherwise it is a full in a new chain. Either way
   **the old objects are never touched** (every ETag in the bucket was the same afterwards). To force a full (measured: a new chain, the old one untouched), give the set `fullEvery: 1m` for that one run and set it back.
   With a frequent set beside it, run the base set a second time when `SELECT count() FROM system.merges` is 0: the merges started in step 8 rewrite the restored parts, and a copy on a backup from before or during them stores those again (measured: about half of the tables once more, after one merge that ended
   while the base set's backup was running). Do not wait for the merges with the first run: it is the first protection of the restored tables.
10. **Prove the data can be read** (the section above): `CHECK TABLE` and the full read on every table the backup held, before the counts below mean anything.
11. **Compare:** a throwaway restore of that first backup (the section above) has the platform's counts; for the old cluster's rows compare with the `metadata.json` of the backup you restored from (`rows_after` of
    the four tables; `krateo_audit` is that number plus the fresh rows, minus the rows its TTL removed).

**A definition with a credential refuses the run.** Before it backs anything up, each run looks in `system.tables` for a definition of the set that ClickHouse shows with `[HIDDEN]` (a dictionary's `PASSWORD`,
a table function's secret) and fails with the reason `secret_in_definition`, the objects named in the pod's log; nothing is written to the store. Only `exceptTables` lets the set through.

**The price dictionary and its password.** showback creates `price_dict` with `SOURCE(CLICKHOUSE(... USER '<user>' PASSWORD '<password>'))`, and ClickHouse writes a dictionary's definition,
password included and not masked, into the backup's metadata (measured: the object in the bucket carries it). A set that backs up showback therefore names the dictionary in `exceptTables`
(the example above does: `exceptTables: [showback.price_dict]`; **it is required up to and including showback 0.14.0**; from 0.15.0, which has no dictionary, the entry is harmless (an entry for an object that does not exist, measured) and it stays in the example as long as older backups exist), and the suite checks that no object of the backup holds the password. If a backup was made without it, rotate that user's password and delete the old
chain.

**Shown by the suite, not prevented:** (a) a restore **run twice** adds the backup's rows twice (`allow_non_empty_tables` has no memory): `krateo_audit` and the WORM table are doubled, and `verify.sh` says `tampered`
(the segments of the seals no longer match). The guard of steps 3 to 5 is what stops it (the suite recomputes it after the first run and it refuses). There is no cheap way back (not tested): the only clean state is the three audit tables truncated and the recipe run again from step 4, which
loses the fresh platform's own audit rows since step 5. That is why the guard exists. (b) Step 4 skipped: `verify.sh` says `tampered`. (c) The same happens
with every `allow_non_empty_tables` restore into a table that already holds the backup's rows. For showback step 6 drops first, so it cannot double.

**Not covered:** the evidence-export tables (`krateo_audit_export`, `krateo_audit_export_verify`): they are not in the backup set until the export is on, and what the export does when it finds its own tables restored
has not been tested; collectors writing during the restore (allowed, not run concurrently); a Replicated database with more than one replica; a platform whose `default` has a different name from the one in
the backup (use `RESTORE TABLE a.t AS b.t`). This is also an admin action on audit tables: the restore itself, the `TRUNCATE` of the fresh seals, and the head of the chain going back are visible in the
verifier's log (`head_seal_seq`); write them into the incident record.

## The object-store users

Both policies are written for the bucket and prefix of a set and were measured on MinIO (`tests/backup-buckets-docker.py`): each action was
taken away in turn and the run observed.

**The writer** (the chart's Jobs and the ClickHouse server act with this key). Both policies were measured **on MinIO** (a real S3 store may
differ), by taking each action away in turn and watching the run. Four actions are required: remove any one and the run fails
(`s3:ListBucket`, `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`). The three multipart actions are not required on the test data, although
the test checks that ClickHouse really uploaded a 40 MB part file in parts; they are in the policy because a store, or a failed large upload that
has to be aborted, will want them. The writer has neither `s3:DeleteObjectVersion` nor `s3:BypassGovernanceRetention`, and never needs them.

The example policies also name what the key must not do. The chart needs none of those actions (`tests/backup-copies-docker.py` runs with exactly the writer policy below). Stores differ in the action names they know: try the policies on yours first.

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"], "Resource": ["arn:aws:s3:::<bucket>"]},
  {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
   "Resource": ["arn:aws:s3:::<bucket>/<prefix>/*"]},
  {"Effect": "Deny", "Action": ["s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold"],
   "Resource": ["arn:aws:s3:::<bucket>/*"]},
  {"Effect": "Deny", "Action": ["s3:PutBucketObjectLockConfiguration", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucket"],
   "Resource": ["arn:aws:s3:::<bucket>"]}
]}
```

`s3:DeleteObject` is needed twice over: the chart prunes with it, and ClickHouse removes its own lock file at the end of every BACKUP (on a
versioned bucket that leaves one delete marker per backup). Measured not needed on the test data: `s3:GetBucketLocation`,
`s3:ListBucketMultipartUploads`, `s3:AbortMultipartUpload`, `s3:ListMultipartUploadParts`. For the pruning line to report the versions a locked or
versioned bucket keeps, add `s3:ListBucketVersions` and `s3:GetBucketVersioning` to the bucket statement; without them it says `versions_kept=unknown`.

**The reader** (a restore, here the weekly check's throwaway server): list and read only. Measured: a RESTORE with this key works, and a
write with it is refused.

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"], "Resource": ["arn:aws:s3:::<bucket>"]},
  {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": ["arn:aws:s3:::<bucket>/<prefix>/*"]},
  {"Effect": "Deny", "Action": ["s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold"],
   "Resource": ["arn:aws:s3:::<bucket>/*"]}
]}
```

The ClickHouse user a person needs for a manual restore on the platform's server is not part of this chart; the weekly check needs none
on the platform because its restore runs on its own server.

## The alerts

Two per set that is not suspended, over the run line (container logs must reach `otel_logs`; the Alert CRD comes from
alert-provider-crd, so install after it or set `alerting.enabled: false`):

- `<set>-failed`: a `result=failed` line, within `alerting.maxAge`, with no `success` line after it. Evaluated every 15 minutes; it stays red until a success follows and clears at the next evaluation. `alerting.failedWindow` is still accepted but has no effect since 0.1.2 (HyperDX evaluates once per full interval, so a 1d interval reported a failure up to a day late; the interval is now fixed at 15 minutes).
- `<set>-copies-missing`, one more per set with `copiesCheck.enabled` (off by default): the set's earlier copies are not listed any more. See "When earlier copies are not listed any more". It isn't limited to the release's namespace either, and compares only lines of one namespace with each other.
- All of them find the run's log lines by the service name `krateo-store-backup` (the chart's name, or `nameOverride`). The job's pod carries the annotation `resource.opentelemetry.io/service.name` with that name, because the collector would otherwise take the service name from the release's instance label (`krateo-store-backup-<8 characters>` through core-provider).
- `<set>-stale`: no `success` line within the set's `maxAge`, **including none ever and a job that never ran**.
- **Which namespace counts.** `stale` counts only success lines written from the release's own namespace (`k8s.namespace.name`): the platform's node collectors also read the logs of pods that are copies of a customer platform's pods, and such a pod carries the same service name and possibly the same set name, so without this a customer's success would keep this platform's stale alert green while its own backup is dead. `failed` is deliberately **not** limited: a failed backup inside a customer's platform is a fault that must reach whoever runs the platform, and its runbook query shows `pod_namespace`, the namespace of the pod that ran it.
- **A success clears only a failure of its own namespace.** `failed` pairs a failed line with a later success by set name **and** namespace (a namespace whose newest success is newer than its newest failure is out), so a customer platform's success of a set called `audit` cannot clear our failed `audit` backup, nor ours theirs.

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

## Keys an installation through the platform's installer cannot set

The installer's schema for this chart leaves some keys out, so a custom resource cannot carry them and they keep the chart's
default: `image` (and so `image.pullPolicy`), `podSecurityContext`, `containerSecurityContext`, `nameOverride`, `fullnameOverride`,
`successfulJobsHistoryLimit`, `failedJobsHistoryLimit`, `concurrencyPolicy`, `pollSeconds`, a set's own `credentials` (every set
uses the chart-level credentials; the set's own `s3` block is available), and `matchExpressions` in the network peers (use
`matchLabels`). They are values of the chart when it is installed with Helm directly.

## Not covered by this release

MongoDB dumps, the security-log table, the retention change of the audit table, and the restore check. The ClickHouse user
and the TTL of the tables belong to `krateo-observability`: the grant above is documented, not created.

## ClickHouse over TLS

`clickhouse.tls` (default `enabled: false`; the render is then exactly what it was without it). When enabled, the jobs of this chart connect to `clickhouse.tls.port` (9440) instead of `clickhouse.port`,
with `secure` on and the CA from the ConfigMap `clickhouse.tls.caConfigMap.name` (key `ca.crt`, in the release's namespace) mounted at `clickhouse.tls.mountPath`. The chart renders a client config
(`/etc/clickhouse-client/config.xml`) that is secure, `verificationMode: strict` and trusts no other CA; the scripts are not changed, they already pass `--port "$CH_PORT"`. The server's certificate must come from that CA; its name is not checked by clickhouse-client (measured, also with strict), so any server of that CA is accepted.
An enabled switch with no CA name is refused at render. The server must listen on the encrypted port first (the platform chart's ClickHouse settings.tls).
