---
type: Architecture
title: core-provider — log lines the engine pins as a contract
description: The structured log lines the core-provider engine emits that a consumer (an alert, a dashboard) may depend on, with their exact message, keys and values. Today: "definition refused", logged once per refused CompositionDefinition reconcile, carrying the reconcileID controller-runtime logs on its "Reconciler error" line.
resource: oci://ghcr.io/krateo-platformops/charts/core-provider
tags: [internals, logs, observability, alerting, compositiondefinition]
timestamp: 2026-11-29T00:00:00Z
---

# Log lines the engine pins as a contract

The engine's other log lines are diagnostics and may change. The lines on this page are a
**consumer contract**: the message, the key names and the reason values are pinned by tests in
`go/core-provider/internal/controllers/compositiondefinitions/refusallog_test.go`, and changing
one is a breaking change to be announced. The cdc's lines are in
[cdc-events-and-logs.md](./cdc-events-and-logs.md).

## `definition refused`

A CompositionDefinition can be refused with a **failed-verdict** Ready reason: the chart has no
`values.schema.json` (`ValuesSchemaMissing`), its schema defaults contradict it
(`SchemaDefaultContradiction`), a derived name does not fit (`DerivedNameTooLong`), a remote chart
URL is unreachable from the target (`RemoteChartUnreachable`), or the chart cannot be read
(`ChartUnreadable`; a retryable fetch failure past its grace is `Unavailable`), or its remote target cannot be identified while it is being deleted
(`TeardownAwaitingDecision`), or a chart pinned by digest does not match it (`ChartDigestMismatch`,
`ChartVersionMismatch`). The reconcile returns an error marked `reconciler.ReadyAssessed`, so the reason is
kept on Ready, and the error is requeued with backoff. controller-runtime logs `Reconciler error`
for every such reconcile, **by design**. The refusal line lets an alert exclude exactly those.

Emitted **once per `Reconcile` call that returns an error**, and **only** when both hold: the error that
`Reconcile` returns is marked `ReadyAssessed`, and the Ready reason on the definition, as that pass left it,
has verdict `failed` in the registry behind [cd-ready-reasons.json](../cd-ready-reasons.json). A converging
reason (`Creating`), an error not marked `ReadyAssessed` and a pass that returns no error log nothing.

It is written at one place, `refusalHook` in `refusallog.go`, installed on the managed reconciler with
provider-runtime's `reconciler.WithReconcileErrorHook` (v1.24.0). The runtime calls the hook once, where
`Reconcile` returns, after the pass's status write, with the reconcile's context, the object as the pass left
it (the re-read one under credential-use) and the exact error returned; whichever of Observe, Create or Update
returned the error, the hook sees the one `Reconcile` error. The hook is not called when `Reconcile` returns nil
(a success, a conflict requeued without an error since provider-runtime v1.23.0, a deferral, a paused
definition), when the object could not be read, or when the pass panics. When the status write itself
conflicts, `Reconcile` returns an error that still wraps the pass's `ReadyAssessed` error, and the Ready
condition the pass set in memory is what the hook reads, so the line is written although that status write
was rejected (`TestRefusalLineOncePerFailingReconcile`).

| field | value |
|-------|-------|
| level | Info (an expected, explained outcome, not an error) |
| `msg` | `definition refused` |
| `reason` | the Ready reason exactly as in cd-ready-reasons.json, e.g. `ValuesSchemaMissing` |
| `verdict` | `failed` (the `verdict` field of cd-ready-reasons.json) |
| `namespace` | the definition's namespace |
| `name` | the definition's name |
| `reconcileID` | the ID controller-runtime generated for this reconcile: the **same** value as `reconcileID` on the `Reconciler error` line of that reconcile |
| `generation` | the definition's `metadata.generation` (a number) |

The failed-verdict reasons core-provider writes today are `Unavailable`, `ChartUnreadable`, `ScaledToZeroUndeclared`, `ControllerRolloutFailed`, `ControllerNotRunning`, `ServedVersionRefused`, `RemoteChartUnreachable`,
`SchemaDefaultContradiction`, `ValuesSchemaMissing`, `DerivedNameTooLong`,
`ChartDigestMismatch`, `ChartVersionMismatch`, `ChartDigestNotEnforceable` (set without an error, so it has no refusal line) and `TeardownAwaitingDecision`; the table in
[cd-ready-reasons.md](../cd-ready-reasons.md) is authoritative, and a new failed-verdict reason that is
returned as a `ReadyAssessed` error is logged without a change here.

The key names do not repeat any the engine's logger already writes on this line (`controller` is the
logger's own; the line's other keys are the ones above). If the reconcile did not come from
controller-runtime there is no ID: the key is present and empty.

To exclude the matching errors, join the two lines on `reconcileID`:

```text
msg = "Reconciler error"  AND  reconcileID NOT IN (reconcileID of msg = "definition refused")
```

## What the line does not cover

The line is written for a failed-verdict Ready reason that comes with either of two errors: a `ReadyAssessed` one
(core-provider's own refusals), or provider-runtime's observe-only `CreateWithheldByPolicy` error, recognised by
`reconciler.IsCreateWithheldByPolicy(err)` (provider-runtime v1.25.0) **and** only when the definition's Ready
reason is `CreateWithheldByPolicy` too. Requiring both is deliberate: a Ready reason kept from an earlier pass
cannot make a different error log, and the predicate cannot log a pass whose Ready says something else. Every
other provider-runtime error is not marked `ReadyAssessed`, so a failed-verdict reason that **provider-runtime's
reconciler** writes itself, from its own code and not from anything core-provider's client returned, and that
returns an error the predicate does not name, still gets **no** `definition refused` line. The writer is the `writer`
field of [cd-ready-reasons.json](../cd-ready-reasons.json); the failed-verdict reasons whose writer is not
`core-provider` are, as of this page's last review, three: `CreateWithheldByPolicy`, written at two sites (the line numbers are
provider-runtime v1.25.0's, re-derived from that tag's source), and `ManagementPolicyInvalid` and `DeletionPolicyInvalid`, written at one (v1.34.0's, the version core-provider pins since #855).

| reason | provider-runtime site | returns | `Reconciler error` line | `definition refused` line |
|--------|-----------------------|---------|-------------------------|---------------------------|
| `CreateWithheldByPolicy` | `pkg/reconciler/reconciler.go:1379`: the resource is absent under an observe-only `krateo.io/management-policy`; sets `CreateWithheldByPolicy` and `ReconcileError`, and returns the error wrapping `ErrCreateWithheldByPolicy` | an error | **yes** | **yes**, by `IsCreateWithheldByPolicy` and the Ready reason (`TestRefusalLineOnlyForAFailedClassReadyAssessedError`) |
| `CreateWithheldByPolicy` | `pkg/reconciler/reconciler.go:1666`: the resource is absent and the policy withholds create otherwise (not observe-only); sets `CreateWithheldByPolicy` and `ReconcileSuccess` | nil, requeued after the poll interval | no | no |
| `ManagementPolicyInvalid` | `pkg/reconciler/reconciler.go:1148-1151` (`writeStatus`, provider-runtime v1.34.0; since v1.31.0, for a kind that implements `AnnotationsDigestObserver`, which a CompositionDefinition does since core-provider#855): `krateo.io/management-policy` does not parse; sets Ready=False beside the Synced report, on every path that reports it | whatever the pass returns: nil on a `ReconcileSuccess` pass, the pass's own error on a `ReconcileError` pass | only when the pass itself errors | only on a pass whose Observe also returned a `ReadyAssessed` error (the hook then reads the runtime's Ready, this reason, as failed); otherwise no |
| `DeletionPolicyInvalid` | the same site: `krateo.io/deletion-policy` is neither `delete` nor `orphan`; Ready=False on every pass while it is set, over `Deleting` on a deleting object | as above | only when the pass itself errors | as for `ManagementPolicyInvalid` |

So a consumer that excludes `Reconciler error` lines by `reconcileID` as above now excludes the observe-only
`CreateWithheldByPolicy` error too: its refusal line carries that `reconcileID`, with `reason`
`CreateWithheldByPolicy` and `verdict` `failed`; the message, keys and values are the same as for any refusal.
The other site (1666) returns nil, so it logs no error line and there is nothing to pair. Covering it is not
needed for the exclusion, and it would need a hook arm for a pass that is not an error.

A new failed-verdict reason whose writer is not `core-provider` must be added to this section:
`TestRefusalLineDocumentedBoundary` fails until it is named here. The section is not empty: `CreateWithheldByPolicy`
stays named by the table, because the second site is still not covered.
