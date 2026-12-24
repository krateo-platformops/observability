{{- /*
THE ONE DEFINITION of the collectors' own statistics (design: collector-self-metrics). This file is the SOURCE: hack/sync-self-telemetry.py
copies it, byte for byte, to charts/<chart>/templates/_self-telemetry.tpl in every collector chart, and tests/self-telemetry-sync.py fails when
a copy differs. Change it HERE, run the script, commit the copies.

What it adds to a finished collector config (a YAML string in .config; the result is a YAML string):
  - the collector's own metrics, pushed by the SDK's periodic reader over OTLP/gRPC to a receiver of its own, `otlp/self`, on
    127.0.0.1:4327 (loopback only: no container port, no Service). It is a receiver of its own, with no memory_limiter in
    its way, so the counters are not refused under memory pressure, which is when they matter;
  - three pipelines, each ending in the chart's metrics exporter (.st.sink, or clickhouse/metrics, or clickhouse):
      metrics/self-audit  krateo_collector_audit_records_lost{reason, signal}: the records of an AUDIT exporter that are gone
                          (otelcol_exporter_send_failed_log_records, otelcol_exporter_enqueue_failed_log_records of .st.auditExporters)
                          and the refusals of .st.auditReceivers (an audit-only receiver)
      metrics/self-loss   krateo_collector_records_lost{reason, signal}: every other exporter's send_failed / enqueue_failed counter and the
                          refusals of every other receiver
      metrics/self-queue  otelcol_exporter_queue_size and otelcol_exporter_queue_capacity, as the collector names them
  - nothing else of the ~100 families the SDK emits survives the filters.
The self-metrics path never carries a record of the workloads, so it cannot amplify: each interval is the same few cumulative
series whether ClickHouse is up or not. The collector's own LOG lines are another matter (upstream's logsCollection leaves them out).

.st (the chart's config.selfTelemetry): enabled, intervalSeconds (default 60), sink, auditExporters (default [clickhouse/audit]),
auditReceivers (default []), toExportCollector (copy the three pipelines to exporter otlp_grpc/export when it exists; default false).
*/ -}}
{{- define "krateo-collector.withSelfTelemetry" -}}
{{- $st := .st | default dict }}
{{- if not $st.enabled }}
{{- .config }}
{{- else }}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "selfTelemetry: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $exporters := $cfg.exporters | default dict }}
{{- $sink := $st.sink | default "" }}
{{- if not $sink }}
{{- range $c := list "clickhouse/metrics" "clickhouse" }}
{{- if and (not $sink) (hasKey $exporters $c) }}{{ $sink = $c }}{{ end }}
{{- end }}
{{- end }}
{{- if and $st.sink (not (hasKey $exporters $st.sink)) }}
{{- fail (printf "selfTelemetry.sink is %q, which is not an exporter in this collector's config. Name one that exists, or leave sink empty." $st.sink) }}
{{- end }}
{{- if not (hasKey $exporters $sink) }}
{{- /* No metrics exporter and none named: a collector that writes nowhere has nowhere to put its own statistics. Left as it is. */}}
{{- .config }}
{{- else }}
{{- $auditEx := $st.auditExporters | default (list "clickhouse/audit") }}
{{- $auditRx := $st.auditReceivers | default list }}
{{- $interval := int ($st.intervalSeconds | default 60) }}
{{- $ex := join "|" $auditEx }}
{{- $rx := join "|" $auditRx }}
{{- $expMetric := "^otelcol_exporter_(send_failed|enqueue_failed)_(log_records|metric_points|spans)$" }}
{{- $expLogs := "^otelcol_exporter_(send_failed|enqueue_failed)_log_records$" }}
{{- $refMetric := "^otelcol_receiver_refused_(log_records|metric_points|spans)$" }}
{{- $refLogs := "^otelcol_receiver_refused_log_records$" }}
{{- $queue := "^otelcol_exporter_queue_(size|capacity)$" }}
{{- /* What the audit pipeline keeps, as ONE boolean the filter negates: an audit exporter's log counters, and an audit receiver's refusals. */}}
{{- $keepAudit := printf `(IsMatch(metric.name, "%s") and IsMatch(attributes["exporter"], "^(%s)$"))` $expLogs $ex }}
{{- if $rx }}
{{- $keepAudit = printf `%s or (IsMatch(metric.name, "%s") and IsMatch(attributes["receiver"], "^(%s)$"))` $keepAudit $refLogs $rx }}
{{- end }}
{{- /* What the loss pipeline keeps: every exporter counter that is not an audit exporter's log counter (so the audit exporter's own
       metric and span counters, which never move, are not lost track of), and every receiver refusal that is not an audit receiver's. */}}
{{- $keepLoss := printf `(IsMatch(metric.name, "%s") and not (IsMatch(metric.name, "%s") and IsMatch(attributes["exporter"], "^(%s)$")))` $expMetric $expLogs $ex }}
{{- if $rx }}
{{- $keepLoss = printf `%s or (IsMatch(metric.name, "%s") and not IsMatch(attributes["receiver"], "^(%s)$"))` $keepLoss $refMetric $rx }}
{{- else }}
{{- $keepLoss = printf `%s or IsMatch(metric.name, "%s")` $keepLoss $refMetric }}
{{- end }}
{{- $reasons := list
      `set(attributes["reason"], "send_failed") where IsMatch(metric.name, "_send_failed_")`
      `set(attributes["reason"], "enqueue_failed") where IsMatch(metric.name, "_enqueue_failed_")`
      `set(attributes["reason"], "refused") where IsMatch(metric.name, "_refused_")`
      `set(attributes["signal"], "logs") where IsMatch(metric.name, "_log_records$")`
      `set(attributes["signal"], "metrics") where IsMatch(metric.name, "_metric_points$")`
      `set(attributes["signal"], "traces") where IsMatch(metric.name, "_spans$")` }}
{{- /* The rename below (in the metric context, which runs AFTER these data point statements: the list order is the run order) erases which
       signal a counter was about. So the signal is written first, as an attribute of its own, and every signal is a series of its own. */}}
{{- /* The SDK's reader, next to whatever readers the config has (upstream's pull reader on :8888 stays as it is). */}}
{{- $service := $cfg.service | default dict }}
{{- $tel := $service.telemetry | default dict }}
{{- $metrics := $tel.metrics | default dict }}
{{- $readers := $metrics.readers | default list }}
{{- $readers = append $readers (dict "periodic" (dict "interval" (mul $interval 1000) "exporter" (dict "otlp" (dict "protocol" "grpc" "endpoint" "http://127.0.0.1:4327" "insecure" true)))) }}
{{- $_ := set $metrics "readers" $readers }}
{{- $_ := set $tel "metrics" $metrics }}
{{- $_ := set $service "telemetry" $tel }}
{{- $receivers := $cfg.receivers | default dict }}
{{- $_ := set $receivers "otlp/self" (dict "protocols" (dict "grpc" (dict "endpoint" "127.0.0.1:4327"))) }}
{{- $_ := set $cfg "receivers" $receivers }}
{{- $processors := $cfg.processors | default dict }}
{{- $_ := set $processors "filter/self-audit" (dict "error_mode" "ignore" "metrics" (dict "datapoint" (list (printf "not (%s)" $keepAudit)))) }}
{{- $_ := set $processors "filter/self-loss" (dict "error_mode" "ignore" "metrics" (dict "datapoint" (list (printf "not (%s)" $keepLoss)))) }}
{{- $_ := set $processors "filter/self-queue" (dict "error_mode" "ignore" "metrics" (dict "metric" (list (printf `not IsMatch(name, "%s")` $queue)))) }}
{{- $_ := set $processors "transform/self-audit" (dict "error_mode" "ignore" "metric_statements" (list
      (dict "context" "datapoint" "statements" $reasons)
      (dict "context" "metric" "statements" (list `set(name, "krateo_collector_audit_records_lost")` `set(description, "Records of an audit exporter or an audit receiver that are gone (reason: send_failed, enqueue_failed, refused), cumulative since the collector started.")`)))) }}
{{- $_ := set $processors "transform/self-loss" (dict "error_mode" "ignore" "metric_statements" (list
      (dict "context" "datapoint" "statements" $reasons)
      (dict "context" "metric" "statements" (list `set(name, "krateo_collector_records_lost")` `set(description, "Records, spans and metric points a collector failed to send, could not queue or refused (reason: send_failed, enqueue_failed, refused), cumulative since the collector started.")`)))) }}
{{- $_ := set $processors "batch/self" (dict "timeout" "10s") }}
{{- $_ := set $cfg "processors" $processors }}
{{- $out := list $sink }}
{{- if and $st.toExportCollector (hasKey $exporters "otlp_grpc/export") }}{{ $out = append $out "otlp_grpc/export" }}{{ end }}
{{- $pipelines := $service.pipelines | default dict }}
{{- $_ := set $pipelines "metrics/self-audit" (dict "receivers" (list "otlp/self") "processors" (list "filter/self-audit" "transform/self-audit" "batch/self") "exporters" $out) }}
{{- $_ := set $pipelines "metrics/self-loss" (dict "receivers" (list "otlp/self") "processors" (list "filter/self-loss" "transform/self-loss" "batch/self") "exporters" $out) }}
{{- $_ := set $pipelines "metrics/self-queue" (dict "receivers" (list "otlp/self") "processors" (list "filter/self-queue" "batch/self") "exporters" $out) }}
{{- $_ := set $service "pipelines" $pipelines }}
{{- $_ := set $cfg "service" $service }}
{{- toYaml $cfg }}
{{- end }}
{{- end }}
{{- end }}
