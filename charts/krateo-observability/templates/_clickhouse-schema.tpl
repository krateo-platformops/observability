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
volumes:
  - name: schema
    configMap:
      name: {{ .name }}
{{- end }}
