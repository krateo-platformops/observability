{{- /* THE ADDRESS OF THE READERS THAT TAKE IT FROM A SECRET (value clickhouseEndpoints, 0.1.148): clickhouse-portal-endpoint and clickhouse-sandbox-endpoint,
       each with a switch of its own. Off: http on 8123 and no further key. On: https on 8443 and the key certificate-authority-data, both or the render fails. */}}

{{- /* "true" when the switch of one Secret is on, else "". Arguments: root, name (portal or sandbox). Nil-safe: an old values file without the block renders as before. */}}
{{- define "krateo-observability.endpointTlsOn" -}}
{{- $one := get (.root.Values.clickhouseEndpoints | default dict) .name | default dict -}}
{{- if get (get $one "tls" | default dict) "enabled" }}true{{ end -}}
{{- end }}

{{- /* The CA as PEM text: clickhouseEndpoints.caCertificate when it is set, else the key of the ConfigMap in the release's namespace (lookup). Only whole CERTIFICATE blocks are
       taken over, so nothing else that stands in the text reaches the Secret. A block is what Go's encoding/pem reads: the BEGIN line and the END line alone on their lines and not indented, and between
       them lines that are base64 together (a block on one line is none for it). Whether it is a certificate inside is not looked at. Fails, and never answers with an empty text. Arguments: root, name. */}}
{{- define "krateo-observability.endpointCa" -}}
{{- $v := .root.Values.clickhouseEndpoints | default dict -}}
{{- $switch := printf "clickhouseEndpoints.%s.tls.enabled" .name -}}
{{- $chl := get (.root.Values.clickstack | default dict) "clickhouse" | default dict -}}
{{- $set := get (get (get $chl "cluster" | default dict) "spec" | default dict) "settings" | default dict -}}
{{- if not (get (get $set "tls" | default dict) "enabled") -}}
{{- fail (printf "%s is true but clickstack.clickhouse.cluster.spec.settings.tls.enabled is not: ClickHouse does not listen on 8443 then, and the reader of this Secret would reach nothing. Switch ClickHouse's own TLS on first (docs/clickhouse-tls.md); on the way back switch this off first" $switch) -}}
{{- end -}}
{{- $ref := get $v "caConfigMap" | default dict -}}
{{- $name := get $ref "name" | default "" -}}
{{- $key := get $ref "key" | default "ca.crt" -}}
{{- $pem := get $v "caCertificate" | default "" -}}
{{- $from := "clickhouseEndpoints.caCertificate" -}}
{{- if not (trim $pem) -}}
{{- if not $name -}}
{{- fail (printf "%s is true and no CA is named: set clickhouseEndpoints.caConfigMap.name (a ConfigMap in the release's namespace) or clickhouseEndpoints.caCertificate" $switch) -}}
{{- end -}}
{{- $from = printf "key %s of ConfigMap %s" $key $name -}}
{{- $found := lookup "v1" "ConfigMap" .root.Release.Namespace $name -}}
{{- if not $found -}}
{{- fail (printf "%s is true but ConfigMap %q does not exist in namespace %s, or this render has no cluster to ask (helm template). The Secret holds the CA itself, so it is not written without one. Create the ConfigMap first, or give the CA as text in clickhouseEndpoints.caCertificate" $switch $name .root.Release.Namespace) -}}
{{- end -}}
{{- $pem = get (get $found "data" | default dict) $key | default "" -}}
{{- end -}}
{{- $pem = regexReplaceAll "(?m)[ \\t]+$" ($pem | replace "\r\n" "\n") "" -}}
{{- $blocks := regexFindAll "(?m)^-----BEGIN CERTIFICATE-----\\n(?:[A-Za-z0-9+/=]+\\n)+-----END CERTIFICATE-----$" $pem -1 -}}
{{- $broken := false -}}
{{- range $blocks -}}
{{- if not (regexMatch "^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{4}|[A-Za-z0-9+/]{3}=|[A-Za-z0-9+/]{2}==)$" (regexReplaceAll "-----[A-Z ]+-----|\\n" . "")) }}{{ $broken = true }}{{ end -}}
{{- end -}}
{{- if or (not $blocks) (ne (len $blocks) (len (regexFindAll "-----BEGIN CERTIFICATE-----" $pem -1))) $broken -}}
{{- fail (printf "%s is true but %s holds no certificate in PEM form, or one that is not whole. The BEGIN line, lines of base64 and the END line each need a line of their own, not indented. The Secret is not written without a CA" $switch $from) -}}
{{- end -}}
{{- join "\n" $blocks }}
{{ end }}
