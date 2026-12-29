{{/*
EVERY PATH OF A TRANSFORM STATEMENT CARRIES ITS CONTEXT (0.1.73). In a group with a `context`, `attributes["a"]`
is short for `log.attributes["a"]` (or span., resource., ...). The collector accepts the short form, rewrites it at its start and writes both texts of every such
statement to its own log. A statement quotes what it looks for, so that line would hold words which an alert on container logs searches for. So the rendered config has the long
form: the same text that the collector would make of it, and nothing is left to rewrite. The values and templates keep the short form, a statement added in values gets the
context as well.

A path is a word in lower case outside the quotes that is not a function (a bracket follows), not an argument's name (one `=` follows), not a word of the language, not
a later part of a path (a dot stands in front), and that has no context yet. `conditions` stay as written: the collector reads them in the short form only, and does not log them.

  krateo-collector.prefixGroups       (dict "groups" <list of statement groups>): changes the groups in place, gives nothing back
  krateo-collector.withContextPrefix  (dict "config" <YAML text>): the config with every transform processor's groups changed

Only this chart: the image of otel-collector-deployment has a transform processor that knows the short form alone and refuses the long one.
tests/collector-startup-lines-docker.py starts the rendered configs of every collector chart and compares this text with the collector's own.
*/}}
{{- define "krateo-collector.prefixGroups" -}}
{{- $quoted := `"(?:\\.|[^\\"])*"` }}
{{- $word := `[.]?[A-Za-z0-9_]+(?:[.][A-Za-z0-9_]+)*(?:[(]|\s*==?)?` }}
{{- $path := `^[a-z][a-z0-9_]*(?:[.][A-Za-z0-9_]+)*(?:\s*==)?$` }}
{{- $not := `^(?:(?:where|and|or|not|nil|true|false)(?:\s*==)?$|(?:log|span|spanevent|metric|datapoint|scope|instrumentation_scope|resource|otelcol)[.])` }}
{{- $isPath := dict }}
{{- range $g := .groups }}
{{- if and (kindIs "map" $g) $g.context $g.statements }}
  {{- $new := list }}
  {{- range $s := $g.statements }}
    {{- $texts := regexFindAll $quoted $s -1 }}
    {{- $out := "" }}
    {{- range $i, $part := regexSplit $quoted $s -1 }}
      {{- $words := regexFindAll $word $part -1 }}
      {{- range $j, $gap := regexSplit $word $part -1 }}
        {{- $out = print $out $gap }}
        {{- if lt $j (len $words) }}
          {{- $w := index $words $j }}
          {{- if not (hasKey $isPath $w) }}{{ $_ := set $isPath $w (and (regexMatch $path $w) (not (regexMatch $not $w))) }}{{ end }}
          {{- if index $isPath $w }}{{ $out = print $out $g.context "." }}{{ end }}
          {{- $out = print $out $w }}
        {{- end }}
      {{- end }}
      {{- if lt $i (len $texts) }}{{ $out = print $out (index $texts $i) }}{{ end }}
    {{- end }}
    {{- $new = append $new $out }}
  {{- end }}
  {{- $_ := set $g "statements" $new }}
{{- end }}
{{- end }}
{{- end }}

{{- define "krateo-collector.withContextPrefix" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail "context prefix: opentelemetry-collector.config is not valid YAML" }}{{ end }}
{{- range $id, $p := ($cfg.processors | default dict) }}
  {{- if and (eq (first (splitList "/" $id)) "transform") (kindIs "map" $p) }}
  {{- range $key := list "log_statements" "metric_statements" "trace_statements" }}
    {{- include "krateo-collector.prefixGroups" (dict "groups" (index $p $key | default list)) }}
  {{- end }}
  {{- end }}
{{- end }}
{{- toYaml $cfg }}
{{- end }}
