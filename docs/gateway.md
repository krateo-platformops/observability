---
type: Configuration
title: observability — the host OTLP gateway for child clusters
description: What otel-collector-gateway trusts and drops, the namespace-label contract it reads, the Service contract the platform builds on (krateo-otel-gateway.krateo-system, 4317 and 4318), the NetworkPolicy, the INSERT-only ClickHouse user, and how the child collector forwards to it.
resource: oci://ghcr.io/krateo-platformops/charts/otel-collector-gateway
tags: [gateway, otlp, opentelemetry, vcluster, tenancy, metrics, clickhouse]
timestamp: 2026-12-05T00:00:00Z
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
- **Pod label** `app.kubernetes.io/component: krateo-otel-gateway` (otel-collector-gateway 0.1.1), fixed, on the
  collector pods (`podLabels`, so it is on the pod template). A run namespace's NetworkPolicy egress rule selects the
  gateway by it (with a namespaceSelector for the release namespace), because the release name is not a contract. It
  will not change without a major version. The Service selector is unchanged (`app.kubernetes.io/name` and
  `app.kubernetes.io/instance` and `component: standalone-collector`), so the label adds no selection to the Service.
- **Tenant**: the host **namespace** the connection comes from carries it. The annotation `krateo.io/tenant-username`
  (always set; the source of truth) is read first, then the label `krateo.io/tenant-user` (set only for short plain
  usernames). The label `krateo.io/tenant` is a boolean marker (`"true"`) on host namespaces and is **not** read for the
  tenant (the NetworkPolicy uses it). Both keys are values (`config.processors.k8sattributes.extract`).
- **Blueprint**: the namespace annotation `krateo.io/blueprint`, read only on a **sandbox namespace** (one that carries the
  label `krateo.io/sandbox-run-id`) and stamped as the resource attribute `krateo.blueprint`. A sandbox namespace
  without the annotation, or with an empty one, is dropped. A namespace without the run-id label stamps nothing:
  production rows carry no `krateo.blueprint`, by decision. A `krateo.blueprint` the sender set is deleted for every
  sender, so the value in a row is always the platform's. The key is a value
  (`config.processors.k8sattributes.extract`).
- **Run id**: the namespace label `krateo.io/sandbox-run-id`, stamped by the platform's run-request policy on sandbox
  namespaces only. Tenant namespaces never carry it, so they cannot report run rows.
- **ClickHouse login**: Secret `gateway-writer` (keys `username`, `password`), rendered by krateo-observability 0.1.85
  with the user `gateway-writer`: ONE grants item, `INSERT` on the three metric tables, nothing else. The login
  stays out of the ConfigMap: the pod's environment assembles `CH_ENDPOINT` (`tcp://user:password@host:9000`) from the
  Secret, and the collector config holds only `endpoint: ${env:CH_ENDPOINT}`. A password with URL-reserved characters
  must be percent-encoded in its Secret (the generated one is alphanumeric).

**The node agent has the same rule for what is pushed to it** (otel-collector-daemonset 0.1.54): the identity of OTLP telemetry is
the connection's, never the sender's claim. See "Identity of pushed telemetry is the connection's" in
[configuration](./configuration.md): a resolved sender gets its pod's own namespace, name and uid, and an unresolved one keeps its
claim and carries `krateo.identity.unverified` = `"true"`, which the export collector never exports.

## What it trusts, and what it drops

The only identity is the connection's **source IP**: `k8sattributes` resolves it (`pod_association: connection`) to a
host pod and its namespace. A tenant is cluster-admin inside its child and can forge anything it sends or labels there,
but it can only ever resolve to its own host namespace. In order, in the one `metrics` pipeline:

1. `memory_limiter`.
2. **untrust** (`transform/untrust`): delete `krateo.tenant`, `krateo.org`, `krateo.blueprint`, every `k8s.*` and every `krateo.gw.*`
   resource attribute the sender set. This runs **before** `k8sattributes`, because that processor does not overwrite
   an attribute that is already there. `krateo.sandbox.run_id` is kept for the comparison below.
3. `k8sattributes`: the pod's namespace name, the namespace's tenant annotation and labels, as internal helper
   attributes (`krateo.gw.*`).
4. **tenant and blueprint** (`transform/tenant`): `krateo.tenant` from the label, then from the annotation over it, so the
   annotation wins; then, only where the namespace has the run-id label, `krateo.blueprint` from the annotation
   `krateo.io/blueprint`:
   `set(attributes["krateo.blueprint"], attributes["krateo.gw.ns_blueprint"]) where attributes["krateo.gw.ns_run_id"] != nil and attributes["krateo.gw.ns_blueprint"] != nil and attributes["krateo.gw.ns_blueprint"] != ""`.
5. **drop** (`filter/drop-unattributed`, `error_mode: propagate`, so a condition that cannot be evaluated refuses the
   batch): a metric is dropped when its source pod did not resolve (no namespace), when its namespace gave no tenant,
   when it carries `krateo.sandbox.run_id` and that is not the namespace's `krateo.io/sandbox-run-id` label (a foreign
   run id, or a run id from a namespace without the label), and when it is an exponential histogram or a summary
   (`gateway-writer` has no INSERT on those tables), and when the namespace has the run-id label but no, or an empty,
   `krateo.io/blueprint` annotation. A resource with no run id and a tenant is production telemetry and passes.
6. **allow-lists** (`transform/allowlist`), the cardinality guard: resource keys `service.name`, `service.namespace`,
   `service.version`, `service.instance.id`, `telemetry.sdk.*`, `krateo.sandbox.run_id`, `krateo.usage.interval`,
   `krateo.tenant`, `krateo.blueprint` and `k8s.namespace.name` (the platform-resolved host namespace); datapoint keys `krateo.usage.kind`,
   `krateo.resource.id`, `krateo.usage.dim.*`, `krateo.health.component`, `krateo.health.status`, `krateo.health.reason`.
   Everything else is deleted, including the helper keys. The number of distinct `krateo.resource.id` and
   `krateo.usage.dim.*` values a tenant sends is **not** capped; `memory_limiter` and the batch bound the damage to the
   gateway pod, and a per-tenant series cap is a follow-up.
7. `batch` (5 s, 5000 points), then the `clickhouse` exporter: `create_schema: false` (the tables are made by the node
   collectors' exporters), bounded retry and queue.

Logs and traces are not accepted: there is no pipeline for them, so an export of either is refused.

## The NetworkPolicy

Ingress to 4317 and 4318 only from child collector pods: pods with `app.kubernetes.io/instance=otel-collector-daemonset`
the label `vcluster.loft.sh/managed-by` present and `vcluster.loft.sh/namespace=krateo-system` (0.1.5; the syncer writes it after the tenant's own labels, so it cannot be forged, while the instance label can be copied; an installation whose child collector runs in another child namespace sets its own `networkPolicy.peers`) (select on **instance**, not name: the child also runs an
`otel-collector-deployment` with the same name label), in namespaces with `krateo.io/tenant=true` **or** with
`krateo.io/sandbox-run-id` present. A third peer admits the same-cluster per-run collector (below): pods with
`app.kubernetes.io/name=opentelemetry-collector` and `app.kubernetes.io/instance=sandbox-collector`, in a namespace with
`krateo.io/sandbox-run-id` present:

```yaml
- podSelector:
    matchLabels:
      app.kubernetes.io/name: opentelemetry-collector
      app.kubernetes.io/instance: sandbox-collector
  namespaceSelector:
    matchExpressions:
      - key: krateo.io/sandbox-run-id
        operator: Exists
```

Any other pod in a sandbox namespace is refused. This is hygiene: the identity rule above stays authoritative, and
identity stays the sender pod's namespace whichever peer admitted it. It is values
(`networkPolicy.peers`). The health port 13133 is probed by the kubelet from the node, which the policy does not
restrict on the CNIs the platform runs; a CNI that blocks the node needs a rule in `networkPolicy.extraIngress`.
The vcluster tenant-isolation policy (`policies.networkPolicy`), if the platform enables it for a child, blocks egress to
private ranges and therefore also to the gateway: that rule is the platform's to write.

## The child collector's side

`otel-collector-daemonset` 0.1.46 has an optional `opentelemetry-collector.config.krateoGateway`
(`endpoint`, `runId`, `insecure`, `forwardOnly`). With `endpoint` empty (the default) nothing changes. With it set, the config gains an
`otlp/gateway` exporter and a `metrics/gateway` pipeline (otlp in, memory limiter, a `resource/sandbox-run-id`
processor that **upserts** `krateo.sandbox.run_id` when `runId` is set, batch, out): metrics only, and the child's own
`metrics` pipeline is untouched. `tests/fixtures/collector-child-gateway-values.yaml` is the variant the sandbox provisioner sets.
A `runId` without an `endpoint` fails the render.

## The per-run sandbox collector (same cluster, no vcluster)

The platform's sandbox runner installs release `sandbox-collector` of `otel-collector-daemonset` in the run namespace
`bp-sbx-<runId>` on the host cluster itself, with `opentelemetry-collector.fullnameOverride: sandbox-collector`
(`tests/fixtures/collector-sandbox-values.yaml`: the child gateway fixture plus that key, `priorityClassName: ""`, `forwardOnly` and the two cluster-RBAC values below; without the
key the subchart names the Service `<release>-opentelemetry-collector`). The Service is therefore `sandbox-collector` (4317, 4318) and the
pod carries `app.kubernetes.io/name=opentelemetry-collector` and `app.kubernetes.io/instance=sandbox-collector`, which
is what the third NetworkPolicy peer selects. The sandboxed adapter's endpoint is
`OTEL_EXPORTER_OTLP_ENDPOINT=http://sandbox-collector:4318` with `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`, injected
only when the adapter has not set them; a gRPC exporter uses `:4317`. The collector forwards to the gateway with
`krateoGateway.endpoint` and `runId` set, so a row arrives with `krateo.tenant`, `krateo.sandbox.run_id` and
`krateo.blueprint`, each from the run namespace (annotation `krateo.io/tenant-username`, label
`krateo.io/sandbox-run-id`, annotation `krateo.io/blueprint`).

**Required runner value: `opentelemetry-collector.priorityClassName: ""`.** Since otel-collector-daemonset 0.1.45 (0.1.44 is retracted) the chart
defaults that value to the node agent's PriorityClass `krateo-node-agent`, which exists only in daemonset mode; any
`mode: deployment` install (this collector, a vcluster child) must set it to the empty string or the render fails
naming it. `tests/fixtures/collector-sandbox-values.yaml` sets it. Since 0.1.56 the same install must also set
`opentelemetry-collector.tolerations: []` (the node agent's default tolerates every taint, which a Deployment must not;
the render fails otherwise); the same fixture sets it.

**Required runner values, since otel-collector-daemonset 0.1.48: `opentelemetry-collector.presets.kubernetesAttributes.enabled: false`
and `opentelemetry-collector.clusterRole.create: false`.** The upstream chart renders a ClusterRole and a ClusterRoleBinding named after
the release from either one. The forward-only pipeline uses no k8sattributes, same-named cluster objects collide across concurrent runs, and
deleting the run namespace leaves them behind. A parent chart cannot change a subchart's values, so with `forwardOnly: true` and either
value on the render fails, naming both values to set to false. The sandbox fixture sets both, and its render holds only namespaced objects.

**The sandbox collector is forward-only: it writes to no ClickHouse.** The runner sets
`opentelemetry-collector.config.krateoGateway.forwardOnly: true` (with `endpoint` and `runId`; the fixture has all three).
The rendered config then has the `otlp/gateway` exporter and nothing else: no `clickhouse*` exporter (so nothing that
needs the host ClickHouse's credentials), one `metrics` pipeline (otlp, memory limiter, run id, batch, `otlp/gateway`)
and no logs, traces or audit pipeline, because the gateway takes metrics only and logs or traces sent to the collector
are dropped. The `logsCollection`, `hostMetrics` and `kubeletMetrics` presets must be off, `extraEnvs` must be `[]` (the
default ones read the Secret `otel-clickhouse-credentials`, which a run namespace does not have, and the pod would not
start; the render refuses them), and `forwardOnly` without an
`endpoint` fails the render. Without the flag (the vcluster child shape above) the collector keeps writing its own logs
and metrics to the child's ClickHouse and adds the `metrics/gateway` pipeline. A runner that installs the chart without
the flag gets a collector that dials the host ClickHouse with the default credentials and crashes.

## What CI proves

`.github/workflows/check-otel-gateway-e2e.yaml` (`tests/otel-gateway-e2e.py`) runs kind with Calico, a ClickHouse with
the chart-rendered user, the gateway, and a real vcluster child with the replicated Service: rows with the stamped tenant
and run id, a forged `krateo.tenant` replaced, a foreign run id dropped, an unattributable namespace dropped, the
blueprint stamped from the annotation (a sender-set one overwritten in a sandbox namespace and deleted elsewhere, a
sandbox namespace without the annotation dropped), the same-cluster `sandbox-collector` release in a run namespace
forwarding with its rows stamped, the NetworkPolicy refusing non-child pods and admitting only that collector in a
sandbox namespace (an explicit SKIP with a reason if the CNI does not enforce), latency reported,
flush on shutdown, a flood that does not restart the gateway, and INSERT-only. It does not prove the platform's own replication,
namespace stamping or isolation policy: it applies the labels and the replication rule itself.
