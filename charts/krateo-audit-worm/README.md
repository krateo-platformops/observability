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
| `manifest.json` | written **last**: a day without it is incomplete |

`manifest.json` (`"schema":"krateo-audit-export/v1"`) carries `day`, `day_start_ns`, `day_end_ns`, `kind`, `first_day`, `seal_count`,
`first_seal_seq`, `last_seal_seq`, `chain_in` (the first seal's `prev_seal_hash`), `chain_out` (the last seal's `seal_hash`), `row_count`,
`covered_by_seal_seq`, `previous_day` (`day`, `chain_out`, `manifest_sha256` of the day before) and `files` (each object's `name`, `bytes`, `sha256`; parts add
`rows`, `first_seal_seq`, `last_seal_seq`). It holds nothing about the lock, the time of the export or the chart version, so a rerun writes identical bytes.

**A day with nothing is still written down.** Every UTC day from the first one to the newest closed one has a manifest. A day with windows and no rows has
`row_count` 0 and only `seals.jsonl`. A day in which no window starts (one long window spans it) has `kind` `no_window`, no files, and `covered_by_seal_seq`.
So an **absent** manifest is a missing day, never an empty one, and day N+1's `chain_in` must equal day N's `chain_out`.

### Never overwritten, never deleted

Each object is written once. The Job heads it first; an existing object with the same sha256 is success (so a run killed after any object resumes where it was),
one with another sha256 is a loud failure (`object_differs`, and an Alert), never an overwrite. The write is conditional (`If-None-Match: *`) where the store takes
it, and the head is the check where it does not. **No delete is ever issued**, and the writer's key never needs a delete right. After the upload every object is read
back (size, sha256, and with the lock on mode and retain-until, all as the store reports them) and only then is the day recorded in the bookkeeping table
`export.table` (ClickHouse user `audit_exporter`, which may read the worm and seal tables and read and write only that one). Before it writes anything the Job recomputes
every seal of the day from the rows it is about to export (each row's `sha256(pre-image)`, each `segment_hash`, each `seal_hash`, the windows, the links to the
seal before and the day before) and stops with `chain_broken` when something differs.

### The lock

```yaml
export:
  lock:
    enabled: false      # default
    mode: GOVERNANCE    # or COMPLIANCE
    days: 730
```

With the lock on, every object of a day carries mode `lock.mode` and a retain-until of **the end of that day plus `lock.days`** (not the time of the upload).
The bucket must have been created with Object Lock by whoever owns it; the chart never creates a bucket or changes its configuration. With the lock off the
objects are still written once and the status and the log line say `unlocked`. Turning the lock on later applies the right retain-until to the days already
exported, oldest first, `export.maxRetainPerRun` days per run; it checks first that the object is the one that was written, it **never shortens** a retention and never
weakens a mode. A day whose retain-until has already passed is recorded as `lapsed`, not locked into the past.

> **COMPLIANCE cannot be undone.** Nobody, the store's root account included, can delete an object or shorten its retention before the date. A wrong `lock.days`
> or a wrong day is permanent for that long. Use GOVERNANCE until the setup has been proven.

### Keys and rights

The Job has two containers that talk through files on the work volume: `produce` holds the ClickHouse login of `audit_exporter` and no store key, `ship` holds the
writer's key pair and no database login. Neither key is ever an argument: they are environment variables of their own container, from a Secret
(`export.credentials.existingSecret`) or from an ExternalSecret this chart renders (`export.credentials.externalSecret`).

The writer's policy, measured by removing one action at a time on MinIO (the export fails without each of the five, and succeeds with exactly these), is:

```json
{"Version": "2012-10-17", "Statement": [
  {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": ["arn:aws:s3:::BUCKET"]},
  {"Effect": "Allow", "Action": ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject", "s3:GetObjectRetention"], "Resource": ["arn:aws:s3:::BUCKET/PREFIX/*"]}
]}
```

No delete, no `s3:BypassGovernanceRetention`, no bucket configuration, and not `s3:GetBucketObjectLockConfiguration` (the Job tolerates being refused it). `s3:GetObject`
is what a head request needs on S3, and `s3:ListBucket` lets the Job tell a missing object from a refused one. Other S3 implementations may check more; a refusal is reported as
`store_denied`. An auditor's read-only key needs `s3:ListBucket`, `s3:GetObject` and `s3:GetObjectRetention`.

### Checking a day (for auditors)

`files/audit-verify-day.sh` in this chart (also in the ConfigMap `<release>-export-scripts`) needs only bash 4, `jq`, `sha256sum` and `gzip`:

```sh
aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/21/ day-21/ && aws s3 cp --recursive s3://BUCKET/PREFIX/2026/12/22/ day-22/
bash audit-verify-day.sh day-21 day-22              # in this order; --sample N hashes every Nth pre-image, --sample 0 none
```

It checks the manifest, every file's size and sha256, that no file is unlisted, each seal's `seal_hash` and its link to the one before, each part's rows (sorted, counted,
their `sha256(row_hash...)` equal to the seal's `segment_hash`, each pre-image to its `row_hash`) and the links between the directories given. It prints one line per problem, each starting with its class
(`manifest`, `file`, `seal`, `segment`, `row`, `count`, `chain_link`, `missing_day`), and ends with `ok` or `FAILED`.

### The Job's line and its Alerts

One JSON line per run on stdout (`event.name=krateo.audit.export`): `krateo.audit.export.result` (`success`, `idle`, `waiting`, `failed`), `.reason`, `.days_exported`, `.last_day`, `.retained_days`,
`.rechecked_objects`, `.lock` (`locked` or `unlocked`), `.unlocked_days`. With `alerts.enabled` three Alerts read it: `export-failed` (High: the last run failed and none has been healthy since), `export-stale`
(High: no new day exported within `export.alerting.maxAgeSeconds`, **also when none ever was**) and `export-object-differs` (Critical).

Failure reasons: `chain_broken`, `chain_gap`, `chain_link_broken`, `object_differs`, `readback_mismatch`, `lock_not_in_force`, `bucket_without_lock`, `bucket_missing`, `store_unreachable`, `store_denied`,
`upload_digest_mismatch`, `clickhouse_*`, `store_timeout`. A day stuck on `object_differs` means the store holds an object under a key this export wants, with other content: look at the object, do not
delete it blindly. Do not change `export.partMaxBytes` while a day is half written (the parts would differ from the ones already there).

## Values

See `values.yaml`. Key knobs: `export.*` (the daily export, above), `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`.

## Scope

Tamper-**evidence** (detects edits/deletes after the fact), not tamper-resistance.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials the platform deliberately does not hold today.
