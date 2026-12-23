{{- define "krateo-page-monitor.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-page-monitor.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- include "krateo-page-monitor.name" . | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-page-monitor.selectorLabels" -}}
app.kubernetes.io/name: {{ include "krateo-page-monitor.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "krateo-page-monitor.labels" -}}
{{ include "krateo-page-monitor.selectorLabels" . }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: page-monitor
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "krateo-page-monitor.image" -}}
{{- $i := .Values.image -}}
{{- if $i.digest -}}{{ printf "%s:%s@%s" $i.repository $i.tag $i.digest }}{{- else -}}{{ printf "%s:%s" $i.repository $i.tag }}{{- end -}}
{{- end -}}

{{/* The port of an address "scheme://host[:port][/path]"; the scheme's own port when it names none. */}}
{{- define "krateo-page-monitor.port" -}}
{{- $hostpart := regexFind `^https?://[^/]+` . -}}
{{- $p := regexFind `:[0-9]{1,5}$` $hostpart -}}
{{- if $p -}}{{ trimPrefix ":" $p }}{{- else if hasPrefix "https://" . -}}443{{- else -}}80{{- end -}}
{{- end -}}

{{/*
The monitor's configuration as JSON. Every refusal of a missing or malformed value is here, once: the schema holds no
conditional and no nested `required` (a custom resource built from it is sparse), so what must be there is said here.
*/}}
{{- define "krateo-page-monitor.config" -}}
{{- $v := .Values -}}
{{- $p := "krateo-page-monitor" -}}
{{- if not $v.portalUrl -}}
{{- fail (printf "%s: portalUrl is required (scheme, host and optional port of the portal to monitor, no path)" $p) -}}
{{- end -}}
{{- if not (regexMatch `^https?://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?$` (toString $v.portalUrl)) -}}
{{- fail (printf "%s: portalUrl %q is not scheme://host[:port] with no path, query or trailing slash" $p $v.portalUrl) -}}
{{- end -}}
{{- if not $v.pages -}}
{{- fail (printf "%s: pages is required: at least one path to open (for example `- path: /`)" $p) -}}
{{- end -}}
{{- $pages := list -}}
{{- range $i, $pg := $v.pages -}}
{{- if not (kindIs "map" $pg) -}}
{{- fail (printf "%s: pages[%d] must be an object with a path (for example `- path: /`)" $p $i) -}}
{{- end -}}
{{- $path := toString ($pg.path | default "") -}}
{{- if not (regexMatch `^/([^/\s#\\][^\s#\\]*)?$` $path) -}}
{{- fail (printf "%s: pages[%d].path %q must begin with a single \"/\" (a path on the portal's own origin, with no space, fragment or backslash)" $p $i $path) -}}
{{- end -}}
{{- $e := dict "path" $path -}}
{{- if hasKey $pg "stay" -}}
{{- if lt (int $pg.stay) 0 -}}{{ fail (printf "%s: pages[%d].stay must not be negative" $p $i) }}{{- end -}}
{{- $_ := set $e "stay" (int $pg.stay) -}}
{{- end -}}
{{- $pages = append $pages $e -}}
{{- end -}}
{{- $s := $v.signIn -}}
{{- if not $s.existingSecret.name -}}
{{- fail (printf "%s: signIn.existingSecret.name is required: the Secret that holds the monitoring user's name and password" $p) -}}
{{- end -}}
{{- if not (and $s.existingSecret.userKey $s.existingSecret.passwordKey) -}}
{{- fail (printf "%s: signIn.existingSecret.userKey and passwordKey must name the Secret's keys" $p) -}}
{{- end -}}
{{- if not (regexMatch `^/[^\s?#]*$` (toString $s.path)) -}}
{{- fail (printf "%s: signIn.path %q must begin with \"/\" and carry no query" $p $s.path) -}}
{{- end -}}
{{- range $k := list "user" "password" "button" -}}
{{- if not (index $s.selectors $k) -}}{{ fail (printf "%s: signIn.selectors.%s must not be empty" $p $k) }}{{- end -}}
{{- end -}}
{{- $form := $s.formOrigin | default "" -}}
{{- if and $form (not (regexMatch `^https?://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?$` (toString $form))) -}}
{{- fail (printf "%s: signIn.formOrigin %q must be scheme://host[:port], with no path" $p $form) -}}
{{- end -}}
{{- if lt (int $s.timeoutSeconds) 10 -}}
{{- fail (printf "%s: signIn.timeoutSeconds must be at least 10" $p) -}}
{{- end -}}
{{- if not $s.backoffMinutes -}}
{{- fail (printf "%s: signIn.backoffMinutes needs at least one wait: a monitor that retries a refused sign-in at once locks the account" $p) -}}
{{- end -}}
{{- if and (ne (int $s.retryAfterMinutes) 0) (lt (int $s.retryAfterMinutes) 15) -}}
{{- fail (printf "%s: signIn.retryAfterMinutes must be 0 (stop) or at least 15, so that the account is not locked" $p) -}}
{{- end -}}
{{- range $w := $s.backoffMinutes -}}
{{- if le (float64 $w) 0.0 -}}{{ fail (printf "%s: signIn.backoffMinutes entries must be positive" $p) }}{{- end -}}
{{- end -}}
{{- if lt (int $v.intervalSeconds) 60 -}}
{{- fail (printf "%s: intervalSeconds must be at least 60 (got %d)" $p (int $v.intervalSeconds)) -}}
{{- end -}}
{{- if or (lt (int $v.endWaitSeconds) 0) (lt (int $v.staySeconds) 0) -}}
{{- fail (printf "%s: endWaitSeconds and staySeconds must not be negative" $p) -}}
{{- end -}}
{{- if or (lt (int $v.ready.timeoutSeconds) 5) (gt (int $v.ready.timeoutSeconds) 120) (lt (int $v.ready.quietSeconds) 0) -}}
{{- fail (printf "%s: ready.timeoutSeconds must be between 5 and 120 and ready.quietSeconds not negative" $p) -}}
{{- end -}}
{{- if and $v.otlp.endpoint (not (regexMatch `^https?://[^\s/]+(/[^\s]*)?$` (toString $v.otlp.endpoint))) -}}
{{- fail (printf "%s: otlp.endpoint %q must be an http(s) URL (OTLP over HTTP), or empty" $p $v.otlp.endpoint) -}}
{{- end -}}
{{- $cfg := dict
  "chartVersion" .Chart.Version
  "portalUrl" $v.portalUrl
  "pages" $pages
  "intervalSeconds" (int $v.intervalSeconds)
  "endWaitSeconds" (int $v.endWaitSeconds)
  "staySeconds" (int $v.staySeconds)
  "ready" (dict "busySelector" ($v.ready.busySelector | default "") "readySelector" ($v.ready.readySelector | default "") "errorSelector" ($v.ready.errorSelector | default "") "userTimingMark" ($v.ready.userTimingMark | default "") "failedRequestPath" ($v.ready.failedRequestPath | default "") "quietSeconds" (int $v.ready.quietSeconds) "timeoutSeconds" (int $v.ready.timeoutSeconds))
  "signIn" (dict "path" $s.path "startSelector" ($s.startSelector | default "") "callbackPath" ($s.callbackPath | default "") "formOrigin" ($form | default $v.portalUrl) "timeoutSeconds" (int $s.timeoutSeconds) "selectors" (dict "user" $s.selectors.user "password" $s.selectors.password "button" $s.selectors.button) "backoffMinutes" $s.backoffMinutes "retryAfterMinutes" (int $s.retryAfterMinutes) "userFile" "/secrets/signin/username" "passwordFile" "/secrets/signin/password")
  "otlp" (dict "endpoint" ($v.otlp.endpoint | default "") "serviceName" $v.otlp.serviceName)
  "webdriverUrl" "http://127.0.0.1:4444"
  "chromeBinary" ($v.browser.binary | default "")
  "heartbeatFile" "/run/monitor/heartbeat"
  "livenessMaxStaleSeconds" (int $v.liveness.maxStaleSeconds)
  "userAgentSuffix" ($v.userAgentSuffix | default (printf "KrateoPageMonitor/%s" .Chart.Version))
  "browserLanguage" ($v.browserLanguage | default "")
  "chromeArgs" (list "--headless=new" "--no-sandbox" "--disable-gpu" "--window-size=1366,900" "--disable-extensions" "--no-first-run" "--disable-component-update" "--safebrowsing-disable-auto-update")
-}}
{{- $cfg | toPrettyJson -}}
{{- end -}}
