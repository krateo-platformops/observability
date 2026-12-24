# One line per CloudNativePG Cluster: is its newest good backup recent enough? Pure function of its inputs, run by check.sh as
#   jq -nc -f evaluate.jq --slurpfile clusters <list> --slurpfile stores <list> --argjson cfg <config> --argjson now <epoch seconds>
# Output: one flat JSON object per Cluster, in the order of the list, nothing else. A missing or unreadable value is never "ok".
#
# Where the newest good backup is read from (what the maker's code writes, checked in plugin-barman-cloud v0.16.0):
#   source plugin    the ObjectStore the Cluster's barman-cloud plugin names (parameter barmanObjectName, same namespace), key
#                    status.serverRecoveryWindow[serverName] (parameter serverName, else the Cluster's own name):
#                    lastSuccessfulBackupTime, lastFailedBackupTime. The Cluster's own status.lastSuccessfulBackup is NOT read for
#                    these: CloudNativePG documents it as "not set for backup plugins", so it would read as "never" forever.
#   source in_tree   spec.backup.barmanObjectStore (the built-in way): the Cluster's own status.lastSuccessfulBackup / lastFailedBackup.
#   source none      neither: not_configured.
# Results: ok | stale | never | last_failed | archiving_failed | not_configured | unknown | young | excluded.
# unknown carries a detail: object_store_not_found, no_object_store_name, time_unreadable, time_in_future (a success more than an hour
# ahead of the clock), archiving_not_reported (the Cluster does not report the ContinuousArchiving condition, after the grace period).
# archiving_time_unreadable (the ContinuousArchiving condition is False but its lastTransitionTime does not parse, on a database that is still
# young: the failure cannot be measured, and a failure that cannot be measured is never hidden behind "young").
# Failing WAL archiving and the grace period: archiving that has been failing for longer than archivingGraceMinutes (default 60) is archiving_failed
# EVEN IF the database is still "young" or has no backup at all ("never" is a symptom, archiving_failed names the cause and what to look at first).
# The failing time runs from the condition's lastTransitionTime, or from the Cluster's creation if that is later or missing. A Cluster that does
# not report the condition at all is unknown (archiving_not_reported) once it is older than archivingGraceMinutes, young or not.
# CloudNativePG's Cluster status holds no "last archived WAL" time (only this condition; the time lives in pg_stat_archiver and in metrics, which this
# check does not read), so the line cannot carry one: archiving_since (the condition's change time) is what it can say.
# Everything except ok, young and excluded is bad (check.sh counts them).

# RFC 3339 time -> epoch seconds; null stays null; text that does not parse is "bad" (and becomes result unknown, never ok).
def ts: if . == null or . == "" then null
        elif type != "string" then "bad"
        else (sub("\\.[0-9]+Z$"; "Z") | try fromdateiso8601 catch "bad") end;
def known: type == "number";
def clean: with_entries(select(.value != null));

($cfg.maxAgeHours) as $default
| (if ($cfg.graceHours // null) == null then $default else $cfg.graceHours end) as $grace
| (if ($cfg.archivingGraceMinutes // null) == null then 60 else $cfg.archivingGraceMinutes end) as $archGrace
| ($clusters[0].items // []) as $items
| ($stores[0].items // []) as $objectstores
| $items[]
| . as $cl
| ($cl.metadata.namespace) as $ns
| ($cl.metadata.name) as $name
| (first($cfg.exclude[]? | select(.namespace == $ns and .cluster == $name)) // null) as $excluded
| (first($cfg.overrides[]? | select(.namespace == $ns and .cluster == $name)) // null) as $override
| (if $override then $override.maxAgeHours else $default end) as $limit
| ($cl.metadata.creationTimestamp | ts) as $created
| (if ($created | known) then $created + $grace * 3600 else null end) as $graceEnd
| (($graceEnd != null) and ($now < $graceEnd)) as $young
| ((($cl.spec.plugins // []) | map(select(.name == "barman-cloud.cloudnative-pg.io" and (.enabled != false))) | first) // null) as $plugin
| ($cl.spec.backup.barmanObjectStore // null) as $intree
| (if $plugin != null then "plugin" elif $intree != null then "in_tree" else "none" end) as $source
# the two times and, when the data could not be reached, why
| (if $source == "plugin" then
    (($plugin.parameters.barmanObjectName // "") as $on
     | (($plugin.parameters.serverName // "") | if . == "" then $name else . end) as $server
     | if $on == "" then {err: "no_object_store_name"}
       else (first($objectstores[] | select(.metadata.namespace == $ns and .metadata.name == $on)) // null) as $store
         | if $store == null then {err: "object_store_not_found"}
           else ($store.status.serverRecoveryWindow[$server] // {}) as $w
             | {succ: ($w.lastSuccessfulBackupTime | ts), fail: ($w.lastFailedBackupTime | ts)} end end)
  elif $source == "in_tree" then
    {succ: ($cl.status.lastSuccessfulBackup | ts), fail: ($cl.status.lastFailedBackup | ts)}
  else {} end) as $t
| (($cl.status.conditions // []) | map(select(.type == "ContinuousArchiving")) | first // null) as $arch
# ok | failed | not_reported. A Cluster that does not report the condition at all is not "archiving": missing is never fine.
| (if $arch == null then "not_reported" elif $arch.status == "True" then "ok" else "failed" end) as $archiving
| ($t.succ) as $succ | ($t.fail) as $fail
# when the archiving began to fail: the condition's lastTransitionTime, or the Cluster's creation if that is later or the time is missing; "bad" if unreadable
| ($arch.lastTransitionTime | ts) as $lt
| (if $archiving != "failed" then null
   elif $lt == "bad" then "bad"
   elif ($lt | known) then (if ($created | known) and $created > $lt then $created else $lt end)
   elif ($created | known) then $created
   else null end) as $since
| (($since | known) and (($now - $since) > ($archGrace * 60))) as $archLong
| ($archiving == "not_reported" and (($created | known | not) or ($now > ($created + $archGrace * 60)))) as $notReportedLong
| (if $excluded != null then {result: "excluded"}
   elif $source == "none" then (if $young then {result: "young"} else {result: "not_configured"} end)
   elif $t.err != null then {result: "unknown", detail: $t.err}
   elif ($succ == "bad" or $fail == "bad") then {result: "unknown", detail: "time_unreadable"}
   elif ($succ | known) and $succ > ($now + 3600) then {result: "unknown", detail: "time_in_future"}
   elif $succ == null then
     (if $archiving == "failed" and $archLong then {result: "archiving_failed"}
      elif $young and $archiving == "failed" and (($since | known) | not) then {result: "unknown", detail: "archiving_time_unreadable"}
      elif $young and $notReportedLong then {result: "unknown", detail: "archiving_not_reported"}
      elif $young then {result: "young"}
      else {result: "never"} end)
   elif ($now - $succ) > ($limit * 3600) then {result: "stale"}
   elif $archiving == "failed" then {result: "archiving_failed"}
   elif $notReportedLong then {result: "unknown", detail: "archiving_not_reported"}
   elif ($fail != null and $fail > $succ) then {result: "last_failed"}
   else {result: "ok"} end) as $r
| {
    event: "krateo.postgres.backup.check",
    namespace: $ns,
    cluster: $name,
    source: $source,
    result: $r.result,
    limit_hours: $limit,
    age_hours: (if ($succ | known) then (([((($now - $succ) / 360 | floor) / 10), 0] | max)) else null end),
    archiving: $archiving,
    archiving_since: (if ($since | known) then ($since | todate) else null end),
    last_success: (if ($succ | known) then ($succ | todate) else null end),
    last_failed: (if ($fail | known) then ($fail | todate) else null end),
    grace_until: (if $r.result == "young" then ($graceEnd | todate) else null end),
    detail: $r.detail,
    reason: (if $excluded != null then $excluded.reason else null end),
    override_reason: (if $override != null then $override.reason else null end)
  } | clean
