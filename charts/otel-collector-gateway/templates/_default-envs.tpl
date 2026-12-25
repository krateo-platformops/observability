{{/*
The chart's own opentelemetry-collector.extraEnvs, as one line of flow YAML, for the text of a refusal (krateo-collector.extraEnvsGuard and the pod guard). A list you set in
values REPLACES the chart's list, so the text has to say what the whole list is. tests/collector-clickhouse-tls-render.py fails when this differs from values.yaml.
*/}}
{{- define "krateo-collector.defaultEnvsHint" -}}
{name: CH_USERNAME, valueFrom: {secretKeyRef: {name: gateway-writer, key: username}}}, {name: CH_PASSWORD, valueFrom: {secretKeyRef: {name: gateway-writer, key: password}}}, {name: CH_ENDPOINT, value: tcp://$(CH_USERNAME):$(CH_PASSWORD)@krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc:9000}
{{- end }}
