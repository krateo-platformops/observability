{{/*
Where a namespaced object of THIS chart (not the upstream subchart, which has its own
namespaceOverride) is rendered: namespaceOverride, else the release namespace. Takes the parent
context.
*/}}
{{- define "otel-collector-daemonset.namespace" -}}
{{- default .Release.Namespace .Values.namespaceOverride -}}
{{- end }}

{{/*
The checks no schema can express. Rendered by every wrapper template that needs them; prints
nothing. Takes the parent context. Schema (values.schema.json) refuses the shapes: a typo, a bad
character, a missing value. These refuse the combinations.
*/}}
{{- define "otel-collector-daemonset.guards" -}}
{{- $ts := .Values.tenantShipper }}
{{- $cht := ((index .Values "opentelemetry-collector").config).clickhouseTls | default dict }}
{{- if and .Values.hostAgent.enabled (not $ts.enabled) }}
{{- include "krateo-collector.clickhouseTlsPodGuard" (dict "ct" $cht "oc" (index .Values "opentelemetry-collector") "where" "the node agent") }}
{{- end }}
{{- if $ts.enabled }}
{{- if .Values.hostAgent.enabled }}
{{- fail "tenantShipper.enabled and hostAgent.enabled are both true. The shipper replaces the node agent (hostPorts, hostPath /, a ClusterRole) and must not render beside it: set hostAgent.enabled to false." }}
{{- end }}
{{- if ((((index .Values "opentelemetry-collector").config).exportCollector).endpoint) }}
{{- fail "tenantShipper.enabled is true and opentelemetry-collector.config.exportCollector.endpoint is set: the shipper carries one child's logs, which belong to that child and never leave the platform through the host's export path (and the shipper's config does not read exportCollector, so the key would do nothing). Clear exportCollector.endpoint." }}
{{- end }}
{{- if .Values.auditCollector.enabled }}
{{- fail "tenantShipper.enabled and auditCollector.enabled are both true. The shipper namespace is shared by every child and never holds an audit Deployment: set auditCollector.enabled to false." }}
{{- end }}
{{- range $k := list "name" "tenantNamespace" "childName" "endpoint" "secretName" }}
{{- if not (index $ts $k) }}
{{- fail (printf "tenantShipper.%s is required when tenantShipper.enabled is true." $k) }}
{{- end }}
{{- end }}
{{- if gt (len $ts.name) 48 }}
{{- fail (printf "tenantShipper.name %q is longer than 48 characters: <name>-log-shipper names the DaemonSet, ServiceAccount and ConfigMap and must stay within 63 characters." $ts.name) }}
{{- end }}
{{- if not (.Values.global).compositionId }}
{{- fail "global.compositionId is required when tenantShipper.enabled is true: it keys the shipper's checkpoint directory on the node. core-provider injects it into a composition's values." }}
{{- end }}
{{- if has $ts.tenantNamespace (list "krateo-system" "kube-system" "kube-public" "kube-node-lease" "default" "krateo-tenant-logs") }}
{{- fail (printf "tenantShipper.tenantNamespace %q is a platform namespace: the shipper reads one child's host namespace only." $ts.tenantNamespace) }}
{{- end }}
{{- if eq $ts.tenantNamespace (include "otel-collector-daemonset.namespace" .) }}
{{- fail (printf "the shipper would render in %q, which is tenantShipper.tenantNamespace: a shipper must never run in the tenant's own namespace. Install the release in the platform's shipper namespace (or set namespaceOverride)." $ts.tenantNamespace) }}
{{- end }}
{{- $host := first (splitList ":" $ts.endpoint) }}
{{- $parts := splitList "." $host }}
{{- if or (lt (len $parts) 2) (ne (index $parts 1) $ts.tenantNamespace) }}
{{- fail (printf "tenantShipper.endpoint %q does not name a Service in tenantShipper.tenantNamespace %q: its second DNS label must be the namespace (<service>.%s.svc:9000)." $ts.endpoint $ts.tenantNamespace $ts.tenantNamespace) }}
{{- end }}
{{- else if not .Values.hostAgent.enabled }}
{{- fail "hostAgent.enabled is false and tenantShipper.enabled is false: nothing would render. Enable one of them." }}
{{- end }}
{{- if .Values.networkPolicy.enabled }}
{{- if not .Values.hostAgent.enabled }}
{{- fail "networkPolicy.enabled is true and hostAgent.enabled is false: the tenant shipper receives nothing over the network, so there is no collector to protect. Set networkPolicy.enabled to false." }}
{{- end }}
{{- if ((index .Values "opentelemetry-collector").networkPolicy).enabled }}
{{- fail "networkPolicy.enabled and opentelemetry-collector.networkPolicy.enabled are both true. Policies for the same pods add up, so the second one would admit senders that are not in networkPolicy.namespaces. Set one of them to false." }}
{{- end }}
{{- end }}
{{- if .Values.hostAgent.enabled }}
{{- $subPc := index .Values "opentelemetry-collector" }}
{{- if and (eq $subPc.mode "deployment") (eq (default "" $subPc.priorityClassName) .Values.priorityClass.name) (not (eq .Values.priorityClass.create false)) }}
{{- if not (or $subPc.presets.logsCollection.enabled $subPc.presets.hostMetrics.enabled $subPc.presets.kubeletMetrics.enabled) }}
{{- fail (printf "opentelemetry-collector.mode is deployment (child mode) and opentelemetry-collector.priorityClassName is %q, the node agent's class. No PriorityClass is created in child mode, so the Deployment's pods would be refused. Set opentelemetry-collector.priorityClassName to \"\"." $subPc.priorityClassName) }}
{{- end }}
{{- end }}
{{- end }}
{{- if .Values.hostAgent.enabled }}
{{- $subTol := index .Values "opentelemetry-collector" }}
{{- if eq $subTol.mode "deployment" }}
{{- range $t := ($subTol.tolerations | default list) }}
{{- if and (eq (default "" $t.operator) "Exists") (not $t.key) }}
{{- fail "opentelemetry-collector.mode is deployment (child mode) and opentelemetry-collector.tolerations has an Exists toleration with no key, the node agent's default. A Deployment that tolerates every taint is not evicted from a dead node and lands on nodes reserved for other work. Set opentelemetry-collector.tolerations to [] (keyed tolerations stay allowed)." }}
{{- end }}
{{- end }}
{{- end }}
{{- end }}
{{- if and .Values.hostAgent.enabled .Values.namespaceOverride }}
{{- $sub := index .Values "opentelemetry-collector" }}
{{- $subNs := default .Release.Namespace (default "" $sub.namespaceOverride) }}
{{- if ne $subNs .Values.namespaceOverride }}
{{- fail (printf "namespaceOverride is %q but the node agent (the opentelemetry-collector subchart) renders in %q: <release>-local selects the agent's pods and must be in their namespace. Set opentelemetry-collector.namespaceOverride to the same value, or leave both unset." .Values.namespaceOverride $subNs) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The shipper's name, shared by its three objects: <tenantShipper.name>-log-shipper. The name is an input, not the
release name: core-provider names a composition's Helm release <composition>-<8 random characters>, so
nothing here may depend on .Release.Name, and there is no fallback to it. The platform passes the composition's
name (at most 39 characters); the render accepts up to 48, so the objects' name is at most 60. childName names no
object.
*/}}
{{- define "otel-collector-daemonset.tenantShipperName" -}}
{{- printf "%s-log-shipper" .Values.tenantShipper.name -}}
{{- end }}

{{/*
Labels on the DaemonSet and its pods. app.kubernetes.io/name and app.kubernetes.io/instance are the two
a NetworkPolicy or a Role may rely on.
*/}}
{{- define "otel-collector-daemonset.tenantShipperSelector" -}}
app.kubernetes.io/name: otel-collector-tenant-shipper
app.kubernetes.io/instance: {{ .Values.tenantShipper.name }}
component: tenant-shipper
{{- end }}
{{- define "otel-collector-daemonset.tenantShipperLabels" -}}
{{ include "otel-collector-daemonset.tenantShipperSelector" . }}
app.kubernetes.io/part-of: krateo
app.kubernetes.io/managed-by: {{ .Release.Service }}
observability.krateo.io/tenant-namespace: {{ .Values.tenantShipper.tenantNamespace }}
observability.krateo.io/child-name: {{ .Values.tenantShipper.childName }}
{{- end }}

{{/*
GOMEMLIMIT: 80% of the container's memory limit, as the upstream chart does. Only Mi and Gi limits
are understood; any other unit leaves it unset (memory_limiter still holds the line).
*/}}
{{- define "otel-collector-daemonset.tenantShipperGomemlimit" -}}
{{- $m := . | toString }}
{{- if hasSuffix "Mi" $m }}{{ div (mul (trimSuffix "Mi" $m | int) 80) 100 }}MiB
{{- else if hasSuffix "Gi" $m }}{{ div (mul (trimSuffix "Gi" $m | int) 1024 80) 100 }}MiB
{{- end }}
{{- end }}

{{/*
The shipper's collector config. ONE SOURCE for what the node agent already does: the filelog
operators (the container parser, recombine, the JSON severity and trace promotion) and the log
statements of the `transform` processor (ANSI strip, JWT redaction, authorization and cookie keys),
batch and memory_limiter are read from opentelemetry-collector.config in this chart's values, so a
change there reaches the shipper in the same release. Only a subchart that is switched off still has
its values here; its templates are not loaded, so nothing of the subchart is included.

What is new here, and the reason each line exists:
- include: the ONE glob. `_` ends the namespace, so tenant-a_ does not match tenant-ab.
- k8sattributes/tenant: one namespace watched (a Role suffices, no ClusterRole), the pod found by
  uid (the container parser takes it from the file path), and EXACTLY two annotations extracted,
  vcluster.loft.sh/object-name and object-namespace (0.1.58; before, vcluster.loft.sh/name and /namespace): the syncer always
  overwrites the object-* ones, while it fills name and namespace only when EMPTY, so a pod inside a child could set them and
  have its lines stored under another pod's name. There is NO fallback to the old ones, which would open the gap again: a pod
  without the object-* annotations is dropped by filter/unmapped (fail closed), never stored under a name it chose:
  never key_regex, so the vcluster.loft.sh/token-* annotations are not read into the pipeline.
- filter/unmapped: fail closed. A line from a pod the syncer did not make (no annotation) is dropped.
- transform/tenant-names: the child sees its own names; the host pod name is kept as host.pod.name;
  every resource key outside the allowlist is deleted; the file path is deleted.
- clickhouse: native port, INSERT only (create_schema false), logs table only, and a persistent
  sending queue on the same file_storage, bounded, so a restart or a credential rotation loses no
  queued batch. A full queue blocks the reader (the checkpoint does not move) instead of dropping.
*/}}
{{- define "otel-collector-daemonset.tenantShipperConfig" -}}
{{- $ts := .Values.tenantShipper }}
{{- $host := (index .Values "opentelemetry-collector").config }}
{{- $operators := ((($host.receivers).filelog).operators) }}
{{- $statements := ((($host.processors).transform).log_statements) }}
{{- if $statements }}
{{- $so := include "otel-collector-daemonset.scriptOutput.groups" (dict "so" $host.scriptOutput "own" (include "otel-collector-daemonset.namespace" .) "shipper" true) | fromYamlArray }}
{{- $so = concat $so (include "otel-collector-daemonset.jsonOnly.groups" (dict "names" $host.jsonOnlyContainers) | fromYamlArray) }}
{{- $so = concat $so (include "otel-collector-daemonset.clickhouseErrors.groups" (dict "names" (($host.scriptOutput | default dict).clickhouseErrorContainers | default list)) | fromYamlArray) }}
{{- $statements = concat $so $statements | toYaml | fromYamlArray }}
{{- include "krateo-collector.prefixGroups" (dict "groups" $statements) }}
{{- end }}
{{- $batch := (($host.processors).batch) }}
{{- $limiter := (($host.processors).memory_limiter) }}
{{- $am := $host.addressMinimisation | default dict }}
{{- if not (and $operators $statements $batch $limiter) }}
{{- fail "tenantShipper reads the filelog operators, the transform log_statements, batch and memory_limiter from opentelemetry-collector.config, and one of them is missing there." }}
{{- end -}}
extensions:
  health_check:
    endpoint: ${env:MY_POD_IP}:13133
  file_storage:
    directory: /var/lib/otelcol
receivers:
  filelog:
    include:
      - /var/log/pods/{{ $ts.tenantNamespace }}_*/*/*.log
    start_at: beginning
    include_file_path: true
    include_file_name: false
    storage: file_storage
    retry_on_failure:
      enabled: true
    operators:
      {{- toYaml $operators | nindent 6 }}
processors:
  memory_limiter:
    {{- toYaml $limiter | nindent 4 }}
  k8sattributes/tenant:
    auth_type: serviceAccount
    filter:
      namespace: {{ $ts.tenantNamespace }}
    wait_for_metadata: true
    wait_for_metadata_timeout: 10s
    pod_association:
      - sources:
          - from: resource_attribute
            name: k8s.pod.uid
    extract:
      metadata:
        - k8s.pod.name
      annotations:
        - from: pod
          key: vcluster.loft.sh/object-name
          tag_name: vcluster.pod.name
        - from: pod
          key: vcluster.loft.sh/object-namespace
          tag_name: vcluster.namespace
  filter/unmapped:
    error_mode: ignore
    logs:
      log_record:
        - 'resource.attributes["vcluster.pod.name"] == nil or resource.attributes["vcluster.namespace"] == nil'
  transform:
    error_mode: ignore
    log_statements:
      {{- toYaml $statements | nindent 6 }}
{{- if $am.enabled }}
  {{- /* A visitor's public address in a child pod's line (the gateway's own error lines have this shape) is stored as its network, like on the node agent (0.1.59): the same statements, from the same definition. */}}
  {{- $address := include "otel-collector-daemonset.addr.logGroups" (dict "cfg" $am) | fromYamlArray }}
  {{- include "krateo-collector.prefixGroups" (dict "groups" $address) }}
  transform/address-minimise:
    error_mode: ignore
    log_statements:
      {{- $address | toYaml | nindent 6 }}
{{- end }}
  transform/tenant-names:
    error_mode: ignore
    log_statements:
      - context: log
        statements:
          - 'delete_key(log.attributes, "log.file.path")'
      - context: resource
        statements:
          - 'set(resource.attributes["host.pod.name"], resource.attributes["k8s.pod.name"]) where resource.attributes["k8s.pod.name"] != nil'
          - 'set(resource.attributes["k8s.pod.name"], resource.attributes["vcluster.pod.name"]) where resource.attributes["vcluster.pod.name"] != nil'
          - 'set(resource.attributes["k8s.namespace.name"], resource.attributes["vcluster.namespace"]) where resource.attributes["vcluster.namespace"] != nil'
          - 'keep_matching_keys(resource.attributes, "^(k8s\\.pod\\.name|k8s\\.namespace\\.name|k8s\\.container\\.name|k8s\\.container\\.restart_count|host\\.pod\\.name)$")'
  batch:
    {{- toYaml $batch | nindent 4 }}
exporters:
  clickhouse:
    endpoint: tcp://{{ $ts.endpoint }}
    username: chlog-writer
    password: ${env:CH_PASSWORD}
    database: default
    logs_table_name: otel_logs
    create_schema: false
    timeout: 10s
    retry_on_failure:
      enabled: true
      initial_interval: 5s
      max_interval: 30s
      max_elapsed_time: 300s
    sending_queue:
      enabled: true
      num_consumers: 2
      queue_size: 100
      block_on_overflow: true
      storage: file_storage
      {{- /* the batch processor in front forms the inserts; said here, not left to the exporter's default */}}
      batch:
        enabled: false
service:
  extensions:
    - health_check
    - file_storage
  pipelines:
    logs:
      receivers:
        - filelog
      processors:
        - memory_limiter
        - k8sattributes/tenant
        - filter/unmapped
        - transform
{{- if $am.enabled }}
        - transform/address-minimise
{{- end }}
        - transform/tenant-names
        - batch
      exporters:
        - clickhouse
{{- end }}
