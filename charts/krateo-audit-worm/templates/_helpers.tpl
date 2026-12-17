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

{{/* The checkpoint settings every step reads. */}}
{{- define "krateo-audit-worm.cpEnv" -}}
- name: CP_ENABLED
  value: {{ ternary "1" "0" .Values.checkpoint.enabled | quote }}
- name: CP_GRACE_SECONDS
  value: {{ .Values.checkpoint.graceSeconds | quote }}
- name: CP_BATCH
  value: {{ .Values.checkpoint.batchSeals | quote }}
{{- end -}}

{{/* The key service connection of one step: (dict "root" $ "role" <the job's role>). No credential: the service-account token is a file. */}}
{{- define "krateo-audit-worm.baoEnv" -}}
{{- $t := .root.Values.checkpoint.signer.transit }}
- name: BAO_ADDR
  value: {{ $t.address | quote }}
- name: BAO_CLIENT_TIMEOUT
  value: {{ printf "%ds" (int .root.Values.checkpoint.signer.timeoutSeconds) | quote }}
- name: KEY_NAME
  value: {{ $t.keyName | quote }}
- name: HEAD_MOUNT
  value: {{ $t.head.mountPath | quote }}
- name: HEAD_PATH
  value: {{ $t.head.path | quote }}
- name: BAO_MOUNT
  value: {{ $t.mountPath | quote }}
- name: BAO_AUTH_MOUNT
  value: {{ $t.auth.mountPath | quote }}
- name: BAO_ROLE
  value: {{ .role | quote }}
- name: JWT_FILE
  value: /var/run/audit-token/token
{{- if $t.namespace }}
- name: BAO_NAMESPACE
  value: {{ $t.namespace | quote }}
{{- end }}
{{- if $t.tls.caConfigMapName }}
- name: BAO_CACERT
  value: /var/run/audit-ca/{{ $t.tls.caKey }}
{{- end }}
{{- if $t.tls.serverName }}
- name: BAO_TLS_SERVER_NAME
  value: {{ $t.tls.serverName | quote }}
{{- end }}
{{- end -}}

{{/* The volumes of a pod with checkpoint steps. (dict "root" $ "token" <bool: mount the service-account token>) */}}
{{- define "krateo-audit-worm.cpVolumes" -}}
- name: work
  emptyDir:
    medium: Memory
    sizeLimit: {{ .root.Values.workVolume.sizeLimit | quote }}
- name: keys
  configMap:
    name: {{ include "krateo-audit-worm.fullname" .root }}-checkpoint-keys
{{- if .token }}
- name: token
  projected:
    sources:
      - serviceAccountToken:
          path: token
          expirationSeconds: 600
          {{- with .root.Values.checkpoint.signer.transit.auth.audience }}
          audience: {{ . | quote }}
          {{- end }}
{{- end }}
{{- with .root.Values.checkpoint.signer.transit.tls.caConfigMapName }}
- name: ca
  configMap:
    name: {{ . | quote }}
{{- end }}
{{- end -}}

{{/* The mounts of a key-service step. */}}
{{- define "krateo-audit-worm.baoMounts" -}}
- name: scripts
  mountPath: /scripts
  readOnly: true
- name: work
  mountPath: /work
- name: token
  mountPath: /var/run/audit-token
  readOnly: true
{{- if .Values.checkpoint.signer.transit.tls.caConfigMapName }}
- name: ca
  mountPath: /var/run/audit-ca
  readOnly: true
{{- end }}
{{- end -}}
