{{- /* The pod spec of the schema Job and CronJob (clickhouse-schema.yaml). */}}
{{- define "krateo-observability.schemaPod" }}
restartPolicy: Never
automountServiceAccountToken: false
securityContext:
  runAsNonRoot: true
  runAsUser: 101
  runAsGroup: 101
  seccompProfile:
    type: RuntimeDefault
containers:
  - name: apply
    image: {{ .image | quote }}
    command: ["sh", "/schema/apply.sh"]
    env:
      - name: CH_HOST
        value: {{ .host | quote }}
      - name: CH_CONNECT_TIMEOUT
        value: {{ .connect | quote }}
      - name: CH_QUERY_TIMEOUT
        value: {{ .query | quote }}
      - name: SCHEMA_RUN
        value: {{ .run | default "job" | quote }}
      {{- with .warnSeconds }}
      - name: SCHEMA_WARN_SECONDS
        value: {{ . | quote }}
      {{- end }}
      {{- if .tls.enabled }}
      - name: CH_PORT
        value: {{ .tls.port | default 9440 | quote }}
      {{- end }}
      - name: CH_USER
        valueFrom:
          secretKeyRef:
            name: clickhouse-chart-ddl-credentials
            key: username
      - name: CLICKHOUSE_PASSWORD
        valueFrom:
          secretKeyRef:
            name: clickhouse-chart-ddl-credentials
            key: password
      {{- if .pageDdl }}
      - name: PAGE_DDL_USER
        valueFrom:
          secretKeyRef:
            name: clickhouse-page-ddl-credentials
            key: username
      - name: PAGE_DDL_PASSWORD
        valueFrom:
          secretKeyRef:
            name: clickhouse-page-ddl-credentials
            key: password
      {{- end }}
    securityContext:
      allowPrivilegeEscalation: false
      capabilities:
        drop: ["ALL"]
    resources:
      requests:
        cpu: 50m
        memory: 64Mi
      limits:
        cpu: 200m
        memory: 256Mi
    volumeMounts:
      - name: schema
        mountPath: /schema
        readOnly: true
      {{- with (include "krateo-clickhouse-client.mounts" (dict "tls" .tls)) }}
      {{- . | nindent 6 }}
      {{- end }}
volumes:
  - name: schema
    configMap:
      name: {{ .name }}
  {{- with (include "krateo-clickhouse-client.volumes" (dict "ch" (dict "tls" .tls) "cmName" "krateo-observability-clickhouse-client")) }}
  {{- . | nindent 2 }}
  {{- end }}
{{- end }}
{{- /* `needs` of a step: tables that must exist before the step can run, as a SQL condition: `table` (of `default`) or `database.table`. */}}
{{- define "krateo-observability.schemaNeeds" }}
{{- $c := list "1 = 1" }}
{{- range $n := . }}{{ $p := splitList "." (ternary $n (printf "default.%s" $n) (contains "." $n)) }}{{ $c = append $c (printf "(SELECT count() FROM system.tables WHERE database = '%s' AND name = '%s') = 1" (index $p 0) (index $p 1)) }}{{ end }}
{{- join " AND " $c }}
{{- end }}
{{- /* The days on which krateo_audit and a prepared table of the Audit page differ: d, s (rows of krateo_audit), t (rows of the table). Arguments: table; from and to (SQL dates, both included);
       settled: leave out the records of the last two minutes; having: the condition (s != t). */}}
{{- define "krateo-observability.pageDays" }}
{{- $w := printf "toDate(Timestamp) >= %s AND toDate(Timestamp) <= %s%s" .from .to (ternary " AND Timestamp < now() - INTERVAL 2 MINUTE" "" (default false .settled)) }}
{{- printf "SELECT d, sumIf(n, src = 1) AS s, sumIf(n, src = 0) AS t FROM (SELECT toDate(Timestamp) AS d, count() AS n, 1 AS src FROM default.krateo_audit WHERE %s GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, count() AS n, 0 AS src FROM default.%s WHERE %s GROUP BY d) GROUP BY d HAVING %s" $w .table $w (default "s != t" .having) }}
{{- end }}
{{- /* The days after which a prepared table drops a record, read from the table itself: it keeps the expiry it was made with when auditPage.depthDays changes. 0 = cannot be read. */}}
{{- define "krateo-observability.pageKept" }}
{{- printf "ifNull((SELECT max(toUInt32OrZero(extract(engine_full, ' TTL toDateTime[(]Timestamp[)] [+] toIntervalDay[(]([0-9]+)[)]'))) FROM system.tables WHERE database = 'default' AND name = '%s'), 0)" . }}
{{- end }}
{{- /* One text of the view krateo_audit_page_state about one prepared table. Arguments: table, check, on (SQL: the page's view reads this table), reads and set (SQL: the other two columns), depth, days, late, window. */}}
{{- define "krateo-observability.pageStateBody" }}
{{- printf "SELECT %s AS reads_table, if(on_table = 1 AND kept_days > 2 AND fresh_checks > 0, toTimeZone(toDateTime64(greatest(toDate(now()) - least(%d, kept_days - 2), older_gap + 1, newer_gap + 1), 9), 'UTC'), toDateTime64('2200-01-01 00:00:00', 9, 'UTC')) AS complete_from, %s AS columns_version" .reads .depth .set }}
{{- printf " FROM (SELECT toUInt8(%s) AS on_table, %s AS kept_days, ifNull((SELECT count() FROM default.%s WHERE checked_at > now() - INTERVAL %d SECOND), 0) AS fresh_checks" .on (include "krateo-observability.pageKept" .table) .check (int .late) }}
{{- printf ", ifNull((SELECT max(d) FROM (SELECT toDate(now()) - arrayJoin(range(%d, %d)) AS d) WHERE d NOT IN (SELECT d FROM (SELECT toDate(Timestamp) AS d, count() AS n FROM default.%s WHERE toDate(Timestamp) >= toDate(now()) - %d GROUP BY d HAVING n > 0))), toDate(0)) AS older_gap" .days (add1 .depth) .table .depth }}
{{- printf ", ifNull((SELECT max(d) FROM (SELECT d FROM (SELECT d, argMax(diff, checked_at) AS off, argMax(page_rows, checked_at) AS had, 0 AS has FROM default.%s WHERE checked_at > now() - INTERVAL %d SECOND GROUP BY d UNION ALL SELECT toDate(Timestamp) AS d, 0 AS off, 0 AS had, count() AS has FROM default.%s WHERE toDate(Timestamp) >= toDate(now()) - %d GROUP BY d) GROUP BY d HAVING sum(off) != 0 OR sum(has) < sum(had))), toDate(0)) AS newer_gap)" .check (int .window) .table .days }}
{{- end }}
{{- /* securityLogs.sources as the pieces of the check's statement (files/clickhouse-schema.yaml, view-rv_security_log_check), as YAML:
       expected  the array of (name, allowed silence in seconds), so that every source has a row, also one that never wrote
       match     a row of otel_logs -> the source's name, '' for every other row
       lookBack  how many seconds back the newest row of a source is searched: the longest allowed silence plus a day, at least two days
     Every text that goes into the statement is checked first (a closed set of characters) or written with its quotes and backslashes escaped. */}}
{{- define "krateo-observability.securityLogSources" }}
{{- if not . }}{{ fail "securityLogs.enabled is true and securityLogs.sources is empty: name at least one expected source, or nothing would notice that none writes" }}{{ end }}
{{- $seen := dict }}{{ $expected := list }}{{ $match := list }}{{ $longest := 1440 }}
{{- range $s := . }}
{{- $name := toString $s.name }}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$" $name) }}{{ fail (printf "securityLogs.sources: name %q must be lowercase letters, digits and '-', at most 63" $name) }}{{ end }}
{{- if hasKey $seen $name }}{{ fail (printf "securityLogs.sources: the name %q is there twice" $name) }}{{ end }}
{{- $_ := set $seen $name true }}
{{- $min := int $s.maxSilenceMinutes }}
{{- if gt $min $longest }}{{ $longest = $min }}{{ end }}
{{- $expected = append $expected (printf "('%s', toUInt32(%d))" $name (mul $min 60)) }}
{{- $o := $s.otelLogs | default dict }}
{{- $c := list }}
{{- if $o.scopeNames }}
{{- if or $o.namespace $o.container }}{{ fail (printf "securityLogs.sources: %s: otelLogs takes scopeNames, or namespace and container, not both" $name) }}{{ end }}
{{- $q := list }}{{ range $o.scopeNames }}{{ $q = append $q (include "krateo-observability.sqlText" .) }}{{ end }}
{{- $c = append $c (printf "ScopeName IN (%s)" (join ", " $q)) }}
{{- else if or $o.namespace $o.container }}
{{- if not (and $o.namespace $o.container) }}{{ fail (printf "securityLogs.sources: %s: otelLogs needs both namespace and container" $name) }}{{ end }}
{{- $c = append $c (printf "ResourceAttributes['telemetry.source'] = '' AND ResourceAttributes['k8s.namespace.name'] = %s AND ResourceAttributes['k8s.container.name'] = %s" (include "krateo-observability.sqlText" $o.namespace) (include "krateo-observability.sqlText" $o.container)) }}
{{- else if $o.excludeText }}{{ fail (printf "securityLogs.sources: %s: otelLogs.excludeText needs scopeNames, or namespace and container" $name) }}
{{- end }}
{{- if $c }}
{{- range $o.excludeText }}{{ $c = append $c (printf "position(Body, %s) = 0" (include "krateo-observability.sqlText" .)) }}{{ end }}
{{- $match = append $match (printf "%s, '%s'" (join " AND " $c) $name) }}
{{- end }}
{{- end }}
{{- $m := "''" }}{{ if $match }}{{ $m = printf "multiIf(%s, '')" (join ", " $match) }}{{ end }}
{{- toYaml (dict "expected" (join ", " $expected) "match" $m "lookBack" (mul (add $longest 1440) 60)) }}
{{- end }}
{{- /* A text as a ClickHouse string literal. */}}
{{- define "krateo-observability.sqlText" -}}
'{{ toString . | replace "\\" "\\\\" | replace "'" "\\'" }}'
{{- end }}
