# krateo-audit-worm

Tamper-evidence (WORM) for the Krateo audit trail.

The OTel collector already writes the canonical audit records (`event.name="audit"`)
to the ClickHouse `krateo_audit` table with 730-day retention. That table is a
plain MergeTree, so its rows can be edited or deleted with no trace. This chart
adds the missing property: a **hash-chained seal** that makes any retroactive
edit or delete **detectable**.

It adds **no new ingest path**. It reads `krateo_audit`, mirrors each row into an
append-only WORM table stamped with its **ingestion time**, and periodically seals
windows into a hash chain that a verifier recomputes.

## What it deploys

| object | purpose |
|---|---|
| `…-scripts` ConfigMap | the schema + seal + verify logic |
| `…-seal` CronJob | every `seal.schedule`: applies the schema idempotently (WORM table, ingestion-stamping materialized view, seal table), then seals the window `(prev, now()-lagSeconds]` and chains `seal_hash = SHA256(segment_hash ‖ prev_seal_hash)` |
| `…-verify` CronJob | every `verify.schedule`, recomputes the chain and emits one OTel-shaped JSON line (`status` `ok`\|`tampered`\|`unprotected`\|`unsealed`\|`stale`); **exits non-zero** unless `ok` |

There is **no Helm hook**. The seal CronJob owns the schema, so the objects
appear on the first run after install and are re-asserted every run. This keeps
the chart identical under `helm template` and a live install, and avoids an
immutable hook Job on upgrade. Until the collector has created `krateo_audit`,
the seal Job fails with a clear message and the next run retries. The audit
trail is mirrored from the first seal run onward.

## When mirroring is switched off

The materialized view is what copies each audit row into the WORM table. If it
is dropped after install:
- the verifier reports `unprotected` (ERROR) while it is missing;
- the next seal run restores it, still seals, then emits `mirroring_restored`
  (ERROR) and **fails the Job** — audit rows written while it was missing were
  never mirrored, so the chain cannot vouch for them.

## Why sealing runs on ingestion time, not event time

Sealing uses the materialized view's `ingested_at` (insert wall-clock), not the
event `Timestamp`. A late or out-of-order audit row (collector batching, exporter
retries, post-outage backlog) still gets a *current* `ingested_at`, so it lands
**ahead** of the watermark and never inside an already-sealed window. The
verifier therefore has a defined answer: a row found inside a sealed window is
tampering, never a legitimate late arrival.

## Detecting a stopped sealer

A sealing job that silently stops leaves rows unsealed — invisible in exactly the
dimension the mechanism protects. The verifier guards this two ways: it marks the
chain `stale` if the newest seal is older than `verify.staleAfterSeconds`, and it
**fails the Job** (so a reconciled deployment surfaces it as not-Ready) rather
than exiting 0.

It also reports `unsealed` (ERROR, Job fails) when WORM rows lie past the last
sealed window **and** are older than `verify.staleAfterSeconds`: rows that should
have been sealed by now. That covers a sealer stopped before it ever sealed, and
seal rows deleted while the sealer is also stopped. An empty chain alone would
otherwise verify `ok`, because it looks like a fresh install. The count is
emitted as `krateo.audit.unsealed_rows`.

`krateo.audit.problem_seals` names each problem as `<seal>:<kind>`, the first 50 of
`krateo.audit.problem_seal_count`:

| Kind | Means |
|---|---|
| `sequence` | Seal numbers aren't consecutive |
| `window` | The window doesn't start where the previous one ended, or ends before it starts |
| `hash` | `seal_hash` isn't 64 lowercase hex characters |
| `segment` | The window's rows no longer hash to `segment_hash` |
| `seal` | `segment_hash` and `prev_seal_hash` no longer hash to `seal_hash` |
| `linkage` | `prev_seal_hash` isn't the previous seal's hash |

## Alerts

From 0.1.4 the chart ships two, both on the verifier's line. Disable them with
`alerts.enabled=false` if the Alert CRD isn't installed.

| Alert | Severity | Fires when | Means |
|---|---|---|---|
| `krateo-audit-worm-chain-not-ok` | Critical | A run reports a status other than `ok` | The chain is damaged or sealing stopped |
| `krateo-audit-worm-verifier-silent` | High | An hour has no `ok` line | **Unverified, not tampered.** The verifier stopped or timed out |

From 0.1.14 each carries `spec.severity`, which incidents copy; it needs alert-provider-crd 0.2.94 or later.
`helm unittest` fails if an Alert of this chart has none.

Before 0.1.4 this README told you to create them by hand, and nobody had. On a production cluster the verifier
timed out from 2026-11-01 for 5 days with no signal.

## When the seal chain is dropped

If the seal table is dropped or truncated while the WORM table still holds rows,
the next seal run does **not** restart from the canonical genesis. It starts a
new chain from a marked *reset* genesis, emits `chain_reset` (ERROR) and fails
the Job. Because the new chain never links to the canonical genesis, the
verifier reports `tampered` (`1:linkage`) on every run from then on: the lost
history can never verify green again.

## What it can't see

Deleting the newest seal **and** every row in its window leaves a shorter chain that is still
valid, so `verify.sh` reports `ok`. It takes delete rights on both tables, and the sealer then
reuses the number. The only trace is `head_seal_seq` going backwards between runs in `otel_logs`,
and no Alert watches that yet. See observability#42.

## Proof

`tests/verify-docker.sh` runs in CI on one ClickHouse container, through each kind of chain
damage and a 5,000-seal chain, on UTC and on a non-UTC server.


`tests/e2e-kind.sh` (manual) runs the chart's real `seal.sh` and `verify.sh` against a real
ClickHouse on kind, with the CronJob schedules suspended and every run triggered by hand.
It checks:
- **A.** A fresh install verifies `ok`.
- **B.** Rows are mirrored and sealed, and verify passes over a non-empty chain
  (`checked_seals` 2).
- **C.** An edited WORM row is `tampered`. The verifier re-hashes every row from its
  content and compares it with the `row_hash` stamped at ingestion.
- **D.** Seals deleted while the sealer is stopped verify `ok` while the rows are still
  younger than `verify.staleAfterSeconds`, then `unsealed` once they're older.

0.1.2 fails C and D: it reported `ok` for both.

## Limits (read before relying on it)

This is tamper-**evidence** held in the same ClickHouse it protects, not
tamper-resistance:
- **Rows written while the MV is missing are never mirrored.** The gap is
  reported (`unprotected`, then `mirroring_restored`), but those rows are not in
  the chain.
- **A user who drops all three objects (WORM table, MV, seal table) resets to a
  fresh install.** A chain cannot detect its own complete erasure. Every verifier
  line carries `krateo.audit.head_seal_seq` / `head_seal_hash`, so this shows up
  as the head going backwards in the integrity-line history. Alert on that in
  HyperDX, together with ClickHouse's own query log of who ran the `DROP`.
- Physical prevention needs an external WORM anchor (object-lock storage), which
  the platform does not hold today.

## The export (optional, off by default)

`export.enabled=true` adds a CronJob that writes, for each closed UTC day, a **write-once evidence copy of that day's sealed records** to an
S3-compatible bucket, so that someone who holds the files can check the day against the hash chain **without our database**. It is a separate
CronJob: sealing and verifying never wait for the store. With `export.enabled=false` nothing of it renders.

### What a day is

A day is every seal whose `window_start` lies in `[00:00:00, 24:00:00)` UTC, by **ingestion** time (the seal chain is built on ingestion time,
so a late event is in the day it arrived and a closed day never changes). A window that starts exactly at 00:00 belongs to the new day; a window that
starts in a day and ends after it belongs to that day with all its rows. Seal 1 starts at 1970, so every seal that starts before the UTC day in which
seal 1 ends counts in that first day (`first_day` in its manifest).

A day is exported only when the newest seal's `window_end` has reached the end of the day (so no window can still start in it) and `export.graceSeconds`
have passed. Until then a run logs `waiting` (reason `unsealed` or `grace`) and writes nothing.

### What is written

Under `<export.s3.prefix>/<YYYY>/<MM>/<DD>/`:

| object | content |
|---|---|
| `rows-0001.jsonl.gz`, `rows-0002.jsonl.gz`, ... | one JSON line per row: `{"seal_seq":N,"row_hash":"<64 hex>","preimage":"<exact string>"}`, sorted by `seal_seq`, then `row_hash` bytewise (the order the segment hash needs), gzip with no timestamp so the bytes are stable. A part holds whole seals and is closed at the first seal boundary at or after `export.partMaxBytes` of uncompressed rows. A pre-image that is not valid UTF-8 is carried as `preimage_b64`. |
| `seals.jsonl` | one line per seal of the day: `seal_seq`, `window_start_ns`, `window_end_ns` (Unix ns, UTC, as strings), `row_count`, `segment_hash`, `prev_seal_hash`, `seal_hash`, `sealed_at_ns` |
| `manifest.json` | written after the files it lists: a day without it is incomplete |
| `lock-<YYYYMMDDTHHMMSSZ>.json` | one per **application of a lock** (the first one at export time included), written after the lock is on: `mode`, `retain_until`, `retain_until_ns`, `covers_until_ns`, `retention_days`, `applied_at`, `manifest_sha256`. No such file means the day was never locked by this export. Not listed in the manifest. |

`manifest.json` (`"schema":"krateo-audit-export/v1"`) carries `day`, `day_start_ns`, `day_end_ns`, `covers_until_ns`, `kind`, `first_day`, `seal_count`,
`first_seal_seq`, `last_seal_seq`, `chain_in` (the first seal's `prev_seal_hash`), `chain_out` (the last seal's `seal_hash`), `row_count`,
`event_time_min_ns` and `event_time_max_ns` (the rows' own `Timestamp`; null for a day without rows), `covered_by_seal_seq`, `previous_day` (`day`, `chain_out`,
`manifest_sha256` of the day before) and `files` (each object's `name`, `bytes`, `sha256`; parts add `rows`, `first_seal_seq`, `last_seal_seq`). It holds nothing
about the lock, the time of the export or the chart version, so a rerun writes identical bytes.

`covers_until_ns` is the end of the UTC day that holds the last window of the day's files, and never before the day's own end. A window that starts in a day
can run past midnight, and after a seal outage one window can hold the rows of several days, so "the end of the day" alone would release those rows too early. The
retention, the lifecycle rule below and the verifier all count from this number.

**A day with nothing is still written down.** Every UTC day from the first one to the newest closed one has a manifest. A day with windows and no rows has
`row_count` 0 and only `seals.jsonl`. A day in which no window starts (one long window spans it) has `kind` `no_window`, no files, and `covered_by_seal_seq`.
So an **absent** manifest is a missing day, never an empty one, and day N+1's `chain_in` must equal day N's `chain_out`.

### Never overwritten, never deleted: the two modes of the writer

`export.mode` is a setting; the Job never switches it by itself.

* **`readBack`** (default). The writer's key may also head, get and list. Each object is checked with a head first (an object there with another sha256 is `object_differs`, an Alert, never
  an overwrite), put with `If-None-Match: *` and the sha256 checksum, and read back (size, sha256, with the lock on mode and retain-until; a different mode or date is `lock_not_in_force`).
  An AccessDenied in this mode is an **error** (`store_denied`), not "not verified".
* **`writeOnly`**. The writer's key has exactly `s3:PutObject` and `s3:PutObjectRetention`. No head, get or list is ever sent (not even a bucket head). Every put is conditional, carries the
  sha256 checksum (the store refuses damaged bytes) and the lock. A 412 (the key is taken) means **exists, not compared**, never success: the day is recorded `uploaded` in the writer's
  table and is not verified until the verifier says so. Needs `export.verify.enabled` and `export.s3.conditionalWrite=true`.

Once per run a write-only writer **probes** the store: it puts `<prefix>/probe/<UTC date>.txt` twice with the condition; the second put must be refused. The run line says
`krateo.audit.export.conditional=works`, or `ignored` (the second put succeeded: this store does not enforce the condition, so a second put makes a second version and a stolen key could add
versions) or `unsupported` (a 501). With `ignored` or `unsupported` the bucket gets identical second **versions** after a crash; the verifier accepts several versions only when they are
byte-identical and says `foreign` for any other. **No delete is ever issued.** Which days are done comes only from the database table `export.table`.

Before it writes anything the Job recomputes every seal of the day from the rows it is about to export (each row's `sha256(pre-image)`, each `segment_hash`, each
`seal_hash`, the windows, the links to the seal before and the day before) and stops with `chain_broken` when something differs.

### The verifier, and what "verified" means

`export.verify.enabled` renders a second CronJob. It has its own store key (the **reader's**, its own Secret, never the writer's), its own ClickHouse login (`audit_export_verifier`) and its own table
(`export.verify.table`). Per recorded object it lists **every version** of the object, hashes each, and reads mode and retain-until. A day gets one of:

| result | meaning |
|---|---|
| `verified` | every recorded object is there with the recorded sha256, the lock as recorded, and no other version exists |
| `foreign` | all of that, and other versions exist too: the evidence is intact and an incident is open |
| `differs` | a recorded object has no version with the recorded sha256 (missing, or a different object holds the name): an alarm; the next export run puts the real object again |
| `retention` | a version's retain-until is earlier **or later** than recorded, or its mode is weaker |
| `unreadable` | the store could not be read: never `verified`, and never a reason to upload anything |
| `incomplete` | a check the store cannot answer (no `GetObjectRetention` or `ListBucketVersions`) is named in `not_checked` and is never counted as passed, unless `export.verify.allowUnchecked` lists it |

The writer's table and the verifier's table are separate, and each login may write only its own (the grants are in the chart's tests; for krateo-observability: `audit_exporter` gets
`SELECT ON default.krateo_audit_export_verify` in addition, and `audit_export_verifier` gets `SELECT ON default.krateo_audit_export, SELECT, INSERT, CREATE TABLE ON default.krateo_audit_export_verify`). So
the writer cannot mark a day verified.

**Squatting.** File names are predictable. A stolen writer key could upload files under the names of days that have not happened yet, and every conditional put of the real export would then be refused.
The rule is that the database, not the bucket, is the authority: the sha256 of every object of a day is recorded (`objects` of the writer's table, and the manifest lists the files'). When the verifier
records `differs`, the next export run regenerates the day (it must come out byte for byte as recorded, else `repair_mismatch`) and uploads only the missing objects **without** the condition, with the lock,
as one further version. At most one such upload per finding; none for `unreadable`, `foreign` or `retention`. The squatter's versions stay (nothing is deleted) and the day is `foreign`.

**An alarm that does not ring for ever.** A squatter's version with a lock cannot be removed before its date, so `foreign` can stay for the whole retention. The Alert `export-verify-findings` fires on **new** findings only: a day whose result
changed, or a foreign version id the previous look at the day did not have (the verify table keeps the ids, `foreign_ids`). The verifier's line always carries the full numbers (`.findings`, `.foreign_versions`) and `.new_findings`.
There is no switch that mutes a day. The open ones are the latest row per day:
`SELECT day, argMax(result, recorded_at) AS r, argMax(foreign_ids, recorded_at) FROM krateo_audit_export_verify GROUP BY day HAVING r != 'verified' ORDER BY day`. Only days that have a row in the writer's table are looked at, so a
day being uploaded is never reported as `differs`, and a repair is only started from a look made after the day's last export row.

**A squatter who plants again after each repair** is answered once per verifier finding, and at most `export.verify.maxRepairsPerDay` times per day (default 3); beyond that the export run fails with the reason
`repair_ceiling` (the `export-object-differs` Alert reads it).

**Both tables belong in the backup set** (`export.table` and `export.verify.table`): the database is the authority on which version of an object is genuine, and that must survive the loss of the database. A
restored database can be *older* than the bucket (days exist there that it does not know). The rerun regenerates byte-identical files, so every conditional put is refused as "exists" and every read-back matches: no further
version appears and the verifier ends with `verified`; a restore never makes days "exported again" in the bucket. The manifest of a day also names the previous day's `covers_until_ns` (`previous_day`), which is how the
auditors' script knows the real instant when the day before the oldest one present expired.

**`probe/`.** A write-only run puts `<prefix>/probe/<UTC date>.txt` to test the condition. It is no evidence, it is not locked by this Job (a bucket with a default retention would lock it anyway), and every check ignores it.

### Which version counts

A store with versions can hold several copies of `manifest.json` and of each file. Neither the newest nor the oldest is the evidence, because the hash chain has no key and can be recomputed by
anyone who can write. **The evidence is the version of `manifest.json` whose sha256 equals the one the database recorded for that day (later: the signed checkpoint), and of each file the version the
manifest names by sha256. Every other version is an incident.** Get the recorded hashes from the database, not the bucket, with a login that may read the writer's table (the verifier's, or a read-only auditor
login with `SELECT ON default.krateo_audit_export`): `SELECT day, argMax(manifest_sha256, recorded_at) FROM krateo_audit_export GROUP BY day ORDER BY day FORMAT TSV`.

### The lock

```yaml
export:
  lock:
    enabled: false          # default: NO lock header and NO retention call is sent at all
    mode: GOVERNANCE        # or COMPLIANCE
    retentionDays: 730
    confirmRetentionDays: 0 # COMPLIANCE only: the same number again
    allowShortRetention: false
```

With the lock on, every object of a day carries mode `lock.mode` and a retain-until of **`covers_until_ns` plus `lock.retentionDays`** (not the time of the upload). The lock
travels **in the put request** (mode and retain-until headers; on S3 these need `s3:PutObjectRetention` as well, which is why the writer has it), so there is never an object without
its lock, and a crash leaves an object either absent or locked. Before sending, the program checks that the date lies between `retentionDays - 1` and `retentionDays + 2` days after
`covers_until` and refuses otherwise (`lock_date_out_of_range`): the store cannot restrict mode or date, so the program does. No retention number is coded; the bounds are relative.
The date is also checked against the real time, twice and independently. The producer refuses (`window_in_future`, before anything of the day is uploaded or locked) when any seal window ends later than now plus
`export.clockSkewSeconds` or when `covers_until` would lie after the end of the current UTC day: a seal written with a wrong clock, or by somebody holding the sealer's login, can never pull a lock years ahead. The
store helper, with its own container's clock and whatever the producer said, refuses any retain-until later than now plus `retentionDays` plus two days (`lock_date_out_of_range`), for every put and every retention call.
Both reasons fire the `export-object-differs` Alert. **Raising `lock.retentionDays` later extends the lock of every day already exported (the catch-up), and in COMPLIANCE that cannot be taken back.**

COMPLIANCE needs `confirmRetentionDays` equal to `retentionDays` (the render fails otherwise), and a retention below 30 days needs `allowShortRetention` (a test switch), which the
render refuses together with COMPLIANCE.

The bucket must have been created with Object Lock by whoever owns it; the chart never creates a bucket or changes its configuration. With the lock off the objects are still
written once and the status and the log line say `unlocked`. Turning the lock on later applies the right retain-until to the days already exported, oldest first,
`export.maxRetainPerRun` days per run, with a separate retention call and a new `lock-*.json` per day. It never shortens a retention: the store refuses (`lock_refused`).
A day whose retain-until has already passed is recorded as `lapsed`, not locked into the past.

> **COMPLIANCE cannot be undone.** Nobody, the store's root account included, can delete an object or shorten its retention before the date. A wrong `lock.retentionDays`
> or a wrong day is permanent for that long. Use GOVERNANCE until the setup has been proven.

### Deleting after the retention (a bucket rule you set)

The writer cannot delete, so the **bucket** must expire the objects. The chart never sets bucket rules. For `lock.retentionDays = N` the rule is (S3 lifecycle, `PREFIX` as in `export.s3.prefix`):

```json
{"Rules": [
  {"ID": "audit-export-expire", "Status": "Enabled", "Filter": {"Prefix": "PREFIX/"},
   "Expiration": {"Days": N+1}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
   "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}},
  {"ID": "audit-export-markers", "Status": "Enabled", "Filter": {"Prefix": "PREFIX/"}, "Expiration": {"ExpiredObjectDeleteMarker": true}}
]}
```

With N = 730 write `"Days": 731`. **Why N + 1 and not N:** a lifecycle rule counts from the object's creation and rounds to the next UTC midnight, while the retain-until counts from
`covers_until`, which can be up to a day after the object was created. `N` days from creation could fall before the retain-until; `N + 1` never does. Locked versions are left alone by
the lifecycle until their date has passed, and are removed afterwards. The verifier takes the retention (`--retention-days`) so that days the bucket has removed are reported as `expired`, not `missing_day`.

### Keys and rights

The Job has two containers that talk through files on the work volume: `produce` holds the ClickHouse login of `audit_exporter` and no store key, `ship` holds the
writer's key pair and no database login. Neither key is ever an argument: they are environment variables of their own container, from a Secret
(`export.credentials.existingSecret`) or from an ExternalSecret this chart renders (`export.credentials.externalSecret`).

The writer's policy in `writeOnly` mode, measured on MinIO by removing one action at a time (the export fails without either; the CI suite runs with exactly this policy), is:

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["s3:PutObject", "s3:PutObjectRetention"], "Resource": ["arn:aws:s3:::BUCKET/PREFIX/*"]}
]}
```

No delete, no `s3:BypassGovernanceRetention`, no bucket configuration, no list, no get. In `readBack` mode the writer additionally needs `s3:GetObject`, `s3:ListBucket` and `s3:GetObjectRetention`.
The **reader** (the verifier and auditors) needs `s3:GetObject`, `s3:ListBucket`, `s3:GetBucketLocation`, plus `s3:GetObjectRetention`, `s3:ListBucketVersions` and `s3:GetObjectVersion` where the store knows them; without
one of those the verifier names the check it could not make. Other S3 implementations may check more; a refusal is reported as `store_denied`.

**The rows hold personal data** (user names, addresses). The bucket needs encryption at rest and a short list of readers.

### Checking a day (for auditors)

`files/audit-verify-day.sh` in this chart (also in the ConfigMap `<release>-export-scripts`) needs only bash 4, `jq`, `sha256sum` and `gzip`:

```sh
aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/21/ day-21/ && aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/22/ day-22/
bash audit-verify-day.sh --retention-days 730 day-21 day-22   # in this order; --sample N hashes every Nth pre-image, --sample 0 none
bash audit-verify-day.sh --recorded recorded.txt day-21 day-22 # recorded.txt: lines "YYYY-MM-DD <manifest sha256 the database recorded>"; --manifest-sha256 HASH for one day
```

Without `--recorded` or `--manifest-sha256` the script can only say the files are consistent with each other: its last line says `internally consistent, origin not proven`. With them it looks through
`manifest.json` and `manifest.json.v-<versionId>` for the recorded hash, uses that version and, for each file, the version the manifest names, and reports every other version as `version_differs`.
A retain-until **longer** than configured (more than two days beyond it) is a `lock` problem as well as a shorter one.

It checks the manifest (including `covers_until_ns` and the event times), every file's size and sha256, that no file is unlisted (lock records and other versions of a listed file,
downloaded as `<name>.v-<versionId>`, are allowed; a version that differs is `version_differs`), each seal's `seal_hash` and its link to the one before, each part's rows (sorted, counted,
their `sha256(row_hash...)` equal to the seal's `segment_hash`, each pre-image to its `row_hash`), the lock records, and the links between the directories given. It prints one line per problem, each starting with its class
(`manifest`, `file`, `seal`, `segment`, `row`, `count`, `lock`, `chain_link`, `missing_day`, `version_differs`), and ends with `ok` or `FAILED`.

With `--retention-days N`, a day before the oldest directory given whose retention has passed is `expired` (removed by the lifecycle, which is correct), not `missing_day`, and the output says
`chain verified from <day>`: the chain cannot start at the genesis any more once the first days are gone. A hole after a present day is always `missing_day`. For each day the script prints
`locked since <applied_at of the first lock record>, retained until ...` or `no lock record: never locked by this export`. The store's own answer (`aws s3api get-object-retention`, with the reader's key) stays
the authority; the files only document it, and when a day was *written* is the objects' `LastModified` in the store, because the manifest deliberately holds no time.

### Finding a record by event time

Days go by arrival, not by event time. To find the record of an event at time `t`: start at the day of `t` and read the manifests of that day and of **every later day**; a day can hold the
record only if `event_time_min_ns <= t <= event_time_max_ns`. Manifests are small. How late can a record arrive? The collectors retry a failed send for 300 seconds per hop and then drop it
(`max_elapsed_time`), so normal lateness is minutes; but there is **no guaranteed bound**: a collector that was down and replays its log files, or a long outage of the database, delivers
arbitrarily old events. Do not assume a day.

### The Job's line and its Alerts

One JSON line per run on stdout (`event.name=krateo.audit.export`): `krateo.audit.export.result` (`success`, `idle`, `waiting`, `failed`), `.reason`, `.days_exported`, `.last_day`, `.retained_days`,
`.rechecked_objects`, `.lock` (`locked` or `unlocked`), `.readback` (`verified`, `not_verified` or `none`), `.mode`, `.conditional` (`works`, `ignored`, `unsupported`), `.repaired_days`, `.unlocked_days`. The verifier prints its own line
(`event.name=krateo.audit.export.verify`) with `.verify.days`, `.verified`, `.differs`, `.foreign`, `.retention`, `.unreadable`, `.incomplete`, `.findings`, `.late`; with `verify.enabled` three more Alerts read it: `export-verify-findings` (Critical),
`export-unverified` (High: an uploaded day not verified within `export.verify.withinSeconds`) and `export-verifier-stale` (High: the verifier has not run healthy in that time, **also when it never ran**). With `alerts.enabled` three Alerts read the writer's line: `export-failed` (High: the last run failed and none has been healthy since), `export-stale`
(High: no new day exported within `export.alerting.maxAgeSeconds`, **also when none ever was**) and `export-object-differs` (Critical; it can only fire when the writer's key may read, otherwise the verifier is the check).

Failure reasons: `chain_broken`, `chain_gap`, `chain_link_broken`, `object_differs`, `readback_mismatch`, `lock_not_in_force`, `lock_not_applied`, `lock_refused`, `lock_date_out_of_range`, `bucket_without_lock`, `bucket_missing`,
`store_unreachable`, `store_denied`, `upload_digest_mismatch`, `clickhouse_*`, `store_timeout`. A day stuck on `object_differs` means the store holds an object under a key this export wants, with other content: look at the object, do not
delete it blindly. Do not change `export.partMaxBytes` while a day is half written (the parts would differ from the ones already there).

## Values

See `values.yaml`. Key knobs: `export.*` (the daily export, above), `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`.

## Scope

Tamper-**evidence** (detects edits/deletes after the fact), not tamper-resistance.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials the platform deliberately does not hold today.
