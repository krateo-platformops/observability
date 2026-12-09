# 2026-12-09 performance run (second install)

The CMP team's load generator ran three phases on a second install; this folder holds what
[`ops/slo-alert/sli-span-metrics.sql`](../../slo-alert/sli-span-metrics.sql) returned for them, read as
the `analyst` ClickHouse user. The span-metric rows themselves leave ClickHouse after 7 days, so these
outputs are the record.

Windows (UTC, `[start, end)`; the generator's own timestamps):

| Window | Start | End | What |
|--------|-------|-----|------|
| B | 10:20:30 | 10:47:39 | Load B: 60 form submits in a real browser |
| P | 10:52:17 | 11:09:37 | 60 document loads in a real browser |
| A step 1 | 11:19:39 | 11:24:39 | 6 VUs, 300 s |
| A step 2 | 11:25:19 | 11:30:19 | 12 VUs, 300 s |
| A step 3 | 11:30:30 | 11:40:30 | 25 VUs, 600 s |

- `sli-output.txt`: SLIs 1–4 and the burn rate for B, P, the whole of A trimmed by 2 minutes at each
  end ([11:21:39, 11:38:30)) and each A step trimmed by 1 minute at each end.
- `sli-output-full-steps.txt`: SLI 1 over the A steps back to back, from the first step's start to
  11:41:30, past the first collector flush after the last step (see the window rule in
  [docs/SLO.md](../../../docs/SLO.md)). Its sum, 197,149 calls, is the completeness figure: the generator
  counted 197,059 HTTP 200 and no other status over the same run.

No `krateo-frontend` rows exist for any window: browser telemetry was not configured on that
install, so the UI SLIs (SLI 3, SLI 4) return no rows and were not measured.
