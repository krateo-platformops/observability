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
{{- /* `needs` of a step: tables of `default` that must exist before the step can run, as a SQL condition. */}}
{{- define "krateo-observability.schemaNeeds" }}
{{- $c := list "1 = 1" }}
{{- range $n := . }}{{ $c = append $c (printf "(SELECT count() FROM system.tables WHERE database = 'default' AND name = '%s') = 1" $n) }}{{ end }}
{{- join " AND " $c }}
{{- end }}
