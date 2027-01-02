{{/*
The two tables of docs/security-log-table.md, "Who read the table", for the grants of the two roles in extraUsersConfig. The grants name these templates and not the tables, so that the roles render only in a version
of this chart that has the record (0.1.144 or later), and only while global.securityLogReads.enabled is true. templates/security-logs-guard.yaml asks for exactly this form.
*/}}
{{- define "krateo-observability.recordOfReads.on" -}}
{{- if not (dig "securityLogReads" "enabled" false (.Values.global | default dict)) }}{{ fail "the roles security_log_reader and security_reads_reader need global.securityLogReads.enabled (docs/security-log-table.md, Switching it on)" }}{{ end }}
{{- end }}
{{- define "krateo-observability.recordOfReads.table" -}}{{ include "krateo-observability.recordOfReads.on" . }}krateo_security.krateo_security_logs{{- end }}
{{- define "krateo-observability.recordOfReads.record" -}}{{ include "krateo-observability.recordOfReads.on" . }}krateo_security.krateo_security_reads{{- end }}
