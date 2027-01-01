---
type: ChartRepo
title: clickstack-chart — index
description: The map of the clickstack-chart doc bundle — the six Helm charts that deploy Krateo's observability stack (the ClickHouse + MongoDB operators, the ClickStack wrapper, two OTel collectors, the SSE proxy).
resource: oci://ghcr.io/krateo-platformops/charts/krateo-observability
tags: [observability, clickstack, clickhouse, opentelemetry, chart-repo]
timestamp: 2026-08-07T00:00:00Z
---

# clickstack-chart

This repo is the **deployment unit** for Krateo's observability stack: six
independently-versioned Helm charts, published to `oci://ghcr.io/krateo-platformops/charts`,
that the [installer](https://github.com/krateo-platformops/installer) turns into Krateo
compositions — the ClickHouse and MongoDB operator wrappers (`clickhouse-operator`,
`mongodb-operator`) that provide the data-layer CRDs, the ClickStack wrapper
(`krateo-observability`: ClickHouse + OTel gateway + HyperDX + MongoDB), the cluster-level and
node-level OTel collectors, and the SSE proxy that feeds the portal events bell. This is the
**deployment / wiring** half of the component docs; the **internals** half (the custom
collector code, the `compositionresolver` processor, the sse-proxy binary) lives in the code
repos `krateo-platformops/otel-collector` and `krateo-platformops/sse-proxy`.

## The bundle (start here)

- [overview](./overview.md) — what the six charts deploy, how they version, and how they
  become Krateo compositions.
- [usage](./usage.md) — how the installer consumes the charts, direct `helm install oci://…`,
  and local `helm template` validation.
- [configuration](./configuration.md) — the whole per-chart values surface: the operator
  wrappers' `operator:` passthrough, the ClickStack passthrough, the `/events` handler,
  retention TTLs, collector pipelines, the single-replica sse-proxy, and the operational
  gotchas.
- [api](./api.md) — the contract: the six generated composition types, the
  CompositionDefinition, the operator CRDs the wrappers install, the HTTP surfaces (`/events`,
  SSE, HyperDX API), and the upstream CRs the data layer deploys but does not own.
- [examples](./examples.md) — the runnable examples under `examples/`.
- [release](./release.md) — how a release ships (semver tag → all first-class charts to GHCR).
- [gateway](./gateway.md) — the host OTLP gateway for child clusters: what it trusts and drops, the
  namespace-label and Service contracts (`krateo-otel-gateway.krateo-system`, 4317/4318), the NetworkPolicy.
- [audit-collector-memory](./audit-collector-memory.md) — the audit collector's memory, queue in memory or on disk: limit, Go memory limit, limiter interval, what was measured, the margin.
- [export](./export.md) — the egress collector: publishing the platform's telemetry (and, opt-in, audit records) to external
  OTLP endpoints; the Service and port contract the senders use (`krateo-otel-export`, 4317 and 4319), the namespace scope,
  credentials from Secrets, the NetworkPolicy, failure behaviour, the metrics to alert on.
- [otlp-receiver](./otlp-receiver.md) — krateo-otlp-receiver: a small OTLP receiver that stands in for an external telemetry system, to show the export
  end to end: how to connect the two, how to see that something arrives, what it does not show.
- [sandbox-verdict](./sandbox-verdict.md) — `GET /sandbox-verdict`, the ClickHouse HTTP handler that judges a
  sandbox run: parameters, the verdict set and reasons, the `sandbox-reader` user and its limits, the OpenAPI document.
- [billing-views](./billing-views.md) — the three ClickHouse materialized views that copy production usage and health rows
- [audit-page-table](./audit-page-table.md) — the narrow copy of krateo_audit that the Audit page reads, its two refreshable views, the switch, the rights and the three alerts
  into `showback.usage_records` and `cmp.health_records`: sources, exclusions, idempotence, the definer, ingestion safety, no backfill.
- [security-log-table](./security-log-table.md) — an optional table of its own for security logs: database, logins, expiry and the check of its sources (off by default)
- [audit-retention](./audit-retention.md) — how many days krateo_audit keeps its records, the line and the alert when a table has another limit, and how to raise it by hand
- [log](./log.md) — curated history (incidents, renames, version-bump lessons).
- [clickhouse-tls](./clickhouse-tls.md) — TLS between ClickHouse (and Keeper) and their clients, as an option, off by default: the values, the
  certificate (a Secret or cert-manager), the order to switch it on, the way back.
- [clickhouse-disk-full](./clickhouse-disk-full.md) — runbook for #80: a log flood fills the
  ClickHouse volume and TTL cannot reclaim at zero free. Says which user runs which step, from which
  chart version, and what needs the owner's consent first.
- [portal-rollups](./portal-rollups.md) — the five per-minute rollups (krateo-portal-rollup) that replace
  the scans of the four heaviest observability-page stages: per stage, the statement, the table and
  the grant.
- [llm-usage-writer](./llm-usage-writer.md) — krateo-llm-usage-writer: the gateway's priced requests as per-owner
  5-minute usage records in showback; the contract, the identity, the read-only ClickHouse view, what is not in
  the ledger.
- [llms.txt](./llms.txt) — the version-pinned agent index of this bundle.

## Deep corpus (code-adjacent, kept in place)

- [`ops/`](../ops/README.md) — deployment-adjacent reference config folded in from the former
  code repo: ClickHouse config references, HA policies, alert bootstrap scripts, reference
  collector manifests. The **live** artifacts are the charts under `charts/`; `ops/` is
  reference material (e.g. `ops/clickhouse-config/http-handlers.xml` is the historical copy of
  the `/events` handler that now lives in
  `charts/krateo-observability/values.yaml` under `cluster.spec.settings.extraConfig`).
- Code-repo internals: `krateo-platformops/otel-collector` (the custom collector image and the
  `compositionresolver` processor, versioned at the **image** tag) and
  `krateo-platformops/sse-proxy` (the SSE hub/poller). Read those at the image tag that the
  charts here pin.
