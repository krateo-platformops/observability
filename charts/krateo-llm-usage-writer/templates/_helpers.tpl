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
  value: {{ .Values.clickhouse.port | quote }}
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
  value: {{ .Values.clickhouse.port | quote }}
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
- name: RETENTION_SECONDS
  value: {{ mul (int .Values.catchUp.retentionHours) 3600 | quote }}
- name: RETENTION_MARGIN_SECONDS
  value: {{ mul (int .Values.catchUp.retentionMarginMinutes) 60 | quote }}
- name: CATCHUP_MAX_WINDOWS
  value: {{ .Values.catchUp.maxWindowsPerPass | quote }}
- name: CATCHUP_MAX_ROWS
  value: {{ .Values.catchUp.maxRowsPerPass | quote }}
- name: MAX_BATCH_ROWS
  value: {{ .Values.maxBatchRows | quote }}
{{- if .Values.ledgerCheck.enabled }}
- name: LEDGER_CHECK_SECONDS
  value: {{ mul (int .Values.ledgerCheck.hours) 3600 | quote }}
- name: LEDGER_EVERY_MINUTES
  value: {{ .Values.ledgerCheck.everyMinutes | quote }}
- name: LEDGER_TOLERANCE_USD
  value: {{ .Values.ledgerCheck.toleranceUsd | quote }}
- name: LEDGER_MAX_OWNERS
  value: {{ .Values.ledgerCheck.maxOwners | quote }}
{{- end }}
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
{{- range $k := list "url" "org" "audience" }}
{{- if not (index $.Values.showback $k) }}
{{- fail (printf "showback.%s is required when enabled is true (it is empty). Set showback.%s, or leave it unset to take the chart's default." $k $k) }}
{{- end }}
{{- end }}
{{- /* The retention the catch-up trusts: the margin must leave room for the usual windows, or it would read nothing and report ok. */ -}}
{{- $ret := mul (int .Values.catchUp.retentionHours) 3600 }}
{{- $margin := mul (int .Values.catchUp.retentionMarginMinutes) 60 }}
{{- if le (sub $ret $margin) (mul (int .Values.lookbackWindows) 300) }}
{{- fail (printf "catchUp.retentionHours (%d h) less catchUp.retentionMarginMinutes (%d min) must be longer than lookbackWindows (%d windows of 5 minutes): the writer would read nothing and report ok." (int .Values.catchUp.retentionHours) (int .Values.catchUp.retentionMarginMinutes) (int .Values.lookbackWindows)) }}
{{- end }}
{{- if and .Values.ledgerCheck.enabled (gt (int .Values.ledgerCheck.hours) (int .Values.catchUp.retentionHours)) }}
{{- fail (printf "ledgerCheck.hours (%d) must not be more than catchUp.retentionHours (%d): the store holds nothing older to compare." (int .Values.ledgerCheck.hours) (int .Values.catchUp.retentionHours)) }}
{{- end }}
{{- if gt (int .Values.maxBatchRows) 19000 }}
{{- fail "maxBatchRows must be at most 19000: showback refuses more than 20000 rows in one request." }}
{{- end }}
{{- end }}
{{- end }}
