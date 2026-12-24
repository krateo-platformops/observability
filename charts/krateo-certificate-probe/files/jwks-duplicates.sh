#!/usr/bin/env bash
# Reads the public signing-key document (/.well-known/jwks.json) of each platform and checks that every platform has a signing key of its own.
# Same rule as the first script that did this by hand: a platform's fingerprint is the sha256 of the base64url-decoded `n` of
# each RSA key; only the first 16 hex characters are written, never a key.
#
# Output, one flat JSON object per line on stdout, nothing else on stdout, no free text:
#   krateo.jwks.duplicates.shared   fingerprint (16 characters), platforms (how many), ids (the platforms: a Gateway as namespace/name, or a name)
#   krateo.jwks.duplicates.unknown  id, reason: dns | connect | timeout | tls | status | too_large | not_ascii | not_json | no_rsa_key | bad_key
#                                          | no_authn_route | same_hostname | same_name | over_cap
#   krateo.jwks.duplicates.run      result success|failed, platforms (all of them), read (with at least one RSA key), unknown, shared
#                                   (exactly one per run, always, last)
# A platform that could not be read is UNKNOWN, never fine. A platform seen twice (two Gateways with one hostname, two extra
# addresses with one name) is refused, both times, as unknown: it would otherwise be compared with itself.
#
# What it connects to: https only, GET of /.well-known/jwks.json on the port of the Gateway's HTTPS listener (or the extra address
# given), no redirect followed, no credential or cookie sent, a body of at most MAX_BYTES, one platform after the other. The name it asks
# for comes from the Gateways, routes and Services it is allowed to read. A body with a byte outside printable ASCII (this covers invalid
# UTF-8) is unknown, not read. Environment (set by the chart; the defaults are for running it by hand):
#   WORK_DIR         where discover.sh left gateways.json, httproutes.json, services.json and discover.status (default /work)
#   CONNECT_TIMEOUT  seconds to connect (default 5)         TOTAL_TIMEOUT  seconds for one platform (default 10)
#   MAX_BYTES        largest body read (default 65536)      MAX_PLATFORMS  platforms read per run; the rest are unknown, over_cap (default 100)
#   CONNECT_VIA      dns | gateway-status (as the certificate probe)         CA_FILE  a CA bundle instead of the system's
#   AUTHN_APP_NAME   the app.kubernetes.io/name of an authn Service (default authn)
#   EXTRA_URLS       extra platforms, one "name https-url" per line (the main platform, when it has no route of its own)
#   TARGETS_JQ       path of jwks-targets.jq (default next to this script)
set -uo pipefail
export LC_ALL=C

WORK_DIR="${WORK_DIR:-/work}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-5}"
TOTAL_TIMEOUT="${TOTAL_TIMEOUT:-10}"
MAX_BYTES="${MAX_BYTES:-65536}"
MAX_PLATFORMS="${MAX_PLATFORMS:-100}"
CONNECT_VIA="${CONNECT_VIA:-dns}"
CA_FILE="${CA_FILE:-}"
AUTHN_APP_NAME="${AUTHN_APP_NAME:-authn}"
EXTRA_URLS="${EXTRA_URLS:-}"
TARGETS_JQ="${TARGETS_JQ:-$(dirname "$0")/jwks-targets.jq}"

work="$(mktemp -d)"
platforms=0 read_ok=0 unknown=0 shared=0 run_done=0
: >"${work}/fp.tsv"

emit_run() {
  jq -nc --arg result "$1" --argjson platforms "${platforms}" --argjson read "${read_ok}" --argjson unknown "${unknown}" --argjson shared "${shared}" \
    '{event:"krateo.jwks.duplicates.run",result:$result,platforms:$platforms,read:$read,unknown:$unknown,shared:$shared}'
  run_done=1
}
# Whatever happens, the run line is written once: a program that dies silently must not read as "no duplicates".
finish() { rc=$?; rm -rf "${work}"; if [ "${run_done}" = 0 ]; then emit_run failed; exit 1; fi; exit "${rc}"; }
trap finish EXIT

unk() { # <id> <reason>
  unknown=$((unknown + 1))
  jq -nc --arg id "$1" --arg reason "$2" '{event:"krateo.jwks.duplicates.unknown",id:$id,reason:$reason}'
}

# Prints the fingerprints of the RSA keys in a document, one per line. Returns 0, or 1 with the reason in ${work}/why.
fingerprints() { # <file>
  local n pad fp keys
  if grep -q -v -E '^[[:print:][:space:]]*$' "$1"; then echo not_ascii >"${work}/why"; return 1; fi
  # jq exits non-zero when the text is not JSON or has no keys list: both are not_json. No -e: an empty answer (no RSA key) is not an error.
  keys="$(jq -r 'if (.keys | type) == "array" then [.keys[] | select(type == "object" and .kty == "RSA") | .n] | .[] | if type == "string" then . else "!" end else error("no keys list") end' "$1" 2>/dev/null)" \
    || { echo not_json >"${work}/why"; return 1; }
  [ -n "${keys}" ] || { echo no_rsa_key >"${work}/why"; return 1; }
  while IFS= read -r n; do
    case "${n}" in ''|*[!A-Za-z0-9_-]*) echo bad_key >"${work}/why"; return 1 ;; esac
    n="${n//-/+}"; n="${n//_//}"
    pad=$(( (4 - ${#n} % 4) % 4 ))
    [ "${pad}" = 3 ] && { echo bad_key >"${work}/why"; return 1; }
    [ "${pad}" -ge 1 ] && n="${n}$(printf '=%.0s' $(seq 1 "${pad}"))"
    fp="$(printf '%s' "${n}" | openssl base64 -d -A 2>/dev/null | openssl dgst -sha256 -r 2>/dev/null | cut -d' ' -f1)"
    case "${fp}" in *[!0-9a-f]*|'') echo bad_key >"${work}/why"; return 1 ;; esac
    [ "${#fp}" = 64 ] || { echo bad_key >"${work}/why"; return 1; }
    printf '%s\n' "${fp}"
  done <<<"${keys}"
}

# One platform. Arguments: id, url, host (to connect to; may be empty), port.
fetch() {
  local id="$1" url="$2" host="$3" port="$4" body="${work}/body" code rc size
  local args=(-sS --proto '=https' --proto-redir '=https' --max-redirs 0 --connect-timeout "${CONNECT_TIMEOUT}" --max-time "${TOTAL_TIMEOUT}"
              --max-filesize "${MAX_BYTES}" -H 'User-Agent:' -H 'Accept: application/json' -o "${body}" -w '%{http_code}')
  [ -n "${CA_FILE}" ] && args+=(--cacert "${CA_FILE}")
  if [ -n "${host}" ]; then
    case "${host}" in *:*) host="[${host}]" ;; esac
    args+=(--connect-to "::${host}:${port}")
  fi
  rm -f "${body}"
  code="$(curl "${args[@]}" "${url}" 2>/dev/null)"; rc=$?
  case "${rc}" in
    0) ;;
    6) unk "${id}" dns; return ;;
    28) unk "${id}" timeout; return ;;
    63) unk "${id}" too_large; return ;;
    35|51|58|59|60|77|83|90|91) unk "${id}" tls; return ;;
    *) unk "${id}" connect; return ;;
  esac
  [ "${code}" = 200 ] || { unk "${id}" status; return; }
  size="$(wc -c <"${body}" | tr -d ' ')"
  [ "${size}" -le "${MAX_BYTES}" ] || { unk "${id}" too_large; return; }
  rm -f "${work}/why"
  if ! fingerprints "${body}" >"${work}/fps"; then unk "${id}" "$(cat "${work}/why")"; rm -f "${work}/why"; return; fi
  read_ok=$((read_ok + 1))
  sort -u "${work}/fps" | while IFS= read -r fp; do printf '%s\t%s\n' "${fp}" "${id}"; done >>"${work}/fp.tsv"
}

# The init container (discover.sh) listed the Gateways, routes and Services. Anything but "ok" means the program could not do its job.
[ "$(cat "${WORK_DIR}/discover.status" 2>/dev/null)" = ok ] || exit 1
jq -r -n --slurpfile g "${WORK_DIR}/gateways.json" --slurpfile r "${WORK_DIR}/httproutes.json" --slurpfile s "${WORK_DIR}/services.json" \
  --arg app "${AUTHN_APP_NAME}" -f "${TARGETS_JQ}" >"${work}/targets.tsv" || exit 1
# The extra addresses are one more kind of platform: id = the given name (it has no slash, so it can never equal a Gateway), name = the host of its URL.
if [ -n "${EXTRA_URLS}" ]; then
  printf '%s\n' "${EXTRA_URLS}" | awk 'NF==2 {h = $2; sub("^https://", "", h); sub("[:/].*", "", h); print $1 "\t443\t" h "\t-\t" $2}' >"${work}/extra.tsv"
fi
awk -F'\t' '{print $1 "\t" $2 "\t" $3 "\t" $4 "\t-"}' "${work}/targets.tsv" >"${work}/all.tsv"
[ -s "${work}/extra.tsv" ] && cat "${work}/extra.tsv" >>"${work}/all.tsv"

# A platform seen twice is refused, both times: the same id (two extra addresses with one name), the same hostname (two Gateways).
cut -f1 "${work}/all.tsv" | sort | uniq -d >"${work}/dup-ids"
awk -F'\t' '$3 != "-" {print $3}' "${work}/all.tsv" | sort | uniq -d >"${work}/dup-hosts"
awk -F'\t' '$5 != "-" {print $5}' "${work}/all.tsv" | sort | uniq -d >"${work}/dup-urls"

n=0
while IFS=$'\t' read -r id port name addr url; do
  [ -n "${id}" ] || continue
  platforms=$((platforms + 1))
  if grep -qxF -- "${id}" "${work}/dup-ids"; then unk "${id}" same_name; continue; fi
  if [ "${name}" != - ] && grep -qxF -- "${name}" "${work}/dup-hosts"; then unk "${id}" same_hostname; continue; fi
  if [ "${url}" != - ] && grep -qxF -- "${url}" "${work}/dup-urls"; then unk "${id}" same_hostname; continue; fi
  n=$((n + 1))
  if [ "${n}" -gt "${MAX_PLATFORMS}" ]; then unk "${id}" over_cap; continue; fi
  if [ "${url}" != - ]; then
    case "${url}" in https://*) ;; *) unk "${id}" connect; continue ;; esac
    fetch "${id}" "${url}" "" 443; continue
  fi
  if [ "${name}" = - ]; then unk "${id}" no_authn_route; continue; fi
  case "${name}" in *[!a-z0-9.-]*|.*|-*) unk "${id}" dns; continue ;; esac
  case "${port}" in ''|*[!0-9]*) unk "${id}" connect; continue ;; esac
  host=""
  if [ "${CONNECT_VIA}" = gateway-status ] && [ "${addr}" != - ]; then host="${addr}"; fi
  fetch "${id}" "https://${name}:${port}/.well-known/jwks.json" "${host}" "${port}"
done <"${work}/all.tsv"

# A fingerprint carried by two or more different platforms.
sort -u "${work}/fp.tsv" | awk -F'\t' '{c[$1]++; ids[$1] = ids[$1] (ids[$1] == "" ? "" : "\t") $2} END {for (f in c) if (c[f] > 1) print f "\t" c[f] "\t" ids[f]}' | sort >"${work}/shared.tsv"
while IFS=$'\t' read -r fp cnt ids; do
  [ -n "${fp}" ] || continue
  shared=$((shared + 1))
  jq -nc --arg fp "${fp:0:16}" --argjson cnt "${cnt}" --arg ids "${ids}" '{event:"krateo.jwks.duplicates.shared",fingerprint:$fp,platforms:$cnt,ids:($ids | split("\t") | sort)}'
done <"${work}/shared.tsv"

emit_run success
exit 0
