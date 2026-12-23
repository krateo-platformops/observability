#!/usr/bin/env bash
# Reads the certificate each public address of the platform REALLY serves and writes one JSON line per certificate.
#
# Output, one flat JSON object per line on stdout, and nothing else on stdout:
#   krateo.certificate.probe      address, gateway, days_left, name_match, chain_valid, issuer, not_after, result=ok
#                                 or result=failed with reason: dns | connect | timeout | tls_handshake | no_certificate
#   krateo.certificate.probe.run  result success|failed, checked, failed, skipped    (exactly one per run, always)
# "ok" means the probe read a certificate, not that the certificate is good. Unknown fields are left out, never null.
# The run is "failed" when the program could not do its job (it could not list Gateways or routes, or it broke); an address that
# does not answer is a failed probe line and the run is still "success". "skipped" counts the certificates with no concrete name
# to ask for and the addresses past the cap; a run with skipped > 0 did not look at everything.
#
# What it connects to: only the port of a Gateway listener, with one TLS handshake and no HTTP request, so no redirect, no
# header and no body is ever read or followed. The name it asks for comes from the Gateways and routes it is allowed to read.
#
# Environment (all set by the chart; the defaults are for running it by hand):
#   KUBECTL           the kubectl command                             (default kubectl)
#   CONNECT_TIMEOUT   seconds for each of: connect, handshake          (default 5)
#   MAX_ADDRESSES     certificates probed per run; the rest are skipped (default 100)
#   CONNECT_VIA       dns: resolve the name; gateway-status: connect to the address in the Gateway's status (default dns)
#   CA_FILE           a CA bundle to verify chains against instead of the system's (default: the system's)
#   STATIC_ADDRESSES  extra "name:port" per line, probed too, with no gateway field
#   TARGETS_JQ        path of targets.jq                              (default next to this script)
set -uo pipefail

KUBECTL="${KUBECTL:-kubectl}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-5}"
MAX_ADDRESSES="${MAX_ADDRESSES:-100}"
CONNECT_VIA="${CONNECT_VIA:-dns}"
CA_FILE="${CA_FILE:-}"
STATIC_ADDRESSES="${STATIC_ADDRESSES:-}"
TARGETS_JQ="${TARGETS_JQ:-$(dirname "$0")/targets.jq}"

checked=0 failed=0 skipped=0 run_done=0
work="$(mktemp -d)"

emit_run() {
  jq -nc --arg result "$1" --argjson checked "$checked" --argjson failed "$failed" --argjson skipped "$skipped" \
    '{event:"krateo.certificate.probe.run",result:$result,checked:$checked,failed:$failed,skipped:$skipped}'
  run_done=1
}
# Whatever happens, the run line is written once: a program that dies silently is the failure this exists to prevent.
finish() { rc=$?; rm -rf "${work}"; if [ "${run_done}" = 0 ]; then emit_run failed; exit 1; fi; exit "${rc}"; }
trap finish EXIT

# A listing of one resource kind as JSON. A cluster without the Gateway API has no Gateways, which is an answer, not an error:
# it is told apart by asking which kinds the API serves, not by reading an error message.
list_kind() { # <plural> <file>
  local served
  served="$("${KUBECTL}" api-resources --api-group=gateway.networking.k8s.io -o name)" || return 1
  if ! printf '%s\n' "${served}" | grep -qx "$1.gateway.networking.k8s.io"; then
    echo '{"items":[]}' >"$2"; return 0
  fi
  "${KUBECTL}" get "$1.gateway.networking.k8s.io" --all-namespaces -o json >"$2"
}


# One certificate. Arguments: gateway (may be empty), name, port, connect host.
probe() {
  local gw="$1" name="$2" port="$3" host="$4" ip="" out="" rc=0 leaf="" ends="" notafter="" issuer="" verify="" match="" addr
  addr="${name}:${port}"
  checked=$((checked + 1))
  local base=(--arg address "${addr}")
  [ -n "${gw}" ] && base+=(--arg gateway "${gw}") || base+=(--arg gateway "")
  fail() { # <reason>
    failed=$((failed + 1))
    jq -nc "${base[@]}" --arg reason "$1" \
      '{event:"krateo.certificate.probe",address:$address} + (if $gateway != "" then {gateway:$gateway} else {} end)
       + {result:"failed",reason:$reason}'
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
  [ -n "${CA_FILE}" ] && ca=(-CAfile "${CA_FILE}")
  # Chain trust is judged without the clock (-no_check_time): expiry is days_left's job, so the fields are independent. The
  # handshake is not aborted on a bad chain or name, so the certificate is read whatever is wrong with it.
  out="$(timeout "$((CONNECT_TIMEOUT * 2))" openssl s_client -connect "${connect}" -servername "${name}" -showcerts \
          -no_check_time "${ca[@]}" </dev/null 2>/dev/null)"; rc=$?
  case "${rc}" in 124|137|143) fail timeout; return ;; esac
  leaf="$(printf '%s\n' "${out}" | awk '/-----BEGIN CERTIFICATE-----/{p=1} p{print} /-----END CERTIFICATE-----/{exit}')"
  if [ -z "${leaf}" ]; then
    if printf '%s\n' "${out}" | grep -q '^Verify return code:'; then fail no_certificate; else fail tls_handshake; fi
    return
  fi
  ends="$(printf '%s\n' "${leaf}" | openssl x509 -noout -enddate 2>/dev/null)" || { fail no_certificate; return; }
  notafter="$(printf '%s' "${ends}" | sed 's/^notAfter=//' | tr -s ' ')"
  issuer="$(printf '%s\n' "${leaf}" | openssl x509 -noout -issuer -nameopt RFC2253 2>/dev/null | sed 's/^issuer=//' | cut -c1-200)"
  verify="$(printf '%s\n' "${out}" | sed -n 's/^ *Verify return code: \([0-9][0-9]*\) .*/\1/p' | tail -1)"
  if printf '%s\n' "${leaf}" | openssl x509 -noout -checkhost "${name}" 2>/dev/null | grep -q 'does match certificate'; then
    match=true
  else
    match=false
  fi
  jq -nc "${base[@]}" --arg notafter "${notafter}" --arg issuer "${issuer}" --arg verify "${verify}" --argjson match "${match}" \
    --argjson now "$(date +%s)" '
      ($notafter | strptime("%b %d %H:%M:%S %Y GMT") | mktime) as $end
      | {event:"krateo.certificate.probe",address:$address}
        + (if $gateway != "" then {gateway:$gateway} else {} end)
        + {days_left: (($end - $now) / 86400 | floor), name_match: $match, chain_valid: ($verify == "0"),
           issuer: $issuer, not_after: ($end | todate), result: "ok"}'
}

list_kind gateways "${work}/gateways.json" || exit 1
list_kind httproutes "${work}/routes.json" || exit 1
jq -r -n --slurpfile g "${work}/gateways.json" --slurpfile r "${work}/routes.json" -f "${TARGETS_JQ}" >"${work}/targets.tsv" || exit 1
if [ -n "${STATIC_ADDRESSES}" ]; then
  printf '%s\n' "${STATIC_ADDRESSES}" | awk -F: 'NF==2{printf "-\t%s\t%s\t-\n", $2, $1}' >>"${work}/targets.tsv"
fi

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

emit_run success
exit 0
