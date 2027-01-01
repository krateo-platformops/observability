{{/*
A fingerprint of the ClickHouse login this collector reads (the Secret behind its CH_PASSWORD), for a pod annotation, so that a
password the Secret did not hold at the pods' start rolls them. Env from a Secret is read once, at container start.

How it is computed, and why it does not change on every reconcile:
- It is a function of the Secret's uid and the value of the key the CH_PASSWORD entry names (`password` in the chart's own values) only: sha256 of "otel-credentials:", the uid and the value as the API
  serves it, cut to 16 hex characters. Not the resourceVersion, not the other keys, not the rest of the metadata: the observability
  chart generates the password once and keeps it, so the fingerprint is the same on every render until the password changes (a
  rotation) or the Secret is deleted and made again (a new uid: the pods roll once, which is right, the Secret is new).
  The uid is why a password an operator CHOSE is not exposed: the annotation is readable by everyone who can read pods, and a bare
  hash of a short chosen password could be guessed offline. The uid is 122 random bits that a reader of pods does not have (it is
  in the Secret's metadata, not in the pod), so there is nothing to guess against. The value is not the hash ClickHouse's users.d
  holds for any user.
- `lookup` answers nothing in `helm template`, `helm install --dry-run` and a diff without a cluster, and nothing when the Secret
  does not exist yet. The fingerprint is then the constant "unset", so an offline render is stable and byte for byte the same
  every time. A reconcile with a cluster after one without changes the annotation once: the pods roll once, to a fingerprint that
  then stays.
- The Secret AND the key are those of the CH_PASSWORD entry of `extraEnvs` (secretKeyRef), so a values file that points the collector at
  another Secret, or at another key of it, fingerprints that one (a key that is not in the Secret leaves it "unset"); with no such entry (extraEnvs emptied, e.g. a forward-only collector) it is "unset".
- With a CH_SECURITY_PASSWORD entry (config.securityLogs) the same is done for its Secret and key, and the result is appended.
- It is read when THIS chart is rendered. A rotation by the observability chart reaches the pods at the next reconcile of this
  chart (a version or values change, or the installer's resync); until then the old pods keep the old login.
*/}}
{{- define "otel-collector-daemonset.credentialFingerprint" -}}
{{- $out := list -}}
{{- range $var := list "CH_PASSWORD" "CH_SECURITY_PASSWORD" -}}
{{- $name := "" -}}
{{- $key := "password" -}}
{{- range $e := ($.Values.extraEnvs | default list) -}}
{{- if and (eq $e.name $var) $e.valueFrom $e.valueFrom.secretKeyRef -}}
{{- $name = $e.valueFrom.secretKeyRef.name -}}
{{- $key = ($e.valueFrom.secretKeyRef.key | default "password") -}}
{{- end -}}
{{- end -}}
{{- $fp := "unset" -}}
{{- if $name -}}
{{- $s := lookup "v1" "Secret" (include "opentelemetry-collector.namespace" $) $name -}}
{{- if and $s $s.data (hasKey $s.data $key) $s.metadata $s.metadata.uid -}}
{{- $fp = (printf "otel-credentials:%s:%s" $s.metadata.uid (index $s.data $key) | sha256sum | trunc 16) -}}
{{- end -}}
{{- end -}}
{{- if or $name (eq $var "CH_PASSWORD") }}{{ $out = append $out $fp }}{{ end -}}
{{- end -}}
{{- join "-" $out -}}
{{- end }}
