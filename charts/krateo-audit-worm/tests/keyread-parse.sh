#!/usr/bin/env bash
# The sed/awk reading of the key service's JSON must fail closed: a missing field, a name repeated at the same depth, a nested field of the same name, or output of
# another shape gives an empty answer that the callers refuse; it never takes the first match. The functions are cut out of the shipped scripts, not copied.
# shellcheck disable=SC2034,SC2016,SC1091,SC1090,SC2329,SC2015
set -u
CHART="$(cd "$(dirname "$0")/.." && pwd)"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
FAILS=0
ok() { echo "PASS $1"; }
bad() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got '$2', wanted '$3'"; fi; }

# cut NAME FILE: the function NAME from FILE, indentation removed
cut_fn() { awk -v n="$1" '$0 ~ "^ *" n "\\(\\) \\{" && !f {f=1; match($0, /^ */); sp=substr($0, 1, RLENGTH); print substr($0, RLENGTH + 1); if ($0 ~ /\}[ ]*$/) exit; next} f {print substr($0, length(sp) + 1)} f && $0 == sp "}" {exit}' "$2"; }

SIGN="$CHART/files/export-sign.sh"
CMAP="$CHART/templates/configmap-scripts.yaml"
for src in "$SIGN" "$CMAP"; do cut_fn json_field "$src" >"$W/fn.sh"; [ -s "$W/fn.sh" ] || bad "json_field not found in ${src##*/}"; done
cut_fn json_field "$CMAP" >"$W/json_field_cm.sh"; cut_fn json_field "$SIGN" >"$W/json_field_sign.sh"
cut_fn pem_of "$SIGN" >"$W/pem_of.sh"; cut_fn fp_of "$SIGN" >"$W/fp_of.sh"; cut_fn read_key "$SIGN" >"$W/read_key.sh"

openssl ecparam -name prime256v1 -genkey -noout -out "$W/k.key" && openssl ec -in "$W/k.key" -pubout -out "$W/k.pem" 2>/dev/null
PEM=$(cat "$W/k.pem")
# key JSON as `bao read -format=json transit/keys/NAME` prints it: an envelope, the fields of "data" at 4 spaces
keyjson() { # TYPE EXPORTABLE LATEST [extra jq filter]
  jq -n --arg t "$1" --argjson e "$2" --argjson l "$3" --arg pem "$PEM" \
    '{request_id: "x", data: {exportable: $e, keys: {"1": {creation_time: "t", name: "ecdsa-p256", public_key: $pem}, "2": {creation_time: "t", name: "ecdsa-p256", public_key: $pem}}, latest_version: $l, name: "audit-manifest", supports_signing: true, type: $t}}' | jq "${4:-.}"
}

echo "== json_field (both scripts) =="
for which in sign cm; do
  # shellcheck disable=SC1090
  . "$W/json_field_$which.sh"
  KJ=$(keyjson ecdsa-p256 false 2)
  eq "$which: a field of data" "$(json_field latest_version)" "2"
  eq "$which: a string field" "$(json_field type)" "ecdsa-p256"
  KJ=$(keyjson ecdsa-p256 false 2 'del(.data.latest_version)')
  eq "$which: a missing field is empty" "$(json_field latest_version)" ""
  KJ=$(keyjson ecdsa-p256 false 2 '.data.keys["1"].latest_version = 9 | .data.keys["1"].type = "rsa-4096"')
  eq "$which: a nested field of the same name is not taken (latest_version)" "$(json_field latest_version)" "2"
  eq "$which: a nested field of the same name is not taken (type)" "$(json_field type)" "ecdsa-p256"
  KJ=$(keyjson ecdsa-p256 false 2 'del(.data.type) | .data.keys["1"].type = "ecdsa-p256"')
  eq "$which: the top-level field missing while a nested one is there: empty, not the nested one" "$(json_field type)" ""
  KJ=$(keyjson ecdsa-p256 false 2 | jq -c .)
  eq "$which: output on one line (another shape) is empty" "$(json_field latest_version)" ""
  KJ=$(keyjson ecdsa-p256 false 2 | sed 's/^/ /')
  eq "$which: another indentation is empty" "$(json_field latest_version)" ""
done

echo "== the same for a key-value record (fields at 6 spaces): version is read from metadata only when it is unambiguous =="
. "$W/json_field_cm.sh"
kv() { jq -n --argjson v "$1" "$2"; }
KJ=$(kv 3 '{request_id: "x", data: {data: {key_id: "k.v1", message_b64: "AA==", signature: "vault:v1:AA=="}, metadata: {version: $v}}}')
eq "kv: the version" "$(json_field version 6)" "3"
eq "kv: a record field" "$(json_field key_id 6)" "k.v1"
KJ=$(kv 3 '{request_id: "x", data: {data: {version: "spoofed", key_id: "k.v1"}, metadata: {version: $v}}}')
eq "kv: a record that carries its own \"version\" makes it ambiguous: empty, not the first" "$(json_field version 6)" ""
KJ=$(kv 3 '{request_id: "x", data: {data: {key_id: "k.v1"}, metadata: {}}}')
eq "kv: no version is empty" "$(json_field version 6)" ""

echo "== read_key refuses what it cannot read unambiguously =="
reason_of() { echo "stub"; }; text_of() { echo "stub"; }; login() { return 0; }
BAO_MOUNT=transit; KEY_NAME=audit-manifest; ERRF="$W/err"; export W
# shellcheck disable=SC1090
. "$W/fp_of.sh"; . "$W/pem_of.sh"; . "$W/read_key.sh"; . "$W/json_field_sign.sh"
bao() { printf '%s\n' "$FIXTURE"; }
try() { # NAME WANT_STATUS WANT_REASON JSON
  FIXTURE=$4; REASON=""; TEXT=""
  read_key >/dev/null 2>&1; st=$?
  eq "$1 (status)" "$st" "$2"
  [ -z "$3" ] || eq "$1 (reason)" "$REASON" "$3"
}
try "a good key" 0 "" "$(keyjson ecdsa-p256 false 2)"
[ "${LATEST:-}" = 2 ] && ok "and its latest version is read" || bad "latest version: '${LATEST:-}'"
case "${FP:-}" in ????????????????) ok "and its fingerprint" ;; *) bad "fingerprint: '${FP:-}'" ;; esac
try "latest_version missing" 1 unexpected "$(keyjson ecdsa-p256 false 2 'del(.data.latest_version)')"
try "output on one line" 1 "" "$(keyjson ecdsa-p256 false 2 | jq -c .)"
try "the key is not ecdsa-p256" 1 key_wrong_type "$(keyjson rsa-4096 false 2)"
try "the key is exportable" 1 key_exportable "$(keyjson ecdsa-p256 true 2)"
try "a nested type that says ecdsa-p256 on an rsa key" 1 key_wrong_type "$(keyjson rsa-4096 false 2 '.data.keys["1"].type = "ecdsa-p256"')"
try "no public key for the latest version" 1 unexpected "$(keyjson ecdsa-p256 false 3)"

echo "$FAILS failed"
exit $((FAILS > 0))
