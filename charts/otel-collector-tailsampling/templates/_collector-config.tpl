{{/*
This chart renders the collector's ConfigMap itself (configmap.yaml), and the upstream
opentelemetry-collector subchart mounts it (values.yaml: configMap.create false,
configMap.existingName). Why: the config used to drop upstream's default receivers, otlp's http
protocol and the logs and metrics pipelines with `null` in values.yaml, and Helm 4.2 and later drop
a parent chart's own nulls before the subchart's defaults merge in (upstream Helm change 31979), so
under Helm 4 they came back.

Every template here takes the SUBCHART's context: (index .Subcharts "opentelemetry-collector") from
configmap.yaml, and the subchart's own `.` from the podAnnotations checksum (values.yaml), which
upstream renders with tpl. Named templates are shared between a chart and its subcharts, so both
reach these, and both reach upstream's own helpers.
*/}}

{{/*
Upstream 0.170.0's default config entries this collector does not run (upstream values.yaml,
config.receivers.jaeger/otlp/prometheus/zipkin at lines 236-260, config.service.pipelines.logs and
.metrics at lines 280 and 288). Each is left out of the config only while it still holds exactly
upstream's default, i.e. nobody set it: a value set under opentelemetry-collector.config.<path> is
kept, as Helm 3 kept a user's value over this chart's old null. If a later upstream version changes
one of these defaults, it no longer matches and appears in the config, and
tests/collector-helm4-render.py fails on it.

A whole receiver is also kept, default or not, while a pipeline names it (an extension: while
service.extensions names it): the collector refuses to start on a pipeline naming an undeclared
receiver. Default pipelines in the list are left out first, so their receivers do not count.
*/}}
{{- define "otel-collector-tailsampling.upstreamDefaultsNotRun" -}}
- path: [receivers, jaeger]
  default:
    protocols:
      grpc:
        endpoint: ${env:MY_POD_IP}:14250
      thrift_http:
        endpoint: ${env:MY_POD_IP}:14268
      thrift_compact:
        endpoint: ${env:MY_POD_IP}:6831
- path: [receivers, otlp, protocols, http]
  default:
    endpoint: ${env:MY_POD_IP}:4318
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
- path: [service, pipelines, metrics]
  default:
    exporters: [debug]
    processors: [memory_limiter, batch]
    receivers: [otlp, prometheus]
{{- end }}

{{/*
The collector config: opentelemetry-collector.config (this chart's values.yaml, upstream's defaults
and any override, merged by Helm as before) without the entries above, then built by upstream's own
config template, so presets, internalTelemetryViaOTLP, rewriteDeprecatedComponentNames and its tpl
pass apply exactly as when upstream rendered the ConfigMap.
*/}}
{{- define "otel-collector-tailsampling.collectorConfig" -}}
{{- $ctx := deepCopy . }}
{{- /* config.exportCollector is this chart's own key, not a collector setting: read it, and take it out of the
       copy upstream builds the config from. */}}
{{- $exp := $ctx.Values.config.exportCollector | default dict }}
{{- $_ := unset $ctx.Values.config "exportCollector" }}
{{- /* config.selfTelemetry is this chart's own key too: read it, take it out of the copy. */}}
{{- $st := $ctx.Values.config.selfTelemetry | default dict }}
{{- $_ := unset $ctx.Values.config "selfTelemetry" }}
{{- /* config.clickhouseTls is this chart's own key too: read it, take it out of the copy. */}}
{{- $cht := $ctx.Values.config.clickhouseTls | default dict }}
{{- $_ := unset $ctx.Values.config "clickhouseTls" }}
{{- $drops := include "otel-collector-tailsampling.upstreamDefaultsNotRun" . | fromYamlArray }}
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
{{- if $exp.endpoint }}
{{- $base = include "otel-collector-tailsampling.withExportCollector" (dict "config" $base "ec" $exp) }}
{{- end }}
{{- /* The collector's own statistics (templates/_self-telemetry.tpl, one definition for every collector chart). */}}
{{- $base = include "krateo-collector.withSelfTelemetry" (dict "config" $base "st" $st) }}
{{- include "krateo-collector.withClickhouseTls" (dict "config" $base "ct" $cht "oc" $ctx.Values "names" (list "CH_USERNAME" "CH_PASSWORD") "where" "opentelemetry-collector.config.clickhouseTls") }}
{{- end }}

{{/*
THE EXPORT COPY (0.1.24), only while config.exportCollector.endpoint is set (default empty: nothing here is
rendered, and the ConfigMap is byte for byte what the previous version rendered). This chart's own key, read and removed above.
It sends a copy of what this collector writes to ClickHouse to the in-cluster export collector (chart
otel-collector-export, Service krateo-otel-export), which alone holds the outbound endpoints, their credentials
and the rule for which namespaces' telemetry may leave. Plaintext OTLP/gRPC: the hop is inside the cluster.

Adds exporter otlp_grpc/export and appends it AFTER the ClickHouse exporter to the `exporters` of the traces pipeline, after tail_sampling: the copy holds the traces the sampler KEPT, as ClickHouse does.

A SLOW OR DEAD EXPORT COLLECTOR MUST NEVER HOLD BACK, FAIL OR DUPLICATE A CLICKHOUSE WRITE. A pipeline hands a
batch to every exporter in it and an error from any one goes back up the pipeline; if it reached the receiver, an
OTLP client would send the batch again and ClickHouse, which had already written it, would write it twice. So:
- retry_on_failure is off: a failed batch is dropped at once, never retried or kept;
- the timeout is short (2s) and the sending queue is enabled, so the pipeline only hands a batch to a consumer
  goroutine and does not wait for the export;
- every pipeline that gains the exporter ends in the `batch` processor, and the render FAILS when one does not. A FULL
  queue refuses a batch, and that refusal goes back up the pipeline, but only as far as `batch`: the processor logs it,
  drops the export copy of that batch and never passes the error to the receiver, so no client is told to resend.
  Without `batch` the refusal does reach the client (measured: tests/export-senders-isolation-docker.py, the
  falsifier run, where the rows are written twice).
The queue refuses only when batches are produced faster than num_consumers / timeout (10 / 2s = 5 per second per
signal) drain them, which a black-holed export collector makes the rate that matters; the test measures the refusing
and the black-holed endpoint at the rendered batch settings and again with tiny batches, where the queue does overflow
and only the export copy is lost.
*/}}
{{- define "otel-collector-tailsampling.withExportCollector" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "exportCollector: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $ec := .ec }}
{{- $exporters := $cfg.exporters | default dict }}
{{- $_ := set $exporters "otlp_grpc/export" (dict
      "endpoint" $ec.endpoint
      "tls" (dict "insecure" true)
      "timeout" "2s"
      "retry_on_failure" (dict "enabled" false)
      "sending_queue" (dict "enabled" true "queue_size" 100)) }}
{{- $_ := set $cfg "exporters" $exporters }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- $connectors := $cfg.connectors | default dict }}
{{- /* A pipeline that ends in `batch` hands the export exporter its batches directly (a refusal stops at batch). One that does not
       (the ClickHouse exporter batches by itself) gets the copy through a forward connector into a pipeline of its own: batch, then
       the export exporter, so the refusal of a full export queue ends at that batch processor and never reaches a sender. */}}
{{- range $name := list "traces" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- if and $p.processors (eq (last $p.processors) "batch") }}
  {{- $_ := set $p "exporters" (append $p.exporters "otlp_grpc/export") }}
  {{- else }}
  {{- $conn := printf "forward/export-%s" $name }}
  {{- $_ := set $connectors $conn dict }}
  {{- $_ := set $p "exporters" (append $p.exporters $conn) }}
  {{- $_ := set $pipelines (printf "%s/export" $name) (dict "receivers" (list $conn) "processors" (list "batch") "exporters" (list "otlp_grpc/export")) }}
  {{- end }}
  {{- end }}
{{- end }}
{{- $_ := set $cfg "connectors" $connectors }}
{{- toYaml $cfg }}
{{- end }}

{{/*
The ConfigMap's name: the one upstream gives its own ConfigMap for the mode (configmap.yaml,
configmap-agent.yaml, configmap-statefulset.yaml), so the object keeps its name.
*/}}
{{- define "otel-collector-tailsampling.configMapName" -}}
{{- include "opentelemetry-collector.fullname" . }}{{ get (dict "daemonset" "-agent" "statefulset" "-statefulset") .Values.mode }}
{{- end }}

{{/*
The ConfigMap, written as upstream's configmap.yaml writes it, so for the same config its text, and
the checksum/config annotation that hashes it, is the same as before.
*/}}
{{- define "otel-collector-tailsampling.configMap" -}}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "otel-collector-tailsampling.configMapName" . }}
  namespace: {{ template "opentelemetry-collector.namespace" . }}
  labels:
    {{- include "opentelemetry-collector.labels" . | nindent 4 }}
data:
  relay: |
    {{- include "otel-collector-tailsampling.collectorConfig" . | nindent 4 }}
{{ end -}}
