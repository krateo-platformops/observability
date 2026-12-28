{{/*
This chart renders the collector's ConfigMap itself (configmap.yaml), and the upstream
opentelemetry-collector subchart mounts it (values.yaml: configMap.create false,
configMap.existingName), as otel-collector-deployment and otel-collector-tailsampling do. Why: to
leave out upstream's default jaeger, prometheus and zipkin receivers, which this agent never runs.
A `null` in values.yaml cannot do it: Helm 4.2 and later drop a parent chart's own nulls before the subchart's
defaults merge in (upstream Helm change 31979), so under Helm 4 they would come back.

Every template here takes the SUBCHART's context: (index .Subcharts "opentelemetry-collector") from
configmap.yaml, and the subchart's own `.` from the podAnnotations checksum (values.yaml), which
upstream renders with tpl. Named templates are shared between a chart and its subcharts, so both
reach these, and both reach upstream's own helpers.
*/}}

{{/*
Upstream 0.170.0's default config entries this agent does not run (upstream values.yaml,
config.receivers.jaeger at lines 236-243, config.receivers.prometheus at lines 251-258 and
config.receivers.zipkin at lines 259-260). No pipeline names them, so the collector never started
them. jaeger's and zipkin's ports are closed (values.yaml ports): leaving them declared would be a
trap, since a pipeline that names one starts a receiver that binds inside the pod but no port
reaches. prometheus is upstream's self-scrape of the collector's own telemetry on :8888; nothing
here consumes it. A prometheus receiver set under config (a scrape config of your own, as in the
Prometheus-to-OTLP procedure in docs/configuration.md) differs from this default and is kept;
prometheus/agentgateway is a different id and is never touched.

Each is left out of the config only while it still holds exactly upstream's default, i.e. nobody
set it: a value set under opentelemetry-collector.config.<path> is kept. If a later upstream version
changes one of these defaults, it no longer matches and appears in the config, and
tests/collector-helm4-render.py fails on it.

A whole receiver is also kept, default or not, while a pipeline names it (an extension: while
service.extensions names it): the collector refuses to start on a pipeline naming an undeclared
receiver. Default pipelines in the list are left out first, so their receivers do not count.
*/}}
{{- define "otel-collector-daemonset.upstreamDefaultsNotRun" -}}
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
{{- end }}

{{/*
The collector config: opentelemetry-collector.config (this chart's values.yaml, upstream's defaults
and any override, merged by Helm as before) without the entries above, then built by upstream's own
config template, so presets (logsCollection, hostMetrics, kubernetesAttributes, kubeletMetrics),
internalTelemetryViaOTLP, rewriteDeprecatedComponentNames and its tpl pass apply exactly as when
upstream rendered the ConfigMap.
*/}}
{{- define "otel-collector-daemonset.collectorConfig" -}}
{{- $ctx := deepCopy . }}
{{- /* config.krateoGateway is this chart's own key, not a collector setting: read it, and take it out of
       the copy upstream builds the config from. */}}
{{- $gw := $ctx.Values.config.krateoGateway | default dict }}
{{- $_ := unset $ctx.Values.config "krateoGateway" }}
{{- /* config.extraOtlpLogSources is this chart's own key too: read it, take it out of the copy. */}}
{{- $sources := $ctx.Values.config.extraOtlpLogSources | default list }}
{{- $_ := unset $ctx.Values.config "extraOtlpLogSources" }}
{{- /* config.exportCollector is this chart's own key too: read it, take it out of the copy. */}}
{{- $exp := $ctx.Values.config.exportCollector | default dict }}
{{- $_ := unset $ctx.Values.config "exportCollector" }}
{{- /* config.addressMinimisation is this chart's own key too: read it, take it out of the copy. */}}
{{- $am := $ctx.Values.config.addressMinimisation | default dict }}
{{- $_ := unset $ctx.Values.config "addressMinimisation" }}
{{- /* config.scriptOutput is this chart's own key too: read it, take it out of the copy. Its groups run before every other one of `transform`. */}}
{{- $so := include "otel-collector-daemonset.scriptOutput.groups" (dict "so" $ctx.Values.config.scriptOutput "own" $ctx.Release.Namespace "shipper" false) | fromYamlArray }}
{{- $_ := unset $ctx.Values.config "scriptOutput" }}
{{- $tr := (($ctx.Values.config.processors).transform) | default dict }}
{{- if and $so $tr.log_statements }}{{ $_ := set $tr "log_statements" (concat $so $tr.log_statements) }}{{ end }}
{{- /* config.selfTelemetry is this chart's own key too: read it, take it out of the copy. */}}
{{- $st := $ctx.Values.config.selfTelemetry | default dict }}
{{- $_ := unset $ctx.Values.config "selfTelemetry" }}
{{- /* config.clickhouseTls is this chart's own key too: read it, take it out of the copy. */}}
{{- $cht := $ctx.Values.config.clickhouseTls | default dict }}
{{- $_ := unset $ctx.Values.config "clickhouseTls" }}
{{- $drops := include "otel-collector-daemonset.upstreamDefaultsNotRun" . | fromYamlArray }}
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
{{- if $gw.forwardOnly }}
{{- if not $gw.endpoint }}
{{- fail "opentelemetry-collector.config.krateoGateway.forwardOnly is set but krateoGateway.endpoint is empty: a forward-only collector has nowhere to send. Set the endpoint, or clear forwardOnly." }}
{{- end }}
{{- $presets := $ctx.Values.presets | default dict }}
{{- $on := list }}
{{- range $p := list "logsCollection" "hostMetrics" "kubeletMetrics" }}
  {{- if (index $presets $p | default dict).enabled }}{{ $on = append $on $p }}{{ end }}
{{- end }}
{{- if $on }}
{{- fail (printf "opentelemetry-collector.config.krateoGateway.forwardOnly is set and presets %s are enabled: they feed logs or read the node, and a forward-only collector keeps only a metrics pipeline to the gateway. Set opentelemetry-collector.presets.<name>.enabled to false." (join ", " $on)) }}
{{- end }}
{{- range $e := ($ctx.Values.extraEnvs | default list) }}
{{- if has ($e.name | default "") (list "CH_USERNAME" "CH_PASSWORD") }}
{{- fail (printf "opentelemetry-collector.config.krateoGateway.forwardOnly is set and extraEnvs still carries %s, which reads a Secret (otel-clickhouse-credentials) a sandbox run namespace does not have, and a forward-only collector writes to no ClickHouse. Set opentelemetry-collector.extraEnvs to []." $e.name) }}
{{- end }}
{{- end }}
{{- $cluster := list }}
{{- if (($presets).kubernetesAttributes | default dict).enabled }}{{ $cluster = append $cluster "presets.kubernetesAttributes.enabled" }}{{ end }}
{{- if ($ctx.Values.clusterRole | default dict).create }}{{ $cluster = append $cluster "clusterRole.create" }}{{ end }}
{{- if $cluster }}
{{- fail (printf "opentelemetry-collector.config.krateoGateway.forwardOnly is set and opentelemetry-collector.%s is true: that renders a ClusterRole and ClusterRoleBinding named after the release, which a forward-only collector does not need (its pipeline uses no k8sattributes), which collide across concurrent runs and which a namespace delete leaves behind. Set opentelemetry-collector.presets.kubernetesAttributes.enabled to false and opentelemetry-collector.clusterRole.create to false." (join " and opentelemetry-collector." $cluster)) }}
{{- end }}
{{- end }}
{{- if or $exp.endpoint $exp.auditEndpoint }}
{{- if not $exp.endpoint }}
{{- fail "opentelemetry-collector.config.exportCollector.auditEndpoint is set but exportCollector.endpoint is empty: audit records are forwarded next to the rest of what this agent writes, never alone. Set the endpoint, or clear auditEndpoint." }}
{{- end }}
{{- if $gw.forwardOnly }}
{{- fail "opentelemetry-collector.config.exportCollector.endpoint is set and krateoGateway.forwardOnly is true: a forward-only collector writes to no ClickHouse, and what it carries is one sandbox run's metrics, which go to the gateway and nowhere else. Clear one of them." }}
{{- end }}
{{- if eq $ctx.Values.mode "deployment" }}
{{- fail "opentelemetry-collector.config.exportCollector.endpoint is set in child mode (mode: deployment): a child cluster's telemetry belongs to that child and must not leave the platform through the host's export path. Clear exportCollector.endpoint." }}
{{- end }}
{{- if ne $ctx.Values.mode "daemonset" }}
{{- fail (printf "opentelemetry-collector.config.exportCollector.endpoint is set and opentelemetry-collector.mode is %q: the export copy is defined for the node agent (mode: daemonset) only." $ctx.Values.mode) }}
{{- end }}
{{- end }}
{{- $base := "" }}
{{- if eq $ctx.Values.mode "daemonset" }}
{{- $base = include "opentelemetry-collector.daemonsetConfig" $ctx }}
{{- else if eq $ctx.Values.mode "deployment" }}
{{- $base = include "otel-collector-daemonset.childConfig" $ctx }}
{{- else }}
{{- $base = include "opentelemetry-collector.deploymentConfig" $ctx }}
{{- end }}
{{- if $sources }}
{{- if $gw.forwardOnly }}
{{- fail "opentelemetry-collector.config.extraOtlpLogSources is set and krateoGateway.forwardOnly is true: a forward-only collector has no logs pipeline and no ClickHouse exporter. Clear one of them." }}
{{- end }}
{{- if eq $ctx.Values.mode "deployment" }}
{{- fail "opentelemetry-collector.config.extraOtlpLogSources is set in child mode (mode: deployment): the child's logs/otlp-pods pipeline already writes every OTLP log that is not an audit record or the gateway's access log to otel_logs, so the list would write it twice. Clear the list." }}
{{- end }}
{{- $base = include "otel-collector-daemonset.withOtlpLogSources" (dict "config" $base "sources" $sources) }}
{{- end }}
{{- /* The platform's resource names are set by the collector (see withResourceNames), in every mode. */}}
{{- $base = include "otel-collector-daemonset.withResourceNames" (dict "config" $base) }}
{{- /* The identity of pushed telemetry is the connection's (see withPushedIdentity). Node agent only: child mode and forwardOnly
       are not the agent's senders and export is refused there. */}}
{{- if and (eq $ctx.Values.mode "daemonset") (not $gw.forwardOnly) }}
{{- $base = include "otel-collector-daemonset.withPushedIdentity" (dict "config" $base) }}
{{- end }}
{{- $base = include "otel-collector-daemonset.withImageTag" (dict "config" $base) }}
{{- /* Visitors' addresses, shortened (0.1.59). Node agent only, like the pushed identity. */}}
{{- if and (or (eq $ctx.Values.mode "daemonset") (eq $ctx.Values.mode "deployment")) (not $gw.forwardOnly) (or $am.enabled (($am.audit | default dict).enabled) (($am.traces | default dict).enabled)) }}
{{- $base = include "otel-collector-daemonset.withAddressMinimisation" (dict "config" $base "am" $am) }}
{{- end }}
{{- if $exp.endpoint }}
{{- $base = include "otel-collector-daemonset.withExportCollector" (dict "config" $base "ec" $exp) }}
{{- end }}
{{- if and (not $gw.endpoint) $gw.runId }}
{{- fail "opentelemetry-collector.config.krateoGateway.runId is set but krateoGateway.endpoint is empty: the run id is stamped only on what is forwarded to the gateway. Set the endpoint, or clear the run id." }}
{{- end }}
{{- if $gw.endpoint }}
{{- $base = include "otel-collector-daemonset.withGateway" (dict "config" $base "gw" $gw) }}
{{- end }}
{{- /* The collector's own statistics (templates/_self-telemetry.tpl, one definition for every collector chart). Not in a
       forward-only sandbox collector: it writes to no ClickHouse. */}}
{{- if and $st.enabled (not $gw.forwardOnly) }}
{{- $base = include "krateo-collector.withSelfTelemetry" (dict "config" $base "st" $st) }}
{{- if (($st.refusedRequests | default dict).enabled) }}
{{- $base = include "otel-collector-daemonset.withRefusedRequests" (dict "config" $base) }}
{{- end }}
{{- end }}
{{- include "krateo-collector.withClickhouseTls" (dict "config" $base "ct" $cht "oc" $ctx.Values "names" (list "CH_USERNAME" "CH_PASSWORD") "where" "opentelemetry-collector.config.clickhouseTls") }}
{{- end }}

{{/*
EXTRA OTLP LOG SOURCES (config.extraOtlpLogSources, a list of {serviceName, scopeName}), only while it is non-empty.
logs/gateway and logs/audit each keep one class of the OTLP log stream and drop the rest, so a record from any other
OTLP log producer (a session relay's billing records, say) reaches no table. This adds ONE pipeline,
logs/otlp-sources: the same otlp receiver, the same processors as logs/gateway (`transform` stays: it carries the JWT
redaction every log pipeline here has, and its other statements are inert for these records), filter/otlp-sources,
and the same `clickhouse` exporter (otel_logs, 7 days).
filter/otlp-sources DROPS a record unless its (resource service.name, instrumentation scope name) is one of the listed
pairs. It also drops what logs/audit and logs/gateway keep (event.name audit; scope request or agentgateway.access
with a `gateway` attribute), whatever the list says, so a record is never written twice: the three keep-sets are
disjoint by construction, not by assumption about what a producer sends. Values are written with toJson, so a
quote or backslash cannot leave the OTTL string (the schema pattern forbids them anyway).
Empty or unset: this template is not called and the config is the one built before, byte for byte.
*/}}
{{- define "otel-collector-daemonset.withOtlpLogSources" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "extraOtlpLogSources: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $pairs := list }}
{{- range $s := .sources }}
  {{- $pairs = append $pairs (printf "(resource.attributes[\"service.name\"] == %s and instrumentation_scope.name == %s)" (toJson $s.serviceName) (toJson $s.scopeName)) }}
{{- end }}
{{- $processors := $cfg.processors | default dict }}
{{- $_ := set $processors "filter/otlp-sources" (dict "error_mode" "ignore" "logs" (dict "log_record" (list
      (printf "not (%s)" (join " or " $pairs))
      "attributes[\"event.name\"] == \"audit\""
      "(instrumentation_scope.name == \"request\" or instrumentation_scope.name == \"agentgateway.access\") and attributes[\"gateway\"] != nil"))) }}
{{- $_ := set $cfg "processors" $processors }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- $_ := set $pipelines "logs/otlp-sources" (dict "receivers" (list "otlp") "processors" (list "memory_limiter" "k8sattributes" "transform" "transform/event-name" "filter/otlp-sources") "exporters" (list "clickhouse")) }}
{{- toYaml $cfg }}
{{- end }}

{{/*
RESOURCE NAMES OF THE PLATFORM ARE SET BY THE COLLECTOR (0.1.72), in every mode. k8sattributes stores a pod's labels under their own keys and the
annotations resource.opentelemetry.io/<name> under <name>. The names the platform sets or reads itself (telemetry.source, k8s.*, krateo.<name>,
service.*, container.*) all have a dot and no slash. So, for each k8sattributes:
  - the rule that takes every pod label takes the keys with a slash (app.kubernetes.io/name, helm.sh/chart, krateo.io/composition-id) and the keys
    without a dot (app); a key with a dot and no slash is not stored. The same for the rule of presets.kubernetesAttributes.extractAllPodAnnotations;
  - of the annotations resource.opentelemetry.io/<name>, service.name, service.version, service.namespace, service.instance.id,
    deployment.environment and deployment.environment.name are taken, the ones that describe a workload.
A rule of your own that names a label or an annotation, or has another key_regex, stays as you wrote it. The collector anchors key_regex itself.
Written here and not in values.yaml: the preset adds its rules at render time, and Helm's merge skips a `false` set over the preset's `true`.
telemetry.source on pushed telemetry: see withPushedIdentity. tests/resource-names-kind.py, tests/export-senders-render.py.
*/}}
{{- define "otel-collector-daemonset.withResourceNames" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "resource names: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $keys := "[^.]*|[^/]*/.*" }}
{{- $named := "resource\\.opentelemetry\\.io/(service\\.(?:name|version|namespace|instance\\.id)|deployment\\.environment(?:\\.name)?)" }}
{{- range $id, $proc := ($cfg.processors | default dict) }}
  {{- if and (has (first (splitList "/" $id)) (list "k8sattributes" "k8s_attributes")) (kindIs "map" $proc) }}
  {{- $extract := $proc.extract | default dict }}
  {{- range $kind := list "labels" "annotations" }}
    {{- range $rule := (index $extract $kind | default list) }}
      {{- if and (eq ($rule.key_regex | default "") "(.*)") (eq ($rule.from | default "pod") "pod") }}{{ $_ := set $rule "key_regex" (printf "(%s)" $keys) }}{{ end }}
    {{- end }}
  {{- end }}
  {{- if $extract.otel_annotations }}
    {{- $_ := set $extract "otel_annotations" false }}
    {{- $_ := set $extract "annotations" (append ($extract.annotations | default list) (dict "tag_name" "$$1" "key_regex" $named "from" "pod")) }}
  {{- end }}
  {{- end }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}

{{/*
IDENTITY OF PUSHED TELEMETRY IS THE CONNECTION'S (0.1.54), always, node agent (mode daemonset) and the replicated audit collector
cut from its config. Not in child mode or forwardOnly (not the agent's senders; the export copy is refused there).

WHY. k8sattributes fills a resource attribute only when the resource does not already carry it (contrib 0.158.0,
processor.go setResourceAttribute: written "if !found || value == \"\""), and it reads the pod to look up from the resource's own
k8s.pod.ip and k8s.pod.uid BEFORE the connection (the pod_association order). So a sender could claim another namespace, or another
pod's IP or uid, and the claim stood and chose the pod. The export collector scopes on k8s.namespace.name, so a claim would talk
telemetry into the export scope.

WHAT, on every pipeline fed by the otlp receiver alone (logs/audit, logs/gateway, logs/otlp-sources, traces, and metrics/otlp, the
OTLP half of what used to be the single `metrics` pipeline; `metrics` keeps hostmetrics and kubeletstats, which set pod identity
themselves and are not touched; `logs` (filelog) and the scrapers are not touched):
  1. transform/identity-claim, BEFORE k8sattributes: every identity key the sender set (k8s.namespace.name, k8s.pod.name and each key a
     k8sattributes pod_association reads from the resource: here k8s.pod.ip and k8s.pod.uid) is copied to krateo.tmp.claim.<key> and
     deleted, and a sender-set krateo.identity.unverified is deleted. Association can now only come from the connection.
     telemetry.source is deleted too (0.1.72): the collector that reads events and objects from the Kubernetes API sets it, a sender does not.
  2. k8sattributes, as before.
  3. transform/identity-verify, right after: k8sattributes sets k8s.pod.uid when (and only when) the connection resolved to a pod,
     because the claimed one was removed and k8s.pod.uid is in its extract.metadata (the render fails if it is not).
     Resolved: the connection wins, the claims are dropped. Unresolved: every claimed key is restored (so what ClickHouse holds for a
     sender the agent cannot identify does not change) and the resource attribute krateo.identity.unverified is set to "true"; it is
     also set when nothing resolved and nothing was claimed. krateo.tmp.* never leaves the transform.
     The marker is part of the contract with the export collector, which never exports marked data.
  error_mode ignore, on purpose. The statements are plain resource-key copies and deletes that cannot fail; `propagate` would send an
  error to the receiver, which the OTLP client answers by sending the request again to every other pipeline fed by the same receiver
  (the duplication measured for an export refusal). The verify statements are ordered to fail closed instead: the marker is set first
  and unconditionally and removed only for a resolved pod, so a statement that stopped partway leaves data marked, never unmarked and
  unresolved.
Pipelines with no k8sattributes (logs/gateway-audit and the counter branches logs/gateway-audit-excluded and logs/gateway-refused-hop)
have nothing to resolve identity from. Their records are the gateway's own audit and access-log facts, not workload telemetry, and
carry no namespace. What is right there is neither to trust a claim nor to invent an identity: transform/identity-strip deletes the
identity keys (and the marker) a sender set, and sets nothing. The data is then namespace-less, which the export collector reads as
"no namespace", and the unverified marker is not set because no claim is kept. traces/slo keeps only service.name already
(transform/slo-resource). In the traces pipeline the verify step runs before transform/browser-resource, which still trims a
browser span to service.name (marker included: a browser span has no identity to export either way).
*/}}
{{- define "otel-collector-daemonset.withPushedIdentity" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "pushed identity: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $processors := $cfg.processors | default dict }}
{{- $keys := list "k8s.namespace.name" "k8s.pod.name" }}
{{- range $id, $proc := $processors }}
  {{- if eq (first (splitList "/" $id)) "k8sattributes" }}
  {{- if not (has "k8s.pod.uid" (($proc.extract | default dict).metadata | default list)) }}
  {{- fail (printf "processor %s does not extract k8s.pod.uid: the pushed-identity check reads it to know the connection resolved to a pod. Add k8s.pod.uid to its extract.metadata." $id) }}
  {{- end }}
  {{- range $assoc := ($proc.pod_association | default list) }}
    {{- range $src := ($assoc.sources | default list) }}
      {{- if eq ($src.from | default "") "resource_attribute" }}{{ $keys = append $keys $src.name }}{{ end }}
    {{- end }}
  {{- end }}
  {{- end }}
{{- end }}
{{- $keys = $keys | uniq | sortAlpha }}
{{- $claim := list }}
{{- $verify := list "set(attributes[\"krateo.identity.unverified\"], \"true\")" "set(attributes[\"krateo.tmp.resolved\"], \"true\") where attributes[\"k8s.pod.uid\"] != nil" "delete_key(attributes, \"krateo.identity.unverified\") where attributes[\"krateo.tmp.resolved\"] != nil" }}
{{- $source := "delete_key(attributes, \"telemetry.source\")" }}
{{- $strip := list "delete_key(attributes, \"krateo.identity.unverified\")" $source }}
{{- $claim = append $claim "delete_key(attributes, \"krateo.identity.unverified\")" }}
{{- $claim = append $claim $source }}
{{- range $k := $keys }}
  {{- $claim = append $claim (printf "set(attributes[\"krateo.tmp.claim.%s\"], attributes[\"%s\"]) where attributes[\"%s\"] != nil" $k $k $k) }}
  {{- $claim = append $claim (printf "delete_key(attributes, \"%s\")" $k) }}
  {{- $verify = append $verify (printf "set(attributes[\"%s\"], attributes[\"krateo.tmp.claim.%s\"]) where attributes[\"krateo.tmp.resolved\"] == nil and attributes[\"krateo.tmp.claim.%s\"] != nil" $k $k $k) }}
  {{- $strip = append $strip (printf "delete_key(attributes, \"%s\")" $k) }}
{{- end }}
{{- range $k := $keys }}
  {{- $verify = append $verify (printf "delete_key(attributes, \"krateo.tmp.claim.%s\")" $k) }}
{{- end }}
{{- $verify = append $verify "delete_key(attributes, \"krateo.tmp.resolved\")" }}
{{- range $name, $stmts := dict "transform/identity-claim" $claim "transform/identity-verify" $verify "transform/identity-strip" $strip }}
{{- $_ := set $processors $name (dict "error_mode" "ignore"
      "log_statements" (list (dict "context" "resource" "statements" $stmts))
      "metric_statements" (list (dict "context" "resource" "statements" $stmts))
      "trace_statements" (list (dict "context" "resource" "statements" $stmts))) }}
{{- end }}
{{- $_ := set $cfg "processors" $processors }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- /* metrics: the OTLP half becomes its own pipeline, with the same processors and exporters. */}}
{{- if hasKey $pipelines "metrics" }}
  {{- $m := index $pipelines "metrics" }}
  {{- if has "otlp" $m.receivers }}
    {{- $_ := set $pipelines "metrics/otlp" (deepCopy $m) }}
    {{- $_ := set (index $pipelines "metrics/otlp") "receivers" (list "otlp") }}
    {{- $rest := without $m.receivers "otlp" }}
    {{- if $rest }}{{ $_ := set $m "receivers" $rest }}{{ else }}{{ $_ := unset $pipelines "metrics" }}{{ end }}
  {{- end }}
{{- end }}
{{- range $name := list "logs/audit" "logs/gateway" "logs/otlp-sources" "traces" "metrics/otlp" "logs/gateway-audit" "logs/gateway-audit-excluded" "logs/gateway-refused-hop" }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- $procs := $p.processors | default list }}
  {{- $new := list }}
  {{- if and (has "k8sattributes" $procs) (ne $name "logs/gateway-audit") (ne $name "logs/gateway-audit-excluded") (ne $name "logs/gateway-refused-hop") }}
    {{- range $x := $procs }}
      {{- if eq $x "k8sattributes" }}{{ $new = concat $new (list "transform/identity-claim" "k8sattributes" "transform/identity-verify") }}{{ else }}{{ $new = append $new $x }}{{ end }}
    {{- end }}
  {{- else }}
    {{- $at := 0 }}
    {{- if and $procs (eq (first $procs) "memory_limiter") }}{{ $at = 1 }}{{ end }}
    {{- range $i, $x := $procs }}
      {{- if eq $i $at }}{{ $new = append $new "transform/identity-strip" }}{{ end }}
      {{- $new = append $new $x }}
    {{- end }}
    {{- if le (len $procs) $at }}{{ $new = append $new "transform/identity-strip" }}{{ end }}
  {{- end }}
  {{- $_ := set $p "processors" $new }}
  {{- end }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}

{{/*
THE IMAGE TAG KEEPS ITS STORED NAME (0.1.70), in every mode. Rows carry the tag of a container's image as the text container.image.tag. The
collector's k8sattributes now gives it as container.image.tags, a list with one entry. So, for each k8sattributes that extracts
container.image.tag:
  - container.image.tags is added to its extract.metadata (container.image.tag stays, for an image tag of your own that still writes it);
  - transform/image-tag, right after it, writes container.image.tag from the first entry when it is absent or empty (a value the sender set
    stands, as before) and removes the list;
  - in a pipeline fed by the otlp receiver a list the SENDER set is moved aside first (transform/image-tag-claim) and put back afterwards: it
    is the sender's, and k8sattributes would not write its own over it.
Written as a rule of this chart and not as a feature gate, because a gate is removed after some releases. tests/collector-image-compare-docker.py
and tests/export-identity-kind.py hold it.
*/}}
{{- define "otel-collector-daemonset.withImageTag" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "image tag: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $processors := $cfg.processors | default dict }}
{{- $with := list }}
{{- range $id, $proc := $processors }}
  {{- if and (has (first (splitList "/" $id)) (list "k8sattributes" "k8s_attributes")) (kindIs "map" $proc) }}
  {{- $extract := $proc.extract | default dict }}
  {{- $md := $extract.metadata | default list }}
  {{- if has "container.image.tag" $md }}
    {{- $with = append $with $id }}
    {{- if not (has "container.image.tags" $md) }}{{ $_ := set $extract "metadata" (append $md "container.image.tags") }}{{ end }}
  {{- end }}
  {{- end }}
{{- end }}
{{- $claimed := false }}
{{- $used := false }}
{{- range $name, $p := (($cfg.service | default dict).pipelines | default dict) }}
  {{- $new := list }}
  {{- range $x := ($p.processors | default list) }}
    {{- if has $x $with }}
      {{- $used = true }}
      {{- if has "otlp" ($p.receivers | default list) }}{{ $claimed = true }}{{ $new = append $new "transform/image-tag-claim" }}{{ end }}
      {{- $new = concat $new (list $x "transform/image-tag") }}
    {{- else }}
      {{- $new = append $new $x }}
    {{- end }}
  {{- end }}
  {{- if $new }}{{ $_ := set $p "processors" $new }}{{ end }}
{{- end }}
{{- $tags := "attributes[\"container.image.tags\"]" }}
{{- $aside := "attributes[\"krateo.tmp.claim.container.image.tags\"]" }}
{{- $claim := list "delete_key(attributes, \"krateo.tmp.claim.container.image.tags\")" (printf "set(%s, %s) where %s != nil" $aside $tags $tags) "delete_key(attributes, \"container.image.tags\")" }}
{{- $keep := list
      (printf "set(attributes[\"container.image.tag\"], %s[0]) where (attributes[\"container.image.tag\"] == nil or attributes[\"container.image.tag\"] == \"\") and IsList(%s) and Len(%s) > 0" $tags $tags $tags)
      "delete_key(attributes, \"container.image.tags\")"
      (printf "set(%s, %s) where %s != nil" $tags $aside $aside)
      "delete_key(attributes, \"krateo.tmp.claim.container.image.tags\")" }}
{{- range $name, $stmts := dict "transform/image-tag-claim" (ternary $claim list $claimed) "transform/image-tag" (ternary $keep list $used) }}
{{- if $stmts }}
{{- $_ := set $processors $name (dict "error_mode" "ignore"
      "log_statements" (list (dict "context" "resource" "statements" $stmts))
      "metric_statements" (list (dict "context" "resource" "statements" $stmts))
      "trace_statements" (list (dict "context" "resource" "statements" $stmts))) }}
{{- end }}
{{- end }}
{{- if $processors }}{{ $_ := set $cfg "processors" $processors }}{{ end }}
{{- toYaml $cfg }}
{{- end }}

{{/*
THE EXPORT COPY (0.1.54), only while config.exportCollector.endpoint is set (default empty: nothing here is
rendered, and the config is what it is without the key). This chart's own key, read and removed above.
It sends a copy of what this agent writes to ClickHouse to the in-cluster export collector (chart
otel-collector-export, Service krateo-otel-export), which alone holds the outbound endpoints, their credentials
and the rule for which namespaces' telemetry may leave. Plaintext OTLP/gRPC: the hop is inside the cluster.

Adds exporter otlp_grpc/export and appends it AFTER the ClickHouse exporter to the `exporters` of every pipeline that
writes a table here: logs, logs/gateway, logs/otlp-sources (when extraOtlpLogSources made it), metrics,
metrics/otlp (the OTLP half of metrics, see withPushedIdentity), metrics/slo, metrics/agentgateway, metrics/clickhouse and the two counter pipelines
metrics/gateway-audit-excluded and metrics/gateway-refused-hop. NOT `traces`: spans leave this agent for the
tail sampler (loadbalancing), which forwards what it keeps (otel-collector-tailsampling). NOT metrics/gateway
(krateoGateway, a child's forward to the host) and not the pipelines that end in a connector.
With auditEndpoint set, exporter otlp_grpc/export-audit (the export collector's audit port, 4319) is appended to
logs/audit and logs/gateway-audit and to nothing else, so the audit stream reaches the export collector on a port
of its own and never through the logs port. auditCollector (the replicated audit Deployment) is cut out of this
same rendered config, so it forwards the same way: once a sender points at it, the agents no longer see those
records and the audit collector is the one that forwards them. Both ends listen to a record once, never twice.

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
{{- define "otel-collector-daemonset.withExportCollector" -}}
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
{{- if $ec.auditEndpoint }}
{{- $_ := set $exporters "otlp_grpc/export-audit" (dict
      "endpoint" $ec.auditEndpoint
      "tls" (dict "insecure" true)
      "timeout" "2s"
      "retry_on_failure" (dict "enabled" false)
      "sending_queue" (dict "enabled" true "queue_size" 100)) }}
{{- end }}
{{- $_ := set $cfg "exporters" $exporters }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- $connectors := $cfg.connectors | default dict }}
{{- /* A pipeline that ends in `batch` hands the export exporter its batches directly (a refusal stops at batch). A pipeline that
       does not (the ones that write ClickHouse through the exporter's own batching) gets the copy through a forward connector
       into a pipeline of its own: memory_limiter-free, batch, export exporter. The refusal of a full export queue then ends at
       that batch processor and never travels back to the receiver, exactly as before. */}}
{{- range $pair := list (list "otlp_grpc/export" (list "logs" "logs/gateway" "logs/otlp-sources" "metrics" "metrics/otlp" "metrics/slo" "metrics/agentgateway" "metrics/clickhouse" "metrics/gateway-audit-excluded" "metrics/gateway-refused-hop")) (list "otlp_grpc/export-audit" (ternary (list "logs/audit" "logs/gateway-audit") (list) (not (not $ec.auditEndpoint)))) }}
{{- $exp := index $pair 0 }}
{{- range $name := index $pair 1 }}
  {{- if hasKey $pipelines $name }}
  {{- $p := index $pipelines $name }}
  {{- if and $p.processors (eq (last $p.processors) "batch") }}
  {{- $_ := set $p "exporters" (append $p.exporters $exp) }}
  {{- else }}
  {{- $slug := replace "/" "-" $name }}
  {{- $conn := printf "forward/export-%s" $slug }}
  {{- $_ := set $connectors $conn dict }}
  {{- $_ := set $p "exporters" (append $p.exporters $conn) }}
  {{- $_ := set $pipelines (printf "%s/export-%s" (index (splitList "/" $name) 0) $slug) (dict "receivers" (list $conn) "processors" (list "batch") "exporters" (list $exp)) }}
  {{- end }}
  {{- end }}
{{- end }}
{{- end }}
{{- $_ := set $cfg "connectors" $connectors }}
{{- toYaml $cfg }}
{{- end }}

{{/*
FORWARDING TO THE HOST GATEWAY (0.1.46), only while config.krateoGateway.endpoint is set (default empty:
nothing here is rendered, and the ConfigMap is byte for byte what 0.1.43 rendered). Takes the finished
config and adds, for METRICS ONLY:
  - exporter otlp/gateway: OTLP/gRPC to the host's otel-collector-gateway (a replicated Service,
    krateo-otel-gateway.krateo-system.svc:4317), plaintext (in-cluster), with a bounded queue and retry;
  - processor resource/sandbox-run-id, only when krateoGateway.runId is set: UPSERTS the resource attribute
    krateo.sandbox.run_id, so what the adapter sent never decides it (the sandbox provisioner sets the value);
  - pipeline metrics/gateway: the otlp receiver -> memory_limiter, the run id processor, batch ->
    otlp/gateway. A pipeline of its own, so the child's own `metrics` pipeline (its ClickHouse rows,
    k8sattributes) is unchanged and the run id lands only on what leaves the cluster. Logs and traces
    are never forwarded.
FORWARD-ONLY (krateoGateway.forwardOnly: true, needs the endpoint): the per-run sandbox collector. It writes to NO
ClickHouse: the config keeps the otlp/gateway exporter only and one pipeline, metrics (otlp -> memory_limiter,
run id, batch -> otlp/gateway); no logs, traces or audit pipeline, no clickhouse* exporter (so none that needs the
host's credentials), and the presets that feed logs or read the node fail the render.
The gateway, not this collector, is the trust boundary: it deletes a sender-set krateo.tenant and
checks the run id against the namespace it came from (docs/gateway.md).
*/}}
{{- define "otel-collector-daemonset.withGateway" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "krateoGateway: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $gw := .gw }}
{{- $insecure := true }}
{{- if hasKey $gw "insecure" }}{{ $insecure = $gw.insecure }}{{ end }}
{{- $exporters := $cfg.exporters | default dict }}
{{- $_ := set $exporters "otlp/gateway" (dict
      "endpoint" $gw.endpoint
      "tls" (dict "insecure" $insecure)
      "timeout" "10s"
      "retry_on_failure" (dict "enabled" true "initial_interval" "5s" "max_interval" "30s" "max_elapsed_time" "300s")
      "sending_queue" (dict "enabled" true "queue_size" 1000)) }}
{{- if $gw.forwardOnly }}
{{- /* FORWARD-ONLY: nothing else is exported. Every exporter but otlp/gateway goes (all clickhouse*). */}}
{{- $exporters = dict "otlp/gateway" (index $exporters "otlp/gateway") }}
{{- end }}
{{- $_ := set $cfg "exporters" $exporters }}
{{- $processors := $cfg.processors | default dict }}
{{- $list := list "memory_limiter" }}
{{- if $gw.runId }}
{{- $_ := set $processors "resource/sandbox-run-id" (dict "attributes" (list (dict "key" "krateo.sandbox.run_id" "value" (toString $gw.runId) "action" "upsert"))) }}
{{- $list = append $list "resource/sandbox-run-id" }}
{{- end }}
{{- $list = append $list "batch" }}
{{- $_ := set $cfg "processors" $processors }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- if $gw.forwardOnly }}
{{- /* One pipeline, named metrics: otlp in, otlp/gateway out. No logs, traces or audit pipeline, and none
       of the default pipelines (they all name a clickhouse exporter). */}}
{{- $_ := set $cfg "receivers" (dict "otlp" (index ($cfg.receivers | default dict) "otlp")) }}
{{- $_ := set $cfg.service "pipelines" (dict "metrics" (dict "receivers" (list "otlp") "processors" $list "exporters" (list "otlp/gateway"))) }}
{{- else }}
{{- $_ := set $pipelines "metrics/gateway" (dict "receivers" (list "otlp") "processors" $list "exporters" (list "otlp/gateway")) }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}

{{/*
CHILD MODE: opentelemetry-collector.mode: deployment. For a cluster that cannot run the daemonset: a
vcluster child enforces the baseline Pod Security Standard, which refuses hostPath volumes and
hostPorts, and the node's /var/log/pods and kubelet would show it other tenants' data anyway. One
Deployment takes OTLP and writes it to the child's own ClickHouse; nothing reads a node. Selected by
the mode alone, so no new value exists for a schema default to stamp into an existing instance. The
daemonset render does not pass through here.

It is built from upstream's own deploymentConfig, then pruned HERE rather than in values.yaml:
removing a key needs a null, and Helm 4.2 and later drop a parent chart's own nulls (see the top of
this file). Lists replace wholesale, so a pipeline's receivers could not be trimmed from values
either.

1. The host presets must be off, or this fails the render: upstream adds their hostPath volumes in
   whatever the mode, and filelog, hostmetrics and kubeletstats read the node.
2. Receivers filelog, hostmetrics and kubeletstats are removed, and so is every pipeline left with
   no receiver (`logs`, which only filelog fed). `metrics` keeps otlp.
3. ${env:K8S_NODE_NAME} is set only by the daemonset's presets, so a Deployment has none: a
   kubernetes_sd_configs selector `field: spec.nodeName=${env:K8S_NODE_NAME}` is removed from every
   prometheus receiver (it scoped each agent to the pods on its own node; one collector serves the
   whole child), and the render fails if a reference to it, or to ${env:K8S_NODE_IP} (the kubeletstats endpoint, whose receiver is removed
   above), is still left. upstream's k8sattributes
   preset adds its own node filter only in daemonset mode, so none is pruned here.
4. A pipeline `logs/otlp-pods` is added. In the daemonset, filelog already collects every pod's
   stdout, which is why logs/gateway keeps only the gateway's access log and a producer's other
   OTLP logs land nowhere (0.1.30). A child has no filelog, so the same rule would drop them, and a
   process that logs over OTLP (core-provider with otel.logs on) would reach no table. This
   pipeline keeps what logs/audit and logs/gateway do not take: filter/otlp-pods drops the audit
   records (event.name audit) and the gateway's access log, so nothing is written twice.
   `transform` stays, for the JWT redaction every log pipeline here carries.
What stays: the otlp receiver and every pipeline it feeds, including logs/audit and its
clickhouse/audit exporter, which is what creates krateo_audit in the child.
*/}}
{{- define "otel-collector-daemonset.childConfig" -}}
{{- $presets := .Values.presets | default dict }}
{{- $on := list }}
{{- range $p := list "logsCollection" "hostMetrics" "kubeletMetrics" }}
  {{- if (index $presets $p | default dict).enabled }}{{ $on = append $on $p }}{{ end }}
{{- end }}
{{- if $on }}
{{- fail (printf "opentelemetry-collector.mode is deployment (a child cluster), and presets %s are enabled. They read the node: hostPath volumes, hostmetrics, kubeletstats, which a child's baseline Pod Security Standard refuses. Set opentelemetry-collector.presets.<name>.enabled to false for logsCollection, hostMetrics and kubeletMetrics (and opentelemetry-collector.clusterRole.rules to [] to drop nodes/proxy)." (join ", " $on)) }}
{{- end }}
{{- $cfg := include "opentelemetry-collector.deploymentConfig" . | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "child mode: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- $hostReceivers := list "filelog" "hostmetrics" "kubeletstats" }}
{{- $receivers := $cfg.receivers | default dict }}
{{- range $r := $hostReceivers }}{{ $_ := unset $receivers $r }}{{ end }}
{{- $pipelines := $cfg.service.pipelines | default dict }}
{{- range $name, $pipeline := $pipelines }}
  {{- $left := list }}
  {{- range $r := ($pipeline.receivers | default list) }}
    {{- if not (has (first (splitList "/" $r)) $hostReceivers) }}{{ $left = append $left $r }}{{ end }}
  {{- end }}
  {{- if $left }}{{ $_ := set $pipeline "receivers" $left }}{{ else }}{{ $_ := unset $pipelines $name }}{{ end }}
{{- end }}
{{- range $id, $receiver := $receivers }}
  {{- if and (hasPrefix "prometheus" $id) (kindIs "map" $receiver) }}
  {{- range $job := (($receiver.config | default dict).scrape_configs | default list) }}
    {{- range $sd := ($job.kubernetes_sd_configs | default list) }}
      {{- range $sel := ($sd.selectors | default list) }}
        {{- if contains "${env:K8S_NODE_NAME}" ($sel.field | default "") }}{{ $_ := unset $sel "field" }}{{ end }}
      {{- end }}
    {{- end }}
  {{- end }}
  {{- end }}
{{- end }}
{{- $processors := $cfg.processors | default dict }}
{{- $_ := set $processors "filter/otlp-pods" (dict "error_mode" "ignore" "logs" (dict "log_record" (list
      "attributes[\"event.name\"] == \"audit\""
      "(instrumentation_scope.name == \"request\" or instrumentation_scope.name == \"agentgateway.access\") and attributes[\"gateway\"] != nil"))) }}
{{- $_ := set $cfg "processors" $processors }}
{{- $_ := set $pipelines "logs/otlp-pods" (dict "receivers" (list "otlp") "processors" (list "memory_limiter" "filter/otlp-pods" "k8sattributes" "transform" "transform/event-name") "exporters" (list "clickhouse")) }}
{{- $out := toYaml $cfg }}
{{- if regexMatch "\\$\\{env:K8S_NODE_(NAME|IP)\\}" $out }}
{{- fail "child mode: the collector config still references ${env:K8S_NODE_NAME} or ${env:K8S_NODE_IP}, which only the daemonset sets. Remove the reference (a node-scoped selector or endpoint) from the values." }}
{{- end }}
{{- $out }}
{{- end }}

{{/*
The ConfigMap's name: the one upstream gives its own ConfigMap for the mode (configmap-agent.yaml,
configmap.yaml, configmap-statefulset.yaml), so the object keeps its name.
*/}}
{{- define "otel-collector-daemonset.configMapName" -}}
{{- include "opentelemetry-collector.fullname" . }}{{ get (dict "daemonset" "-agent" "statefulset" "-statefulset") .Values.mode }}
{{- end }}

{{/*
The ConfigMap, written as upstream's configmap-agent.yaml writes it.
*/}}
{{- define "otel-collector-daemonset.configMap" -}}
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ include "otel-collector-daemonset.configMapName" . }}
  namespace: {{ template "opentelemetry-collector.namespace" . }}
  labels:
    {{- include "opentelemetry-collector.labels" . | nindent 4 }}
data:
  relay: |
    {{- include "otel-collector-daemonset.sizeGuarded" (dict "what" "the node agent's ConfigMap" "text" (include "otel-collector-daemonset.collectorConfig" .)) | nindent 4 }}
{{ end -}}

{{/*
THE SIZE LIMIT. A ConfigMap holds at most 1,048,576 bytes; the collector's config grows with config.addressMinimisation (the unrolled
address statements: audit.exactAddress.resources adds one statement per entry, traces.keys and textKeys add statements per key). The
chart refuses to render above 950,000 bytes of config text, so the failure is a sentence at render time and not an object the
API server refuses at install. Arguments: what (the name of the object), text (the config text). Returns the text.
*/}}
{{- define "otel-collector-daemonset.sizeGuarded" -}}
{{- if gt (len .text) 950000 -}}
{{- fail (printf "%s would hold %d bytes of collector config; a ConfigMap holds at most 1048576 and this chart refuses above 950000. What makes it grow: the entries of config.addressMinimisation.audit.exactAddress.resources (one statement each), config.addressMinimisation.traces.keys, config.addressMinimisation.textKeys and config.addressMinimisation.internalRanges. Remove entries or switch a part off (config.addressMinimisation.traces.enabled, .audit.enabled)." .what (len .text)) -}}
{{- end -}}
{{- .text -}}
{{- end }}
