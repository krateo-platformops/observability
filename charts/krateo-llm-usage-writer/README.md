# krateo-llm-usage-writer

Turns the agentgateway's priced LLM access-log lines into per-owner usage records in showback, the
billing ledger a credit cap reads. Off by default (`enabled: false`). The contract, the identity, the
ClickHouse access and what is and is not in the ledger are in
[docs/llm-usage-writer.md](../../docs/llm-usage-writer.md).

## What it deploys (when `enabled`)

| object | purpose |
|---|---|
| `krateo-llm-usage-writer` ServiceAccount | the identity showback authorizes; its default token is not mounted |
| `…-scripts` ConfigMap | `run.sh`, the whole job |
| `krateo-llm-usage-writer` CronJob | every 5 minutes (`concurrencyPolicy: Forbid`): one pass, one POST |

The pod mounts a projected token (audience `showback`, 3600 s) at `/var/run/secrets/showback/token`; the
script reads it again for every request. It runs on the ClickHouse client image, like
`krateo-portal-rollup`, and needs `krateo-observability` >= 0.1.83 (the ClickHouse user
`llm_usage_writer`, its Secret and the view `llm_usage.gateway_cost`; declared in `Chart.yaml`).

## Values

| key | default | |
|---|---|---|
| `enabled` | `false` | nothing is rendered until true |
| `showback.url` | `http://showback.krateo-system.svc:8080` | required when enabled, no trailing slash |
| `showback.org` | `default` | showback refuses a record without an org |
| `showback.audience`, `showback.tokenExpirationSeconds` | `showback`, `3600` | projected token |
| `record.*` | `gateway`, blueprint `""`, `llm_cost_usd`, `USD` | the record's fixed fields |
| `schedule` | `*/5 * * * *` | |
| `lookbackWindows` | `6` | complete 5-minute windows re-sent on every pass |
| `retry.*`, `requestTimeoutSeconds` | 5 tries, 2 s doubling to 30 s, 20 s | retryable failures only |
| `image`, `resources` | the ClickHouse client of `krateo-portal-rollup` | |

`helm unittest charts/krateo-llm-usage-writer` runs the render and schema tests;
`python3 tests/llm-usage-writer-docker.py .` runs the script against a real ClickHouse and a fake showback.
