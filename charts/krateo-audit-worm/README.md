# krateo-audit-worm

Tamper-evidence (WORM) for the Krateo audit trail.

The OTel collector already writes the canonical audit records (`event.name="audit"`)
to the ClickHouse `krateo_audit` table with 365-day retention. That table is a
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
| `…-seal`, `…-verify` ServiceAccounts | no RBAC; their projected token is how the pods log in to the key service |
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

From 0.1.14 each carries `spec.severity`, which incidents copy; it needs alert-provider-crd 0.2.94 or later.
`helm unittest` fails if an Alert of this chart has none.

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
| `sign` | `images.keyService` | the token | signs it |
| `check` | `images.openssl` | nothing | checks the signature against the **pinned** public key |
| `put` | `images.keyService` | the token | writes the head, in one check-and-set against the version `keyinfo` read |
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
3. Newer seals exist, and the whole chain verifies (`sign_refused` otherwise): build the message of the **newest** seal only, naming the previous head's number
   and digest, sign it, check it, write the head.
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
    signed_at_ns=<Unix nanoseconds>
    prev_head_seq=<number of the head before this one; 0 for the anchor>
    prev_head_sha256=<64 hex: sha256 of the previous head's message; zeros for the anchor>

`kind=anchor` is the first head ever (written when no record has ever existed and no copy exists). The signed heads form their own chain through
`prev_head_*`. The table `krateo_audit_checkpoint` holds a **copy** of every head written: its message and the signature as the key service returned it
(`vault:v<N>:<base64 of a DER ECDSA signature>`), so an auditor needs nothing else. It is for offline verification and the later export to a locked store; no
decision of the signer reads it except to refuse once (copies but no record: `head_missing`), and the verifier ignores every row that does not verify,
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
`head_regression`); a copy that verifies must agree with the chain (`checkpoint_mismatch`); a copy that verifies above the head, or between the head and the
head it names as its predecessor, means the record was rolled back (`head_regression`); no record while copies verify, or a record with no data, is
`head_missing`. Seals above the head whose `window_end` is older than `seal.lagSeconds` plus `checkpoint.graceSeconds` make the head `stale_head` (High: the
signer is not keeping up; not tamper), and a chain that was never anchored past that time is `anchor_overdue` (High). An unreadable key service is
`signer_unavailable` and a green Job. The database being unreachable is `store_unreachable`, at the first query or in the middle of a run.

### Statuses and events

`krateo.audit.status` on the verifier's line, and the same field on the sealer's event lines. One table; the Alerts are `chain-not-ok` (Critical, the chain's own),
`checkpoint-invalid` (Critical, the head and copy statuses of BOTH Jobs), `checkpoint-key-unpinned` (High), `head-stale` (High), `signer-unavailable` (High, the
verifier's own read of the key service failed), `store-unreachable` (High, the database), `verifier-silent` (High, no verifier line).

| status / event | emitted by | exit code | Alert | means |
|---|---|---|---|---|
| `ok` | verify | 0 | none | everything verified |
| `checkpoints=off` (a field, not a status) | verify | 0 | none | checkpoints are not configured: the chain is unsigned |
| `store_unreachable` | seal, verify (any step; the first query, or the database going away in the middle) | 1 | `store-unreachable` | the audit database could not be asked a question. **An outage: never tampering, and never the key service**; the line is written without the database |
| `tampered`, `unprotected`, `unsealed`, `stale` | verify | 1 | `chain-not-ok` | the chain is damaged, mirroring is off, rows lie outside every seal, or sealing stopped |
| `checkpoint_mismatch` | verify | 1 | `checkpoint-invalid` | a copy of a head that verifies, over a seal that is not what the chain says: the chain was rewritten |
| `checkpoint_invalid` | verify | 1 | `checkpoint-invalid` | the key service's head does not verify against a pinned key, or the signatures could not be checked at all |
| `checkpoint_key_changed` | verify | 1 | `checkpoint-invalid` | a pinned public key is not the key service's copy of that version |
| `head_regression` | verify, seal (event) | 1 | `checkpoint-invalid` | the head's seal is gone from the chain (a shorter chain), or the record was rolled back |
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
| `not_configured`, `unreachable`, `sealed`, `auth_failed`, `policy_denied`, `key_missing`, `key_wrong_type`, `key_exportable`, `request_refused`, `wrong_version`, `unexpected` | seal (a warning line) | 0 | none | the seal pod could not use the key service: the seal committed, the verifier reads the key service itself and says what it sees |
| `checkpoint_schema` | seal (event) | 1 (seal) | none | the copy table could not be created (a missing grant): the seal committed, nothing is signed this run; fix the grant |
| `chain_reset`, `mirroring_restored` | seal (event) | 1 (seal) | none | the seal chain was missing and restarted, or mirroring was off and has been restored (see below): the Job fails |

Precedence in the verifier: `store_unreachable` (stops there), `tampered`, `checkpoint_mismatch`, `checkpoint_invalid`, `checkpoint_key_changed`,
`head_regression`, `head_missing`, `head_detached`, `unprotected`, `unsealed`, `checkpoint_key_unpinned`, `stale_head`, `anchor_overdue`, `stale`,
`signer_unavailable`, `anchor_pending`, `ok`. Which tamper status wins reads only facts that verify; a row the database writer adds that does not verify is
ignored and counted. `verifier-silent` means no verifier line at all in the hour.

The line also carries the status surface a page or a report can read without parsing job logs: `last_seal_at`, `checkpoints` (`on`, `off`),
`checkpoint.signed` (`yes`, `no`, `disabled`), `checkpoint.head_seq`, `checkpoint.head_key_id`, `checkpoint.behind`, `checkpoint.pending`,
`checkpoint.copies`, `checkpoint.copies_ignored`, `checkpoint.mismatched`, `signer.reason`, and the declared labels `location.database`,
`location.key_service` (`status.labels`, shown as given and never verified). The newest line, as columns:

    SELECT
      JSONExtractString(Body, 'attributes', 'krateo.audit.status')                AS status,
      JSONExtractString(Body, 'attributes', 'krateo.audit.last_seal_at')          AS last_seal_at,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.signed')     AS signed,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.head_key_id') AS key_id,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.behind')     AS seals_behind,
      Timestamp                                                                   AS reported_at
    FROM otel_logs
    WHERE JSONExtractString(Body, 'attributes', 'service.name') = 'krateo-audit-verifier'
    ORDER BY Timestamp DESC LIMIT 1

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

### Recovery of a lost head

A head that was deleted for good, destroyed or rolled back by the key service's operator is `head_missing` or `head_regression`: nothing is signed until you
restore it. The database holds copies of every head written; the newest one that verifies is the record to put back. **Before restoring, compare the
copy's `seal_hash` with the database's seal at that number** (`SELECT seal_hash FROM krateo_audit_seal WHERE seal_seq = <seq>`); and compare the copy with the
`krateo.audit.checkpoint` log line of that head in the telemetry pipeline, which a database writer did not write. If they agree, the database is the chain
that was signed:

    bao kv put -mount=<head.mountPath> -cas=<current version, 0 if none> <head.path> seq=<seq> seal_hash=<its seal_hash> \
      key_id=<its key id> at=<its signed_at_ns> message_b64=<base64 of its message column> signature=<its signature column>

If they differ, the database is not what was signed: do not restore the head; treat it as tampering and find the chain you trust first. A soft-deleted
version is restored with `bao kv undelete`. A restore is a new version in the key service's own history.

### What this guarantees, and what it does not

- **What the head proves.** Everything up to the head's number is as it was when the head was signed: a seal at or below it cannot be changed, removed or
  replaced without the verifier saying so, because the head names that seal's hash and is signed by a key that is not in the database or the cluster.
- **A database writer** (the audit tables and the copy table; nothing in the key service or the cluster) can rewrite seals and rows **above** the head until
  the next run signs: they are signed as they stand, because nothing before the signature can tell a rewrite from the truth. They can delete or rewrite rows
  before they are sealed. They cannot make the signer sign anything at or below the head, cannot get an anchor while a record or a copy exists, cannot make a
  tamper read as `ok`, `anchor_pending`, `signer_unavailable` or `store_unreachable`, and a row they add to the copy table that does not verify changes no
  status (it is counted as ignored). Rows that do verify must agree with the chain, so a genuine copy that no longer matches is itself the alarm. They can
  delete every copy; the key service's record is enough, and the next run puts one back. With the shipped sealer credential they can only insert.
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

## When the seal chain is dropped

If the seal table is dropped or truncated while the WORM table still holds rows,
the next seal run does **not** restart from the canonical genesis. It starts a
new chain from a marked *reset* genesis, emits `chain_reset` (ERROR) and fails
the Job. Because the new chain never links to the canonical genesis, the
verifier reports `tampered` (`1:linkage`) on every run from then on: the lost
history can never verify green again.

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
  as the head going backwards in the integrity-line history. Alert on that in
  HyperDX, together with ClickHouse's own query log of who ran the `DROP`.
- Physical prevention needs an external WORM anchor (object-lock storage), which
  this chart does not write to (the signed head, above, makes a rewrite detectable).

## Values

See `values.yaml` and `values.schema.json` (every object is closed). Key knobs: `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`/`checkpointTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`, and for checkpoints `checkpoint.{enabled,graceSeconds}`,
`checkpoint.signer.transit.{address,mountPath,keyName,namespace,auth.*,tls.*}`, `checkpoint.publicKeys`, `images.*`, `workVolume`,
`status.labels`.

A default install has `checkpoint.enabled: false`: it seals and verifies the chain as it always did and the line says `checkpoints=off`.
Turning it on needs `checkpoint.signer.transit.{address,keyName,auth.sealRole,auth.verifyRole,auth.audience}`; the render fails and names the one that is missing.

## Scope

Tamper-**evidence** (detects edits/deletes after the fact), not tamper-resistance.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials this chart does not hold yet.
