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
| `krateo-llm-usage-writer` CronJob | every 5 minutes (`concurrencyPolicy: Forbid`): one pass, one POST |

The pod mounts a projected token (audience `showback`, 3600 s) at `/var/run/secrets/showback/token`; the
script reads it again for every request. It runs on the ClickHouse client image, like
`krateo-portal-rollup`, and needs `krateo-observability` >= 0.1.83 (the users `llm_usage_writer` and `llm_usage_ddl`, their Secrets and the `llm_usage` database; declared in `Chart.yaml`). An initContainer creates the view as `llm_usage_ddl`.

## Values

| key | default | |
|---|---|---|
| `enabled` | `false` | nothing is rendered until true |
| `showback.url` | `http://showback.krateo-system.svc:8080` | required when enabled, no trailing slash |
| `showback.org` | `default` | the platform install's org |
| `showback.audience`, `showback.tokenExpirationSeconds` | `showback`, `3600` | projected token |
| `record.*` | `gateway`, blueprint `_gateway`, `llm_cost_usd`, `USD` | the record's fixed fields; target showback >= 0.4.0 |
| `schedule` | `*/5 * * * *` | |
| `lookbackWindows` | `6` | complete 5-minute windows re-sent on every pass |
| `retry.*`, `requestTimeoutSeconds` | 5 tries, 2 s doubling to 30 s, 20 s | retryable failures only |
| `image`, `resources` | the ClickHouse client of `krateo-portal-rollup` | |

`helm unittest charts/krateo-llm-usage-writer` runs the render and schema tests;
`python3 tests/llm-usage-writer-docker.py .` runs the script against a real ClickHouse and a fake showback.
