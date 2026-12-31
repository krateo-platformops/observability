{{/*
This chart renders the collector's ConfigMap itself (configmap.yaml), and the upstream
opentelemetry-collector subchart mounts it (values.yaml: configMap.create false,
configMap.existingName). Why: the config used to drop upstream's default receivers and the traces
pipeline with `null` in values.yaml, and Helm 4.2 and later drop a parent chart's own nulls before
the subchart's defaults merge in (upstream Helm change 31979), so under Helm 4 they came back.

Every template here takes the SUBCHART's context: (index .Subcharts "opentelemetry-collector") from
configmap.yaml, and the subchart's own `.` from the podAnnotations checksum (values.yaml), which
upstream renders with tpl. Named templates are shared between a chart and its subcharts, so both
reach these, and both reach upstream's own helpers.
*/}}

{{/*
Upstream 0.170.0's default config entries this collector does not run (upstream values.yaml,
config.receivers.jaeger/otlp/prometheus/zipkin at lines 236-260, config.service.pipelines.traces at
line 298). Each is left out of the config only while it still holds exactly upstream's default,
i.e. nobody set it: a value set under opentelemetry-collector.config.<path> is kept, as Helm 3 kept a
user's value over this chart's old null. If a later upstream version changes one of these
defaults, it no longer matches and appears in the config, and tests/collector-helm4-render.py
fails on it.

A whole receiver is also kept, default or not, while a pipeline names it (an extension: while
service.extensions names it): the collector refuses to start on a pipeline naming an undeclared
receiver. Default pipelines in the list are left out first, so their receivers do not count.
*/}}
{{- define "otel-collector-deployment.upstreamDefaultsNotRun" -}}
- path: [receivers, jaeger]
  default:
    protocols:
      grpc:
        endpoint: ${env:MY_POD_IP}:14250
      thrift_http:
        endpoint: ${env:MY_POD_IP}:14268
      thrift_compact:
        endpoint: ${env:MY_POD_IP}:6831
- path: [receivers, otlp]
  default:
    protocols:
      grpc:
        endpoint: ${env:MY_POD_IP}:4317
      http:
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
{{- define "otel-collector-deployment.collectorConfig" -}}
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
{{- $drops := include "otel-collector-deployment.upstreamDefaultsNotRun" . | fromYamlArray }}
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
{{- if $exp.endpoint }}
{{- $img := $ctx.Values.image | default dict }}
{{- if and (eq ($img.repository | default "") "ghcr.io/krateo-platformops/otel-collector") (regexMatch "^[0-9]+\\.[0-9]+\\.[0-9]+$" ($img.tag | default "")) (semverCompare "<=1.0.10" $img.tag) }}
{{- fail (printf "opentelemetry-collector.config.exportCollector.endpoint is set and the image is %s:%s: that Krateo collector build compiles in the clickhouse and debug exporters only, with no otlp exporter, so the collector would refuse its config at start. Use a build whose `components` list names the otlp exporter, or clear exportCollector.endpoint." $img.repository $img.tag) }}
{{- end }}
{{- end }}
{{- if $st.enabled }}
{{- $simg := $ctx.Values.image | default dict }}
{{- if and (eq ($simg.repository | default "") "ghcr.io/krateo-platformops/otel-collector") (regexMatch "^[0-9]+\\.[0-9]+\\.[0-9]+$" ($simg.tag | default "")) (semverCompare "<=1.0.11" $simg.tag) }}
{{- fail (printf "opentelemetry-collector.config.selfTelemetry.enabled is true and the image is %s:%s: that Krateo collector build is core v0.118.0 and compiles in no otlp receiver, so the collector would refuse its config at start. Use an image of core 0.158 or later that lists the otlp receiver, or set selfTelemetry.enabled to false." $simg.repository $simg.tag) }}
{{- end }}
{{- end }}
{{- $base := "" }}
{{- if eq $ctx.Values.mode "daemonset" }}
{{- $base = include "opentelemetry-collector.daemonsetConfig" $ctx }}
{{- else }}
{{- $base = include "opentelemetry-collector.deploymentConfig" $ctx }}
{{- end }}
{{- if $exp.endpoint }}
{{- $base = include "otel-collector-deployment.withExportCollector" (dict "config" $base "ec" $exp) }}
{{- end }}
{{- /* The collector's own statistics (templates/_self-telemetry.tpl, one definition for every collector chart). */}}
{{- $base = include "krateo-collector.withSelfTelemetry" (dict "config" $base "st" $st) }}
{{- include "krateo-collector.withClickhouseTls" (dict "config" $base "ct" $cht "oc" $ctx.Values "names" (list "CH_USERNAME" "CH_PASSWORD") "addr" (eq (($ctx.Values.image | default dict).repository | default "") "ghcr.io/krateo-platformops/otel-collector") "where" "opentelemetry-collector.config.clickhouseTls") }}
{{- end }}

{{/*
THE EXPORT COPY (0.3.32), only while config.exportCollector.endpoint is set (default empty: nothing here is
rendered, and the ConfigMap is byte for byte what the previous version rendered). This chart's own key, read and removed above.
It sends a copy of what this collector writes to ClickHouse to the in-cluster export collector (chart
otel-collector-export, Service krateo-otel-export), which alone holds the outbound endpoints, their credentials
and the rule for which namespaces' telemetry may leave. Plaintext OTLP/gRPC: the hop is inside the cluster.

Adds exporter otlp/export and appends it AFTER the ClickHouse exporter to the `exporters` of the pipelines logs (Kubernetes events), logs/definitions (CompositionDefinitions) and metrics (cluster metrics).

A SLOW OR DEAD EXPORT COLLECTOR MUST NEVER HOLD BACK, FAIL OR DUPLICATE A CLICKHOUSE WRITE. A pipeline hands a
batch to every exporter in it and an error from any one goes back up the pipeline; if it reached the receiver, an
OTLP client would send the batch again and ClickHouse, which had already written it, would write it twice. So:
- a pipeline only puts a batch into the exporter's queue and never waits for the export: the
  queue refuses when it is full (it never blocks);
- copies for the export are repeated briefly (0.3.42), behind that queue: retry_on_failure from 1s to 5s apart, for at
  most 120s, then the batch is counted as a failed send. That covers a replacement of the export's pod;
- every pipeline that gains the exporter ends in the `batch` processor, and the render FAILS when one does not. A FULL
  queue refuses a batch, and that refusal goes back up the pipeline, but only as far as `batch`: the processor logs it,
  drops the export copy of that batch and never passes the error to the receiver, so no client is told to resend.
  Without `batch` the refusal does reach the client (measured: tests/export-senders-isolation-docker.py, the
  falsifier run, where the rows are written twice).
THE NUMBERS. This image is core v0.118.0: its queue counts BATCHES, not bytes, and holds the same objects as the
ClickHouse exporters' queues beside it (neither exporter changes them), so while both are away the copy costs next to
nothing on top. With ClickHouse there and only the export away the copies are held for the export alone: see
docs/configuration.md. A pipeline makes one batch every 5s; logs and logs/definitions share one queue. 24 batches last a
minute there, and about 12 minutes for metrics (one collection every 30s); gRPC waits longer after each failed dial (up
to 20s after an interruption of 30s, up to 2 minutes after a long one), so a pod
that is away for 24s needs about 50s. There is no limit in bytes here: a batch above the 4 MiB that the export takes is
refused for good and counted, as before. The image's experimental `batcher` is not used: it copies every batch, and
when the first part of a batch it cut is given up it drops the other parts without counting them.
timeout 5s: a request that the export took and did not answer in time is sent again, so a copy can arrive twice.
*/}}
{{- define "otel-collector-deployment.withExportCollector" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "exportCollector: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $ec := .ec }}
{{- $exporters := $cfg.exporters | default dict }}
{{- $_ := set $exporters "otlp/export" (dict
      "endpoint" $ec.endpoint
      "tls" (dict "insecure" true)
      "timeout" "5s"
      "retry_on_failure" (dict "enabled" true "initial_interval" "1s" "max_interval" "5s" "max_elapsed_time" "120s")
      "sending_queue" (dict "enabled" true "num_consumers" 2 "queue_size" 24)) }}
{{- $_ := set $cfg "exporters" $exporters }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- range $name := list "logs" "logs/definitions" "metrics" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- if or (not $p.processors) (ne (last $p.processors) "batch") }}
  {{- fail (printf "opentelemetry-collector.config.exportCollector is set and pipeline %s does not end its processors in batch (%s): without the batch processor an export queue that refuses a batch sends the refusal back to the receiver, whose client sends it again, and ClickHouse is written twice. Put batch last in the pipeline's processors, or clear exportCollector.endpoint." $name (join ", " ($p.processors | default list))) }}
  {{- end }}
  {{- $_ := set $p "exporters" (append $p.exporters "otlp/export") }}
  {{- end }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}

{{/*
The ConfigMap's name: the one upstream gives its own ConfigMap for the mode (configmap.yaml,
configmap-agent.yaml, configmap-statefulset.yaml), so the object keeps its name.
*/}}
{{- define "otel-collector-deployment.configMapName" -}}
{{- include "opentelemetry-collector.fullname" . }}{{ get (dict "daemonset" "-agent" "statefulset" "-statefulset") .Values.mode }}
{{- end }}

{{/*
The ConfigMap, written as upstream's configmap.yaml writes it, so for the same config its text, and
the checksum/config annotation that hashes it, is the same as before.
*/}}
{{- define "otel-collector-deployment.configMap" -}}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "otel-collector-deployment.configMapName" . }}
  namespace: {{ template "opentelemetry-collector.namespace" . }}
  labels:
    {{- include "opentelemetry-collector.labels" . | nindent 4 }}
data:
  relay: |
    {{- include "otel-collector-deployment.collectorConfig" . | nindent 4 }}
{{ end -}}
