"""The line HyperDX writes after every check of an alert, as its source builds it (HyperDX 2.46.0 and 2.47.0, the same in both).

packages/api/src/tasks/checkAlerts/index.ts: logger.info({alertId, chartConfig, optimizedChartConfig, checksData, checkStartTime, checkEndTime},
"Received alert metric [saved_search source]"). chartConfig is buildSearchChartConfig (packages/common-utils/src/core/searchChartConfig.ts) of the alert's
saved search, so `where` is the alert's own condition; optimizedChartConfig is the same object without a materialized view. pino puts level, time, pid
and hostname first and msg last. HYPERDX_LOG_LEVEL is info by default, so the line is written.
"""
import json


def received(where, count=0):
    config = {
        "connection": "6750c0ffee0000000000c0de", "displayType": "line", "source": "6750c0ffee0000000000feed",
        "from": {"databaseName": "default", "tableName": "otel_logs"},
        "select": [{"aggFn": "count", "aggCondition": "", "aggConditionLanguage": "sql", "valueExpression": ""}],
        "where": where, "whereLanguage": "sql", "timestampValueExpression": "TimestampTime", "implicitColumnExpression": "Body", "bodyExpression": "Body",
        "dateRange": ["2026-12-24T10:00:00.000Z", "2026-12-24T10:15:00.000Z"], "dateRangeStartInclusive": True, "dateRangeEndInclusive": False,
        "granularity": "15 minute",
    }
    data = {"meta": [{"name": "count()", "type": "UInt64"}, {"name": "__hdx_time_bucket", "type": "DateTime"}],
            "data": [{"count()": str(count), "__hdx_time_bucket": "2026-12-24T10:00:00Z"}] if count else [], "rows": 1 if count else 0}
    return json.dumps({"level": 30, "time": 1798106400000, "pid": 1, "hostname": "clickstack-app-0", "alertId": "6750c0ffee0000000000a1e7", "chartConfig": config,
                       "optimizedChartConfig": config, "checksData": data, "checkStartTime": "2026-12-24T10:00:00.000Z", "checkEndTime": "2026-12-24T10:15:00.000Z",
                       "msg": "Received alert metric [saved_search source]"}, separators=(",", ":"), ensure_ascii=False)
