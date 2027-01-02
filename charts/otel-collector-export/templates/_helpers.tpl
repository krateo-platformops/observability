{{/*
The Service, Deployment, ServiceAccount, ConfigMap and NetworkPolicy all carry this one name. It is a contract
with the senders (values.yaml), so it is fixed here and not derived from the release name.
*/}}
{{- define "otel-collector-export.fullname" -}}
krateo-otel-export
{{- end }}

{{- define "otel-collector-export.selectorLabels" -}}
app.kubernetes.io/name: otel-collector-export
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* The pod label a sender's own NetworkPolicy can select this collector by; a contract, like the Service name. */}}
{{- define "otel-collector-export.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "otel-collector-export.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: krateo
app.kubernetes.io/component: krateo-otel-export
{{- end }}

{{- define "otel-collector-export.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}

{{/*
The checked form of `externalSecrets`, as a JSON list. EVERY mistake in it fails the render here, with the item and the
key named. Each item is one ExternalSecret that creates the Secret `name`:
  name, storeName, storeKind, refreshInterval, data[] {secretKey, key, property}
`property` is "" when not set (the template then leaves it out). Defaults are applied here, not in values.yaml,
because Helm replaces a list whole.
*/}}
{{- define "otel-collector-export.externalSecrets" -}}
{{- $list := .Values.externalSecrets -}}
{{- if kindIs "invalid" $list -}}{{- $list = list -}}{{- end -}}
{{- if not (kindIs "slice" $list) -}}
{{- fail "otel-collector-export: externalSecrets must be a list of objects." -}}
{{- end -}}
{{- $names := dict -}}
{{- $out := list -}}
{{- range $i, $it := $list -}}
{{- $at := printf "externalSecrets[%d]" $i -}}
{{- if not (kindIs "map" $it) -}}{{- fail (printf "otel-collector-export: %s must be an object." $at) -}}{{- end -}}
{{- $name := "" -}}
{{- if hasKey $it "name" -}}{{- $name = $it.name -}}{{- end -}}
{{- if not (and (kindIs "string" $name) (regexMatch "^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$" $name)) -}}
{{- fail (printf "otel-collector-export: %s.name %s is required and must be a valid Secret name (lower-case letters, digits, '-' and '.', starting and ending with a letter or digit)." $at (toString $name | quote)) -}}
{{- end -}}
{{- $at = printf "externalSecrets[%d] (%s)" $i $name -}}
{{- if hasKey $names $name -}}
{{- fail (printf "otel-collector-export: %s: the name %q is used twice; each item creates one Secret." $at $name) -}}
{{- end -}}
{{- $_ := set $names $name true -}}
{{- $store := dict -}}
{{- if kindIs "map" $it.storeRef -}}{{- $store = $it.storeRef -}}{{- end -}}
{{- $storeName := $store.name | default "" -}}
{{- if not (and (kindIs "string" $storeName) $storeName) -}}
{{- fail (printf "otel-collector-export: %s.storeRef.name is required: the secret store the values are read from." $at) -}}
{{- end -}}
{{- $storeKind := $store.kind | default "ClusterSecretStore" -}}
{{- if not (kindIs "string" $storeKind) -}}{{- fail (printf "otel-collector-export: %s.storeRef.kind must be a string." $at) -}}{{- end -}}
{{- $refresh := $it.refreshInterval | default "1h" -}}
{{- if not (kindIs "string" $refresh) -}}{{- fail (printf "otel-collector-export: %s.refreshInterval must be a duration string such as 1h." $at) -}}{{- end -}}
{{- if not (and (kindIs "slice" $it.data) $it.data) -}}
{{- fail (printf "otel-collector-export: %s.data is required: a non-empty list of {secretKey, remoteRef: {key, property}}; a Secret with no keys is of no use." $at) -}}
{{- end -}}
{{- $keys := dict -}}
{{- $data := list -}}
{{- range $j, $e := $it.data -}}
{{- $eat := printf "%s.data[%d]" $at $j -}}
{{- if not (kindIs "map" $e) -}}{{- fail (printf "otel-collector-export: %s must be an object with secretKey and remoteRef." $eat) -}}{{- end -}}
{{- $sk := $e.secretKey | default "" -}}
{{- if not (and (kindIs "string" $sk) (regexMatch "^[-._[:alnum:]]+$" $sk)) -}}
{{- fail (printf "otel-collector-export: %s.secretKey %s is required and must be a valid Secret key name." $eat (toString $sk | quote)) -}}
{{- end -}}
{{- if hasKey $keys $sk -}}
{{- fail (printf "otel-collector-export: %s: the secretKey %q is listed twice in this item." $eat $sk) -}}
{{- end -}}
{{- $_ := set $keys $sk true -}}
{{- $rr := dict -}}
{{- if kindIs "map" $e.remoteRef -}}{{- $rr = $e.remoteRef -}}{{- end -}}
{{- $rk := $rr.key | default "" -}}
{{- if not (and (kindIs "string" $rk) $rk) -}}
{{- fail (printf "otel-collector-export: %s.remoteRef.key is required: the entry in the secret store." $eat) -}}
{{- end -}}
{{- $prop := $rr.property | default "" -}}
{{- if not (kindIs "string" $prop) -}}{{- fail (printf "otel-collector-export: %s.remoteRef.property must be a string." $eat) -}}{{- end -}}
{{- $data = append $data (dict "secretKey" $sk "key" $rk "property" $prop) -}}
{{- end -}}
{{- $out = append $out (dict "name" $name "storeName" $storeName "storeKind" $storeKind "refreshInterval" $refresh "data" $data) -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/*
The checked, completed form of `destinations` and `scope`, as JSON. EVERY mistake in them fails the render here,
with the entry and the key named, so nothing wrong reaches a ConfigMap. Defaults are applied here and not in
values.yaml, because Helm replaces a list whole: an entry the user writes never merges with a default entry.

  destinations[]  name, endpoint, protocol, signals[], compression, timeout,
                  headers[] {name, env, secretName, secretKey}   env = the pod's variable that carries the value
                  insecure, skipVerify, ca {name, key} | null, cert {name, certKey, keyKey} | null
  namespaces[]    the scope's full-match RE2 patterns (the release namespace, quoted, when none are listed)
  exclude[]       {attribute, matches}: a resource carrying the attribute (matching `matches`, when set) never leaves
  unscoped        bool
*/}}
{{- define "otel-collector-export.model" -}}
{{- $dests := .Values.destinations -}}
{{- if not $dests -}}
{{- fail "otel-collector-export: destinations is empty. List at least one destination (name, endpoint, and the signals it takes); with none, nothing would be exported. See docs/export.md." -}}
{{- end -}}
{{- if not (kindIs "slice" $dests) -}}
{{- fail "otel-collector-export: destinations must be a list of destination objects." -}}
{{- end -}}
{{- /* The Secrets this chart creates (externalSecrets): name -> the keys it produces. A destination may name one of them. */ -}}
{{- $esKeys := dict -}}
{{- range $es := include "otel-collector-export.externalSecrets" . | fromJsonArray -}}
{{- $ks := list -}}
{{- range $e := $es.data -}}{{- $ks = append $ks $e.secretKey -}}{{- end -}}
{{- $_ := set $esKeys $es.name $ks -}}
{{- end -}}
{{- $seen := dict -}}
{{- $out := list -}}
{{- range $i, $d := $dests -}}
{{- $at := printf "destinations[%d]" $i -}}
{{- if not (kindIs "map" $d) -}}
{{- fail (printf "otel-collector-export: %s must be an object." $at) -}}
{{- end -}}
{{- $name := "" -}}
{{- if hasKey $d "name" -}}{{- $name = $d.name -}}{{- end -}}
{{- if not (and (kindIs "string" $name) (regexMatch "^[a-z0-9]([a-z0-9-]{0,28}[a-z0-9])?$" $name)) -}}
{{- fail (printf "otel-collector-export: %s.name %s is not valid: use 1 to 30 characters, lower-case letters, digits and '-', starting and ending with a letter or digit." $at (toString $name | quote)) -}}
{{- end -}}
{{- $at = printf "destinations[%d] (%s)" $i $name -}}
{{- if hasKey $seen $name -}}
{{- fail (printf "otel-collector-export: %s: the name %q is used twice; names must be unique." $at $name) -}}
{{- end -}}
{{- $_ := set $seen $name true -}}

{{- $protocol := "http" -}}
{{- if and (hasKey $d "protocol") (not (kindIs "invalid" $d.protocol)) -}}{{- $protocol = $d.protocol -}}{{- end -}}
{{- if not (has $protocol (list "http" "grpc")) -}}
{{- fail (printf "otel-collector-export: %s.protocol %s is not valid: use http or grpc." $at (toString $protocol | quote)) -}}
{{- end -}}

{{- $endpoint := "" -}}
{{- if hasKey $d "endpoint" -}}{{- $endpoint = $d.endpoint -}}{{- end -}}
{{- if not (and (kindIs "string" $endpoint) $endpoint) -}}
{{- fail (printf "otel-collector-export: %s.endpoint is required." $at) -}}
{{- end -}}
{{- if eq $protocol "http" -}}
{{- if not (regexMatch "^https?://[^/?#@[:space:]]+([/][^[:space:]]*)?$" $endpoint) -}}
{{- fail (printf "otel-collector-export: %s.endpoint %q is not valid for protocol http: it must be a URL, https://host[:port][/path] (or http://), with no user name or password in it." $at $endpoint) -}}
{{- end -}}
{{- else -}}
{{- if not (regexMatch "^(\\[[0-9a-fA-F:.]+\\]|[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?):[0-9]{1,5}$" $endpoint) -}}
{{- fail (printf "otel-collector-export: %s.endpoint %q is not valid for protocol grpc: it must be host:port, with no scheme (https:// belongs to protocol http)." $at $endpoint) -}}
{{- end -}}
{{- end -}}

{{- $signals := list "logs" "metrics" "traces" -}}
{{- if and (hasKey $d "signals") (not (kindIs "invalid" $d.signals)) -}}
{{- if not (and (kindIs "slice" $d.signals) $d.signals) -}}
{{- fail (printf "otel-collector-export: %s.signals must be a non-empty list of logs, metrics, traces, audit (omit it for logs, metrics, traces)." $at) -}}
{{- end -}}
{{- $signals = $d.signals -}}
{{- end -}}
{{- $sigSeen := dict -}}
{{- range $s := $signals -}}
{{- if not (has $s (list "logs" "metrics" "traces" "audit")) -}}
{{- fail (printf "otel-collector-export: %s.signals: %s is not a signal; use logs, metrics, traces or audit." $at (toString $s | quote)) -}}
{{- end -}}
{{- if hasKey $sigSeen $s -}}
{{- fail (printf "otel-collector-export: %s.signals lists %s twice." $at $s) -}}
{{- end -}}
{{- $_ := set $sigSeen $s true -}}
{{- end -}}

{{- $compression := "gzip" -}}
{{- if and (hasKey $d "compression") (not (kindIs "invalid" $d.compression)) -}}{{- $compression = $d.compression -}}{{- end -}}
{{- if not (has $compression (list "gzip" "none")) -}}
{{- fail (printf "otel-collector-export: %s.compression %s is not valid: use gzip or none." $at (toString $compression | quote)) -}}
{{- end -}}
{{- $timeout := "10s" -}}
{{- if and (hasKey $d "timeout") (not (kindIs "invalid" $d.timeout)) -}}{{- $timeout = $d.timeout -}}{{- end -}}
{{- if not (and (kindIs "string" $timeout) (regexMatch "^[1-9][0-9]*(ms|s|m)$" $timeout)) -}}
{{- fail (printf "otel-collector-export: %s.timeout %s is not valid: use a duration such as 10s." $at (toString $timeout | quote)) -}}
{{- end -}}

{{- $tls := dict -}}
{{- if and (hasKey $d "tls") (not (kindIs "invalid" $d.tls)) -}}
{{- if not (kindIs "map" $d.tls) -}}{{- fail (printf "otel-collector-export: %s.tls must be an object." $at) -}}{{- end -}}
{{- $tls = $d.tls -}}
{{- end -}}
{{- $insecure := false -}}
{{- if hasKey $tls "insecure" -}}{{- $insecure = $tls.insecure -}}{{- end -}}
{{- $skip := false -}}
{{- if hasKey $tls "insecureSkipVerify" -}}{{- $skip = $tls.insecureSkipVerify -}}{{- end -}}
{{- if not (and (kindIs "bool" $insecure) (kindIs "bool" $skip)) -}}
{{- fail (printf "otel-collector-export: %s.tls.insecure and tls.insecureSkipVerify must be true or false." $at) -}}
{{- end -}}
{{- $ca := dict -}}
{{- if and (hasKey $tls "caSecretRef") (kindIs "map" $tls.caSecretRef) -}}{{- $ca = $tls.caSecretRef -}}{{- end -}}
{{- $caName := $ca.name | default "" -}}
{{- $caKey := $ca.key | default "" -}}
{{- if or (and $caName (not $caKey)) (and $caKey (not $caName)) -}}
{{- fail (printf "otel-collector-export: %s.tls.caSecretRef needs both name and key (or neither)." $at) -}}
{{- end -}}
{{- $cc := dict -}}
{{- if and (hasKey $tls "clientCertSecretRef") (kindIs "map" $tls.clientCertSecretRef) -}}{{- $cc = $tls.clientCertSecretRef -}}{{- end -}}
{{- $ccName := $cc.name | default "" -}}
{{- $ccCert := $cc.certKey | default "tls.crt" -}}
{{- $ccKey := $cc.keyKey | default "tls.key" -}}
{{- range $k := list $caKey $ccCert $ccKey -}}
{{- if and $k (not (regexMatch "^[-._[:alnum:]]+$" $k)) -}}
{{- fail (printf "otel-collector-export: %s.tls: the Secret key %q is not a valid Secret key name." $at $k) -}}
{{- end -}}
{{- end -}}
{{- if and (eq $protocol "http") $insecure -}}
{{- fail (printf "otel-collector-export: %s.tls.insecure is for protocol grpc only; for protocol http, write the endpoint as http://... (and note that headers are refused on a plaintext destination)." $at) -}}
{{- end -}}
{{- $reload := "" -}}
{{- if and (hasKey $tls "reloadInterval") (not (kindIs "invalid" $tls.reloadInterval)) -}}{{- $reload = $tls.reloadInterval -}}{{- end -}}
{{- if $reload -}}
{{- if not (and (kindIs "string" $reload) (regexMatch "^[1-9][0-9]*(s|m|h)$" $reload)) -}}
{{- fail (printf "otel-collector-export: %s.tls.reloadInterval %s is not valid: use a duration such as 5m." $at (toString $reload | quote)) -}}
{{- end -}}
{{- if not $ccName -}}
{{- fail (printf "otel-collector-export: %s.tls.reloadInterval is set without tls.clientCertSecretRef: only the client certificate is read again, never the CA." $at) -}}
{{- end -}}
{{- end -}}
{{- $plain := or (and (eq $protocol "grpc") $insecure) (and (eq $protocol "http") (hasPrefix "http://" $endpoint)) -}}
{{- if and $plain (or $caName $ccName $skip) -}}
{{- fail (printf "otel-collector-export: %s sends in plaintext (tls.insecure, or an http:// endpoint), so it cannot also set a CA, a client certificate or insecureSkipVerify: they would be ignored." $at) -}}
{{- end -}}

{{- $headers := list -}}
{{- if and (hasKey $d "headers") (not (kindIs "invalid" $d.headers)) -}}
{{- if not (kindIs "slice" $d.headers) -}}{{- fail (printf "otel-collector-export: %s.headers must be a list." $at) -}}{{- end -}}
{{- $hSeen := dict -}}
{{- range $j, $h := $d.headers -}}
{{- $hat := printf "%s.headers[%d]" $at $j -}}
{{- if not (kindIs "map" $h) -}}{{- fail (printf "otel-collector-export: %s must be an object with name and secretKeyRef." $hat) -}}{{- end -}}
{{- $hn := $h.name | default "" -}}
{{- if not (and (kindIs "string" $hn) (regexMatch "^[A-Za-z0-9][A-Za-z0-9-]*$" $hn)) -}}
{{- fail (printf "otel-collector-export: %s.name %s is not a valid header name." $hat (toString $hn | quote)) -}}
{{- end -}}
{{- if hasKey $hSeen (lower $hn) -}}
{{- fail (printf "otel-collector-export: %s: the header %s is listed twice." $hat $hn) -}}
{{- end -}}
{{- $_ := set $hSeen (lower $hn) true -}}
{{- $ref := dict -}}
{{- if kindIs "map" $h.secretKeyRef -}}{{- $ref = $h.secretKeyRef -}}{{- end -}}
{{- if not (and $ref.name $ref.key) -}}
{{- fail (printf "otel-collector-export: %s.secretKeyRef needs a name and a key: a header's value comes from a Secret and is never written in values." $hat) -}}
{{- end -}}
{{- $headers = append $headers (dict "name" $hn "env" (printf "OTLP_EXPORT_%s_H%d" (upper (replace "-" "_" $name)) $j) "secretName" $ref.name "secretKey" $ref.key) -}}
{{- end -}}
{{- end -}}
{{- if and $headers $plain -}}
{{- fail (printf "otel-collector-export: %s sends headers in plaintext (tls.insecure, or an http:// endpoint). A header is a credential: use https:// (protocol http) or TLS (protocol grpc), or remove the headers." $at) -}}
{{- end -}}

{{- /* A reference to a Secret this chart renders must name a key the item produces: otherwise the pod would never start. */ -}}
{{- $refs := list -}}
{{- range $h := $headers -}}{{- $refs = append $refs (list (printf "headers %s secretKeyRef" $h.name) $h.secretName $h.secretKey) -}}{{- end -}}
{{- if $caName -}}{{- $refs = append $refs (list "tls.caSecretRef" $caName $caKey) -}}{{- end -}}
{{- if $ccName -}}
{{- $refs = append $refs (list "tls.clientCertSecretRef.certKey" $ccName $ccCert) -}}
{{- $refs = append $refs (list "tls.clientCertSecretRef.keyKey" $ccName $ccKey) -}}
{{- end -}}
{{- range $r := $refs -}}
{{- $rn := index $r 1 -}}
{{- $rk := index $r 2 -}}
{{- if and (hasKey $esKeys $rn) (not (has $rk (index $esKeys $rn))) -}}
{{- fail (printf "otel-collector-export: %s: %s names the key %q of the Secret %q, which externalSecrets creates with the keys %s only; the pod would not start. Add the key to that item or correct the reference." $at (index $r 0) $rk $rn (join ", " (index $esKeys $rn))) -}}
{{- end -}}
{{- end -}}

{{- $caOut := dict -}}
{{- if $caName -}}{{- $caOut = dict "name" $caName "key" $caKey -}}{{- end -}}
{{- $ccOut := dict -}}
{{- if $ccName -}}{{- $ccOut = dict "name" $ccName "certKey" $ccCert "keyKey" $ccKey -}}{{- end -}}
{{- $out = append $out (dict "name" $name "endpoint" $endpoint "protocol" $protocol "signals" $signals "compression" $compression "timeout" $timeout "headers" $headers "insecure" $insecure "skipVerify" $skip "ca" $caOut "cert" $ccOut "reload" $reload) -}}
{{- end -}}

{{- $scope := dict -}}
{{- if kindIs "map" .Values.scope -}}{{- $scope = .Values.scope -}}{{- end -}}
{{- $ns := list -}}
{{- if kindIs "slice" $scope.namespaces -}}{{- $ns = $scope.namespaces -}}{{- end -}}
{{- if not $ns -}}{{- $ns = list (regexQuoteMeta .Release.Namespace) -}}{{- end -}}
{{- $nsSeen := dict -}}
{{- range $n := $ns -}}
{{- if not (and (kindIs "string" $n) $n) -}}
{{- fail (printf "otel-collector-export: scope.namespaces: %s is not a pattern; list full-match RE2 patterns (a plain namespace name matches itself)." (toString $n | quote)) -}}
{{- end -}}
{{- /* mustRegexMatch fails the render on a pattern RE2 cannot parse, and Go's message names the pattern. */ -}}
{{- $_ := mustRegexMatch $n "" -}}
{{- if hasKey $nsSeen $n -}}
{{- fail (printf "otel-collector-export: scope.namespaces lists %q twice." $n) -}}
{{- end -}}
{{- $_ := set $nsSeen $n true -}}
{{- end -}}
{{- $exclude := list -}}
{{- if and (hasKey $scope "exclude") (not (kindIs "invalid" $scope.exclude)) -}}
{{- if not (kindIs "slice" $scope.exclude) -}}{{- fail "otel-collector-export: scope.exclude must be a list of {attribute, matches} objects." -}}{{- end -}}
{{- range $i, $x := $scope.exclude -}}
{{- $at := printf "scope.exclude[%d]" $i -}}
{{- if not (kindIs "map" $x) -}}{{- fail (printf "otel-collector-export: %s must be an object with attribute and, optionally, matches." $at) -}}{{- end -}}
{{- $attr := $x.attribute | default "" -}}
{{- if not (and (kindIs "string" $attr) $attr) -}}
{{- fail (printf "otel-collector-export: %s.attribute is required: the name of a resource attribute." $at) -}}
{{- end -}}
{{- $m := "" -}}
{{- if and (hasKey $x "matches") (not (kindIs "invalid" $x.matches)) -}}
{{- if not (and (kindIs "string" $x.matches) $x.matches) -}}
{{- fail (printf "otel-collector-export: %s.matches must be a non-empty full-match RE2 pattern (omit it to exclude on the attribute's presence)." $at) -}}
{{- end -}}
{{- $m = $x.matches -}}
{{- $_ := mustRegexMatch $m "" -}}
{{- end -}}
{{- $exclude = append $exclude (dict "attribute" $attr "matches" $m) -}}
{{- end -}}
{{- end -}}
{{- /* scope.include: a resource leaves only if EVERY entry matches (a missing attribute does not match). Same entry shape as exclude. */ -}}
{{- $include := list -}}
{{- if and (hasKey $scope "include") (not (kindIs "invalid" $scope.include)) -}}
{{- if not (kindIs "slice" $scope.include) -}}{{- fail "otel-collector-export: scope.include must be a list of {attribute, matches} objects." -}}{{- end -}}
{{- range $i, $x := $scope.include -}}
{{- $at := printf "scope.include[%d]" $i -}}
{{- if not (kindIs "map" $x) -}}{{- fail (printf "otel-collector-export: %s must be an object with attribute and, optionally, matches." $at) -}}{{- end -}}
{{- $attr := $x.attribute | default "" -}}
{{- if not (and (kindIs "string" $attr) $attr) -}}
{{- fail (printf "otel-collector-export: %s.attribute is required: the name of a resource attribute." $at) -}}
{{- end -}}
{{- $m := "" -}}
{{- if and (hasKey $x "matches") (not (kindIs "invalid" $x.matches)) -}}
{{- if not (and (kindIs "string" $x.matches) $x.matches) -}}
{{- fail (printf "otel-collector-export: %s.matches must be a non-empty full-match RE2 pattern (omit it to require the attribute's presence)." $at) -}}
{{- end -}}
{{- $m = $x.matches -}}
{{- $_ := mustRegexMatch $m "" -}}
{{- end -}}
{{- /* signals: the kinds this entry applies to (logs, metrics, traces; audit records are log records and follow logs). Omitted = all three. */ -}}
{{- $sig := list -}}
{{- if and (hasKey $x "signals") (not (kindIs "invalid" $x.signals)) -}}
{{- if not (and (kindIs "slice" $x.signals) $x.signals) -}}{{- fail (printf "otel-collector-export: %s.signals must be a non-empty list of logs, metrics or traces (omit it to apply to all three)." $at) -}}{{- end -}}
{{- range $v := $x.signals -}}
{{- if not (has $v (list "logs" "metrics" "traces")) -}}{{- fail (printf "otel-collector-export: %s.signals has %v: allowed are logs, metrics and traces (audit records follow logs)." $at $v) -}}{{- end -}}
{{- if has $v $sig -}}{{- fail (printf "otel-collector-export: %s.signals lists %v twice." $at $v) -}}{{- end -}}
{{- $sig = append $sig $v -}}
{{- end -}}
{{- end -}}
{{- $include = append $include (dict "attribute" $attr "matches" $m "signals" $sig) -}}
{{- end -}}
{{- end -}}
{{- /* fields: the per-kind allow lists. A kind that is not listed is untouched; a kind that is listed keeps ONLY what it allows. */ -}}
{{- $fields := dict -}}
{{- if and (not (kindIs "invalid" .Values.fields)) (not (kindIs "map" .Values.fields)) -}}
{{- fail "otel-collector-export: fields must be an object with the kinds logs, metrics, traces and audit as keys." -}}
{{- end -}}
{{- $fraw := .Values.fields | default dict -}}
{{- $listKeys := dict "logs" (list "resourceAttributes" "attributes") "audit" (list "resourceAttributes" "attributes") "traces" (list "resourceAttributes" "attributes") "metrics" (list "resourceAttributes" "attributes" "names") -}}
{{- $boolKeys := dict "logs" (list "body" "scope" "metadata") "audit" (list "body" "scope" "metadata") "traces" (list "spanName" "events" "links" "statusMessage" "scope" "metadata") "metrics" (list "scope" "metadata" "exemplars") -}}
{{- $sigOn := dict -}}
{{- range $dd := $out -}}{{- range $sg := $dd.signals -}}{{- $_ := set $sigOn $sg true -}}{{- end -}}{{- end -}}
{{- range $k, $v := $fraw -}}
{{- if not (hasKey $listKeys $k) -}}
{{- fail (printf "otel-collector-export: fields.%s is not a kind; use logs, metrics, traces or audit." $k) -}}
{{- end -}}
{{- if not (hasKey $sigOn $k) -}}
{{- fail (printf "otel-collector-export: fields.%s is set but no destination lists the signal %s, so the rule would never run." $k $k) -}}
{{- end -}}
{{- if not (kindIs "map" $v) -}}{{- fail (printf "otel-collector-export: fields.%s must be an object." $k) -}}{{- end -}}
{{- $one := dict -}}
{{- range $kk, $vv := $v -}}
{{- if not (or (has $kk (index $listKeys $k)) (has $kk (index $boolKeys $k))) -}}
{{- fail (printf "otel-collector-export: fields.%s.%s is not a key of this kind; the keys are %s." $k $kk (join ", " (concat (index $listKeys $k) (index $boolKeys $k)))) -}}
{{- end -}}
{{- end -}}
{{- range $lk := index $listKeys $k -}}
{{- $lv := list -}}
{{- if and (hasKey $v $lk) (not (kindIs "invalid" (index $v $lk))) -}}{{- $lv = index $v $lk -}}{{- end -}}
{{- if not (kindIs "slice" $lv) -}}{{- fail (printf "otel-collector-export: fields.%s.%s must be a list of strings." $k $lk) -}}{{- end -}}
{{- $seenL := dict -}}
{{- range $e := $lv -}}
{{- if not (and (kindIs "string" $e) $e) -}}{{- fail (printf "otel-collector-export: fields.%s.%s: %s is not a non-empty string." $k $lk (toString $e | quote)) -}}{{- end -}}
{{- if hasKey $seenL $e -}}{{- fail (printf "otel-collector-export: fields.%s.%s lists %q twice." $k $lk $e) -}}{{- end -}}
{{- $_ := set $seenL $e true -}}
{{- if eq $lk "names" -}}{{- $_ := mustRegexMatch $e "" -}}{{- end -}}
{{- end -}}
{{- if and (eq $lk "names") (not $lv) -}}
{{- fail "otel-collector-export: fields.metrics.names is required and non-empty: a list of full-match RE2 patterns on the metric name. A listed kind keeps only what it allows, so with no name allowed nothing would leave." -}}
{{- end -}}
{{- $_ := set $one $lk $lv -}}
{{- end -}}
{{- range $bk := index $boolKeys $k -}}
{{- $bv := false -}}
{{- if and (hasKey $v $bk) (not (kindIs "invalid" (index $v $bk))) -}}{{- $bv = index $v $bk -}}{{- end -}}
{{- if not (kindIs "bool" $bv) -}}{{- fail (printf "otel-collector-export: fields.%s.%s must be true or false." $k $bk) -}}{{- end -}}
{{- $_ := set $one $bk $bv -}}
{{- end -}}
{{- $_ := set $fields $k $one -}}
{{- end -}}
{{- $unscoped := true -}}
{{- if hasKey $scope "unscoped" -}}{{- $unscoped = $scope.unscoped -}}{{- end -}}
{{- if not (kindIs "bool" $unscoped) -}}
{{- fail "otel-collector-export: scope.unscoped must be true or false." -}}
{{- end -}}
{{- dict "destinations" $out "namespaces" $ns "exclude" $exclude "include" $include "fields" $fields "separateUnverified" (eq (toString (.Values.separateUnverifiedFilter | default false)) "true") "unscoped" $unscoped | toJson -}}
{{- end }}

{{/* Where a destination's CA bundle and client certificate are mounted in the pod. */}}
{{/*
GOMEMLIMIT: 80% of the container's memory limit, as the upstream chart does; the runtime collects harder before it gets there. Only Mi and Gi
limits are understood; any other unit, or no limit, leaves it unset.
*/}}
{{- define "otel-collector-export.goMemLimit" -}}
{{- $m := dig "limits" "memory" "" (.Values.resources | default dict) | toString }}
{{- if regexMatch "^[1-9][0-9]*Mi$" $m }}{{ div (mul (trimSuffix "Mi" $m | int64) 80) 100 }}MiB
{{- else if regexMatch "^[1-9][0-9]*Gi$" $m }}{{ div (mul (trimSuffix "Gi" $m | int64) 1024 80) 100 }}MiB
{{- end }}
{{- end }}

{{- define "otel-collector-export.caDir" -}}/etc/otel-export/{{ . }}/ca{{- end }}
{{- define "otel-collector-export.certDir" -}}/etc/otel-export/{{ . }}/client{{- end }}

{{/* An OTTL string literal's content: backslash and double quote escaped. */}}
{{- define "otel-collector-export.q" -}}
{{- replace "\"" "\\\"" (replace "\\" "\\\\" .) -}}
{{- end }}

{{/* An OTTL statement that keeps only the listed keys of a map path: keep_keys, or delete_matching_keys with ".*" for an empty list. */}}
{{- define "otel-collector-export.keep" -}}
{{- if .keys -}}
{{- $q := list -}}
{{- range $k := .keys -}}{{- $q = append $q (printf "\"%s\"" (include "otel-collector-export.q" $k)) -}}{{- end -}}
{{- printf "keep_keys(%s, [%s])" .path (join ", " $q) -}}
{{- else -}}
{{- printf "delete_matching_keys(%s, \".*\")" .path -}}
{{- end -}}
{{- end }}

{{/*
Where the collector's own counters of records not delivered go (selfTelemetry), checked, as JSON {endpoint, port, interval}; an empty object while there is no endpoint.
*/}}
{{- define "otel-collector-export.selfTelemetry" -}}
{{- $st := .Values.selfTelemetry | default dict -}}
{{- if and $st.enabled $st.endpoint -}}
{{- if not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?:[0-9]{1,5}$" $st.endpoint) -}}
{{- fail (printf "otel-collector-export: selfTelemetry.endpoint %q must be host:port of an OTLP/gRPC receiver in the cluster, without a scheme." $st.endpoint) -}}
{{- end -}}
{{- dict "endpoint" $st.endpoint "port" (regexFind "[0-9]+$" $st.endpoint | int) "interval" (int ($st.intervalSeconds | default 60)) | toJson -}}
{{- else -}}
{}
{{- end -}}
{{- end }}

{{/*
The queue on disk (delivery.queueStorage), checked, as JSON; nothing while it is off.
Every exporter keeps one queue file per kind it sends (audit records are logs, so logs and audit share one). The sizes follow
otel-collector-daemonset's audit collector: a file may grow to three times its queue, because it also grows while the queue is read
and works in pages of 4 KiB, so the queue reaches its limit before the file does; compaction's thresholds follow the file's size,
because the collector refuses to start with a threshold above it; and the volume holds every file three times: the live one, the
copy compaction writes, and one set aside after damage.
*/}}
{{- define "otel-collector-export.queueStorage" -}}
{{- $s := .Values.delivery.queueStorage | default dict -}}
{{- if $s.enabled -}}
{{- $m := include "otel-collector-export.model" . | fromJson -}}
{{- $files := 0 -}}
{{- range $dest := $m.destinations -}}
{{- $kinds := dict -}}
{{- range $k := $dest.signals -}}{{- $_ := set $kinds (ternary "logs" $k (eq $k "audit")) true -}}{{- end -}}
{{- $files = add $files (len $kinds) -}}
{{- end -}}
{{- $mult := dict "Mi" 1048576 "Gi" 1073741824 "Ti" 1099511627776 -}}
{{- $num := regexFind "^[1-9][0-9]*" (toString $s.size) -}}
{{- $unit := regexFind "(Mi|Gi|Ti)$" (toString $s.size) -}}
{{- if or (not $num) (not $unit) (ne (toString $s.size) (print $num $unit)) -}}
{{- fail (printf "otel-collector-export: delivery.queueStorage.size %q must be a whole number of Mi, Gi or Ti." (toString $s.size)) -}}
{{- end -}}
{{- $volume := mul (int64 $num) (int64 (index $mult $unit)) -}}
{{- $qb := int64 $s.queueBytes -}}
{{- $fileMax := mul $qb 3 -}}
{{- $fileMaxMiB := div $fileMax 1048576 -}}
{{- if lt $fileMaxMiB 10 -}}
{{- fail (printf "otel-collector-export: delivery.queueStorage.queueBytes %d is too small: at least 4194304 (4 MiB) are needed." $qb) -}}
{{- end -}}
{{- $need := mul 3 (mul $files $fileMax) -}}
{{- if gt $need $volume -}}
{{- fail (printf "otel-collector-export: delivery.queueStorage.size %s is too small: %d queue files (one per destination and kind) x 9 x queueBytes %d need %d bytes. Raise size or lower queueBytes." (toString $s.size) $files $qb $need) -}}
{{- end -}}
{{- $rebound := min 100 (max 1 (div $fileMaxMiB 10)) -}}
{{- dict "queueBytes" $qb "startFree" (mul $files $qb) "fileMax" $fileMax "fsync" $s.fsync "reboundNeeded" $rebound "reboundTrigger" (max 1 (div $rebound 10)) | toJson -}}
{{- else -}}
{}
{{- end -}}
{{- end }}

{{/*
The collector's config. Everything a destination needs is written here as a reference: a header value is
${env:NAME} (the pod's variable, from a Secret), a certificate is a file path (a Secret mounted as a file).
No secret value is ever in this text, so it is safe in a ConfigMap.
*/}}
{{- define "otel-collector-export.config" -}}
{{- $m := include "otel-collector-export.model" . | fromJson -}}
{{- $q := .Values.delivery -}}
{{- $disk := include "otel-collector-export.queueStorage" . | fromJson -}}
{{- $extensions := dict "health_check" (dict "endpoint" "${env:MY_POD_IP}:13133") -}}
{{- $extList := list "health_check" -}}
{{- if $disk -}}
{{- $_ := set $extensions "file_storage" (dict
      "directory" "/var/lib/otelcol/queue"
      "create_directory" true
      "directory_permissions" "0700"
      "fsync" $disk.fsync
      "recreate" true
      "max_size" (int64 $disk.fileMax)
      "compaction" (dict "on_start" true "on_rebound" true "directory" "/var/lib/otelcol/queue" "cleanup_on_start" true
                         "rebound_needed_threshold_mib" (int64 $disk.reboundNeeded) "rebound_trigger_threshold_mib" (int64 $disk.reboundTrigger) "check_interval" "5s")) -}}
{{- $extList = append $extList "file_storage" -}}
{{- end -}}
{{- /* THE EXPORT'S MEMORY LIMITS (docs/export.md, "Memory"). The batch step counts records, not bytes, and every consumer makes a second copy of what it
       sends, for each attempt. So an exporter with its queue in memory cuts a batch into requests of at most as many bytes as ONE incoming request
       may have (a record larger than that could not be cut, and cannot come in either). min_size 0: nothing waits to be merged. With the queue on
       disk queueBytes is the bound, and a batch is read back whole. */ -}}
{{- $maxRequestMiB := 4 -}}
{{- $exporters := dict -}}
{{- $bySignal := dict "logs" (list) "metrics" (list) "traces" (list) "audit" (list) -}}
{{- range $dest := $m.destinations -}}
{{- $grpc := eq $dest.protocol "grpc" -}}
{{- $id := printf "%s/%s" (ternary "otlp_grpc" "otlp_http" $grpc) $dest.name -}}
{{- $ex := dict "endpoint" $dest.endpoint "compression" $dest.compression "timeout" $dest.timeout -}}
{{- if $dest.headers -}}
{{- $hs := dict -}}
{{- range $h := $dest.headers -}}{{- $_ := set $hs $h.name (printf "${env:%s}" $h.env) -}}{{- end -}}
{{- $_ := set $ex "headers" $hs -}}
{{- end -}}
{{- $tls := dict -}}
{{- if and $grpc $dest.insecure -}}{{- $_ := set $tls "insecure" true -}}{{- end -}}
{{- if $dest.ca -}}{{- $_ := set $tls "ca_file" (printf "%s/%s" (include "otel-collector-export.caDir" $dest.name) $dest.ca.key) -}}{{- end -}}
{{- if $dest.cert -}}
{{- $_ := set $tls "cert_file" (printf "%s/%s" (include "otel-collector-export.certDir" $dest.name) $dest.cert.certKey) -}}
{{- $_ := set $tls "key_file" (printf "%s/%s" (include "otel-collector-export.certDir" $dest.name) $dest.cert.keyKey) -}}
{{- with $dest.reload -}}{{- $_ := set $tls "reload_interval" . -}}{{- end -}}
{{- end -}}
{{- if $dest.skipVerify -}}{{- $_ := set $tls "insecure_skip_verify" true -}}{{- end -}}
{{- if $tls -}}{{- $_ := set $ex "tls" $tls -}}{{- end -}}
{{- $_ := set $ex "retry_on_failure" (dict "enabled" true "initial_interval" $q.retryInitialInterval "max_interval" $q.retryMaxInterval "max_elapsed_time" $q.retryMaxElapsedTime) -}}
{{- if $disk -}}
{{- $_ := set $ex "sending_queue" (dict "enabled" true "num_consumers" (int64 $q.numConsumers) "sizer" "bytes" "queue_size" (int64 $disk.queueBytes) "block_on_overflow" false "storage" "file_storage") -}}
{{- else -}}
{{- $_ := set $ex "sending_queue" (dict "enabled" true "num_consumers" (int64 $q.numConsumers) "queue_size" (int64 $q.queueSize)
      "batch" (dict "sizer" "bytes" "min_size" 0 "max_size" (mul $maxRequestMiB 1048576))) -}}
{{- end -}}
{{- $_ := set $exporters $id $ex -}}
{{- range $s := $dest.signals -}}
{{- $_ := set $bySignal $s (append (index $bySignal $s) $id) -}}
{{- end -}}
{{- end -}}

{{- /* OTTL string literals: backslash and double quote are escaped. A pattern is anchored here (full match):
       IsMatch is a search, so "a" would otherwise match "ab". */ -}}
{{- $nsAttr := "resource.attributes[\"k8s.namespace.name\"]" -}}
{{- /* BUILT IN, first, not a value: a resource the senders marked krateo.identity.unverified (any value) never leaves.
       The sender could not verify who it came from, so its namespace cannot be trusted for the scope decision. */ -}}
{{- $conds := list "resource.attributes[\"krateo.identity.unverified\"] != nil" -}}
{{- range $x := $m.exclude -}}
{{- $path := printf "resource.attributes[\"%s\"]" (replace "\"" "\\\"" (replace "\\" "\\\\" $x.attribute)) -}}
{{- if $x.matches -}}
{{- $conds = append $conds (printf "%s != nil and IsMatch(String(%s), \"^(?:%s)$\")" $path $path (replace "\"" "\\\"" (replace "\\" "\\\\" $x.matches))) -}}
{{- else -}}
{{- $conds = append $conds (printf "%s != nil" $path) -}}
{{- end -}}
{{- end -}}
{{- $alts := list -}}
{{- range $p := $m.namespaces -}}{{- $alts = append $alts (printf "(?:%s)" (replace "\"" "\\\"" (replace "\\" "\\\\" $p))) -}}{{- end -}}
{{- $conds = append $conds (printf "%s != nil and %s != \"\" and not IsMatch(%s, \"^(?:%s)$\")" $nsAttr $nsAttr $nsAttr (join "|" $alts)) -}}
{{- if not $m.unscoped -}}
{{- $conds = append $conds (printf "%s == nil or %s == \"\"" $nsAttr $nsAttr) -}}
{{- end -}}
{{- /* scope.include: drop the resource unless EVERY entry that applies to the kind matches; a missing attribute does not match. Appended last, so nothing above moves. */ -}}
{{- $kconds := dict "logs" (list) "metrics" (list) "traces" (list) -}}
{{- range $x := $m.include -}}
{{- $path := printf "resource.attributes[\"%s\"]" (replace "\"" "\\\"" (replace "\\" "\\\\" $x.attribute)) -}}
{{- $c := printf "%s == nil" $path -}}
{{- if $x.matches -}}
{{- $c = printf "%s == nil or not IsMatch(String(%s), \"^(?:%s)$\")" $path $path (replace "\"" "\\\"" (replace "\\" "\\\\" $x.matches)) -}}
{{- end -}}
{{- range $k := list "logs" "metrics" "traces" -}}
{{- if or (not $x.signals) (has $k $x.signals) -}}{{- $_ := set $kconds $k (append (index $kconds $k) $c) -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- /* BUILT IN, not a value, logs only: a log record that still carries the field error_full never leaves, on any destination. The node
       agent removes the field at intake; this is the backstop for records that come from somewhere else (docs/error-full.md). Here the
       record is DROPPED, not rewritten: the export sees records it did not shape. The name is a key in the record's or the resource's attributes at any depth (the attributes written as text hold it),
       or appears in the body in any spelling (plain, or with a \uXXXX escape for any of its letters). */ -}}
{{- /* This collector's own counters of records not delivered (selfTelemetry) go to the store. The store's collector may send a copy of all metrics back here; they are not
       for a destination. */ -}}
{{- $self := include "otel-collector-export.selfTelemetry" . | fromJson -}}
{{- if $self -}}
{{- $_ := set $kconds "metrics" (append $kconds.metrics "metric.name == \"krateo_export_records_lost\"") -}}
{{- end -}}
{{- $errFull := "IsMatch(String(attributes), \"error_full\") or IsMatch(String(resource.attributes), \"error_full\") or IsMatch(body.string, \"(?:e|\\\\\\\\u0065)(?:r|\\\\\\\\u0072)(?:r|\\\\\\\\u0072)(?:o|\\\\\\\\u006[fF])(?:r|\\\\\\\\u0072)(?:_|\\\\\\\\u005[fF])(?:f|\\\\\\\\u0066)(?:u|\\\\\\\\u0075)(?:l|\\\\\\\\u006[cC])(?:l|\\\\\\\\u006[cC])\")" -}}
{{- $processors := dict
  "memory_limiter" (dict "check_interval" "1s" "limit_percentage" 80 "spike_limit_percentage" 35)
  "filter/scope" (dict "error_mode" "propagate" "logs" (dict "log_record" (append (concat $conds $kconds.logs) $errFull)) "metrics" (dict "metric" (concat $conds $kconds.metrics)) "traces" (dict "span" (concat $conds $kconds.traces)))
  "batch" (dict "send_batch_size" 2000 "send_batch_max_size" 4000 "timeout" "5s") -}}
{{- /* separateUnverifiedFilter (default false): the marker rule ALSO runs as its own first processor, filter/unverified, so that
       otelcol_processor_filter_{logs,datapoints,spans}_filtered{filter="filter/unverified"} counts, exactly, what the marker refused per kind (audit
       records are log records and add to logs). The rule stays first inside filter/scope too: nothing is weakened, the count is an addition. Off, the render is unchanged. */ -}}
{{- $unvIds := list -}}
{{- if $m.separateUnverified -}}
{{- $unv := list "resource.attributes[\"krateo.identity.unverified\"] != nil" -}}
{{- $_ := set $processors "filter/unverified" (dict "error_mode" "propagate" "logs" (dict "log_record" $unv) "metrics" (dict "metric" $unv) "traces" (dict "span" $unv)) -}}
{{- $unvIds = list "filter/unverified" -}}
{{- end -}}
{{- $chain := concat (list "memory_limiter") $unvIds (list "filter/scope" "batch") -}}
{{- /* fields: after the scope decision (which read the complete data), before batch. Only a listed kind gets its processors. */ -}}
{{- $chains := dict "logs" $chain "metrics" $chain "traces" $chain "audit" $chain -}}
{{- range $kind, $f := $m.fields -}}
{{- $isLog := or (eq $kind "logs") (eq $kind "audit") -}}
{{- $ids := list -}}
{{- if eq $kind "metrics" -}}
{{- $alts := list -}}
{{- range $pt := $f.names -}}{{- $alts = append $alts (printf "(?:%s)" (include "otel-collector-export.q" $pt)) -}}{{- end -}}
{{- $_ := set $processors "filter/names-metrics" (dict "error_mode" "propagate" "metrics" (dict "metric" (list (printf "not IsMatch(metric.name, \"^(?:%s)$\")" (join "|" $alts))))) -}}
{{- $ids = append $ids "filter/names-metrics" -}}
{{- end -}}
{{- /* OTTL (0.158) has no way to remove an exemplar or a span link, only to read them: a span with links, or a data point with exemplars, does not leave unless `links` / `exemplars` is true. */ -}}
{{- if and (eq $kind "traces") (not $f.links) -}}
{{- $_ := set $processors "filter/fields-links" (dict "error_mode" "propagate" "traces" (dict "span" (list "Len(span.links) > 0"))) -}}
{{- $ids = append $ids "filter/fields-links" -}}
{{- end -}}
{{- if and (eq $kind "metrics") (not $f.exemplars) -}}
{{- $_ := set $processors "filter/fields-exemplars" (dict "error_mode" "propagate" "metrics" (dict "datapoint" (list "metric.type != METRIC_DATA_TYPE_SUMMARY and Len(datapoint.exemplars) > 0"))) -}}
{{- $ids = append $ids "filter/fields-exemplars" -}}
{{- end -}}
{{- $res := list (include "otel-collector-export.keep" (dict "path" "resource.attributes" "keys" $f.resourceAttributes)) -}}
{{- $sc := list (include "otel-collector-export.keep" (dict "path" "scope.attributes" "keys" (list))) -}}
{{- if not $f.scope -}}{{- $sc = concat $sc (list "set(scope.name, \"\")" "set(scope.version, \"\")") -}}{{- end -}}
{{- $groups := list (dict "context" "resource" "statements" $res) (dict "context" "scope" "statements" $sc) -}}
{{- $key := "log_statements" -}}
{{- if $isLog -}}
{{- $l := list (include "otel-collector-export.keep" (dict "path" "log.attributes" "keys" $f.attributes)) -}}
{{- if not $f.body -}}{{- $l = append $l "set(log.body, \"\")" -}}{{- end -}}
{{- if not $f.metadata -}}{{- $l = concat $l (list "set(log.severity_text, \"\")" "set(log.event_name, \"\")") -}}{{- end -}}
{{- $groups = append $groups (dict "context" "log" "statements" $l) -}}
{{- else if eq $kind "traces" -}}
{{- $key = "trace_statements" -}}
{{- $t := list (include "otel-collector-export.keep" (dict "path" "span.attributes" "keys" $f.attributes)) -}}
{{- if not $f.spanName -}}{{- $t = append $t "set(span.name, \"\")" -}}{{- end -}}
{{- if not $f.statusMessage -}}{{- $t = append $t "set(span.status.message, \"\")" -}}{{- end -}}
{{- if not $f.metadata -}}{{- $t = append $t "set(span.trace_state, \"\")" -}}{{- end -}}
{{- $groups = append $groups (dict "context" "span" "statements" $t) -}}
{{- /* An event cannot be deleted by a processor: with events false it is emptied (name and attributes), its time and the count remain. */ -}}
{{- $ev := list (include "otel-collector-export.keep" (dict "path" "spanevent.attributes" "keys" (ternary $f.attributes (list) $f.events))) -}}
{{- if not $f.events -}}{{- $ev = append $ev "set(spanevent.name, \"\")" -}}{{- end -}}
{{- $groups = append $groups (dict "context" "spanevent" "statements" $ev) -}}
{{- else -}}
{{- $key = "metric_statements" -}}
{{- $mm := list -}}
{{- if not $f.metadata -}}{{- $mm = list "set(metric.description, \"\")" "set(metric.unit, \"\")" (include "otel-collector-export.keep" (dict "path" "metric.metadata" "keys" (list))) -}}{{- end -}}
{{- if $mm -}}{{- $groups = append $groups (dict "context" "metric" "statements" $mm) -}}{{- end -}}
{{- $groups = append $groups (dict "context" "datapoint" "statements" (list (include "otel-collector-export.keep" (dict "path" "datapoint.attributes" "keys" $f.attributes)))) -}}
{{- end -}}
{{- $_ := set $processors (printf "transform/fields-%s" $kind) (dict "error_mode" "propagate" $key $groups) -}}
{{- $ids = append $ids (printf "transform/fields-%s" $kind) -}}
{{- $_ := set $chains $kind (concat (list "memory_limiter") $unvIds (list "filter/scope") $ids (list "batch")) -}}
{{- end -}}

{{- $receivers := dict -}}
{{- $pipelines := dict -}}
{{- /* The OTLP receiver serves all three signals, always. A signal that no destination lists gets a pipeline of its own that ends in the `nop`
       exporter: the receiver accepts it and discards it, so a sender that forwards that signal anyway (the node agents forward logs and metrics
       to this collector whether or not a destination lists logs) gets an answer instead of "Unimplemented", and counts no failed send. That pipeline
       has no destination exporter, no filter and no pattern: nothing of it can reach a destination, whatever the scope or fields say. The audit
       port is a receiver of its own and keeps being rendered only when a destination lists the audit signal. */ -}}
{{- $_ := set $receivers "otlp" (dict "protocols" (dict "grpc" (dict "endpoint" "${env:MY_POD_IP}:4317" "max_recv_msg_size_mib" $maxRequestMiB))) -}}
{{- range $s := list "logs" "metrics" "traces" -}}
{{- if index $bySignal $s -}}
{{- $_ := set $pipelines $s (dict "receivers" (list "otlp") "processors" (index $chains $s) "exporters" (index $bySignal $s)) -}}
{{- else -}}
{{- $_ := set $exporters "nop" (dict) -}}
{{- $_ := set $pipelines $s (dict "receivers" (list "otlp") "processors" (list "memory_limiter") "exporters" (list "nop")) -}}
{{- end -}}
{{- end -}}
{{- if $bySignal.audit -}}
{{- $_ := set $receivers "otlp/audit" (dict "protocols" (dict "grpc" (dict "endpoint" "${env:MY_POD_IP}:4319" "max_recv_msg_size_mib" $maxRequestMiB))) -}}
{{- $_ := set $pipelines "logs/audit" (dict "receivers" (list "otlp/audit") "processors" (index $chains "audit") "exporters" $bySignal.audit) -}}
{{- end -}}

{{- /* THE COLLECTOR'S OWN COUNTERS OF RECORDS NOT DELIVERED (selfTelemetry): the SDK pushes them to a receiver on the loopback, and a pipeline of their own hands them to a
       collector that writes to the store. Not through a destination, not through the queue on disk, and without a memory limiter, so they still
       leave when the export is what fails. One name, krateo_export_records_lost, not the other collectors' krateo_collector_records_lost: the
       alerts on that one are about data the STORE did not get. Only named labels are kept: the collector also sets server.address, server.port and
       url.path, and the destination's address does not belong in the store. exporter is <type>/<the destination's name>, so a series stays one series.
       A send that the collector's own stop interrupts is counted as failed too, with error.type Shutdown, although the queue on disk keeps the batch
       and the next process sends it. Those points are left out. The collector removes error.type below the telemetry level "detailed", and at that
       level it wants no views or a full list: so the list here is the collector's own one for "normal", without the entry that removes error.type and
       with one for the queue's size histograms, which "normal" does not have. error.type (a gRPC code or a fixed word) and error.permanent stay as
       labels, or two series would become one. */ -}}
{{- $metrics := dict -}}
{{- $readers := list (dict "pull" (dict "exporter" (dict "prometheus" (dict "host" "${env:MY_POD_IP}" "port" 8888)))) -}}
{{- if $self -}}
{{- $own := "otlp_grpc/own.telemetry" -}}
{{- $keep := printf "(IsMatch(metric.name, \"^otelcol_exporter_(send_failed|enqueue_failed)_(log_records|metric_points|spans)$\") and attributes[\"exporter\"] != \"%s\") or (IsMatch(metric.name, \"^otelcol_receiver_(refused|failed)_(log_records|metric_points|spans)$\") and attributes[\"receiver\"] != \"otlp/self\")" $own -}}
{{- $drop := list (printf "not (%s)" $keep) "attributes[\"error.type\"] == \"Shutdown\"" -}}
{{- $readers = append $readers (dict "periodic" (dict "interval" (mul $self.interval 1000) "exporter" (dict "otlp" (dict "protocol" "grpc" "endpoint" "http://127.0.0.1:4327" "insecure" true)))) -}}
{{- $views := list -}}
{{- range $v := list
      (list "go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc" "")
      (list "go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp" "")
      (list "go.opentelemetry.io/collector/processor/processorhelper" "otelcol_processor_internal_duration")
      (list "go.opentelemetry.io/collector/exporter/exporterhelper" "otelcol_exporter_queue_batch_send_size_bytes")
      (list "go.opentelemetry.io/collector/exporter/exporterhelper" "otelcol_exporter_queue_batch_send_size")
      (list "go.opentelemetry.io/collector/exporter/exporterhelper" "otelcol_exporter_enqueue_size*")
      (list "go.opentelemetry.io/collector/processor/batchprocessor" "otelcol_processor_batch_batch_send_size_bytes")
      (list "go.opentelemetry.io/collector/service" "otelcol.*.consumed.size")
      (list "go.opentelemetry.io/collector/service" "otelcol.*.produced.size") -}}
{{- $sel := dict "meter_name" (index $v 0) -}}
{{- if index $v 1 -}}{{- $_ := set $sel "instrument_name" (index $v 1) -}}{{- end -}}
{{- $views = append $views (dict "selector" $sel "stream" (dict "aggregation" (dict "drop" (dict)))) -}}
{{- end -}}
{{- $metrics = dict "level" "detailed" "views" $views -}}
{{- $_ := set $receivers "otlp/self" (dict "protocols" (dict "grpc" (dict "endpoint" "127.0.0.1:4327"))) -}}
{{- $_ := set $processors "filter/self" (dict "error_mode" "ignore" "metrics" (dict "datapoint" $drop)) -}}
{{- $_ := set $processors "transform/self" (dict "error_mode" "ignore" "metric_statements" (list
      (dict "context" "datapoint" "statements" (list
        "set(attributes[\"reason\"], \"send_failed\") where IsMatch(metric.name, \"_send_failed_\")"
        "set(attributes[\"reason\"], \"enqueue_failed\") where IsMatch(metric.name, \"_enqueue_failed_\")"
        "set(attributes[\"reason\"], \"refused\") where IsMatch(metric.name, \"^otelcol_receiver_refused_\")"
        "set(attributes[\"reason\"], \"receiver_failed\") where IsMatch(metric.name, \"^otelcol_receiver_failed_\")"
        "set(attributes[\"signal\"], \"logs\") where IsMatch(metric.name, \"_log_records$\")"
        "set(attributes[\"signal\"], \"metrics\") where IsMatch(metric.name, \"_metric_points$\")"
        "set(attributes[\"signal\"], \"traces\") where IsMatch(metric.name, \"_spans$\")"
        "keep_keys(attributes, [\"reason\", \"signal\", \"exporter\", \"receiver\", \"transport\", \"error.type\", \"error.permanent\"])"))
      (dict "context" "metric" "statements" (list
        "set(name, \"krateo_export_records_lost\")"
        "set(description, \"Records, spans and metric points the export collector gave up, could not queue or refused, cumulative since it started.\")")))) -}}
{{- $_ := set $processors "batch/self" (dict "timeout" "5s") -}}
{{- $_ := set $exporters $own (dict "endpoint" $self.endpoint "tls" (dict "insecure" true) "timeout" "5s"
      "retry_on_failure" (dict "enabled" true "initial_interval" "2s" "max_interval" "10s" "max_elapsed_time" "60s") "sending_queue" (dict "enabled" true "queue_size" 20)) -}}
{{- $_ := set $pipelines "metrics/self" (dict "receivers" (list "otlp/self") "processors" (list "filter/self" "transform/self" "batch/self") "exporters" (list $own)) -}}
{{- end -}}

{{- dict
  "extensions" $extensions
  "receivers" $receivers
  "processors" $processors
  "exporters" $exporters
  "service" (dict
    "extensions" $extList
    "telemetry" (dict
      "resource" (dict "k8s.namespace.name" "${env:OTEL_K8S_NAMESPACE}" "k8s.pod.name" "${env:OTEL_K8S_POD_NAME}" "k8s.pod.ip" "${env:MY_POD_IP}")
      "metrics" (set $metrics "readers" $readers))
    "pipelines" $pipelines)
  | toYaml -}}
{{- end }}

{{/* The ConfigMap object; deployment.yaml hashes this same text for checksum/config. */}}
{{- define "otel-collector-export.configMap" -}}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "otel-collector-export.fullname" . }}
  namespace: {{ .Release.Namespace }}
  labels:
    {{- include "otel-collector-export.labels" . | nindent 4 }}
data:
  relay: |
    {{- include "otel-collector-export.config" . | nindent 4 }}
  {{- if (.Values.delivery.queueStorage | default dict).enabled }}
  queue-file-check.py: |
    {{- .Files.Get "files/queue-file-check.py" | trim | nindent 4 }}
  {{- end }}
{{- end }}
