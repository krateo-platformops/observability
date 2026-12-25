{{- define "krateo-slo-rollup.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-slo-rollup.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "krateo-slo-rollup.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-slo-rollup.labels" -}}
app.kubernetes.io/name: {{ include "krateo-slo-rollup.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: slo-rollup
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* ClickHouse connection env, shared by every job. Credentials from the Secret. */}}
{{- define "krateo-slo-rollup.chEnv" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ include "krateo-clickhouse-client.port" .Values.clickhouse | quote }}
- name: CH_CONNECT_TIMEOUT
  value: {{ .Values.clickhouse.connectTimeoutSeconds | quote }}
- name: CH_QUERY_TIMEOUT
  value: {{ .Values.clickhouse.queryTimeoutSeconds | quote }}
- name: CH_DB
  value: {{ .Values.clickhouse.database | quote }}
- name: CH_USER
  valueFrom:
    secretKeyRef:
      name: {{ .Values.clickhouse.credentialsSecret.name | quote }}
      key: {{ .Values.clickhouse.credentialsSecret.usernameKey | quote }}
- name: CH_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.clickhouse.credentialsSecret.name | quote }}
      key: {{ .Values.clickhouse.credentialsSecret.passwordKey | quote }}
{{- end -}}

{{/*
The refreshable view, in one of two shapes (the same SELECT, so the rows are laid out the same):
  maint = true   reads .Values.maintenanceTable and flags every point inside a declared maintenance
                 window (the rule of docs/maintenance-windows.md: a point at time t is inside iff some
                 window that is not deleted, by the latest row of its uid, has start <= t < end + settle;
                 an open window, end NULL, has no end; stored times are clamped to 1970..2200 and a
                 settle to one year, so no value a row can hold makes the refresh fail).
  maint = false  no window table: every point is flagged false.
Each key is written with BOTH values of in_maintenance, the one that has points and a zero row for the
other: a key's rows of an earlier refresh are replaced whatever the windows did since (a window added,
deleted or moved), because ReplacingMergeTree keeps the newest row of each full key and there is no
older row of the key left unreplaced. Summing both rows of a key gives the day's total.
Called with (dict "ctx" . "maint" true|false).
*/}}
{{- define "krateo-slo-rollup.view" -}}
{{- $v := .ctx.Values -}}
CREATE MATERIALIZED VIEW IF NOT EXISTS {{ $v.rollupTable }}_mv
REFRESH EVERY {{ $v.rollup.refreshEvery }} APPEND TO {{ $v.rollupTable }}
AS
WITH
{{- if .maint }}
    wins AS (
        SELECT argMax(`start`, synced_at) AS w_start,
               argMax(isNull(`end`), synced_at) AS w_open,
               argMax(ifNull(`end`, `start`), synced_at) AS w_end,
               argMax(settle_seconds, synced_at) AS w_settle
        FROM {{ $v.maintenanceTable }}
        GROUP BY uid
        HAVING NOT argMax(deleted, synced_at)
    ),
    eff AS (
        SELECT toDateTime64(least(greatest(w_start, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9) AS f,
               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),
                  toDateTime64(least(greatest(w_end, toDateTime64('1970-01-01 00:00:00', 3, 'UTC')), toDateTime64('2200-01-01 00:00:00', 3, 'UTC')), 9)
                  + toIntervalSecond(least(w_settle, 31536000))) AS t
        FROM wins
    ),
    (SELECT groupArray((f, t)) FROM eff) AS iv,
{{- else }}
    CAST([], 'Array(Tuple(DateTime64(9), DateTime64(9)))') AS iv,
{{- end }}
    pts AS (
        SELECT
            toDate(TimeUnix, 'UTC')                                 AS day,
            ServiceName                                             AS service,
            Attributes['span.name']                                 AS span_name,
            Attributes['http.route']                                AS route,
            Attributes['krateo.sli.error'] = 'true'                 AS sli_error,
            CAST([], 'Array(Float64)')                              AS bounds,
            arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv) AS in_maintenance,
            toUInt64(round(sum(Value)))                             AS calls,
            CAST([], 'Array(UInt64)')                               AS bucket_counts
        FROM {{ $v.sumTable }}
        WHERE MetricName = 'traces.span.metrics.calls'
          AND AggregationTemporality = 1
          AND TimeUnix >= toStartOfDay(now(), 'UTC') - toIntervalDay({{ sub (int $v.rollup.recomputeDays) 1 }})
        GROUP BY day, service, span_name, route, sli_error, in_maintenance
        UNION ALL
        SELECT
            toDate(TimeUnix, 'UTC')                                 AS day,
            ServiceName                                             AS service,
            Attributes['span.name']                                 AS span_name,
            Attributes['http.route']                                AS route,
            Attributes['krateo.sli.error'] = 'true'                 AS sli_error,
            ExplicitBounds                                          AS bounds,
            arrayExists(x -> TimeUnix >= x.1 AND TimeUnix < x.2, iv) AS in_maintenance,
            toUInt64(0)                                             AS calls,
            sumForEach(BucketCounts)                                AS bucket_counts
        FROM {{ $v.histogramTable }}
        WHERE MetricName = 'traces.span.metrics.duration'
          AND AggregationTemporality = 1
          AND TimeUnix >= toStartOfDay(now(), 'UTC') - toIntervalDay({{ sub (int $v.rollup.recomputeDays) 1 }})
        GROUP BY day, service, span_name, route, sli_error, bounds, in_maintenance
    )
SELECT day, service, span_name, route, sli_error, bounds, calls, bucket_counts, now() AS computed_at, in_maintenance
FROM
(
    SELECT day, service, span_name, route, sli_error, bounds, in_maintenance,
           sum(calls) AS calls, sumForEach(bucket_counts) AS bucket_counts
    FROM
    (
        SELECT day, service, span_name, route, sli_error, bounds, in_maintenance, calls, bucket_counts FROM pts
        UNION ALL
        SELECT day, service, span_name, route, sli_error, bounds, NOT in_maintenance AS in_maintenance,
               toUInt64(0) AS calls, arrayMap(x -> toUInt64(0), bucket_counts) AS bucket_counts
        FROM pts
    )
    GROUP BY day, service, span_name, route, sli_error, bounds, in_maintenance
);
{{- end -}}
