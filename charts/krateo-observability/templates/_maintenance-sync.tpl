{{- /*
  The names of the maintenance-window sync (templates/maintenance-sync.yaml).

  maintenanceSyncName: its ServiceAccount, ClusterRole, ClusterRoleBinding and ConfigMap, <namespace>-<release>-maintenance-sync. The two cluster-scoped ones
  need the namespace in the name, so that two releases in one cluster do not share them. Kubernetes takes 253 characters for these kinds.
*/}}
{{- define "krateo-observability.maintenanceSyncName" -}}
{{- printf "%s-%s-maintenance-sync" .Release.Namespace .Release.Name -}}
{{- end -}}

{{- /*
  maintenanceSyncCronJobName: its CronJob, <release>-maintenance-sync (0.1.138). Kubernetes takes at most 52 characters for the name of a CronJob: it adds 11 for the
  name of each Job. The object lies in the release's namespace, so the namespace is not in its name and a long one does not matter. A release name of more than 35
  characters is refused here, at render, with what fits. Used by the sync and by sre-kubernetes-events-missing, which reads the events of its Jobs.
*/}}
{{- define "krateo-observability.maintenanceSyncCronJobName" -}}
{{- $name := printf "%s-maintenance-sync" .Release.Name -}}
{{- if gt (len $name) 52 -}}
{{- fail (printf "maintenanceSync: its CronJob would be named %q (%d characters), and Kubernetes takes at most 52 for a CronJob. The name is <release>-maintenance-sync. Install the chart under a release name of at most %d characters, or set maintenanceSync.enabled=false, which renders no sync." $name (len $name) (sub 52 (len "-maintenance-sync"))) -}}
{{- end -}}
{{- $name -}}
{{- end -}}

{{- /*
  "true" where the sync's Job starts at least every 10 minutes: it renders (ClickHouse, the schema applier and maintenanceSync are on) and its schedule is
  every minute or, in cron's step form, every N minutes with N up to 10. Only then does its event come often enough for a window of 30 minutes to hold two of them.
*/}}
{{- define "krateo-observability.maintenanceSyncIsSteady" -}}
{{- if and .Values.clickstack.clickhouse.enabled .Values.schemaApplier.enabled .Values.maintenanceSync.enabled (regexMatch "^\\*(/([1-9]|10))?( \\*){4}$" .Values.maintenanceSync.schedule) -}}true{{- end -}}
{{- end -}}
