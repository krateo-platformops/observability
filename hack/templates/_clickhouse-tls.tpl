{{/*
CLICKHOUSE OVER TLS, ONE SWITCH FOR EVERY CLICKHOUSE EXPORTER OF THE CONFIG (config.clickhouseTls, this chart's own key). ONE definition for every collector chart: hack/templates/_clickhouse-tls.tpl, copied byte for byte by hack/sync-self-telemetry.py (CI runs it with --check).

Off (the default): the config is exactly what it was, byte for byte.

On: every exporter whose name is `clickhouse` or starts with `clickhouse/` (today clickhouse, clickhouse/metrics, clickhouse/audit) is moved TOGETHER,
whatever its number: its endpoint must name the plain native port (:9000), which becomes :<port> (default 9440) with `secure=true` added to the
query, and `tls.ca_file` is set to <mountPath>/<key>. The CA comes from the ConfigMap config.clickhouseTls.caConfigMap.name. A pod this chart renders itself (the daemonset chart's audit collector and tenant shipper) gets the volume from here; a pod that comes from the upstream subchart carries it through the chart's own default opentelemetry-collector.extraVolumes and extraVolumeMounts (ConfigMap krateo-internal-ca, optional),
so only the switch is set. A list you set REPLACES the chart's list (Helm does not merge lists), and the pod guard (krateo-collector.clickhouseTlsPodGuard) says so with the lines to use; the
extraEnvs guard (krateo-collector.extraEnvsGuard) refuses, switch on or off, a list that lacks the database login the exporters read.
An endpoint written as ${env:NAME}: when the extraEnvs entry NAME has the chart's plain form tcp://$(USER):$(PASSWORD)@host:9000, the exporter gets the address tcp://host:<port>?secure=true and the login in its username and password fields; an entry that already ends in :<port>?secure=true is kept; any other form is refused.

A collector image whose exporter has no tls key (the Krateo build ghcr.io/krateo-platformops/otel-collector, exporter v0.118.0, refuses the key at start: "has invalid keys: tls")
takes the whole setting from the address: the caller passes addr true, the endpoint gets :<port>?secure=true and NO tls block is written, and the CA reaches the exporter through the
environment of the pod instead: SSL_CERT_FILE=<mountPath>/<key> (Go reads it for every certificate check of the process; the image's own authorities stay trusted as well, and
clickhouse-go checks the server's name against the address it dials). The pod guard then asks for that environment entry too, and config.clickhouseTls.serverName is refused
(that exporter has no key for it: the name is the address's host).

Why all together: a collector with one exporter on the encrypted port and another on the plain one breaks the day the plain port closes. Why a
file and not tls.ca_pem: the exporter loads its TLS settings only when one of cert_file, key_file, ca_file, server_name_override, insecure or
insecure_skip_verify is set, so a ca_pem on its own is accepted and then ignored and nothing arrives (a guard refuses that, switch or no switch).
*/}}
{{/* The exporters of a config dict that are ClickHouse exporters, as a list of names. */}}
{{- define "krateo-collector.clickhouseExporterNames" -}}
{{- $names := list }}
{{- range $n, $_ := (. | default dict) }}
{{- if or (eq $n "clickhouse") (hasPrefix "clickhouse/" $n) }}{{ $names = append $names $n }}{{ end }}
{{- end }}
{{- $names | sortAlpha | toJson }}
{{- end }}

{{/*
Guard, run on the exporters block of every config this chart builds. A ca_pem with none of the six fields is refused whether the switch is on or not.
Arguments: exporters (dict), where (text for the message).
*/}}
{{- define "krateo-collector.clickhouseTlsGuard" -}}
{{- $where := .where }}
{{- range $n := (include "krateo-collector.clickhouseExporterNames" .exporters | fromJsonArray) }}
{{- $e := index $.exporters $n }}
{{- $t := $e.tls | default dict }}
{{- if and $t.ca_pem (not (or $t.cert_file $t.key_file $t.ca_file $t.server_name_override (hasKey $t "insecure") (hasKey $t "insecure_skip_verify"))) }}
{{- fail (printf "%s: exporter %s sets tls.ca_pem and none of cert_file, key_file, ca_file, server_name_override, insecure, insecure_skip_verify. This exporter loads its TLS settings only when one of those is set, so the CA would be ignored and no record would arrive. Use config.clickhouseTls (a CA ConfigMap, mounted for you) or tls.ca_file with your own volume." $where $n) }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Guard, run with the switch ON OR OFF (the trap is the same): opentelemetry-collector.extraEnvs REPLACES the chart's list when you set it, and the chart keeps the database login
in that list. A list that lacks an entry the ClickHouse exporters read leaves a pod that is Ready and delivers nothing (the login falls back to the user "default": code 516).
Refused here: (a) every ${env:NAME} a ClickHouse exporter names must be an entry of the list; (b) a $(NAME) in the value of an entry, for a NAME of the chart's own default entries,
must be an entry before it (the way Kubernetes expands it). Arguments: exporters (dict), oc (the subchart's values), names (the chart's own default entry names), where.
The text names the chart's own list (krateo-collector.defaultEnvsHint, one per chart, kept equal to values.yaml by a test).
*/}}
{{- define "krateo-collector.extraEnvsGuard" -}}
{{- $where := .where }}
{{- $envs := (.oc.extraEnvs | default list) }}
{{- $have := list }}
{{- range $e := $envs }}{{ $have = append $have $e.name }}{{ end }}
{{- $missing := list }}
{{- range $n := (include "krateo-collector.clickhouseExporterNames" .exporters | fromJsonArray) }}
{{- range $m := regexFindAll "\\$\\{env:[A-Za-z0-9_]+\\}" (toYaml (index $.exporters $n)) -1 }}
{{- $var := trimSuffix "}" (trimPrefix "${env:" $m) }}
{{- if not (has $var $have) }}{{ $missing = append $missing $var }}{{ end }}
{{- end }}
{{- end }}
{{- $seen := list }}
{{- range $e := $envs }}
{{- range $m := regexFindAll "\\$\\([A-Za-z0-9_]+\\)" (toString ($e.value | default "")) -1 }}
{{- $var := trimSuffix ")" (trimPrefix "$(" $m) }}
{{- if and (has $var $.names) (not (has $var $seen)) }}{{ $missing = append $missing $var }}{{ end }}
{{- end }}
{{- $seen = append $seen $e.name }}
{{- end }}
{{- if $missing }}
{{- fail (printf "%s: opentelemetry-collector.extraEnvs has no entry %s that the ClickHouse exporter needs (the database login). A list you set REPLACES the chart's list: keep the entries that are there. Without them the pod is Ready and delivers nothing (login refused, code 516). The chart's own list is: [%s]" $where (join ", " ($missing | uniq | sortAlpha)) (include "krateo-collector.defaultEnvsHint" .)) }}
{{- end }}
{{- end }}

{{/*
Moves every ClickHouse exporter of a config. Arguments: config (text), ct (the config.clickhouseTls dict), oc (the subchart's values, for extraEnvs; optional), where (text for messages). Returns the config text.
*/}}
{{- define "krateo-collector.withClickhouseTls" -}}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail (printf "%s: the collector config is not valid YAML" .where) }}{{ end }}
{{- $exporters := $cfg.exporters | default dict }}
{{- include "krateo-collector.clickhouseTlsGuard" (dict "exporters" $exporters "where" .where) }}
{{- if .oc }}{{ include "krateo-collector.extraEnvsGuard" (dict "exporters" $exporters "oc" .oc "names" (.names | default list) "where" (printf "%s (extraEnvs)" .where)) }}{{ end }}
{{- $ct := .ct | default dict }}
{{- $addr := .addr | default false }}
{{- if not $ct.enabled }}
{{- .config }}
{{- else }}
{{- if not $ct.caConfigMap.name }}{{ fail (printf "%s: config.clickhouseTls.enabled is true and config.clickhouseTls.caConfigMap.name is empty: name the ConfigMap that holds the CA (key %s)" .where ($ct.caConfigMap.key | default "ca.crt")) }}{{ end }}
{{- $port := $ct.port | default 9440 | int }}
{{- $file := printf "%s/%s" ($ct.mountPath | default "/etc/clickhouse-ca") ($ct.caConfigMap.key | default "ca.crt") }}
{{- $names := include "krateo-collector.clickhouseExporterNames" $exporters | fromJsonArray }}
{{- if not $names }}{{ fail (printf "%s: config.clickhouseTls.enabled is true but the config has no ClickHouse exporter" .where) }}{{ end }}
{{- range $n := $names }}
{{- $e := index $exporters $n }}
{{- $ep := toString ($e.endpoint | default "") }}
{{- $envName := regexFind "^\\$\\{env:[A-Za-z0-9_]+\\}$" $ep }}
{{- if $envName }}
{{- /* The endpoint is read from the pod's environment: the chart's own plain form is rewritten here, a hand-made encrypted entry is kept, anything else is refused. */}}
{{- $var := trimSuffix "}" (trimPrefix "${env:" $envName) }}
{{- $val := "" }}
{{- range $v := (($.oc).extraEnvs | default list) }}{{ if eq $v.name $var }}{{ $val = toString ($v.value | default "") }}{{ end }}{{ end }}
{{- $parts := regexFindAll "^tcp://\\$\\(([A-Za-z0-9_]+)\\):\\$\\(([A-Za-z0-9_]+)\\)@([^:/?@]+):9000$" $val -1 }}
{{- if regexMatch (printf ":%d\\?secure=true$" $port) $val }}
{{- /* already the encrypted entry, set by hand: left as it is */}}
{{- else if $parts }}
{{- /* The plain entry of the chart, tcp://$(USER):$(PASSWORD)@host:9000: the chart writes the address itself, host and port, and the login goes in the exporter's own username and
       password fields (the way every other collector chart has it). No password is ever put into an address, so no character of it needs encoding. */}}
{{- $u := regexReplaceAll "^tcp://\\$\\(([A-Za-z0-9_]+)\\):.*$" $val "${1}" }}
{{- $pw := regexReplaceAll "^tcp://\\$\\([A-Za-z0-9_]+\\):\\$\\(([A-Za-z0-9_]+)\\)@.*$" $val "${1}" }}
{{- $h := regexReplaceAll "^.*@([^:/?@]+):9000$" $val "${1}" }}
{{- $_ := set $e "endpoint" (printf "tcp://%s:%d?secure=true" $h $port) }}
{{- $_ := set $e "username" (printf "${env:%s}" $u) }}
{{- $_ := set $e "password" (printf "${env:%s}" $pw) }}
{{- else }}
{{- fail (printf "%s: config.clickhouseTls.enabled is true and exporter %s reads its endpoint from the environment variable %s, whose value is neither the chart's plain form (tcp://$(USER):$(PASSWORD)@host:9000, which the chart rewrites itself) nor an encrypted one that ends in :%d?secure=true. All ClickHouse exporters move together: change the entry %s in opentelemetry-collector.extraEnvs to one of the two forms in the SAME update as the switch." $.where $n $var $port $var) }}
{{- end }}
{{- else }}
{{- if not (regexMatch ":9000(\\?.*)?$" $ep) }}
{{- fail (printf "%s: config.clickhouseTls.enabled is true but exporter %s has the endpoint %q, which does not end in the plain native port :9000. All ClickHouse exporters move together; give it the :9000 endpoint, or leave the switch off and set endpoint and tls yourself on every one of them." $.where $n $ep) }}
{{- end }}
{{- $ep = regexReplaceAll ":9000(\\?|$)" $ep (printf ":%d${1}" $port) }}
{{- if not (contains "secure=true" $ep) }}{{ $ep = printf "%s%ssecure=true" $ep (ternary "&" "?" (contains "?" $ep)) }}{{ end }}
{{- $_ := set $e "endpoint" $ep }}
{{- end }}
{{- if $addr }}
{{- if $ct.serverName }}{{ fail (printf "%s: config.clickhouseTls.serverName is set, but the exporter of this image has no key for it (it reads TLS from the address only): the name checked is the host of the endpoint. Leave serverName empty, or use an image whose exporter has tls.server_name_override" $.where) }}{{ end }}
{{- else }}
{{- $t := $e.tls | default dict }}
{{- $_ := set $t "ca_file" $file }}
{{- if $ct.serverName }}{{ $_ := set $t "server_name_override" $ct.serverName }}{{ end }}
{{- $_ := set $e "tls" $t }}
{{- end }}
{{- end }}
{{- $_ := set $cfg "exporters" $exporters }}
{{- toYaml $cfg }}
{{- end }}
{{- end }}

{{/* The volume and its mount for a pod this chart renders itself (the audit collector, the tenant shipper). */}}
{{- define "krateo-collector.clickhouseCaVolume" -}}
{{- if .enabled }}
- name: clickhouse-ca
  configMap:
    name: {{ .caConfigMap.name }}
    items: [{key: {{ .caConfigMap.key | default "ca.crt" }}, path: {{ .caConfigMap.key | default "ca.crt" }}}]
{{- end }}
{{- end }}
{{- define "krateo-collector.clickhouseCaMount" -}}
{{- if .enabled }}
- {name: clickhouse-ca, mountPath: {{ .mountPath | default "/etc/clickhouse-ca" }}, readOnly: true}
{{- end }}
{{- end }}

{{/*
The pod that comes from the upstream subchart must carry the CA volume itself. Arguments: ct (config.clickhouseTls), oc (the subchart's values), where, addr (optional, true for an image that takes TLS from the address: the pod must also set SSL_CERT_FILE). Renders nothing; fails with the lines to add.
*/}}
{{- define "krateo-collector.clickhouseTlsPodGuard" -}}
{{- $ct := .ct | default dict }}
{{- if $ct.enabled }}
{{- $mp := $ct.mountPath | default "/etc/clickhouse-ca" }}
{{- $cmName := $ct.caConfigMap.name | default "" }}
{{- $have := false }}
{{- $other := "" }}
{{- range $v := (.oc.extraVolumes | default list) }}{{ if eq $v.name "clickhouse-ca" }}{{ if eq (dig "configMap" "name" "" $v) $cmName }}{{ $have = true }}{{ else }}{{ $other = dig "configMap" "name" "(not a ConfigMap)" $v }}{{ end }}{{ end }}{{ end }}
{{- $haveM := false }}
{{- range $v := (.oc.extraVolumeMounts | default list) }}{{ if and (eq $v.name "clickhouse-ca") (eq $v.mountPath $mp) }}{{ $haveM = true }}{{ end }}{{ end }}
{{- $haveE := not (.addr | default false) }}
{{- $file := printf "%s/%s" $mp ($ct.caConfigMap.key | default "ca.crt") }}
{{- range $v := (.oc.extraEnvs | default list) }}{{ if and (eq $v.name "SSL_CERT_FILE") (eq (toString ($v.value | default "")) $file) }}{{ $haveE = true }}{{ end }}{{ end }}
{{- if not $haveE }}
{{- fail (printf "%s: config.clickhouseTls.enabled is true and the exporter of this image reads TLS from the address only, so the pod needs the CA in its environment: SSL_CERT_FILE=%s in opentelemetry-collector.extraEnvs (Go reads it for every certificate check; the image's own authorities stay trusted as well). The chart's own list has it. A list you set REPLACES the chart's list: keep the entries that are there. The list to use: [%s]" .where $file (include "krateo-collector.defaultEnvsHint" .)) }}
{{- end }}
{{- if not (and $have $haveM) }}
{{- fail (printf "%s: config.clickhouseTls.enabled is true, but the pod does not mount the CA%s. The chart's own lists mount ConfigMap krateo-internal-ca; for ConfigMap %q set both lists: opentelemetry-collector.extraVolumes: [{name: clickhouse-ca, configMap: {name: %s, optional: true}}] and extraVolumeMounts: [{name: clickhouse-ca, mountPath: %s, readOnly: true}]. A list you set REPLACES the chart's list: keep the entries that are there." .where (ternary (printf " (its volume clickhouse-ca is ConfigMap %q, not %q)" $other $cmName) "" (ne $other "")) $cmName $cmName $mp) }}
{{- end }}
{{- end }}
{{- end }}
