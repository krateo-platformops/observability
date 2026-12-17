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

From 0.1.4 the chart ships two, both on the verifier's line (0.2.0 adds four for checkpoints, below). Disable them with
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

Nothing is ever signed locally. With no key service configured, or one that is unreachable or refuses the job, the seal still
happens, the checkpoint is **owed**, the seal Job stays green and logs the reason once, and after `checkpoint.graceSeconds` the verifier
reports it (`signer_not_configured`, `signer_unavailable`) and its own, lower, Alert fires; the owed checkpoints are signed when the
service is back, marked `kind=late`. The tamper-class reasons (below) are different: they fail the Job.

### The seal pod: five steps, each holding only what it needs

| step | image | holds | does |
|---|---|---|---|
| `keyinfo` | `images.keyService` | the pod's service-account token | logs in, checks the key and the token's capabilities (the preflight), reads the key's latest version and public key, and the signed head |
| `seal` | ClickHouse client | sealer credentials | the seal as before, then decides from the signed head what may be signed, and builds the messages |
| `sign` | `images.keyService` | the token | signs each message with the key version `keyinfo` read, and advances the signed head by check-and-set after each |
| `check` | `images.openssl` | nothing | checks each signature against the **pinned** public key before anything is stored |
| `store` | ClickHouse client | sealer credentials | stores the checkpoints, records the signer's state, fails the Job only for a tamper-class reason |

The steps hand each other files through an in-memory volume (`workVolume`). A step that talks to the key service never fails the
pod itself (it records why in `work/<step>.status`), so a key service problem can never block a seal: `store` decides the exit
code. The ClickHouse steps never see a token, the token steps never see a database credential. Any image with the same
commands on its PATH can be substituted in `images.*`.

The verify pod is `dump` (ClickHouse, verifier credentials) → `crosscheck` (only with `auth.verifyRole`) → `sig` (OpenSSL, no
credential) → `verify`. **The verifier does not need the key service to detect tampering**: it verifies with the public keys
pinned in `checkpoint.publicKeys`. `crosscheck` only compares those pins with the service's copy.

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
and have the signer sign the rewrite as "not yet signed". So the key service keeps a **signed head**, a small versioned record
(its key-value engine, version 2, at `checkpoint.signer.transit.head`): the last seal signed, its seal hash, a digest of its checkpoint's
message, the seal number of the first checkpoint, and that checkpoint (message and signature). The rules, in the seal pod:

- Seals at or below the head are **never signed again**. Seal `head` must still have the head's seal hash (otherwise `head_detached`: the chain
  is no longer the one that was signed) and every seal from the first checkpoint to the head must still have its checkpoint (otherwise
  `checkpoint_removed`); the head's own checkpoint is restored from the head record if its row is gone. Either way nothing is signed.
- Seals above the head are signed in order; the head is advanced after each signature with a check-and-set write, so two pods that read the same
  head cannot both advance it: the loser throws its signature away (`head_race`).
- An anchor is written only when the key service has **no head at all** (the first run on that path), the database has no checkpoint, and the
  whole chain verifies. A head that is gone while checkpoints exist is `head_missing`: nothing is signed, nothing is anchored.
- A back-fill (`late`) needs the whole chain to verify first, and each seal is attached to the previous one by the hash chain and to the head.

The verifier, when it has a verify role, also reads the head and says `head_regression` if the database holds less than the head says was
signed (a shorter chain, a different seal, a missing checkpoint); without the role the line says `head_checked=no`.

**Recovery is a deliberate act.** If the head is lost or has to move back (the key service was restored from an old backup, or a crash left
the database without checkpoints the head had already passed), an operator writes it by hand, after checking the chain and the checkpoints
against a copy they trust, and the write is a new version in the key service's own history:

    bao kv put -mount=<head.mountPath> -cas=<current version, 0 if none> <head.path> seq=<last seal whose checkpoint you trust> \
      seal_hash=<its seal_hash> cp_digest=<sha256 of its checkpoint message: SELECT lower(hex(SHA256(message))) FROM krateo_audit_checkpoint WHERE seal_seq = <seq>> \
      anchor_seq=<seal number of the first checkpoint> key_id=<its key id> at=0

Seals above that seq are then signed again, marked `late`.

### Statuses

`krateo.audit.status` on the verifier's line. The first group is tamper-class: it fails the Job, fires the Critical Alerts, and means the
chain or what protects it is not what was signed. The second is configuration or availability: the verify Job stays green (the chain and every
checkpoint that exists verify; what is missing is the key service), the line says what is owed and why, and its own Alert fires.

| status | means |
|---|---|
| `checkpoint_mismatch` | a valid signature over a seal that is no longer the one that was signed: the chain was rewritten, consistently |
| `checkpoint_invalid` | a signature that does not verify, a key past its `validUntil`, a message that is not the signed one, a key id or kind not in the form the sealer writes, or checkpoints that could not be checked |
| `checkpoint_key_changed` | a pinned public key is not the key service's copy of that version (needs `auth.verifyRole`), or a signature the pinned key does not verify at seal time |
| `head_regression` | the key service's signed head is ahead of, or different from, what the database holds (needs `auth.verifyRole`) |
| `checkpoint_gap` | a seal with no checkpoint below one that has one; a checkpoint for a seal the chain no longer has; two anchors; a checkpoint that does not carry the digest of the one before it |
| `head_missing` | checkpoints exist and the key service holds no signed head: nothing is signed or anchored until an operator restores it |
| `head_detached` | the seal the head says was signed last is not in the chain any more, or has another hash: nothing is signed |
| `checkpoint_removed` | checkpoints below the signed head are gone from the database: nothing is signed |
| `checkpoint_missing` | seals past `graceSeconds` have no checkpoint, and no signer failure is recorded (the checkpoint step is not running), or the chain was not endorsed |
| `checkpoint_key_unpinned` | a checkpoint names a key version not in `checkpoint.publicKeys` (usually a rotation): pin it. Fails the Job: it cannot be verified yet |
| `signer_not_configured` | seals past `graceSeconds` have no checkpoint and no key service is configured: **set `checkpoint.signer.transit` (address, key, roles, audience)**. Green Job |
| `signer_unavailable` | the same, and the key service said no: `krateo.audit.signer.reason` is `unreachable`, `sealed`, `auth_failed`, `policy_denied`, `key_missing`, `key_wrong_type`, `key_exportable`, `wrong_version` or `request_refused`. Green Job |

Precedence: `tampered`, `checkpoint_mismatch`, `checkpoint_invalid`, `checkpoint_key_changed`, `head_regression`, `checkpoint_gap`, `head_missing`,
`head_detached`, `checkpoint_removed`, `unprotected`, `unsealed`, `checkpoint_key_unpinned`, `signer_not_configured`, `signer_unavailable`,
`checkpoint_missing`, `stale`, `ok`. A seal younger than the grace without a checkpoint is `pending` (`krateo.audit.checkpoint.pending`) and fails
nothing. The seal Job itself fails only for the tamper-class reasons (`head_missing`, `head_detached`, `checkpoint_removed`, `anchor_refused`,
`backfill_refused`, `signature_invalid`, `head_race`); a key service that is not configured or not reachable leaves it green, because the seal
committed, and logs the reason once when it changes. A default install is therefore quiet in the seal Jobs and the verify Jobs, and says what to
configure in one place: the `signer-unavailable` Alert and the status line.

The line also carries the status surface a page or a report can read without parsing job logs: `last_seal_at`,
`checkpoint.signed` (`yes`, `no`, `disabled`), `checkpoint.key_ids`, `checkpoint.head_key_id`, `checkpoint.last_at`,
`checkpoint.owed`, `checkpoint.owed_oldest_age_seconds`, `checkpoint.pending`, `checkpoint.invalid`, `checkpoint.mismatched`,
`checkpoint.unpinned`, `checkpoint.late_seals`, `checkpoint.head_checked`, `checkpoint.head_seq`, `signer.reason`, and the declared labels
`location.database`, `location.key_service` (`status.labels`, shown as given and never verified). The newest line, as columns:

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

### Alerts for checkpoints

`checkpoint-invalid` (Critical, tamper wording: `checkpoint_invalid`, `checkpoint_mismatch`, `checkpoint_gap`, `checkpoint_key_changed`,
`checkpoint_missing`, `head_regression`, `head_missing`, `head_detached`, `checkpoint_removed`), `checkpoint-key-unpinned` (High),
`signer-unavailable` (High, and not a sign of tampering: `signer_not_configured`, `signer_unavailable`; the text says what to configure) and
`checkpoint-late` (Medium: a checkpoint was signed late, after an outage). `chain-not-ok` (Critical) is the chain's own: `tampered`,
`unprotected`, `unsealed`, `stale`; a missing key service never fires it. They exist only with `checkpoint.enabled`.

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

4. Optionally the verifier's policy, which only lets it compare its pinned keys and the signed head with the service's:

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

The first run on a key service path that holds **no signed head**, finding seals but no checkpoint row, recomputes the **whole** chain (the
verifier's own check, and every row against its `row_hash`) and, only if it is clean, writes **one** signed `kind=anchor` checkpoint over the
head and creates the signed head. A checkpoint vouches for every seal below it through the hash chain, so the older seals need none of their
own. If the chain does not verify, no anchor is written (`anchor_refused`, the Job fails, every run until it is dealt with): the history is never
endorsed. A fresh install anchors its first seal the same way. An anchor is never decided from the database again: an existing head with an empty
checkpoint table is `checkpoint_removed` or `head_detached`, not a reason to anchor.

### What this guarantees, and what it does not

- **A database writer** (the three audit tables, the checkpoint table, the signer-state table; nothing in the key service or the cluster) can
  no longer get a rewrite signed by deleting checkpoints: the signer signs only seals above the head the key service holds, refuses to sign if
  the chain no longer holds the seal that was last signed or if checkpoints below the head are missing, and never anchors again. A consistent
  rewrite of anything at or below the head is `checkpoint_mismatch` (the verifier, with no key service) or `head_detached`. What such a writer
  can still do: rewrite seals **above** the head, that were never signed (the chain cannot know they were different); delete or rewrite rows before
  they are sealed; stop the signer from signing by emptying what it needs (the seal Job then fails with the reason); and erase the signer-state
  row and the log lines (the missing checkpoints still show as `checkpoint_missing` past the grace).
- **Whoever controls the key service** can sign anything, rewrite or delete the signed head, and trim old key versions. **Whoever can edit
  the pinned-keys ConfigMap**, or the CronJobs and their scripts, can make the verifier trust a key of their own. Neither is a database writer.
- **The head itself.** The head is one record in one key service. If it is lost or rolled back (a restore from an old backup), the chart refuses
  to sign until an operator restores it by hand (above); it cannot tell a rollback from a lawful restore. A second copy of every checkpoint outside
  the database and the key service, in a locked object store, is what covers the loss or rollback of the head itself; this chart does not hold it
  yet, and until it does the head and the log lines are the only copies.
- A checkpoint attests the chain as of the moment it was signed: a rewrite made before the anchor, or above the head during an outage and before the
  back-fill, is signed as it stands (the late checkpoint says it is late, and `sealed_at`, which the seal hash does not cover, is **not** used
  to decide anything about signing; it still feeds `pending` and `stale`).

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
Secret), `sourceTable`/`wormTable`/`sealTable`/`checkpointTable`/`signerStateTable`, `seal.{schedule,lagSeconds}`,
`verify.{schedule,staleAfterSeconds}`, and for checkpoints `checkpoint.{enabled,graceSeconds,batchSeals}`,
`checkpoint.signer.transit.{address,mountPath,keyName,namespace,auth.*,tls.*}`, `checkpoint.publicKeys`, `images.*`, `workVolume`,
`status.labels`.

A default install has `checkpoint.enabled: true` and no key service address: it seals as before, and the Jobs fail with
`signer_not_configured` until the platform (or you) sets the address, key name, roles and audience. `checkpoint.enabled: false` turns
signing off; the status line then says `checkpoint.signed=disabled`.

## Scope

Tamper-**evidence** (detects edits/deletes after the fact), not tamper-resistance.
An object-lock/retention-lock cold tier would add physical prevention, but needs a
WORM-capable bucket and credentials this chart does not hold yet.
