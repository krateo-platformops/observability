{{/*
KYVERNO'S QUEUE (config.kyvernoQueue, 0.1.79), only while it is enabled. Built like prometheus/clickhouse (values.yaml). Adds to the finished config:
  - receiver prometheus/kyverno-queue: one job over the running pods of one namespace with the label app.kubernetes.io/component=background-controller, port 8000,
    path /metrics, every 60 seconds. The address is the pod's with that port, whatever ports the pod declares; a pod that declares several is read once. On the node
    agent the job takes only the pods of its own node, so each pod is read by one agent. A Deployment reads them all.
  - metric_relabel_configs keep kyverno_updaterequest_total and nothing else; filter/kyverno-queue drops the receiver's own series of a scrape (up, scrape_*).
  - pipeline metrics/kyverno-queue to clickhouse/metrics. The namespace and the pod come from discovery, so it has no k8sattributes. It is no part of the copy for the export collector.
The Role that lists the pods is in templates/kyverno-queue-role.yaml. tests/kyverno-queue-scrape-docker.py, tests/kyverno-queue-render.py.
*/}}
{{- define "otel-collector-daemonset.kyvernoQueueNamespace" -}}
{{- $ns := .namespace | default "kyverno" | toString }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" $ns) }}{{ fail (printf "opentelemetry-collector.config.kyvernoQueue.namespace: %q is not a namespace." $ns) }}{{ end }}
{{- $ns }}
{{- end }}
{{- define "otel-collector-daemonset.withKyvernoQueue" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "kyvernoQueue: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $metric := "kyverno_updaterequest_total" }}
{{- $selector := dict "role" "pod" "label" "app.kubernetes.io/component=background-controller" }}
{{- if eq .mode "daemonset" }}{{ $_ := set $selector "field" "spec.nodeName=${env:K8S_NODE_NAME}" }}{{ end }}
{{- $job := dict
      "job_name" "kyverno-background-controller"
      "scrape_interval" "60s"
      "metrics_path" "/metrics"
      "kubernetes_sd_configs" (list (dict "role" "pod" "namespaces" (dict "names" (list (include "otel-collector-daemonset.kyvernoQueueNamespace" .kq))) "selectors" (list $selector)))
      "relabel_configs" (list
        (dict "source_labels" (list "__meta_kubernetes_pod_phase") "regex" "Running" "action" "keep")
        (dict "source_labels" (list "__meta_kubernetes_pod_ip") "regex" "(.+)" "replacement" "$$1:8000" "target_label" "__address__"))
      "metric_relabel_configs" (list (dict "source_labels" (list "__name__") "regex" $metric "action" "keep")) }}
{{- $receivers := $cfg.receivers | default dict }}
{{- $_ := set $receivers "prometheus/kyverno-queue" (dict "config" (dict "scrape_configs" (list $job))) }}
{{- $_ := set $cfg "receivers" $receivers }}
{{- $processors := $cfg.processors | default dict }}
{{- $_ := set $processors "filter/kyverno-queue" (dict "error_mode" "ignore" "metrics" (dict "metric" (list (printf "name != %q" $metric)))) }}
{{- $_ := set $cfg "processors" $processors }}
{{- $_ := set $cfg.service.pipelines "metrics/kyverno-queue" (dict "receivers" (list "prometheus/kyverno-queue") "processors" (list "memory_limiter" "filter/kyverno-queue") "exporters" (list "clickhouse/metrics")) }}
{{- toYaml $cfg }}
{{- end }}
