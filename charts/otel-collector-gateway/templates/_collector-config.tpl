{{/*
This chart renders the collector's ConfigMap itself (configmap.yaml), and the upstream
opentelemetry-collector subchart mounts it (values.yaml: configMap.create false,
configMap.existingName), as otel-collector-tailsampling does. Why: a gateway that takes metrics only must
not carry upstream's default logs and traces pipelines or its jaeger, prometheus and zipkin receivers.
Dropping them with `null` in values.yaml fails under Helm 4.2 and later, which drop a parent chart's own
nulls before the subchart's defaults merge in (upstream Helm change 31979), so they would come back.

Every template here takes the SUBCHART's context: (index .Subcharts "opentelemetry-collector") from
configmap.yaml, and the subchart's own `.` from the podAnnotations checksum (values.yaml), which
upstream renders with tpl. Named templates are shared between a chart and its subcharts, so both
reach these, and both reach upstream's own helpers.
*/}}

{{/*
Upstream 0.170.0's default config entries this collector does not run (upstream values.yaml,
config.receivers.jaeger/otlp/prometheus/zipkin, config.service.pipelines.logs and .traces). This
gateway runs ONE pipeline, metrics, which values.yaml sets whole (a list replaces upstream's).
Each is left out of the config only while it still holds exactly
upstream's default, i.e. nobody set it: a value set under opentelemetry-collector.config.<path> is
kept, as Helm 3 kept a user's value over this chart's old null. If a later upstream version changes
one of these defaults, it no longer matches and appears in the config, and
tests/collector-helm4-render.py fails on it.

A whole receiver is also kept, default or not, while a pipeline names it (an extension: while
service.extensions names it): the collector refuses to start on a pipeline naming an undeclared
receiver. Default pipelines in the list are left out first, so their receivers do not count.
*/}}
{{- define "otel-collector-gateway.upstreamDefaultsNotRun" -}}
- path: [receivers, jaeger]
  default:
    protocols:
      grpc:
        endpoint: ${env:MY_POD_IP}:14250
      thrift_http:
        endpoint: ${env:MY_POD_IP}:14268
      thrift_compact:
        endpoint: ${env:MY_POD_IP}:6831
- path: [receivers, prometheus]
  default:
    config:
      scrape_configs:
        - job_name: opentelemetry-collector
          scrape_interval: 10s
          static_configs:
            - targets:
                - ${env:MY_POD_IP}:8888
- path: [receivers, zipkin]
  default:
    endpoint: ${env:MY_POD_IP}:9411
- path: [service, pipelines, logs]
  default:
    exporters: [debug]
    processors: [memory_limiter, batch]
    receivers: [otlp]
- path: [service, pipelines, traces]
  default:
    exporters: [debug]
    processors: [memory_limiter, batch]
    receivers: [otlp, jaeger, zipkin]
{{- end }}

{{/*
The collector config: opentelemetry-collector.config (this chart's values.yaml, upstream's defaults
and any override, merged by Helm as before) without the entries above, then built by upstream's own
config template, so presets, internalTelemetryViaOTLP, rewriteDeprecatedComponentNames and its tpl
pass apply exactly as when upstream rendered the ConfigMap.
*/}}
{{- define "otel-collector-gateway.collectorConfig" -}}
{{- $ctx := deepCopy . }}
{{- /* config.selfTelemetry is this chart's own key: read it, take it out of the copy upstream builds the config from. */}}
{{- $st := $ctx.Values.config.selfTelemetry | default dict }}
{{- $_ := unset $ctx.Values.config "selfTelemetry" }}
{{- /* config.clickhouseTls is this chart's own key too: read it, take it out of the copy. */}}
{{- $cht := $ctx.Values.config.clickhouseTls | default dict }}
{{- $_ := unset $ctx.Values.config "clickhouseTls" }}
{{- $drops := include "otel-collector-gateway.upstreamDefaultsNotRun" . | fromYamlArray }}
{{- /* Pipelines first, so a receiver named only by a default pipeline left out here counts as
       unused; then receivers and extensions. */}}
{{- range $pass := list "service" "components" }}
{{- range $drop := $drops }}
  {{- if eq (eq (first $drop.path) "service") (eq $pass "service") }}
  {{- $parent := $ctx.Values.config }}
  {{- range $key := initial $drop.path }}
    {{- if and (kindIs "map" $parent) (hasKey $parent $key) }}
      {{- $parent = index $parent $key }}
    {{- else }}
      {{- $parent = dict }}
    {{- end }}
  {{- end }}
  {{- $leaf := last $drop.path }}
  {{- /* A whole receiver or extension the config uses stays, default or not: a pipeline that names
         prometheus, or service.extensions naming an extension, must find it declared. A protocol
         under a receiver (a longer path) is not a component and is left out regardless. */}}
  {{- $used := false }}
  {{- $service := $ctx.Values.config.service | default dict }}
  {{- if and (eq (len $drop.path) 2) (eq (first $drop.path) "receivers") }}
    {{- range $pipeline := ($service.pipelines | default dict) }}
      {{- if and (kindIs "map" $pipeline) (has $leaf ($pipeline.receivers | default list)) }}
        {{- $used = true }}
      {{- end }}
    {{- end }}
  {{- else if and (eq (len $drop.path) 2) (eq (first $drop.path) "extensions") }}
    {{- $used = has $leaf ($service.extensions | default list) }}
  {{- end }}
  {{- if and (not $used) (kindIs "map" $parent) (hasKey $parent $leaf) (eq (toJson (index $parent $leaf)) (toJson $drop.default)) }}
    {{- $_ := unset $parent $leaf }}
  {{- end }}
  {{- end }}
{{- end }}
{{- end }}
{{- $base := "" }}
{{- if eq $ctx.Values.mode "daemonset" }}
{{- $base = include "opentelemetry-collector.daemonsetConfig" $ctx }}
{{- else }}
{{- $base = include "opentelemetry-collector.deploymentConfig" $ctx }}
{{- end }}
{{- /* The collector's own statistics (templates/_self-telemetry.tpl, one definition for every collector chart). */}}
{{- $base = include "krateo-collector.withSelfTelemetry" (dict "config" $base "st" $st) }}
{{- include "krateo-collector.withClickhouseTls" (dict "config" $base "ct" $cht "oc" $ctx.Values "names" (list "CH_USERNAME" "CH_PASSWORD") "where" "opentelemetry-collector.config.clickhouseTls") }}
{{- end }}

{{/*
The ConfigMap's name: the one upstream gives its own ConfigMap for the mode (configmap.yaml,
configmap-agent.yaml, configmap-statefulset.yaml), so the object keeps its name.
*/}}
{{- define "otel-collector-gateway.configMapName" -}}
{{- include "opentelemetry-collector.fullname" . }}{{ get (dict "daemonset" "-agent" "statefulset" "-statefulset") .Values.mode }}
{{- end }}

{{/*
The ConfigMap, written as upstream's configmap.yaml writes it, so for the same config its text, and
the checksum/config annotation that hashes it, is the same as before.
*/}}
{{- define "otel-collector-gateway.configMap" -}}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "otel-collector-gateway.configMapName" . }}
  namespace: {{ template "opentelemetry-collector.namespace" . }}
  labels:
    {{- include "opentelemetry-collector.labels" . | nindent 4 }}
data:
  relay: |
    {{- include "otel-collector-gateway.collectorConfig" . | nindent 4 }}
{{ end -}}
