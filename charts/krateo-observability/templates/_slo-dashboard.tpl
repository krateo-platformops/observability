{{- /*
  The 19 tiles of the dashboard "CMP performance SLOs": a text tile first (kind MARKDOWN, 24 wide, 3 high: it
  points readers at the portal's SLOs tab, the primary view, and carries no query), then the 12 below, in the order and pairing of the dashboard on
  a production cluster, then (0.1.109) three rows of a maintenance-aware figure (16 wide) with its excluded time beside it (8 wide), on HyperDX's 24-column grid (x, y, w, h in grid units; 12 columns drew the dashboard in the
  left half). A row is 8 high, the height at which a line chart draws a plot area (3 left only the legend);
  the last tile, a DIAGNOSTIC, is 6 because nothing sits below it. A DIAGNOSTIC tile above another row keeps
  the row's 8: HyperDX packs tiles upward, so a shorter one would pull the tile under it out of its pairing. `kind` is the marker the tile's statement carries in
  files/sli-span-metrics.sql: SERIES for an SLI tile, DIAGNOSTIC for one that is not (the two RUM-ingest
  counters, and the abandoned share, which is read from SAMPLED traces and is not an SLI). Titles are
  verbatim from a production cluster. `cols`, on the tiles whose statement returns more than the tile draws, is the
  tile's own column list: HyperDX draws EVERY numeric column of a SQL line tile as a series (app 2.46.0,
  RawSqlChartInstructions / inferValueColumns in ChartUtils.tsx), so the statement's later columns
  (p95_lower_ms, samples, failed, total: for the portal) are cut off by a wrapper, and the tile draws
  what it drew before they existed. `from`, on the three `<id>-excluded` tiles, names the tile whose statement the tile
  reuses (with its own `cols`): the excluded time of a bucket is a column of the statement that computes the figure, so
  both tiles run the same text and cannot disagree about the windows.
*/ -}}
{{- define "krateo-observability.sloTileList" -}}
- {id: slo-portal-pointer, kind: MARKDOWN, "x": 0, "y": 0, "w": 24, "h": 3}
- {id: page-load-p95, kind: SERIES, cols: "ts, p95_ms", "x": 0, "y": 3, "w": 16, "h": 8, title: "Page load p95 (ms) — krateo.page.load (target 2 s)"}
- {id: rum-attributes-dropped, kind: DIAGNOSTIC, "x": 16, "y": 3, "w": 8, "h": 8, title: "RUM attributes dropped by snowplow"}
- {id: composition-open-p95, kind: SERIES, cols: "ts, p95_ms", "x": 0, "y": 11, "w": 8, "h": 8, title: "Composition open p95 (ms) (target 2 s)"}
- {id: form-submit-p95, kind: SERIES, cols: "ts, p95_ms", "x": 8, "y": 11, "w": 8, "h": 8, title: "Form submit p95 (ms) (target 2 s)"}
- {id: rum-spans-dropped-name, kind: DIAGNOSTIC, "x": 16, "y": 11, "w": 8, "h": 8, title: "RUM spans dropped for their NAME (a naming mistake if > 0)"}
- {id: page-publish-p95, kind: SERIES, cols: "ts, p95_ms", "x": 0, "y": 19, "w": 8, "h": 8, title: "Page publish p95 (ms) (target 2 s)"}
- {id: widget-fetch-failure-share, kind: SERIES, cols: "ts, failure_share", "x": 8, "y": 19, "w": 8, "h": 8, title: "Widget fetch failure share (5xx or no response; 4xx is not a failure)"}
- {id: widget-fetch-4xx, kind: SERIES, "x": 16, "y": 19, "w": 8, "h": 8, title: "Widget fetch 4xx (shown, not counted as failures)"}
- {id: api-p95, kind: SERIES, cols: "ts, p95_ms", "x": 0, "y": 27, "w": 12, "h": 8, title: "snowplow p95 (ms), all routes — Server spans (target 500 ms)"}
- {id: api-failure-share, kind: SERIES, cols: "ts, failure_share", "x": 12, "y": 27, "w": 12, "h": 8, title: "snowplow failure share (5xx or no response)"}
- {id: sli-spans-by-name, kind: SERIES, "x": 0, "y": 35, "w": 12, "h": 8, title: "SLI spans counted, by span name (the traffic behind every SLI)"}
- {id: abandoned-share, kind: DIAGNOSTIC, "x": 12, "y": 35, "w": 12, "h": 6, title: "Abandoned share per action, from SAMPLED traces (a sudden fall with steady traffic = the flag broke)"}
- {id: api-availability-maint, kind: SERIES, cols: "ts, availability", "x": 0, "y": 43, "w": 16, "h": 8, title: "snowplow availability, maintenance excluded (call-based: says nothing about a period with no calls)"}
- {id: api-availability-maint-excluded, from: api-availability-maint, kind: SERIES, cols: "ts, maintenance_seconds", "x": 16, "y": 43, "w": 8, "h": 8, title: "Maintenance time excluded (seconds per bucket)"}
- {id: page-ready-p95-maint, kind: SERIES, cols: "ts, p95_ms", "x": 0, "y": 51, "w": 16, "h": 8, title: "Page ready p95 (ms), hard loads, complete pages, maintenance excluded (target 2 s)"}
- {id: page-ready-p95-maint-excluded, from: page-ready-p95-maint, kind: SERIES, cols: "ts, maintenance_seconds", "x": 16, "y": 51, "w": 8, "h": 8, title: "Maintenance time excluded (seconds per bucket)"}
- {id: error-rate-maint, kind: SERIES, cols: "ts, errors", "x": 0, "y": 59, "w": 16, "h": 8, title: "Error log lines per bucket, maintenance excluded"}
- {id: error-rate-maint-excluded, from: error-rate-maint, kind: SERIES, cols: "ts, maintenance_seconds", "x": 16, "y": 59, "w": 8, "h": 8, title: "Maintenance time excluded (seconds per bucket)"}
{{- end -}}

{{- /*
  One tile's query, from the statement under its marker in files/sli-span-metrics.sql (a copy of
  ops/slo-alert/sli-span-metrics.sql). Takes the lines that are not comments, drops blank lines and the
  final `;`, and changes nothing else but the three parameters (and, for a tile with `cols`, a wrapper
  `SELECT <cols> FROM (<statement>) ORDER BY ts`, so the tile reads only its own columns): HyperDX supplies the window and the
  bucket as {startDateMilliseconds:Int64}, {endDateMilliseconds:Int64} and {intervalSeconds:Int64}.
  tests/slo-dashboard-sql-docker.py does the same in Python and holds the two equal.
  Call with (dict "id" <tile id> "kind" <marker kind> "cols" <tile columns or ""> "Files" $.Files).
*/ -}}
{{- define "krateo-observability.sloTileSQL" -}}
{{- $found := "" -}}
{{- range $piece := regexSplit "(?m)^-- === " ($.Files.Get "files/sli-span-metrics.sql") -1 -}}
{{- if hasPrefix (printf "%s tile=%s ===\n" $.kind $.id) $piece -}}
{{- $found = $piece -}}
{{- end -}}
{{- end -}}
{{- if not $found -}}
{{- fail (printf "files/sli-span-metrics.sql has no `-- === %s tile=%s ===` statement" $.kind $.id) -}}
{{- end -}}
{{- $body := regexReplaceAll "^[^\n]*\n" $found "" -}}
{{- $body = regexReplaceAll "(?m)^[ \t]*--[^\n]*(\n|$)" $body "" -}}
{{- $body = regexReplaceAll "(?m)^[ \t]*\n" $body "" -}}
{{- $body = $body | trim | trimSuffix ";" -}}
{{- $body = replace "{start:DateTime64(9)}" "fromUnixTimestamp64Milli({startDateMilliseconds:Int64})" $body -}}
{{- $body = replace "{end:DateTime64(9)}" "fromUnixTimestamp64Milli({endDateMilliseconds:Int64})" $body -}}
{{- $body = replace "{step:UInt32}" "{intervalSeconds:Int64}" $body -}}
{{- if $.cols -}}
{{- $body = printf "SELECT %s\nFROM (\n%s\n)\nORDER BY ts" $.cols $body -}}
{{- end -}}
{{- $body -}}
{{- end -}}

{{- /*
  The text of the first tile. A markdown tile is a builder-form config (HyperDX app 2.46.0, common-utils
  types.ts: displayType markdown, `markdown`, and the required source/where/select left empty, the shape
  the external API stores for a markdown widget). No URL: the portal's address is per install.
*/ -}}
{{- define "krateo-observability.sloPortalPointer" -}}
**Primary view: Krateo portal → Observability → SLOs** (platform admins). This dashboard is the deep-dive: same SLI definitions (ops/slo-alert/sli-span-metrics.sql), sliceable by any attribute.
{{- end -}}

{{- /*
  The dashboard file HyperDX's provisioner reads (DashboardWithoutIdSchema, common-utils types.ts at
  app 2.46.0). Raw SQL tiles (configType: sql) take no source: they name their tables, so the one
  variable they need is the CONNECTION, `$conn`, which savedFilterValues seeds by NAME (HyperDX resolves
  a connection by id or name in the browser, useDashboardFilters.tsx), so no id is written here.
*/ -}}
{{- define "krateo-observability.sloDashboardJSON" -}}
{{- $tiles := list -}}
{{- /* The six maintenance tiles (ids ending -maint, -maint-excluded) read krateo_maintenance_windows, which the schema applier creates and the
       sync fills: they are rendered only when this release creates and syncs it. After an upgrade they need the first schema run. */ -}}
{{- $mw := and .Values.clickstack.clickhouse.enabled .Values.schemaApplier.enabled .Values.maintenanceSync.enabled -}}
{{- range $t := (include "krateo-observability.sloTileList" . | fromYamlArray) -}}
{{- if or $mw (not (contains "-maint" $t.id)) -}}
{{- if eq $t.kind "MARKDOWN" -}}
{{- $cfg := dict "displayType" "markdown" "markdown" (include "krateo-observability.sloPortalPointer" .) "source" "" "where" "" "select" (list) -}}
{{- $tiles = append $tiles (dict "id" $t.id "x" $t.x "y" $t.y "w" $t.w "h" $t.h "config" $cfg) -}}
{{- else -}}
{{- $sql := include "krateo-observability.sloTileSQL" (dict "id" ($t.from | default $t.id) "kind" $t.kind "cols" ($t.cols | default "") "Files" $.Files) -}}
{{- $cfg := dict "configType" "sql" "name" $t.title "displayType" "line" "connection" "$conn" "sqlTemplate" $sql -}}
{{- $tiles = append $tiles (dict "id" $t.id "x" $t.x "y" $t.y "w" $t.w "h" $t.h "config" $cfg) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $conn := dict "id" "conn" "type" "CONNECTION" "name" "ClickHouse connection" "variableName" "conn" "minSelections" 1 "maxSelections" 1 "isBroadcastEnabled" false "isVariableEnabled" true -}}
{{- $saved := dict "type" "variable" "name" "conn" "values" (list .Values.sloDashboard.connection) -}}
{{- dict "name" .Values.sloDashboard.name "tags" (list "slo" "cmp") "tiles" $tiles "filters" (list $conn) "savedFilterValues" (list $saved) | toPrettyJson -}}
{{- end -}}
