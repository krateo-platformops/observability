#!/bin/sh
# shellcheck disable=SC2015
# The export Job's signature check, in the OpenSSL image, holding no credential at all: no database login, no store key, no token. For every signature the signing step
# made (/work/sq/<n>.sign.result, status ok) it checks, against the PINNED public keys of the release (/keys, from export.signing.publicKeys; the database and the key
# service are not sources of keys), that the signature is valid, that the message names the key whose fingerprint it states, that it names THIS manifest (the sha256 is
# computed again here, from the file) and this day, that the key was not past its validUntil, and that it was signed after the day ended. Only then does the producer
# upload it: a signature that does not verify is never written, and a locked object cannot be taken back. The answer is <n>.check.result.
set -u
W=/work
SQ=$W/sq
mkdir -p "$SQ"
trap 'touch "$W/check.exited"' EXIT
mfield() { sed -n "s/^\"$2\":\"\([^\"]*\)\",\{0,1\}\$/\1/p" "$1" | head -1; }
msg_field() { sed -n "s/^$2=//p" "$1" | head -1; }
answer() { printf 'status=%s\nreason=%s\ntext=%s\n' "$2" "${3:-}" "${4:-}" >"$SQ/$1.check.tmp" && mv "$SQ/$1.check.tmp" "$SQ/$1.check.result"; }

check_one() { # N
  _n=$1
  _res="$SQ/$_n.sign.result"
  _man=$(sed -n 's/^manifest=//p' "$_res" | head -1); _sf=$(sed -n 's/^sigfile=//p' "$_res" | head -1)
  [ -s "$_man" ] && [ -s "$_sf" ] || { answer "$_n" fail bad_task "the manifest or the signature object is missing"; return; }
  _b64=$(mfield "$_sf" message_b64); _sig=$(mfield "$_sf" signature)
  printf '%s' "$_b64" | base64 -d >"$SQ/$_n.chk.msg" 2>/dev/null || { answer "$_n" fail signature_invalid "the message is not base64"; return; }
  _m="$SQ/$_n.chk.msg"
  [ "$(sed -n 1p "$_m")" = krateo-audit-manifest/v1 ] || { answer "$_n" fail signature_invalid "the message is not a manifest message"; return; }
  _kid=$(msg_field "$_m" key_id); _kfp=$(msg_field "$_m" key_fp); _day=$(msg_field "$_m" day); _msha=$(msg_field "$_m" manifest_sha256); _sat=$(msg_field "$_m" signed_at_ns)
  case "$_kid" in '' | *[!a-z0-9._-]*) answer "$_n" fail signature_invalid "the key id has other characters than a-z0-9._-"; return ;; esac
  [ "$_msha" = "$(sha256sum "$_man" | cut -c1-64)" ] || { answer "$_n" fail signature_invalid "the message does not name this manifest"; return; }
  [ "$_day" = "$(mfield "$_man" day)" ] || { answer "$_n" fail signature_invalid "the message does not name this day"; return; }
  _pem="/keys/$_kid.pem"
  [ -r "$_pem" ] || { answer "$_n" fail key_unpinned "the key $_kid is not in export.signing.publicKeys: pin it, and the next run signs"; return; }
  _fp=$(openssl pkey -pubin -in "$_pem" -outform DER 2>/dev/null | sha256sum | cut -c1-16 | grep -v '^e3b0c44298fc1c14$' || true)
  [ "$_fp" = "$_kfp" ] || { answer "$_n" fail signature_invalid "the pinned key $_kid has fingerprint $_fp, the message names $_kfp"; return; }
  case "$_sig" in "vault:v${_kid##*.v}:"*) ;; *) answer "$_n" fail signature_invalid "the signature does not name the version of $_kid"; return ;; esac
  printf '%s' "${_sig#vault:v*:}" | base64 -d >"$SQ/$_n.chk.der" 2>/dev/null || { answer "$_n" fail signature_invalid "the signature is not base64"; return; }
  openssl dgst -sha256 -verify "$_pem" -signature "$SQ/$_n.chk.der" "$_m" >/dev/null 2>&1 || { answer "$_n" fail signature_invalid "the signature does not verify against the pinned key $_kid"; return; }
  _exp=$(awk -F'\t' -v k="$_kid" '$1 == k { print $2 }' /keys/validity.tsv 2>/dev/null)
  if [ -n "$_exp" ] && [ "${_sat%000000000}" -gt "$_exp" ] 2>/dev/null; then answer "$_n" fail signature_invalid "the key $_kid was past its validUntil when it signed"; return; fi
  _end=$(mfield "$_man" day_end_ns)
  case "$_sat:$_end" in *[!0-9:]* | :* | *:) answer "$_n" fail signature_invalid "no signing time or day end"; return ;; esac
  [ "$_sat" -ge "$_end" ] 2>/dev/null || { answer "$_n" fail signature_invalid "signed before the day ended"; return; }
  answer "$_n" ok
  echo "check: the signature of $_day verifies against the pinned key $_kid"
}

while [ ! -f "$W/sign.end" ]; do
  for _r in "$SQ"/*.sign.result; do
    [ -f "$_r" ] || continue
    _k=${_r##*/}; _k=${_k%.sign.result}
    [ ! -f "$SQ/$_k.check.result" ] || continue
    [ "$(sed -n 1p "$_r")" = status=ok ] || continue
    check_one "$_k"
  done
  sleep 0.5
done
exit 0
