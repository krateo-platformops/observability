# krateo-audit-worm

Tamper-evidence (WORM) for the Krateo audit trail.

The OTel collector already writes the canonical audit records (`event.name="audit"`)
to the ClickHouse `krateo_audit` table with 365-day retention. That table is a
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

### Never overwritten, never deleted, and a writer that can only put

Each object is put once with `If-None-Match: *` (switch off with `export.s3.conditionalWrite=false` for a store that does not take it; the Job also falls back by itself
on a "not implemented" answer). A copy that is already there is left alone. **No delete is ever issued.** The writer's key needs only `s3:PutObject` and
`s3:PutObjectRetention`: no list, get or head. Which days are done comes only from the database table `export.table` (ClickHouse user `audit_exporter`, which may read the worm and seal
tables and read and write only that one). The upload carries a SHA-256 that the store checks, so a damaged upload is refused by the store itself.

When the key may also read (add `s3:GetObject` and `s3:ListBucket`), the Job heads each object first and reads it back (size, sha256, and with the lock on mode and retain-until):
an object that is there with another sha256 is `object_differs` (and an Alert), never an overwrite; a different mode or date is `lock_not_in_force`. When the store answers
AccessDenied the run line says `readback=not_verified` and the **verifier, with the reader's key, is the check** (below).

After a crash between an upload and the database row, the rerun uploads again. With the conditional put the store refuses the second copy; without it a versioned bucket
(Object Lock needs versioning) gets a second **version**. The output is deterministic (sorted rows, gzip without a timestamp, nothing time-dependent in a listed file), so the
bytes are identical, and the verifier accepts several identical versions and fails (`version_differs`) on versions that differ.

Before it writes anything the Job recomputes every seal of the day from the rows it is about to export (each row's `sha256(pre-image)`, each `segment_hash`, each
`seal_hash`, the windows, the links to the seal before and the day before) and stops with `chain_broken` when something differs.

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

The writer's policy, measured on MinIO by removing one action at a time (the export fails without either; the CI suite runs with exactly this policy), is:

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["s3:PutObject", "s3:PutObjectRetention"], "Resource": ["arn:aws:s3:::BUCKET/PREFIX/*"]}
]}
```

No delete, no `s3:BypassGovernanceRetention`, no bucket configuration, no list, no get. An auditor's read-only key needs `s3:ListBucket`, `s3:ListBucketVersions`, `s3:GetObject`,
`s3:GetObjectVersion` and `s3:GetObjectRetention`. Other S3 implementations may check more; a refusal is reported as `store_denied`.

**The rows hold personal data** (user names, addresses). The bucket needs encryption at rest and a short list of readers.

### Checking a day (for auditors)

`files/audit-verify-day.sh` in this chart (also in the ConfigMap `<release>-export-scripts`) needs only bash 4, `jq`, `sha256sum` and `gzip`:

```sh
aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/21/ day-21/ && aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/22/ day-22/
bash audit-verify-day.sh --retention-days 730 day-21 day-22   # in this order; --sample N hashes every Nth pre-image, --sample 0 none
```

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
`.rechecked_objects`, `.lock` (`locked` or `unlocked`), `.readback` (`verified`, `not_verified` or `none`), `.unlocked_days`. With `alerts.enabled` three Alerts read it: `export-failed` (High: the last run failed and none has been healthy since), `export-stale`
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
