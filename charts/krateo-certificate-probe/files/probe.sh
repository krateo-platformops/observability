#!/usr/bin/env bash
# Reads the certificate each public address of the platform REALLY serves and writes one JSON line per certificate.
#
# Output, one flat JSON object per line on stdout, and nothing else on stdout:
#   krateo.certificate.probe      address, gateway, days_left, name_match, chain_valid, issuer, not_after, result=ok
#                                 or result=failed with reason: dns | connect | timeout | tls_handshake | no_certificate
#   krateo.certificate.probe.run  result success|failed, checked, failed, skipped    (exactly one per run, always)
#                                 (+ authorities, when AUTHORITIES is set: the number of CA certificates read)
#   krateo.certificate.probe.authority   configmap, fingerprint, subject, days_left, not_after, used (when known), result=ok; or
#                                 result=failed with reason: missing | empty | unreadable. One line per certificate of every file in AUTHORITIES.
#   SERVER_ADDRESSES lines carry kind=server and are judged against the certificates of AUTHORITIES (chain_valid), not the system's roots.
# "ok" means the probe read a certificate, not that the certificate is good. Unknown fields are left out, never null.
# The run is "failed" when the program could not do its job (discover.sh could not list Gateways or routes, or it broke); an address that
# does not answer is a failed probe line and the run is still "success". "skipped" counts the certificates with no concrete name
# to ask for and the addresses past the cap; a run with skipped > 0 did not look at everything.
#
# What it connects to: only the port of a Gateway listener, with one TLS handshake and no HTTP request, so no redirect, no
# header and no body is ever read or followed. The name it asks for comes from the Gateways and routes it is allowed to read.
#
# Environment (all set by the chart; the defaults are for running it by hand):
#   WORK_DIR          where discover.sh left gateways.json, httproutes.json and discover.status (default /work)
#   CONNECT_TIMEOUT   seconds for each of: connect, handshake          (default 5)
#   MAX_ADDRESSES     certificates probed per run; the rest are skipped (default 100)
#   CONNECT_VIA       dns: resolve the name; gateway-status: connect to the address in the Gateway's status (default dns)
#   CA_FILE           a CA bundle to verify chains against instead of the system's (default: the system's)
#   STATIC_ADDRESSES  extra "name:port" per line, probed too, with no gateway field
#   TARGETS_JQ        path of targets.jq                              (default next to this script)
#   SERVER_ADDRESSES  "name:port" per line: servers of the platform itself (e.g. ClickHouse, Keeper), probed after the gateways, judged
#                     against the certificates of AUTHORITIES. Not capped by MAX_ADDRESSES.
#   AUTHORITIES       "configmap|key|path" per line: a CA file (PEM, one or more certificates) to read; a missing path is a failed line.
set -uo pipefail

WORK_DIR="${WORK_DIR:-/work}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-5}"
MAX_ADDRESSES="${MAX_ADDRESSES:-100}"
CONNECT_VIA="${CONNECT_VIA:-dns}"
CA_FILE="${CA_FILE:-}"
STATIC_ADDRESSES="${STATIC_ADDRESSES:-}"
SERVER_ADDRESSES="${SERVER_ADDRESSES:-}"
AUTHORITIES="${AUTHORITIES:-}"
TARGETS_JQ="${TARGETS_JQ:-$(dirname "$0")/targets.jq}"

checked=0 failed=0 skipped=0 run_done=0 saved=0 okservers=0 authorities=0 authfailed=0
work="$(mktemp -d)"

emit_run() {
  # authorities / authorities_failed are written only when AUTHORITIES is set: without it the line is the one of 0.1.2.
  jq -nc --arg result "$1" --argjson checked "$checked" --argjson failed "$failed" --argjson skipped "$skipped" \
    --arg withauth "${AUTHORITIES:+yes}" --argjson authorities "$authorities" --argjson authfailed "$authfailed" \
    '{event:"krateo.certificate.probe.run",result:$result,checked:$checked,failed:$failed,skipped:$skipped}
     + (if $withauth == "yes" then {authorities:$authorities,authorities_failed:$authfailed} else {} end)'
  run_done=1
}
# Whatever happens, the run line is written once: a program that dies silently is the failure this exists to prevent.
finish() { rc=$?; rm -rf "${work}"; if [ "${run_done}" = 0 ]; then emit_run failed; exit 1; fi; exit "${rc}"; }
trap finish EXIT

# One certificate. Arguments: gateway (may be empty), name, port, connect host. Globals read: PROBE_CA (a CA file for this call, else CA_FILE),
# PROBE_KIND (a "kind" field for the line), SAVE_DIR (when set, what a server sent is kept in a new folder there, for the authority check).
# A chain of three (leaf, intermediate, root) is read whole: days_left is the SHORTEST of the leaf and the intermediates the server sent
# (a root it sends is not counted: it is an authority's matter), and the line says limited_by=intermediate when an intermediate decides.
probe() {
  local gw="$1" name="$2" port="$3" host="$4" ip="" out="" rc=0 leaf="" ends="" notafter="" issuer="" verify="" match="" addr
  local cafile="${PROBE_CA:-${CA_FILE}}" kind="${PROBE_KIND:-}" cdir="" inters="[]" f="" e="" s1="" i1=""
  addr="${name}:${port}"
  checked=$((checked + 1))
  local base=(--arg address "${addr}" --arg kind "${kind}")
  [ -n "${gw}" ] && base+=(--arg gateway "${gw}") || base+=(--arg gateway "")
  fail() { # <reason>
    failed=$((failed + 1))
    jq -nc "${base[@]}" --arg reason "$1" \
      '{event:"krateo.certificate.probe",address:$address} + (if $gateway != "" then {gateway:$gateway} else {} end)
       + (if $kind != "" then {kind:$kind} else {} end) + {result:"failed",reason:$reason}'
  }
  case "${name}" in *[!a-z0-9.-]*|.*|-*|"") fail dns; return ;; esac
  case "${port}" in ''|*[!0-9]*) fail connect; return ;; esac
  [ "${port}" -ge 1 ] && [ "${port}" -le 65535 ] || { fail connect; return; }

  ip="$(getent ahostsv4 "${host}" 2>/dev/null | awk 'NR==1{print $1}')"
  [ -n "${ip}" ] || ip="$(getent ahosts "${host}" 2>/dev/null | awk 'NR==1{print $1}')"
  [ -n "${ip}" ] || { fail dns; return; }

  timeout "${CONNECT_TIMEOUT}" bash -c 'exec 3<>"/dev/tcp/$0/$1"' "${ip}" "${port}" 2>/dev/null; rc=$?
  case "${rc}" in 0) ;; 124|137|143) fail timeout; return ;; *) fail connect; return ;; esac

  local connect="${ip}:${port}"
  case "${ip}" in *:*) connect="[${ip}]:${port}" ;; esac
  local ca=()
  [ -n "${cafile}" ] && ca=(-CAfile "${cafile}")
  # Chain trust is judged without the clock (-no_check_time): expiry is days_left's job, so the fields are independent. The
  # handshake is not aborted on a bad chain or name, so the certificate is read whatever is wrong with it.
  out="$(timeout "$((CONNECT_TIMEOUT * 2))" openssl s_client -connect "${connect}" -servername "${name}" -showcerts \
          -no_check_time "${ca[@]}" </dev/null 2>/dev/null)"; rc=$?
  case "${rc}" in 124|137|143) fail timeout; return ;; esac
  # The certificates the server sent, in order, as files c1.pem (the leaf), c2.pem ...; s_client prints the leaf once more after
  # the chain under "Server certificate", which is cut off here. Only the lines between BEGIN and END are written: a file that is closed and then
  # written to again is truncated, so the lines after END must not reach it.
  cdir="$(mktemp -d "${work}/chain.XXXXXX")"
  printf '%s\n' "${out}" | awk -v d="${cdir}" '/^Server certificate$/{exit} /-----BEGIN CERTIFICATE-----/{n++; f=sprintf("%s/c%d.pem", d, n); on=1} on{print > f} /-----END CERTIFICATE-----/{on=0; close(f)}'
  leaf=""; [ -s "${cdir}/c1.pem" ] && leaf="$(cat "${cdir}/c1.pem")"
  if [ -z "${leaf}" ]; then
    # A handshake that never negotiated a cipher failed; one that did and still sent no certificate is no_certificate.
    if printf '%s\n' "${out}" | grep -qE 'Cipher is \(NONE\)|Cipher +: 0000'; then fail tls_handshake; else fail no_certificate; fi
    return
  fi
  ends="$(printf '%s\n' "${leaf}" | openssl x509 -noout -enddate 2>/dev/null)" || { fail no_certificate; return; }
  notafter="$(printf '%s' "${ends}" | sed 's/^notAfter=//' | tr -s ' ')"
  # The intermediates: every certificate after the leaf that is not self-signed (a root the server sends is left out).
  for f in "${cdir}"/c*.pem; do
    [ "${f}" = "${cdir}/c1.pem" ] && continue
    s1="$(openssl x509 -in "${f}" -noout -subject -nameopt RFC2253 2>/dev/null)"; i1="$(openssl x509 -in "${f}" -noout -issuer -nameopt RFC2253 2>/dev/null)"
    [ "${s1#subject=}" = "${i1#issuer=}" ] && continue
    e="$(openssl x509 -in "${f}" -noout -enddate 2>/dev/null | sed 's/^notAfter=//' | tr -s ' ')"
    [ -n "${e}" ] && inters="$(printf '%s' "${inters}" | jq -c --arg e "${e}" '. + [$e]')"
  done
  issuer="$(printf '%s\n' "${leaf}" | openssl x509 -noout -issuer -nameopt RFC2253 2>/dev/null | sed 's/^issuer=//' | cut -c1-200)"
  verify="$(printf '%s\n' "${out}" | sed -n 's/^ *Verify return code: \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  if printf '%s\n' "${leaf}" | openssl x509 -noout -checkhost "${name}" 2>/dev/null | grep -q 'does match certificate'; then
    match=true
  else
    match=false
  fi
  if [ -n "${SAVE_DIR:-}" ]; then
    saved=$((saved + 1)); mkdir -p "${SAVE_DIR}/${saved}"
    cp "${cdir}/c1.pem" "${SAVE_DIR}/${saved}/leaf.pem"
    for f in "${cdir}"/c*.pem; do [ "${f}" = "${cdir}/c1.pem" ] || cat "${f}"; done >"${SAVE_DIR}/${saved}/chain.pem"
  fi
  jq -nc "${base[@]}" --arg notafter "${notafter}" --argjson inters "${inters}" --arg issuer "${issuer}" --arg verify "${verify}" --argjson match "${match}" \
    --argjson now "$(date +%s)" '
      def secs: strptime("%b %d %H:%M:%S %Y GMT") | mktime;
      ($notafter | secs) as $leafend
      | ([$inters[] | secs] | min) as $interend
      | (if $interend != null and $interend < $leafend then $interend else $leafend end) as $end
      | {event:"krateo.certificate.probe",address:$address}
        + (if $gateway != "" then {gateway:$gateway} else {} end)
        + (if $kind != "" then {kind:$kind} else {} end)
        + {days_left: (($end - $now) / 86400 | floor), name_match: $match, chain_valid: ($verify == "0"),
           issuer: $issuer, not_after: ($end | todate), result: "ok"}
        + (if $end != $leafend then {limited_by: "intermediate"} else {} end)'
  okservers=$((okservers + 1))
}

# One CA file. Arguments: configmap, key, path. One line per certificate in it; "used" says whether a server probed in this run
# sends a chain that this certificate verifies (left out when no server was probed successfully: unknown).
authority_line() { # <configmap> <key> <path>
  local cm="$1" key="$2" path="$3" d="" n=0 f="" fp="" subj="" ends="" notafter="" used="" dd="" ok=0 un=()
  local base=(--arg configmap "${cm}" --arg key "${key}")
  authority_fail() {
    jq -nc "${base[@]}" --arg reason "$1" '{event:"krateo.certificate.probe.authority",configmap:$configmap,key:$key,result:"failed",reason:$reason}'
    authfailed=$((authfailed + 1))
  }
  if [ ! -e "${path}" ]; then authority_fail missing; return; fi
  if [ ! -s "${path}" ]; then authority_fail empty; return; fi
  d="$(mktemp -d "${work}/auth.XXXXXX")"
  awk -v d="${d}" '/-----BEGIN CERTIFICATE-----/{n++; f=sprintf("%s/a%d.pem", d, n)} n{print > f} /-----END CERTIFICATE-----/{close(f)}' "${path}"
  for f in "${d}"/a*.pem; do
    [ -e "${f}" ] || break
    n=$((n + 1))
    if ! ends="$(openssl x509 -in "${f}" -noout -enddate 2>/dev/null)"; then authority_fail unreadable; continue; fi
    notafter="$(printf '%s' "${ends}" | sed 's/^notAfter=//' | tr -s ' ')"
    fp="$(openssl x509 -in "${f}" -noout -fingerprint -sha256 2>/dev/null | sed 's/^.*=//; s/://g' | tr 'A-F' 'a-f' | cut -c1-12)"
    subj="$(openssl x509 -in "${f}" -noout -subject -nameopt RFC2253 2>/dev/null | sed 's/^subject=//' | cut -c1-200)"
    used=""
    if [ "${okservers}" -gt 0 ]; then
      used=false
      for dd in "${SAVE_DIR}"/*/; do
        [ -e "${dd}leaf.pem" ] || continue
        un=(); [ -s "${dd}chain.pem" ] && un=(-untrusted "${dd}chain.pem")
        if openssl verify -CAfile "${f}" -partial_chain "${un[@]}" -no_check_time "${dd}leaf.pem" >/dev/null 2>&1; then used=true; break; fi
      done
    fi
    ok=$((ok + 1)); authorities=$((authorities + 1))
    jq -nc "${base[@]}" --arg fp "${fp}" --arg subject "${subj}" --arg notafter "${notafter}" --arg used "${used}" --argjson now "$(date +%s)" '
      ($notafter | strptime("%b %d %H:%M:%S %Y GMT") | mktime) as $end
      | {event:"krateo.certificate.probe.authority",configmap:$configmap,key:$key,fingerprint:$fp,subject:$subject,
         days_left: (($end - $now) / 86400 | floor), not_after: ($end | todate), result:"ok"}
        + (if $used != "" then {used: ($used == "true")} else {} end)'
  done
  if [ "${n}" -eq 0 ]; then authority_fail unreadable; fi
}

# The init container (discover.sh) listed the Gateways and routes. Anything but "ok" means the program could not do its job.
[ "$(cat "${WORK_DIR}/discover.status" 2>/dev/null)" = ok ] || exit 1
jq -r -n --slurpfile g "${WORK_DIR}/gateways.json" --slurpfile r "${WORK_DIR}/httproutes.json" -f "${TARGETS_JQ}" >"${work}/targets.tsv" || exit 1
if [ -n "${STATIC_ADDRESSES}" ]; then
  printf '%s\n' "${STATIC_ADDRESSES}" | awk -F: 'NF==2{printf "-\t%s\t%s\t-\n", $2, $1}' >>"${work}/targets.tsv"
fi

[ -n "${AUTHORITIES}" ] && { SAVE_DIR="${work}/sent"; mkdir -p "${SAVE_DIR}"; }
n=0
while IFS=$'\t' read -r gw port name addr; do
  [ -n "${port}" ] || continue
  # "-" stands for an empty field: read would collapse real empty ones between tabs.
  [ "${gw}" = - ] && gw=""; [ "${name}" = - ] && name=""; [ "${addr}" = - ] && addr=""
  if [ -z "${name}" ]; then skipped=$((skipped + 1)); continue; fi
  n=$((n + 1))
  if [ "${n}" -gt "${MAX_ADDRESSES}" ]; then skipped=$((skipped + 1)); continue; fi
  host="${name}"
  if [ "${CONNECT_VIA}" = gateway-status ] && [ -n "${addr}" ]; then host="${addr}"; fi
  probe "${gw}" "${name}" "${port}" "${host}"
done <"${work}/targets.tsv"

# Servers of the platform itself, judged against the certificates the AUTHORITIES list names: their lines say kind=server.
if [ -n "${SERVER_ADDRESSES}" ]; then
  bundle="${work}/authorities.pem"; : >"${bundle}"
  printf '%s\n' "${AUTHORITIES}" | while IFS='|' read -r _cm _key _path; do
    [ -n "${_path}" ] && [ -s "${_path}" ] && cat "${_path}" >>"${bundle}"
  done
  while IFS=: read -r sname sport; do
    [ -n "${sname}" ] || continue
    PROBE_CA="${bundle}" PROBE_KIND=server probe "" "${sname}" "${sport}" "${sname}"
  done <<EOF
${SERVER_ADDRESSES}
EOF
fi

# The CA files. Every certificate in each is a line; a missing, empty or unreadable file is a line of its own, never silence.
if [ -n "${AUTHORITIES}" ]; then
  while IFS='|' read -r acm akey apath; do
    [ -n "${acm}" ] || continue
    authority_line "${acm}" "${akey}" "${apath}"
  done <<EOF
${AUTHORITIES}
EOF
fi

emit_run success
exit 0
