{{- /*
REFUSED REQUESTS (otel-collector-daemonset 0.1.65): a request the OTLP receiver refuses as unreadable or over the size limit is refused by the HTTP or
gRPC server, before the receiver's code runs (read in collector v0.158.0: otlpreceiver/otlphttp.go readAndCloseBody answers 400, the gRPC server
answers RESOURCE_EXHAUSTED before any handler). These requests are counted from the HTTP and gRPC servers' own metrics (otelhttp, otelgrpc), which the
collector drops below telemetry level "detailed" (service/internal/metricviews/views.go) and which carry a label from the caller's Host header
(server.address, server.port); the views below keep no label that a caller chooses.

This adds to a finished config (a YAML string, the output of krateo-collector.withSelfTelemetry):
  - service.telemetry.metrics.level detailed, and `views` that keep from it ONLY what is wanted: the request duration of HTTP (labels http.route,
    http.response.status_code) and of gRPC (label rpc.response.status_code); the two body-size instruments are dropped; nothing the caller
    controls is a label (no Host, no port, no method name, no client address): a caller cannot make a new series. Setting `views` replaces the
    collector's default views; at level detailed those are empty, except that the default view of upstream's exporter counters (below detailed) drops the
    labels error.type and error.permanent from otelcol_exporter_send_failed_*; that one is repeated here so those series do not change.
  - a pipeline metrics/self-refused (receiver otlp/self, the same sinks as metrics/self-loss): only the request duration histograms, only the
    refusals (HTTP 400 and 413; gRPC RESOURCE_EXHAUSTED and INVALID_ARGUMENT), turned into their COUNT (no buckets), named
    krateo_collector_requests_refused{transport (http|grpc), http.response.status_code | rpc.response.status_code, http.route}. 429, 503 and
    UNAVAILABLE are "try again" and are not counted: they are normal while ClickHouse is away.
Not in the shared _self-telemetry.tpl on purpose: that file is copied byte for byte into four charts.
*/ -}}
{{- define "otel-collector-daemonset.withRefusedRequests" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "refusedRequests: the config is not valid YAML" }}{{ end }}
{{- $service := $cfg.service | default dict }}
{{- $pipelines := $service.pipelines | default dict }}
{{- $loss := index $pipelines "metrics/self-loss" }}
{{- if not $loss }}
{{- .config }}
{{- else }}
{{- $httpDur := "http.server.request.duration" }}
{{- $rpcDur := "rpc.server.call.duration" }}
{{- $httpMeter := "go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp" }}
{{- $rpcMeter := "go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc" }}
{{- $tel := $service.telemetry | default dict }}
{{- $metrics := $tel.metrics | default dict }}
{{- $_ := set $metrics "level" "detailed" }}
{{- $views := list
      (dict "selector" (dict "meter_name" $httpMeter "instrument_name" $httpDur) "stream" (dict "attribute_keys" (dict "included" (list "http.route" "http.response.status_code"))))
      (dict "selector" (dict "meter_name" $httpMeter "instrument_name" "http.server.request.body.size") "stream" (dict "aggregation" (dict "drop" (dict))))
      (dict "selector" (dict "meter_name" $httpMeter "instrument_name" "http.server.response.body.size") "stream" (dict "aggregation" (dict "drop" (dict))))
      (dict "selector" (dict "meter_name" $rpcMeter "instrument_name" $rpcDur) "stream" (dict "attribute_keys" (dict "included" (list "rpc.response.status_code"))))
      (dict "selector" (dict "meter_name" "go.opentelemetry.io/collector/exporter/exporterhelper" "instrument_name" "otelcol_exporter_send_failed_*") "stream" (dict "attribute_keys" (dict "excluded" (list "error.type" "error.permanent")))) }}
{{- $_ := set $metrics "views" (concat ($metrics.views | default list) $views) }}
{{- $_ := set $tel "metrics" $metrics }}
{{- $_ := set $service "telemetry" $tel }}
{{- $processors := $cfg.processors | default dict }}
{{- /* 1. only the two duration histograms; 2. only the refusals (a status the caller's request earned); 3. the count of each, as a counter; 4. only those counters; 5. name, transport, labels. */}}
{{- $_ := set $processors "filter/self-refused-names" (dict "error_mode" "ignore" "metrics" (dict "metric" (list (printf `not (name == "%s" or name == "%s")` $httpDur $rpcDur)))) }}
{{- $_ := set $processors "filter/self-refused-status" (dict "error_mode" "ignore" "metrics" (dict "datapoint" (list
      (printf `not ((metric.name == "%s" and (attributes["http.response.status_code"] == 400 or attributes["http.response.status_code"] == 413)) or (metric.name == "%s" and (attributes["rpc.response.status_code"] == "RESOURCE_EXHAUSTED" or attributes["rpc.response.status_code"] == "INVALID_ARGUMENT")))` $httpDur $rpcDur)))) }}
{{- $_ := set $processors "transform/self-refused-count" (dict "error_mode" "ignore" "metric_statements" (list
      (dict "context" "metric" "statements" (list `extract_count_metric(true)`)))) }}
{{- $_ := set $processors "filter/self-refused-counts" (dict "error_mode" "ignore" "metrics" (dict "metric" (list `not IsMatch(name, "_count$")`))) }}
{{- $_ := set $processors "transform/self-refused-name" (dict "error_mode" "ignore" "metric_statements" (list
      (dict "context" "datapoint" "statements" (list
        `set(attributes["transport"], "http") where IsMatch(metric.name, "^http\\.")`
        `set(attributes["transport"], "grpc") where IsMatch(metric.name, "^rpc\\.")`
        `keep_keys(attributes, ["transport", "http.route", "http.response.status_code", "rpc.response.status_code"])`))
      (dict "context" "metric" "statements" (list
        `set(description, "Requests a receiver of this collector refused as unreadable or over the size limit (HTTP 400, 413; gRPC RESOURCE_EXHAUSTED, INVALID_ARGUMENT), cumulative since the collector started. Nothing of such a request was stored; the sender was told.")`
        `set(name, "krateo_collector_requests_refused")`)))) }}
{{- $_ := set $cfg "processors" $processors }}
{{- $_ := set $pipelines "metrics/self-refused" (dict "receivers" (list "otlp/self") "processors" (list "filter/self-refused-names" "filter/self-refused-status" "transform/self-refused-count" "filter/self-refused-counts" "transform/self-refused-name" "batch/self") "exporters" $loss.exporters) }}
{{- $_ := set $service "pipelines" $pipelines }}
{{- $_ := set $cfg "service" $service }}
{{- toYaml $cfg }}
{{- end }}
{{- end }}
