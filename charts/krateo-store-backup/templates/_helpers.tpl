{{- define "krateo-store-backup.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "krateo-store-backup.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- include "krateo-store-backup.name" . | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "krateo-store-backup.labels" -}}
app.kubernetes.io/name: {{ include "krateo-store-backup.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: krateo-observability-stack
app.kubernetes.io/component: store-backup
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* "26h" -> 93600. Only m, h and d, as the schema's pattern allows. */}}
{{- define "krateo-store-backup.seconds" -}}
{{- $s := toString . -}}
{{- if not (regexMatch "^[1-9][0-9]*[mhd]$" $s) -}}
{{- fail (printf "krateo-store-backup: %q is not a duration (a whole number and one of m, h, d, e.g. 26h)" $s) -}}
{{- end -}}
{{- $n := int (regexFind "^[0-9]+" $s) -}}
{{- $u := regexFind "[mhd]$" $s -}}
{{- if eq $u "m" }}{{ mul $n 60 }}{{ else if eq $u "h" }}{{ mul $n 3600 }}{{ else }}{{ mul $n 86400 }}{{ end -}}
{{- end -}}

{{/*
One set, resolved and checked: (dict "root" $ "set" <the set>) -> JSON. Every refusal is here, once. The schema holds no
conditional and no nested `required` (a custom resource built from it is sparse), so what a set must have is said here.
*/}}
{{- define "krateo-store-backup.set" -}}
{{- $root := .root -}}
{{- $set := .set -}}
{{- $name := $set.name | default "" -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,30}[a-z0-9])?$" $name) -}}
{{- fail (printf "krateo-store-backup: a set needs a name of lowercase letters, digits and '-' (at most 32 characters); got %q" $name) -}}
{{- end -}}
{{- $dbs := $set.databases | default list -}}
{{- $tbs := $set.tables | default list -}}
{{- if not (or $dbs $tbs) -}}
{{- fail (printf "krateo-store-backup: set %q has neither databases nor tables: nothing to back up" $name) -}}
{{- end -}}
{{- range $d := $dbs }}{{ if not (regexMatch "^[A-Za-z0-9_]+$" (toString $d)) }}{{ fail (printf "krateo-store-backup: set %q: database %q is not a plain name" $name $d) }}{{ end }}{{ end -}}
{{- $ex := $set.exceptTables | default list -}}
{{- range $x := $ex }}{{ if not (regexMatch "^[A-Za-z0-9_]+[.][A-Za-z0-9_]+$" (toString $x)) }}{{ fail (printf "krateo-store-backup: set %q: exceptTables entry %q is not database.table" $name $x) }}{{ end }}{{ if not (has (index (splitList "." (toString $x)) 0) $dbs) }}{{ fail (printf "krateo-store-backup: set %q: exceptTables entry %q is not in one of the set's databases (it leaves a table out of a whole database)" $name $x) }}{{ end }}{{ end -}}
{{- $exdbs := list -}}{{- range $x := $ex }}{{ $exdbs = append $exdbs (index (splitList "." (toString $x)) 0) }}{{ end -}}
{{- if gt (len ($exdbs | uniq)) 1 -}}
{{- fail (printf "krateo-store-backup: set %q: exceptTables names tables of more than one database; ClickHouse reads a second database after an EXCEPT TABLES list as one more table of the list, so use one set per database" $name) -}}
{{- end -}}
{{- range $t := $tbs }}{{ if not (regexMatch "^[A-Za-z0-9_]+[.][A-Za-z0-9_]+$" (toString $t)) }}{{ fail (printf "krateo-store-backup: set %q: table %q is not database.table" $name $t) }}{{ end }}{{ end -}}
{{- if not $set.schedule -}}
{{- fail (printf "krateo-store-backup: set %q has no schedule" $name) -}}
{{- end -}}
{{- if not (and $set.retentionDays (ge (int $set.retentionDays) 1)) -}}
{{- fail (printf "krateo-store-backup: set %q has no retentionDays (at least 1): a chain is pruned only when its newest backup is older than it, so it has to be chosen" $name) -}}
{{- end -}}
{{- $mode := $set.mode | default "full" -}}
{{- if not (has $mode (list "full" "incremental" "frequent")) -}}
{{- fail (printf "krateo-store-backup: set %q: mode %q is not full, incremental or frequent" $name $mode) -}}
{{- end -}}
{{- $so := $set.s3 | default dict -}}
{{- $endpoint := $so.endpoint | default $root.Values.s3.endpoint -}}
{{- $bucket := $so.bucket | default $root.Values.s3.bucket -}}
{{- $prefix := (hasKey $so "prefix" | ternary $so.prefix $root.Values.s3.prefix) | default "" | trimAll "/" -}}
{{- $region := $so.region | default $root.Values.s3.region | default "" -}}
{{- $pathStyle := (hasKey $so "pathStyle" | ternary $so.pathStyle $root.Values.s3.pathStyle) -}}
{{- if not (regexMatch "^https?://[^/ ]+$" (toString $endpoint)) -}}
{{- fail (printf "krateo-store-backup: set %q has no object-store endpoint (s3.endpoint, or the set's own s3.endpoint): scheme and host, e.g. https://s3.example.net" $name) -}}
{{- end -}}
{{- if not $bucket -}}
{{- fail (printf "krateo-store-backup: set %q has no bucket (s3.bucket, or the set's own s3.bucket)" $name) -}}
{{- end -}}
{{- if and (not $pathStyle) (not (regexMatch "^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$" (toString $bucket))) -}}
{{- fail (printf "krateo-store-backup: set %q: with pathStyle false the bucket %q must be a DNS label (lowercase letters, digits and '-', 3 to 63 characters, no dot): the AWS CLI falls back to path style for any other name while ClickHouse keeps the bucket in the host name, so the two would address different objects" $name $bucket) -}}
{{- end -}}
{{- $deadline := int $root.Values.activeDeadlineSeconds -}}
{{- if or (ge (mul 2 (int $root.Values.clickhouse.queryTimeoutSeconds)) $deadline) (ge (mul 2 (int $root.Values.clickhouse.connectTimeoutSeconds)) $deadline) -}}
{{- fail (printf "krateo-store-backup: clickhouse.queryTimeoutSeconds (%d) and clickhouse.connectTimeoutSeconds (%d): twice each must stay below activeDeadlineSeconds (%d), so one ClickHouse call that hangs still leaves the run time to write its failed line" (int $root.Values.clickhouse.queryTimeoutSeconds) (int $root.Values.clickhouse.connectTimeoutSeconds) $deadline) -}}
{{- end -}}
{{- $bt := int ($set.backupTimeoutSeconds | default $root.Values.backupTimeoutSeconds) -}}
{{- if eq $bt 0 -}}{{- $bt = sub $deadline 1800 | int -}}{{- end -}}
{{- if or (lt $bt 60) (gt $bt (sub $deadline 900)) -}}
{{- fail (printf "krateo-store-backup: set %q: backupTimeoutSeconds %d must be at least 60 and at least 900 s below activeDeadlineSeconds (%d): past the deadline the pod is killed with no failed line" $name $bt $deadline) -}}
{{- end -}}
{{- /* The longest one call of the CLI: the retry time and the pause, then one more call begun just before it ended: maxAttempts attempts of read + connect timeout each plus 10 s for the CLI's own waits between its attempts (measured at most 2.08 s for three attempts against 503 SlowDown, 0.22 s against 503 ServiceUnavailable, ten runs each). The 900 s between backupTimeoutSeconds and the deadline must cover it. */ -}}
{{- $r := $root.Values.s3.retry -}}
{{- $longest := add ($r.seconds | int64) ($r.pauseSeconds | int64) (mul ($r.maxAttempts | int64) (add ($r.readTimeoutSeconds | int64) ($r.connectTimeoutSeconds | int64))) 10 -}}
{{- if ge $longest 900 -}}
{{- fail (printf "krateo-store-backup: s3.retry allows one store call to take %d s (seconds + pauseSeconds + maxAttempts x (readTimeoutSeconds + connectTimeoutSeconds)); it must stay below 900 s, the room kept before activeDeadlineSeconds" $longest) -}}
{{- end -}}
{{- $maxAge := include "krateo-store-backup.seconds" ($set.maxAge | default $root.Values.alerting.maxAge) | int -}}
{{- $logKeep := include "krateo-store-backup.seconds" $root.Values.alerting.logRetention | int -}}
{{- if and $root.Values.alerting.enabled (not ($set.suspend | default false)) (ge $maxAge $logKeep) -}}
{{- fail (printf "krateo-store-backup: set %q: maxAge (%d s) is not shorter than the log retention alerting.logRetention (%d s): the stale alert looks back maxAge in otel_logs, finds nothing and fires on a healthy set. Shorten maxAge, or set alerting.logRetention to the real TTL, or alerting.enabled=false" $name $maxAge $logKeep) -}}
{{- end -}}
{{- $dc := list -}}
{{- range $tbl, $col := ($set.dayColumns | default dict) -}}
{{- if not (regexMatch "^[A-Za-z0-9_]+[.][A-Za-z0-9_]+$" (toString $tbl)) -}}{{- fail (printf "krateo-store-backup: set %q: dayColumns key %q is not database.table" $name $tbl) -}}{{- end -}}
{{- if not (regexMatch "^[A-Za-z0-9_]+$" (toString $col)) -}}{{- fail (printf "krateo-store-backup: set %q: dayColumns column %q is not a plain name" $name $col) -}}{{- end -}}
{{- $dc = append $dc (printf "%s=%s" $tbl $col) -}}
{{- end -}}
{{- /* Credentials: the set's own block, else the chart's; an existing Secret, else an ExternalSecret this chart renders. */ -}}
{{- $sc := $set.credentials | default dict -}}
{{- $cred := dict "secret" "" "accessKeyIdKey" "accessKeyId" "secretAccessKeyKey" "secretAccessKey" "external" "" -}}
{{- $fn := include "krateo-store-backup.fullname" $root -}}
{{- $sce := ($sc.existingSecret | default dict) -}}
{{- $sck := ($sc.externalSecret | default dict) -}}
{{- $rce := $root.Values.credentials.existingSecret -}}
{{- $rck := $root.Values.credentials.externalSecret -}}
{{- if $sce.name -}}
{{- $_ := set $cred "secret" $sce.name -}}{{- $_ := set $cred "accessKeyIdKey" ($sce.accessKeyIdKey | default "accessKeyId") -}}{{- $_ := set $cred "secretAccessKeyKey" ($sce.secretAccessKeyKey | default "secretAccessKey") -}}
{{- else if $sck.enabled -}}
{{- $_ := set $cred "secret" (printf "%s-%s-s3" $fn $name) -}}{{- $_ := set $cred "external" "set" -}}
{{- else if and (not $sc) $rce.name -}}
{{- $_ := set $cred "secret" $rce.name -}}{{- $_ := set $cred "accessKeyIdKey" ($rce.accessKeyIdKey | default "accessKeyId") -}}{{- $_ := set $cred "secretAccessKeyKey" ($rce.secretAccessKeyKey | default "secretAccessKey") -}}
{{- else if and (not $sc) $rck.enabled -}}
{{- $_ := set $cred "secret" (printf "%s-s3" $fn) -}}{{- $_ := set $cred "external" "chart" -}}
{{- end -}}
{{- if not $cred.secret -}}
{{- fail (printf "krateo-store-backup: set %q has no object-store credentials: name an existing Secret (credentials.existingSecret.name) or enable credentials.externalSecret, at the chart or on the set" $name) -}}
{{- end -}}
{{- if $cred.external -}}
{{- $ext := ternary $sck $rck (eq $cred.external "set") -}}
{{- if not (and (($ext.storeRef | default dict).name) ((($ext.accessKeyId | default dict).remoteRef | default dict).key) ((($ext.secretAccessKey | default dict).remoteRef | default dict).key)) -}}
{{- fail (printf "krateo-store-backup: set %q: an ExternalSecret needs storeRef.name, accessKeyId.remoteRef.key and secretAccessKey.remoteRef.key" $name) -}}
{{- end -}}
{{- end -}}
{{- dict "name" $name "databases" $dbs "tables" $tbs "exceptTables" $ex "schedule" $set.schedule "mode" $mode
    "fullEverySeconds" (include "krateo-store-backup.seconds" ($set.fullEvery | default $root.Values.fullEvery) | int)
    "retentionDays" (int $set.retentionDays) "suspend" ($set.suspend | default false)
    "maxAgeSeconds" $maxAge "dayColumns" (join "," (sortAlpha $dc)) "finalCountMaxRows" (int (hasKey $set "finalCountMaxRows" | ternary $set.finalCountMaxRows $root.Values.counts.finalMaxRows)) "backupTimeoutSeconds" $bt
    "endpoint" ($endpoint | trimSuffix "/") "bucket" $bucket "prefix" $prefix "region" $region "pathStyle" $pathStyle
    "credSecret" $cred.secret "accessKeyIdKey" $cred.accessKeyIdKey "secretAccessKeyKey" $cred.secretAccessKeyKey
    "credExternal" $cred.external "copiesConfirmedAt" ($set.copiesConfirmedAt | default "") | toJson -}}
{{- end -}}

{{/*
A set with `mode: frequent`, resolved: (dict "root" $ "set" <the set>) -> JSON, the shape of krateo-store-backup.set plus the fields only such a set has.
It backs up what its base set (frequent.baseSet, an ordinary set of this chart) backs up, to the same store with the same key pair, every run an incremental on
the newest good backup of the base set. So what the base set already says is taken from there and refused here.
*/}}
{{- define "krateo-store-backup.frequentSet" -}}
{{- $root := .root -}}
{{- $set := .set -}}
{{- $name := $set.name | default "" -}}
{{- $f := $set.frequent | default dict -}}
{{- $base := dict -}}
{{- range $o := $root.Values.sets -}}{{- if and $f.baseSet (eq ($o.name | default "") $f.baseSet) -}}{{- $base = $o -}}{{- end -}}{{- end -}}
{{- if or (not $base) (eq ($base.mode | default "full") "frequent") -}}
{{- fail (printf "krateo-store-backup: set %q: mode frequent needs frequent.baseSet, the name of a set with mode full or incremental; got %q" $name ($f.baseSet | default "")) -}}
{{- end -}}
{{- range $k := list "databases" "tables" "exceptTables" "credentials" "fullEvery" "backupTimeoutSeconds" "finalCountMaxRows" "dayColumns" -}}
{{- if hasKey $set $k -}}{{- fail (printf "krateo-store-backup: set %q: %s is not for a set with mode frequent: it takes tables, store and key pair from its base set %q, and its limits from `frequent`" $name $k $f.baseSet) -}}{{- end -}}
{{- end -}}
{{- $so := $set.s3 | default dict -}}
{{- range $k := list "endpoint" "region" "pathStyle" -}}
{{- if hasKey $so $k -}}{{- fail (printf "krateo-store-backup: set %q: s3.%s is not for a set with mode frequent: only bucket and prefix may differ from its base set %q" $name $k $f.baseSet) -}}{{- end -}}
{{- end -}}
{{- $b := include "krateo-store-backup.set" (dict "root" $root "set" $base) | fromJson -}}
{{- $run := int ($f.runSeconds | default 240) -}}
{{- $copy := int ($f.backupSeconds | default 120) -}}
{{- $wait := int ($f.waitSeconds | default 45) -}}
{{- /* Minute schedules only: the gap between two runs must be known, because a run that is longer than it makes the next one drop out. */ -}}
{{- $sched := $set.schedule | default "" | toString -}}
{{- if not (regexMatch "^([0-9]+-59|[*])/[0-9]+ [*] [*] [*] [*]$" $sched) -}}
{{- fail (printf "krateo-store-backup: set %q: with mode frequent the schedule is written <first minute>-59/<minutes> * * * * (for example 1-59/5 * * * *); got %q" $name $sched) -}}
{{- end -}}
{{- $step := int (regexFind "[0-9]+$" (index (splitList " " $sched) 0)) -}}
{{- if or (lt $step 2) (gt $step 30) (ne (mod 60 $step) 0) -}}
{{- fail (printf "krateo-store-backup: set %q: the minutes between two runs (%d) must divide 60 and be from 2 to 30" $name $step) -}}
{{- end -}}
{{- if gt (add $run 30) (mul $step 60) -}}
{{- fail (printf "krateo-store-backup: set %q: frequent.runSeconds %d and the 30 s a pod has to end do not fit into the %d minutes between two runs" $name $run $step) -}}
{{- end -}}
{{- if gt (add $copy $wait 60) $run -}}
{{- fail (printf "krateo-store-backup: set %q: frequent.backupSeconds %d + frequent.waitSeconds %d + 60 s for the other steps must fit into frequent.runSeconds %d" $name $copy $wait $run) -}}
{{- end -}}
{{- if lt (int $b.retentionDays) (add (int ($set.retentionDays | default 0)) 2) -}}
{{- fail (printf "krateo-store-backup: set %q: its copies can only be restored while the backup they build on exists, so the base set %q needs retentionDays of at least %d" $name $f.baseSet (add (int ($set.retentionDays | default 0)) 2)) -}}
{{- end -}}
{{- if not (regexMatch "^[0-9]+ [*](/[1-3])? [*] [*] [*]$" ($f.cleanupSchedule | default "23 * * * *")) -}}
{{- fail (printf "krateo-store-backup: set %q: frequent.cleanupSchedule is written <minute> * * * * or <minute> */2 * * * (at most every 3 hours: its alert looks back 6); got %q" $name $f.cleanupSchedule) -}}
{{- end -}}
{{- if gt (len (printf "%s-%s-cleanup" (include "krateo-store-backup.fullname" $root) $name)) 52 -}}
{{- fail (printf "krateo-store-backup: set %q: the name of its clean-up CronJob would be longer than 52 characters: use a shorter set name" $name) -}}
{{- end -}}
{{- $s3 := dict "endpoint" $b.endpoint "bucket" ($so.bucket | default $b.bucket) "prefix" (hasKey $so "prefix" | ternary $so.prefix $b.prefix) "region" $b.region "pathStyle" $b.pathStyle -}}
{{- $plain := dict "name" $name "databases" $b.databases "tables" $b.tables "exceptTables" $b.exceptTables "schedule" $sched "mode" "frequent"
    "retentionDays" $set.retentionDays "maxAge" ($set.maxAge | default "12m") "copiesConfirmedAt" ($set.copiesConfirmedAt | default "") "suspend" ($set.suspend | default false) "backupTimeoutSeconds" $copy "s3" $s3
    "credentials" (dict "existingSecret" (dict "name" $b.credSecret "accessKeyIdKey" $b.accessKeyIdKey "secretAccessKeyKey" $b.secretAccessKeyKey)) -}}
{{- $r := include "krateo-store-backup.set" (dict "root" $root "set" $plain) | fromJson -}}
{{- $basePath := $b.name -}}{{- if $b.prefix -}}{{- $basePath = printf "%s/%s" $b.prefix $b.name -}}{{- end -}}
{{- $extra := dict "deadline" $run "waitSeconds" $wait "alertInterval" ($f.alertInterval | default "5m") "cleanupSchedule" ($f.cleanupSchedule | default "23 * * * *")
    "cleanupSeconds" (int ($f.cleanupSeconds | default 1200)) "baseSet" $b.name "baseBucket" $b.bucket "basePath" $basePath -}}
{{- mergeOverwrite $r $extra | toJson -}}
{{- end -}}

{{/* Every set, resolved, and the checks over the list (a name is used once). -> JSON list. */}}
{{- define "krateo-store-backup.sets" -}}
{{- $out := list -}}
{{- $seen := dict -}}
{{- range $set := .Values.sets -}}
{{- $r := dict -}}
{{- if eq ($set.mode | default "full") "frequent" -}}
{{- $r = include "krateo-store-backup.frequentSet" (dict "root" $ "set" $set) | fromJson -}}
{{- else -}}
{{- if $set.frequent -}}{{- fail (printf "krateo-store-backup: set %q has a `frequent` block but not mode frequent" ($set.name | default "")) -}}{{- end -}}
{{- $r = include "krateo-store-backup.set" (dict "root" $ "set" $set) | fromJson -}}
{{- end -}}
{{- if hasKey $seen $r.name -}}{{- fail (printf "krateo-store-backup: set %q is listed twice" $r.name) -}}{{- end -}}
{{- $_ := set $seen $r.name true -}}
{{- $out = append $out $r -}}
{{- end -}}
{{- if and $out .Values.networkPolicy.enabled (not (and .Values.networkPolicy.clickhousePeers .Values.networkPolicy.egress)) -}}
{{- fail "krateo-store-backup: networkPolicy.enabled with sets needs networkPolicy.clickhousePeers (where ClickHouse is) and networkPolicy.egress (where the object store is); without them the policy would block every backup. Set networkPolicy.enabled=false to render none." -}}
{{- end -}}
{{- range $i, $e := .Values.networkPolicy.egress -}}
{{- if not (and (kindIs "map" $e) $e.cidr (kindIs "slice" $e.ports) $e.ports) -}}
{{- fail (printf "krateo-store-backup: networkPolicy.egress[%d] needs a cidr and a non-empty list of ports" $i) -}}
{{- end -}}
{{- end -}}
{{- if and $out (not .Values.clickhouse.credentialsSecret.name) -}}
{{- fail "krateo-store-backup: clickhouse.credentialsSecret.name is empty: name the Secret that holds the backup user's password" -}}
{{- end -}}
{{- $out | toJson -}}
{{- end -}}

{{/* The set's settings as the stages' environment: (dict "root" $ "s" <resolved set>). Nothing secret. */}}
{{- define "krateo-store-backup.env" -}}
- {name: WORK, value: /work}
- {name: HOME, value: /work}
- name: SET_NAME
  value: {{ .s.name | quote }}
- name: DATABASES
  value: {{ join "," .s.databases | quote }}
- name: TABLES
  value: {{ join "," .s.tables | quote }}
- name: EXCEPT_TABLES
  value: {{ join "," .s.exceptTables | quote }}
- name: MODE
  value: {{ .s.mode | quote }}
- name: FULL_EVERY_SECONDS
  value: {{ .s.fullEverySeconds | quote }}
- name: RETENTION_DAYS
  value: {{ .s.retentionDays | quote }}
- name: S3_ENDPOINT
  value: {{ .s.endpoint | quote }}
- name: S3_BUCKET
  value: {{ .s.bucket | quote }}
- name: S3_PREFIX
  value: {{ .s.prefix | quote }}
- name: S3_REGION
  value: {{ .s.region | quote }}
- name: S3_PATH_STYLE
  value: {{ .s.pathStyle | quote }}
{{- /* A frequent run is short and the next one follows: one store call of it takes 58 s at most (15 + 3 + 2 x (10 + 5) + 10), whatever s3.retry says. */}}
{{- $retry := eq .s.mode "frequent" | ternary (dict "seconds" 15 "pauseSeconds" 3 "maxAttempts" 2 "readTimeoutSeconds" 10 "connectTimeoutSeconds" 5) .root.Values.s3.retry }}
- name: AWS_MAX_ATTEMPTS
  value: {{ $retry.maxAttempts | int64 | quote }}
- name: STORE_RETRY_SECONDS
  value: {{ $retry.seconds | int64 | quote }}
- name: STORE_RETRY_PAUSE
  value: {{ $retry.pauseSeconds | int64 | quote }}
- name: S3_READ_TIMEOUT
  value: {{ $retry.readTimeoutSeconds | int64 | quote }}
- name: S3_CONNECT_TIMEOUT
  value: {{ $retry.connectTimeoutSeconds | int64 | quote }}
- name: BACKUP_TIMEOUT_SECONDS
  value: {{ .s.backupTimeoutSeconds | quote }}
- name: COUNT_MAX_SECONDS
  value: {{ .root.Values.counts.maxSeconds | int64 | quote }}
- name: COUNT_MAX_MEMORY
  value: {{ .root.Values.counts.maxMemoryBytes | int64 | quote }}
- name: FINAL_MAX_ROWS
  value: {{ .s.finalCountMaxRows | int64 | quote }}
- name: DAY_COLUMNS
  value: {{ .s.dayColumns | quote }}
- name: POLL_SECONDS
  value: {{ eq .s.mode "frequent" | ternary 2 .root.Values.pollSeconds | quote }}
{{- if eq .s.mode "frequent" }}
- name: BASE_SET
  value: {{ .s.baseSet | quote }}
- name: BASE_BUCKET
  value: {{ .s.baseBucket | quote }}
- name: BASE_SETP
  value: {{ .s.basePath | quote }}
- name: WAIT_SECONDS
  value: {{ .s.waitSeconds | int64 | quote }}
- name: CLEANUP_SECONDS
  value: {{ .s.cleanupSeconds | int64 | quote }}
{{- end }}
{{- end -}}

{{/* The object-store key pair, from the Secret the set resolved to (the CLI and ClickHouse both read it from the environment). */}}
{{- define "krateo-store-backup.keysEnv" -}}
- name: AWS_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ .s.credSecret | quote }}
      key: {{ .s.accessKeyIdKey | quote }}
- name: AWS_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .s.credSecret | quote }}
      key: {{ .s.secretAccessKeyKey | quote }}
{{- end -}}

{{- define "krateo-store-backup.mounts" -}}
- name: scripts
  mountPath: /scripts
  readOnly: true
- name: work
  mountPath: /work
{{- end -}}
