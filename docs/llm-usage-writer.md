---
type: Configuration
title: LLM usage writer — the gateway's priced requests as per-owner usage records in showback
description: Contract, identity, ClickHouse access and limits of krateo-llm-usage-writer, which turns the agentgateway's priced access-log lines into 5-minute usage records per owner in the billing ledger.
resource: oci://ghcr.io/krateo-platformops/charts/krateo-llm-usage-writer
tags: [llm, usage, showback, billing, clickhouse, agentgateway]
timestamp: 2026-12-05T00:00:00Z
---

# LLM usage writer

`krateo-llm-usage-writer` reads the agentgateway's access-log lines that carry a price and writes one usage
record per owner and 5-minute window to showback (`POST /v1/usage`), the billing ledger a credit cap reads.
It is off by default (`enabled: false`), needs `krateo-observability` >= 0.1.83 and targets showback >= 0.4.0.

## Contract

Source: `default.otel_logs`, the lines of the cost sources (`costSources`, a list of `(serviceName, scopeName, kind)`; when it is empty, derived from `gateway.serviceNames` x the scopes `request` and `agentgateway.access`; see the view below), that is by default the lines whose `ServiceName` is one of the gateways in `gateway.serviceNames`, by default `krateo-agent-gateway` (internal, JWT), `krateo-agent-gateway-platform` (public agent door, API key) and `krateo-gateway` (the Gateway that serves the PUBLIC LLM route in attach mode). agentgateway's `ServiceName` is the name of the Gateway that served the call, so spend through each door appears under its own name. Who pays is still decided by `LogAttributes['owner']`, and on every gateway owner and tenant come only from the client API key's metadata: a JWT call has owner `''`, stays unattributable and is never posted. These access-log fields are
used, all arrive as strings in `LogAttributes`:

| field | meaning |
|---|---|
| `cost_usd` | the request's cost, priced only when the gateway's model catalog is on; a line without it is not priced and is not read |
| `owner` | the API key's owner, the tenant user; added by the gateway policies next to the existing `tenant` field with the expression `has(apiKey.owner) ? apiKey.owner : ""` |
| `tenant` | the API key's tenant, the instance name; empty on the agent gateways and on JWT calls |
| `cost_status` | `priced`, `unpriced` or `missing`; absent on an older proxy |

A cost is usable when `toFloat64OrNull` gives a finite number greater than 0. A cost of 0 or none on a line that has model
tokens (`tokens_in`, the chart's own access-log field, or `gen_ai.usage.input_tokens`, greater than 0) means the model was
not priced (the gateway prices a model outside its cost catalog at 0 with no error), never a free call: it is counted per
window as `unpriced` in the log (a `warn` line, reason "cost_usd 0 means the model was not priced") and never posted. A 0
or no cost on a line WITHOUT tokens is not a model call (a request refused before any model, such as a 403, carries
`cost_usd` "0" as a true zero): it is not posted and not warned, and is counted as `not_model_call_lines` in the summary.
A line with model tokens whose `cost_status` is `unpriced` or `missing` is unpriced in the same way, whatever its `cost_usd` says (the gateway leaves `cost_usd` out when it could not price): counted and logged as `unpriced` (the line also carries `cost_status_unpriced` and `cost_status_missing`) and never posted. A line with `cost_status` `priced` and a cost greater than 0 posts as before, and a line with no `cost_status` keeps the rule above. Anything else (text, `nan`, a negative) is counted as `unusable cost` and never summed. The view lets a line through when it
has a `cost_usd` or a token attribute, so an unpriced line with no cost at all is visible to the job.

Each gateway call counts once. The view exposes `TraceId` and `SpanId`, and rows with the same non-empty pair count once per
read range (the earliest), so an at-least-once OTLP export retry cannot bill a call twice; a row with an empty `TraceId` or
`SpanId` is never merged with another. Dropped rows are logged per window as `duplicate lines` (reason "same TraceId and
SpanId") and totalled as `duplicate_lines` in `posted`. The initContainer runs `CREATE OR REPLACE VIEW` (the DDL user holds `DROP VIEW` on `llm_usage.*` and nowhere else), so a view made by chart 0.1.0 is replaced by the next pass with no manual step.

One record per (owner, tenant, 5-minute window), all of a pass in one JSON array. A public-route record carries the line's tenant as `resourceId`; an agent-gateway record has no tenant and leaves the field out:

```json
[{"org":"default","tenant":"alice","blueprint":"_gateway","metric":"llm_cost_usd","quantity":0.35,"unit":"USD","windowStart":"2026-12-05T10:00:00Z","windowEnd":"2026-12-05T10:05:00Z","source":"gateway"},
 {"org":"default","tenant":"acme-user","blueprint":"_gateway","resourceId":"acme","metric":"llm_cost_usd","quantity":0.002,"unit":"USD","windowStart":"2026-12-05T10:00:00Z","windowEnd":"2026-12-05T10:05:00Z","source":"gateway"}]
```

- `tenant` is the owner value (the ledger key, unchanged); `resourceId` is the line's tenant, so one owner's spend on two instances is two records. The field is omitted when the tenant is empty: showback derives the id from an omitted and an empty `resourceId` identically, so omitting keeps every agent-gateway record exactly what it was. `quantity` is the sum of `cost_usd` over the owner's usable lines in the window
  (rounded to 12 decimals); windows are 5-minute UTC boundaries.
- There is **no `recordId`**: showback >= 0.4.0 derives it from (source, org, tenant, blueprint, resourceId, metric,
  windowStart), so sending a window again replaces its record, per (owner, tenant, window). Under 0.3.0 the derived id leaves the source out.
- `blueprint` is `_gateway`, `metric` is `llm_cost_usd` and `unit` is `USD`: all three are fixed by the chart's schema (an override fails the render), because showback's price list (`gateway-llm-v1`) matches them exactly and never rates a record with another value. (`record.blueprint`, never empty: showback refuses an empty one and reserves names that start
  with `_`; `_platform` and `_unattributed` are taken). `org` is `showback.org`, default `default`, the platform install's org.
- **`showback.url`, `showback.org` and `showback.audience` must be non-empty when `enabled` is true** (0.3.2). The schema carries no conditional (a custom resource is sparse, so `{enabled: true}` alone must stay valid and take the defaults); it checks only the url's shape (http or https, no trailing slash, the empty string allowed). A render guard (`templates/guards.yaml`) fails an enabled render whose url, org or audience is empty, naming the key.
- The field names are showback's (`internal/store/types.go`, which rejects a field it does not know).

Schedule: every 5 minutes, `concurrencyPolicy: Forbid`. Every pass sends the last `lookbackWindows` (6) COMPLETE
windows, the newest ending at now floored to 5 minutes, so a line that arrives late corrects its window.

## Owner-less lines

A priced line whose `owner` is empty or missing is never posted. Each pass counts them per window and logs one
JSON line per window with any, `{"level":"warn","msg":"unattributable","window_start":…,"lines":N,"cost_usd":X}`,
and the totals in the final `posted` line (`unattributable_lines`). The Pod's stdout is collected like any other
Pod's, so the lines are searchable in ClickStack by `Body.msg`. Their cost is in no ledger row: until the gateway
policies emit `owner`, every priced line is unattributable.

## Identity and errors

Namespace `krateo-system`, ServiceAccount `krateo-llm-usage-writer`, whose default token is not mounted. The
Pod holds one projected token, audience `showback`, `expirationSeconds: 3600`, at
`/var/run/secrets/showback/token`, and the script reads the file again for **every request** (the kubelet
rewrites it before it expires). showback must list the ServiceAccount as a writer for source `gateway`.

| answer | what the run does | exit |
|---|---|---|
| 2xx | done | 0 |
| 401, 403 | permanent: logged, not retried | 2 |
| any other 4xx except 408 and 429 | permanent: logged, not retried | 3 |
| 5xx, 408, 429, no answer, unreadable token | retried with a doubling delay (2 s, capped at 30 s), 5 tries | 1 when they run out |
| ClickHouse error, or the view is missing | logged | 4 |

A failed Job is the signal: nothing here swallows an error. No credential is ever logged.

## ClickHouse access

Two ClickHouse users, both created by `krateo-observability` like the others (Secrets `clickhouse-llm-usage-writer-credentials`
and `clickhouse-llm-usage-ddl-credentials`, keys `username` and `password`), each with ONE grant statement (users.d reads
only the first item; the test checks `SHOW GRANTS` of both):

| user | profile | grant |
|---|---|---|
| `llm_usage_writer` (reads the view, posts) | read-only `batch_reader` | `GRANT SELECT ON llm_usage.gateway_cost` |
| `llm_usage_ddl` (creates the view, nothing else) | `default` | `GRANT CREATE VIEW, DROP VIEW ON llm_usage.*, SELECT(TimestampTime, ServiceName, ScopeName, LogAttributes, TraceId, SpanId) ON default.otel_logs` |

The writer has no grant on `otel_logs`. The CronJob's pod runs an initContainer, `ensure-view`, as `llm_usage_ddl` (its
Secret is mounted in that container alone; the main container has the reader's only):

```sql
CREATE OR REPLACE VIEW llm_usage.gateway_cost DEFINER = CURRENT_USER SQL SECURITY DEFINER AS
SELECT TimestampTime, LogAttributes['owner'] AS owner, LogAttributes['tenant'] AS tenant, LogAttributes['cost_usd'] AS cost_usd,
       LogAttributes['cost_status'] AS cost_status,
       if(LogAttributes['tokens_in'] != '', LogAttributes['tokens_in'], LogAttributes['gen_ai.usage.input_tokens']) AS input_tokens,
       TraceId, SpanId,
       if(<interval sources>, LogAttributes['interval_seconds'], '') AS interval_seconds,
       if(<interval sources>, LogAttributes['final'], '') AS final,
       if(<interval sources>, LogAttributes['seq'], '') AS seq,
       if(<interval sources>, LogAttributes['session_id'], '') AS session_id,
       if(<interval sources>, 'interval', 'request') AS kind
FROM default.otel_logs
WHERE (<request sources>) AND (LogAttributes['cost_usd'] != '' OR LogAttributes['tokens_in'] != '' OR LogAttributes['gen_ai.usage.input_tokens'] != '')
   OR (<interval sources>)      -- only when there is an interval source
SETTINGS optimize_functions_to_subcolumns = 0
```

`<request sources>` and `<interval sources>` are ORs of `(ServiceName = '…' AND ScopeName = '…')` pairs, one per entry of the values
list `costSources`, by `kind` (`request`, the default, or `interval`; `0` when a kind has no entry). With `costSources` empty or unset
the request pairs are `gateway.serviceNames` x the two scopes (`request`, `agentgateway.access`), which is exactly the row set the view
had before the list existed (`ServiceName IN (…) AND ScopeName IN ('request', 'agentgateway.access')`); when it is set it supersedes
`gateway.serviceNames`. Both names are limited by the schema to name characters and are written as escaped string literals. The
columns after `SpanId` were appended in chart 0.3.0; the existing ones keep their names and order.

### Interval sources (`kind: interval`)

An interval source is one that writes one OTel log record per 60 seconds for each open session, plus a final record (for example
service `krateo-llm-relay`, scope `krateo.llm.relay`; the chart hard-codes neither). All `LogAttributes` are strings: `tenant`,
`owner`, `plan`, `route`, `provider`, `model`, `session_id`, `seq`, `interval_start` (RFC 3339, ms), `interval_seconds` (decimal
seconds), `cost_usd` (absent when unpriced, otherwise a decimal of at most 8 places), `cost_status` (`priced` or `unpriced`, on every
record), `final` (`true` or `false`) and, on the final record only, `close_reason`. `TraceId` is per session and `SpanId` unique per
record, deterministic, so an exporter retry repeats the same ids; the record's timestamp is the end of its interval. The view admits
these rows without a cost or tokens, and exposes `interval_seconds`, `final`, `session_id`, `seq` and `kind` (empty, and `request`, for every
other row). In the writer:

- A priced interval record is a priced line: it passes the same validity rule, the same `TraceId` + `SpanId` dedupe and the same
  owner / tenant / window grouping, and is summed into the `llm_cost_usd` records (and, with `observed.enabled`, the observed
  `llm_cost_usd` totals). Nothing in that path knows about intervals.
- New metric in `/v1/usage`: `llm_live_session_seconds`, unit `s`, `class: "live"`, per (owner, instance, window), the sum of
  `interval_seconds` of the interval source's records (priced or not; a usable length only, finite and > 0), deduped by `TraceId` +
  `SpanId`; the record's `source` is the writer's `record.source`. Only these records carry `class`, so every other record, and
  every record id, is unchanged; the metric is only queried when the render has an interval source. They follow the cost records in the batch.
- With `observed.enabled`, an unpriced interval record counts toward `llm_unpriced_requests` once per SESSION: only the first
  record (`seq = '0'`, `cost_status = 'unpriced'`) counts, in the window of that record, not each interval. The first record is
  the interval record at 60 s, or the final record itself for a shorter session, and it is the one a crash of the source cannot
  lose, so a session whose final record is missing still counts once. Nothing counts on `final`. The unpriced interval records are neither
  counted as "not a model call".
- Rows of request sources are judged as before.

Only OTLP access-log rows can bill. The ScopeName condition is the guard: agentgateway names the scope of its access log `request`
(before 1.6) or `agentgateway.access` (1.6 and later), and the host collector's `logs/gateway` pipeline admits an OTLP log record
only under one of those two scopes with a `gateway` attribute, so every row that was ever billed has one. A tenant child runs its own
gateway under the same service name, and the node collectors ship its stdout into `otel_logs` as well: that row has the same
`ServiceName`, from a tenant namespace, but no instrumentation scope, so it is never in the view, whatever it says in its
attributes. The scope is not a defence against someone who can send OTLP to the host collector and write the scope themselves;
that path is closed by network policy, not by this view.

The setting is needed: with it on, ClickHouse reads `LogAttributes['owner']` as a subcolumn, which the column-level grant on `LogAttributes` does not cover. `tenant` and `cost_status` are read the same way, so the grant is unchanged.

so the writer sees six columns of the gateway's priced lines and nothing else; the view reads with its definer's rights,
and the definer is the dedicated `llm_usage_ddl`, not `default`. The `llm_usage` database is created at ClickHouse start
(the schema Job of krateo-observability 0.1.99, like `cmp`); the view is not, so nothing depends on ClickHouse's start order. While
`otel_logs` does not exist yet (the collectors create it), `ensure-view` logs `otel_logs does not exist yet` as one JSON
line and exits non-zero; the Job fails and the next scheduled pass tries again. Every pass runs `CREATE OR REPLACE VIEW`
(the DDL user holds `DROP VIEW` on `llm_usage.*` and nowhere else), so a changed `gateway.serviceNames` or `costSources` takes effect on
the next pass with no operator step.

No row policy is added and no other user's grants or view of `otel_logs` change: `tests/llm-usage-writer-docker.py`
takes every pre-existing user's `count()` of `otel_logs` and `SHOW GRANTS` before and after the view exists and holds
them equal, and checks both new users are refused (`ACCESS_DENIED`) on everything but their grant.

`krateo-observability` 0.1.83 still rolls ClickHouse once: it adds two `containerTemplate.env` variables (the password
hashes of the two users) and one schema step (the database).

## Per-window gateway totals and per-tenant heartbeats (`observed.enabled`)

Off by default; with it off the chart renders exactly as before. When on, each pass does two more things after the
`/v1/usage` POST (which is unchanged: same records, ids and fields), reading the same view, the same complete 5-minute
windows and the same `lookbackWindows` re-send, so a window's `window_end` is identical every time it is sent.

1. **Totals alongside the attributed records**: `POST <showback.url>/v1/observed` with `{"rows":[…]}`, each row
   `{"feed":"llm","tenant":T,"metric":M,"window_start":…,"window_end":…,"quantity":Q,"unit":U}`, per (owner, window) and only
   where there is data:
   - `llm_cost_usd` (`USD`): the sum of the cost of **all** the gateways' priced lines, attributed or not. The same validity
     rule and the same `TraceId`+`SpanId` dedupe as the records (`NOT d AND c IS NOT NULL AND isFinite(c) AND c > 0 AND NOT
     (tokens AND cost_status IN ('unpriced','missing'))`), rounded to 12 decimals like the records.
   - `llm_unpriced_requests` (`request`): the count of lines with model tokens and no usable price (the lines the pass logs
     as `unpriced`: tokens > 0 and a cost of 0 or none, or a `cost_status` of `unpriced` or `missing`), deduped the same way.
   - An owner-less line is tenant `_unknown`. The rows are sent even when `/v1/usage` had nothing to send.
2. **A heartbeat per tenant**: `POST <showback.url>/v1/heartbeat` once per tenant, after the two POSTs,
   `{"feed":"llm","tenant":T,"observed_at":…,"status":S}` (plus `"detail"` when the status is not `ok`). The tenants are the
   namespaces matching the label selector `tenants.namespaceSelector` (default `krateo.io/tenant=true`), each named by the
   value of its label `tenants.userLabel` (default `krateo.io/tenant-user`), plus `_unknown`; a tenant with no usage is
   still reported. `observed_at` is the end of the newest complete window the pass read (data time, not the wall clock).
   - `ok` only when `/v1/usage` (or nothing to send) and `/v1/observed` both answered 2xx in this pass.
   - `unreachable`, with a detail naming the failed call (`POST /v1/usage` or `POST /v1/observed`), when one of them failed after its retries. showback accepts only `ok`, `unreachable`, `unauthorized`, `forbidden_kind`, `no_credential` and `never_observed`; the pass uses the first two.
   - `unreachable` with its own detail when ClickHouse could not be read; no observed rows are sent then.
   - No heartbeat at all after a 401 or 403 from showback (the identity is refused; an error line is logged).
   - If the namespace list cannot be read, a warning is logged and only `_unknown` is reported.

The tenant list is read from the Kubernetes API with the ServiceAccount, so the chart renders a ClusterRole and
ClusterRoleBinding (`get`, `list` on `namespaces`) only when `observed.enabled`, and mounts a second projected volume with
the standard in-cluster layout: a token with the API's own audience, the `kube-root-ca.crt` ConfigMap's `ca.crt` and the
namespace (the showback token is never sent to the API, nor the API token to showback). The list is read inside the
existing image by `clickhouse local` with the `url()` table function: the server certificate is verified against `ca.crt`
(`verificationMode` strict, no other CA is trusted), the selector is URL-encoded, and the tenant is
`JSONExtractString(item, 'metadata', 'labels', <userLabel>)` of each item. The token, the API base, the selector and the label
are typed query parameters; ClickHouse masks the `Authorization` header in its own error messages, and the script logs only the
error code, its name and the HTTP status of a failed read, never ClickHouse's text. A failed read (including a certificate that
does not verify) never stops the pass: `/v1/usage` has already been posted, and only the `_unknown` heartbeat is sent.

Log lines in the pass's existing structured style: `observed rows sent` (rows, window range), `no observed rows`,
`heartbeats sent` (count, failed, status, observed_at), and `warn`/`error` lines for retries, a failed list or a refused
token. A failure on the observed side makes the pass exit non-zero like a usage failure (1 retries exhausted, 2 refused
token, 3 refused rows, 4 ClickHouse).

## What is not in the ledger

- **Spend before the writer** is not there: the writer sends the last 30 minutes on every pass and never
  backfills. `otel_logs` keeps 7 days, so a one-off backfill of that period is possible with `lookbackWindows`
  raised for one run (up to 288, a day), but nothing older than the table's retention exists to read.
- Lines without `owner` (above), and lines the gateway did not price (0 or no `cost_usd` with model tokens): logged as `unpriced`, never posted.
- A line that arrives later than `lookbackWindows` windows after its window is not corrected.
- Anything the collectors dropped before it reached `otel_logs`.

## Tests

`helm unittest charts/krateo-llm-usage-writer` (render and schema: disabled by default, the ServiceAccount, the
projected token volume and the CronJob when enabled, `showback.url` required when enabled) and
`python3 tests/llm-usage-writer-docker.py .` (Docker: ClickHouse 26.10.3.7 with the rendered users, the chart's
own script and client image, and a fake showback that refuses what showback 0.3.0 refuses). Both run in
`.github/workflows/check-llm-usage-writer.yaml`.
