{{/*
CLICKHOUSE OVER TLS FOR A clickhouse-client SCRIPT (value clickhouse.tls). ONE definition for every chart that runs clickhouse-client:
hack/templates/_clickhouse-client-tls.tpl, copied byte for byte by hack/sync-clickhouse-client.py (CI runs it with --check).

  clickhouse:
    tls:
      enabled: false          # false: the render is exactly what it was without this key
      port: 9440              # the encrypted native port; used instead of clickhouse.port while enabled
      mountPath: /etc/clickhouse-ca
      caConfigMap: {name: "", key: ca.crt}   # the CA, a key of a ConfigMap in the release's namespace

While enabled: CH_PORT is tls.port, the CA is a volume, and a client config file (a ConfigMap this chart renders) is mounted at /etc/clickhouse-client, where
clickhouse-client reads it without an argument: secure, the CA file, verificationMode strict, no other CA trusted. The scripts need no change: they already
pass --port "$CH_PORT".
What is checked: the server's certificate must come from that CA. The server's NAME is not checked by clickhouse-client, not even with strict (measured), so a
certificate of any server of that CA is accepted; nowhere may this be described as a name check. (The Go client of sse-proxy checks both.)
*/}}

{{/* The port a client uses. Argument: the chart's .Values.clickhouse. */}}
{{- define "krateo-clickhouse-client.port" -}}
{{- $t := .tls | default dict -}}
{{- if $t.enabled }}{{ $t.port | default 9440 }}{{ else }}{{ .port }}{{ end -}}
{{- end }}

{{/* Refuses an enabled switch without a CA. Arguments: ch (.Values.clickhouse), who (the chart's name). Renders nothing. */}}
{{- define "krateo-clickhouse-client.guard" -}}
{{- $t := .ch.tls | default dict }}
{{- if and $t.enabled (not (($t.caConfigMap).name)) }}
{{- fail (printf "%s: clickhouse.tls.enabled is true and clickhouse.tls.caConfigMap.name is empty: name the ConfigMap that holds the CA (key %s)" .who (($t.caConfigMap).key | default "ca.crt")) }}
{{- end }}
{{- end }}

{{/* The client config ConfigMap. Arguments: name, namespace, labels (text, already indented for nindent 4 by the caller is NOT needed: plain lines), ch. */}}
{{- define "krateo-clickhouse-client.configMap" -}}
{{- $t := .ch.tls }}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .name }}
  namespace: {{ .namespace }}
  labels:
    {{- .labels | nindent 4 }}
data:
  config.xml: |
    <clickhouse>
      <secure>true</secure>
      <openSSL>
        <client>
          <caConfig>{{ $t.mountPath | default "/etc/clickhouse-ca" }}/{{ ($t.caConfigMap).key | default "ca.crt" }}</caConfig>
          <verificationMode>strict</verificationMode>
          <loadDefaultCAFile>false</loadDefaultCAFile>
        </client>
      </openSSL>
    </clickhouse>
{{- end }}

{{/* Pod volumes, while enabled (empty otherwise). Arguments: ch, cmName (the client config ConfigMap's name). Use: {{- with (include ...) }}{{- . | nindent N }}{{- end }} */}}
{{- define "krateo-clickhouse-client.volumes" -}}
{{- $t := .ch.tls | default dict }}
{{- if $t.enabled }}
- name: clickhouse-ca
  configMap:
    name: {{ ($t.caConfigMap).name }}
    items:
      - key: {{ ($t.caConfigMap).key | default "ca.crt" }}
        path: {{ ($t.caConfigMap).key | default "ca.crt" }}
- name: clickhouse-client
  configMap:
    name: {{ .cmName }}
    items:
      - key: config.xml
        path: config.xml
{{- end }}
{{- end }}

{{/* Container mounts, while enabled (empty otherwise). Argument: the chart's .Values.clickhouse. */}}
{{- define "krateo-clickhouse-client.mounts" -}}
{{- $t := .tls | default dict }}
{{- if $t.enabled }}
- name: clickhouse-ca
  mountPath: {{ $t.mountPath | default "/etc/clickhouse-ca" }}
  readOnly: true
- name: clickhouse-client
  mountPath: /etc/clickhouse-client
  readOnly: true
{{- end }}
{{- end }}
