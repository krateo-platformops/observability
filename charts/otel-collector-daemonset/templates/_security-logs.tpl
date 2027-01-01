{{/*
SECURITY LOGS IN A TABLE OF THEIR OWN (0.1.76), config.securityLogs, off by default: without it nothing here is rendered. docs/security-log-table.md.
The table krateo_security.krateo_security_logs and the login security_writer come from krateo-observability (securityLogs). This is the part that fills it.

TWO WAYS IN, each with an exporter of its own, so that a fault here stays here:
  the gateway's access log   logs/gateway hands its rows on through forward/security-gateway; logs/security-gateway keeps the listed fields, and batch/security
                             takes a row without waiting for the exporter. So a refusal of clickhouse/security never travels back to logs/gateway, its sender or otel_logs.
  the log of a container     filelog/security reads the files of the listed containers a second time, with a position of its own. clickhouse/security-files has
                             no queue and repeats without an end: the reader waits, and the files on the node are the buffer. What the reader has in hand then
                             (some hundred lines) is in memory. With queue.onDisk the exporter has a queue in a file, and the reader waits only when that is full.
Both exporters are copies of `clickhouse` (endpoint, timeout), so config.clickhouseTls moves them with the others.

FAIL CLOSED. The text of a row is replaced first, and a field is taken over only by a statement that names it. A statement that fails leaves the class at A (kept
longest) and the text at "text dropped (N characters)". N is the length in bytes.
error_mode is silent and not ignore: the collector would write a failed statement to its own log, with a piece of the value it failed on.
CONDITIONS: a list under `conditions` is an OR, so every group here has one condition, written as one text.
*/}}

{{- define "otel-collector-daemonset.sec.database" -}}krateo_security{{- end }}
{{- define "otel-collector-daemonset.sec.table" -}}krateo_security_logs{{- end }}
{{- define "otel-collector-daemonset.sec.login" -}}security_writer{{- end }}
{{- define "otel-collector-daemonset.sec.env" -}}CH_SECURITY_PASSWORD{{- end }}

{{/*
THE ADDRESSES OF A RECORD, never exact: IPv4 as its /24, IPv6 as its /48, whatever config.addressMinimisation says, internal addresses too. Each key holds one address
or a list with commas, of any length. An entry that is already a network of that size or a larger one stays; an entry that is none of these becomes ::/0.
Every separator is doubled first, so that two neighbours do not share one; "@@" marks an entry that is done, and no input can hold it. Argument: a list of
attribute keys. Returns a JSON list of statements.
*/}}
{{- define "otel-collector-daemonset.sec.addresses" -}}
{{- $o := "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" }}
{{- $h := "[0-9a-f]{1,4}" }}
{{- $port := "(?::[0-9]+)?" }}
{{- $rules := list
      (list "\\\\s+" "")
      (list "@" "#")
      (list "%[^,\\\\x5d]*" "")
      (list "," ",,")
      (list (print ",((?:" $o "[.]){3}0/24|(?:" $o "[.]){2}0[.]0/16|" $o "[.]0[.]0[.]0/8),") ",@@$$1,")
      (list (print ",((?:" $h "(?::" $h "){0,2})?::/(?:16|32|48)),") ",@@$$1,")
      (list (print ",(?:::ffff:)?(" $o "[.]" $o "[.]" $o ")[.]" $o $port ",") ",@@$$1.0/24,")
      (list (print ",\\\\x5b::ffff:(" $o "[.]" $o "[.]" $o ")[.]" $o "\\\\x5d" $port ",") ",@@$$1.0/24,") }}
{{- range $c := include "otel-collector-daemonset.addr.v6cases" (dict "n" 3) | fromJsonArray }}
{{- $rules = append $rules (list (print ",(?:\\\\x5b" $c.re "\\\\x5d" $port "|" $c.re "),") (ternary ",@@$$1$$2::/48," ",@@::/48," $c.grp)) }}
{{- end }}
{{- $rules = concat $rules (list (list ",[^@,][^,]*," ",@@::/0,") (list "@@" "") (list ",+" ",") (list "^,|,$" "")) }}
{{- $s := list }}
{{- range $i, $k := . }}
{{- $c := printf "cache[\"address%d\"]" $i }}
{{- $s = append $s (printf "set(%s, ToLowerCase(Concat([\",\", String(attributes[\"%s\"]), \",\"], \"\"))) where attributes[\"%s\"] != nil" $c $k $k) }}
{{- $s = append $s (printf "delete_key(attributes, \"%s\")" $k) }}
{{- range $r := $rules }}
{{- $s = append $s (print "replace_pattern(" $c ", \"" (index $r 0) "\", \"" (index $r 1) "\") where " $c " != nil") }}
{{- end }}
{{- $s = append $s (printf "set(attributes[\"%s\"], %s) where %s != nil and %s != \"\"" $k $c $c $c) }}
{{- end }}
{{- toJson $s }}
{{- end }}

{{/* "text dropped (N characters)" for the text in the getter given. */}}
{{- define "otel-collector-daemonset.sec.dropped" -}}
Concat(["text dropped (", String(Len({{ . }})), " characters)"], "")
{{- end }}

{{/*
THE GATEWAY'S ROWS. Argument: name (the source), admins (the administrators' groups, lower case). Class B is a successful call of a signed-in person, made by the
person or by an agent acting for them, whose complete list of groups is readable and holds none of the administrators' groups. Every other row is A: a refusal, a
guard that stepped in, an error, an API key (no groups), no or an unreadable list, a service. A list with a \u escape counts as unreadable: the comparison is in
lower case, and the escape of a capital letter has none.
*/}}
{{- define "otel-collector-daemonset.sec.gatewayStatements" -}}
{{- $list := `^\\s*\\[\\s*(?:\\x22(?:[^\\x22\\x5c\\x00-\\x1f]|\\x5c[\\x22\\x5c/bfnrt])*\\x22(?:\\s*,\\s*\\x22(?:[^\\x22\\x5c\\x00-\\x1f]|\\x5c[\\x22\\x5c/bfnrt])*\\x22)*)?\\s*\\]\\s*$` }}
{{- $s := list
      `set(attributes["krateo.security.class"], "A")`
      (printf `set(attributes["krateo.security.source"], %s)` (toJson .name))
      `set(cache["status"], Int(attributes["http.status"])) where attributes["http.status"] != nil`
      `set(cache["status"], Int(attributes["http.response.status_code"])) where attributes["http.response.status_code"] != nil`
      `set(cache["refused"], true) where cache["status"] == 401 or cache["status"] == 403`
      `set(cache["refused"], true) where attributes["external_denied"] != nil`
      `set(cache["refused"], true) where attributes["guardrail"] != nil and attributes["guardrail"] != "" and attributes["guardrail"] != "null"`
      `set(cache["refused"], true) where attributes["reason"] != nil and IsMatch(String(attributes["reason"]), "^(JwtAuth|Oidc|BasicAuth|APIKeyAuth|ExtAuth|Authorization|RateLimit|Guardrail|Overload)$")`
      `set(cache["text"], attributes["groups"]) where IsString(attributes["groups"])`
      `set(cache["text"], String(attributes["groups"])) where IsList(attributes["groups"])`
      (printf `set(cache["groups"], ParseJSON(ToLowerCase(cache["text"]))) where cache["text"] != nil and IsMatch(cache["text"], "%s")` $list)
      `set(cache["person"], true) where attributes["user"] != nil and attributes["user"] != "" and attributes["principal"] == "human"`
      `set(cache["person"], true) where attributes["user"] != nil and attributes["user"] != "" and attributes["act"] != nil and attributes["act"] != "" and attributes["subject_principal"] == "human"`
      `set(cache["fault"], true) where (attributes["error"] != nil and attributes["error"] != "") or attributes["mcp.error.code"] != nil or attributes["escalation"] != nil`
      `set(cache["fault"], true) where attributes["reason"] != nil and attributes["reason"] != "" and attributes["reason"] != "Upstream"`
      `set(cache["fault"], true) where attributes["a2a.response.outcome"] != nil and attributes["a2a.response.outcome"] != "success"` }}
{{- $not := list }}
{{- range $g := .admins }}{{ $not = append $not (printf `not ContainsValue(cache["groups"], %s)` (toRawJson $g | replace "$" "$$")) }}{{ end }}
{{- $s = append $s (printf `set(attributes["krateo.security.class"], "B") where cache["person"] == true and cache["refused"] == nil and cache["fault"] == nil and cache["status"] != nil and cache["status"] >= 200 and cache["status"] < 400 and cache["groups"] != nil and %s` (join " and " $not)) }}
{{- $s = concat $s (list
      `delete_key(attributes, "groups") where cache["refused"] == nil`
      `delete_key(attributes, "mcp.resource.uri") where cache["refused"] == nil`
      `set(cache["error"], String(attributes["error"])) where attributes["error"] != nil and attributes["error"] != ""`
      `delete_key(attributes, "error")`
      (printf `set(attributes["error"], %s) where cache["error"] != nil` (include "otel-collector-daemonset.sec.dropped" `cache["error"]`))) }}
{{- /* The fingerprint is made by `transform`; anything else under this key does not stay. */}}
{{- $s = append $s `delete_key(attributes, "mcp.session.id") where attributes["mcp.session.id"] != nil and not IsMatch(String(attributes["mcp.session.id"]), "^sha256:[0-9a-f]{16}$")` }}
{{- range $k := list "http.path" "url.path" "path" "mcp.resource.uri" }}
{{- $s = append $s (printf `replace_pattern(attributes["%s"], "[?#](?s:.*)$", "") where attributes["%s"] != nil` $k $k) }}
{{- end }}
{{- $s = append $s `replace_pattern(attributes["user_agent"], "^((?s:.){200})(?s:.)+$", "$$1") where attributes["user_agent"] != nil` }}
{{- $s = concat $s (include "otel-collector-daemonset.sec.addresses" (list "src.addr" "client.address" "raw_peer_address" "source_xff") | fromJsonArray) }}
{{- $keep := list "krateo.security.source" "krateo.security.class"
      "user" "principal" "subject_principal" "act" "tenant" "tenant_uid" "owner" "team" "groups"
      "src.addr" "client.address" "raw_peer_address" "source_xff"
      "http.status" "http.response.status_code" "http.method" "http.request.method" "http.path" "url.path" "path" "http.host" "server.address" "backend_host"
      "route" "agent" "tool" "mcp.method.name" "mcp.session.id" "mcp.resource.uri"
      "external_denied" "guardrail" "escalation" "reason" "mcp.error.code" "error" "user_agent" }}
{{- $s = concat $s (list
      (printf `keep_keys(attributes, %s)` (toJson $keep))
      `set(body, "")`
      `set(event_name, "")`
      `set(severity_text, "") where not IsMatch(severity_text, "^(?i:trace|debug|info|warn|error|fatal)?$")`) }}
{{- toJson $s }}
{{- end }}

{{/* The severity of a row, from a word in the getter given. */}}
{{- define "otel-collector-daemonset.sec.severity" -}}
{{- $s := list (printf `set(severity_text, ToUpperCase(%s)) where IsString(%s) and IsMatch(%s, "^(?i:trace|debug|info|warn|error|fatal|panic)$")` . . .) }}
{{- range $p := list (list "TRACE" 1) (list "DEBUG" 5) (list "INFO" 9) (list "WARN" 13) (list "ERROR" 17) (list "FATAL" 21) (list "PANIC" 24) }}
{{- $s = append $s (printf `set(severity_number, %d) where severity_text == "%s"` (index $p 1 | int) (index $p 0)) }}
{{- end }}
{{- toJson $s }}
{{- end }}

{{/* The first statements for a line of a container: the line goes to cache["line"], the row keeps none of it. */}}
{{- define "otel-collector-daemonset.sec.lineStart" -}}
{{- list
      `set(cache["line"], "")`
      `set(cache["line"], body) where IsString(body)`
      `set(body, "text dropped")`
      (printf `set(body, %s)` (include "otel-collector-daemonset.sec.dropped" `cache["line"]`))
      `keep_keys(attributes, ["krateo.security.source", "krateo.security.class"])`
      `set(severity_text, "")`
      `set(severity_number, 0)` | toJson }}
{{- end }}

{{/*
FORMAT authn: one JSON object per line (level, message, time and named fields). The listed fields are taken over when they are a text, a number or a boolean. `name` comes from
the caller's request, so it stays only in the form of a Kubernetes name. session.id can come from the caller too and is written whole: its fingerprint is kept. error, err and reason can hold any text: their length is kept.
*/}}
{{- define "otel-collector-daemonset.sec.format.authn" -}}
{{- $s := include "otel-collector-daemonset.sec.lineStart" . | fromJsonArray }}
{{- $s = append $s `set(cache["json"], ParseJSON(cache["line"])) where IsMatch(cache["line"], "^\\s*\\{")` }}
{{- $s = concat $s (include "otel-collector-daemonset.sec.severity" `cache["json"]["level"]` | fromJsonArray) }}
{{- $s = append $s `set(body, cache["json"]["message"]) where cache["json"] != nil and IsString(cache["json"]["message"])` }}
{{- range $k := list "strategy" "refusal" "outcome" "code" "cause" "policyCode" "audience" "version" "kid" "keyThumbprint" "uptimeSeconds" }}
{{- $v := printf `cache["json"]["%s"]` $k }}
{{- $s = append $s (printf `set(attributes["%s"], %s) where cache["json"] != nil and %s != nil and not IsMap(%s) and not IsList(%s)` $k $v $v $v $v) }}
{{- end }}
{{- $s = append $s `set(attributes["name"], cache["json"]["name"]) where cache["json"] != nil and IsString(cache["json"]["name"]) and IsMatch(cache["json"]["name"], "^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$")` }}
{{- $s = append $s `set(attributes["session.id"], Concat(["sha256:", Substring(SHA256(String(cache["json"]["session.id"])), 0, 16)], "")) where cache["json"] != nil and cache["json"]["session.id"] != nil and cache["json"]["session.id"] != ""` }}
{{- range $k := list "error" "err" "reason" }}
{{- $s = append $s (printf `set(attributes["%s"], %s) where cache["json"] != nil and cache["json"]["%s"] != nil` $k (include "otel-collector-daemonset.sec.dropped" (printf `String(cache["json"]["%s"])` $k)) $k) }}
{{- end }}
{{- toJson $s }}
{{- end }}

{{/*
FORMAT keycloak: Keycloak's console line, `<time> <LEVEL> [<logger>] (<thread>) <text>`.
  logger org.keycloak.events   name="value", name="value", ...: a quote in a value is written \" and a backslash \\. The whole line has to read that way from its first
                               character to its end, or nothing of it is kept but time, level and logger. A field is found by reading every value before it, so a name
                               that a person typed cannot pass for a field. What follows the last quoted value (a request's address and cookies, at the level TRACE) is left out.
  another logger, WARN and up  the first line of the text up to the first quote of any kind, "=", ": " or opening bracket: what follows can be a value, and where a
                               value ends cannot be told (an apostrophe is a quote too). Before it: no addresses, mail addresses and query strings.
  everything else              time, level and logger.
*/}}
{{- define "otel-collector-daemonset.sec.format.keycloak" -}}
{{- $v := `\\x22(?:[^\\x22\\x5c]|\\x5c(?s:.))*\\x22` }}
{{- $k := `[A-Za-z0-9_.-]+=` }}
{{- $s := include "otel-collector-daemonset.sec.lineStart" . | fromJsonArray }}
{{- $s = concat $s (list
      `replace_pattern(cache["line"], "\\x{0085}", " ")`
      `set(cache["head"], ExtractPatterns(cache["line"], "^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9:.,]+\\S*\\s+(?P<level>[A-Z]+)\\s+\\[(?P<logger>[A-Za-z0-9_.$$-]{1,200})\\] \\([^)]*\\) (?P<text>(?s:.*))$"))`
      `set(attributes["logger"], cache["head"]["logger"]) where cache["head"] != nil and cache["head"]["logger"] != nil`) }}
{{- $s = concat $s (include "otel-collector-daemonset.sec.severity" `cache["head"]["level"]` | fromJsonArray) }}
{{- $s = append $s (printf `set(cache["event"], cache["head"]["text"]) where attributes["logger"] == "org.keycloak.events" and IsMatch(cache["head"]["text"], "^type=%s(?:, %s%s)*(?:, %s[^\\x22](?s:.*))?\\s*$")` $v $k $v $k) }}
{{- range $f := list "type" "error" "realmName" "clientId" "userId" "identity_provider" "auth_method" "grant_type" "username" "ipAddress" "redirect_uri" }}
{{- $s = append $s (printf `set(cache["found"], ExtractPatterns(cache["event"], "^(?:%s%s, )*?%s=\\x22(?P<v>(?:[^\\x22\\x5c]|\\x5c(?s:.))*)\\x22")) where cache["event"] != nil` $k $v $f) }}
{{- $s = append $s (printf `set(attributes["%s"], cache["found"]["v"]) where cache["event"] != nil and cache["found"]["v"] != nil` $f) }}
{{- $s = append $s `delete_key(cache, "found")` }}
{{- end }}
{{- $s = concat $s (list
      `replace_all_patterns(attributes, "value", "\\x5c((?s:.))", "$$1") where cache["event"] != nil`
      `set(attributes["username"], "(unknown account)") where attributes["username"] != nil and (attributes["userId"] == nil or attributes["userId"] == "" or attributes["userId"] == "null")`
      `set(cache["uri"], attributes["redirect_uri"]) where attributes["redirect_uri"] != nil`
      `delete_key(attributes, "redirect_uri")`
      `set(cache["found"], ExtractPatterns(cache["uri"], "^[A-Za-z][A-Za-z0-9+.-]*://(?:[^/?#@]*@)?(?P<host>[A-Za-z0-9.-]{1,253})(?::[0-9]+)?(?:[/?#](?s:.*))?$")) where cache["uri"] != nil`
      `set(attributes["redirect_uri"], cache["found"]["host"]) where cache["uri"] != nil and cache["found"]["host"] != nil`
      `set(body, Concat([attributes["type"], attributes["error"]], " ")) where cache["event"] != nil and attributes["type"] != nil and attributes["error"] != nil`
      `set(body, attributes["type"]) where cache["event"] != nil and attributes["type"] != nil and attributes["error"] == nil`
      `set(cache["text"], cache["head"]["text"]) where cache["head"] != nil and cache["head"]["text"] != nil and attributes["logger"] != "org.keycloak.events" and severity_number >= 13`
      `replace_pattern(cache["text"], "[\\r\\n](?s:.*)$", "") where cache["text"] != nil`
      `replace_pattern(cache["text"], "(?:[\\x22\\x27\\x60\\x5b\\x28{<=\\x{00AB}\\x{00BB}\\x{00B4}\\x{2018}-\\x{201F}\\x{2039}\\x{203A}]|:\\s).*$", "(value)") where cache["text"] != nil`
      `replace_pattern(cache["text"], "[?][^\\s]+", "?(value)") where cache["text"] != nil`
      `replace_pattern(cache["text"], "[^\\s@]+@[^\\s@]+", "(value)") where cache["text"] != nil`
      `replace_pattern(cache["text"], "[0-9]{1,3}(?:[.][0-9]{1,3}){3}", "(address)") where cache["text"] != nil`
      `replace_pattern(cache["text"], "(?i)(?:[0-9a-f]{0,4}:){2,}[0-9a-f.:]*", "(address)") where cache["text"] != nil`
      `set(body, cache["text"]) where cache["text"] != nil and cache["text"] != ""`) }}
{{- $s = concat $s (include "otel-collector-daemonset.sec.addresses" (list "ipAddress") | fromJsonArray) }}
{{- toJson $s }}
{{- end }}

{{/*
Adds the pipelines to a config. Arguments: config (text), sl (config.securityLogs), mode, envs (opentelemetry-collector.extraEnvs). Returns the config text.
*/}}
{{- define "otel-collector-daemonset.withSecurityLogs" -}}
{{- $where := "opentelemetry-collector.config.securityLogs" }}
{{- $cfg := .config | fromYaml }}
{{- if hasKey $cfg "Error" }}{{ fail (printf "%s: opentelemetry-collector.config is not valid YAML" $where) }}{{ end }}
{{- $sl := .sl }}
{{- if ne .mode "daemonset" }}{{ fail (printf "%s.enabled is true and opentelemetry-collector.mode is %q: the security logs are collected by the node agent (mode: daemonset) only." $where .mode) }}{{ end }}
{{- if not $sl.sources }}{{ fail (printf "%s.enabled is true and %s.sources is empty: name at least one source." $where $where) }}{{ end }}
{{- $env := include "otel-collector-daemonset.sec.env" . }}
{{- $entry := dict }}
{{- range $e := (.envs | default list) }}{{ if eq $e.name $env }}{{ $entry = $e }}{{ end }}{{ end }}
{{- $ref := dig "valueFrom" "secretKeyRef" dict $entry }}
{{- if not (and $ref.name $ref.key (eq (toString $ref.optional) "true")) }}
{{- fail (printf "%s.enabled is true: opentelemetry-collector.extraEnvs needs the password of the login %s as %s, from a Secret and with optional: true (without it a missing Secret keeps the whole collector from starting). A list you set REPLACES the chart's list, so the list to use is: [%s, {name: %s, valueFrom: {secretKeyRef: {name: clickhouse-security-writer-credentials, key: password, optional: true}}}]" $where (include "otel-collector-daemonset.sec.login" .) $env (include "krateo-collector.defaultEnvsHint" .) $env) }}
{{- end }}
{{- $base := (($cfg.exporters | default dict).clickhouse) | default dict }}
{{- if not (regexMatch "^(?:tcp|clickhouse)://[A-Za-z0-9.-]+:[0-9]+(?:[?].*)?$" (toString $base.endpoint)) }}{{ fail (printf "%s: the exporter `clickhouse` must have a plain endpoint (tcp://host:9000, its login in username and password): the exporters of the security logs are copies of it with a login of their own." $where) }}{{ end }}
{{- $onDisk := eq (toString (($sl.queue | default dict).onDisk)) "true" }}
{{- $gateway := "" }}{{ $files := list }}{{ $names := list }}{{ $places := list }}
{{- range $s := $sl.sources }}
  {{- $name := toString $s.name }}
  {{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$" $name) }}{{ fail (printf "%s.sources: name %q must be lowercase letters, digits and '-', at most 63." $where $name) }}{{ end }}
  {{- if has $name $names }}{{ fail (printf "%s.sources: the name %q is there twice." $where $name) }}{{ end }}
  {{- $names = append $names $name }}
  {{- if eq (toString $s.from) "gatewayAccessLog" }}
    {{- if or $s.namespace $s.container $s.format $s.excludeText }}{{ fail (printf "%s.sources: %s: from gatewayAccessLog takes only a name." $where $name) }}{{ end }}
    {{- if $gateway }}{{ fail (printf "%s.sources: %s and %s are both the gateway's access log: each row has one source." $where $gateway $name) }}{{ end }}
    {{- $gateway = $name }}
  {{- else if eq (toString $s.from) "containerLog" }}
    {{- range $k := list "namespace" "container" }}
    {{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" (toString (index $s $k | default ""))) }}{{ fail (printf "%s.sources: %s: from containerLog needs %s, the name of one." $where $name $k) }}{{ end }}
    {{- end }}
    {{- if not (has (toString $s.format) (list "authn" "keycloak")) }}{{ fail (printf "%s.sources: %s: format must be authn or keycloak: a line is stored by a list of permitted fields, and no other format has one." $where $name) }}{{ end }}
    {{- if and $s.excludeText (ne (toString $s.format) "keycloak") }}{{ fail (printf "%s.sources: %s: excludeText works with format keycloak only: a line of the format %s can hold a text from the caller's request, and the caller could leave it out." $where $name $s.format) }}{{ end }}
    {{- $place := printf "%s/%s" $s.namespace $s.container }}
    {{- if has $place $places }}{{ fail (printf "%s.sources: the container %s is there twice." $where $place) }}{{ end }}
    {{- $places = append $places $place }}
    {{- $files = append $files $s }}
  {{- else }}{{ fail (printf "%s.sources: %s: from must be gatewayAccessLog or containerLog." $where $name) }}
  {{- end }}
{{- end }}
{{- $receivers := $cfg.receivers | default dict }}{{ $processors := $cfg.processors | default dict }}{{ $exporters := $cfg.exporters | default dict }}
{{- $connectors := $cfg.connectors | default dict }}{{ $pipelines := $cfg.service.pipelines | default dict }}
{{- $own := dict "database" (include "otel-collector-daemonset.sec.database" .) "logs_table_name" (include "otel-collector-daemonset.sec.table" .) "username" (include "otel-collector-daemonset.sec.login" .) "password" (printf "${env:%s}" $env) "create_schema" false }}
{{- $copy := mergeOverwrite (pick (deepCopy $base) "endpoint" "timeout" "retry_on_failure" "connection_params" "tls") $own }}
{{- /* Only what these rows are about: the pod that wrote or sent them. */}}
{{- $rest := list
      (dict "context" "scope" "statements" (list `delete_matching_keys(attributes, "(?s)^.*$")` `set(version, "")`))
      (dict "context" "resource" "statements" (list `keep_keys(attributes, ["service.name", "k8s.cluster.name", "k8s.node.name", "k8s.namespace.name", "k8s.pod.name", "k8s.container.name", "krateo.identity.unverified"])`)) }}
{{- if $onDisk }}
  {{- /* A folder of its own, in the one the agent already has on the node; each exporter has a file in it. fsync: after the crash of a node a file that was not written
         through is the likeliest to be damaged, and `recreate` moves aside only what the collector finds in its first step (files/queue-file-check.py of
         otel-collector-export); with another damage the agent does not start until the file is removed. So it is off by default. */}}
  {{- $fs := index ($cfg.extensions | default dict) "file_storage" }}
  {{- if not (and $fs $fs.directory) }}{{ fail (printf "%s.queue.onDisk is true and the config has no file_storage with a directory: the queue's file lies in a folder below it." $where) }}{{ end }}
  {{- $dir := printf "%s/security-queue" $fs.directory }}
  {{- $_ := set $cfg.extensions "file_storage/security" (dict "directory" $dir "create_directory" true "directory_permissions" "0700" "recreate" true "fsync" true "max_size" 805306368
        "compaction" (dict "on_start" true "on_rebound" true "directory" $dir "cleanup_on_start" true "rebound_needed_threshold_mib" 76 "rebound_trigger_threshold_mib" 7 "check_interval" "5s")) }}
  {{- $_ := set $cfg.service "extensions" (append $cfg.service.extensions "file_storage/security") }}
{{- end }}
{{- if $gateway }}
  {{- $admins := list }}
  {{- range $g := ($sl.adminGroups | default list) }}{{ with trim (toString $g) }}{{ $admins = append $admins (lower .) }}{{ end }}{{ end }}
  {{- if not $admins }}{{ fail (printf "%s.adminGroups is empty: with the gateway's access log as a source the groups of the administrators decide how long a row is kept. Name every group that gives administrators' rights, as it stands in the token." $where) }}{{ end }}
  {{- if not (hasKey $pipelines "logs/gateway") }}{{ fail (printf "%s: the config has no pipeline logs/gateway, which hands the gateway's rows on." $where) }}{{ end }}
  {{- $p := index $pipelines "logs/gateway" }}
  {{- $_ := set $p "exporters" (append $p.exporters "forward/security-gateway") }}
  {{- $_ := set $connectors "forward/security-gateway" dict }}
  {{- $_ := set $processors "transform/security-gateway" (dict "error_mode" "silent" "log_statements" (prepend $rest (dict "context" "log" "statements" (include "otel-collector-daemonset.sec.gatewayStatements" (dict "name" $gateway "admins" $admins) | fromJsonArray)))) }}
  {{- /* logs/gateway also carries what a deployment adds to otel_logs (and everything in other shapes): only the gateway's access log goes on. A failed condition drops nothing from the others. */}}
  {{- $_ := set $processors "filter/security-gateway" (dict "error_mode" "silent" "logs" (dict "log_record" (list `not ((instrumentation_scope.name == "request" or instrumentation_scope.name == "agentgateway.access") and attributes["gateway"] != nil)`))) }}
  {{- /* 100 rows at most, so that a batch stays below the queue: a byte queue refuses a batch larger than itself. The queue is what the agent's memory leaves when every other
         queue is full as well (hack/check-queue-budget.py). */}}
  {{- $_ := set $processors "batch/security" (dict "send_batch_size" 100 "send_batch_max_size" 100 "timeout" "5s") }}
  {{- $queue := dict "enabled" true "num_consumers" 2 "sizer" "bytes" "queue_size" 3145728 "block_on_overflow" false "batch" (dict "sizer" "bytes" "min_size" 524288 "max_size" 2097152 "flush_timeout" "5s") }}
  {{- $retry := $copy.retry_on_failure | default dict }}
  {{- if $onDisk }}
    {{- $_ := set $queue "queue_size" 268435456 }}
    {{- $_ := set $queue "storage" "file_storage/security" }}
    {{- /* What is in the file waits for the store without an end; in memory config.exporters.clickhouse decides (6 hours). */}}
    {{- $retry = dict "enabled" true "max_elapsed_time" 0 }}
  {{- end }}
  {{- $_ := set $exporters "clickhouse/security" (mergeOverwrite (deepCopy $copy) (dict "sending_queue" $queue "retry_on_failure" $retry)) }}
  {{- $_ := set $pipelines "logs/security-gateway" (dict "receivers" (list "forward/security-gateway") "processors" (list "filter/security-gateway" "transform/security-gateway" "batch/security") "exporters" (list "clickhouse/security")) }}
{{- end }}
{{- if $files }}
  {{- $reader := $receivers.filelog | default dict }}
  {{- /* Without the step that joins lines (recombine-multiline): it hands on from a timer that nothing can interrupt, so with many lines waiting the agent could not stop in
         its time. A following line is a row of its own here, without its text. */}}
  {{- $operators := list }}
  {{- range $o := ($reader.operators | default list) }}{{ if eq ($o.id | default "") "container-parser" }}{{ $operators = append $operators (deepCopy $o) }}{{ end }}{{ end }}
  {{- if or (not $operators) (not $reader.storage) }}{{ fail (printf "%s.sources: %s is the log of a container, and this config has no file reader `filelog` with its step container-parser and its storage (presets.logsCollection). Without the files of the node only from: gatewayAccessLog works." $where (first $files).name) }}{{ end }}
  {{- $include := list }}{{ $tests := dict }}{{ $named := list }}
  {{- range $s := $files }}
    {{- $include = append $include (printf "/var/log/pods/%s_*/%s/*.log" $s.namespace $s.container) }}
    {{- $is := printf `(resource.attributes["k8s.namespace.name"] == "%s" and resource.attributes["k8s.container.name"] == "%s")` $s.namespace $s.container }}
    {{- $_ := set $tests $s.format (append (index $tests $s.format | default list) $is) }}
    {{- $named = append $named (printf `set(attributes["krateo.security.source"], "%s") where %s` $s.name $is) }}
    {{- with $s.excludeText }}
    {{- $c := list }}{{ range $t := . }}{{ $c = append $c (printf "body contains %s" (toRawJson (toString $t) | replace "$" "$$")) }}{{ end }}
    {{- /* A line of the logger for events always stays: it holds the name as it was typed, and that could be one of these texts. */}}
    {{- $operators = append $operators (dict "type" "filter" "id" (printf "leave-out-%s" $s.name) "expr" (printf `resource["k8s.namespace.name"] == "%s" and resource["k8s.container.name"] == "%s" and not (body contains "[org.keycloak.events]") and (%s)` $s.namespace $s.container (join " or " $c))) }}
    {{- end }}
  {{- end }}
  {{- $_ := set $receivers "filelog/security" (dict "include" $include "include_file_path" true "include_file_name" false "start_at" "beginning" "storage" $reader.storage "operators" $operators
        "retry_on_failure" (dict "enabled" true "max_elapsed_time" 0)) }}
  {{- $groups := list (dict "context" "log" "statements" (prepend $named `set(attributes["krateo.security.class"], "A")`)) }}
  {{- range $format, $is := $tests }}
  {{- $groups = append $groups (dict "context" "log" "conditions" (list (join " or " $is)) "statements" (include (printf "otel-collector-daemonset.sec.format.%s" $format) $ | fromJsonArray)) }}
  {{- end }}
  {{- /* A line that no source names keeps nothing of its text and no other attribute: one that the container parser could not read has no namespace. */}}
  {{- $groups = append $groups (dict "context" "log" "statements" (list `set(body, "text dropped") where attributes["krateo.security.source"] == nil` `keep_keys(attributes, ["krateo.security.class"]) where attributes["krateo.security.source"] == nil` `truncate_all(attributes, 1024)` `replace_pattern(body, "^((?s:.){1000})(?s:.)+$", "$$1")`)) }}
  {{- $_ := set $processors "transform/security-files" (dict "error_mode" "silent" "log_statements" (concat $groups $rest)) }}
  {{- /* No queue: the exporter repeats until the store has taken the lines, and the reader waits meanwhile. The repeats are the exporter's own, because a request that comes back
         to the reader is counted as not delivered, although it is sent again. The server answers after the rows are written. */}}
  {{- $queue := dict "enabled" false }}
  {{- if $onDisk }}
  {{- /* block_on_overflow: only this reader is behind it. */}}
  {{- $queue = dict "enabled" true "num_consumers" 1 "sizer" "bytes" "queue_size" 67108864 "block_on_overflow" true "storage" "file_storage/security" "batch" (dict "sizer" "bytes" "min_size" 524288 "max_size" 2097152 "flush_timeout" "5s") }}
  {{- end }}
  {{- $_ := set $exporters "clickhouse/security-files" (mergeOverwrite (deepCopy $copy) (dict "sending_queue" $queue "retry_on_failure" (dict "enabled" true "max_elapsed_time" 0) "connection_params" (merge (dict "wait_for_async_insert" "1") ($copy.connection_params | default dict)))) }}
  {{- $_ := set $pipelines "logs/security-files" (dict "receivers" (list "filelog/security") "processors" (list "memory_limiter" "transform" "transform/security-files") "exporters" (list "clickhouse/security-files")) }}
{{- end }}
{{- $_ := set $cfg "receivers" $receivers }}{{ $_ := set $cfg "processors" $processors }}{{ $_ := set $cfg "exporters" $exporters }}{{ $_ := set $cfg "connectors" $connectors }}
{{- toYaml $cfg }}
{{- end }}
