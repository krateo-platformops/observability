# krateo-postgres-backup-check

A CronJob that checks, once an hour, that every [CloudNativePG](https://cloudnative-pg.io) database has a recent **good** backup, and
writes one JSON line per database. Off by default. It has no image of its own: a shell script and a jq program in the chart's
ConfigMap, run on an upstream image that carries kubectl and jq (pinned by digest). It changes nothing in the cluster.

## Why not the Cluster's own fields, or a metric

CloudNativePG documents the Cluster fields `status.lastSuccessfulBackup`, `lastFailedBackup` and `firstRecoverabilityPoint` as
"not set for backup plugins". With the barman-cloud plugin the truth is in the plugin's **ObjectStore**:
`status.serverRecoveryWindow[<server name>]` with `lastSuccessfulBackupTime`, `lastFailedBackupTime` and `firstRecoverabilityPoint`
(plugin-barman-cloud v0.16.0: written after every successful backup, from a listing of the bucket, and by the instance sidecar's
maintenance loop on the primary every `retentionPolicyIntervalSeconds`, 1800 by default; a failed backup writes only the failed time,
which is never cleared). The server name is the plugin parameter `serverName`, or the Cluster's name. So the check joins two objects:
Cluster, then the ObjectStore its plugin names (parameter `barmanObjectName`, same namespace). A metric would not do: a database
that was never backed up has no series, and a "below" rule on an empty window stays quiet. A log line per database cannot be missing
without saying so.

A Cluster that uses the built-in `spec.backup.barmanObjectStore` instead has its own fields set, and those are read (`source: in_tree`).

## The lines

One flat JSON object per line on stdout, nothing else. Unknown values are left out, never `null`.

```json
{"event":"krateo.postgres.backup.check","namespace":"team-a","cluster":"db","source":"plugin","result":"ok","archiving":"ok","limit_hours":26,"age_hours":3.4,"last_success":"2026-12-24T02:00:11Z","last_failed":"2026-12-23T02:00:09Z"}
{"event":"krateo.postgres.backup.check","namespace":"team-a","cluster":"new-db","source":"plugin","result":"young","limit_hours":26,"grace_until":"2026-12-25T09:12:00Z"}
{"event":"krateo.postgres.backup.run","result":"success","checked":12,"bad":1,"excluded":1,"young":1}
```

| result | meaning | bad |
|---|---|---|
| `ok` | the newest good backup is younger than the limit, WAL archiving is on, no failure after it | no |
| `stale` | the newest good backup is older than the limit (`limit_hours`, `age_hours`) | yes |
| `never` | no good backup is recorded: the ObjectStore has no entry or an entry with no success time (or the Cluster has none, in-tree), and the database is older than the grace period | yes |
| `last_failed` | a backup failed AFTER the last success (an early warning: the last success may still be young). It turns `ok` with the next success; both times are in the line | yes |
| `archiving_failed` | the Cluster's `ContinuousArchiving` condition is `False`: the log between the backups is not being kept. With a good backup on record: at once. With none (a new database, or `never`): once it has failed for more than `archivingGraceMinutes` (60), counted from the condition's `lastTransitionTime` or the Cluster's creation if that is later or missing; the line carries `archiving_since`. **Look first at the storage login's rights, see below** | yes |
| `not_configured` | the database has no backup setup at all (no barman plugin, no built-in object store), and it is not new | yes |
| `unknown` | something could not be read or does not add up: the ObjectStore the plugin names does not exist (`detail: object_store_not_found`), names none (`no_object_store_name`), a time does not parse (`time_unreadable`) or is more than an hour in the future (`time_in_future`), or the Cluster does not report the `ContinuousArchiving` condition at all and is older than `archivingGraceMinutes` (`archiving_not_reported`, young or not), or the condition is `False` on a young database and its change time does not parse (`archiving_time_unreadable`: a failure that cannot be measured is not hidden behind `young`). Never read as fine | yes |
| `young` | the database is younger than `graceHours`, has no good backup yet and its archiving is not failing for longer than `archivingGraceMinutes`; the line says until when (`grace_until`) | no |
| `excluded` | listed in `exclude`; the line carries the `reason` | no |

The run line is written exactly once per run, also when the program dies. `result`:

- `success`: every Cluster the API server listed was judged; `checked` is that number and equals the number of check lines written.
- `kinds_not_served`: the cluster has no CloudNativePG Cluster kind: no databases, which is an answer, not an error (exit 0).
- `unknown`: a list or a discovery document could not be read, a list was paged, or the line count did not match. **No check line is written** (a partial answer would look like a complete one), `checked` is 0, `detail` names the step, and the run exits 1.

If the ObjectStore kind is not served but Clusters are, plugin databases are `unknown` (their ObjectStore cannot be there) and built-in ones are judged.

## When a new database's archiving fails from the start

A database that is created with a storage login too narrow to write the first log file reports `healthy`, but its `ContinuousArchiving` condition is `False` from the first minute and the first base backup stays in phase `started` for ever. For `graceHours` (26) it used to read `young`. Now it reads `archiving_failed` after `archivingGraceMinutes` (60: long enough for a new database to start its first base backup and report the condition, short enough that nobody waits a day).

- **never** (old database, no backup, archiving failing) reads `archiving_failed` once the archiving has failed for longer than `archivingGraceMinutes`: it names the cause, `never` is only the symptom. Under that time it stays `never`.
- **not reporting the condition** (`archiving_not_reported`): CloudNativePG writes it as soon as the primary runs and its log archive has been looked at, normally within minutes of creation. Longer than `archivingGraceMinutes` (60) without it is `unknown`, young or not. This is a judgement, not a measurement: raise `archivingGraceMinutes` if a platform's databases start slowly (the same number covers both).
- A with-backup database whose archiving fails is still `archiving_failed` at once (an hourly check sees a failure of one minute only by luck, and a real one lasts).
- The time of the **last archived log file** is not in the Cluster's status (CloudNativePG keeps only the condition there; the time lives in `pg_stat_archiver` and in metrics, which this check does not read). The line carries what the Cluster does say: `archiving_since`, when the condition last changed.

### Rights the storage login needs (look here first for `archiving_failed`)

The barman-cloud plugin's ObjectStore names a Secret with the storage login. For archiving and backups it must be allowed, on the bucket named in `destinationPath`:

- **list the bucket and read its location (`s3:ListBucket`, `s3:GetBucketLocation`) WITHOUT a prefix condition**: a policy that limits listing to a prefix makes the plugin's first check fail even when writing under the prefix is allowed;
- **read, write and delete objects (`s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`) under the database's prefix**: delete is needed for retention and for the plugin's own clean-up.

Compare with the ObjectStore's events and the instance pod's `plugin-barman-cloud` sidecar log (when this is the cause the sidecar logs `Barman cloud WAL archive check exception: Permission denied when accessing bucket '<bucket>'. Verify that the configured credentials have sufficient permissions: Forbidden`; another storage may word it differently).

## Values worth knowing

- `maxAgeHours` (26): a daily base backup plus a margin. `graceHours` (null = `maxAgeHours`): how long a new database may have no backup. `archivingGraceMinutes` (60): how long archiving may fail (or the condition be missing) before it is bad even for a young database or one with no backup.
- `exclude: [{namespace, cluster, reason}]`: databases that are not judged (a throwaway, a copy restored from elsewhere, a replica cluster that is not meant to back up). Empty by default; all three fields required; no patterns; the same Cluster twice is refused. Excluded databases keep their line.
- `overrides: [{namespace, cluster, maxAgeHours, reason}]`: another limit for ONE database, for example 192 for a weekly base backup. All four fields required; no patterns. The line carries the `limit_hours` that was applied, so a weekly backup is visible as such.
- `networkPolicy.apiServerEgress` says how the policy names the API server: `address` (default; `apiServerCidrs` is then **required**, and `apiServerPort`), `port` (the port alone, to any destination; `apiServerCidrs` empty, port not 443) or `cilium` (a CiliumNetworkPolicy by entity; `apiServerCidrs` empty). The check reaches only DNS and the Kubernetes API server. Where the policy does not match the API server by address (Cilium, where the API server is a node), use `port` or `cilium`; or switch the policy off and provide your own.
- Rights: `get` and `list` on `clusters.postgresql.cnpg.io` and `objectstores.barmancloud.cnpg.io`, and `get` on the discovery documents of the two groups. No Secrets.

## Before you switch it on

The check reads two kinds, so both must be served **in the cluster it runs in** (a customer's platform that runs in a vcluster is its own cluster: the operator and the plugin of the host cluster are not seen from inside it):

- the CloudNativePG operator (kind `clusters.postgresql.cnpg.io`), and
- for databases that use the barman-cloud plugin, the plugin (kind `objectstores.barmancloud.cnpg.io`).

Without the first the run line says `kinds_not_served` and nothing else happens, which is the right answer on a platform with no databases. It is off by default (`enabled: false`): switch it on in a platform when that platform's databases are meant to be backed up, and list the ones that deliberately are not in `exclude`, each with its reason. A platform that switches it on before its backups exist gets `not_configured` for every database after the grace period.

Nothing in the chart names a namespace, a cluster or an address of ours. `networkPolicy.apiServerCidrs` and `networkPolicy.apiServerPort` are values (a vcluster's API server is another address and may be another port). The pod meets the Pod Security Standard **restricted** (non-root, no privilege escalation, all capabilities dropped, seccomp RuntimeDefault, read-only root file system), so a namespace that enforces `baseline` or `restricted` admits it. The alerts that read its lines belong to the platform's own alert set (`defaultAlerts.gates.postgresBackupCheck` in krateo-observability) and are switched on together with the chart.

## What it does not prove

That a backup exists and is recent, and that the Cluster says its log archive works; not that it restores, and not that the log files are really in the bucket (the condition is the Cluster's own word, and the last archived file's time is not read). A database that is `young` or `ok` here can still be unrestorable. A database's restore needs its own test. A Cluster that makes no backups of its own (a replica cluster, or a hibernated one) is reported like any other without a recent backup; that is what `exclude` with a reason is for.

## Tests

`helm unittest charts/krateo-postgres-backup-check`, `tests/schema-typed.py`, and `tests/check-docker.py`: it runs the script and the jq program in the chart's own image against a fake API server (two dozen Clusters across every result, and the failure scenarios: a kind not served, a failed or paged list, an unreadable one, a short count) and then against mutants of the two files, each of which must make the cases fail, among them a check that treats `unknown` as ok and one that reads the Cluster's deprecated field for a plugin database.
