{{- define "krateo-audit-worm.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-audit-worm.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s" (include "krateo-audit-worm.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-audit-worm.labels" -}}
app.kubernetes.io/name: {{ include "krateo-audit-worm.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: audit-worm
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/*
The lines of this release's own Jobs in otel_logs, as one condition: the service's name, the namespace, a line read from the pod's own log, and a time that has come.
Every Alert of this chart builds on it (tests/alerts-docker.py checks each one), and the README's queries over the log repeat it.
- ScopeName: the node collector reads a pod's log file and leaves the scope empty; a record that was sent to it keeps its sender's scope, and
  only named scopes reach otel_logs.
- krateo.identity.unverified: the node collector's mark for a record whose sender it could not resolve to a pod.
- Five minutes: room for a node whose clock is ahead.
*/}}
{{- define "krateo-audit-worm.ownLines" -}}
{{- $sq := "'" -}}
ServiceName = '{{ include "krateo-audit-worm.name" . | replace $sq "''" }}' AND ResourceAttributes['k8s.namespace.name'] = '{{ .Release.Namespace }}' AND ScopeName = '' AND ResourceAttributes['krateo.identity.unverified'] = '' AND Timestamp <= now() + INTERVAL 300 SECOND
{{- end -}}

{{/* ClickHouse connection env of one job: (dict "root" $ "secret" <the job's Secret> "qt" <query timeout> "optional" <true: the Secret reference may be missing; only the compare says so>). */}}
{{- define "krateo-audit-worm.chEnv" -}}
- name: CH_HOST
  value: {{ .root.Values.clickhouse.host | quote }}
- name: CH_PORT
  value: {{ include "krateo-clickhouse-client.port" .root.Values.clickhouse | quote }}
- name: CH_DB
  value: {{ .root.Values.clickhouse.database | quote }}
- name: CH_CONNECT_TIMEOUT
  value: {{ .root.Values.clickhouse.connectTimeoutSeconds | quote }}
{{- if .qt }}
- name: CH_QUERY_TIMEOUT
  value: {{ .qt | quote }}
{{- end }}
- name: CLICKHOUSE_USER
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.clickhouse.credentialsSecret.name | default .secret | quote }}
      key: {{ .root.Values.clickhouse.credentialsSecret.usernameKey | quote }}
      {{- if .optional }}
      optional: true
      {{- end }}
- name: CLICKHOUSE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .root.Values.clickhouse.credentialsSecret.name | default .secret | quote }}
      key: {{ .root.Values.clickhouse.credentialsSecret.passwordKey | quote }}
      {{- if .optional }}
      optional: true
      {{- end }}
{{- end -}}

{{/*
The row hash: SHA256 over every immutable field of an audit row (maps mapSort'd, so it
is key-order independent). ONE definition, used by the mirroring MV (the ingest-time
witness stored in row_hash) and by the verifier (which recomputes it from the row's
content). Changing it changes every hash: existing deployments keep the MV they have.
*/}}
{{- define "krateo-audit-worm.rowHash" -}}
lower(hex(SHA256(concat(toString(Timestamp), '|', TraceId, '|', SpanId, '|', toString(SeverityText), '|', toString(ServiceName), '|', Body, '|', toString(mapSort(ResourceAttributes)), '|', toString(mapSort(LogAttributes))))))
{{- end -}}

{{/*
The hash of a seal of the second form, from its fields in this order. One definition: the sealer and the verifier render it. Every argument is a SQL expression: seq, start and end
(nanoseconds), count, newest (nanoseconds, 0 with no rows), period (days), segment, prev, and earlier: a digest in the first seal of the second form, '' in every other one.
*/}}
{{- define "krateo-audit-worm.sealHash2" -}}
lower(hex(SHA256(concat('krateo-audit-seal/2', '|', toString({{ .seq }}), '|', toString({{ .start }}), '|', toString({{ .end }}), '|', toString({{ .count }}), '|', toString({{ .newest }}), '|', toString({{ .period }}), '|', {{ .segment }}, '|', {{ .prev }}, '|', {{ .earlier }}))))
{{- end -}}

{{/*
The export's render-time checks. A closed, typed schema cannot say "required when enabled" (no if/then), so the render does: a missing
endpoint, bucket, prefix or key Secret is a failed render, not a Job that fails every night. Called once, from the export CronJob.
*/}}
{{- define "krateo-audit-worm.exportCheck" -}}
{{- $e := .Values.export -}}
{{- if not $e.s3.endpoint }}{{ fail "export.enabled needs export.s3.endpoint" }}{{ end -}}
{{- if not $e.s3.bucket }}{{ fail "export.enabled needs export.s3.bucket" }}{{ end -}}
{{- if not $e.s3.prefix }}{{ fail "export.enabled needs export.s3.prefix (every key lives under it)" }}{{ end -}}
{{- if not (regexMatch "^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$" $e.s3.prefix) }}{{ fail "export.s3.prefix is letters, digits, '.', '_' and '-', in segments separated by single slashes, with no slash at either end" }}{{ end -}}
{{- if and (not $e.credentials.existingSecret.name) (not $e.credentials.externalSecret.enabled) }}{{ fail "export.enabled needs the writer's key pair: export.credentials.existingSecret.name, or export.credentials.externalSecret.enabled" }}{{ end -}}
{{- if and (not $e.credentials.existingSecret.name) $e.credentials.externalSecret.enabled }}
{{- if not $e.credentials.externalSecret.storeRef.name }}{{ fail "export.credentials.externalSecret needs storeRef.name" }}{{ end -}}
{{- if not $e.credentials.externalSecret.accessKeyId.remoteRef.key }}{{ fail "export.credentials.externalSecret needs accessKeyId.remoteRef.key" }}{{ end -}}
{{- if not $e.credentials.externalSecret.secretAccessKey.remoteRef.key }}{{ fail "export.credentials.externalSecret needs secretAccessKey.remoteRef.key" }}{{ end -}}
{{- end }}
{{- /* The longest one store call: the retry time, then one more call that began just before it ended: up to `attempts` attempts of the CLI, each waiting up to 10 s to connect and 300 s for the answer plus the pause, plus 10 s for the CLI's own waits between its attempts (measured at most 2.08 s for three attempts against a stand-in store answering 503 SlowDown, 0.22 s for 503 ServiceUnavailable, ten runs each). Each Job deadline must stay above it. */ -}}
{{- $longest := add ($e.s3.retry.seconds | int64) ($e.s3.retry.pauseSeconds | int64) (mul ($e.s3.retry.attempts | int64) 310) 10 -}}
{{- if le ($e.activeDeadlineSeconds | int64) $longest }}{{ fail (printf "export.activeDeadlineSeconds (%d) must be above the longest store call, %d s (export.s3.retry.seconds + the pause + attempts x 310 s + 10 s)" ($e.activeDeadlineSeconds | int64) $longest) }}{{ end -}}
{{- if le ($e.verify.activeDeadlineSeconds | int64) $longest }}{{ fail (printf "export.verify.activeDeadlineSeconds (%d) must be above the longest store call, %d s (export.s3.retry.seconds + the pause + attempts x 310 s + 10 s)" ($e.verify.activeDeadlineSeconds | int64) $longest) }}{{ end -}}
{{- if and $e.networkPolicy.enabled (or (not $e.networkPolicy.clickhousePeers) (not $e.networkPolicy.egress)) }}{{ fail "export.networkPolicy.enabled needs clickhousePeers and egress (where ClickHouse and the object store are), or set it false: a policy with no entry would block every run" }}{{ end -}}
{{- if and $e.lock.allowShortRetention (eq $e.lock.mode "COMPLIANCE") }}{{ fail "export.lock.allowShortRetention is a test switch and is refused together with mode COMPLIANCE: a short COMPLIANCE lock cannot be undone" }}{{ end -}}
{{- if and $e.lock.enabled (eq $e.lock.mode "COMPLIANCE") (ne (int $e.lock.confirmRetentionDays) (int $e.lock.retentionDays)) }}{{ fail "export.lock.mode COMPLIANCE needs export.lock.confirmRetentionDays equal to export.lock.retentionDays: it cannot be undone, so the number is asked for twice" }}{{ end -}}
{{- if and $e.lock.enabled (lt (int $e.lock.retentionDays) 30) (not $e.lock.allowShortRetention) }}{{ fail "export.lock.retentionDays is below the 30-day floor: a short retention needs export.lock.allowShortRetention (a test switch, refused with COMPLIANCE)" }}{{ end -}}
{{- if and (eq $e.mode "writeOnly") (not $e.verify.enabled) }}{{ fail "export.mode writeOnly needs export.verify.enabled: a day the writer could not read back is never verified without the verifier" }}{{ end -}}
{{- if and (eq $e.mode "writeOnly") (not $e.s3.conditionalWrite) }}{{ fail "export.mode writeOnly needs export.s3.conditionalWrite=true: without the condition a second put silently adds a version" }}{{ end -}}
{{- if $e.verify.enabled }}
{{- if and (not $e.verify.credentials.existingSecret.name) (not $e.verify.credentials.externalSecret.enabled) }}{{ fail "export.verify.enabled needs the reader's key pair: export.verify.credentials.existingSecret.name, or export.verify.credentials.externalSecret.enabled" }}{{ end -}}
{{- if and (not $e.verify.credentials.existingSecret.name) $e.verify.credentials.externalSecret.enabled }}
{{- if not $e.verify.credentials.externalSecret.storeRef.name }}{{ fail "export.verify.credentials.externalSecret needs storeRef.name" }}{{ end -}}
{{- if not $e.verify.credentials.externalSecret.accessKeyId.remoteRef.key }}{{ fail "export.verify.credentials.externalSecret needs accessKeyId.remoteRef.key" }}{{ end -}}
{{- if not $e.verify.credentials.externalSecret.secretAccessKey.remoteRef.key }}{{ fail "export.verify.credentials.externalSecret needs secretAccessKey.remoteRef.key" }}{{ end -}}
{{- end }}
{{- if and $e.credentials.existingSecret.name (eq $e.credentials.existingSecret.name $e.verify.credentials.existingSecret.name) }}{{ fail "export.verify.credentials must name another Secret than the writer's: the reader's key and the writer's are never the same key" }}{{ end -}}
{{- end }}
{{- if $e.signing.enabled }}
{{- $t := .Values.checkpoint.signer.transit }}
{{- if not $t.address }}{{ fail "export.signing.enabled needs checkpoint.signer.transit.address: the export signs with the key service named there" }}{{ end -}}
{{- if not $t.auth.audience }}{{ fail "export.signing.enabled needs checkpoint.signer.transit.auth.audience: a dedicated audience keeps the pod's token from being accepted anywhere else" }}{{ end -}}
{{- if not $e.signing.keyName }}{{ fail "export.signing.enabled needs export.signing.keyName: the ECDSA P-256 key that signs the manifests" }}{{ end -}}
{{- if not $e.signing.role }}{{ fail "export.signing.enabled needs export.signing.role: the role the export pod logs in as" }}{{ end -}}
{{- if eq $e.signing.keyName $t.keyName }}{{ fail "export.signing.keyName is the key that signs the heads: use a second key, so that nobody who can ask the manifest key to sign can have it sign a head" }}{{ end -}}
{{- if not $e.signing.publicKeys }}{{ fail "export.signing.enabled needs export.signing.publicKeys: the pinned public key of every version of the manifest key (the check step trusts those and nothing else)" }}{{ end -}}
{{- range $e.signing.publicKeys }}
{{- if not (and .keyId .pem) }}{{ fail "every export.signing.publicKeys entry needs keyId and pem" }}{{ end -}}
{{- if not (hasPrefix (printf "%s.v" $e.signing.keyName) .keyId) }}{{ fail (printf "export.signing.publicKeys keyId %s is not a version of export.signing.keyName (%s.v<N>)" .keyId $e.signing.keyName) }}{{ end -}}
{{- end }}
{{- end }}
{{- if and .Values.alerts.enabled (ge (int $e.alerting.maxAgeSeconds) (int $e.alerting.logRetentionSeconds)) }}{{ fail "export.alerting.maxAgeSeconds must be below export.alerting.logRetentionSeconds, or the stale alert would fire for ever on a healthy export" }}{{ end -}}
{{- end -}}

{{/* The Secret the reader's (verifier's) key pair is read from. */}}
{{- define "krateo-audit-worm.exportVerifyKeysSecret" -}}
{{- if .Values.export.verify.credentials.existingSecret.name -}}
{{- .Values.export.verify.credentials.existingSecret.name -}}
{{- else -}}
{{- printf "%s-export-verify-s3" (include "krateo-audit-worm.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* The Secret the writer's key pair is read from. */}}
{{- define "krateo-audit-worm.exportKeysSecret" -}}
{{- if .Values.export.credentials.existingSecret.name -}}
{{- .Values.export.credentials.existingSecret.name -}}
{{- else -}}
{{- printf "%s-export-s3" (include "krateo-audit-worm.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* The checkpoint settings every step reads. */}}
{{- define "krateo-audit-worm.cpEnv" -}}
- name: CP_ENABLED
  value: {{ ternary "1" "0" .Values.checkpoint.enabled | quote }}
- name: CP_GRACE_SECONDS
  value: {{ .Values.checkpoint.graceSeconds | quote }}
{{- end -}}

{{/* checkpoint.acknowledgedForks as the scripts read it: "seq:sha256 seq:sha256". The seal and the verify job get the same text. */}}
{{- define "krateo-audit-worm.ackForks" -}}
{{- $acks := list }}
{{- range .Values.checkpoint.acknowledgedForks }}{{ $acks = append $acks (printf "%d:%s" (int .seq) .sha256) }}{{ end }}
{{- join " " $acks }}
{{- end -}}

{{/* The key service connection of one step: (dict "root" $ "role" <the job's role>). No credential: the service-account token is a file. */}}
{{- define "krateo-audit-worm.baoEnv" -}}
{{- $t := .root.Values.checkpoint.signer.transit }}
- name: BAO_ADDR
  value: {{ $t.address | quote }}
- name: BAO_CLIENT_TIMEOUT
  value: {{ printf "%ds" (int .root.Values.checkpoint.signer.timeoutSeconds) | quote }}
- name: KEY_NAME
  value: {{ $t.keyName | quote }}
- name: HEAD_MOUNT
  value: {{ $t.head.mountPath | quote }}
- name: HEAD_PATH
  value: {{ $t.head.path | quote }}
- name: BAO_MOUNT
  value: {{ $t.mountPath | quote }}
- name: BAO_AUTH_MOUNT
  value: {{ $t.auth.mountPath | quote }}
- name: BAO_ROLE
  value: {{ .role | quote }}
- name: JWT_FILE
  value: /var/run/audit-token/token
{{- if $t.namespace }}
- name: BAO_NAMESPACE
  value: {{ $t.namespace | quote }}
{{- end }}
{{- if $t.tls.caConfigMapName }}
- name: BAO_CACERT
  value: /var/run/audit-ca/{{ $t.tls.caKey }}
{{- end }}
{{- if $t.tls.serverName }}
- name: BAO_TLS_SERVER_NAME
  value: {{ $t.tls.serverName | quote }}
{{- end }}
{{- end -}}

{{/* The volumes of a pod with checkpoint steps. (dict "root" $ "token" <bool: mount the service-account token>) */}}
{{- define "krateo-audit-worm.cpVolumes" -}}
- name: work
  emptyDir:
    medium: Memory
    sizeLimit: {{ .root.Values.workVolume.sizeLimit | quote }}
- name: keys
  configMap:
    name: {{ include "krateo-audit-worm.fullname" .root }}-checkpoint-keys
{{- if .token }}
- name: token
  projected:
    sources:
      - serviceAccountToken:
          path: token
          expirationSeconds: 600
          {{- with .root.Values.checkpoint.signer.transit.auth.audience }}
          audience: {{ . | quote }}
          {{- end }}
{{- end }}
{{- with .root.Values.checkpoint.signer.transit.tls.caConfigMapName }}
- name: ca
  configMap:
    name: {{ . | quote }}
{{- end }}
{{- end -}}

{{/* The mounts of a key-service step. */}}
{{- define "krateo-audit-worm.baoMounts" -}}
- name: scripts
  mountPath: /scripts
  readOnly: true
- name: work
  mountPath: /work
- name: token
  mountPath: /var/run/audit-token
  readOnly: true
{{- if .Values.checkpoint.signer.transit.tls.caConfigMapName }}
- name: ca
  mountPath: /var/run/audit-ca
  readOnly: true
{{- end }}
{{- end -}}

{{/* The key service connection of the export's signing step: the service named by checkpoint.signer.transit, with the export's own key and role. No credential: the token is a file. */}}
{{- define "krateo-audit-worm.exportSignEnv" -}}
{{- $t := .Values.checkpoint.signer.transit }}
- name: BAO_ADDR
  value: {{ $t.address | quote }}
- name: BAO_CLIENT_TIMEOUT
  value: {{ printf "%ds" (int .Values.export.signing.timeoutSeconds) | quote }}
- name: KEY_NAME
  value: {{ .Values.export.signing.keyName | quote }}
- name: BAO_MOUNT
  value: {{ $t.mountPath | quote }}
- name: BAO_AUTH_MOUNT
  value: {{ $t.auth.mountPath | quote }}
- name: BAO_ROLE
  value: {{ .Values.export.signing.role | quote }}
- name: JWT_FILE
  value: /var/run/audit-token/token
- name: INSTALLATION_ID
  value: {{ .Values.export.signing.installationId | quote }}
{{- if $t.namespace }}
- name: BAO_NAMESPACE
  value: {{ $t.namespace | quote }}
{{- end }}
{{- if $t.tls.caConfigMapName }}
- name: BAO_CACERT
  value: /var/run/audit-ca/{{ $t.tls.caKey }}
{{- end }}
{{- if $t.tls.serverName }}
- name: BAO_TLS_SERVER_NAME
  value: {{ $t.tls.serverName | quote }}
{{- end }}
{{- end -}}

{{/*
The seal container's settings for the second form of a seal: the number of days (0 = off), the seconds the check before the first one may take (a fifth of the Job's deadline),
and the number in verify.pin.
*/}}
{{- define "krateo-audit-worm.secondFormEnv" -}}
- name: SEAL_PERIOD_DAYS
  value: {{ .Values.seal.periodDays | int64 | quote }}
- name: START_BUDGET
  value: {{ div (int64 .Values.activeDeadlineSeconds) 5 | quote }}
- name: VERIFY_PIN_SEQ
  value: {{ .Values.verify.pin.seq | int64 | quote }}
{{- end -}}
