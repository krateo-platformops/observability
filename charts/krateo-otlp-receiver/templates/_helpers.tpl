{{/* Fixed, not derived from the release name: the sender's configuration names it. */}}
{{- define "krateo-otlp-receiver.fullname" -}}
krateo-otlp-receiver
{{- end }}

{{- define "krateo-otlp-receiver.selectorLabels" -}}
app.kubernetes.io/name: krateo-otlp-receiver
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "krateo-otlp-receiver.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "krateo-otlp-receiver.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: krateo
{{- end }}

{{/* The pods of templates/publishers.yaml. Another name than the receiver's: its Service and its NetworkPolicy must not select them. */}}
{{- define "krateo-otlp-receiver.publisherLabels" -}}
app.kubernetes.io/name: krateo-otlp-receiver-publisher
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* "true" when certManager is on, else empty. Read only through this: with `helm upgrade --reuse-values` from 0.1.0 the values have no certManager at all. */}}
{{- define "krateo-otlp-receiver.certManager" -}}
{{- $c := .Values.certManager | default dict }}
{{- if $c.enabled }}
{{- if not (dig "publisher" "image" "repository" "" $c) }}
{{- fail "krateo-otlp-receiver: certManager.enabled is set and the chart's other certManager values are missing: upgrade with --reset-then-reuse-values, not --reuse-values." }}
{{- end }}true
{{- end }}
{{- end }}

{{/* "true" when the login is a bearer token, else empty. With certManager the client certificate is the login. */}}
{{- define "krateo-otlp-receiver.token" -}}
{{- if not (or .Values.auth.insecureNoToken (include "krateo-otlp-receiver.certManager" .)) }}true{{ end }}
{{- end }}

{{/* 80% of the memory limit, as in the other collector charts. */}}
{{- define "krateo-otlp-receiver.goMemLimit" -}}
{{- $m := dig "limits" "memory" "" (.Values.resources | default dict) | toString }}
{{- if regexMatch "^[1-9][0-9]*Mi$" $m }}{{ div (mul (trimSuffix "Mi" $m | int64) 80) 100 }}MiB
{{- else if regexMatch "^[1-9][0-9]*Gi$" $m }}{{ div (mul (trimSuffix "Gi" $m | int64) 1024 80) 100 }}MiB
{{- end }}
{{- end }}

{{/* Everything the chart refuses. Here and not in the schema: a custom resource holds only what somebody set. */}}
{{- define "krateo-otlp-receiver.validate" -}}
{{- $v := .Values }}
{{- if or (eq .Release.Namespace "krateo-system") (eq .Release.Namespace $v.sender.namespace) }}
{{- fail (printf "krateo-otlp-receiver: install it in a namespace of its own, not in %s: it stands for a system outside the platform." .Release.Namespace) }}
{{- end }}
{{- if not $v.sender.namespace }}
{{- fail "krateo-otlp-receiver: sender.namespace is empty: name the namespace of the pods that send." }}
{{- end }}
{{- if not $v.sender.podLabels }}
{{- fail "krateo-otlp-receiver: sender.podLabels is empty: that would be every pod of the sender's namespace." }}
{{- end }}
{{- if include "krateo-otlp-receiver.certManager" . }}
{{- if or $v.tls.existingSecret.name $v.auth.existingSecret.name $v.tls.insecurePlaintext $v.auth.insecureNoToken }}
{{- fail "krateo-otlp-receiver: certManager.enabled makes the certificates of both sides and takes the place of the token: leave tls.existingSecret.name and auth.existingSecret.name empty and both insecure switches false." }}
{{- end }}
{{- range $k := list "duration" "renewBefore" }}
{{- if not (regexMatch "^[1-9][0-9]*h$" (toString (index $v.certManager $k))) }}
{{- fail (printf "krateo-otlp-receiver: certManager.%s %q must be a whole number of hours, such as 2160h." $k (toString (index $v.certManager $k))) }}
{{- end }}
{{- end }}
{{- if le (trimSuffix "h" $v.certManager.duration | int64) (trimSuffix "h" $v.certManager.renewBefore | int64) }}
{{- fail (printf "krateo-otlp-receiver: certManager.renewBefore %s must be shorter than certManager.duration %s." $v.certManager.renewBefore $v.certManager.duration) }}
{{- end }}
{{- if not (regexMatch "^[1-9][0-9]*(s|m)$" (toString $v.certManager.reloadInterval)) }}
{{- fail (printf "krateo-otlp-receiver: certManager.reloadInterval %q must be a whole number of seconds or minutes, such as 5m." (toString $v.certManager.reloadInterval)) }}
{{- end }}
{{- else }}
{{- if and $v.tls.insecurePlaintext $v.tls.existingSecret.name }}
{{- fail "krateo-otlp-receiver: tls.insecurePlaintext and tls.existingSecret.name are both set: keep one." }}
{{- end }}
{{- if not (or $v.tls.insecurePlaintext $v.tls.existingSecret.name) }}
{{- fail "krateo-otlp-receiver: tls.existingSecret.name is required (a kubernetes.io/tls Secret), or set tls.insecurePlaintext to true." }}
{{- end }}
{{- if and $v.auth.insecureNoToken $v.auth.existingSecret.name }}
{{- fail "krateo-otlp-receiver: auth.insecureNoToken and auth.existingSecret.name are both set: keep one." }}
{{- end }}
{{- if not (or $v.auth.insecureNoToken (and $v.auth.existingSecret.name $v.auth.existingSecret.key)) }}
{{- fail "krateo-otlp-receiver: auth.existingSecret.name and key are required (the bearer token), or set auth.insecureNoToken to true." }}
{{- end }}
{{- if and $v.tls.insecurePlaintext $v.auth.existingSecret.name }}
{{- fail "krateo-otlp-receiver: a token is not accepted over plaintext: with tls.insecurePlaintext set auth.insecureNoToken too, or use TLS." }}
{{- end }}
{{- end }}
{{- if $v.store.enabled }}
{{- $size := toString $v.store.size }}
{{- if not (regexMatch "^[1-9][0-9]*(Mi|Gi)$" $size) }}
{{- fail (printf "krateo-otlp-receiver: store.size %q must be a whole number of Mi or Gi." $size) }}
{{- end }}
{{- $mib := ternary (mul (trimSuffix "Gi" $size | int64) 1024) (trimSuffix "Mi" $size | int64) (hasSuffix "Gi" $size) }}
{{- $need := mul (int64 $v.store.fileMegabytes) (add (int64 $v.store.files) 2) }}
{{- if lt $mib $need }}
{{- fail (printf "krateo-otlp-receiver: store.size %s is too small: fileMegabytes x (files + 2) is %dMi." $size $need) }}
{{- end }}
{{- end }}
{{- end }}
