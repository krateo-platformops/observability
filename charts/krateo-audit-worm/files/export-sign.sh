#!/bin/sh
# shellcheck disable=SC2015
# The export Job's signing step, in the key service's image. It holds the pod's service-account token and nothing else: no database login, no store key. It
# answers what export-produce.sh puts in /work/sq, one task at a time (<n>.task, op=sign, file=<a manifest>, origin=<the chain's origin>), in <n>.sign.result.
#
# What it signs is built HERE, from the file it is given and not from numbers the producer states: the manifest's sha256 is computed from the file, and the day is read
# out of it. The message (UTF-8, \n line ends, a final \n):
#   krateo-audit-manifest/v1
#   alg=ecdsa-p256-sha256
#   key_id=<keyName>.v<N>
#   key_fp=<first 16 hex of the sha256 of the DER public key>
#   day=<YYYY-MM-DD>
#   manifest_sha256=<64 hex>
#   chain_origin=<64 hex: the seal_hash of seal 1>
#   installation=<the label, or ->
#   signed_at_ns=<this container's clock, Unix ns>
# The result holds the signature object (<n>.sig.json), which export-check.sh verifies against the PINNED public key before anything is uploaded. Nothing is signed
# locally and no key is here: only the service signs. A refusal is a result with a reason, never a crash: the export goes on unsigned.
# Environment: BAO_ADDR KEY_NAME BAO_MOUNT BAO_AUTH_MOUNT BAO_ROLE JWT_FILE INSTALLATION_ID, and BAO_NAMESPACE BAO_CACERT BAO_TLS_SERVER_NAME when set.
set -u
W=/work
SQ=$W/sq
ERRF=$W/sign.err
mkdir -p "$SQ"
trap 'touch "$W/sign.exited"' EXIT

# the reason a call failed, from what the CLI wrote to stderr (it exits 2 for every failure). CONTEXT is login, read or sign.
reason_of() {
  _t=$(cat "$ERRF" 2>/dev/null)
  case "$_t" in
    *"connection refused"* | *"no such host"* | *"i/o timeout"* | *"context deadline exceeded"* | *"x509:"* | *"tls:"* | *"EOF"* | *"unreachable"* | *"lookup "* | *"Client.Timeout"*) echo unreachable ;;
    *"Code: 503"* | *"is sealed"*) echo sealed ;;
    *"No value found"* | *"key not found"*) [ "$1" = login ] && echo auth_failed || echo key_missing ;;
    *"Code: 403"* | *"permission denied"*) [ "$1" = login ] && echo auth_failed || echo policy_denied ;;
    *"Code: 400"* | *"Code: 404"*) [ "$1" = login ] && echo auth_failed || echo request_refused ;;
    *) echo unexpected ;;
  esac
}
text_of() { tr '\n' ' ' <"$ERRF" 2>/dev/null | cut -c1-300; }

# login: BAO_TOKEN from the pod's projected, short-lived token and the Kubernetes auth method. A new one for every use: no credential outlives the call.
login() {
  [ -r "$JWT_FILE" ] || { printf 'no service account token at %s' "$JWT_FILE" >"$ERRF"; return 1; }
  BAO_TOKEN=$(bao write -field=token "auth/$BAO_AUTH_MOUNT/login" role="$BAO_ROLE" jwt=@"$JWT_FILE" 2>"$ERRF") || return 1
  export BAO_TOKEN
}
# json_field NAME: the scalar value of "NAME" at exactly 4 spaces (a field of "data" in `bao read -format=json`), and only if there is exactly ONE such line. A missing field, a
# name that appears twice at that depth or output of another shape gives an empty answer, which read_key refuses: it never takes the first match it finds.
json_field() {
  _jm=$(printf '%s\n' "$KJ" | sed -n "s/^ \{4\}\"$1\": *\"\{0,1\}\([^\",]*\)\"\{0,1\},\{0,1\}\$/\1/p")
  if [ "$(printf '%s\n' "$_jm" | grep -c .)" = "1" ]; then printf '%s\n' "$_jm"; fi
  return 0
}
pem_of() {
  printf '%s\n' "$KJ" | awk -v v="$1" '
    match($0, /^ *"[0-9]+": *\{/) { cur=$0; gsub(/[^0-9]/, "", cur); next }
    cur == v && index($0, "\"public_key\"") { s=$0; sub(/.*"public_key": *"/, "", s); sub(/",? *$/, "", s); gsub(/\\n/, "\n", s); printf "%s", s; exit }'
}
# An EMPTY key (a version that is not in the read) hashes to e3b0c44298fc1c14, the digest of nothing, which has the shape of a fingerprint: it gives no answer at all.
fp_of() {
  _der="$1.der"
  sed '/-----/d' "$1" | tr -d '\n\r ' | base64 -d 2>/dev/null >"$_der" || true
  if [ -s "$_der" ]; then sha256sum <"$_der" | cut -c1-16; fi
  return 0
}

ready() { # STATUS [REASON TEXT]
  printf 'status=%s\nreason=%s\ntext=%s\n' "$1" "${2:-}" "${3:-}" >"$W/sign.ready.tmp" && mv "$W/sign.ready.tmp" "$W/sign.ready"
}
result() { # N STATUS REASON TEXT [EXTRA...]
  _n=$1; _s=$2; _r=$3; _x=$4
  printf 'status=%s\nreason=%s\ntext=%s\n' "$_s" "$_r" "$_x" >"$SQ/$_n.sign.tmp" && mv "$SQ/$_n.sign.tmp" "$SQ/$_n.sign.result"
}

# one read of the key: sets KJ, LATEST, FP, or returns 1 with REASON and TEXT
read_key() {
  login || { REASON=$(reason_of login); TEXT=$(text_of); return 1; }
  KJ=$(bao read -format=json "$BAO_MOUNT/keys/$KEY_NAME" 2>"$ERRF") || { REASON=$(reason_of read); TEXT=$(text_of); return 1; }
  _type=$(json_field type); _sg=$(json_field supports_signing); _ex=$(json_field exportable); LATEST=$(json_field latest_version)
  if [ "$_type" != "ecdsa-p256" ] || [ "$_sg" != "true" ]; then REASON=key_wrong_type; TEXT="the key is type $_type (supports_signing $_sg): it must be ecdsa-p256"; return 1; fi
  if [ "$_ex" != "false" ]; then REASON=key_exportable; TEXT="the key is exportable, so its private half could leave the key service: create it with exportable=false"; return 1; fi
  case "$LATEST" in '' | *[!0-9]*) REASON=unexpected; TEXT="no latest_version in the key read"; return 1 ;; esac
  pem_of "$LATEST" >"$W/sign-key.pem"
  FP=$(fp_of "$W/sign-key.pem")
  case "$FP" in ????????????????) ;; *) REASON=unexpected; TEXT="no public key for version $LATEST in the key read"; return 1 ;; esac
  return 0
}

if [ -z "${BAO_ADDR:-}" ] || [ -z "${KEY_NAME:-}" ]; then
  ready fail not_configured "the key service address or the key name is empty"
elif read_key; then
  ready ok
  echo "sign: ready, key $KEY_NAME.v$LATEST"
else
  ready fail "$REASON" "$TEXT"
  echo "sign: not usable: $REASON: $TEXT"
fi

# a field of the manifest the producer wrote (one field per line)
mfield() { sed -n "s/^\"$2\":\"\([^\"]*\)\",\{0,1\}\$/\1/p" "$1" | head -1; }

do_sign() { # N TASKFILE
  _n=$1
  _file=$(sed -n 's/^file=//p' "$2" | head -1); _origin=$(sed -n 's/^origin=//p' "$2" | head -1)
  case "$_file" in /work/*) ;; *) result "$_n" fail bad_task "the file is not under /work"; return ;; esac
  case "$_file" in *..*) result "$_n" fail bad_task "the file name has .."; return ;; esac
  [ -s "$_file" ] || { result "$_n" fail bad_task "the manifest is missing"; return; }
  case "$_origin" in ????????????????????????????????????????????????????????????????) ;; *) result "$_n" fail bad_task "the chain origin is not 64 hex"; return ;; esac
  case "$_origin" in *[!0-9a-f]*) result "$_n" fail bad_task "the chain origin is not 64 hex"; return ;; esac
  _inst=${INSTALLATION_ID:-}
  [ -n "$_inst" ] || _inst=-
  case "$_inst" in *[!A-Za-z0-9._-]*) result "$_n" fail bad_task "the installation label has other characters than letters, digits, '.', '_' and '-'"; return ;; esac
  # the manifest's sha256 and day are taken from the file itself
  _msha=$(sha256sum "$_file" | cut -c1-64)
  _day=$(mfield "$_file" day)
  case "$_day" in [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;; *) result "$_n" fail bad_task "no day in the manifest"; return ;; esac
  if ! read_key; then result "$_n" fail "$REASON" "$TEXT"; return; fi
  _now=$(date -u +%s)
  printf 'krateo-audit-manifest/v1\nalg=ecdsa-p256-sha256\nkey_id=%s.v%s\nkey_fp=%s\nday=%s\nmanifest_sha256=%s\nchain_origin=%s\ninstallation=%s\nsigned_at_ns=%s000000000\n' \
    "$KEY_NAME" "$LATEST" "$FP" "$_day" "$_msha" "$_origin" "$_inst" "$_now" >"$SQ/$_n.msg"
  _enc=$(base64 <"$SQ/$_n.msg" | tr -d '\n')
  _sig=$(bao write -field=signature "$BAO_MOUNT/sign/$KEY_NAME/sha2-256" input="$_enc" marshaling_algorithm=asn1 key_version="$LATEST" 2>"$ERRF") || { result "$_n" fail "$(reason_of sign)" "$(text_of)"; return; }
  case "$_sig" in
    "vault:v$LATEST:"*) ;;
    *) result "$_n" fail wrong_version "the signature does not name key version $LATEST"; return ;;
  esac
  printf '{\n"schema":"krateo-audit-export-sig/v1",\n"day":"%s",\n"manifest_sha256":"%s",\n"key_id":"%s.v%s",\n"message_b64":"%s",\n"signature":"%s"\n}\n' \
    "$_day" "$_msha" "$KEY_NAME" "$LATEST" "$_enc" "$_sig" >"$SQ/$_n.sig.json"
  printf 'status=ok\nreason=\ntext=\nmanifest=%s\nsigfile=%s/%s.sig.json\n' "$_file" "$SQ" "$_n" >"$SQ/$_n.sign.tmp" && mv "$SQ/$_n.sign.tmp" "$SQ/$_n.sign.result"
  echo "sign: signed the manifest of $_day with $KEY_NAME.v$LATEST"
}

while [ ! -f "$W/sign.end" ]; do
  for _t in "$SQ"/*.task; do
    [ -f "$_t" ] || continue
    _k=${_t##*/}; _k=${_k%.task}
    [ ! -f "$SQ/$_k.sign.result" ] || continue
    if [ "$(sed -n 1p "$W/sign.ready" 2>/dev/null)" != status=ok ]; then
      result "$_k" fail "$(sed -n 's/^reason=//p' "$W/sign.ready")" "the signing step is not usable"
      continue
    fi
    do_sign "$_k" "$_t"
  done
  sleep 0.5
done
exit 0
