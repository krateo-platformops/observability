{{- define "krateo-audit-worm.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-audit-worm.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "krateo-audit-worm.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-audit-worm.labels" -}}
app.kubernetes.io/name: {{ include "krateo-audit-worm.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: audit-worm
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* ClickHouse connection env of one job: (dict "root" $ "secret" <the job's Secret>). */}}
{{- define "krateo-audit-worm.chEnv" -}}
- name: CH_HOST
  value: {{ .root.Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ .root.Values.clickhouse.port | quote }}
- name: CH_DB
  value: {{ .root.Values.clickhouse.database | quote }}
- name: CH_USER
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.clickhouse.credentialsSecret.name | default .secret | quote }}
      key: {{ .root.Values.clickhouse.credentialsSecret.usernameKey | quote }}
- name: CH_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.clickhouse.credentialsSecret.name | default .secret | quote }}
      key: {{ .root.Values.clickhouse.credentialsSecret.passwordKey | quote }}
{{- end -}}

{{/*
The row hash: SHA256 over every immutable field of an audit row (maps mapSort'd, so it
is key-order independent). ONE definition, used by the mirroring MV (the ingest-time
witness stored in row_hash) and by the verifier (which recomputes it from the row's
content). Changing it changes every hash: existing deployments keep the MV they have.
*/}}
{{- define "krateo-audit-worm.rowHash" -}}
lower(hex(SHA256(concat(toString(Timestamp), '|', TraceId, '|', SpanId, '|', toString(SeverityText), '|', toString(ServiceName), '|', Body, '|', toString(mapSort(ResourceAttributes)), '|', toString(mapSort(LogAttributes))))))
{{- end -}}

{{/*
The export's render-time checks. A closed, typed schema cannot say "required when enabled" (no if/then), so the render does: a missing
endpoint, bucket, prefix or key Secret is a failed render, not a Job that fails every night. Called once, from the export CronJob.
*/}}
{{- define "krateo-audit-worm.exportCheck" -}}
{{- $e := .Values.export -}}
{{- if not $e.s3.endpoint }}{{ fail "export.enabled needs export.s3.endpoint" }}{{ end -}}
{{- if not $e.s3.bucket }}{{ fail "export.enabled needs export.s3.bucket" }}{{ end -}}
{{- if not $e.s3.prefix }}{{ fail "export.enabled needs export.s3.prefix (every key lives under it)" }}{{ end -}}
{{- if not (regexMatch "^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$" $e.s3.prefix) }}{{ fail "export.s3.prefix is letters, digits, '.', '_' and '-', in segments separated by single slashes, with no slash at either end" }}{{ end -}}
{{- if and (not $e.credentials.existingSecret.name) (not $e.credentials.externalSecret.enabled) }}{{ fail "export.enabled needs the writer's key pair: export.credentials.existingSecret.name, or export.credentials.externalSecret.enabled" }}{{ end -}}
{{- if and (not $e.credentials.existingSecret.name) $e.credentials.externalSecret.enabled }}
{{- if not $e.credentials.externalSecret.storeRef.name }}{{ fail "export.credentials.externalSecret needs storeRef.name" }}{{ end -}}
{{- if not $e.credentials.externalSecret.accessKeyId.remoteRef.key }}{{ fail "export.credentials.externalSecret needs accessKeyId.remoteRef.key" }}{{ end -}}
{{- if not $e.credentials.externalSecret.secretAccessKey.remoteRef.key }}{{ fail "export.credentials.externalSecret needs secretAccessKey.remoteRef.key" }}{{ end -}}
{{- end }}
{{- if and $e.networkPolicy.enabled (or (not $e.networkPolicy.clickhousePeers) (not $e.networkPolicy.egress)) }}{{ fail "export.networkPolicy.enabled needs clickhousePeers and egress (where ClickHouse and the object store are), or set it false: a policy with no entry would block every run" }}{{ end -}}
{{- if and .Values.alerts.enabled (ge (int $e.alerting.maxAgeSeconds) (int $e.alerting.logRetentionSeconds)) }}{{ fail "export.alerting.maxAgeSeconds must be below export.alerting.logRetentionSeconds, or the stale alert would fire for ever on a healthy export" }}{{ end -}}
{{- end -}}

{{/* The Secret the writer's key pair is read from. */}}
{{- define "krateo-audit-worm.exportKeysSecret" -}}
{{- if .Values.export.credentials.existingSecret.name -}}
{{- .Values.export.credentials.existingSecret.name -}}
{{- else -}}
{{- printf "%s-export-s3" (include "krateo-audit-worm.fullname" .) -}}
{{- end -}}
{{- end -}}
