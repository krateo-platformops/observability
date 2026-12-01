---
type: Configuration
title: observability — the host OTLP gateway for child clusters
description: What otel-collector-gateway trusts and drops, the namespace-label contract it reads, the Service contract the platform builds on (krateo-otel-gateway.krateo-system, 4317 and 4318), the NetworkPolicy, the INSERT-only ClickHouse user, and how the child collector forwards to it.
resource: oci://ghcr.io/krateo-platformops/charts/otel-collector-gateway
tags: [gateway, otlp, opentelemetry, vcluster, tenancy, metrics, clickhouse]
timestamp: 2026-11-30T00:00:00Z
---

# The host OTLP gateway for child clusters

`otel-collector-gateway` is a dedicated Deployment on the host that takes **metrics** from the collectors of
sandbox and tenant child clusters (vcluster) and inserts them into the host ClickHouse's `otel_metrics_gauge`,
`otel_metrics_sum` and `otel_metrics_histogram`. It is the trust boundary: the sender is not trusted, and what
reaches ClickHouse is what the gateway worked out from the connection, not what the sender wrote. It is dedicated
so that tenant traffic cannot starve the platform's own telemetry: its own resources, its own memory limiter.

## The contracts (other teams build on these)

- **Service** `krateo-otel-gateway` in the release namespace (`krateo-system`): `4317` OTLP/gRPC, `4318` OTLP/HTTP.
  The name is fixed (`fullnameOverride`). the platform replicates it into each child (vcluster
  `networking.replicateServices.fromHost`) under the same name and namespace, so a child collector dials
  `krateo-otel-gateway.krateo-system.svc:4317`.
- **Tenant**: the host **namespace** the connection comes from carries it. The annotation `krateo.io/tenant-username`
  (always set; the source of truth) is read first, then the label `krateo.io/tenant-user` (set only for short plain
  usernames). The label `krateo.io/tenant` is a boolean marker (`"true"`) on host namespaces and is **not** read for the
  tenant (the NetworkPolicy uses it). Both keys are values (`config.processors.k8sattributes.extract`).
- **Run id**: the namespace label `krateo.io/sandbox-run-id`, stamped by the platform's run-request policy on sandbox
  namespaces only. Tenant namespaces never carry it, so they cannot report run rows.
- **ClickHouse login**: Secret `gateway-writer` (keys `username`, `password`), rendered by krateo-observability 0.1.72
  with the user `gateway-writer`: ONE grants item, `INSERT` on the three metric tables, nothing else. The login
  stays out of the ConfigMap: the pod's environment assembles `CH_ENDPOINT` (`tcp://user:password@host:9000`) from the
  Secret, and the collector config holds only `endpoint: ${env:CH_ENDPOINT}`. A password with URL-reserved characters
  must be percent-encoded in its Secret (the generated one is alphanumeric).

## What it trusts, and what it drops

The only identity is the connection's **source IP**: `k8sattributes` resolves it (`pod_association: connection`) to a
host pod and its namespace. A tenant is cluster-admin inside its child and can forge anything it sends or labels there,
but it can only ever resolve to its own host namespace. In order, in the one `metrics` pipeline:

1. `memory_limiter`.
2. **untrust** (`transform/untrust`): delete `krateo.tenant`, `krateo.org`, every `k8s.*` and every `krateo.gw.*`
   resource attribute the sender set. This runs **before** `k8sattributes`, because that processor does not overwrite
   an attribute that is already there. `krateo.sandbox.run_id` is kept for the comparison below.
3. `k8sattributes`: the pod's namespace name, the namespace's tenant annotation and labels, as internal helper
   attributes (`krateo.gw.*`).
4. **tenant** (`transform/tenant`): `krateo.tenant` from the label, then from the annotation over it, so the annotation wins.
5. **drop** (`filter/drop-unattributed`, `error_mode: propagate`, so a condition that cannot be evaluated refuses the
   batch): a metric is dropped when its source pod did not resolve (no namespace), when its namespace gave no tenant,
   when it carries `krateo.sandbox.run_id` and that is not the namespace's `krateo.io/sandbox-run-id` label (a foreign
   run id, or a run id from a namespace without the label), and when it is an exponential histogram or a summary
   (`gateway-writer` has no INSERT on those tables). A resource with no run id and a tenant is production telemetry and passes.
6. **allow-lists** (`transform/allowlist`), the cardinality guard: resource keys `service.name`, `service.namespace`,
   `service.version`, `service.instance.id`, `telemetry.sdk.*`, `krateo.sandbox.run_id`, `krateo.usage.interval`,
   `krateo.tenant` and `k8s.namespace.name` (the platform-resolved host namespace); datapoint keys `krateo.usage.kind`,
   `krateo.resource.id`, `krateo.usage.dim.*`, `krateo.health.component`, `krateo.health.status`, `krateo.health.reason`.
   Everything else is deleted, including the helper keys. The number of distinct `krateo.resource.id` and
   `krateo.usage.dim.*` values a tenant sends is **not** capped; `memory_limiter` and the batch bound the damage to the
   gateway pod, and a per-tenant series cap is a follow-up.
7. `batch` (5 s, 5000 points), then the `clickhouse` exporter: `create_schema: false` (the tables are made by the node
   collectors' exporters), bounded retry and queue.

Logs and traces are not accepted: there is no pipeline for them, so an export of either is refused.

## The NetworkPolicy

Ingress to 4317 and 4318 only from child collector pods: pods with `app.kubernetes.io/instance=otel-collector-daemonset`
and the label `vcluster.loft.sh/managed-by` present (select on **instance**, not name: the child also runs an
`otel-collector-deployment` with the same name label), in namespaces with `krateo.io/tenant=true` **or** with
`krateo.io/sandbox-run-id` present. This is hygiene: the identity rule above stays authoritative. It is values
(`networkPolicy.peers`). The health port 13133 is probed by the kubelet from the node, which the policy does not
restrict on the CNIs the platform runs; a CNI that blocks the node needs a rule in `networkPolicy.extraIngress`.
The vcluster tenant-isolation policy (`policies.networkPolicy`), if the platform enables it for a child, blocks egress to
private ranges and therefore also to the gateway: that rule is the platform's to write.

## The child collector's side

`otel-collector-daemonset` 0.1.44 has an optional `opentelemetry-collector.config.krateoGateway`
(`endpoint`, `runId`, `insecure`). With `endpoint` empty (the default) nothing changes. With it set, the config gains an
`otlp/gateway` exporter and a `metrics/gateway` pipeline (otlp in, memory limiter, a `resource/sandbox-run-id`
processor that **upserts** `krateo.sandbox.run_id` when `runId` is set, batch, out): metrics only, and the child's own
`metrics` pipeline is untouched. `tests/fixtures/collector-child-gateway-values.yaml` is the variant the sandbox provisioner sets.
A `runId` without an `endpoint` fails the render.

## What CI proves

`.github/workflows/check-otel-gateway-e2e.yaml` (`tests/otel-gateway-e2e.py`) runs kind with Calico, a ClickHouse with
the chart-rendered user, the gateway, and a real vcluster child with the replicated Service: rows with the stamped tenant
and run id, a forged `krateo.tenant` replaced, a foreign run id dropped, an unattributable namespace dropped, the
NetworkPolicy refusing non-child pods (an explicit SKIP with a reason if the CNI does not enforce), latency reported,
flush on shutdown, a flood that does not restart the gateway, and INSERT-only. It does not prove the platform's own replication,
namespace stamping or isolation policy: it applies the labels and the replication rule itself.
