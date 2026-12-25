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
{{- if hasKey .Values.networkPolicy "apiServerCidrs" -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerCidrs was removed in 0.1.1; use networkPolicy.apiServerEgress (port, the default, address or cilium) with networkPolicy.apiServerCIDRs for the address form" -}}
{{- end -}}
{{- if hasKey .Values.networkPolicy "apiServerPort" -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerPort was removed in 0.1.1; use networkPolicy.apiServerPorts (a list; the API server's own port, 6443 by default)" -}}
{{- end -}}
{{- if .Values.networkPolicy.enabled -}}
{{- $np := .Values.networkPolicy -}}
{{- if eq $np.apiServerEgress "address" -}}
{{- if not $np.apiServerCIDRs -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerCIDRs is required with apiServerEgress address (an empty list is refused). Cilium does not match an address that belongs to a node (measured in kind, where the API server is a node); on a managed cluster, where the API server is not a node, this has not been measured. apiServerEgress: port (the default) names no address, and cilium selects the API server by entity. Or set networkPolicy.enabled=false and provide your own policy" -}}
{{- end -}}
{{- else if eq $np.apiServerEgress "cilium" -}}
{{- if $np.apiServerCIDRs -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerCIDRs must be empty with apiServerEgress cilium: the rule selects the API server by entity, not by address; use apiServerEgress: address to name addresses" -}}
{{- end -}}
{{- if not (.Capabilities.APIVersions.Has "cilium.io/v2/CiliumNetworkPolicy") -}}
{{- fail "krateo-certificate-probe: apiServerEgress cilium needs Cilium's CiliumNetworkPolicy CRD (cilium.io/v2), which this cluster does not serve; use apiServerEgress: port, or address, or install Cilium" -}}
{{- end -}}
{{- else if eq $np.apiServerEgress "port" -}}
{{- if $np.apiServerCIDRs -}}
{{- fail "krateo-certificate-probe: networkPolicy.apiServerCIDRs must be empty with apiServerEgress port: the port form names no address; use apiServerEgress: address to name them" -}}
{{- end -}}
{{- $lp := list -}}
{{- range $np.ports -}}{{- $lp = append $lp (int .) -}}{{- end -}}
{{- range $p := $np.apiServerPorts -}}
{{- if or (eq (int $p) 443) (has (int $p) $lp) -}}
{{- fail (printf "krateo-certificate-probe: networkPolicy.apiServerPorts lists %d with apiServerEgress port: a port with no address would lift the block on private addresses (networkPolicy.except) for the listeners' port, which protects against a route that points at an inner address. Name the API server's own port (usually 6443), or use apiServerEgress: address, or your own policy (networkPolicy.enabled=false). A platform whose API server listens on 443 needs address or its own policy" (int $p)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if .Values.serverAddresses -}}
{{- if not .Values.authorities -}}
{{- fail "krateo-certificate-probe: serverAddresses needs authorities: the chain of a server is judged against the certificates of the CA files named there" -}}
{{- end -}}
{{- end -}}
{{- if .Values.jwksDuplicates.enabled -}}
{{- $j := .Values.jwksDuplicates -}}
{{- if gt (mul (int $j.maxPlatforms) (int $j.totalTimeoutSeconds)) (int $j.activeDeadlineSeconds) -}}
{{- fail (printf "krateo-certificate-probe: jwksDuplicates.maxPlatforms %d x totalTimeoutSeconds %d = %d s does not fit in jwksDuplicates.activeDeadlineSeconds %d; lower the first two or raise the third" (int $j.maxPlatforms) (int $j.totalTimeoutSeconds) (mul (int $j.maxPlatforms) (int $j.totalTimeoutSeconds)) (int $j.activeDeadlineSeconds)) -}}
{{- end -}}
{{- $names := dict -}}
{{- range $j.extraPlatforms -}}
{{- if hasKey $names .name -}}
{{- fail (printf "krateo-certificate-probe: jwksDuplicates.extraPlatforms names %q twice: a platform must be listed once, or it would be compared with itself" .name) -}}
{{- end -}}
{{- $_ := set $names .name true -}}
{{- end -}}
{{- end -}}
{{- if and .Values.trust.caConfigMap.name (not .Values.trust.caConfigMap.key) -}}
{{- fail "krateo-certificate-probe: trust.caConfigMap.key is empty" -}}
{{- end -}}
{{- end -}}
