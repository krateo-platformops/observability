#!/bin/sh
# Runs inside the chart's own image (check-docker.py starts it): for every scenario directory under /scen it runs the chart's
# files/check.sh (or the mutant of it in /files) against a fake kubectl and keeps stdout, stderr and the exit status next to the
# scenario. Asserting is the wrapper's job. POSIX sh: the image needs no bash.
FILES="${FILES:-/files}"
cat >/tmp/kubectl <<'K'
#!/bin/sh
# Serves $FAKE_DIR/clusters.json and stores.json. Switches (set in the scenario's env file):
#   FAKE_FAIL_GROUP_DOC / FAKE_FAIL_STORES_DOC   /apis answers, the document of one group does not
#   FAKE_FAIL_DISCOVERY   every --raw read fails                FAKE_NO_CNPG        the Cluster kind is not served
#   FAKE_NO_STORES_KIND   the ObjectStore kind is not served    FAKE_LIST_CLUSTERS_FAILS / FAKE_LIST_STORES_FAILS
#                         the list prints a complete document and still exits 1 (only the exit status says it did not work)
case "$1" in
  get)
    if [ "$2" = --raw ]; then
      [ -n "${FAKE_FAIL_DISCOVERY:-}" ] && exit 1
      case "$3" in
        /apis)
          if [ -n "${FAKE_NO_CNPG:-}" ]; then echo '{"groups":[{"name":"metrics.k8s.io","preferredVersion":{"version":"v1beta1"}}]}'
          else echo '{"groups":[{"name":"metrics.k8s.io","preferredVersion":{"version":"v1beta1"}},{"name":"postgresql.cnpg.io","preferredVersion":{"version":"v1"}},{"name":"barmancloud.cnpg.io","preferredVersion":{"version":"v1"}}]}'; fi ;;
        /apis/postgresql.cnpg.io/v1) [ -n "${FAKE_FAIL_GROUP_DOC:-}" ] && exit 1; echo '{"resources":[{"name":"clusters"},{"name":"clusters/status"},{"name":"backups"},{"name":"poolers"}]}' ;;
        /apis/barmancloud.cnpg.io/v1)
          [ -n "${FAKE_FAIL_STORES_DOC:-}" ] && exit 1
          if [ -n "${FAKE_NO_STORES_KIND:-}" ]; then echo '{"resources":[]}'; else echo '{"resources":[{"name":"objectstores"},{"name":"objectstores/status"}]}'; fi ;;
        *) exit 1 ;;
      esac
      exit 0
    fi
    case "$2" in
      clusters.postgresql.cnpg.io) cat "${FAKE_DIR}/clusters.json"; [ -n "${FAKE_LIST_CLUSTERS_FAILS:-}" ] && exit 1; exit 0 ;;
      objectstores.barmancloud.cnpg.io) cat "${FAKE_DIR}/stores.json"; [ -n "${FAKE_LIST_STORES_FAILS:-}" ] && exit 1; exit 0 ;;
    esac ;;
esac
echo "fake kubectl: unexpected call: $*" >&2; exit 1
K
chmod +x /tmp/kubectl
for d in /scen/*/; do
  d="${d%/}"
  rm -rf "$d/work" "$d/out"; mkdir -p "$d/out"
  # a copy of the scenario's own inputs the script may not write to
  ( [ -f "$d/env" ] && . "$d/env"
    FAKE_DIR="$d" KUBECTL=/tmp/kubectl WORK_DIR="$d/work" CONFIG_JSON="$(cat "$d/config.json")" \
    EVALUATE_JQ="${EVALUATE_JQ_OVERRIDE:-$FILES/evaluate.jq}" \
    sh "$FILES/check.sh" >"$d/out/stdout" 2>"$d/out/stderr"; echo $? >"$d/out/rc" )
  [ -f "$d/out/rc" ] || echo 99 >"$d/out/rc"
done
exit 0
