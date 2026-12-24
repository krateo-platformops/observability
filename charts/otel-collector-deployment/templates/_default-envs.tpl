{{/*
The chart's own opentelemetry-collector.extraEnvs, as one line of flow YAML, for the text of a refusal (krateo-collector.extraEnvsGuard and the pod guard). A list you set in
values REPLACES the chart's list, so the text has to say what the whole list is. tests/collector-clickhouse-tls-render.py fails when this differs from values.yaml.
*/}}
{{- define "krateo-collector.defaultEnvsHint" -}}
{name: CH_USERNAME, valueFrom: {secretKeyRef: {name: otel-clickhouse-credentials, key: username}}}, {name: CH_PASSWORD, valueFrom: {secretKeyRef: {name: otel-clickhouse-credentials, key: password}}}, {name: SSL_CERT_FILE, value: /etc/clickhouse-ca/ca.crt}
{{- end }}
