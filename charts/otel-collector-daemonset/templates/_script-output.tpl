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

{{/*
THE PHRASES A ROW WITHOUT ITS TEXT STILL NAMES (0.1.73): what the alerts sre-app-panic, sre-app-out-of-memory, sre-upstream-timeouts, sre-rbac-denied-burst and
sre-certificate-expiry-warning of krateo-observability look for in the text of a row, so that they count such a row as they would count the line.
  phrase  what the row says, in quotes; the alert's own condition must hold for the row with it (the quote before it is what their patterns want in front);
  all     patterns that must all be found in the line. (?i) where the alert ignores upper and lower case; the alert's own pattern where it has one.
A change of those alerts that is not made here turns tests/json-only-alerts-docker.py red, which reads the phrases from the rendered alerts.
*/}}
{{- define "otel-collector-daemonset.jsonOnly.phrases" -}}
- {phrase: 'panic: ', all: ['panic: ']}
- {phrase: 'Traceback (most recent call last)', all: ['Traceback [(]most recent call last[)]']}
- {phrase: 'Unhandled exception', all: ['Unhandled exception']}
- {phrase: 'out of memory', all: ['(?i)out of memory']}
- {phrase: 'OutOfMemoryError', all: ['OutOfMemoryError']}
- {phrase: 'cannot allocate memory', all: ['(?i)cannot allocate memory']}
- {phrase: 'context deadline exceeded', all: ['context deadline exceeded']}
- {phrase: 'i/o timeout', all: ['(?i)i/o timeout']}
- {phrase: 'connection refused', all: ['(?i)connection refused']}
- {phrase: 'deadline exceeded', all: ['(?:[\\x22]|[:;] )deadline exceeded']}
- {phrase: 'network timeout', all: ['(?:[\\x22]|[:;] )network timeout']}
- {phrase: 'DNS lookup failed', all: ['(?:[\\x22]|[:;] )DNS lookup failed']}
- {phrase: 'is forbidden: user', all: ['(?i)is forbidden: user']}
- {phrase: ' failed: 403 Forbidden', all: [' failed: 403 Forbidden']}
- {phrase: 'permission denied', all: ['(?i)permission denied']}
- {phrase: 'AccessDenied', all: ['AccessDenied']}
- {phrase: 'was refused (403)', all: ['was refused(?:[:] Forbidden)? [(]403[)]']}
- {phrase: 'x509: certificate', all: ['(?i)x509: certificate']}
- {phrase: 'certificate expir', all: ['(?i)certificate', '(?i)expir']}
- {phrase: 'TLS certificate signed', all: ['(?:[:;] |[\\x22])TLS certificate signed']}
- {phrase: 'TLS certificate does not', all: ['(?:[:;] |[\\x22])TLS certificate does not']}
- {phrase: 'TLS certificate is not', all: ['(?:[:;] |[\\x22])TLS certificate is not']}
- {phrase: 'TLS certificate verification', all: ['(?:[:;] |[\\x22])TLS certificate verification']}
- {phrase: 'the peer does not speak TLS', all: ['(?:[:;] |[\\x22])the peer does not speak TLS']}
{{- end }}

{{/*
CONTAINERS THAT WRITE ONLY JSON LINES (config.jsonOnlyContainers, 0.1.73). Two groups, for lines read from a log file in a container of the list:
  1. a row that does not begin with {"level":" is not stored: "text not stored, not a JSON line", krateo.not_stored = "not a JSON line". Such a row is the later
     part of a line the file reader had to split, a crash report, or a plain line. A row that a rule above marked already is left as it is. When the row contains
     phrases of the list otel-collector-daemonset.jsonOnly.phrases, the text names them: `text not stored, not a JSON line; it contains "panic: "`, several
     with a comma between them, in the order of the list. The words come from the list, never from the row;
  2. everything after the first line break of a row is not stored: the runtime's own lines have none, a later part that begins with two spaces or with }
     is joined to the part before it.
Call with (dict "names" <config.jsonOnlyContainers>). Gives a list of log_statements groups, empty for an empty list. tests/console-entries-docker.py.
*/}}
{{- define "otel-collector-daemonset.jsonOnly.groups" -}}
{{- $found := list }}
{{- range $p := include "otel-collector-daemonset.jsonOnly.phrases" . | fromYamlArray }}
{{- $when := list }}
{{- range $x := $p.all }}{{ $when = append $when (printf `IsMatch(cache["line"], "%s")` $x) }}{{ end }}
{{- $found = append $found (printf `set(cache["found"], Concat([cache["found"], ", \"%s\""], "")) where %s` $p.phrase (join " and " $when)) }}
{{- end }}
{{- $where := "opentelemetry-collector.config.jsonOnlyContainers" }}
{{- if not (kindIs "slice" .names) }}
{{- fail (printf "%s must be a list of container names; [] switches the rule off." $where) }}
{{- end }}
{{- range $n := .names }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" ($n | toString)) }}
{{- fail (printf "%s: %q is not a container name." $where ($n | toString)) }}
{{- end }}
{{- if eq $n "agentgateway" }}
{{- fail (printf "%s: the container agentgateway writes text lines and has rules of its own." $where) }}
{{- end }}
{{- end }}
{{- if .names }}
{{- $in := printf "attributes[\"log.file.path\"] != nil and IsMatch(resource.attributes[\"k8s.container.name\"], \"^(?:%s)$\")" (join "|" .names) }}
{{- toYaml (list
      (dict "context" "log" "conditions" (list (printf "%s and attributes[\"krateo.not_stored\"] == nil and not IsMatch(body.string, \"^\\\\{\\\\x22level\\\\x22:\\\\x22\")" $in))
            "statements" (concat (list `set(cache["line"], body.string) where body.string != nil` `set(cache["found"], "")` `set(body, "text not stored, not a JSON line")`) $found (list
              `replace_pattern(cache["found"], "^, ", "")` `set(body, Concat(["text not stored, not a JSON line; it contains ", cache["found"]], "")) where cache["found"] != ""`
              "set(severity_number, 0)" "set(severity_text, \"\")" "set(trace_id, TraceID(0x00000000000000000000000000000000))" "set(span_id, SpanID(0x0000000000000000))" "keep_keys(attributes, [\"log.iostream\", \"log.file.path\"])" "set(attributes[\"krateo.not_stored\"], \"not a JSON line\")")))
      (dict "context" "log" "conditions" (list (printf "%s and IsMatch(body.string, \"\\\\n\")" $in))
            "statements" (list "replace_pattern(body.string, \"(\\\\n)(?s:.*)$\", \"$$1(text not stored)\")"))) }}
{{- else }}
{{- "[]" }}
{{- end }}
{{- end }}

{{/*
THE ERROR TEXTS OF CLICKHOUSE ARE NOT STORED (config.scriptOutput.clickhouseErrorContainers, off by default). Of an error of ClickHouse
the code is stored, and not its text. The rule goes by the form of the line. For lines read from a log file in a container of the list:
  1. a row that does not begin as a line of ClickHouse's own log does (2027.01.31 18:00:00.123456 [ 7 ] {query id} <Error>): "text not stored, not a line of
     ClickHouse's log", krateo.not_stored = "not a line of ClickHouse's log". Such a row is a line of a stack trace, the later part of a long line, or a line of a start script;
  2. a row of level Error, Critical or Fatal keeps time, thread, query id, level, the part of the server, and the code and class of an exception that stands right behind it. All
     the rest reads "(text not stored)", whatever it is: an error's text, its statement, the settings in a crash report;
  3. a row of another level keeps its text up to an exception's text, a statement in brackets, or the first line break.
Call with (dict "names" <config.scriptOutput.clickhouseErrorContainers>). Gives a list of log_statements groups, empty for an empty list. tests/clickhouse-error-lines-docker.py.
*/}}
{{- define "otel-collector-daemonset.clickhouseErrors.groups" -}}
{{- $where := "opentelemetry-collector.config.scriptOutput.clickhouseErrorContainers" }}
{{- if not (kindIs "slice" .names) }}
{{- fail (printf "%s must be a list of container names; [] switches the rule off." $where) }}
{{- end }}
{{- range $n := .names }}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" ($n | toString)) }}
{{- fail (printf "%s: %q is not a container name." $where ($n | toString)) }}
{{- end }}
{{- end }}
{{- if .names }}
{{- $in := printf "attributes[\"log.file.path\"] != nil and IsMatch(resource.attributes[\"k8s.container.name\"], \"^(?:%s)$\") and attributes[\"krateo.not_stored\"] == nil" (join "|" .names) }}
{{- $line := `IsMatch(body.string, "^\\d{4}\\.\\d\\d\\.\\d\\d \\d\\d:\\d\\d:\\d\\d\\.\\d{6} \\[ \\d+ \\] \\{[^\\n]*\\} <[A-Z][a-z]+> ")` }}
{{- toYaml (list
      (dict "context" "log" "conditions" (list (printf "%s and not %s" $in $line))
            "statements" (list `set(body, "text not stored, not a line of ClickHouse's log")` "set(severity_number, 0)" "set(severity_text, \"\")" "set(trace_id, TraceID(0x00000000000000000000000000000000))" "set(span_id, SpanID(0x0000000000000000))" "keep_keys(attributes, [\"log.iostream\", \"log.file.path\"])" `set(attributes["krateo.not_stored"], "not a line of ClickHouse's log")`))
      (dict "context" "log" "conditions" (list (printf "%s and %s" $in $line))
            "statements" (list
              `replace_pattern(body.string, "((?:Code: \\d+\\. )?[A-Za-z_]+::[A-Za-z]*[Ee]xception)(?s:.*)$", "$$1: (text not stored)")`
              `replace_pattern(body.string, "(<(?:Error|Critical|Fatal)> [^\\n]*?: (?:(?:Code: \\d+\\. )?[A-Za-z_]+::[A-Za-z]*[Ee]xception: )?)(?s:.*)$", "$$1(text not stored)")`
              `replace_pattern(body.string, "( \\((?:in )?query: )(?s:.*)$", "$$1(text not stored)")`
              `replace_pattern(body.string, "(\\n)(?s:.*)$", "$$1(text not stored)")`))) }}
{{- else }}
{{- "[]" }}
{{- end }}
{{- end }}
