---
type: Configuration
title: observability — publishing telemetry to external OTLP endpoints
description: What otel-collector-export is, the Service and port contract the sending collectors build on (krateo-otel-export, 4317 and 4319), every value, what leaves the cluster and what never does, how it fails, the collector metrics to alert on, and an example.
resource: oci://ghcr.io/krateo-platformops/charts/otel-collector-export
tags: [export, otlp, opentelemetry, egress, scope, audit, networkpolicy]
timestamp: 2026-12-17T00:00:00Z
---

# Publishing the platform's telemetry to external OTLP endpoints

`otel-collector-export` is an **egress collector**. It receives OTLP inside the cluster and publishes it to one or more
external OTLP endpoints: logs, metrics and traces, and the audit records as an opt-in. It is off until configured (the
render fails while `destinations` is empty), and nothing in the chart names a customer, a cluster, a vendor or an
endpoint: everything install-specific is a value.

```
node agent (otel-collector-daemonset)        --\
cluster collector (otel-collector-deployment) ---> export collector (this chart) ---> external OTLP endpoint(s)
tail-sampler (otel-collector-tailsampling)   --/    the only place with an endpoint, a credential,
                                                    a TLS setting, an egress rule and the namespace scope
```

The three senders keep writing to ClickHouse exactly as before and additionally forward a **copy** to this collector,
in-cluster, over plaintext OTLP/gRPC (their `exportCollector` key; see the sender charts). The tenant gateway
(`otel-collector-gateway`, [gateway.md](gateway.md)) is not a sender: tenant and child-cluster data does not leave
through this path.

This collector is the single policy point: which namespaces' telemetry may leave (`scope`), which signals go to which
destination, the credentials, the TLS settings and the outbound NetworkPolicy.

To see it work before a real destination exists: [otlp-receiver.md](otlp-receiver.md), a receiver in the same cluster that counts what arrives.

## The contract with the senders

- **Service** `krateo-otel-export` in the release namespace. The name is fixed, not derived from the release name.
- **Port 4317**, receiver `otlp`: **logs, metrics and traces**. OTLP/gRPC, plaintext.
- **Port 4319**, receiver `otlp/audit`: **audit records only**, as log records. OTLP/gRPC, plaintext.
  Audit is separated by **transport**, not by looking at attributes: what arrives on 4319 is audit and goes only to the
  destinations that list `audit`; what arrives on 4317 is not audit and never goes to them, whatever it carries.
- **Pod label** `app.kubernetes.io/component: krateo-otel-export`, fixed, for a sender's own NetworkPolicy.
- **Scope** reads the resource attribute `k8s.namespace.name`, which the senders' existing processors already set. This
  collector stamps nothing. A sender pipeline that does not set it on namespaced data would be exported as "no
  namespace" (see `scope.unscoped`); that is to be fixed in the sender, not here.

A signal that no destination lists on 4317 (logs, metrics, traces) is **accepted and discarded** (0.1.8): it has a pipeline of its own that ends in the
`nop` exporter, with no filter and no pattern, so nothing of it can reach a destination whatever `scope` or `fields` say, and the sender gets a success.
That matters because the node agents forward their logs and metrics to this collector whenever `exportCollector.endpoint` is set, whatever the
destinations list; before 0.1.8 an unlisted signal was answered with gRPC `Unimplemented` and every agent counted each batch as a failed send
(`otelcol_exporter_send_failed_*`, which feeds `krateo_collector_records_lost` and the alert "Copies for the external export are being dropped").
The `otlp` receiver on 4317 is now always started. The audit port is unchanged: when no destination lists `audit`, the audit receiver on 4319 is not
started and the connection is refused. The Service and container ports are always
declared, so a sender's configuration does not depend on the destinations.

## Values

All values are top level. The schema (`values.schema.json`) closes every object, so a misspelt key fails the render; the
render itself checks everything the schema cannot (below).

| Key | Type | Default | Meaning |
|---|---|---|---|
| `destinations` | list of objects | `[]` | **Required, non-empty.** The external endpoints; one exporter per entry. |
| `destinations[].name` | string | none | Lowercase letters, digits and hyphens, 1 to 30 characters, starting and ending with a letter or digit (the exact pattern is in `values.schema.json`); unique. Part of the exporter id, the pipeline wiring and the environment variable names. |
| `destinations[].endpoint` | string | none | `protocol: http`: a URL (`https://host[:port][/path]`); the exporter appends `/v1/logs`, `/v1/metrics` and `/v1/traces`. `protocol: grpc`: `host:port`, no scheme. No user name or password in it. |
| `destinations[].protocol` | string | `http` | `http` or `grpc`. |
| `destinations[].signals` | list of strings | `[logs, metrics, traces]` | A non-empty subset of `logs`, `metrics`, `traces`, `audit`. `audit` is opt-in: omitted, a destination gets no audit. |
| `destinations[].headers` | list of objects | none | Request headers (gRPC: metadata), usually a credential. |
| `destinations[].headers[].name` | string | none | The header name; unique per destination, compared case-insensitively. |
| `destinations[].headers[].secretKeyRef.name` / `.key` | string | none | The Secret and the key whose value is the header's value. |
| `destinations[].tls.insecure` | boolean | `false` | Plaintext. `grpc` only. Refused together with headers or any other TLS key. |
| `destinations[].tls.insecureSkipVerify` | boolean | `false` | Do not verify the server's certificate. A test setting. |
| `destinations[].tls.caSecretRef.name` / `.key` | string | none | A PEM CA bundle from a Secret, to verify the server with. Both or neither. |
| `destinations[].tls.clientCertSecretRef.name` | string | none | Mutual TLS: the Secret holding the client certificate and key. |
| `destinations[].tls.clientCertSecretRef.certKey` / `.keyKey` | string | `tls.crt` / `tls.key` | The Secret keys of the PEM certificate and private key. |
| `destinations[].tls.reloadInterval` | string | none | How often the client certificate and key are read again, such as `5m`. Omitted: at the start only. Needs `clientCertSecretRef`. |
| `destinations[].compression` | string | `gzip` | `gzip` or `none`. |
| `destinations[].timeout` | string | `10s` | One export request. |
| `externalSecrets` | list of objects | `[]` | ExternalSecrets (`external-secrets.io/v1`) this chart renders, each creating the Secret a destination's `secretKeyRef`, `caSecretRef` or `clientCertSecretRef` names. Empty: nothing is rendered and the Secrets are the operator's own. |
| `externalSecrets[].name` | string | none | **Required**, unique. The Secret the ExternalSecret creates (`creationPolicy: Owner`); also the ExternalSecret's name. |
| `externalSecrets[].storeRef.name` / `.kind` | string | none / `ClusterSecretStore` | **The name is required.** The secret store the values are read from. |
| `externalSecrets[].refreshInterval` | string | `1h` | How often the store is read again. |
| `externalSecrets[].data` | list of objects | none | **Required, non-empty.** One Secret key per entry: `secretKey` (unique within the item) and `remoteRef.key` (required) with an optional `remoteRef.property`, left out of the object when empty. |
| `scope.namespaces` | list of strings | `[]` | Namespaces whose telemetry may leave. Each entry is a **full-match RE2 pattern** on `k8s.namespace.name`, anchored by the chart (`team-a` does not match `team-ab`). A plain name matches itself, so an exact list works; a prefix is `platform-.*`. Empty means **the release namespace only**. A pattern RE2 cannot parse fails the render. A dot is a regex dot (any character); namespace names have none, so it matches itself there. |
| `scope.exclude` | list of objects | `[]` | Resources that **never leave**, whatever `namespaces` and `unscoped` say. |
| `scope.exclude[].attribute` | string | none | **Required.** A resource attribute name; dots and slashes are fine (`example.com/third-party`). It is whatever the senders stamp as a resource attribute; for a pod label that is the label key itself (a pod labelled `example.com/third-party=true` carries the attribute `example.com/third-party`); a label key with a dot and no slash is not stored (docs/configuration.md, "Resource names of the platform"). |
| `scope.exclude[].matches` | string | none | A full-match RE2 pattern on the attribute's value. Omitted: any resource that carries the attribute is excluded. |
| `scope.include` | list of objects | `[]` | A resource leaves only if **every** entry matches (an extra condition, checked after the rules above). Same entry shape as `exclude`: `attribute` (required) and `matches` (a full-match RE2 pattern; omitted = the attribute only has to be present). A resource that lacks the attribute does not leave. |
| `fields` | object | `{}` | Per kind **allow lists** for what of a resource that may leave leaves (below). Off by default; with it empty the render is byte-identical to 0.1.3 apart from the chart version. |
| `scope.unscoped` | boolean | `true` | Telemetry that carries no `k8s.namespace.name` (node and cluster level). `false` drops it. Some platform-level series carry no namespace by construction (span-metric aggregates, gateway audit rows, counters, host and node metrics), so they travel under `unscoped`; `false` drops them along with anything else that has none. |
| `delivery.queueSize` | integer | `1000` | Each exporter's queue, in batches. |
| `delivery.numConsumers` | integer | `4` | Concurrent senders per exporter. |
| `delivery.retryInitialInterval` / `retryMaxInterval` / `retryMaxElapsedTime` | string | `5s` / `30s` / `120s` | The retry back-off; after `retryMaxElapsedTime` a batch is dropped. |
| `networkPolicy.enabled` | boolean | `true` | Render the NetworkPolicy. |
| `networkPolicy.peers` | list of objects | `[]` | Who may send in (NetworkPolicyPeers, ORed). Empty means every pod of the release namespace. |
| `networkPolicy.extraIngress` | list of objects | `[]` | Further ingress rules, as written in a NetworkPolicy. |
| `networkPolicy.dnsPeers` | list of objects | `[]` | Further peers allowed on UDP and TCP 53, added to the DNS rule (NetworkPolicyPeers: `ipBlock`, `podSelector`, `namespaceSelector`). For a resolver no pod selector matches, such as a node-local DNS cache on a link-local address (`169.254.20.10/32`) or the kube-dns Service IP, which that cache also answers for. |
| `networkPolicy.egress` | list of objects | `[]` | Where the collector may connect besides DNS. |
| `networkPolicy.egress[].cidr` | string | none | An address block. |
| `networkPolicy.egress[].ports` | list of integers | none | TCP ports; non-empty. |
| `image.repository` / `image.tag` / `image.pullPolicy` | string | contrib image / chart `appVersion` / `IfNotPresent` | The collector image (`ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib`, the same version as the other collector charts). |
| `replicaCount` | integer | `1` | |
| `resources`, `podSecurityContext`, `securityContext`, `imagePullSecrets`, `nodeSelector`, `tolerations`, `affinity`, `podAnnotations`, `priorityClassName` | as in Kubernetes | see `values.yaml` | The pod. The defaults run as user 10001 with a read-only root filesystem and no capabilities. |
| `global` | object | `{}` | Accepted for the platform's injected block; not read. |

### What the render refuses

Each of these fails `helm template` / `helm install` with a message naming the entry and the key: no destinations; a
name that is not valid or is used twice; a protocol other than `http` and `grpc`; an unknown or repeated signal, or an
empty `signals`; an endpoint of the wrong shape for its protocol (a `grpc` endpoint with a scheme, an `http` one without,
user and password in a URL); `tls.insecure` on `http`; a CA or client certificate or `insecureSkipVerify` on a
destination that sends in plaintext; **headers on a plaintext destination** (an `http://` URL, or `grpc` with
`tls.insecure`): a header is a credential and does not travel in the clear; a header with no Secret reference or a
repeated header name; an invalid compression or timeout; a scope or exclude pattern RE2 cannot parse (the message is Go's and names the pattern), an empty pattern, or an exclude with no `attribute`; an
egress entry with no CIDR or no ports. With `externalSecrets`: an item with no name, no store name or no data; a name used twice; a
`secretKey` twice in one item; a data entry with no remote key; and a destination that names a Secret rendered by an
item but a key that item does not produce (a header, `caSecretRef`, `clientCertSecretRef`): the pod would never start. A header value written in the values (`value:`) is refused by the schema: there is
no key for it.

## Unverified telemetry never leaves

The senders mark telemetry whose source they could not identify from the connection with the resource attribute
`krateo.identity.unverified` (string `"true"`). The sender claimed an identity the platform could not verify, so the
namespace it claims cannot be trusted for the scope decision. This collector drops **any resource that carries the
attribute, with any value** (`"false"` too: presence is the rule), on all four pipelines, **before** every other scope
rule. It is built in: not a value, not part of `scope.exclude`, and nothing in `scope` can let such data through.

**Counting what the marker refuses.** Default: the rule is the first condition of `filter/scope`, whose counters (`otelcol_processor_filter_{logs,datapoints,spans}_filtered{filter="filter/scope"}`)
also count every other scope drop. With `separateUnverifiedFilter: true` the same rule also runs as a processor of its own, first in every pipeline, and
`{filter="filter/unverified"}` is then exactly the number of marked records refused per kind since the pod started (audit records are log records and add to logs; read the
increase, the counters reset at a restart). The rule stays in `filter/scope` as well: nothing is weakened, a record is simply counted at the first place it is refused.

## Allow lists: `scope.include` and `fields`

Two separate rules, both off by default, for an operator who needs less than "everything of a namespace".

**`scope.include`** narrows WHICH resources leave: only those that carry every listed attribute with a value that fully matches
its pattern (for example a label the owner puts on what may leave). It is one more drop condition per entry, evaluated with the others on the
complete data, and a missing attribute drops the resource. An entry may carry `signals: [metrics]` (any of `logs`, `metrics`, `traces`; audit
records are log records and follow `logs`): it is then a condition of those kinds only, so one program's metrics can leave while its logs
and traces do not. Without `signals` it applies to all three.

**`fields`** narrows WHAT of a resource that leaves. Per kind (`logs`, `metrics`, `traces`, `audit` - audit being log records on 4319), a kind that is
**listed** keeps **only what it allows**: every resource attribute, attribute and descriptive string the chart can remove is removed unless named.
A kind that is not listed is untouched. One list for all destinations (it is one policy point; a destination that may receive other fields is a second
release of this chart): that keeps one pipeline per signal, one batch, and no copy of the data per destination.

Order, per record: the scope decision (marker, exclude, namespaces, unscoped, include) on the **complete** data; then the fields are removed; then batching. So a rule can
use an attribute that is not allowed to leave (`scope.include` on `team`, with `team` absent from `resourceAttributes`).

What OTLP carries, and what happens to it for a listed kind (`R` removed unless allowed, `K` kept as sent):

| OTLP field | Logs / audit | Traces | Metrics |
|---|---|---|---|
| resource attributes | only `resourceAttributes` | same | same |
| resource `schema_url` | **K** (see below) | **K** | **K** |
| scope name, version | R unless `scope: true` | same | same |
| scope attributes | **R always** | **R always** | **R always** |
| scope `schema_url` | **K** (see below) | **K** | **K** |
| attributes of the record / span / data point | only `attributes` | only `attributes` | only `attributes` (every data point type: gauge, sum, histogram, exponential histogram, summary) |
| log body | R unless `body: true` | - | - |
| log severity text, event name | R unless `metadata: true` | - | - |
| log severity number, times, trace id, span id, flags | K | - | - |
| span name | - | R unless `spanName: true` | - |
| span events | - | unless `events: true` each event is **emptied** (name and attributes removed; its time and the count remain: a processor cannot delete an event); an allowed event keeps its name and the attributes listed in `attributes` | - |
| span links | - | a span that carries links **does not leave** unless `links: true` (a processor cannot remove a link); with `links: true` a link leaves **as sent**, trace state and attributes too | - |
| span status message | - | R unless `statusMessage: true` | - |
| span status code, kind, ids, times | - | K | - |
| span trace state | - | R unless `metadata: true` | - |
| metric name | - | - | a metric leaves only if its name fully matches a pattern in `names` (**required**, non-empty) |
| metric description, unit, metadata | - | - | R unless `metadata: true` |
| exemplars | - | - | a data point that carries an exemplar **does not leave** unless `exemplars: true` (a processor cannot remove an exemplar); with `exemplars: true` it leaves **as sent**, its attributes too |
| values, times, buckets, type, temporality, dropped counts | K | K | K |

**What a processor cannot do at 0.158, and what the chart does instead.** OTTL can read a span's links and a data point's exemplars but cannot remove them (`set(..., nil)` is a
no-operation by design), cannot delete a span event (only empty it), and has no path for the schema URL of a resource or a scope. So: links and exemplars are
allowed or the record carrying them does not leave (fail closed, a loss that is visible in the filter's `..._filtered` counters), events are emptied, and the schema URL is kept:

**What no allow list reaches: `schema_url`.** The collector's processors have no path for the schema URL of a resource or a scope (checked in the OTTL
documentation of 0.158.0), so it leaves as sent. The kubelet's metrics (collector 0.167.0) carry the address of the OpenTelemetry conventions they follow, the platform's other senders set none; a sender that puts text there is not contained by this chart. Test
`tests/export-fields-docker.py` asserts it, by name, so a later collector version that can reach it turns the test red and the row can change.

**An allowed field leaves with its FULL content.** The list says WHICH fields leave, never that their values are harmless: a value of an allowed field (a span name,
a log body) can carry a name, an address or a path. So before a field is added to the list, look at real or realistic values of it. And what a sender sends by
OTLP in log form is not in the store for most sources (the node agent stores only audit, gateway and `extraOtlpLogSources`), so the export carries those
logs only if they are among them: expect container logs (read from files by the node agent), not every OTLP log line.

Both rules fail closed: the transform statements run with `error_mode: propagate`, so a statement that cannot be evaluated refuses the batch instead of
passing it unchanged. The render refuses an unknown kind or key, a kind that no destination's `signals` lists (the rule would never run), a list that is not a list of
non-empty strings, a name listed twice, a flag that is not true/false, `fields.metrics` without `names`, and a pattern RE2 cannot parse.

## Credentials and key material

- A header's **value never enters the ConfigMap**. The collector's config holds `${env:OTLP_EXPORT_<NAME>_H<n>}`; the
  Deployment sets that variable from the header's Secret (`secretKeyRef`). The Secret value is sent exactly as it is,
  so a receiver that wants `Bearer ...` needs that word in the Secret.
- A **CA bundle and a client certificate/key** are mounted from their Secrets as files under
  `/etc/otel-export/<name>/ca/` and `/etc/otel-export/<name>/client/`; the config holds the file paths only.
- The chart renders **no Secret** with a value in it. The Secrets are the operator's: create them yourself, in the
  release namespace, or have External Secrets create them with `externalSecrets` (below). A missing Secret or key keeps
  the pod from starting, which is visible, rather than sending without a credential.
- **`externalSecrets`** renders one ExternalSecret per item, which creates the Secret `name` from a secret store. The
  destination keeps pointing at that Secret by name through its `secretKeyRef`, `caSecretRef` or `clientCertSecretRef`;
  the chart only checks that every key a destination reads from a Secret it renders is one the item produces. Until the
  Secret has been synced the pod waits (`CreateContainerConfigError`) and starts by itself once it exists. Same rule as
  below: a rotated value is read after a restart.

  ```yaml
  externalSecrets:
    - name: export-credentials
      storeRef: {name: platform-store}            # kind defaults to ClusterSecretStore
      data:
        - secretKey: authorization
          remoteRef: {key: export/primary, property: token}
  destinations:
    - name: primary
      endpoint: https://otlp.example.com:4318
      headers:
        - {name: Authorization, secretKeyRef: {name: export-credentials, key: authorization}}
  ```
- A Secret that changes is **not seen until the pod restarts**: the pod's `checksum/config` follows the ConfigMap, and the
  Secret's values are not in it. The one exception is a client certificate with `tls.reloadInterval` (from 0.1.11): a renewed one is used for the
  connections opened after that time. The CA of `caSecretRef` is read at the start only.

## What leaves and what never leaves

Leaves, to each destination, only what that destination's `signals` list, and only what passes the scope:

- logs, metrics and traces received on 4317 whose resource carries a `k8s.namespace.name` that fully matches one of
  `scope.namespaces` (default: the release namespace), and that no `scope.exclude` rule hits, plus, while `scope.unscoped` is `true`, those that carry no namespace at all (a missing or empty
  value);
- audit records received on 4319, to the destinations that list `audit`, under **the same scope**;
- with `scope.include` set, only resources that match every entry; with `fields` set, only the fields a listed kind allows (previous section).

Never leaves:

- anything carrying `krateo.identity.unverified` (above), before any other rule;
- anything a `scope.exclude` rule hits: **exclude wins** over `namespaces` and over `unscoped`, so a resource with no
  namespace but an excluded label is dropped too;
- anything from another namespace (dropped here, before any exporter);
- with `unscoped: false`, anything with no namespace;
- audit, to a destination that does not list `audit`; and anything received on 4317 to a destination that lists only
  `audit`, even if the record looks like an audit record;
- tenant and child-cluster data: the gateway is not a sender.

The order per resource is: `krateo.identity.unverified` present, drop; any exclude rule hits, drop; namespace present, keep only if a pattern fully matches; namespace
absent (or empty), keep only if `unscoped` is `true`. The scope filter **fails closed**: a condition that cannot be evaluated refuses the batch, it does not let it through.
Egress is limited a second time by the NetworkPolicy: DNS, and only the address blocks and ports of
`networkPolicy.egress`. DNS goes to the resolvers in any namespace; a resolver outside pod selectors (a node-local DNS
cache) needs `networkPolicy.dnsPeers`, or every lookup times out. With none configured, **nothing leaves** (fail closed): list the blocks the destinations'
hostnames resolve to. With a CNI that does not enforce NetworkPolicy, only the first line of defence applies, the
collector's own configuration. Some network plugins apply a policy to a new pod a moment after its start: a connection
opened in that moment can stay open until it is closed.

## How it fails

The aim is that an export problem never reaches the platform's collectors, and that this collector's memory stays
bounded.

- **Destination refuses or is down.** The exporter retries with back-off for at most `delivery.retryMaxElapsedTime`
  (120 s), holding batches in its queue (`delivery.queueSize`). After that the batch is dropped and counted as a failed
  send. A wrong credential is not retried (the receiver's answer is permanent): the batch is dropped at once and counted.
- **Queue full.** The exporter drops the new batch and counts it (`enqueue_failed`), with an error in this collector's
  log. The senders do **not** see it: the receiver answers as soon as the batch processor has the data, before the
  exporters. Measured in the test: 30 s of input into a collector whose destinations were dead, with a queue of 2, gave
  the sender no error, dropped more than a thousand records at the queue, and kept the queue at its bound.
- **Memory.** `memory_limiter` refuses data from 45% of the memory limit on (80%, less 35% kept free for what is on its way; the receiver then answers with a
  retryable error, and the senders try again for at most 120 seconds). It is the only way this collector pushes back on a sender.
  It looks every second (every 5 seconds before chart 0.1.10). Three more limits keep what it can't see small: `GOMEMLIMIT` is 80% of the memory
  limit, so the runtime collects before the container's limit is reached (only for a limit in Mi or Gi); with the queue in memory an exporter sends
  requests of at most 4 MiB, because each consumer makes a second copy of what it sends; and one incoming request may have at most 4 MiB
  (unpacked). The table below adds them up. A collector
  that is ended for its memory all the same does not deliver and does not count what waited in memory; the queue on disk keeps it.

  | With 512Mi, one destination, the queue in memory | MiB |
  |---|---|
  | accepted and waiting, when the limiter begins to refuse (45%) | 230 |
  | comes in until it looks again: 1 second at 9 MB/s | 9 |
  | second and compressed copy in the exporters: 3 kinds x 4 consumers x 2 x 4 MiB | 96 |
  | ten requests of 4 MiB being read at that moment, packed and unpacked | 80 |
  | **data at the same time, at most** (`GOMEMLIMIT` is 409) | **415** |
  | the process itself, outside the data: estimated | 40 |
  | **together** | **455** |

  This is calculated, not measured. Each further destination adds up to 96 MiB and a copy of the last batch (5 seconds of data), and more `numConsumers`
  add in proportion: raise `resources.limits.memory` with them. There is no limit on the number of connections or of requests at the same time, so
  many more senders that all send their largest requests in the same second are not covered. With the queue on disk the exporters read a batch back
  whole; there `queueBytes` is the bound for each kind.
- **A request above 4 MiB** is refused before the receiver sees it: the sender gets the gRPC code ResourceExhausted, does not repeat it, and counts it
  as a failed send (`otelcol_exporter_send_failed_<k>` of the sender). This collector does not count it. The limit is the collector's default, so it is
  not new. The node agent and the tail sampler send at most 3 MiB in a request
  (otel-collector-daemonset 0.1.74, otel-collector-tailsampling 0.1.33); another sender whose batches can grow above 4 MiB needs a limit in bytes on its own exporter.
- **This collector down.** The senders repeat their copies briefly (below, "While the pod is replaced"), then give them up and count them; what they write to ClickHouse is not affected
  (that is the senders' side of the contract).
- **A signal nobody lists** is accepted and discarded (above); a destination that is added later takes effect with the next rollout.
- **A restart** empties the queue in memory: what waits there for a destination that is away is not sent. The queue on disk (next section) keeps it.
- **Within the retry time** (`delivery.retryMaxElapsedTime`, by default 2 minutes) **records arrive at least once:** after an interruption, a timeout,
  or a stop of the pod with the queue on disk, a record can arrive more than once, and the receiver removes the duplicates. Spans are told apart by
  trace and span id, metric points by program, pod, metric name, attributes and time; log records carry no id, so two equal lines with the same
  time can't be told apart. If the receiver is away or hangs for longer, records are given up and counted; the counter can also include
  records that did arrive. For longer outages raise the retry time and keep the queue on disk (`delivery.queueStorage`).
  The platform's collectors can also hand over a copy twice, when this collector's answer did not arrive in time.
- A batch that was given up, or found no room, is **not sent again later**. It is a copy of data that is also in ClickHouse.

## The queue on disk

`delivery.queueStorage.enabled: true` keeps each exporter's queue in a file on a volume of the pod, with the collector's `file_storage`
extension. It is off by default, and off it changes nothing.

```yaml
delivery:
  retryMaxElapsedTime: "0s"    # never give up on a batch; only a full queue drops (see "Which interruption it covers")
  queueStorage:
    enabled: true
    size: 4Gi                  # of each replica's volume
    storageClassName: ""       # empty = the cluster's default
    queueBytes: 67108864       # the limit of one queue (64 MiB)
```

**What it keeps.** Everything the exporters had taken into their queues when the pod ended, however it ended. Not what was still in the batch
step (up to 5 seconds of data) when the process was killed; a normal stop empties that step first. Not what goes with the volume itself: there is
no second copy.

**While the pod is replaced.** A StatefulSet stops the old pod before it starts the new one, so with one replica nobody listens for some seconds at
every update. Copies for the export are repeated briefly: the platform's collectors (otel-collector-daemonset 0.1.74, otel-collector-deployment
0.3.42, otel-collector-tailsampling 0.1.33) keep them in a small queue in memory and send them again; each request is tried for at most 120 seconds. What
does not fit into that queue, or is given up after its 120 seconds, is missing at the destination and counted by the sender. Not counted: what waits in
a collector that is itself stopped or replaced meanwhile, and a single record above 3 MiB (a line in the collector's log). Earlier versions of these charts do not repeat a copy, so what they send while no
pod listens is missing, with or without a disk. With `replicaCount: 2` or
more, each with its own volume and its own queues, the others go on, and the senders connected to the replaced pod connect again. When a node dies, Kubernetes replaces a StatefulSet's pod only once the node is confirmed gone, or is removed. A replica taken away (`replicaCount` lowered) leaves its volume, with what
was waiting on it, until the replica comes back.

**Which interruption it covers.** The shorter of two times:

- `retryMaxElapsedTime`. A batch that could not be sent for so long is dropped and counted as a failed send. The default of 120 seconds is made
  for the queue in memory: set it longer than the interruption to cover, or to `"0s"` (no limit). The time starts anew after a restart.
- `queueBytes` divided by what arrives for that queue per second. There is one queue per destination and kind (logs and audit records share
  one). 64 MiB last 1 hour 50 minutes at 10 kB/s and 11 minutes at 100 kB/s. Read your own rate from `otelcol_exporter_queue_size`, which is in
  bytes with this option, while a destination is away. A batch larger than `queueBytes` is never taken.

`delivery.queueSize` (batches) is not used with this option. A file can grow to three times `queueBytes`, and the volume must hold every file three
times (the live one, the copy that compaction writes, one kept after damage), so the render refuses a `size` below 9 x `queueBytes` x the
number of queues. The queue therefore reaches its limit before the volume does.

**What is in the files.** The queue comes after the scope and the allow lists: the files hold the records as they would be sent, never more. They
are not encrypted by the collector, the credentials are not in them, and only the collector's user can read them (`0700`).

**A full queue, or a volume that fills up while the collector runs,** drops the new batch and counts it in `otelcol_exporter_enqueue_failed_<k>`, as the queue in memory does. The
sender gets no error and the collector goes on. **A disk that hangs** is different: a write to the queue waits for it, the batch step fills up,
and then a sender waits until its own time limit (the platform's collectors: 5 seconds, from a queue of their own for the copies).

**Starting on a full volume.** A collector that starts with no room on the volume drops batches it was sending when it ended, and doesn't count them.
So the init container `queue-file-check` starts nothing while less than `queueBytes` for each queue file is free: the pod waits, what is in the queue stays, and the
pod's log says `queue volume is full, the collector starts when there is room` (again every 10 minutes). Meanwhile nothing is taken in, and the senders
count what they could not hand over. The queue alone can't fill the volume (`size`, above); something else can, where a class doesn't enforce the size,
such as a directory on the node's disk. **What to do:** make room, or a larger volume; the pod goes on by itself. **Not covered:** the container restarts
inside the same pod while the volume is full, because an init container runs once per pod. Then up to `numConsumers` batches per queue, and more
of what waits, can be dropped uncounted. So act when `otelcol_exporter_enqueue_failed_<k>` rises although the queue is below its limit.

**A damaged file.** The same init container reads each file's headers and walks through all the pages its records hang on, as the collector would. A file
the collector could not start with is moved aside, and the collector begins with a new one. A few faults the collector finds itself and does the same.
One line in the pod's log says so (`queue file damaged, moved aside` or `Corrupted database file renamed`), and the newest damaged file is kept beside
the queue (`*.damaged-*`, `*.backup`). What was in it is not delivered, **and no metric counts it**: the number of records cannot be read from a
damaged file. The line gives its size, and the alert under "In the store" reads it. **Limits:** the format has no checksum over the records, so damage
inside one can stay unnoticed (the batch is dropped as unreadable, or leaves changed). A file that cannot be read stays in place, with the line
`queue file could not be read, left in place`: look at the volume. A file that another process still has open (a collector that outlives its
pod) is neither judged nor moved: the pod waits until it is free (`queue file is in use by another process`). The init container runs once per pod: if a container goes on failing on a
file damaged while the pod runs, delete the pod.

**Switching it on.** The Deployment is replaced by a StatefulSet of the same name; the Service, its address and the ports stay. What waits in the old
pod's memory gets one last try, as at every restart. A second Service, `krateo-otel-export-headless`, belongs to the StatefulSet. `size` and
`storageClassName` cannot be changed later by an upgrade: empty the queues, switch the option off (both below), delete the volume claims by hand, and switch it on with
the new values. A claim that is not deleted is taken again as it is, with its old size.

**Switching it off, or back to chart 0.1.9.** The Deployment does not read the volume, so empty the queues first: with the destinations
reachable, wait until `otelcol_exporter_queue_size` is 0 on every pod, then set `enabled: false`. The volume claims
(`queue-krateo-otel-export-<n>`) stay: switched on again, the collector delivers what they still hold, however old it is. Delete them by hand
when they are not needed.

## Metrics to alert on

### In the store

`selfTelemetry.endpoint` (host:port of an OTLP/gRPC receiver of a collector that writes metrics to ClickHouse; empty by default, and then nothing is
sent) puts this collector's count of records not delivered into `otel_metrics_sum` as one metric, every 60 seconds:

`krateo_export_records_lost` with `reason` (`send_failed`: given up after the retry time or refused for good; `enqueue_failed`: no room in the queue
or on its volume; `refused` and `receiver_failed`: not taken at the entrance), `signal`, and `exporter` (`otlp_http/<name>`, the destination's name,
not its address: the collector's own labels `server.address`, `server.port` and `url.path` are removed) or `receiver`. The node collector's own Service is the usual endpoint:

```yaml
selfTelemetry:
  endpoint: <release of otel-collector-daemonset>-local.<namespace>.svc:4317
```

`error.type` (a fixed word or the name of a gRPC code) and `error.permanent` say how a send failed. A send that the pod's own stop interrupts
(`error.type` Shutdown) is left out: with the queue on disk the batch is still in the file and is sent after the restart. For this the
collector's telemetry runs at the level `detailed` while `selfTelemetry` is on; the metrics on port 8888 stay those of the normal level.

The counters do not pass through a destination or the queue on disk, so they arrive when the export is what fails, and they are not sent to a
destination. They start anew with every process.

With the queue in memory, what is waiting, and a send that the stop interrupts, is not delivered after the pod is replaced and isn't counted;
keep the queue on disk if a destination can be away.

krateo-observability 0.1.140 has an alert on it, `sre-export-records-not-delivered` ([alerts](alerts.md)): it compares the readings of one process and also
reads the log lines about a damaged queue file and a full volume. For an earlier version, `tests/fixtures/export-loss-alert.yaml` is an entry for
`defaultAlerts.extraAlerts`; take it out when you update. `sre-collector-export-copies-dropped` is another alert: it reads what the platform's collectors could not hand to this one.

### On the pod

This collector's own telemetry is on port **8888** (`/metrics`, Prometheus format, container port `metrics`; the Service
does not expose it, scrape the pod). The names are as that endpoint prints them (no `_total` suffix). `<k>` is
`log_records`, `metric_points` or `spans`.

| Metric | Alert when |
|---|---|
| `otelcol_exporter_send_failed_<k>` | its rate is above 0 for a few minutes: batches reached the retry limit or were refused for good. The label `exporter` names the destination (`otlp_http/<name>`, `otlp_grpc/<name>`). |
| `otelcol_exporter_enqueue_failed_<k>` | its rate is above 0: the queue (or, with the queue on disk, its volume) was full and data was dropped here. (The series appears with the first failure.) |
| `otelcol_exporter_queue_size` against `otelcol_exporter_queue_capacity` (batches; bytes with the queue on disk) | the ratio stays above ~0.8: the destination is slower than the input. |
| `otelcol_exporter_sent_<k>` | its rate is 0 while `otelcol_receiver_accepted_<k>` is not: nothing is leaving. |
| `otelcol_receiver_refused_<k>` | above 0: the memory limiter is refusing data. |
| `otelcol_processor_filter_logs_filtered`, `..._datapoints_filtered`, `..._spans_filtered` | informational: what the scope filter dropped. A sudden fall to 0 is also worth a look. |

## Example

```yaml
# values.yaml of otel-collector-export
destinations:
  - name: primary
    endpoint: https://otlp.example.com:4318
    headers:
      - name: Authorization
        secretKeyRef: {name: export-credentials, key: authorization}   # the Secret's value is "Bearer ..."
    tls:
      caSecretRef: {name: export-ca, key: ca.crt}                      # only if the server's CA is private
  - name: audit-archive
    endpoint: archive.example.com:4317
    protocol: grpc
    signals: [audit]
    tls:
      clientCertSecretRef: {name: export-mtls}                          # mutual TLS
scope:
  namespaces: [platform-system, "platform-.*"]       # a name, and a prefix pattern
  exclude:
    - {attribute: k8s.namespace.name, matches: "platform-sandbox.*"}   # carve a sub-range out of the prefix
    - {attribute: example.com/third-party}               # pods that carry a marker label never leave
  unscoped: false
networkPolicy:
  egress:
    - {cidr: 203.0.113.0/24, ports: [443]}
    - {cidr: 198.51.100.0/24, ports: [4317]}
```

and, in each sender chart, `opentelemetry-collector.config.exportCollector.endpoint: krateo-otel-export.krateo-system.svc:4317`
(the daemonset chart also takes `auditEndpoint: krateo-otel-export.krateo-system.svc:4319`).

## Why the chart does not wrap the upstream collector chart

The other collector charts wrap the upstream `opentelemetry-collector` chart. This one cannot: the pod's environment
(a variable per header, from a Secret), its Secret volumes (a CA and a client certificate per destination) and the
`checksum/config` annotation all derive from `destinations`, and a subchart can neither read its parent's values nor
take a computed `extraEnvs`. So it renders its own Deployment (a StatefulSet with the queue on disk), Service, ServiceAccount, ConfigMap and NetworkPolicy,
with the same image, port conventions and labels as its siblings.

## Load it was tested at
Tested for 50 minutes at about 120 log lines, 350 data points and 6 traces a second, with the three sender charts and a ClickHouse on kind: that is the load of about one node, not of a whole platform. Export collector memory: 56 MiB with a scope that lets nothing through, at most 123 MiB while queueing to a destination that does not exist. CPU was not measured.

## Tested by

- `tests/collector-export-render.py` (`helm template` only): every render-guard case with a control, the config shape,
  the scope filter, no credential in any ConfigMap, the NetworkPolicy, and `externalSecrets` (the ExternalSecrets rendered, each
  guard, a destination naming a key the item does not produce, and a render byte-identical to 0.1.2 with the list empty) and
  `scope.include` and `fields` (each guard with a control, the statements per allowed and removed thing, and a render byte-identical to 0.1.3 with both unset).
- `tests/export-fields-docker.py` (workflow `check-export`): a person's name planted in every place OTLP has for text (resource, scope, record, span, event,
  link, status, metric, data point of all five types, exemplar), read at the receiving end: with no rule everything arrives (the control that makes the rest
  mean something), with a minimal allow list only the allowed values and keys arrive, with every flag true only the allowed places, `scope.include` lets only the matching
  resource through and its decision attributes are gone afterwards.
- `tests/export-docker.py` (workflow `check-export`): the collector as rendered, in front of two stand-in receivers
  that need TLS (one a client certificate) and a header credential, made at run time. It proves delivery of all four
  signals, refusal of a missing or wrong credential, the scope both ways with a control in the same run (exact names, a prefix pattern, anchoring, a carve-out by namespace and one by a label attribute, for all four signals), audit by port
  only, the refusals, and a dead destination that costs the sender nothing.
- `tests/export-queue-storage-docker.py` (workflow `check-export`): the collector with its queue on disk, as rendered, counted record by record:
  replaced and killed while the destination is away (with the queue in memory as the control), what the files hold, a full queue, a full disk, a file
  damaged in five ways, and the option switched off and on again. A disk that hangs is not tested.
- `tests/export-loss-counters-docker.py` (workflow `check-export`): the counters of records not delivered on their way through the node collector (this version and 0.1.62)
  into a real ClickHouse, and the alert's query: quiet while records are delivered and after a restart with the queue on disk, firing when
  the retry time is over, the queue is full, the memory limit refuses, a damaged file is set aside, or the volume is full at a start.
