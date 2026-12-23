{{- define "krateo-certificate-probe.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-certificate-probe.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- include "krateo-certificate-probe.name" . | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-certificate-probe.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "krateo-certificate-probe.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "krateo-certificate-probe.labels" -}}
app.kubernetes.io/name: {{ include "krateo-certificate-probe.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: certificate-probe
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* Every refusal, once. The worst case of a run is maxAddresses certificates that each answer nothing: a handshake can use
     twice the connect timeout on top of the connect, plus a name lookup the resolver bounds on its own. */}}
{{- define "krateo-certificate-probe.guard" -}}
{{- $worst := mul (int .Values.maxAddresses) (mul (int .Values.connectTimeoutSeconds) 3) -}}
{{- if gt $worst (int .Values.activeDeadlineSeconds) -}}
{{- fail (printf "krateo-certificate-probe: maxAddresses %d x 3 x connectTimeoutSeconds %d = %d s does not fit in activeDeadlineSeconds %d; lower the first two or raise the third" (int .Values.maxAddresses) (int .Values.connectTimeoutSeconds) $worst (int .Values.activeDeadlineSeconds)) -}}
{{- end -}}
{{- if and .Values.networkPolicy.enabled (not .Values.networkPolicy.apiServerCidrs) -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerCidrs is required when the network policy is on (the probe has to reach the Kubernetes API server); name its address, or set networkPolicy.enabled=false and provide your own policy" -}}
{{- end -}}
{{- if and .Values.trust.caConfigMap.name (not .Values.trust.caConfigMap.key) -}}
{{- fail "krateo-certificate-probe: trust.caConfigMap.key is empty" -}}
{{- end -}}
{{- end -}}
