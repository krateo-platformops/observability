# krateo-audit-worm

Sealed audit records: stored records are sealed, so later changes would be noticed.

The OTel collector already writes the canonical audit records (`event.name="audit"`)
to the ClickHouse `krateo_audit` table with 730-day retention. That table is a
plain MergeTree, so its rows can be edited or deleted with no trace. This chart
adds the missing property: a **hash-chained seal** that makes any retroactive
edit or delete **detectable**, and, from 0.2.0, a **signed head**: a signature over the newest seal, made by a key that
is not in the database and not in the cluster, so that someone who can rewrite the tables and rebuild the
whole chain to match still cannot produce a valid signature.

It adds **no new ingest path**. It reads `krateo_audit`, mirrors each row into an
append-only WORM table stamped with its **ingestion time**, and periodically seals
windows into a hash chain that a verifier recomputes.

## What it deploys

| object | purpose |
|---|---|
| `…-scripts` ConfigMap | the schema + seal + verify logic, and the checkpoint steps |
| `…-checkpoint-keys` ConfigMap | the trusted public keys of the signed head, from `checkpoint.publicKeys` |
| `…-seal`, `…-verify` ServiceAccounts (and `…-export` while the export is on) | no RBAC, always rendered and always named by their CronJobs, in both fields (`serviceAccountName` and its alias `serviceAccount`), so that a change to a version without one leaves no reference; the projected token, mounted only with the signature, is how the pods log in to the key service |
| `…-seal` CronJob | every `seal.schedule`: applies the schema idempotently (WORM table, ingestion-stamping materialized view, seal table), then seals the window `(prev, now()-lagSeconds]` and chains `seal_hash = SHA256(segment_hash ‖ prev_seal_hash)`; then signs the newest seal if it is past the signed head (see The signed head) |
| `…-verify` CronJob | every `verify.schedule`, recomputes the chain, checks the signed head against the pinned public keys and emits one OTel-shaped JSON line (`status`, below); **exits non-zero** unless `ok` |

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

From 0.1.4 the chart ships two, both on the verifier's line; 0.2.0 adds `store-unreachable` (High: the seal or verify Job could not reach ClickHouse) and, with checkpoints on, four for the signed head (below, in the statuses table). Disable them with
`alerts.enabled=false` if the Alert CRD isn't installed.

| Alert | Severity | Fires when | Means |
|---|---|---|---|
| `krateo-audit-worm-chain-not-ok` | Critical | A run reports `tampered`, `unprotected`, `unsealed` or `stale` | The chain is damaged or sealing stopped |
| `krateo-audit-worm-verifier-silent` | High | An hour has no verifier line at all (from 0.2.0; before, no `ok` line) | **Unverified, not tampered.** The verifier stopped or timed out |
| `krateo-audit-worm-compare-mismatch` | Critical | The compare finds a difference between the source table and the sealed copy (0.2.8, below) | A row the copy holds is gone or changed in the source, or the source holds one the copy does not |

From 0.1.14 each carries `spec.severity`, which incidents copy; it needs alert-provider-crd 0.2.94 or later.
`helm unittest` fails if an Alert of this chart has none.

### Maintenance windows (0.2.3)

alert-provider lets a declared `MaintenanceWindow` hold back the incident of every Alert that does not set `spec.maintenancePolicy: Ignore`. A window must never hold back
damage, so the Alerts that report it say `Ignore`; the others keep the default, because a restart or a slow database is their ordinary cause. The field needs
alert-provider-crds **0.2.97 or later**. On an older CRD the field is pruned and every Alert behaves as before.

| Alert | `maintenancePolicy` | Why |
|---|---|---|
| `chain-not-ok` | Ignore | Reports `tampered`, `unprotected`, `unsealed`, `stale` and `unknown`. A restart can cause the last three (`unsealed`: the sealer was down, `stale`: sealing stopped, `unknown`: the head could not be read); it stays Ignore anyway, because an extra incident costs less than a held-back one |
| `chain-shorter` | Ignore | The chain is shorter than it was: a dropped or restored table, not downtime |
| `chain-unreadable` | Ignore | A table the verifier cannot read (a damaged part); downtime does not do that |
| `sealer-error` | Ignore | The sealer found its own seal missing or doubled |
| `checkpoint-invalid` (checkpoints on) | Ignore | A wrong or missing signature, a rewritten or rolled-back chain |
| `checkpoint-key-unpinned` (checkpoints on) | Ignore | The head names a key that is not pinned: a trust question, not an outage |
| `verifier-silent` | Suppress | A restart or a paused Job is the ordinary cause |
| `store-unreachable` | Suppress | The database is away: restart, upgrade, a slow query |
| `verifier-full-pass-stale` | Suppress | The daily pass did not run or finish: a roll in its slot |
| `verifier-out-of-time` | Suppress | A slow database during a pass |
| `signer-unavailable` (checkpoints on) | Suppress | The key service was away |
| `head-stale` (checkpoints on) | Suppress | The signed head is old because the signer or the sealer was away |

Before 0.1.4 this README told you to create them by hand, and nobody had. On a production cluster the verifier
timed out from 2026-11-01 for 5 days with no signal.

## The signed head (0.2.0)

The chain lives in the same database as the data, so whoever can rewrite the tables can rewrite the chain to match. The seals are a hash chain, so a
signature over the **newest** seal attests every seal before it. From 0.2.0 the chart can sign the newest seal with an ECDSA P-256 key held in a key
service (a Transit-compatible signing API, named by `checkpoint.signer.transit.address`): the private key never enters the database or the cluster. A rewrite
that rebuilds the whole chain still verifies hash for hash, and the seal the head names then has another hash: `head_detached`, or `checkpoint_mismatch`.

There is **one piece of signer state**, the **signed head**: one record in the key service's key-value engine (version 2, at
`checkpoint.signer.transit.head`) holding the signed message of the newest seal that was signed, its signature, its number and hash. It is written in **one
check-and-set write that already contains the signature**, after the signature was checked against the pinned public key. Nothing is written before that, so a
stop at any point (a kill, the Job's deadline, a wrong pin) leaves no trace and the next run simply starts again.

**Off by default.** With `checkpoint.enabled: false` (the default) the chart seals and verifies the chain as it always did: no key service is referenced, no
checkpoint Alert exists, every Job is green, the status line says `checkpoints=off`, and the chain is **unsigned**. Turning it on needs the key service's
address, the key, the seal role, the verify role and a dedicated audience; a render without one of them fails and names it (render guards, not a schema
`required`, so a sparse custom resource still validates). Nothing is ever signed locally.

### The seal pod: each step holding only what it needs

| step | image | holds | does |
|---|---|---|---|
| `keyinfo` | `images.keyService` | the pod's service-account token | logs in, checks the key and the token's capabilities (the preflight), reads the key's latest version and public key, and the signed head |
| `seal` | ClickHouse client | sealer credentials | the seal as before, then decides from the head whether the newest seal is to be signed and builds that one message |
| `sign` | `images.keyService` | the token | asks the key service for the signature; it counts only once `put` has written the head |
| `check` | `images.openssl` | nothing | checks the signature against the **pinned** public key, and the stored copies above the head, if there are any |
| `put` | `images.keyService` | the token | writes the head, in one check-and-set against the version `keyinfo` read; writes nothing while a verified copy is above the head |
| `copy` | ClickHouse client | sealer credentials | keeps a copy of the head in the database |
| `finish` | ClickHouse client | sealer credentials | the pod's exit: a tamper-class reason fails the Job |

The steps hand each other files through an in-memory volume (`workVolume`). A step that talks to the key service never fails the pod itself (it records why
and a failed step stops the later ones). The ClickHouse steps never see a token, the token steps never see a database credential. A refused check-and-set means
another pod wrote first: this one has changed nothing anywhere and says `head_race`, a warning, never a page.

The verify pod is `dump` (ClickHouse, verifier credentials) → `crosscheck` (key service CLI, the verify role) → `sig` (OpenSSL, no credential) → `verify`.
The verifier **always reads the key service itself**: the head, and the public keys to compare with the pins.

### The flow of a seal run (after the seal itself)

1. Read the head. Its absence ("no value") means nothing has ever been written on this path; a record whose current version has no data (deleted or destroyed)
   is `head_missing`, never "empty".
2. Head present: the chain's seal at the head's number must still have the head's hash (`head_detached`; `head_regression` if the number is gone). If the
   newest seal is the head: nothing to do.
3. Newer seals exist, and what is new verifies (`sign_refused` otherwise): build the message of the **newest** seal only, naming the previous head's number
   and digest, sign it, check it, write the head. "What is new" is incremental, and the only behaviour (no value switches it): the previous head's seal is still in
   the table with the hash that head names (step 2), the seals after it are walked (contiguous numbers, each window starting where the one before ended, each link,
   each segment hash recomputed from the rows of exactly its window, each seal hash), and the rows ingested after that seal are rehashed and checked to lie in time.
   **The weaker claim, stated plainly:** a head endorses what was added since the previous head, and the previous head endorsed the rest; a row *below* the previous
   head that was changed after it was signed does not stop the next signature, because the sealer no longer rereads the history on every run. It is found by
   the verifier's full pass (which rehashes everything, every run) and by the signed heads themselves (the seal the previous head names must still have its hash). The
   first anchor is the one signature that follows a full check of the whole chain.
   **A copy above the head.** A head is written to the key service before its copy goes into the database. A stored copy whose number is above the head's and that
   verifies against a pinned key therefore means that the record is older than one it held, or that another pod wrote a newer head a moment ago. The head is read
   once more to tell the two apart: `head_race` (a warning) or `head_regression`: the Job writes no head and no copy and fails, on every run until the record is restored
   ("Recovery of a lost head") or the head is named in `checkpoint.acknowledgedForks`. The `sign` step runs before this check: the Job may ask the key service for a
   signature, which is then discarded, so the key service's log can show a sign call and the step's log a line `sign: signed seal <n>`. Neither means that a head was written;
   that is the line `put: the signed head is now seal <n>`. Sealing goes on. A row that does not verify blocks nothing. At most 200
   copies are checked in a run, the highest numbers first; more is `head_copies_over_limit`, a warning with the counts, and the run signs if none of the checked
   ones verifies.
4. No record: if the database holds copies of heads, `head_missing` (a record deleted for good); with none, the **first anchor** over the newest seal, only if
   the whole chain verifies.
5. Copy the head into the database (a failed or missing copy is repaired by the next run from the key service's record).

### What is signed

`krateo-audit-head/v1`, UTF-8, `\n` line endings, these lines in this order, a final `\n`:

    krateo-audit-head/v1
    alg=ecdsa-p256-sha256
    kind=<head|anchor>
    key_id=<keyName>.v<N>
    key_fp=<first 16 hex of sha256 of the DER public key>
    seq=<seal number>
    window_start_ns=<Unix nanoseconds>
    window_end_ns=<Unix nanoseconds>
    row_count=<rows>
    segment_hash=<64 hex>
    prev_seal_hash=<64 hex>
    seal_hash=<64 hex>
    sealed_at_ns=<Unix nanoseconds>
    signed_at_ns=<Unix nanoseconds: the DATABASE's clock at the sealing step; claimed, not proven (the key service does not vouch for it)>
    prev_head_seq=<number of the head before this one; 0 for the anchor>
    prev_head_sha256=<64 hex: sha256 of the previous head's message; zeros for the anchor>

`kind=anchor` is the first head ever (written when no record has ever existed and no copy exists). The signed heads form their own chain through
`prev_head_*`. The table `krateo_audit_checkpoint` holds a **copy** of every head written: its message and the signature as the key service returned it
(`vault:v<N>:<base64 of a DER ECDSA signature>`), so an auditor needs nothing else. It is for offline verification and the later export to a locked store; no
decision of the signer reads it except to refuse (copies but no record: `head_missing`; a verified copy above the head: `head_regression`), and the verifier ignores every row that does not verify,
counting it in `copies_ignored`. Each head written is also a log line (`event.name=krateo.audit.checkpoint`), and each seal a line at seal time
(`krateo.audit.seal`), in the telemetry pipeline.

### Verify one offline

With the public key (from your pinned copy, or `bao read transit/keys/<key>`) and one row of `krateo_audit_checkpoint`:

    sig=<the signature column>; printf '%s' "${sig#vault:v*:}" | base64 -d > sig.der     # message.txt: the message column, byte for byte
    openssl dgst -sha256 -verify pub.pem -signature sig.der message.txt                   # Verified OK

then check that the seal numbered `seq` has `seal_hash`, recompute `seal_hash = sha256(segment_hash ‖ prev_seal_hash)` from the message, and walk the
chain down to `sha256("krateo-audit-genesis")`. A signature made by v1 does not verify with v2's public key, and a flipped byte of the message does not
verify at all.

### What the verifier checks

The chain as always; then, with checkpoints on: the key service's head must verify against a pinned key valid at its `signed_at` (`checkpoint_invalid`, or
`checkpoint_key_unpinned` when the key is genuine but not pinned yet); the chain must still hold the head's seal at the head's number (`head_detached`,
`head_regression`); a copy that verifies must agree with the chain (`checkpoint_mismatch`); the verifier checks that every signed
head names the one before it (see The head walk below), and a head that was left aside is `head_regression`; no record while copies verify, or a record with no data, is
`head_missing`. Seals above the head whose `window_end` is older than `seal.lagSeconds` plus `checkpoint.graceSeconds` make the head `stale_head` (High: the
signer is not keeping up; not tamper), and a chain that was never anchored past that time is `anchor_overdue` (High). An unreadable key service is
`signer_unavailable` and a green Job. The database being unreachable is `store_unreachable`, at the first query or in the middle of a run.

### Checking a restored copy

To ask only "is this the chain that was sealed" of a copy that was restored into a database of its own (a restore check, not the platform), run the same `verify.sh` with `AUDIT_VERIFY_RESTORED=true` (default off, so the
CronJob does not change). It needs only the scripts ConfigMap's `verify.sh`, `lib.sh` and the `verify-chain*.sql` files, and the three audit tables; it reads nothing under `/work`. It checks the seal chain (sequence, window, segment
hash, seal hash, linkage), the hash of every row and that no row lies outside all time. It ignores the mirroring view, staleness, rows after the last seal, the signed head, the checkpoints and the signer, none of which a
restore has. The result is `ok` (exit 0) or `tampered` (exit 1); **a copy with no seal at all is `tampered` with `no_seals`**, because a restore without seals proves nothing. Its line carries
`service.name` `krateo-audit-restore-check`, which no Alert of this chart selects.

### The verifier in two speeds

There are two CronJobs. The **fast** one (`verify.schedule`, hourly) checks the seals of the last `verify.fastWindowHours` (26), starting from the **stored** hash of the seal before them, every row of
those seals' windows (recomputed, not just their stored hashes) and every row after the last seal; with checkpoints on it also checks the signed head against the chain as before. The **full** one
(`verify.full.schedule`, daily at 04:37 UTC) checks the whole chain, in batches of `verify.batchSeals` seals, so the database's memory is bounded by one batch and not by the table. A batch starts from
the hash the previous batch **recomputed**, never from the stored one, so a seal rewritten at a batch's edge is found at the start of the next. Both write the same status line; `krateo.audit.verify.mode`
(`fast` or `full`), `krateo.audit.verify.chain_from_seq`, `batches`, `duration_seconds` and `expired_from_seq` say which it was and how far it looked.

What that means, plainly: **a row or a seal changed long ago is found by the next full run, within a day, not within the hour.** "ok" on an hourly line is "ok since the last clean full pass", and the
Alert `verifier-full-pass-stale` (`verify.full.maxAgeHours`, 48) fires when there has been no full line with a clean chain for that long, which also covers a full run that was killed (it writes no
`ok`). On a fresh install it holds until the first full pass has run (start one by hand, below); the alert provider's warm-up for absence Alerts delays it as it does the others. Whoever reads the line (a portal tile, an Alert, a person) must read `mode`: "fast ok" is not "everything ok".
**A chain that does not begin with seal 1 is `tampered` (`front_missing`, with the number it begins at), in both speeds and also when it happens between two batches of a run.** The chart removes
nothing itself, so by default the only way the oldest seals can disappear is somebody deleting the oldest seals. If a policy of yours expires the oldest sealed windows, say so with
`verify.expiry.retentionDays` (default 0, meaning no expiry): a missing front is then accepted only when every missing window ended longer ago than that, by the database's clock **and** by the time of
the newest signed head (so a clock set forward does not open it), and the line says `expired_from_seq`. A window removed earlier than that is still `front_missing`. The run goes on from the oldest seal
left, from its stored values, so the rest of the chain is still verified. A seal missing from the middle is `tampered` as before.
With checkpoints on, the database clock never decides alone: a signed head verified in that run must also say the windows are old, and without one (the key service unreadable, the record missing or
its signature invalid) the status is `unknown` with `unknown_reason` `head_unavailable`: not `ok`, not an expiry. With checkpoints off the database's clock decides alone, which is weaker.
`verify.fastWindowHours` has to cover the longest gap between full runs: the chart refuses a once-a-day schedule with less than 25, and leaves
any other schedule form to you. To run the first full pass at once: `kubectl create job --from=cronjob/<release>-krateo-audit-worm-verify-full first-full -n <namespace>`.

**A new installation.** The first seal run creates the log table, the view and the seal table one after the other. A verifier that looks in between sees one of them missing. That is reported as `ok` with `krateo.audit.verify.initializing` set to 1 ("not initialized yet") only when no seal exists and every table that is there was created in the last ten minutes; any other missing table is `tampered` at once, because an old log table without its seal table is what a deletion leaves behind. The verifier runs at minute 7 and the full run at 04:37, away from the sealer's minutes (0, 15, 30, 45). If all three tables are gone after seals existed, they come back new and empty: the verifier says "not initialized yet" and the sealer reports no chain reset (that needs rows in the log table), so the one trace is the `chain-shorter` Alert ("When the chain is shorter than before").

### When the chain is shorter than before

`chain-shorter` fires when the newest verifier line reports a chain head (`krateo.audit.head_seal_seq`) lower than the highest one of the last seven days. Dropping the audit copy, its view and the seal table together
leaves three new, empty tables: that looks like a new installation to both Jobs, the verifier says `ok` ("not initialized yet") and the sealer reports no chain reset, so the length is the only trace left in the log stream.
A real new installation has no higher number before it and stays quiet.

1. Find out why. A restore to an earlier point (a backup put back over the tables) fires it, and that is right: the chain is shorter than it was, and what was sealed after the restore point is not in the tables.
2. If it was a planned restore, acknowledge the Alert. It clears by itself seven days after the last higher line, and also as soon as the chain passes its old head.
3. If nobody restored anything, treat it as a loss of records: the signed head (`checkpoint.enabled`) and the backups say what the chain was. Delete nothing more.

Limit: whoever can also delete the verifier's log lines from the log store hides this Alert, and the signed head (with copies kept outside the cluster) is what covers that.

### When the chain cannot be read

`unreadable` means the verifier asked the database for a table and could not get it: a part that fails its checksum, a part that is gone, a query that failed or answered nothing. The line says which table and
which ClickHouse error (for example `table=krateo_audit_worm code=40 name=CHECKSUM_DOESNT_MATCH`) and nothing from the rows. The verifier never calls that ok, and never tampered either: it did not read the chain.
Every status line is valid. One with `krateo.audit.line.reduced` = `1` carries its status, severity and text and not its other fields.
`name=VERIFY_PIN_INVALID` means that `verify.pin` holds no valid number and hash: set it back to its default.

1. Run `CHECK TABLE <table>` on the table the line names (a read-only account is enough). It names the damaged part.
2. A damaged or missing part is storage damage until shown otherwise. Restore the table from the backup that holds it (krateo-store-backup) into a database of its own and run the verifier there
   (`AUDIT_VERIFY_RESTORED=true`, "Checking a restored copy"): if it says `ok`, the chain that was sealed is the chain in the backup.
3. **Delete nothing.** Not the part, not the seal, not the row: removing what cannot be read removes what tells damage from forgery.

A part that was **detached** (not damaged: taken out of the table, as an operator's `DETACH PART` or a failed merge can) is different: the rows are missing, and the verifier cannot tell that from a deletion. It says
`tampered` with the seals whose segment no longer matches, and that can be damage and not forgery. `SELECT name, reason FROM system.detached_parts WHERE table = '<table>'` says whether a part is waiting; attaching
it back (`ALTER TABLE <table> ATTACH PART '<name>'`) makes the next run `ok` if that was all.

### Time limits, and a pass that runs out of time (0.2.3)

No query of either Job waits without a limit. The server stops a query after `seal.queryTimeoutSeconds` / `verify.queryTimeoutSeconds` (default 120 s, `max_execution_time`); the client waits ten seconds longer for
that answer and then gives up itself, which is what ends a call to a server that accepted the connection and says nothing; a connection that cannot be made ends after `clickhouse.connectTimeoutSeconds` (30 s). The same value limits the wait for the server's first answer (`--handshake_timeout_ms`), and every call runs under a wall-clock cap of the larger of the two limits plus 15 s (`timeout`, when the image has it), which ends a server that greeted and then went silent; such a call is reported as a timeout with code 209.
The chart refuses a limit whose double reaches the Job's deadline: the Job needs the time to say what happened. The login must be allowed to set `max_execution_time` (`readonly` 2, as the platform's profiles are).

A run that ends on one of these limits writes `store_unreachable` with `krateo.audit.timeout` `true` and the code, name and table of the query (`krateo.audit.timeout.code`, `.name`, `.table`, `.seconds`), exit 1. It is
neither `tampered` nor `ok`, and the Alert `store-unreachable` covers it: a server that is up but too slow or stuck. Before 0.2.3 such a run stood still until the Job's deadline killed it and wrote no line, so only
`verifier-silent` noticed, an hour later, and said nothing about why.

The verifier also has a **budget**: the Job's own deadline less the longest a query may run and less 30 s for the Job's start-up and its line (`VERIFY_BUDGET_SECONDS`: 150 s for the hourly run, 14250 s for the
daily full pass, with the defaults). The deadline counts scheduling and image pull, which the script's clock does not, and a query begun just before the budget ends may run for its whole limit; the 30 s and the
limit are what keep the Job from being killed before it writes its line. The chart refuses values that leave less than 30 s of budget. A pass that has not reached the newest seal by then starts no new batch
and says so: status `unknown`, `krateo.audit.verify.unknown_reason` `budget`, `krateo.audit.verify.complete` `0`, `krateo.audit.checked_seals` the seals it did read. It never says `ok`, and it does
not call the rows of the part it did not read `unsealed`. If the part it read already holds damage the status is `tampered`, as always.

That line is not tamper evidence, so it does not ring `chain-not-ok`: the Alert `verifier-out-of-time` (High) reads it, per mode, and says what to do: the pass needs more time (`verify.full.activeDeadlineSeconds`,
or `activeDeadlineSeconds` for the hourly run), a smaller `verify.batchSeals`, or the database is slow or overloaded. An unfinished pass does not count for `verifier-full-pass-stale`: that Alert still counts from
the last COMPLETE pass with a clean chain, so a full pass that keeps running out of time ends in that Alert too after `verify.full.maxAgeHours`.

A run that has written its status line (a verdict such as `tampered`, or the sealer's `ok`) writes nothing after it: a timeout that an earlier step put up with leaves no second line behind the verdict.

One consequence for the sealer: a seal that has been written and reported `ok` stays the last word of its run. If the database goes away afterwards, while the signed head is being made (checkpoints on), no `store_unreachable` line follows; the missing signature is what the checkpoint Alerts see.

Both Jobs now mount a small writable `/work` (in memory): the error text of a failed query is kept there so that `unreadable` names the table and a timeout is told from another failure. A status file that cannot be
written there is lost without stopping the script (it never changes an exit code).

### Statuses and events

`krateo.audit.status` on the verifier's line, and the same field on the sealer's event lines. One table; the Alerts are `chain-not-ok` (Critical, the chain's own),
`checkpoint-invalid` (Critical, the head and copy statuses of BOTH Jobs), `checkpoint-key-unpinned` (High), `head-stale` (High), `signer-unavailable` (High, the
verifier's own read of the key service failed), `store-unreachable` (High, the database), `verifier-silent` (High, no fast verifier line), `verifier-full-pass-stale` (High, no clean full pass for `verify.full.maxAgeHours`), `chain-unreadable` (High, the verifier could not read a table), `verifier-out-of-time` (High, a pass ran out of its time budget; nothing suspicious in the part it read), `sealer-error` (High, the sealer's own check after an insert failed) and `chain-shorter` (Critical, the chain's head is lower than it was in the last seven days).

| status / event | emitted by | exit code | Alert | means |
|---|---|---|---|---|
| `ok` | verify | 0 | none | everything verified |
| `checkpoints=off` (a field, not a status) | verify | 0 | none | checkpoints are not configured: the chain is unsigned |
| `store_unreachable` | seal, verify (any step; the first query, or the database going away in the middle) | 1 | `store-unreachable` | the audit database could not be asked a question, or a query ran past its time limit (`krateo.audit.timeout` `true`). **An outage or a stuck server: never tampering, and never the key service**; the line is written without the database |
| `unreadable` | verify (also written without the database) | 1 | `chain-unreadable` | the verifier ended without a verdict although the database answers: a table could not be read. The line carries `table`, ClickHouse's error `code` and `name`, and no data. **Not tamper evidence and not an outage**: see "When the chain cannot be read" |
| (any status; the head in the line) | verify | - | `chain-shorter` | the newest verifier line's `krateo.audit.head_seal_seq` (absent or not a number counts as 0, the "not initialized yet" line too) is lower than the highest one of the last seven days: see "When the chain is shorter than before"; only lines where the verifier reached a verdict count (they carry `krateo.audit.checked_seals`): `store_unreachable` and `unreadable` are left out |
| `second_form_refused` | seal (event) | - | none (the verifier's `chain-not-ok` names the same problems) | the check before the first seal that fills the four more columns found a problem (`krateo.audit.problem_seals`); the run sealed without them. Not for use yet: see "Four more columns" |
| `second_form_waiting` | seal (a warning line) | - | none | that check could not be finished in this run (`krateo.audit.seal_form.reason`); the run sealed without them, the next one tries again |
| `seal_not_written`, `seal_not_unique` | seal (event) | 1 (seal) | `sealer-error` | after its insert the sealer found its seal missing from the table, or more than once; the verifier decides whether the chain holds |
| `tampered`, `unprotected`, `unsealed`, `stale` | verify | 1 | `chain-not-ok` | the chain is damaged, mirroring is off, rows lie outside every seal, or sealing stopped |
| `checkpoint_mismatch` | verify | 1 | `checkpoint-invalid` | a copy of a head that verifies, over a seal that is not what the chain says: the chain was rewritten |
| `checkpoint_invalid` | verify | 1 | `checkpoint-invalid` | the key service's head does not verify against a pinned key, or the signatures could not be checked at all |
| `checkpoint_key_changed` | verify | 1 | `checkpoint-invalid` | a pinned public key is not the key service's copy of that version |
| `head_regression` | verify, seal (event) | 1 | `checkpoint-invalid` | the head's seal is gone from the chain (a shorter chain), or a signed head was left aside (the record was rolled back; the head walk names the head). From the seal Job: the head's seal is gone, or a stored copy above the head verifies; no head and no copy is written (a signature that was asked for is discarded) |
| `head_detached` | verify, seal (event) | 1 | `checkpoint-invalid` | the chain no longer has the head's hash at the head's number, or the record is not a well-formed message |
| `head_missing` | verify, seal (event) | 1 | `checkpoint-invalid` | the record's data is gone (deleted, destroyed), or copies exist and the key service has no record |
| `sign_refused` | seal (event) | 1 (seal) | `checkpoint-invalid` | the chain does not verify, so the newest seal is not signed and the history is not endorsed |
| `signature_invalid` | seal (event) | 1 (seal) | `checkpoint-invalid` | the signature does not verify against the pinned key: nothing was written; fix the pin and the next run signs |
| `checkpoint_key_unpinned` | verify | 1 | `checkpoint-key-unpinned` | the head names a key version not in `checkpoint.publicKeys` that the key service vouches for (usually a rotation): pin it |
| `stale_head` | verify | 1 | `head-stale` | seals above the head are past their window, the lag and the grace: the signer is not keeping up |
| `anchor_overdue` | verify | 1 | `head-stale` | checkpoints are on, no head was ever written, and seals are past the lag and the grace |
| `signer_unavailable` | verify | 0 | `signer-unavailable` | the verifier's OWN read of the key service failed (`krateo.audit.signer.reason`: `unreachable`, `sealed`, `auth_failed`, `policy_denied`, `key_missing`, `request_refused`, `unexpected`); it can say nothing about the head. Not tampering |
| `anchor_pending` | verify | 0 | none | checkpoints are on, no head and no copy exist, the seals are young: the first seal run writes the anchor |
| `head_race` | seal (a warning line) | 0 | none | another pod wrote the head first; this one changed nothing |
| `head_copies_over_limit` | seal (a warning line) | - | none | more stored copies above the head than a run checks: `krateo.audit.checkpoint.copies_above` is how many there are, `krateo.audit.checkpoint.copies_above_checked` how many were checked. Changes no exit code. Look at the rows of the copy table above the head |
| `not_configured`, `unreachable`, `sealed`, `auth_failed`, `policy_denied`, `key_missing`, `key_wrong_type`, `key_exportable`, `request_refused`, `wrong_version`, `unexpected` | seal (a warning line) | 0 | none | the seal pod could not use the key service: the seal committed, the verifier reads the key service itself and says what it sees |
| `checkpoint_schema` | seal (event) | 1 (seal) | none | the copy table could not be created (a missing grant): the seal committed, nothing is signed this run; fix the grant |
| `chain_reset`, `mirroring_restored` | seal (event) | 1 (seal) | none | the seal chain was missing and restarted, or mirroring was off and has been restored (see below): the Job fails |

Precedence in the verifier: `store_unreachable` (stops there), `tampered`, `checkpoint_mismatch`, `checkpoint_invalid`, `checkpoint_key_changed`,
`head_regression`, `head_missing`, `head_detached`, `unprotected`, `unsealed`, `checkpoint_key_unpinned`, `checkpoint_copies_over_limit`, `checkpoint_work_volume_full`, `stale_head`, `anchor_overdue`, `stale`,
`signer_unavailable`, `anchor_pending`, `ok`. Which tamper status wins reads only facts that verify; a row the database writer adds that does not verify is
ignored and counted. `verifier-silent` means no verifier line at all in the hour.

The line also carries the status surface a page or a report can read without parsing job logs: `last_seal_at`, `checkpoints` (`on`, `off`),
`checkpoint.signed` (`yes`, `no`, `disabled`), `checkpoint.head_seq`, `checkpoint.head_key_id`, `checkpoint.behind`, `checkpoint.pending`,
`checkpoint.copies`, `checkpoint.copies_ignored`, `checkpoint.mismatched`, `checkpoint.copies_checked`, `checkpoint.head_forks`, `checkpoint.forks_acknowledged`, `checkpoint.forks_ack_unmatched`, `checkpoint.head_copies_missing`, `checkpoint.left_aside_seq`, `checkpoint.left_aside_sha256`, `checkpoint.fork_parent_seq`, `signer.reason`, and the declared labels `location.database`,
`location.key_service` (`status.labels`, shown as given and never verified). The newest line, as columns:

    SELECT
      JSONExtractString(Body, 'attributes', 'krateo.audit.status')                AS status,
      JSONExtractString(Body, 'attributes', 'krateo.audit.last_seal_at')          AS last_seal_at,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.signed')     AS signed,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.head_key_id') AS key_id,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.behind')     AS seals_behind,
      Timestamp                                                                   AS reported_at
    FROM otel_logs
    WHERE ServiceName = 'krateo-audit-worm' AND ResourceAttributes['k8s.namespace.name'] = '<namespace>'
      AND ScopeName = ''
      AND ResourceAttributes['krateo.identity.unverified'] = '' AND Timestamp <= now() + INTERVAL 300 SECOND
      AND JSONExtractString(Body, 'attributes', 'service.name') = 'krateo-audit-verifier'
      AND JSONExtractString(Body, 'attributes', 'krateo.audit.status') != ''
    ORDER BY Timestamp DESC LIMIT 1

`<namespace>` is the namespace of the release. With `nameOverride` set, `ServiceName` is that name.

A record older than `verify.staleAfterSeconds` is itself a finding (the verifier stopped).

### What the operator creates in the key service

The chart needs no administrator rights on the key service and never creates anything in it. Once, per install (the commands are
for OpenBao or any Vault-compatible service; the names are the values):

1. A Transit secrets engine at `checkpoint.signer.transit.mountPath` (`bao secrets enable -path=transit transit`).
2. The key, an ECDSA P-256 key that **cannot be exported**:
   `bao write -f transit/keys/<keyName> type=ecdsa-p256 exportable=false allow_plaintext_backup=false`. The preflight refuses any other type,
   and an exportable key (`key_exportable`), because its private half could leave the service. Reading the public key needs no export.
3. The policy of the seal job, and nothing else (it cannot export, rotate, trim, or reach another key). The last path is the signed head, in the
   key-value engine (version 2, mounted at `checkpoint.signer.transit.head.mountPath`, `secret` by default; its `data/` path):

       path "transit/sign/<keyName>"   { capabilities = ["update"] }
       path "transit/sign/<keyName>/*" { capabilities = ["update"] }
       path "transit/keys/<keyName>"   { capabilities = ["read"] }
       path "<head mount>/data/<head path>" { capabilities = ["read", "create", "update"] }

4. The verifier's policy (required: the verifier reads the signed head and the public keys itself), read-only:

       path "transit/keys/<keyName>"   { capabilities = ["read"] }
       path "<head mount>/data/<head path>" { capabilities = ["read"] }
5. The Kubernetes auth method, enabled and configured (its `kubernetes_host`, CA and a reviewer identity with TokenReview rights), and one
   role per job. Do not set `token_no_default_policy` (the preflight reads the token's capabilities, which the default policy allows):

       bao write auth/kubernetes/role/<sealRole> bound_service_account_names=<release>-seal bound_service_account_namespaces=<namespace> \
         audience=<audience> token_policies=<seal policy> token_ttl=5m token_max_ttl=10m

   and the same for `<verifyRole>` with `<release>-verify`. `<audience>` is `checkpoint.signer.transit.auth.audience`, required: a dedicated one keeps the
   pods' token from being accepted anywhere else.
6. If the service uses namespaces: create it and set `checkpoint.signer.transit.namespace`.
7. If a network policy guards the service: admit, from this namespace, the pods labelled `app: krateo-audit-worm-seal` and `app: krateo-audit-worm-verify`
   (with `fullnameOverride`: that name in front), and `app: krateo-audit-worm-export` with `export.signing.enabled`. The hourly and the full verifier carry
   the same label. A pod that is not admitted waits for `checkpoint.signer.timeoutSeconds` and says `unreachable`, on every run.

Then pin the key: `bao read -field=keys -format=json transit/keys/<keyName>` (or `transit/export/public-key/<keyName>`) gives each
version's PEM, and each goes in `checkpoint.publicKeys` as `{keyId: "<keyName>.v<N>", pem: ...}`.

If something above is missing, the seal Job's `keyinfo` step names the first missing one: `not_configured` (no address or key name),
`unreachable`, `sealed`, `auth_failed` (the login was refused: role, bound service account, namespace or audience), `policy_denied`
(naming the path that lacks the capability, the signed head's included), `key_missing`, `key_wrong_type`, `key_exportable`.

### Rotation

Rotate in the key service (`bao write -f transit/keys/<keyName>/rotate`); the next head names `<keyName>.v<N+1>`, and the verifier
says `checkpoint_key_unpinned` until you add that PEM to `checkpoint.publicKeys` (compare its fingerprint with the key service's first).
**Keep every old public key pinned**: the key service can trim old versions away (it then no longer has their public keys), and your
pinned copy is what still verifies the old copies. A key you stop trusting gets `validUntil`; a head it signed after that is
invalid. Never trim a key version whose copies you still want to verify without your pinned copy.

### Upgrading from 0.1.x

Checkpoints are off until you configure them. When you do, the first run on a key service path that holds **no record**, with seals but no copy,
recomputes the **whole** chain (the verifier's own check, and every row against its `row_hash`) and, only if it is clean, writes **one** signed
`kind=anchor` head over the newest seal. The verifier says `anchor_pending`, green, until then, and `anchor_overdue` (High) once the seals are past the lag and the
grace without one. If the chain does not verify, no anchor is written (`sign_refused`, the Job fails, every run until it is dealt with): the history is never
endorsed. A fresh install anchors its first seal the same way. An anchor that is interrupted leaves no trace and is retried.

### The head walk

Every signed head names the one before it: the number (`prev_head_seq`) and the sha256 of its message (`prev_head_sha256`). The verifier starts at the key
service's head and follows those names back through the copies in the database; the heads it passes are the current chain. A copy is found by the digest it
is named by, so a copy on that path is the message the next head vouches for, whatever else the table holds. A copy that verifies against a pinned key, is not
on that path and breaks one of these rules was **left aside**: two heads that name the same predecessor (a fork); two different messages for one seal; a head
whose number lies between another head's number and the number that head names; a head above the key service's head. A head that names a left-aside head is left
aside too. A copy that does not verify takes part in nothing and is counted in `copies_ignored`.

A head that was left aside is `head_regression` on every run, however many heads are signed afterwards. The line says which: `checkpoint.left_aside_seq` and
`checkpoint.left_aside_sha256` (the newest head of the branch), `checkpoint.fork_parent_seq` (the number of the head it grew from), `checkpoint.head_forks`
(the branches left aside). `checkpoint.head_copies_missing` is 1 when a head on the path names a predecessor that has no copy while older copies exist: a copy
that is gone is not an alarm by itself, but the walk cannot pass it and the line says so. The oldest copy that remains is not reported when everything below
it is gone too.

If the record was put back to an older version on purpose, name the head in `checkpoint.acknowledgedForks`: `{seq, sha256, reason}` of the newest head of the
branch, as the line shows it. The entry covers that head and the heads it names down to the fork, not a head that names it later (a digest names exactly one head, so a head signed on that branch afterwards is never covered), and it never switches the
check off. An entry that matches nothing (its head has gone, or the digest is wrong) is counted in `checkpoint.forks_ack_unmatched` with one `WARN` line and
changes no status.

The fast run walks over every copy by its stored digest, and checks the signatures of the copies written inside the fast window, the newest ones, every copy
that takes part in a fork or a jump, and every copy that is not the live seal's: at most `verify.copiesLimit` of the last two groups; more is
`checkpoint_copies_over_limit` until a full run, which checks every signature, has looked at them all. `checkpoint.copies_checked` says how many signatures a
run checked. The chart removes no copy: nothing in it expires or deletes a row of the copy table.

**The work volume does not grow with the copies.** The full run reads the copies in `verify.copyBatches` batches (8 by default): a dump step and a check step each, and the check step deletes its batch's messages, so the volume holds one batch's messages (about 1.8 KB a copy, an eighth of the copies at a time with the default) and, for every copy, two short lines (the first 32 hex of the digest, the predecessor it names, and one letter): about 130 bytes. With the default 64Mi and 8 batches that is room for about 176,000 copies, five years at one head every 15 minutes; more batches hold more (calculated at 130 bytes a copy plus 2,000 bytes for each copy of a batch; measured with 70,000 copies in 8 batches: a peak of 19.6 MB of the 64Mi volume):

| `verify.copyBatches` | copies that fit into 64 MiB | years at one head every 15 minutes |
|---|---|---|
| 4 | about 106,000 | 3.0 |
| 8 (default) | about 176,000 | 5.0 |
| 16 | about 263,000 | 7.5 |
| 32 | about 349,000 | 9.9 |

Every batch is two container starts, which is why the default is not higher; the value is at most 32. A run whose copies would not fit says so before it reads any (`checkpoint_work_volume_full`, with the bytes it needed and the bytes free in the log), and no step runs out of space in the middle. The fast run reads its few copies in one batch. The head walk itself holds the digests in memory (about 1 KB a copy in the walk's program), which is what the memory limit of the verify container has to cover. A step that the memory limit kills writes no line at all: the Job fails and `verifier-silent` fires when no line has come for `verify.silentAfterSeconds`.

The walk works on the copies that are in the table. The daily export keeps its own copy in the locked object store, independent of the database.

### Recovery of a lost head

A head that was deleted for good, destroyed or rolled back by the key service's operator is `head_missing` or `head_regression`: no new head is written until you
restore it (for a rolled-back head: as long as a stored copy above it verifies against a pinned key). For a rolled-back head the Job may still ask the key service
for a signature, which is then discarded: its log can show a sign call. Sealing goes on. The database holds copies of every head
written. **The one to put back is the newest copy whose signature verifies with a pinned key**, not simply the one with the highest number.

**1. List the newest copies.**

    SELECT lower(hex(SHA256(concat(c.message, c.signature)))) AS copy_id,
           toUInt64OrZero(extract(c.message, '\nseq=([0-9]+)\n')) AS seq,
           extract(c.message, '\nkey_id=([^\n]*)\n') AS message_key_id,
           extract(c.message, '\nkey_fp=([^\n]*)\n') AS message_key_fp,
           extract(c.message, '\nsigned_at_ns=([0-9]+)\n') AS signed_at_ns,
           extract(c.message, '\nseal_hash=([0-9a-f]{64})\n') AS copy_seal_hash,
           copy_seal_hash = s.seal_hash AS copy_is_the_seal
    FROM krateo_audit_checkpoint AS c
    LEFT JOIN krateo_audit_seal AS s ON s.seal_seq = toUInt64OrZero(extract(c.message, '\nseq=([0-9]+)\n'))
    ORDER BY seq DESC, c.signed_at DESC
    LIMIT 20

The line break before `seal_hash=` belongs to the pattern: the message has a line `prev_seal_hash=` too. Everything is read from the message, because only the message is signed.

**2. Check the signatures, from the top.** `pub.pem` is the entry of `checkpoint.publicKeys` with the row's `message_key_id`; no entry: the copy does not verify.
`RawBLOB` writes the message byte for byte; any other format adds or changes characters.

    clickhouse-client -q "SELECT message FROM krateo_audit_checkpoint WHERE lower(hex(SHA256(concat(message, signature)))) = '<copy_id>' LIMIT 1 FORMAT RawBLOB" > message.txt
    clickhouse-client -q "SELECT signature FROM krateo_audit_checkpoint WHERE lower(hex(SHA256(concat(message, signature)))) = '<copy_id>' LIMIT 1 FORMAT RawBLOB" > signature.txt
    sed 's/^vault:v[0-9]*://' signature.txt | base64 -d > sig.der
    openssl pkey -pubin -in pub.pem -outform DER | sha256sum | cut -c1-16                  # must be message_key_fp
    openssl dgst -sha256 -verify pub.pem -signature sig.der message.txt                    # must say: Verified OK

If the key has a `validUntil`, `signed_at_ns` must be before it. The first copy that passes is the one. None of the 20: raise the `LIMIT`.

**3. Compare it.** `copy_is_the_seal` must be 1. Compare it also with the log line of that head (`event.name=krateo.audit.checkpoint`) in the telemetry pipeline,
which a database writer did not write:

    SELECT l.Timestamp AS line_at,
           JSONExtractString(l.Body, 'attributes', 'krateo.audit.seal_seq') AS line_seq,
           JSONExtractString(l.Body, 'attributes', 'krateo.audit.checkpoint.key_id') AS line_key_id,
           JSONExtractString(l.Body, 'attributes', 'krateo.audit.checkpoint.key_fp') AS line_key_fp,
           JSONExtractString(l.Body, 'attributes', 'krateo.audit.checkpoint.signature') AS line_signature,
           line_key_id = c.key_id AND line_key_fp = c.key_fp AND line_signature = c.signature AS line_is_the_copy
    FROM otel_logs AS l
    INNER JOIN (
        SELECT extract(message, '\nseq=([0-9]+)\n') AS seq,
               extract(message, '\nkey_id=([^\n]*)\n') AS key_id,
               extract(message, '\nkey_fp=([^\n]*)\n') AS key_fp,
               signature
        FROM krateo_audit_checkpoint
        WHERE lower(hex(SHA256(concat(message, signature)))) = '<copy_id>'
        LIMIT 1
    ) AS c ON JSONExtractString(l.Body, 'attributes', 'krateo.audit.seal_seq') = c.seq
    WHERE l.ServiceName = 'krateo-audit-worm'
      AND l.ResourceAttributes['k8s.namespace.name'] = '<namespace>'
      AND l.ScopeName = ''
      AND l.ResourceAttributes['krateo.identity.unverified'] = ''
      AND l.Timestamp <= now() + INTERVAL 300 SECOND
      AND JSONExtractString(l.Body, 'attributes', 'event.name') = 'krateo.audit.checkpoint'
    ORDER BY line_at DESC

`<namespace>` is the namespace of the release. With `nameOverride` set, `ServiceName` is that name instead of `krateo-audit-worm`.
`line_is_the_copy` must be 1 in every row. In the raw line a `/` is written as `\/`; compare the decoded value. No row: there is no line to compare with; run the query once without
the namespace and look at the column `ResourceAttributes['k8s.namespace.name']` before you conclude that. Container log lines are kept for 7 days by default. A `line_signature` that contains `<REDACTED` was masked by the collector and cannot be compared.
If anything differs, the database is not what was signed: do not restore the head; treat it as tampering and find the chain you trust first.

**4. Write it back.** The version for `-cas` is `current_version` of `bao kv metadata get -mount=<head.mountPath> <head.path>` (0 if there is no record). Take it from the metadata, not from the
data: a head that was deleted softly has a version but no data.

    bao kv put -mount=<head.mountPath> -cas=<current_version> <head.path> seq=<seq> seal_hash=<copy_seal_hash> \
      key_id=<message_key_id> at=<signed_at_ns> message_b64="$(base64 < message.txt | tr -d '\n')" signature="$(cat signature.txt)"

A soft-deleted version can also be restored with `bao kv undelete`. A restore is a new version in the key service's own history.

**Restoring the key service from a backup.** The backup holds the head of the day it was made, so the record is older than the chain afterwards. In this order:

1. Suspend the seal CronJob: `kubectl patch cronjob <release>-seal -p '{"spec":{"suspend":true}}'`. Wait until no seal Job runs. The chart renders `suspend: false`:
   whatever applies the chart again (an upgrade, an operator) resumes it. The refusal above holds in that case too.
   Write down the number of the newest seal: `SELECT max(seal_seq) FROM krateo_audit_seal`.
2. Compare the checksum of the backup file. Restore the key service. Wait until every replica is unsealed and one is active. Sign in again: a login from before the restore may be gone.
   Roles and bindings are as of the day of the backup: check that no right given for an earlier recovery has come back.
3. Find the newest copy that verifies and compare it (1 to 3 above). Read `current_version` from the metadata.
4. Assign the login that may read and write this path; the seal Job's own role is not meant for it. Write the copy back (4 above). Take the login away again.
5. Run the verifier: `kubectl create job --from=cronjob/<release>-verify <name>`. It must say `ok`, or `stale_head` if seals wait for a signature.
   If sealing was suspended for longer than `verify.staleAfterSeconds` and records have arrived, it says `unsealed`: go on only if `krateo.audit.head_seal_seq` on that line is the number from step 1.
   Anything else, or a lower number: stop here.
6. Resume the seal CronJob (`"suspend":false`). The next run signs the newest seal.

**If the signing key was newer than the backup** (a key version made after it), that version is gone from the restored service. Do this after step 5. The change of
`keyName` applies the chart, which resumes the seal CronJob: step 6 is then done.

- Keep its public key in `checkpoint.publicKeys`: the heads it signed still verify with it.
- Do not rotate that key again: the next version would take the same number with another key. Switch automatic rotation off for it, or it reaches that number by itself.
- If something recreates declared keys (a reconciler), take the old name out of the declaration first. The lost key must not come back under the same name.
- Make a key with a new name, allow the seal and verify roles to use it, set `checkpoint.signer.transit.keyName`, and pin its public key. The chain goes on: older heads name the old key, newer ones the new key.

### What this guarantees, and what it does not

- **What the head proves.** Everything up to the head's number is as it was when the head was signed: a seal at or below it cannot be changed, removed or
  replaced without the verifier saying so, because the head names that seal's hash and is signed by a key that is not in the database or the cluster.
- **A database writer** (the audit tables and the copy table; nothing in the key service or the cluster) can rewrite seals and rows **above** the head until
  the next run signs: they are signed as they stand, because nothing before the signature can tell a rewrite from the truth. They can delete or rewrite rows
  before they are sealed. They cannot make the signer sign anything at or below the head, cannot get an anchor while a record or a copy exists, cannot make a
  tamper read as `ok`, `anchor_pending`, `signer_unavailable` or `store_unreachable`, and a row they add to the copy table that does not verify changes no
  status (it is counted as ignored). Rows that do verify must agree with the chain, so a genuine copy that no longer matches is itself the alarm. They can
  delete every copy; the key service's record is enough, and the next run puts one back. With the shipped sealer credential they can only insert.
- **`sealed_at`** is the moment of the seal, up to 1 ms after it (a random part below one millisecond that a sealing run uses to recognise its own seal; nothing recomputes it). It is stored and exported as found.
- **`stale` still reads `sealed_at`** (the 0.1.x rule): a writer who bumps it hides a stopped sealer from `stale` only; `unsealed` (rows past the last
  `window_end`) still fires. No checkpoint status reads it. `window_end` is in the hash chain only through the rows it holds.
- **Whoever controls the key service** can sign anything and **replace or roll back the head**; a rolled-back record is seen only against an independent
  copy: here, the copies in the database that verify, and the log lines in the telemetry pipeline, which a writer of the database alone did not write. A
  soft-deleted or destroyed version is detected from the key service's own answer, and a head deleted for good from the copies, as far as the key service
  and the copies are themselves honest. The next change, the export of heads to a locked object store, is what covers a key service and a database that are
  both lost or both controlled by the same party. **Whoever can edit the pinned-keys ConfigMap**, or the CronJobs and their scripts, can make the verifier
  trust a key of their own. Neither is a database writer.
- A signature vouches for the seal's hash, which covers the rows through the segment hash and the previous seal. `row_count`, the window and `sealed_at` are
  signed as found; a copy that verifies and disagrees with the live seal on them is `checkpoint_mismatch`.
- **The Alerts read the database they watch** (`otel_logs`): an administrator of that database can delete the status lines before the hourly evaluation. The
  second copy only helps if the collector also exports the lines elsewhere.
- **An outage is not tampering.** The audit database being unreachable is `store_unreachable` (its own status and Alert, written without the database); the
  key service being unreachable is `signer_unavailable`, said only by the verifier's own read. Neither is a tamper-class status, and neither can be mistaken
  for the other.

## Four more columns

The seal table can take four more columns: `seal_form`, `newest_ns`, `period_days` and `earlier`. A new table has them; krateo-observability's schema Job adds them to a table that exists.
**They are not used yet**, and not every path behind `seal.periodDays` and `verify.pin` is tested: leave both at their defaults. Once `seal.periodDays` has been set, an older release of
this chart cannot read the chain any more, and an older `audit-verify-day.sh` cannot check the exported days.

## When the seal chain is dropped

(Dropping the seal table together with the log table and its view leaves nothing to reset: see "When the chain is shorter than before".)

If the seal table is dropped or truncated while the WORM table still holds rows,
the next seal run does **not** restart from the canonical genesis. It starts a
new chain from a marked *reset* genesis, emits `chain_reset` (ERROR) and fails
the Job. Because the new chain never links to the canonical genesis, the
verifier reports `tampered` (`1:linkage`) on every run from then on: the lost
history can never verify green again.

## The time zone of the schedules

Every CronJob (seal, verify, export, export verify) carries `spec.timeZone`, set from the one value `timeZone` (an IANA name, default `Etc/UTC`, never empty; Kubernetes 1.27 or later). Without it the clock of the control plane decides when `"0 2 * * *"` is. The export's days are UTC days, so a different zone moves only when the run starts, not which day it writes.

## Two sealers at once

A seal's number is read, then incremented, then written. Releases up to 0.2.0 wrote it with no guard, so a second sealer in the same second (a Job started by hand from the CronJob, or a second release on the same tables) wrote a second seal with the same number, and the chain could never recompute again: `verify` says `tampered`, with no tampering, until the extra seal is dealt with. The CronJob's `concurrencyPolicy: Forbid` only stops the CronJob's own runs. **On an earlier release, do not start a seal by hand.**

From 0.2.1 the server decides. The seal table carries `non_replicated_deduplication_window`, and each seal is inserted with the token `seal-<number>-<hash of the previous seal>`: two sealers racing for one number have the same predecessor and so the same token, and the second insert is dropped; a number that comes up again after a restore has another predecessor and is never taken for a repeat. The sealer then reads the number back: a seal that is its own is sealed; one that is another's is a `seal_race` (WARN, exit 0): this run writes, signs and anchors nothing, and the other run's seal stands. A number that is not in the table after the insert is `seal_not_written`, and one that is there twice is `seal_not_unique` (both ERROR, the Job fails).

A table made by an earlier release gets the setting from the first run, which needs the right `ALTER MODIFY SETTING` on the seal table. Without the right the run does **not** stop sealing: it seals as before and says `seal_unguarded` (WARN) once per run, which means nothing guards against two sealers at the same time (so do not start a seal by hand), and a number that does come out twice is still reported at once by the read-back, as `seal_not_unique`. When the right is given, the next run sets the setting and the warning goes away. A fresh installation has the setting from the start.

**Repairing a chain that broke this way** (only a person with write access to the seal table can; suspend the schedules first). Find the numbers that appear twice: `SELECT seal_seq, count() FROM <seal table> GROUP BY seal_seq HAVING count() > 1`. Each of the two rows was written with its own `krateo.audit.seal` line in the telemetry (`seal_seq`, `seal_hash`), so both are witnessed. Keep one row per number and delete the other: the next seal's window starts at the kept row's `window_end`, so the rows of the deleted window are covered by it. Seals written after the doubled number chain to one of the two rows and may have to go as well; do not delete anything you cannot match to a witness line. Then run `verify`. What stays provable: every row still hashes to its `row_hash`; every seal before the doubled number still recomputes; if the signed head is on, every copy up to the last signed seal still verifies. What does not: a deleted seal row looks the same whether it was a duplicate or an attempt to hide one, so the deletion and its reason belong in your records, next to the two witness lines.

## The compare of the source table with the copy (0.2.8)

The copy is written by a view from the source table (`krateo_audit`), and the seal and the verifier read the copy. The compare reads both, for hours that are closed and sealed, and says
**per day**: equal, rows missing in the source, rows only in the source, rows different. It gives counts and the first hour, never contents. It has its own status line (event
`krateo.audit.compare`, service `krateo-audit-comparer`), its own statuses and its own Alerts, and it writes nothing: not in either table, not anywhere else.

**How.** The copy keeps a hash of every row, made from the original columns (and not from the time of ingestion). The compare computes the same hash over the source's rows and compares, hour by
hour, the number of rows and two sums over the hash (the sums do not depend on the order of the rows). Where an hour is equal, that is all. Where it differs, the hour is read again after
`compare.recheckSeconds` (a block inserted between the two reads of the two tables would look like a difference), and what still differs is read row by row **inside the server** and counted:
a hash only in the copy is a row missing in the source; a hash only in the source is a row only in the source; a pair of those with the same time and ids is one row different. The copy's
stored hash is taken as it is: the verifier already shows that the stored hash is the hash of the stored content. Reading the source costs the whole of Body and the maps for the hours compared;
reading the copy costs the time and the hash.
The hash is over the text of the columns as the source table stores them: a row inserted with another time precision or map order is converted to the table's before the view hashes it. Before comparing, the job reads the types of the eight hashed columns of both tables (a `LowCardinality` wrapper gives the same text and is not a difference). If one differs, for example a time precision changed on the source after the rows were hashed, every older row would look different: the line says which column in `column_types_differ`, and the `compare_mismatch` text says to look at it first. It changes no status, so a type cannot be changed to silence the compare. The row hash contains the record's time as text in the server's time zone: keep the ClickHouse server on UTC, and don't change its time zone later, because every older row would then hash differently.

**Two speeds, nothing remembered.** The fast run (`compare.fast.schedule`, every hour) compares the closed hours of the newest `compare.fastDays` days. The night run
(`compare.night.schedule`) compares, of the older days, those whose day number leaves the same remainder, divided by `compare.cycleDays`, as today's day number: each older day comes round
once in `cycleDays` nights, if the night run runs; the line says which slice it did (`slice`, `range_from`, `range_to`). Nothing is kept between runs.
An hour is closed when its end and `compare.marginMinutes` are not after the end of the newest sealed window or after now. In an hour that holds a copy row no seal covers yet, every
sealed copy row must still be in the source, and that is counted; what is only in the source is left undecided until a seal covers the rest (`hours_skipped_unsealed` counts those hours).

**The full run.** `compare.full` is a third CronJob, `<release>-compare-full`, suspended and started by hand: `kubectl create job --from=cronjob/<release>-compare-full <name>`. It compares every day
from the oldest comparable hour up to now, **one day at a time** (not in one query), and writes its line with `mode` `full`. After a settled case (a restore, a time the view was missing):
acknowledge the difference in `compare.acknowledgedGaps`, then run the full comparison once. Its own limits are `compare.full.activeDeadlineSeconds` and `compare.full.queryTimeoutSeconds`.

**Needs the login.** The compare needs the ClickHouse login `audit_comparer`, created by krateo-observability 0.1.129. The pod's reference to that Secret may be missing (only the compare's; the seal and verify pods stay hard on theirs). Until the login exists, every run reports `compare_not_permitted` ("the comparer login is not set up yet"), compares nothing and exits 0, so no Job fails; `compare-unhealthy` opens after `compare.unhealthyAfterSeconds`. A login the server refuses reports `compare_not_permitted` too, with the text "the comparer login was refused" (code 516) and exit 1: the Secret is there, its password or user is wrong.

**What is not a difference.** The compare skips, and says on the line which bound applies (`floor`): hours older than `compare.sourceRetentionDays` less two days (the source drops rows by itself),
hours before the oldest retained sealed window (the copy expires by whole windows), and hours up to the one in which the copy began. A row present a different number of times in the two
tables (the same row inserted twice) is counted as `rows_duplicates` with a WARN line (`compare_duplicates`) and is not a difference. A known difference, such as a restore from backup of either table or a
time the view was missing, is declared in `compare.acknowledgedGaps` with its hours and the most rows of each kind it may hold: more than a number in that period is alarm again, in full.

**Rights.** One ClickHouse login, `audit_comparer` (`compare.credentialsSecret`), with SELECT on the source, the copy and the seal table, in the read-only profile of the verifier. Without the
grant the job says `compare_not_permitted`.

| Status | Severity | Means |
|---|---|---|
| `ok` | INFO | every compared hour is equal |
| `compare_mismatch` | ERROR | a difference: `rows_missing_in_source` (first), `rows_only_in_source`, `rows_different`. The Job fails |
| `compare_duplicates` | WARN | rows present a different number of times; the run goes on |
| `compare_nothing_to_compare` | INFO | no closed hour in this run's range (`reason`) |
| `compare_not_permitted` | ERROR | the login may not read a table (the line names it); or the login is not set up yet (exit 0); or the server refused it (code 516) |
| `compare_timeout` | ERROR | a query ran past `compare.queryTimeoutSeconds` |
| `compare_unreadable` | ERROR | a table could not be read, or an answer was not a number |

The line carries, under `krateo.audit.compare.`: `mode`, `slice`, `range_from`, `range_to`, `floor`, `hours_compared`, `hours_skipped_unsealed`, `hours_rechecked_equal`, `rows_source`, `rows_copy`,
`days_checked`, `days_equal`, `days_missing_in_source`, `days_only_in_source`, `days_different`, `rows_missing_in_source`, `rows_only_in_source`, `rows_different`, `rows_duplicates`,
`rows_acknowledged`, `first_bad_hour`, `column_types_differ`, `server_time_zone` (the ClickHouse server's time zone, which the text of a row's time is written in;
`unknown` on a line written before it was read). The lines written without the database (`compare_not_permitted`, `compare_timeout`, `compare_unreadable`) carry `mode`, `table` and `code` only.

| Alert | Severity | Fires when |
|---|---|---|
| `krateo-audit-worm-compare-mismatch` | Critical | a line of the last `cycleDays` + 1 days says `compare_mismatch` and is newer than the last line of a full run that said `ok`. A clean night does not end it (the night run looks at one slice); a full run that finishes `ok` does, and a mismatch after it opens it again. With no full run it holds until a whole cycle has gone by with none |
| `krateo-audit-worm-compare-unhealthy` | High | `compare_not_permitted`, `compare_timeout` or `compare_unreadable` within `compare.unhealthyAfterSeconds` (a day), nothing has compared within it, and the oldest line of the compare within `compare.unhealthyLookbackSeconds` (7 days, at least twice the first) is at least that old: bad for a day, never in the first hours of an installation |
| `krateo-audit-worm-compare-silent` | High | no line of the fast run for `compare.silentAfterSeconds` |

**What it costs.** With R rows a day, B the average bytes a row of the source (Body and maps), V the rate at which one query reads and hashes them and C the rate at which it reads the copy (about
80 bytes a row), D days take `D * R * (B / V + 80 / C)`, and each hour that differs adds about `(R / 24) * (B + 80) / V`. The memory is a grouping by hour (24 groups a day), not rows. The numbers for 1, 35 and 730 days are measured with
`tests/measure-compare.py` (a table of calculated figures, to be replaced by measured ones).

**What it does not prove.** It finds a difference between the two tables; it cannot tell which one is right, and it sees nothing that was changed in both tables before the next signed head.

## What it can't see

Deleting the newest seal **and** every row in its window leaves a shorter chain that is still
valid, so the chain alone reports `ok`; with checkpoints on, the head names a seal the chain no longer has and the verifier says
`head_regression`. See The signed head for what remains.

## Proof

`tests/verify-docker.sh` runs in CI on one ClickHouse container, through each kind of chain
damage and a 5,000-seal chain, on UTC and on a non-UTC server.


`tests/checkpoints-docker.py` runs the pod's real steps, each in its own image with a read-only root as uid 65534, against a real
OpenBao dev server with a Transit engine and the key-value engine, and a real ClickHouse. It proves, each with a control in the same run: a signature made
by the key service verifies offline with `openssl` (and a flipped byte does not); the first anchor is written once, never over a chain that does not verify,
and an interrupted or wrong-pin attempt leaves no trace; a consistent rewrite at or below the head is `head_detached` or `checkpoint_mismatch` and nothing is
signed, with `sealed_at` bumped too; deleted, junk and forged copies change no status; a rolled-back, soft-deleted, destroyed or deleted-for-good record is
`head_regression` or `head_missing` and the recovery from the newest copy works; seals above the head are `stale_head` from `window_end`, never from
`sealed_at`; a stop after any step leaves no trace, and after the write the next run only repairs the copy; a wrong pin for three runs and then the pin
fixed recovers with no operator step; two pods racing give one head advance and one copy; the database going away at the first query and in the middle of
a run is `store_unreachable`; a configured chain that never anchors is `anchor_overdue`. `tests/mutations.py` breaks the six most important properties
one at a time in a copy of the scripts and requires the named checks to fail. `tests/schema-sparse.py` validates sparse documents against the schema.
The login goes through the same request as the Kubernetes method, with the JWT method mounted at that path; `tests/e2e-kind.sh` proves the Kubernetes method
itself. `tests/render-isolation.py` holds the credential split of each step and the render guards.

`tests/e2e-kind.sh` (run in CI by `kind-suites.yaml`) runs the chart's real `seal.sh` and `verify.sh` against a real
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
  as the head going backwards in the integrity-line history, which the
  `chain-shorter` Alert reads. The verifier itself says `ok` ("not initialized yet") and the sealer
  reports no reset, so that Alert is the only trace in the log stream; add ClickHouse's own query
  log of who ran the `DROP`.
- Physical prevention needs an external WORM anchor (object-lock storage), which
  this chart does not write to (the signed head, above, makes a rewrite detectable).

## The export (optional, off by default)

`export.enabled=true` adds a CronJob that writes, for each closed UTC day, a **copy of that day's sealed records** (write-once while the bucket lock is on, `export.lock.enabled`, default false) to an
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
| `checkpoints.jsonl` | only with `checkpoint.enabled` and a day of at least two seals: the signed heads the sealer wrote for the day's seals below its last one (`seal_seq`, `kind`, `key_id`, `signed_at_ns`, `message_b64`, `signature`), listed in the manifest like any file |
| `manifest.json` | written after the files it lists: a day without it is incomplete |
| `manifest.<manifest sha256>.<16 hex>.sig` | only with `export.signing.enabled`: the signature of the manifest (see "Signing the export"), an object of its own, never listed in the manifest, written with the day's lock |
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
| `foreign` | all of that, and other versions exist too: the stored copy is intact and an incident is open |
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

**`probe/`.** A write-only run puts `<prefix>/probe/<UTC date>.txt` to test the condition. It is not a record of a day, it is not locked by this Job (a bucket with a default retention would lock it anyway), and every check ignores it.

### Which version counts

A store with versions can hold several copies of `manifest.json` and of each file. Neither the newest nor the oldest is the version that counts, because the hash chain has no key and can be recomputed by
anyone who can write. **The version that counts is the version of `manifest.json` whose sha256 equals the one the database recorded for that day (later: the signed checkpoint), and of each file the version the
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

**Old versions (`NoncurrentDays`): 1 day with the lock on, 7 days without one.** A locked version cannot be removed before its date whatever the rule says, so a short rule only tidies up. Without a lock the rule is the only thing that decides how long a replaced or deleted file can still be got back from an earlier version: seven days gives somebody time to notice (the daily check says `differs` the same night); set `"NoncurrentDays": 7` in the rule above for a bucket that has no lock. Expiry follows `export.lock.retentionDays`, or, with no lock, whatever period the platform's retention for the copy is (N in the rule).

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
(`manifest`, `file`, `seal`, `segment`, `row`, `count`, `lock`, `chain_link`, `missing_day`, `version_differs`, `signature`), and ends with `ok` or `FAILED`.

With `--retention-days N`, a day before the oldest directory given whose retention has passed is `expired` (removed by the lifecycle, which is correct), not `missing_day`, and the output says
`chain verified from <day>`: the chain cannot start at the genesis any more once the first days are gone. A hole after a present day is always `missing_day`. For each day the script prints
`locked since <applied_at of the first lock record>, retained until ...` or `no lock record: never locked by this export`. The store's own answer (`aws s3api get-object-retention`, with the reader's key) stays
the authority; the files only document it, and when a day was *written* is the objects' `LastModified` in the store, because the manifest deliberately holds no time.

### Retries of the store's requests

Requests the store refuses for a short time are repeated for at least `export.s3.retry.seconds` (default 60). A call that fails with an error that may pass (HTTP 500, 502, 503 or 504, SlowDown, ServiceUnavailable, InternalError, a timeout, a refused or reset connection) is tried again every `export.s3.retry.pauseSeconds` (default 3) until that time has passed since the call began; then it fails with the store's own error and nothing counts as uploaded. AccessDenied, NoSuchKey, NoSuchBucket and any other 4xx are answers: they end the call at once and are never repeated. Inside each attempt the CLI makes `export.s3.retry.attempts` of its own (default 3, the CLI's standard mode; its legacy mode was measured not to repeat a 503 at all, so the mode is not a value; before 0.2.4 the CLI alone made 5). A small call waits 30 s for the answer, the put and get of a day's files 300 s, per attempt. What bounds an upload is not a value of its own: the read timeout covers only the wait for the store's answer, so a large file is bounded by the Job's `activeDeadlineSeconds` alone, and when that ends the Job the last line is written with the reason `deadline` (below). The read-back of an object through a pipe (`s3 cp ... -`) cannot be started again halfway, so it has the CLI's attempts only. Every repeat is written to the container's log.

The longest one call can take is `seconds` + `pauseSeconds` + `attempts` x 310 s (10 s to connect and 300 s for the answer, per attempt) plus 10 s for the CLI's own waits between its attempts, 1003 s with the defaults. The 10 s is an allowance over what was measured: with three attempts the CLI's waits summed to at most 2.08 s against a store answering 503 SlowDown and 0.22 s against 503 ServiceUnavailable, ten runs each. The render refuses an `export.activeDeadlineSeconds` or `export.verify.activeDeadlineSeconds` that is not above it. When the Job's time limit is reached the kubelet sends TERM and kills 60 s later (`terminationGracePeriodSeconds: 60`): the producer then writes its last line with the reason `deadline` (or `exporter_interrupted` for another stop), the seconds it ran, the tasks given to the store helper and the days exported, waiting about 10 s for the helper. `tests/s3-retry-docker.py` (the loop against a stand-in store and the real CLI image) and the `deadline` scenario of `tests/export-flow.py` show both.

### Signing the export

Off by default (`export.signing.enabled: false`): the run line says `signing=disabled`, NOTES says the export is **not signed**, and nothing about a key service is rendered
(no container, no ConfigMap, no Alert; the export's ServiceAccount is still there and named, with no token mounted). Without a signature the manifests prove only what the database says: they match its record, or they do not.
An installation with no key service is therefore quiet, not alarmed: the unsigned-day Alert exists only once signing is configured.

Switched on, each day's manifest is signed by a **second key** in the key service that `checkpoint.signer.transit` names (the same address, auth mount, audience, namespace and CA;
`export.signing.keyName`, `.role` and `.publicKeys` are the export's own). The key is not the one that signs the heads: a key that signs both could be made to sign a forged head
by whoever can ask it to sign. The chart holds no key and no secret: only names and public keys. The export pod gets two more containers, `sign` (the key service's image; the
pod's projected service-account token and nothing else) and `check` (the OpenSSL image; no credential and no environment). The three kinds of credential stay in three containers.

What is signed (UTF-8, `\n` line ends), built by the `sign` container from the manifest **file** it is given (it computes the sha256 and reads the day out of the file; the
producer states neither):

    krateo-audit-manifest/v1
    alg=ecdsa-p256-sha256
    key_id=<keyName>.v<N>
    key_fp=<first 16 hex of the sha256 of the DER public key>
    day=<YYYY-MM-DD>
    manifest_sha256=<64 hex>
    chain_origin=<64 hex: the seal_hash of seal 1>
    installation=<export.signing.installationId, or ->
    signed_at_ns=<that container's clock, Unix ns>

The `check` container verifies the signature against the **pinned** public keys (`export.signing.publicKeys`, a ConfigMap: not the database, not the key service) before anything is
uploaded, and refuses one that does not verify, one that names a key that is not pinned or whose fingerprint is not the pin's, or one signed after the key's `validUntil`: a locked
object cannot be taken back. The signature object is `{"schema":"krateo-audit-export-sig/v1","day","manifest_sha256","key_id","message_b64","signature"}`, named
`manifest.<sha256 of the manifest>.<first 16 hex of its own sha256>.sig`: nothing that took a name before can block it, and a repeated attempt adds an object and overwrites none. It is
written beside the day with the day's lock and recorded in the bookkeeping table with the day's other objects, so the verifier checks that it is in place.

**The chain's identity.** After a restore the recipe brings the old seals back, so the origin (the `seal_hash` of seal 1) is the same and the earlier signatures still name the right chain. `chain_origin` is the `seal_hash` of seal 1, which an auditor sees in the first day's `seals.jsonl`; it binds a genuine day to its own chain, so that a signed day of
one platform cannot be presented as another's when both use the same key service. `installationId` is an optional second label with the same effect. The auditors' script compares both
across the days it is given, and with `--chain-origin` and `--installation` when the auditor knows them.

**The key service being down never blocks a seal or an export.** The day is written and locked unsigned, the run line says `signing=down:<reason>` (`unreachable`, `sealed`, `auth_failed`,
`policy_denied`, `key_missing`, `key_wrong_type`, `key_exportable`, `timeout`) or `refused:<reason>` (the check step would not let a signature through: a wrong pin), and
`krateo.audit.export.unsigned_days` counts the days in the last `export.signing.backfillDays` days with no signature. A later run signs them: it regenerates the day's manifest from the
database (which must hash exactly as recorded, or the run fails with `repair_mismatch`, the alarm it always is) and uploads **only** the signature object, with the day's lock, which a locked
day allows because the signature is an object of its own and the manifest never changes. `krateo.audit.export.signed_late_days` counts those. The Alert `export-unsigned` (High, not a sign
of tampering) fires when a day has stayed unsigned for more than `export.signing.alertAfterSeconds`. The key service's egress is a rule of `export.networkPolicy.egress`, like the store's.

**The heads.** With `checkpoint.enabled` the day's `checkpoints.jsonl` holds the signed heads of the seals **below** the day's last seal, each with its message and signature as the key service
returned them. The newest seals of a day are covered by the heads of the next day's file: a head can still be written, after the day was exported, for a seal that already exists, and a
locked file that changed could not be regenerated as recorded. A head is signed by the heads' key, at seal time; the manifest signature is made by the export's key, at export time, over
the whole day. The two are independent checks.

**What the signature proves, and what it does not.** That the export job, with access to the key service, made this manifest, at the latest at the time in the message (never before
the day's end). An auditor with the pinned public key and the bucket alone can tell it from a false day written by someone who can write to the bucket, whatever the database says. Whoever
controls that job **and** the database can sign false days from then on; they cannot change a day that is already locked, nor make an earlier signature say something else. The time in the message is
that container's clock: claimed, not proven. The auditors' script checks only that it is not before the end of the day it signs; it does not make it a trusted time. The key service's own operator can sign anything with the key: the pin names a key, not a person.

**For auditors**, with the public key from your own pinned copy (`bao read -field=keys -format=json transit/keys/<keyName>`, or `transit/export/public-key/<keyName>/<N>`):

    bash audit-verify-day.sh --manifest-pubkey manifest-v1.pem --head-pubkey head-v1.pem --chain-origin <seal 1's hash> --installation <label> day-21 day-22

Repeat `--manifest-pubkey` for every key version. A day with no signature object that verifies is `signature`, and so is a signature made by a key that is not given, one over another
manifest, another day, another chain or another installation, and a head that does not verify or whose seal is not the seal of `seals.jsonl`. With `--manifest-pubkey` the manifest that counts is the one a
signature names, and no recorded hash is needed; with both, it must be both. The last line then says `signed by a pinned key, with no database`.

### Finding a record by event time

Days go by arrival, not by event time. To find the record of an event at time `t`: start at the day of `t` and read the manifests of that day and of **every later day**; a day can hold the
record only if `event_time_min_ns <= t <= event_time_max_ns`. Manifests are small. How late can a record arrive? The collectors retry a failed send for 300 seconds per hop and then drop it
(`max_elapsed_time`), so normal lateness is minutes; but there is **no guaranteed bound**: a collector that was down and replays its log files, or a long outage of the database, delivers
arbitrarily old events. A reader that fetches events from another system's store (an identity provider's, for example) can bring in records as old as that store's retention; days go by arrival, so
nothing changes for the chain, but the event time of such a record can be far older than the day it is in. Do not assume a day.

### The Job's line and its Alerts

One JSON line per run on stdout (`event.name=krateo.audit.export`): `krateo.audit.export.result` (`success`, `idle`, `waiting`, `failed`), `.reason`, `.days_exported`, `.last_day`, `.retained_days`,
`.rechecked_objects`, `.lock` (`locked` or `unlocked`), `.readback` (`verified`, `not_verified` or `none`), `.mode`, `.conditional` (`works`, `ignored`, `unsupported`), `.repaired_days`, `.unlocked_days`. The signature adds `.signing` (`disabled`, `idle`, `ok`, `down:<reason>`, `refused:<reason>`), `.signed_days`, `.signed_late_days`, `.unsigned_days` and `.unsigned_late_days`; with `export.signing.enabled` the Alert `export-unsigned` (High) reads the last. The verifier prints its own line
(`event.name=krateo.audit.export.verify`) with `.verify.days`, `.verified`, `.differs`, `.foreign`, `.retention`, `.unreadable`, `.incomplete`, `.findings`, `.late`; with `verify.enabled` three more Alerts read it: `export-verify-findings` (Critical),
`export-unverified` (High: an uploaded day not verified within `export.verify.withinSeconds`) and `export-verifier-stale` (High: the verifier has not run healthy in that time, **also when it never ran**). With `alerts.enabled` three Alerts read the writer's line: `export-failed` (High: the last run failed and none has been healthy since), `export-stale`
(High: no new day exported within `export.alerting.maxAgeSeconds`, **also when none ever was**) and `export-object-differs` (Critical; it can only fire when the writer's key may read, otherwise the verifier is the check).

### When the Alerts fire and clear

Every Alert is evaluated **every 15 minutes**: HyperDX looks at one whole interval, aligned to UTC, so an interval of an hour or a day would report a problem only when it ends. What an Alert holds
is a gate in its condition, not its interval. The Alerts select on `ServiceName`, on the release's namespace
and on lines that were read from the pod's own log and are not dated in the future. Every pod template of this chart sets the service's name with the annotation `resource.opentelemetry.io/service.name`
(the release's own name in `nameOverride`): the collector names a service from the pod's `app.kubernetes.io/instance` label before `app.kubernetes.io/name`, and under an operator that instance can carry a suffix, but an
annotation is read after the labels and wins (this needs the collector's pod-metadata extraction to read that annotation). Lateness is counted from the line the job writes; add the schedule's gap for the time between the damage and the job that sees it.

A fire is a value of at least 1, and where the condition is a subquery over the whole table every row of the window counts once it holds, so the number in an incident is the number of log lines, not of errors.

| Alert | fires | worst delay after the line | clears |
|---|---|---|---|
| `checkpoint-invalid` | the newest line of the verifier, or the seal Job's newest line about the signed head, has a status in the Alert's set | 15 min | 15 min after a newer line of the same Job: from the verifier any other status, from the seal Job a head that was written |
| `chain-not-ok`, `checkpoint-key-unpinned`, `signer-unavailable`, `head-stale`, `store-unreachable` | the newest line of the job (within a day) has a status in the Alert's set | 15 min | 15 min after a newer line with another status (the seal runs every 15 minutes, the verifier every hour) |
| `verifier-silent` | no verifier line for `verify.silentAfterSeconds` (5400) | 15 min after the 90th minute of silence | 15 min after the next line |
| `export-failed`, `export-object-differs`, `export-unsigned`, `export-verify-findings`, `export-unverified` | a line of that kind in the last `export.alerting.failedWindow` (a look-back, 2d, always longer than the job's cycle) that no healthy line follows | 15 min | 15 min after the next healthy line, or when the look-back passes |
| `export-stale` | no day exported for `export.alerting.maxAgeSeconds` | 15 min | 15 min after the next day is exported |
| `export-verifier-stale` | no healthy verifier run for `export.verify.withinSeconds` | 15 min | 15 min after the next healthy run |

Failure reasons: `chain_broken`, `chain_gap`, `chain_link_broken`, `object_differs`, `readback_mismatch`, `lock_not_in_force`, `lock_not_applied`, `lock_refused`, `lock_date_out_of_range`, `bucket_without_lock`, `bucket_missing`,
`store_unreachable`, `store_denied`, `upload_digest_mismatch`, `clickhouse_*`, `store_timeout`, `deadline` (the Job's time limit stopped the run), `exporter_interrupted`. A day stuck on `object_differs` means the store holds an object under a key this export wants, with other content: look at the object, do not
delete it blindly. Do not change `export.partMaxBytes` while a day is half written (the parts would differ from the ones already there).

## The database login

Every Job (seal, verify, export, export verifier) gives `clickhouse-client` its login as the environment variables `CLICKHOUSE_USER` and `CLICKHOUSE_PASSWORD`, read from the Secret named in `clickhouse.credentialsSecret`; no script puts either on a command line, so the password is not in the process list. From 0.2.0 the seal and verify Jobs do this as well (they used to pass `--user` and `--password`, and named the variables `CH_USER` and `CH_PASSWORD`). A password of your own may therefore start with a dash. The platform's generated passwords never did.

## Where the images come from

`images.keyService` (the key service's CLI) is pulled from `quay.io/openbao/openbao` (also published at `ghcr.io/openbao/openbao`). `images.openssl` is `alpine/openssl`,
which is published on Docker Hub only: a cluster that must avoid Docker Hub's pull limit mirrors it and sets `images.openssl.repository` (any image with `openssl` on its PATH
will do). Neither image is referenced by any Job unless `checkpoint.enabled` (the seal and verify pods) or `export.signing.enabled` (the two extra containers of the export pod) is on.

## What a container scanner says about the Jobs

Every container of the seal, verify, export and export-verify pods runs with the runtime's default seccomp profile (pod and container), user and group 65534,
a read-only root, no capability and no privilege escalation (`podSecurityContext`, `containerSecurityContext`; a render test reads every container of every
CronJob). One hint stays by choice: "restrict container images to trusted registries". The images are values (`image`, `images.*`, `export.image`), pinned
by tag, and an operator mirrors them into a registry of their own; the chart cannot know which registry that is, and a fixed list in the chart would break
an air-gapped install. Set the registry in those values and dismiss the hint for the registries you trust.

## Values

See `values.yaml`. Key knobs: `export.*` (the daily export, above), `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`.
See `values.yaml` and `values.schema.json` (every object is closed). Key knobs: `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`/`checkpointTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`, the limits `clickhouse.connectTimeoutSeconds`, `seal.queryTimeoutSeconds`, `verify.queryTimeoutSeconds`, and for checkpoints `checkpoint.{enabled,graceSeconds}`,
`checkpoint.signer.transit.{address,mountPath,keyName,namespace,auth.*,tls.*}`, `checkpoint.publicKeys`, `images.*`, `workVolume`,
`status.labels`.

A default install has `checkpoint.enabled: false`: it seals and verifies the chain as it always did and the line says `checkpoints=off`.
Turning it on needs `checkpoint.signer.transit.{address,keyName,auth.sealRole,auth.verifyRole,auth.audience}`; the render fails and names the one that is missing.

## Scope

Stored records are sealed, so later changes would be noticed; the seal does not prevent them.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials this chart does not hold yet.

## ClickHouse over TLS

`clickhouse.tls` (default `enabled: false`; the render is then exactly what it was without it). When enabled, the jobs of this chart (seal, verify, export, export-verify) connect to `clickhouse.tls.port` (9440) instead of `clickhouse.port`,
with `secure` on and the CA from the ConfigMap `clickhouse.tls.caConfigMap.name` (key `ca.crt`, in the release's namespace) mounted at `clickhouse.tls.mountPath`. The chart renders a client config
(`/etc/clickhouse-client/config.xml`) that is secure, `verificationMode: strict` and trusts no other CA; the scripts are not changed, they already pass `--port "$CH_PORT"`. The server's certificate must come from that CA; its name is not checked by clickhouse-client (measured, also with strict), so any server of that CA is accepted.
The export's network policy allows the encrypted port instead of `clickhouse.port` while it is on. An enabled switch with no CA name is refused at render. The server must listen on the encrypted port first (the platform chart's ClickHouse settings.tls).
