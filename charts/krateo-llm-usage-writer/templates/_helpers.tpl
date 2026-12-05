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

{{/* The job's whole configuration, as environment. The script reads nothing else. Credentials from the Secret. */}}
{{- define "krateo-llm-usage-writer.env" -}}
- name: CH_HOST
  value: {{ .Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ .Values.clickhouse.port | quote }}
- name: CH_VIEW
  value: {{ .Values.clickhouse.view | quote }}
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
{{- end -}}
