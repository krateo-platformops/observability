{{- define "krateo-postgres-backup-check.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-postgres-backup-check.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- include "krateo-postgres-backup-check.name" . | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-postgres-backup-check.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "krateo-postgres-backup-check.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "krateo-postgres-backup-check.labels" -}}
app.kubernetes.io/name: {{ include "krateo-postgres-backup-check.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: postgres-backup-check
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* The config the script reads, as one JSON document. */}}
{{- define "krateo-postgres-backup-check.config" -}}
{{- dict "maxAgeHours" .Values.maxAgeHours "graceHours" .Values.graceHours "archivingGraceMinutes" .Values.archivingGraceMinutes "exclude" .Values.exclude "overrides" .Values.overrides | toJson -}}
{{- end -}}

{{/* Every refusal, once. */}}
{{- define "krateo-postgres-backup-check.guard" -}}
{{- if not (gt (float64 .Values.maxAgeHours) 0.0) -}}
{{- fail "krateo-postgres-backup-check: maxAgeHours must be greater than 0" -}}
{{- end -}}
{{- if and (not (kindIs "invalid" .Values.graceHours)) (lt (float64 .Values.graceHours) 0.0) -}}
{{- fail "krateo-postgres-backup-check: graceHours must be 0 or more, or null" -}}
{{- end -}}
{{- if lt (float64 .Values.archivingGraceMinutes) 0.0 -}}
{{- fail "krateo-postgres-backup-check: archivingGraceMinutes must be 0 or more" -}}
{{- end -}}
{{- $seen := dict -}}
{{- range .Values.exclude -}}
{{- if or (not .namespace) (not .cluster) (not .reason) -}}
{{- fail "krateo-postgres-backup-check: every entry of exclude needs namespace, cluster and reason, all three, none empty (no patterns)" -}}
{{- end -}}
{{- $k := printf "%s/%s" .namespace .cluster -}}
{{- if hasKey $seen $k -}}
{{- fail (printf "krateo-postgres-backup-check: %s is listed twice in exclude" $k) -}}
{{- end -}}
{{- $_ := set $seen $k true -}}
{{- end -}}
{{- $seen2 := dict -}}
{{- range .Values.overrides -}}
{{- if or (not .namespace) (not .cluster) (not .reason) (kindIs "invalid" .maxAgeHours) -}}
{{- fail "krateo-postgres-backup-check: every entry of overrides needs namespace, cluster, maxAgeHours and reason, all four, none empty (no patterns)" -}}
{{- end -}}
{{- if not (gt (float64 .maxAgeHours) 0.0) -}}
{{- fail (printf "krateo-postgres-backup-check: the maxAgeHours of the override for %s/%s must be greater than 0" .namespace .cluster) -}}
{{- end -}}
{{- $k := printf "%s/%s" .namespace .cluster -}}
{{- if hasKey $seen2 $k -}}
{{- fail (printf "krateo-postgres-backup-check: %s is listed twice in overrides" $k) -}}
{{- end -}}
{{- $_ := set $seen2 $k true -}}
{{- end -}}
{{- if and .Values.networkPolicy.enabled (not .Values.networkPolicy.apiServerCidrs) -}}
{{- fail "krateo-postgres-backup-check: networkPolicy.apiServerCidrs is required when the network policy is on (the check has to reach the Kubernetes API server); name its address, or set networkPolicy.enabled=false and provide your own policy" -}}
{{- end -}}
{{- end -}}
