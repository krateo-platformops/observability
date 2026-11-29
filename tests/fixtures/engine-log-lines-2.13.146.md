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
(`Unavailable`). The reconcile returns an error marked `reconciler.ReadyAssessed`, so the reason is
kept on Ready, and the error is requeued with backoff. controller-runtime logs `Reconciler error`
for every such reconcile, **by design**. The refusal line lets an alert exclude exactly those.

Emitted **exactly once per refused reconcile**, and **only** when both hold: the error the
CompositionDefinition's external client returns is marked `ReadyAssessed`, and the Ready reason on the
definition has verdict `failed` in the registry behind [cd-ready-reasons.json](../cd-ready-reasons.json). A converging reason (`Creating`), a successful reconcile and an error not marked
`ReadyAssessed` log nothing. It is written at one place, the boundary where the external client
returns to the runtime (`refusallog.go`), whichever of Observe, Create or Update returned the error.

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

The failed-verdict reasons core-provider writes today are `Unavailable`, `RemoteChartUnreachable`,
`SchemaDefaultContradiction`, `ValuesSchemaMissing` and `DerivedNameTooLong`; the table in
[cd-ready-reasons.md](../cd-ready-reasons.md) is authoritative, and a new failed-verdict reason that is
returned as a `ReadyAssessed` error is logged without a change here.

The key names do not repeat any the engine's logger already writes on this line (`controller` is the
logger's own; the line's other keys are the ones above). If the reconcile did not come from
controller-runtime there is no ID: the key is present and empty.

To exclude the matching errors, join the two lines on `reconcileID`:

```text
msg = "Reconciler error"  AND  reconcileID NOT IN (reconcileID of msg = "definition refused")
```
