# krateo-llm-usage-writer

Turns the agentgateway's priced LLM access-log lines into per-owner usage records in showback, the
billing ledger a credit cap reads. Off by default (`enabled: false`). The contract, the identity, the
ClickHouse access and what is and is not in the ledger are in
[docs/llm-usage-writer.md](../../docs/llm-usage-writer.md).

## What it deploys (when `enabled`)

| object | purpose |
|---|---|
| `krateo-llm-usage-writer` ServiceAccount | the identity showback authorizes; its default token is not mounted |
| `…-scripts` ConfigMap | `ddl.sh` (the initContainer) and `run.sh` (the job) |
| `krateo-llm-usage-writer` CronJob | every 5 minutes (`concurrencyPolicy: Forbid`): one pass: the last 6 windows, then what showback does not have of one older block of 2 hours |

The pod mounts a projected token (audience `showback`, 3600 s) at `/var/run/secrets/showback/token`; the
script reads it again for every request. It runs on the ClickHouse client image, like
`krateo-portal-rollup`, and needs `krateo-observability` >= 0.1.100 (the users `llm_usage_writer` and `llm_usage_ddl`, their Secrets and the `llm_usage` database, and `llm_usage_ddl`'s read of `TraceId`, `SpanId` and `ScopeName`; declared in `Chart.yaml`). With `krateo-observability` >= 0.1.143 `llm_usage_ddl` may also read `Timestamp`, and from 0.4.1 the view is then bounded on it too; with an older one it is bounded on `TimestampTime` alone and a warn line says so. An initContainer creates the view as `llm_usage_ddl`.

## Values

| key | default | |
|---|---|---|
| `enabled` | `false` | nothing is rendered until true |
| `gateway.serviceNames` | `krateo-agent-gateway`, `krateo-agent-gateway-platform`, `krateo-gateway` | the gateways whose access-log rows are counted (`ServiceName IN (...)`): the internal (JWT) gateway, the public agent (API-key) one and the Gateway of the public LLM route (its records carry the key's tenant as `resourceId`); at least one, name characters only. The 0.1.x key `gateway.serviceName` is refused by the schema |
| `costSources` | `[]` | list of `{serviceName, scopeName, kind}`: the (ServiceName, ScopeName) pairs the view admits. Empty or unset, it is derived from `gateway.serviceNames` x the scopes `request` and `agentgateway.access` (the row set the view always had); set, it supersedes `gateway.serviceNames`. `kind` is `request` (default) or `interval` (a source that writes one record per interval of a session, priced or not: its priced records join the `llm_cost_usd` records and the render also posts `llm_live_session_seconds`, class `live`; see [Interval sources](../../docs/llm-usage-writer.md#interval-sources-kind-interval)). Names: name characters only |
| `showback.url` | `http://showback.krateo-system.svc:8080` | http or https, no trailing slash; with `showback.org` and `showback.audience`, non-empty when enabled (the render fails otherwise) |
| `showback.org` | `default` | the platform install's org |
| `showback.audience`, `showback.tokenExpirationSeconds` | `showback`, `3600` | projected token |
| `record.*` | `gateway`, blueprint `_gateway`, `llm_cost_usd`, `USD` | blueprint, metric and unit are fixed (the schema refuses any other value: showback's price list matches them exactly and never rates a different one); `source` may differ; target showback >= 0.4.0 |
| `schedule` | `*/5 * * * *` | |
| `lookbackWindows` | `6` | complete 5-minute windows re-sent on every pass |
| `catchUp.enabled` | `true` | every pass also compares one older block out of the last 17 with showback's sums and sends the records of an owner of which showback has less, until a window is 32 hours old. Needs a reader entry in showback, see [Catching up](#catching-up) |
| `catchUp.blockHours`, `catchUp.maxSumCalls` | `2`, `200` | the length of a block (a window is looked at until it is 16 times this old), and the most sums one pass asks for, one at a time |
| `batch.maxRecords`, `batch.maxBytes`, `batch.splitRequests` | `500`, `1048576`, `40` | the size of one request, and the most extra requests per part of a pass to find a record showback refuses. See [Requests and refused records](../../docs/llm-usage-writer.md#requests-and-refused-records) |
| `retry.*`, `requestTimeoutSeconds` | 5 tries, 2 s doubling to 30 s, 20 s | retryable failures of the current windows only; the older block gets one try per request |
| `concurrencyPolicy` | `Forbid` | the only value the schema accepts |
| `activeDeadlineSeconds` | `240` | the script itself uses at most 5/8 of it |
| `observed.enabled` | `false` | per-window gateway totals (`POST /v1/observed`) and a heartbeat per tenant (`POST /v1/heartbeat`) on every pass; renders a ClusterRole and binding (`get`, `list` on `namespaces`) and a second projected token. With it off the render is unchanged. See [Observed totals and heartbeats](#observed-totals-and-heartbeats) |
| `tenants.namespaceSelector`, `tenants.userLabel` | `krateo.io/tenant=true`, `krateo.io/tenant-user` | used only with `observed.enabled`: the namespaces that are tenants and the label whose value names the tenant |
| `image`, `resources` | the ClickHouse client of `krateo-portal-rollup` | |

`helm unittest charts/krateo-llm-usage-writer` runs the render and schema tests;
`python3 tests/llm-usage-writer-docker.py .` runs the script against a real ClickHouse and a fake showback.

## Catching up

Windows that did not reach showback during a disturbance are found by asking showback for its sums (`GET /v1/usage/sum`). It answers only an account that
its value `auth.readers` names, so add this entry there:

```yaml
auth:
  readers:
    # ... the entries that are already there ...
    - user: system:serviceaccount:<namespace of this chart>:krateo-llm-usage-writer
      metrics: [llm_cost_usd, llm_live_session_seconds]
```

`auth.readers` is a list, and Helm replaces a list as a whole: ADD the entry to those already there, or the other readers lose their right. Without
the entry the writer sends only the current windows and says so in its log (`catch-up is off: showback does not let this account read its sums`).
How it works and what to know before changing `showback.org` or `record.source`: [Older windows](../../docs/llm-usage-writer.md#older-windows).

## Unpriced lines

A line with model tokens (`tokens_in` or `gen_ai.usage.input_tokens` > 0) and a `cost_usd` of 0 or none means the model was
not priced (a model outside the gateway's cost catalog prices at 0 with no error); it is not a free call. The view lets a
line through when it has a cost or tokens, so the job sees both forms. It counts them per window, logs a `warn` line
`unpriced` (reason "cost_usd 0 means the model was not priced") and never posts them. A 0 cost with no tokens is a request
refused before any model (a 403): not a model call, not posted, not warned, counted as `not_model_call_lines` in the
summary. A cost that is text, negative or not finite is logged apart as `unusable cost`.

## One call, one count

The view also exposes `TraceId` and `SpanId`. Rows with the same non-empty pair count once (an at-least-once OTLP
export retry cannot bill a call twice); a row with an empty `TraceId` or `SpanId` is never merged with another. Dropped
duplicates are logged per window as `duplicate lines` (reason "same TraceId and SpanId").

## Observed totals and heartbeats

With `observed.enabled: true`, after the `/v1/usage` POST (unchanged) each pass also sends, over the same complete windows
and the same re-send, per-window gateway totals alongside the attributed records to `POST /v1/observed`: per (owner, window),
only where there is data, `llm_cost_usd` (USD; the sum over all priced lines, attributed or not, with the records' validity
rule and `TraceId`/`SpanId` dedupe) and `llm_unpriced_requests` (request; lines with model tokens and no usable price). An
owner-less line is tenant `_unknown`. Then one pass heartbeat per tenant to `POST /v1/heartbeat`: `ok` only when `/v1/usage`
(or nothing to send) and `/v1/observed` both answered 2xx, `unreachable` (with a detail naming the failed call) when one did not or when ClickHouse could
not be read; `observed_at` is the end of the newest complete window. After a 401 or 403 nothing more is sent. Tenants are the
namespaces matching `tenants.namespaceSelector`, named by `tenants.userLabel`, plus `_unknown`. Details in
[docs/llm-usage-writer.md](../../docs/llm-usage-writer.md).

## ClickHouse over TLS

`clickhouse.tls` (default `enabled: false`; the render is then exactly what it was without it). When enabled, the jobs of this chart connect to `clickhouse.tls.port` (9440) instead of `clickhouse.port`,
with `secure` on and the CA from the ConfigMap `clickhouse.tls.caConfigMap.name` (key `ca.crt`, in the release's namespace) mounted at `clickhouse.tls.mountPath`. The chart renders a client config
(`/etc/clickhouse-client/config.xml`) that is secure, `verificationMode: strict` and trusts no other CA; the scripts are not changed, they already pass `--port "$CH_PORT"`. The server's certificate must come from that CA; its name is not checked by clickhouse-client (measured, also with strict), so any server of that CA is accepted.
An enabled switch with no CA name is refused at render. The server must listen on the encrypted port first (the platform chart's ClickHouse settings.tls).
