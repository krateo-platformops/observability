{{- define "krateo-portal-rollup.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-portal-rollup.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "krateo-portal-rollup.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-portal-rollup.labels" -}}
app.kubernetes.io/name: {{ include "krateo-portal-rollup.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: portal-rollup
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* ClickHouse connection env, shared by every job. Credentials from the Secret. */}}
{{- define "krateo-portal-rollup.chEnv" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ include "krateo-clickhouse-client.port" .Values.clickhouse | quote }}
- name: CH_CONNECT_TIMEOUT
  value: {{ .Values.clickhouse.connectTimeoutSeconds | quote }}
- name: CH_QUERY_TIMEOUT
  value: {{ .Values.clickhouse.queryTimeoutSeconds | quote }}
- name: BACKFILL_QUERY_TIMEOUT
  value: {{ .Values.backfill.queryTimeoutSeconds | quote }}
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
The SELECTs of the five views. Each is written once and used twice, by the view (with `cond` taking
rows at or after the cutover) and by the backfill (rows before it, inside the backfill window), so
the two cannot drift. The column ORDER is the table's: the backfill is an INSERT ... SELECT. @CUTOVER@ and @DAYS@ are replaced by apply.sh.
*/}}
{{- define "krateo-portal-rollup.cond.live" -}}
@T@ >= toDateTime(@CUTOVER@)
{{- end -}}
{{- define "krateo-portal-rollup.cond.back" -}}
@T@ >= toStartOfMinute(now() - toIntervalDay(@DAYS@)) AND @T@ < toDateTime(@CUTOVER@)
{{- end -}}

{{- define "krateo-portal-rollup.select.error" -}}
SELECT
    toStartOfMinute(TimestampTime) AS minute,
    ServiceName AS service,
    substring(coalesce(nullIf(JSONExtractString(Body, 'msg'), ''), nullIf(Body, ''), 'unlabeled error'), 1, 160) AS msg,
    count() AS occurrences,
    max(Timestamp) AS last_ts
FROM otel_logs
WHERE lower(JSONExtractString(Body, 'level')) = 'error' AND {{ .cond | replace "@T@" "TimestampTime" }}
GROUP BY minute, service, msg
{{- end -}}

{{- define "krateo-portal-rollup.select.usage" -}}
SELECT
    toStartOfMinute(TimeUnix) AS minute,
    multiIf(MetricName = 'k8s.pod.cpu.usage', 'cpu', 'mem') AS m,
    ResourceAttributes['k8s.namespace.name'] AS ns,
    ResourceAttributes['k8s.pod.name'] AS pod,
    sum(Value) AS sum_v,
    count() AS n
FROM otel_metrics_gauge
WHERE MetricName IN ('k8s.pod.cpu.usage', 'k8s.pod.memory.working_set') AND {{ .cond | replace "@T@" "TimeUnix" }}
GROUP BY minute, m, ns, pod
{{- end -}}

{{- define "krateo-portal-rollup.select.stream" -}}
SELECT
    Timestamp,
    TimestampTime,
    ServiceName,
    upper(JSONExtractString(Body, 'level')) AS lvl,
    substring(JSONExtractString(Body, 'msg'), 1, 120) AS msg,
    substring(coalesce(nullIf(JSONExtractString(Body, 'msg'), ''), nullIf(Body, ''), 'unlabeled error'), 1, 160) AS msg160
FROM otel_logs
WHERE (lower(JSONExtractString(Body, 'level')) = 'error'
       OR (lower(JSONExtractString(Body, 'level')) = 'warn' AND ServiceName != 'snowplow'))
  AND {{ .cond | replace "@T@" "TimestampTime" }}
{{- end -}}

{{- define "krateo-portal-rollup.select.services" -}}
SELECT ServiceName, max(TimestampTime) AS last_seen
FROM otel_logs
WHERE {{ .cond | replace "@T@" "TimestampTime" }}
GROUP BY ServiceName
{{- end -}}

{{- define "krateo-portal-rollup.select.hist" -}}
SELECT
    toStartOfMinute(TimeUnix) AS minute,
    MetricName AS metric,
    ResourceAttributes['service.instance.id'] AS sid,
    ResourceAttributes['krateo.io/composition-gvr'] AS gvr,
    Attributes['krateo.composition.gvr'] AS pgvr,
    StartTimeUnix AS st,
    min(Sum) AS min_sum,
    max(Sum) AS max_sum,
    min(Count) AS min_count,
    max(Count) AS max_count
FROM otel_metrics_histogram
WHERE MetricName IN ('unstructured_runtime.reconcile.queue.wait.duration_seconds', 'unstructured_runtime.reconcile.get.duration_seconds', 'composition_rbac_generation_duration_seconds', 'composition_rbac_apply_duration_seconds')
  AND {{ .cond | replace "@T@" "TimeUnix" }}
GROUP BY minute, metric, sid, gvr, pgvr, st
{{- end -}}
