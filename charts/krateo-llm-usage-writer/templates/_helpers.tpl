{{- define "krateo-llm-usage-writer.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-llm-usage-writer.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "krateo-llm-usage-writer.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-llm-usage-writer.labels" -}}
app.kubernetes.io/name: {{ include "krateo-llm-usage-writer.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: llm-usage-writer
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* ClickHouse login from a Secret reference: the main container gets the reader, the initContainer the DDL user. */}}
{{- define "krateo-llm-usage-writer.chLogin" -}}
- name: CH_USER
  valueFrom:
    secretKeyRef:
      name: {{ .name | quote }}
      key: {{ .usernameKey | quote }}
- name: CH_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .name | quote }}
      key: {{ .passwordKey | quote }}
{{- end -}}

{{/* A string as a single-quoted ClickHouse literal. The schema already limits what reaches here to name characters; the
     backslash and quote escapes keep the literal safe even if it did not. */}}
{{- define "krateo-llm-usage-writer.sqlStr" -}}
{{- printf "'%s'" (. | toString | replace "\\" "\\\\" | replace "'" "\\'") -}}
{{- end -}}

{{/* The condition (an OR of (ServiceName = .. AND ScopeName = ..) pairs) that selects the rows of the cost sources of one kind
     (.kind: request or interval); `0` when there are none. costSources, when set, is the whole list (an entry's kind defaults
     to request). When it is empty, the request pairs are gateway.serviceNames x the two scopes agentgateway names its
     access log (`request` below 1.6, `agentgateway.access` from 1.6): exactly the rows the view had before costSources. */}}
{{- define "krateo-llm-usage-writer.sourceCond" -}}
{{- $kind := .kind -}}
{{- $out := list -}}
{{- if .root.Values.costSources -}}
{{- range .root.Values.costSources -}}
{{- if eq (.kind | default "request") $kind -}}
{{- $out = append $out (printf "(ServiceName = %s AND ScopeName = %s)" (include "krateo-llm-usage-writer.sqlStr" .serviceName) (include "krateo-llm-usage-writer.sqlStr" .scopeName)) -}}
{{- end -}}
{{- end -}}
{{- else if eq $kind "request" -}}
{{- range $svc := .root.Values.gateway.serviceNames -}}
{{- range $scope := list "request" "agentgateway.access" -}}
{{- $out = append $out (printf "(ServiceName = %s AND ScopeName = %s)" (include "krateo-llm-usage-writer.sqlStr" $svc) (include "krateo-llm-usage-writer.sqlStr" $scope)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $out -}}{{- join " OR " $out -}}{{- else -}}0{{- end -}}
{{- end -}}

{{/* The view's WHERE: request-kind rows need a cost or tokens (as always); interval-kind rows are admitted whatever they carry. */}}
{{- define "krateo-llm-usage-writer.viewWhere" -}}
{{- $req := include "krateo-llm-usage-writer.sourceCond" (dict "root" . "kind" "request") -}}
{{- $iv := include "krateo-llm-usage-writer.sourceCond" (dict "root" . "kind" "interval") -}}
{{- $base := printf "(%s) AND (LogAttributes['cost_usd'] != '' OR LogAttributes['tokens_in'] != '' OR LogAttributes['gen_ai.usage.input_tokens'] != '')" $req -}}
{{- if eq $iv "0" -}}{{ $base }}{{- else -}}({{ $base }}) OR ({{ $iv }}){{- end -}}
{{- end -}}

{{/* The initContainer's whole configuration: the DDL user, the view, the cost sources' row filter. */}}
{{- define "krateo-llm-usage-writer.ddlEnv" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ include "krateo-clickhouse-client.port" .Values.clickhouse | quote }}
- name: CH_CONNECT_TIMEOUT
  value: {{ .Values.clickhouse.connectTimeoutSeconds | quote }}
- name: CH_QUERY_TIMEOUT
  value: {{ .Values.clickhouse.queryTimeoutSeconds | quote }}
- name: CH_VIEW
  value: {{ .Values.clickhouse.view | quote }}
- name: COST_WHERE
  value: {{ include "krateo-llm-usage-writer.viewWhere" . | quote }}
- name: COST_INTERVAL_COND
  value: {{ include "krateo-llm-usage-writer.sourceCond" (dict "root" . "kind" "interval") | quote }}
{{ include "krateo-llm-usage-writer.chLogin" .Values.clickhouse.ddlCredentialsSecret }}
{{- end -}}

{{/* The main container's whole configuration. The script reads nothing else. The reader's credentials only. */}}
{{- define "krateo-llm-usage-writer.env" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ include "krateo-clickhouse-client.port" .Values.clickhouse | quote }}
- name: CH_CONNECT_TIMEOUT
  value: {{ .Values.clickhouse.connectTimeoutSeconds | quote }}
- name: CH_QUERY_TIMEOUT
  value: {{ .Values.clickhouse.queryTimeoutSeconds | quote }}
- name: CH_VIEW
  value: {{ .Values.clickhouse.view | quote }}
{{ include "krateo-llm-usage-writer.chLogin" .Values.clickhouse.credentialsSecret }}
- name: SHOWBACK_URL
  value: {{ .Values.showback.url | quote }}
- name: SHOWBACK_ORG
  value: {{ .Values.showback.org | quote }}
- name: TOKEN_FILE
  value: /var/run/secrets/showback/token
- name: REC_SOURCE
  value: {{ .Values.record.source | quote }}
- name: REC_BLUEPRINT
  value: {{ .Values.record.blueprint | default "" | quote }}
- name: REC_METRIC
  value: {{ .Values.record.metric | quote }}
- name: REC_UNIT
  value: {{ .Values.record.unit | quote }}
- name: LOOKBACK_WINDOWS
  value: {{ .Values.lookbackWindows | quote }}
- name: CATCH_UP
  value: {{ .Values.catchUp.enabled | quote }}
- name: OLDER_BLOCK
  value: {{ mul (int64 .Values.catchUp.blockHours) 3600 | quote }}
- name: SUM_CALLS
  value: {{ int64 .Values.catchUp.maxSumCalls | quote }}
- name: BATCH_MAX_RECORDS
  value: {{ int64 .Values.batch.maxRecords | quote }}
- name: BATCH_MAX_BYTES
  value: {{ int64 .Values.batch.maxBytes | quote }}
- name: SPLIT_REQUESTS
  value: {{ int64 .Values.batch.splitRequests | quote }}
- name: PASS_BUDGET
  value: {{ div (mul (int64 .Values.activeDeadlineSeconds) 5) 8 | quote }}
- name: RETRY_ATTEMPTS
  value: {{ .Values.retry.attempts | quote }}
- name: RETRY_INITIAL_BACKOFF
  value: {{ .Values.retry.initialBackoffSeconds | quote }}
- name: RETRY_MAX_BACKOFF
  value: {{ .Values.retry.maxBackoffSeconds | quote }}
- name: REQUEST_TIMEOUT
  value: {{ .Values.requestTimeoutSeconds | quote }}
{{- if .Values.observed.enabled }}
- name: NS_SELECTOR
  value: {{ .Values.tenants.namespaceSelector | quote }}
- name: TENANT_LABEL
  value: {{ .Values.tenants.userLabel | quote }}
{{- end }}
{{- end -}}

{{/*
When enabled, showback.url, showback.org and showback.audience must be non-empty: the job cannot post without them. The schema
checks only the url's shape (and allows the empty string) because it cannot see the defaults a sparse custom resource relies on.
*/}}
{{- define "krateo-llm-usage-writer.guards" -}}
{{- if .Values.enabled }}
{{- if or (ge (mul 2 (int .Values.clickhouse.queryTimeoutSeconds)) (int .Values.activeDeadlineSeconds)) (ge (mul 2 (int .Values.clickhouse.connectTimeoutSeconds)) (int .Values.activeDeadlineSeconds)) }}
{{- fail (printf "krateo-llm-usage-writer: clickhouse.queryTimeoutSeconds is %d and clickhouse.connectTimeoutSeconds is %d, but activeDeadlineSeconds is %d: one ClickHouse call may run that long and the job still needs time to say what happened, so twice each of the first two must stay below the third" (int .Values.clickhouse.queryTimeoutSeconds) (int .Values.clickhouse.connectTimeoutSeconds) (int .Values.activeDeadlineSeconds)) }}
{{- end }}
{{- range $k := list "url" "org" "audience" }}
{{- if not (index $.Values.showback $k) }}
{{- fail (printf "showback.%s is required when enabled is true (it is empty). Set showback.%s, or leave it unset to take the chart's default." $k $k) }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
