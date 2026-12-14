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

{{/* The gateway ServiceNames as the body of a ClickHouse IN (...): each one a single-quoted string literal, comma-separated.
     The schema already limits a name to name characters; the backslash and quote escapes keep the literal safe anyway. */}}
{{- define "krateo-llm-usage-writer.gatewayServices" -}}
{{- $out := list -}}
{{- range .Values.gateway.serviceNames -}}
{{- $out = append $out (printf "'%s'" (. | toString | replace "\\" "\\\\" | replace "'" "\\'")) -}}
{{- end -}}
{{- join "," $out -}}
{{- end -}}

{{/* The initContainer's whole configuration: the DDL user, the view, the gateways' ServiceNames. */}}
{{- define "krateo-llm-usage-writer.ddlEnv" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ .Values.clickhouse.port | quote }}
- name: CH_VIEW
  value: {{ .Values.clickhouse.view | quote }}
- name: GATEWAY_SERVICES
  value: {{ include "krateo-llm-usage-writer.gatewayServices" . | quote }}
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
