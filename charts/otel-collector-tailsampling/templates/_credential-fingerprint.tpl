{{/*
A fingerprint of the ClickHouse login this collector reads (the Secret behind its CH_PASSWORD), for a pod annotation, so that a
password the Secret did not hold at the pods' start rolls them. Env from a Secret is read once, at container start.

How it is computed, and why it does not change on every reconcile:
- It is a function of the Secret's `password` value only: sha256 of "otel-credentials:" and the value as the API serves it,
  cut to 16 hex characters. Not the resourceVersion, not the other keys, not the metadata: the observability chart generates the
  password once and keeps it, so the fingerprint is the same on every render until the password itself changes (a rotation).
  The value is a hash of a generated 32-character secret, with a prefix of its own; it does not reveal the password and is not
  the hash ClickHouse's users.d holds for any user.
- `lookup` answers nothing in `helm template`, `helm install --dry-run` and a diff without a cluster, and nothing when the Secret
  does not exist yet. The fingerprint is then the constant "unset", so an offline render is stable and byte for byte the same
  every time. A reconcile with a cluster after one without changes the annotation once: the pods roll once, to a fingerprint that
  then stays.
- The Secret is named by the CH_PASSWORD entry of `extraEnvs` (secretKeyRef), so a values file that points the collector at
  another Secret fingerprints that one; with no such entry (extraEnvs emptied, e.g. a forward-only collector) it is "unset".
- It is read when THIS chart is rendered. A rotation by the observability chart reaches the pods at the next reconcile of this
  chart (a version or values change, or the installer's resync); until then the old pods keep the old login.
*/}}
{{- define "otel-collector-tailsampling.credentialFingerprint" -}}
{{- $name := "" -}}
{{- range $e := (.Values.extraEnvs | default list) -}}
{{- if and (eq $e.name "CH_PASSWORD") $e.valueFrom $e.valueFrom.secretKeyRef -}}
{{- $name = $e.valueFrom.secretKeyRef.name -}}
{{- end -}}
{{- end -}}
{{- $fp := "unset" -}}
{{- if $name -}}
{{- $s := lookup "v1" "Secret" (include "opentelemetry-collector.namespace" .) $name -}}
{{- if and $s $s.data (hasKey $s.data "password") -}}
{{- $fp = (printf "otel-credentials:%s" (index $s.data "password") | sha256sum | trunc 16) -}}
{{- end -}}
{{- end -}}
{{- $fp -}}
{{- end }}
