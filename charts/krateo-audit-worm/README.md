# krateo-audit-worm

Tamper-evidence (WORM) for the Krateo audit trail.

The OTel collector already writes the canonical audit records (`event.name="audit"`)
to the ClickHouse `krateo_audit` table with 365-day retention. That table is a
plain MergeTree, so its rows can be edited or deleted with no trace. This chart
adds the missing property: a **hash-chained seal** that makes any retroactive
edit or delete **detectable**, and, from 0.2.0, a **signed checkpoint** for every seal, made by a key that
is not in the database and not in the cluster, so that someone who can rewrite the tables and rebuild the
whole chain to match still cannot produce a valid signature.

It adds **no new ingest path**. It reads `krateo_audit`, mirrors each row into an
append-only WORM table stamped with its **ingestion time**, and periodically seals
windows into a hash chain that a verifier recomputes.

## What it deploys

| object | purpose |
|---|---|
| `…-scripts` ConfigMap | the schema + seal + verify logic, and the checkpoint steps |
| `…-checkpoint-keys` ConfigMap | the trusted public keys of the checkpoints, from `checkpoint.publicKeys` |
| `…-seal`, `…-verify` ServiceAccounts | no RBAC; their projected token is how the pods log in to the key service |
| `…-seal` CronJob | every `seal.schedule`: applies the schema idempotently (WORM table, ingestion-stamping materialized view, seal table), then seals the window `(prev, now()-lagSeconds]` and chains `seal_hash = SHA256(segment_hash ‖ prev_seal_hash)`; then signs the seal (5 steps, see Signed checkpoints) |
| `…-verify` CronJob | every `verify.schedule`, recomputes the chain, checks every signature against the pinned public keys and emits one OTel-shaped JSON line (`status`, below); **exits non-zero** unless `ok` |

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

From 0.1.4 the chart ships two, both on the verifier's line; 0.2.0 adds `store-unreachable` (High: the seal or verify Job could not reach ClickHouse) and, with checkpoints on, four for checkpoints (below). Disable them with
`alerts.enabled=false` if the Alert CRD isn't installed.

| Alert | Severity | Fires when | Means |
|---|---|---|---|
| `krateo-audit-worm-chain-not-ok` | Critical | A run reports `tampered`, `unprotected`, `unsealed` or `stale` | The chain is damaged or sealing stopped |
| `krateo-audit-worm-verifier-silent` | High | An hour has no verifier line at all (from 0.2.0; before, no `ok` line) | **Unverified, not tampered.** The verifier stopped or timed out |

From 0.1.14 each carries `spec.severity`, which incidents copy; it needs alert-provider-crd 0.2.94 or later.
`helm unittest` fails if an Alert of this chart has none.

Before 0.1.4 this README told you to create them by hand, and nobody had. On a production cluster the verifier
timed out from 2026-11-01 for 5 days with no signal.

## Signed checkpoints (0.2.0)

The chain lives in the same database as the data, so whoever can rewrite the tables can rewrite the chain to match.
A **checkpoint** is a signature over one seal (its number, window, row count, the three hashes, both times), made by an
ECDSA P-256 key held in a key service (a Transit-compatible signing API, named by `checkpoint.signer.transit.address`): the
private key never enters the database or the cluster. The rewritten chain still verifies hash for hash, and every checkpoint
then no longer matches its seal: `checkpoint_mismatch`.

**Off by default.** With `checkpoint.enabled: false` (the default) the chart seals and verifies the chain as it always did: no key service
is referenced, no checkpoint Alert exists, every Job is green, the line says `checkpoints=off`, and the chain is **unsigned**. Turning it on
needs the key service's address, the key, the seal role and the verify role; a render without one of them fails and names it (a render guard,
not a schema `required`, so a sparse custom resource still validates). Nothing is ever signed locally.

### The seal pod: a loop of one seal at a time, each step holding only what it needs

| step | image | holds | does |
|---|---|---|---|
| `keyinfo` | `images.keyService` | the pod's service-account token | logs in, checks the key and the token's capabilities (the preflight), reads the key's latest version and public key, and the signed head |
| `seal` | ClickHouse client | sealer credentials | the seal as before, then decides from the signed head what may be signed, and builds the plan and its messages |
| `sign-N` | `images.keyService` | the token | for the N-th seal of the plan: writes the intent into the signed head (check-and-set), then signs |
| `check-N` | `images.openssl` | nothing | checks the signature against the **pinned** public key |
| `store-N` | ClickHouse client | sealer credentials | stores the checkpoint (once) |
| `commit-N` | `images.keyService` | the token | commits the signed head (check-and-set), only after the checkpoint is stored |
| `finish` | ClickHouse client | sealer credentials | the pod's exit: a tamper-class reason fails the Job |

`sign`, `check`, `store` and `commit` repeat once per seal of the plan, `checkpoint.batchSeals` times (default 5, the rest next run), so a
crash or the Job's deadline can never leave an earlier seal of the run unstored. The steps hand each other files through an in-memory volume
(`workVolume`). A step that talks to the key service never fails the pod itself (it records why in `work/<step>.status` and a failed round
stops the later ones). The ClickHouse steps never see a token, the token steps never see a database credential. Any image with the same
commands on its PATH can be substituted in `images.*`.

The verify pod is `dump` (ClickHouse, verifier credentials) → `crosscheck` (key service CLI, the verify role) → `sig` (OpenSSL, no
credential) → `verify`. The verifier **always reads the key service itself**: the signed head, and the public keys to compare with the pins.
It detects a rewritten checkpoint with the pinned keys alone; what is owed, and whether the database still holds what was last signed, it knows
only from the key service. No status and no exit code is chosen from a row the database writer can write.

### What is signed

`krateo-audit-checkpoint/v1`, UTF-8, `\n` line endings, these lines in this order, a final `\n`:

    krateo-audit-checkpoint/v1
    alg=ecdsa-p256-sha256
    kind=<live|late|anchor>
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
    prev_checkpoint_sha256=<64 hex: sha256 of the previous checkpoint's message; zeros for the first>

`kind` is decided by the signed head (below), never by a time stored in the database: `live` is only the seal the very run that
sealed it signs, as the next one after the head; every other seal above the head is `late`; `anchor` is the one first checkpoint, written
only when the key service holds no head at all. `prev_checkpoint_sha256` chains the messages: a checkpoint removed or replaced in the
middle breaks the chain, offline, with nothing but the stored messages (the digest is over the message, which is what is signed, not the
signature, which is not deterministic). The table `krateo_audit_checkpoint` holds, per checkpoint, this
exact message and the signature as the key service returned it (`vault:v<N>:<base64 of a DER ECDSA signature>`). Each stored checkpoint
is also a log line (`event.name=krateo.audit.checkpoint`), and each seal a line at seal time (`krateo.audit.seal`), in the
telemetry pipeline: a second copy, in a second trust domain when the collector also exports logs elsewhere.

### Verify one offline

With the public key (from your pinned copy, or `bao read transit/keys/<key>`) and one row of `krateo_audit_checkpoint`:

    sig=<the signature column>; printf '%s' "${sig#vault:v*:}" | base64 -d > sig.der     # message.txt: the message column, byte for byte
    openssl dgst -sha256 -verify pub.pem -signature sig.der message.txt                   # Verified OK

then recompute `seal_hash = sha256(segment_hash ‖ prev_seal_hash)` (the two 64-character strings, joined) from the message and
check each `prev_seal_hash` against the previous message down to `sha256("krateo-audit-genesis")`. A signature made by v1 does not
verify with v2's public key, and a flipped byte of the message does not verify at all.

### The signed head: what the signer remembers outside the database

Which seals are signed cannot be decided from the database: whoever can write it can delete checkpoint rows, rewrite the chain to match,
and have the signer sign the rewrite as "not yet signed". So the key service keeps a **signed head**, one versioned record (its key-value
engine, version 2, at `checkpoint.signer.transit.head`): the **committed** head (the last seal signed, its seal hash, a digest of its checkpoint's
message, the seal number of the first checkpoint, and that checkpoint, message and signature) and at most one **intent** (the next seal and its seal
hash). Per seal, write-ahead: (1) check-and-set the intent; (2) sign; (3) check the signature against the pinned key; (4) store the checkpoint;
(5) check-and-set the commit, which becomes the committed head and clears the intent. The rules:

- Seals at or below the committed head are **never signed again**. Seal `head` must still have the head's seal hash (otherwise `head_detached`: the
  chain is no longer the one that was signed) and every seal from the first checkpoint to the head must still have its checkpoint (otherwise
  `checkpoint_removed`); the head's own checkpoint is restored from the record if its row is gone. Either way nothing is signed.
- **A pending intent is resumed by the next run, with no operator step.** If the chain's seal at that number no longer has the intent's hash:
  `head_detached`, nothing signed. If a checkpoint for it is stored, it is checked and committed **without signing again**; otherwise the same seal is
  signed again (the content is bound by the intent). A signature that fails the pinned-key check stores nothing and leaves the intent pending, so a wrong
  pin that is fixed later lets the next run finish by itself, however many runs failed.
- Two pods that read the same record cannot both advance it: the loser throws its work away (`head_race`, a warning, not a tamper).
- An anchor is written only when the key service holds **no record at all** (the first run on that path), the database has no checkpoint, and the
  whole chain verifies. Checkpoints with no record are `head_missing`: nothing is signed or anchored. `live` is only the seal the very run sealed, as
  the next one after the head; every other seal above it is `late`, and then the whole chain must verify first (`backfill_refused`). Nothing here reads
  `sealed_at` (the seal hash does not cover it).
- Each message carries the digest of the previous one, so a checkpoint removed or replaced in the middle breaks the chain, offline.
- **Owed versus pending** is decided from the key service and from data inside the hash chain: a seal above the committed head is pending until its
  `window_end` plus `seal.lagSeconds` plus `checkpoint.graceSeconds`, then `checkpoint_missing`. Everything at or below the head must have its checkpoint.

**Recovery is a deliberate act**, only for a lost or rolled-back head record (the key service restored from an old backup). **Before restoring, compare
the head's recorded seal hash (`bao kv get -mount=<mount> <path>`) with the database's seal at that number** (`SELECT seal_hash FROM krateo_audit_seal WHERE
seal_seq = <seq>`) and its checkpoint digest with `SELECT lower(hex(SHA256(message))) FROM krateo_audit_checkpoint WHERE seal_seq = <seq>`. If the recorded
hash and the database's agree, the database is the chain that was signed, and writing the record back at that seq is safe. If they differ, the database is not
what was signed: do not restore the head; treat it as tampering and find the chain you trust first. Then:

    bao kv put -mount=<head.mountPath> -cas=<current version, 0 if none> <head.path> seq=<seal whose checkpoint you trust> \
      seal_hash=<its seal_hash> cp_digest=<sha256 of its checkpoint message> anchor_seq=<seal number of the first checkpoint> key_id=<its key id> at=0

Seals above that seq are then signed again, marked `late`. The write is a new version in the key service's own history.

### Statuses and events

`krateo.audit.status` on the verifier's line, and the same field on the sealer's event lines. One table; the Alerts are `chain-not-ok` (Critical, the chain's own),
`checkpoint-invalid` (Critical, tamper wording, the checkpoint and head statuses of BOTH jobs), `checkpoint-key-unpinned` (High), `signer-unavailable` (High, the
verifier's own read of the key service failed), `store-unreachable` (High, the database), `checkpoint-late` (Medium), `verifier-silent` (High, no verifier line).

| status / event | emitted by | exit code | Alert family | means |
|---|---|---|---|---|
| `ok` | verify | 0 | none | everything verified |
| `checkpoints=off` (a field, not a status) | verify | 0 | none | checkpoints are not configured: the chain is unsigned |
| `store_unreachable` | seal, verify (the first thing either does) | 1 | `store-unreachable` | the audit database could not be asked a question at all (ClickHouse down, scaled to zero, refusing the user). Nothing was sealed or verified. **An outage: never tampering, and never the key service**; the line is written without the database |
| `tampered`, `unprotected`, `unsealed`, `stale` | verify | 1 | `chain-not-ok` | the chain is damaged, mirroring is off, rows lie outside every seal, or sealing stopped |
| `checkpoint_mismatch` | verify | 1 | `checkpoint-invalid` | a valid signature over a seal that is no longer the one signed: the chain was rewritten, consistently |
| `checkpoint_invalid` | verify | 1 | `checkpoint-invalid` | a signature that does not verify, a key past `validUntil`, a message that is not the signed one, a key id or kind not in the form the sealer writes, or checkpoints that could not be checked |
| `checkpoint_key_changed` | verify | 1 | `checkpoint-invalid` | a pinned public key is not the key service's copy of that version |
| `head_regression` | verify | 1 | `checkpoint-invalid` | the signed head is ahead of, or different from, what the database holds |
| `checkpoint_gap` | verify | 1 | `checkpoint-invalid` | a seal with no checkpoint below one that has one; a checkpoint for a seal the chain lost; two anchors; a broken chain of previous digests |
| `head_missing`, `head_detached`, `checkpoint_removed` | verify, seal (event) | 1 | `checkpoint-invalid` | see the signed head above; the seal Job fails too |
| `anchor_refused`, `backfill_refused`, `signature_invalid` | seal (event) | 1 (seal) | `checkpoint-invalid` | the chain does not verify so nothing is endorsed; or a signature does not verify against the pinned key (the intent stays pending) |
| `checkpoint_missing` | verify | 1 | `checkpoint-invalid` | a seal above the committed head is past its window, the lag and the grace and has no checkpoint |
| `checkpoint_key_unpinned` | verify | 1 | `checkpoint-key-unpinned` | a checkpoint names a key version not in `checkpoint.publicKeys` (usually a rotation): pin it |
| `signer_unavailable` | verify | 0 | `signer-unavailable` | the verifier's OWN read of the key service failed (`krateo.audit.signer.reason`: `unreachable`, `sealed`, `auth_failed`, `policy_denied`, `key_missing`, `request_refused`); it can say nothing about what is owed. Not tampering |
| `anchor_pending` | verify | 0 | none | checkpoints are on, the key service holds no record yet and no checkpoint exists: the first seal run writes the anchor |
| `checkpoint_schema` | seal (warning line) | 1 (seal) | none | the checkpoint table could not be created (a missing grant): the seal committed, nothing is signed this run; fix the grant |
| `head_race` | seal (event, a warning) | 0 | none | another pod advanced the head first; nothing was lost |
| `not_configured`, `unreachable`, `auth_failed`, `policy_denied`, `key_missing`, `key_wrong_type`, `key_exportable`, `wrong_version` | seal (a warning line) | 0 | none | the seal pod could not use the key service: the seal committed, the checkpoint is owed, the verifier reads the key service itself and says what it sees |

Precedence in the verifier: `store_unreachable` (stops there), `tampered`, `checkpoint_mismatch`, `checkpoint_invalid`, `checkpoint_key_changed`, `head_regression`,
`checkpoint_gap`, `head_missing`, `head_detached`, `checkpoint_removed`, `unprotected`, `unsealed`, `checkpoint_key_unpinned`, `checkpoint_missing`, `stale`,
`signer_unavailable`, `anchor_pending`, `ok`. The seal Job fails only for the tamper-class reasons and `store_unreachable`; a key service that cannot be used leaves
it green. `verifier-silent` means no verifier line at all in the hour, so an hour of `store_unreachable` lines is the database's Alert, not a silent verifier.

The line also carries the status surface a page or a report can read without parsing job logs: `last_seal_at`, `checkpoints` (`on`, `off`),
`checkpoint.signed` (`yes`, `no`, `disabled`), `checkpoint.key_ids`, `checkpoint.head_key_id`, `checkpoint.last_at`, `checkpoint.owed`,
`checkpoint.owed_oldest_age_seconds`, `checkpoint.pending`, `checkpoint.invalid`, `checkpoint.mismatched`, `checkpoint.unpinned`, `checkpoint.late_seals`,
`checkpoint.head_seq`, `signer.reason`, and the declared labels `location.database`, `location.key_service` (`status.labels`, shown as given and never
verified). The newest line, as columns:

    SELECT
      JSONExtractString(Body, 'attributes', 'krateo.audit.status')                AS status,
      JSONExtractString(Body, 'attributes', 'krateo.audit.last_seal_at')          AS last_seal_at,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.signed')     AS signed,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.head_key_id') AS key_id,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.last_at')    AS last_checkpoint_at,
      JSONExtractString(Body, 'attributes', 'krateo.audit.checkpoint.owed')       AS owed,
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

   and the same for `<verifyRole>` with `<release>-verify`. `<audience>` is `checkpoint.signer.transit.auth.audience`: set a dedicated one (an empty audience gives the pod's token the API server's own audience) and bind the roles to it. Set `verifyRole` too: it is what lets the verifier read the signed head and compare its pinned keys with the service's.
6. If the service uses namespaces: create it and set `checkpoint.signer.transit.namespace`.

Then pin the key: `bao read -field=keys -format=json transit/keys/<keyName>` (or `transit/export/public-key/<keyName>`) gives each
version's PEM, and each goes in `checkpoint.publicKeys` as `{keyId: "<keyName>.v<N>", pem: ...}`.

If something above is missing, the seal Job's `keyinfo` step names the first missing one: `not_configured` (no address or key name),
`unreachable`, `sealed`, `auth_failed` (the login was refused: role, bound service account, namespace or audience), `policy_denied`
(naming the path that lacks the capability, the signed head's included), `key_missing`, `key_wrong_type`, `key_exportable`.

### Rotation

Rotate in the key service (`bao write -f transit/keys/<keyName>/rotate`); the next checkpoint names `<keyName>.v<N+1>`, and the verifier
says `checkpoint_key_unpinned` until you add that PEM to `checkpoint.publicKeys` (compare its fingerprint with the key service's first).
**Keep every old public key pinned**: the key service can trim old versions away (it then no longer has their public keys), and your
pinned copy is what still verifies the old checkpoints. A key you stop trusting gets `validUntil`; a checkpoint it signed after that is
invalid. Never trim a key version that has live checkpoints you still want to verify without your pinned copy.

### Upgrading from 0.1.x

Checkpoints are off until you configure them. When you do, the first run on a key service path that holds **no signed head**, finding seals but no
checkpoint row, recomputes the **whole** chain (the verifier's own check, and every row against its `row_hash`) and, only if it is clean, writes **one**
signed `kind=anchor` checkpoint over the head and creates the signed head (the verifier says `anchor_pending`, green, until then). A checkpoint vouches
for every seal below it through the hash chain, so the older seals need none of their own. If the chain does not verify, no anchor is written
(`anchor_refused`, the Job fails, every run until it is dealt with): the history is never endorsed. A fresh install anchors its first seal the same way.
An anchor is never decided from the database again: an existing head with an empty checkpoint table is `checkpoint_removed` or `head_detached`, not a reason
to anchor.

### What this guarantees, and what it does not

- **A database writer** (the three audit tables and the checkpoint table; nothing in the key service or the cluster) cannot get a signature over a seal at or
  below the committed head or over its intent, cannot get an anchor, and cannot make the verifier say `ok` or turn a tamper into a green Job: what is owed and
  whether the database still holds what was signed come from the key service and from data inside the hash chain, never from `sealed_at` or a table they write.
  They can still rewrite seals **above** the committed head and its pending intent (never signed: the chain cannot know they were different), delete or
  rewrite rows before they are sealed, and make the signer refuse by emptying what it needs (the seal Job then fails with the reason; the verifier says
  `head_regression`, `head_detached` or `checkpoint_removed`).
  One status still reads a time they can write: `stale` (the newest `sealed_at`, from 0.1.x). A writer who bumps it hides a stopped sealer from `stale` only;
  `unsealed` (rows past the last `window_end`, which is inside the hash chain, and older than `verify.staleAfterSeconds`) still fires. No checkpoint status reads it.
- **Whoever controls the key service** can sign anything, rewrite or delete the signed head, and trim old key versions. **Whoever can edit the pinned-keys
  ConfigMap**, or the CronJobs and their scripts, can make the verifier trust a key of their own, or read a head that is not there. Neither is a database writer.
- **The head itself.** The head is one record in one place. If it is lost or rolled back, the chart refuses to sign until an operator restores it by hand, after
  comparing it with the database (above); it cannot tell a rollback from a lawful restore. A second copy of every checkpoint outside the database and the key
  service, in a locked object store, is what covers the loss or rollback of the head itself; this chart does not hold it yet.
- A checkpoint attests the chain as of the moment it was signed: a rewrite made before the anchor, or above the head during an outage and before the
  back-fill, is signed as it stands (the late checkpoint says it is late).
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
valid, so the chain alone reports `ok`; with checkpoints on, the newest seal's checkpoint is then above the head and the verifier says
`checkpoint_gap`, unless the checkpoint is deleted too. See Signed checkpoints for what remains.

## Proof

`tests/verify-docker.sh` runs in CI on one ClickHouse container, through each kind of chain
damage and a 5,000-seal chain, on UTC and on a non-UTC server.


`tests/checkpoints-docker.py` runs the pod's real steps, each in its own image with a read-only root as uid 65534, against a real
OpenBao dev server with a Transit engine and a real ClickHouse: a signature made by the key service verifies offline with `openssl`
(and a flipped byte of the message does not); a consistent rewrite of rows and seals, which the chain alone passes, is
`checkpoint_mismatch`; a missing, an invalid, a gapped and an unpinned checkpoint each have their own status; a key service not
configured, unreachable, refusing a token or a role, or holding a key of the wrong type or an exportable one, never blocks a seal and
is named; the owed checkpoints are back-filled as late, and not over a chain that does not verify; the anchor is written once on a
clean chain and refused on a dirty one; and the verifier catches a rewrite with the key service stopped. It also holds the signed head: a suffix's checkpoints
deleted, with and without a consistent rewrite of the suffix, is refused (`checkpoint_removed`, `head_detached`) and nothing is signed;
a truncated checkpoint table is never re-anchored; `sealed_at` set to now does not make a seal `live`; two pods that read the same head
advance it exactly once; a head that is gone while checkpoints exist is `head_missing` until the operator restores it by hand; and the verifier
with a verify role reports `head_regression`. `tests/schema-sparse.py` validates sparse documents against the schema. The login there goes through the
same request as the Kubernetes method, with the JWT method mounted at that path; `tests/e2e-kind.sh` proves the Kubernetes method itself.
`tests/render-isolation.py` holds the credential split of each step.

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
  this chart does not write to (signed checkpoints, above, make a rewrite detectable).

## Values

See `values.yaml` and `values.schema.json` (every object is closed). Key knobs: `clickhouse.*` (connection + the credentials
Secret), `sourceTable`/`wormTable`/`sealTable`/`checkpointTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`, and for checkpoints `checkpoint.{enabled,graceSeconds,batchSeals}`,
`checkpoint.signer.transit.{address,mountPath,keyName,namespace,auth.*,tls.*}`, `checkpoint.publicKeys`, `images.*`, `workVolume`,
`status.labels`.

A default install has `checkpoint.enabled: false`: it seals and verifies the chain as it always did and the line says `checkpoints=off`.
Turning it on needs `checkpoint.signer.transit.{address,keyName,auth.sealRole,auth.verifyRole}`; the render fails and names the one that is missing.

## Scope

Tamper-**evidence** (detects edits/deletes after the fact), not tamper-resistance.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials this chart does not hold yet.
