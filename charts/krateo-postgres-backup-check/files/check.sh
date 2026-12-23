#!/bin/sh
# Lists the CloudNativePG Clusters and the barman plugin's ObjectStores and writes one JSON line per Cluster (evaluate.jq), then
# exactly one run line. Needs kubectl and jq. Read only: two LISTs and three discovery documents, nothing written to the cluster.
#   KUBECTL       the kubectl command (default kubectl)
#   WORK_DIR      where to put the lists (default /tmp/work)
#   EVALUATE_JQ   the jq program (default /scripts/evaluate.jq)
#   CONFIG_JSON   {"maxAgeHours":N,"graceHours":N|null,"exclude":[...],"overrides":[...]}
# The run line says how the run went and is ALWAYS written, also when the program dies:
#   result success            every Cluster served was judged: checked = the Clusters listed = the check lines written
#   result kinds_not_served   the cluster has no CloudNativePG Cluster kind: no databases, which is an answer, not an error
#   result unknown            something could not be read; no check line is written (checked 0) and the run exits 1
# A bad check is any result except ok, young and excluded; the exit status stays 0 for those: the alert reads the lines.
KUBECTL="${KUBECTL:-kubectl}"
WORK_DIR="${WORK_DIR:-/tmp/work}"
EVALUATE_JQ="${EVALUATE_JQ:-/scripts/evaluate.jq}"
mkdir -p "${WORK_DIR}" || exit 1
WRITTEN=""

run_line() { # result checked bad excluded young detail
  WRITTEN=yes
  jq -nc --arg result "$1" --argjson checked "$2" --argjson bad "$3" --argjson excluded "$4" --argjson young "$5" --arg detail "$6" \
    '{event:"krateo.postgres.backup.run",result:$result,checked:$checked,bad:$bad,excluded:$excluded,young:$young}
     + (if $detail != "" then {detail:$detail} else {} end)'
}
unknown() { run_line unknown 0 0 0 0 "$1"; exit 1; }
trap '[ -n "${WRITTEN}" ] || run_line unknown 0 0 0 0 "interrupted"' EXIT

# Discovery by reading the API server's own documents (as krateo-certificate-probe does): `kubectl api-resources` asks every group
# and fails when one unrelated aggregated API is down. A kind that is not served is an answer; an unreadable document is not.
groups_json="$("${KUBECTL}" get --raw /apis)" || unknown "api_discovery"
served() { # group kind -> 0 served, 1 not served, 2 could not be read
  version="$(printf '%s' "${groups_json}" | jq -er --arg g "$1" '[.groups[]? | select(.name == $g) | .preferredVersion.version] | first // ""')" || return 2
  [ -n "${version}" ] || return 1
  doc="$("${KUBECTL}" get --raw "/apis/$1/${version}")" || return 2
  names="$(printf '%s' "${doc}" | jq -er '[.resources[]?.name] | join("\n")')" || return 2
  printf '%s\n' "${names}" | grep -qx "$2"
}

served postgresql.cnpg.io clusters; rc=$?
[ "${rc}" -eq 2 ] && unknown "api_discovery"
if [ "${rc}" -eq 1 ]; then run_line kinds_not_served 0 0 0 0 ""; exit 0; fi
served barmancloud.cnpg.io objectstores; rc=$?
[ "${rc}" -eq 2 ] && unknown "api_discovery"
if [ "${rc}" -eq 1 ]; then printf '{"items":[]}\n' >"${WORK_DIR}/stores.json"
else "${KUBECTL}" get objectstores.barmancloud.cnpg.io --all-namespaces -o json >"${WORK_DIR}/stores.json" || unknown "list_objectstores"; fi
"${KUBECTL}" get clusters.postgresql.cnpg.io --all-namespaces -o json >"${WORK_DIR}/clusters.json" || unknown "list_clusters"
for f in clusters stores; do
  jq -e '(.items | type) == "array"' "${WORK_DIR}/${f}.json" >/dev/null 2>&1 || unknown "list_unreadable"
done
[ -z "$(jq -r '.metadata.continue // ""' "${WORK_DIR}/clusters.json")" ] || unknown "list_paged"

served_count="$(jq '.items | length' "${WORK_DIR}/clusters.json")"
jq -nc -f "${EVALUATE_JQ}" --slurpfile clusters "${WORK_DIR}/clusters.json" --slurpfile stores "${WORK_DIR}/stores.json" \
  --argjson cfg "${CONFIG_JSON}" --argjson now "$(date -u +%s)" >"${WORK_DIR}/lines.json" || unknown "evaluate"
# The number of lines must be the number of Clusters served: fewer lines are never written without saying so.
lines="$(wc -l <"${WORK_DIR}/lines.json" | tr -d ' ')"
[ "${lines}" = "${served_count}" ] || unknown "line_count"
cat "${WORK_DIR}/lines.json"
counts="$(jq -sc '{bad: ([.[] | select(.result | IN("ok","young","excluded") | not)] | length),
                   excluded: ([.[] | select(.result == "excluded")] | length), young: ([.[] | select(.result == "young")] | length)}' "${WORK_DIR}/lines.json")" || unknown "evaluate"
run_line success "${served_count}" "$(printf '%s' "${counts}" | jq .bad)" "$(printf '%s' "${counts}" | jq .excluded)" "$(printf '%s' "${counts}" | jq .young)" ""
exit 0
