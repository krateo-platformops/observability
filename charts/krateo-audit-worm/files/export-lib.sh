# Shared by export-produce.sh (ClickHouse image, busybox sh) and export-ship.sh (AWS CLI image, bash).
# POSIX sh only.

# sanitize TEXT -> at most 200 characters from a small alphabet. Everything that reaches a log line or a task file
# passes through here, so a store's or a server's error text can neither break the JSON line nor carry a value we never meant to print.
sanitize() { printf '%s' "$1" | tr -c 'A-Za-z0-9 ._:/=,|-' '_' | cut -c1-200; }

# emit_line SEVERITY RESULT REASON TEXT EXTRA   (EXTRA: comma-led "key":"value" pairs built only from values of ours)
# One OTel-shaped JSON line on stdout, as the verifier prints (the collector ships it to otel_logs, the Alerts read it).
emit_line() {
  _ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  _tid=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
  _sid=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')
  case "$1" in
    ERROR) _sn=17 ;;
    WARN) _sn=13 ;;
    *) _sn=9 ;;
  esac
  printf '{"timestamp":"%s","trace_id":"%s","span_id":"%s","severity_text":"%s","severity_number":%s,"body":"audit export %s","attributes":{"event.name":"%s","service.name":"%s","krateo.audit.export.result":"%s","krateo.audit.export.reason":"%s","krateo.audit.export.text":"%s"%s}}\n' \
    "$_ts" "$_tid" "$_sid" "$1" "$_sn" "$2" "${EVENT_NAME:-krateo.audit.export}" "${EVENT_SERVICE:-krateo-audit-exporter}" "$2" "$3" "$(sanitize "$4")" "$5"
}
