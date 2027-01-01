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

One record per (owner, tenant, 5-minute window), in JSON arrays (see [Requests and refused records](#requests-and-refused-records)). A public-route record carries the line's tenant as `resourceId`; an agent-gateway record has no tenant and leaves the field out:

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
windows, the newest ending at now floored to 5 minutes, so a line that arrives late corrects its window. Then it looks at one
older block and sends what showback does not have of it. The script uses at most 5/8 of `activeDeadlineSeconds` (150 of 240 seconds) and starts no request that no longer
fits; the current windows go first.

## Older windows

After the current windows every pass looks at ONE block of 2 hours (`catchUp.blockHours`; fixed UTC blocks) out of the last 17, a different one each
time: the block whose number leaves the same remainder by 17 as the number of the pass. On the default schedule every block has its turn about every
85 minutes, so a window is looked at again until it is 32 hours old. The writer keeps no state for this.

**showback is asked first, and only a difference is sent.** showback writes a record that is sent again as a new row, changed or not. So for each owner and
metric of the block the pass asks for the sum showback has (`GET /v1/usage/sum`, by window start, for the writer's `source`) and compares it with what it
would send. The number of records is compared exactly. The quantity may differ by 1e-11 of itself: both sides add the same floating-point numbers in another
order, which moves the last digits by at most about n x 1.1e-16 on each side for n records, so this covers more than 40,000 records of one owner in one block and no real cost.

| showback has | the pass |
|---|---|
| the same | sends nothing of this owner |
| fewer records or a smaller quantity (200 with 0 records: nothing is there) | sends all records of this owner and metric in the block; those that are there replace themselves |
| more records or a larger quantity (lines of the source expired or were deleted) | sends nothing, also when something else is missing; one warn line for the block, `showback has more than the log: not sent`, with the number of sums and no name |
| an answer other than a 200 that can be read (400, 401, 409, 5xx, none) | does not know, sends nothing because of it, and logs `usage not accepted` with the reason `sums not readable` |
| 403 or 404 | catching up is off for this metric, see below |

It follows that windows that did not reach showback during a disturbance arrive within about 85 minutes after its end, if it was not longer than a day; a
line that arrives late corrects its window for 32 hours; and in normal operation no row of an older window is written. One line per pass tells what was
found: `older windows compared` (`sums`, `equal`, `to_send`, `more`, `unknown`, `not_asked`).

**The right to read.** showback answers only an account named in its value `auth.readers`:

```yaml
- user: system:serviceaccount:<namespace of this chart>:krateo-llm-usage-writer
  metrics: [llm_cost_usd, llm_live_session_seconds]
```

`auth.readers` is a list and is replaced as a whole: ADD the entry to those already there. Without it (403), or with a showback that has no such call
(404), the pass sends only the current windows and its exit code does not change. The warn line `catch-up is off: showback does not let this account read its
sums` (with `metric` and `http_status`) is written at most once an hour, by the pass whose newest window ends on the hour; a schedule that has no such pass shows
it only as `not_asked` in `older windows compared`.

**The limit.** One question at a time, at most `catchUp.maxSumCalls` (200) per pass, and none that no longer fits in the time. When a block has more sums than
that, each turn of the block starts at another place of the list: the start moves by the golden ratio, calculated from the clock, so the starts spread evenly and no
owner is always left out. With K sums per pass and N in the block each has its turn within about 2 N / K turns, and a block has about 22 turns; so 200 a pass is
enough for about 2000 owners with usage in the same 2 hours. After a disturbance of a whole day the oldest windows have only 8 hours, 5 turns, left: there it is enough for about 500. Until every
sum of the block was asked in one pass, the block gets no `usage accepted` line.

**What to know**

- **Turning the writer on, or updating it from a version before 0.4.0,** also sends the windows of the last 32 hours that `otel_logs` holds and showback does not have.
- **`showback.org` and `record.source` are part of a record's identity.** After a change of one of them the windows of the last 32 hours are sent under the new one and stay under the
  old one: they are there twice. Set `catchUp.enabled: false` for the change, and leave it so for 34 hours.
- **One org per showback.** The sum cannot be asked for one org: it covers all orgs with this owner's name and source. With several in one showback a gap can stay hidden, or showback seems to have
  more. Catching up needs one org per showback, or owner names that differ between the orgs.
- **Deleting a person's rows in showback:** delete the lines in the source log (`otel_logs`) first, or wait until they are 34 hours old. Otherwise the writer finds them missing and sends them again.
- **A record that showback refuses** stays missing there, so the records of its owner in that block are sent at each turn, for up to 32 hours.
- With `observed.enabled` the block's totals are sent only in a pass that also sent records of it.

`catchUp.enabled: false` leaves only the current windows. A Job started by hand can run at the same time as a scheduled one;
that costs requests and changes no figure.

## Requests and refused records

The records go in requests of at most `batch.maxRecords` (500) records and `batch.maxBytes` (1 MiB), one after the other.
showback takes at most 32 MiB and checks every record of a request before it stores any, so one record it does not accept refuses the whole
request (400). The writer then halves the request until that record is alone: all the others go through, and the record is
logged as `usage record refused`. `batch.splitRequests` (40) bounds the extra requests, separately for the current windows and for the older
block; one refused record in 500 takes about 18. When nothing at all is accepted, no single record is at fault: the pass logs `usage not accepted`
and no `usage record refused`. A refused record is sent again on every turn of its window, so it has one line each time. In the older
block a refused record can be the only one that is sent; it is named as refused when showback took records in the current windows, or, when those held none, agrees on another sum.

All records carry the same `source` (`record.source`), so a 403 is about the account or that source, never about one record: it is not halved.

Three log lines are fixed, for alerts. None names an owner or a tenant:

| `msg` | meaning | fields |
|---|---|---|
| `usage accepted` | everything of this part is in showback, except the `refused` records; for an older block every sum was compared, and `records` is what had to be sent (0 when it agreed) | `part`, `window_start`, `window_end`, `records`, `requests`, `refused` |
| `usage not accepted` | at least one record of this part was not taken, or it is not known whether showback has it; its windows are sent again on their next turn | `part`, `window_start`, `window_end`, `http_status`, `reason`, `records`, `accepted` |
| `usage record refused` | one record, alone in its request, was refused | `part`, `window_start`, `metric`, `http_status`, `reason` |

`part` is `current` or `older`. The reasons of `usage not accepted`: `account refused` (401, 403), `no answer or a server error`, `no time left`,
`every record refused`, `too many records refused` (more than `batch.splitRequests` could tell apart), `request refused` (another 4xx),
`sums not readable` (only `older`) and `clickhouse`. Those of `usage record refused`: `record not valid` (400) and `record too large` (413); showback's own log has the rest.
A part with nothing to send writes none of the three. While ClickHouse cannot be reached the line with `clickhouse` waits in the
pod's log and reaches `otel_logs` when ClickHouse is back.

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
rewrites it before it expires). showback must list the ServiceAccount as a writer for source `gateway`, and as a reader for [older windows](#older-windows).

| answer | what the run does | exit |
|---|---|---|
| 2xx | done | 0 |
| 401, 403 | logged, not retried, not halved | 2 |
| 400, 413 | the request is halved until the refused record is alone | 3 when a record stays refused |
| any other 4xx except 408 and 429 | logged, not retried | 3 |
| 5xx, 408, 429, no answer, unreadable token | retried with a doubling delay (2 s, capped at 30 s), 5 tries | 1 when they or the time run out |
| ClickHouse error, or the view is missing | logged | 4 |

The exit code tells about the current windows (and the observed side). The older block gets one try per request, is left out when
the current windows were stopped by the account, a missing answer or the time, and tells by its log lines only. So a refused
record makes the Jobs exit 3 while its window is a current one, about 30 minutes; after that the lines tell. No credential is ever logged.

## ClickHouse access

Two ClickHouse users, both created by `krateo-observability` like the others (Secrets `clickhouse-llm-usage-writer-credentials`
and `clickhouse-llm-usage-ddl-credentials`, keys `username` and `password`), each with ONE grant statement (users.d reads
only the first item; the test checks `SHOW GRANTS` of both):

| user | profile | grant |
|---|---|---|
| `llm_usage_writer` (reads the view, posts) | read-only `batch_reader` | `GRANT SELECT ON llm_usage.gateway_cost` |
| `llm_usage_ddl` (creates the view, nothing else) | `default` | `GRANT CREATE VIEW, DROP VIEW ON llm_usage.*, SELECT(Timestamp, TimestampTime, ServiceName, ScopeName, LogAttributes, TraceId, SpanId) ON default.otel_logs` |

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
WHERE TimestampTime >= toDateTime({start:UInt32}) AND TimestampTime < toDateTime({end:UInt32})
  AND Timestamp >= toDateTime64({start:UInt32}, 9) AND Timestamp < toDateTime64({end:UInt32}, 9)
  AND ((<request sources>) AND (LogAttributes['cost_usd'] != '' OR LogAttributes['tokens_in'] != '' OR LogAttributes['gen_ai.usage.input_tokens'] != '')
       OR (<interval sources>))      -- only when there is an interval source
SETTINGS optimize_functions_to_subcolumns = 0
```

**The view takes the read range** (0.4.1): `SELECT ... FROM llm_usage.gateway_cost(start = <unix seconds>, end = <unix seconds>)`; without the
two parameters it can not be read. ClickHouse runs a view with `SQL SECURITY DEFINER` sealed: a condition of the query that reads it is
applied to the view's rows and skips no data. Until 0.4.0 the range was such a condition, so a read went through the gateway's lines of the
whole retention time. Now the view itself holds the bounds.

**Both time columns.** `otel_logs` exists in two forms, partitioned and ordered by `TimestampTime` or by `Timestamp`, and a read skips
data best on the one the table uses. The view is bounded on both; `TimestampTime` is `Timestamp` cut to the second, so the
records are the same. `llm_usage_ddl` may read `Timestamp` from `krateo-observability` 0.1.143 on. Before it, ClickHouse refuses that
view: the initContainer creates it bounded on `TimestampTime` alone and logs the warn line `the view is not bounded on Timestamp: ...`.
The first pass after the upgrade of `krateo-observability` replaces the view.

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
   - The older block's totals are sent too when records of it were sent, with one try; a failure there is only logged. The heartbeats tell about the current windows.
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

- **Spend more than 32 hours before the writer was turned on** is not there: see [Older windows](#older-windows).
  `otel_logs` keeps 7 days, and nothing older than the table's retention exists to read.
- Lines without `owner` (above), and lines the gateway did not price (0 or no `cost_usd` with model tokens): logged as `unpriced`, never posted.
- A line that arrives more than 32 hours after its window is not counted (with `catchUp.enabled: false`, more than
  `lookbackWindows` windows after it).
- Anything the collectors dropped before it reached `otel_logs`.

## Tests

`helm unittest charts/krateo-llm-usage-writer` (render and schema: disabled by default, the ServiceAccount, the
projected token volume and the CronJob when enabled, `showback.url` required when enabled) and
`python3 tests/llm-usage-writer-docker.py .` (Docker: ClickHouse 26.10.3.7 with the rendered users, the chart's
own script and client image, and a fake showback that refuses what showback 0.3.0 refuses) and
`python3 tests/llm-usage-writer-catchup-docker.py .` (Docker: disturbances of 2 and 23 hours, refused records, passes that are stopped halfway,
the time limit, the comparison with showback's sums; each with a control that must come out differently). All run in
`.github/workflows/check-llm-usage-writer.yaml`.
