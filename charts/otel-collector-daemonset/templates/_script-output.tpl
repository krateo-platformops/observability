{{/*
THE OUTPUT OF CHECK AND REPAIR SCRIPTS IS NOT STORED WITH THE POD LOGS (config.scriptOutput, 0.1.72). incident-provider runs such a script in
a bare pod, all of them in one namespace. The row stays (time, pod, namespace, container, stream), its text is "text not stored"; the severity and the
trace ids, which the file reader takes from a JSON line, are emptied and no other log attribute is kept.

What decides is the path of the log file, /var/log/pods/<namespace>_<pod>_<uid>/<container>/<n>.log: the kubelet writes it, no label or annotation
changes it, and it is there when the pod's labels are not.
  1. the namespace is one of scriptOutput.namespaces, whatever the pod and the container are called;
  2. a pod of a virtual cluster. vcluster names it <pod>-x-<namespace>-x-<vcluster> on this cluster and cuts a name over 63 characters to its first 52,
     "-" and ten hex digits. The names of script pods are always that long, so the namespace in them is cut too: the beginning of one of the
     namespaces is enough. The tenant shipper reads vcluster's own annotations instead, which carry the whole names;
  3. a pod with exactly the name of a script pod in ANY OTHER namespace: "text not stored, namespace not configured". So a namespace that differs from
     incident-provider's `checks.namespace` still stores no output, and the text says what to correct.
The rows of 1 to 3 carry the log attribute krateo.not_stored: "script" (1, 2) or "namespace not configured" (3). It is the collector's alone: a record that
arrives with it loses it first, also while the rule is switched off, so an alert can go by it and not by the text.
Call with (dict "so" <config.scriptOutput> "own" <release namespace> "shipper" <bool>). Gives a list of log_statements groups.
Rendered in front of the `transform` processor's own groups. tests/script-output-docker.py.
*/}}
{{- define "otel-collector-daemonset.scriptOutput.groups" -}}
{{- $so := .so | default dict }}
{{- $where := "opentelemetry-collector.config.scriptOutput" }}
{{- if not (kindIs "bool" $so.enabled) }}
{{- fail (printf "%s.enabled must be true or false: only an explicit false stores the output of check and repair scripts." $where) }}
{{- end }}
{{- $mark := "attributes[\"krateo.not_stored\"]" }}
{{- $claim := dict "context" "log" "conditions" (list (printf "%s != nil" $mark)) "statements" (list "delete_key(attributes, \"krateo.not_stored\")") }}
{{- if not $so.enabled }}
{{- toYaml (list $claim) }}
{{- else }}
{{- if not $so.namespaces }}
{{- fail (printf "%s.namespaces is empty: name the namespace incident-provider runs its scripts in (its value checks.namespace). To switch the rule off set %s.enabled to false." $where $where) }}
{{- end }}
{{- $cut := list }}
{{- range $ns := $so.namespaces }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" ($ns | toString)) }}
{{- fail (printf "%s.namespaces: %q is not a namespace name." $where ($ns | toString)) }}
{{- end }}
{{- if or (eq $ns "krateo-system") (hasPrefix "kube-" $ns) (eq $ns $.own) }}
{{- fail (printf "%s.namespaces: %q holds the platform's own programs, whose logs would no longer be stored. Name the namespace of the scripts only." $where $ns) }}
{{- end }}
{{- /* every beginning of the name, as nested optional groups: k(?:r(?:a)?)? */}}
{{- $chars := splitList "" $ns }}
{{- $p := "" }}
{{- range $c := reverse $chars }}{{- if $c }}{{ $p = ternary (printf "%s(?:%s)?" $c $p) $c (ne $p "") }}{{ end }}{{- end }}
{{- $cut = append $cut $p }}
{{- end }}
{{- $names := "(?:apply-[0-9a-f]{32}|check-[0-9a-f]{1,12}-(?:precondition|verify|apply)-[0-9]+)" }}
{{- $list := join "|" $so.namespaces }}
{{- $known := "" }}
{{- $named := "" }}
{{- if .shipper }}
{{- $known = printf "IsMatch(resource.attributes[\"vcluster.namespace\"], \"^(?:%s)$\")" $list }}
{{- $named = printf "IsMatch(resource.attributes[\"vcluster.pod.name\"], \"^%s$\")" $names }}
{{- else }}
{{- $known = printf "IsMatch(attributes[\"log.file.path\"], \"^/var/log/pods/(?:(?:%s)_|[^_/]+_%s-x-(?:(?:%s)-x-[^_/]+|(?:%s)-[0-9a-f]{10})_)\")" $list $names $list (join "|" $cut) }}
{{- $named = printf "IsMatch(attributes[\"log.file.path\"], \"^/var/log/pods/[^_/]+_%s(?:-x-[^_/]+)?_\")" $names }}
{{- end }}
{{- $clear := list "set(severity_number, 0)" "set(severity_text, \"\")" "set(trace_id, TraceID(0x00000000000000000000000000000000))" "set(span_id, SpanID(0x0000000000000000))" "keep_keys(attributes, [\"log.iostream\", \"log.file.path\"])" }}
{{- $file := "attributes[\"log.file.path\"] != nil" }}
{{- toYaml (list $claim
      (dict "context" "log" "conditions" (list (printf "%s and %s" $file $known)) "statements" (append (prepend $clear "set(body, \"text not stored\")") (printf "set(%s, \"script\")" $mark)))
      (dict "context" "log" "conditions" (list (printf "%s and %s and not %s" $file $named $known)) "statements" (append (prepend $clear "set(body, \"text not stored, namespace not configured\")") (printf "set(%s, \"namespace not configured\")" $mark)))) }}
{{- end }}
{{- end }}
