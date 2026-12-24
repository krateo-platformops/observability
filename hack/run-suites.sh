#!/usr/bin/env bash
# Runs the repository's heavy suites (the ones that need Docker or kind) on a plain Ubuntu 24.04 x86_64 machine:
# 8 vCPU / 32 GB, sudo, outbound HTTPS, nothing installed. It is meant for a throwaway machine, so it installs system
# packages and starts its own Docker daemon. It makes no cloud call of its own: it only talks to package, download and
# image registries.
#
#   run-suites.sh [options] SUITE|PROFILE ...
#
#   --list              print every suite (name, class, time limit, lock group) and the profiles, then exit
#   --dry-run           resolve the names, print what would run, install nothing
#   --check             check the suite list against the tree (every Docker or kind test file has an entry, every entry's
#                       files exist) and the tool pins against the workflows; installs nothing, needs no Docker
#   --out DIR           results directory (default /tmp/results, or $RUN_SUITES_OUT)
#   --jobs N            suites at once, kind suites included (default: min(vCPU/2, GB of memory/4), at least 1)
#   --kind-jobs N       kind suites at once (default 2; never more than --jobs)
#   --timeout SECONDS   time limit of a suite that has no limit of its own in the list (default 1200)
#   --no-install        use the tools already on the machine (they must be the pinned ones for the result to count)
#   --no-prepull        do not pull images first
#   --prepull-extra REF also pull this image (repeatable)
#
# Profiles:
#   all               every Docker and kind suite of this tree (what the check-* and kind-suites workflows run)
#   docker, kind      the suites of one class
#   helm4             the render suites that need Helm 3.20 and Helm 4 side by side
#   backup            every test under charts/krateo-store-backup/tests (from the tree you upload), plus a replicated-table
#                     probe when an extra file named replprobe.py was uploaded
#   final-counts      time and peak memory of SELECT count() ... FINAL on a ReplacingMergeTree at 10, 50 and 70 million rows,
#                     with merges settled and with merges stopped (final-counts.tsv, final-counts-unmerged.tsv)
#   url-masking-cpu   the collector's URL-credential masking CPU measurement (tests/otlp-log-routing-docker.py, ONLY=bench)
#   selftest          four trivial suites (one passes, one fails, one times out, one crashes) that exercise this runner
#
# A suite is one command run from a private copy of the tree. It gets its own log, exit code, duration, peak memory of its
# own process tree (GNU time) and time limit. Nothing is retried: a flaky suite shows as a failure. A timeout, a crash, a
# suite that cannot start and a suite that was still running when the runner was interrupted are all failures.
#
# Parallelism: Docker suites run --jobs at a time, kind suites at most --kind-jobs at a time (and each takes one of the
# --jobs slots). A suite of class `alone` runs by itself, after everything else. Suites with the same lock group never
# run together (the three kind suites that use a fixed cluster name). Every other suite names its containers, networks,
# volumes and kind clusters with a random or process-id suffix and publishes only ports the kernel chose, so they can
# share the Docker daemon; the suites that cannot are the ones listed under "alone" and "group" in --list.
#
# Results (in --out): summary.tsv (suite, result, seconds, attempts, exit_code, peak_rss_mb, class), summary.txt
# (failures first, with the last 40 lines of each failing log), logs/NAME.log.gz, versions.txt (every tool, the commit
# tested and every image with its digest), plus whatever a suite writes there (final-counts.tsv, url-masking-cpu.txt).
#
# Exit codes: 0 every suite passed; 1 at least one suite failed; 2 usage error, unknown suite or failed --check;
# 3 setup failed (a download did not match its checksum, Docker did not start, an image could not be pulled, a registry
# rate limit): nothing was run, which is not a test result.
set -euo pipefail

SELF="${BASH_SOURCE[0]}"
SELF_DIR="$(cd "$(dirname "$SELF")" && pwd)"
ROOT="$(cd "$SELF_DIR/.." && pwd)"

# ----------------------------------------------------------------------------------------------------------------------
# Pins. Each is the version the workflows use (hack/run-suites.sh --check compares them), with the sha256 of the
# artifact, taken from the publisher's own checksum file where it publishes one.
# ----------------------------------------------------------------------------------------------------------------------
DOCKER_VERSION=29.10.2
DOCKER_SHA=6813af07af22b513006ef8c5a06ce9de8e19342274fdd300999ebd11ef5501d9      # docker-<v>.tgz static bundle (no checksum file is published; taken from one download over TLS)
KIND_VERSION=v0.31.0
KIND_SHA=eb244cbafcc157dff60cf68693c14c9a75c4e6e6fedaf9cd71c58117cb93e3fa        # .github/actions/install-kind
KIND_NODE='kindest/node:v1.35.0@sha256:452d707d4862f52530247495d180205e029056831160e22870e37e3f6c1ac31f'   # kind v0.31.0's default
KUBECTL_VERSION=v1.35.12
KUBECTL_SHA=8f92535a14b567adbda5b48f8192105ad42f53027d9b5f9edb869451809917e6     # dl.k8s.io/release/<v>/bin/linux/amd64/kubectl.sha256
HELM_VERSION=v3.19.0                                                             # the `helm` on PATH (kind-suites.yaml and the check-* workflows)
HELM_SHA=a7f81ce08007091b86d8bd696eb4d86b8d0f2e1b9f6c714be62f82f96a594496
HELM3B_VERSION=v3.20.2                                                           # check-helm4-render.yaml
HELM3B_SHA=258e830a9e613c8a7a302d6059b4bb3b9758f2f3e1bb8ea0d707ce10a9a72fea
HELM4_VERSION=v4.3.2
HELM4_SHA=d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983
UNITTEST_VERSION=1.2.1                                                           # .github/actions/install-helm-unittest
UNITTEST_SHA=48e86ecc1467b009630e5954375e5d8494139f73b466df5fe8c04fa45b634939
GO_VERSION=1.26.12                                                               # workflows say "1.26"; this is its latest patch release
GO_SHA=625e6b3f7170876645a980a9c5813c1bba8b3182ba2d06f002b8dcbb599b9f1f
PYTHON_MINOR=3.12                                                                # Ubuntu 24.04's own python3
APT_PACKAGES=(ca-certificates curl git xz-utils pigz iptables iproute2 openssl procps psmisc time tar gzip coreutils python3 python3-venv python3-pip)

TOOLS="${RUN_SUITES_TOOLS:-/opt/run-suites}"
WORK="${RUN_SUITES_WORK:-/var/tmp/run-suites-work}"
DEFAULT_TIMEOUT=1200

# image aliases used by the suite list (only to pull them once, before the suites start)
declare -A IMG=(
  [ch26]='clickhouse/clickhouse-server:26.10.3.7'
  [ch24]='clickhouse/clickhouse-server:24.8.14.39-alpine'
  [py]='python:3.12-alpine'
  [bb]='busybox:1.36'
  [otel]='ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.158.0'
  [kn]="$KIND_NODE"
  [kn132]='kindest/node:v1.32.0'
  [mongo]='quay.io/mongodb/mongodb-community-server:5.0.32-ubi8'
  [minio]='cgr.dev/chainguard/minio@sha256:c20251e189233dc49ed79646784d8ffa01ce5571f9a77754d2a53af0447ab904'
  [mc]='cgr.dev/chainguard/minio-client@sha256:42e12600bb3c827e81f6d65edd19d1f627f781963c614061b8b00d4453b02a86'
  [awscli]='public.ecr.aws/aws-cli/aws-cli:2.44.2'
)

# ----------------------------------------------------------------------------------------------------------------------
# The suite list. name|class|seconds|lock group|images|command   (the command runs in a private copy of the tree)
#   class: docker | kind (creates its own cluster) | kindext (the runner creates the cluster and sets KUBECONFIG) |
#          light (no Docker; counts as a Docker slot) | alone (nothing else runs beside it)
#   seconds: empty = the default limit. A lock group is also the name of the fixed kind cluster the suite creates, and the
#   runner deletes that cluster when the suite ends, so a timeout cannot leave it for the next suite of the group.
# ----------------------------------------------------------------------------------------------------------------------
static_catalog() {
  cat <<'CATALOG'
agent-content-keys|docker|||otel|python3 tests/agent-content-keys-docker.py .
agentgateway-scrape|docker|||ch26 py|python3 tests/agentgateway-scrape-docker.py .
alert-provider-stalled|docker|||ch26|python3 tests/alert-provider-stalled-docker.py .
audit-collector-kind|kind|1800||ch26 otel kn|python3 tests/audit-collector-kind.py .
audit-reconcile-join|docker|||ch26|python3 tests/audit-reconcile-join-docker.py .
audit-worm-e2e|kindext|1800||ch24 kn|bash charts/krateo-audit-worm/tests/e2e-kind.sh
audit-worm-users|docker|||ch26|python3 charts/krateo-audit-worm/tests/users-docker.py
audit-worm-verify|docker|||ch24|charts/krateo-audit-worm/tests/verify-docker.sh
audit-worm-verify-tz|docker|||ch24|SERVER_TZ=Europe/Rome charts/krateo-audit-worm/tests/verify-docker.sh
billing-views|docker|1800||ch26|python3 -I tests/billing-views-docker.py --self-test && python3 tests/billing-views-docker.py .
browser-resource|docker|||otel|python3 tests/browser-resource-docker.py .
budget-ddl-smoke|docker|||ch24|bash ops/budget-alert/tests/smoke-budget-ddl.sh
certificate-expiry-alert|docker|||ch26|python3 tests/certificate-expiry-alert-docker.py .
clickhouse-disk-scrape|docker|||otel py|python3 tests/clickhouse-disk-scrape-docker.py .
clickhouse-users|docker|1800||ch26|python3 tests/clickhouse-users-docker.py .
collector-child-pss-kind|kind|1800||otel kn|python3 tests/collector-child-pss-kind.py .
collector-child-validate|docker|||otel|python3 tests/collector-child-validate-docker.py .
credential-keys|docker|||otel|python3 tests/credential-keys-docker.py .
definition-alerts|docker|||ch26|python3 tests/definition-alerts-docker.py . && python3 tests/reconcile-error-dedup-docker.py .
disk-headroom-alert|docker|||ch26|python3 tests/disk-headroom-alert-docker.py .
export-docker|docker|1800||otel|python3 tests/export-docker.py .
export-identity-kind|kind|2400||otel kn|python3 tests/export-identity-kind.py .
export-senders-isolation|docker|2400||otel|python3 tests/export-senders-isolation-docker.py .
export-senders-routing|docker|||otel|python3 tests/export-senders-routing-docker.py .
filelog-checkpoint|docker|||otel bb|python3 tests/filelog-checkpoint-docker.py .
gateway-audit|docker|||otel|python3 tests/gateway-audit-docker.py .
gateway-refused-hop|docker|||otel|python3 tests/gateway-refused-hop-docker.py .
hyperdx-mongo-credential|docker|||mongo|python3 tests/hyperdx-mongo-credential-docker.py .
llm-usage-writer|docker|||ch26 py|python3 tests/llm-usage-writer-docker.py .
maintenance-sli|docker|||ch26|python3 tests/maintenance-sli-docker.py .
maintenance-sync|docker|||ch26 py|python3 tests/maintenance-sync-docker.py .
mongodb-skip-guard-kind|kind|1800|mongodb-skip-guard|kn|python3 tests/mongodb-skip-guard-kind.py .
otel-dedup-window|docker|||ch26 bb|python3 tests/otel-dedup-window-docker.py .
otel-gateway-e2e|kind|3600||otel kn132|python3 -I tests/otel-gateway-e2e.py --self-test && python3 tests/otel-gateway-render.py . && python3 tests/otel-gateway-e2e.py .
otlp-log-routing|docker|||otel|python3 tests/otlp-log-routing-docker.py .
portal-rollups|docker|1800||ch26|python3 tests/portal-rollups-docker.py .
run-to-completion-readiness|docker|||ch26 py|python3 tests/run-to-completion-readiness-docker.py .
sandbox-verdict|docker|1800||ch26|python3 -I tests/sandbox-verdict-docker.py --self-test && python3 tests/sandbox-verdict-docker.py . && python3 tests/sandbox-verdict-fixture-docker.py .
session-relay-alerts|docker|||ch26|python3 tests/session-relay-alerts-docker.py .
showback-migration|docker|||ch26|python3 tests/showback-migration-docker.py .
sli-span-metrics|docker|||ch26|python3 tests/sli-span-metrics-docker.py .
slo-dashboard-kind|kind|3600|slo-dashboard|ch26 py kn|python3 tests/clickstack-upgrade-kind.py --self-test && python3 tests/slo-dashboard-kind.py
slo-dashboard-sql|docker|||ch26|python3 tests/slo-dashboard-grid.py . && python3 tests/slo-dashboard-sql-docker.py .
slo-rollup-apply|docker|||ch26|python3 charts/krateo-slo-rollup/tests/apply-docker.py .
slo-rollup-e2e|kindext|2400||ch26 kn|bash charts/krateo-slo-rollup/tests/e2e-kind.sh
span-metrics-dimensions|docker|||otel|python3 tests/span-metrics-dimensions-docker.py .
tailsampling|docker|||otel|python3 tests/tailsampling-docker.py . && python3 tests/tailsampling-route-docker.py . && python3 tests/tailsampling-wait-docker.py .
tenant-shipper-docker|docker|1800||otel bb|python3 tests/tenant-shipper-docker.py .
tenant-shipper-kind-checkout|kind|2700||ch26 otel kn|python3 tests/tenant-shipper-pin.py . && SHIPPER_CHART=charts/otel-collector-daemonset python3 tests/tenant-shipper-kind.py .
tenant-shipper-kind-published|kind|2700||ch26 otel kn|SHIPPER_CHART= python3 tests/tenant-shipper-kind.py .
vendor-5xx-alert|docker|||ch26|python3 tests/vendor-5xx-alert-docker.py .
helm4-render|light|||none|python3 tests/helm4-render.py . "$RS_HELM3B" "$RS_HELM4"
helm4-collector-render|light|||none|python3 tests/collector-helm4-render.py . "$RS_HELM3B" "$RS_HELM4"
helm4-tenant-shipper-render|light|||none|BASE_REF=HEAD HELM="$RS_HELM3B" python3 tests/tenant-shipper-render.py . --helm4 "$RS_HELM4"
final-counts|alone|10800||ch26|python3 hack/final-counts-bench.py --out "$RS_RESULTS/final-counts.tsv" && python3 hack/final-counts-bench.py --stop-merges --out "$RS_RESULTS/final-counts-unmerged.tsv"
url-masking-cpu|alone|7200||otel|bash -c 'set -o pipefail; grep -q "def bench_masking" tests/otlp-log-routing-docker.py || { echo "the CPU measurement (bench_masking) is not in this tree: upload the branch that has it" >&2; exit 1; }; ONLY=bench python3 tests/otlp-log-routing-docker.py . | tee "$RS_TMP/bench.out"; n=$(grep -c "^BENCH " "$RS_TMP/bench.out" || true); [ "$n" -ge 2 ] || { echo "expected two BENCH lines, got $n" >&2; exit 1; }; grep "^BENCH " "$RS_TMP/bench.out" > "$RS_RESULTS/url-masking-cpu.txt"'
selftest-pass|selftest|60|||echo "this one passes"
selftest-fail|selftest|60|||echo "this one fails on purpose"; exit 3
selftest-timeout|selftest|3|||sleep 60
selftest-crash|selftest|60|||kill -KILL $$
CATALOG
}

# Suites made from the tree itself: the store-backup tests, and one clickstack upgrade entry per matrix row of kind-suites.yaml
# (its old charts come from "$RS_OLD/<sha>", which the uploader fills; a missing one fails that suite).
dynamic_catalog() {
  local d="$ROOT/charts/krateo-store-backup/tests" f n
  if [ -d "$d" ]; then
    for f in "$d"/backup-*-docker.py; do
      [ -e "$f" ] || continue
      n="$(basename "$f" -docker.py)"
      echo "store-${n}|docker|1800||ch26 minio mc awscli|python3 charts/krateo-store-backup/tests/$(basename "$f")"
    done
    [ -e "$d/e2e-kind.sh" ] && echo "store-backup-e2e|kindext|2400||ch26 minio awscli kn|bash charts/krateo-store-backup/tests/e2e-kind.sh"
    [ -e "$d/render_test.yaml" ] && echo "store-backup-unittest|light|600||none|helm unittest charts/krateo-store-backup"
  fi
  # shellcheck disable=SC2016  # $RS_EXTRA is expanded by the suite's own shell
  [ -e "$ROOT/.extra/replprobe.py" ] && echo 'store-backup-replprobe|docker|900||ch26|python3 "$RS_EXTRA/replprobe.py"'
  local ks="$ROOT/.github/workflows/kind-suites.yaml"
  if [ -e "$ks" ]; then
    awk '
      /^[[:space:]]*- old: [0-9a-f]{40}/ { sha=$3; next }
      /^[[:space:]]*old-tag: / { tag=$2; gsub(/"/, "", tag); next }
      /^[[:space:]]*flags: "/ {
        if (sha != "") {
          fl=$0; sub(/^[[:space:]]*flags: "/, "", fl); sub(/"[[:space:]]*$/, "", fl)
          printf "%s\t%s\t%s\n", sha, tag, fl; sha=""
        }
      }' "$ks" | while IFS=$'\t' read -r sha tag fl; do
      echo "clickstack-upgrade-${sha:0:12}|kind|5400|clickstack-upgrade|ch26 py kn|mkdir -p \"\$RS_TMP/old\" && cp -a \"\$RS_OLD/${sha}/.\" \"\$RS_TMP/old/\" && python3 tests/vendored.py seed-old \"\$RS_TMP/old/charts/krateo-observability\" charts/krateo-observability && python3 tests/clickstack-upgrade-kind.py --from \"\$RS_TMP/old/charts/krateo-observability\" --old-tag ${tag} ${fl}"
    done
  fi
}

CATALOG_FILE=""
build_catalog() {
  CATALOG_FILE="$(mktemp)"
  { static_catalog; dynamic_catalog; [ -n "${RUN_SUITES_EXTRA_CATALOG:-}" ] && cat "$RUN_SUITES_EXTRA_CATALOG"; true; } >"$CATALOG_FILE"
  # a name must be unique: two entries of one name would make a result ambiguous
  local dup
  dup="$(cut -d'|' -f1 "$CATALOG_FILE" | sort | uniq -d | head -1)"
  [ -z "$dup" ] || die 2 "the suite list has two entries named $dup"
}

# ----------------------------------------------------------------------------------------------------------------------
log() { printf '[run-suites %s] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
die() { local c="$1"; shift; printf '[run-suites] ERROR: %s\n' "$*" >&2; exit "$c"; }

SUDO=""
[ "$(id -u)" -eq 0 ] || SUDO="sudo -n"

field() { # field N "line"
  printf '%s\n' "$2" | awk -F'|' -v n="$1" '{print $n}'
}
cat_line() { awk -F'|' -v n="$1" '$1==n{print; exit}' "$CATALOG_FILE"; }
suite_exists() { awk -F'|' -v n="$1" '$1==n{f=1} END{exit !f}' "$CATALOG_FILE"; }

PROFILES="all docker kind helm4 backup final-counts url-masking-cpu selftest"
profile_members() {
  case "$1" in
    all)      awk -F'|' '$2=="docker"||$2=="kind"||$2=="kindext"{print $1}' "$CATALOG_FILE" ;;
    docker)   awk -F'|' '$2=="docker"{print $1}' "$CATALOG_FILE" ;;
    kind)     awk -F'|' '$2=="kind"||$2=="kindext"{print $1}' "$CATALOG_FILE" ;;
    helm4)    awk -F'|' '$1 ~ /^helm4-/{print $1}' "$CATALOG_FILE" ;;
    backup)   awk -F'|' '$1 ~ /^store-backup-/{print $1}' "$CATALOG_FILE" ;;
    final-counts|url-masking-cpu) echo "$1" ;;
    selftest) awk -F'|' '$2=="selftest"{print $1}' "$CATALOG_FILE" ;;
  esac
}
is_profile() { case " $PROFILES " in *" $1 "*) return 0 ;; esac; return 1; }

# ----------------------------------------------------------------------------------------------------------------------
# --check: the list against the tree, the pins against the workflows
# ----------------------------------------------------------------------------------------------------------------------
do_check() {
  local bad=0 f rel
  # 1. every Docker or kind test file of the tree is run by some entry
  while IFS= read -r f; do
    rel="${f#"$ROOT"/}"
    if ! grep -qF -- "$rel" "$CATALOG_FILE" && ! grep -qF -- "tests/$(basename "$rel")" "$CATALOG_FILE"; then
      echo "CHECK FAIL: $rel is a Docker or kind test and no suite runs it" >&2; bad=1
    fi
  done < <(find "$ROOT/tests" "$ROOT"/charts/*/tests "$ROOT"/ops/*/tests -maxdepth 1 -type f \
             \( -name '*-docker.py' -o -name '*-docker.sh' -o -name '*-kind.py' -o -name '*-kind.sh' -o -name 'smoke-*.sh' -o -name 'otel-gateway-e2e.py' \) 2>/dev/null | sort)
  # 2. every file an entry names exists
  local name cmd tok
  while IFS='|' read -r name _ _ _ _ cmd; do
    for tok in $cmd; do
      case "$tok" in
        tests/*.py|tests/*.sh|charts/*/tests/*.py|charts/*/tests/*.sh|ops/*/tests/*.sh|hack/*.py)
          [ -e "$ROOT/$tok" ] || { echo "CHECK FAIL: suite $name runs $tok, which is not in the tree" >&2; bad=1; } ;;
      esac
    done
  done <"$CATALOG_FILE"
  # 3. the pins are the workflows'
  pin() { # pin FILE STRING WHAT
    grep -qF -- "$2" "$ROOT/$1" 2>/dev/null || { echo "CHECK FAIL: $3: $1 does not contain $2" >&2; bad=1; }
  }
  pin .github/actions/install-kind/action.yml "ver=${KIND_VERSION}" "kind version"
  pin .github/actions/install-kind/action.yml "sha=${KIND_SHA}" "kind checksum"
  pin .github/workflows/kind-suites.yaml "$KIND_NODE" "kind node image"
  pin .github/workflows/kind-suites.yaml "version: ${HELM_VERSION}" "helm version"
  pin .github/workflows/check-helm4-render.yaml "HELM3_VERSION: ${HELM3B_VERSION}" "helm 3 (render) version"
  pin .github/workflows/check-helm4-render.yaml "HELM3_SHA256: ${HELM3B_SHA}" "helm 3 (render) checksum"
  pin .github/workflows/check-helm4-render.yaml "HELM4_VERSION: ${HELM4_VERSION}" "helm 4 version"
  pin .github/workflows/check-helm4-render.yaml "HELM4_SHA256: ${HELM4_SHA}" "helm 4 checksum"
  pin .github/actions/install-helm-unittest/action.yml "ver=${UNITTEST_VERSION}" "helm-unittest version"
  pin .github/actions/install-helm-unittest/action.yml "sha=${UNITTEST_SHA}" "helm-unittest checksum"
  pin .github/workflows/check-gateway-audit.yaml "go-version: \"${GO_VERSION%.*}\"" "go minor version"
  pin .github/workflows/check-billing-views.yaml "python-version: \"${PYTHON_MINOR}\"" "python minor version"
  pin .github/workflows/check-sandbox-verdict.yaml "jsonschema==4.23.0 openapi-spec-validator==0.7.1" "sandbox-verdict's packages"
  grep -qE '^(pyyaml|jsonschema|openapi-spec-validator)==' "$SELF_DIR/run-suites-requirements.txt" || { echo "CHECK FAIL: hack/run-suites-requirements.txt has no pins" >&2; bad=1; }
  [ "$bad" -eq 0 ] || die 2 "--check failed"
  log "--check: $(wc -l <"$CATALOG_FILE" | tr -d ' ') suites, every test file has an entry, every entry's files exist, pins match the workflows"
}

# ----------------------------------------------------------------------------------------------------------------------
# Install
# ----------------------------------------------------------------------------------------------------------------------
fetch() { # fetch URL DEST SHA256
  local url="$1" dest="$2" sha="$3" try
  for try in 1 2 3 4; do
    if curl -fsSL --connect-timeout 20 --retry 3 --retry-all-errors -o "$dest" "$url"; then
      if echo "${sha}  ${dest}" | sha256sum -c - >/dev/null 2>&1; then return 0; fi
      die 3 "checksum mismatch for $url (wanted $sha, got $(sha256sum "$dest" | cut -d' ' -f1)); nothing was installed from it"
    fi
    sleep $((try * 5))
  done
  die 3 "could not download $url"
}

have_version() { # have_version "cmd" "pattern"
  local out; out="$(eval "$1" 2>&1 || true)"; printf '%s' "$out" | grep -qE -- "$2"
}

install_apt() {
  local missing=() p
  for p in "${APT_PACKAGES[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
  if [ "${#missing[@]}" -gt 0 ]; then
    log "apt: ${missing[*]}"
    export DEBIAN_FRONTEND=noninteractive
    $SUDO apt-get -o DPkg::Lock::Timeout=300 -o Acquire::Retries=5 update -qq
    $SUDO apt-get -o DPkg::Lock::Timeout=300 -o Acquire::Retries=5 install -y -qq --no-install-recommends "${missing[@]}"
  fi
  have_version "python3 --version" "^Python ${PYTHON_MINOR}\." || die 3 "python3 is not ${PYTHON_MINOR} (this runner is for Ubuntu 24.04): $(python3 --version 2>&1)"
}

install_docker() {
  if docker info >/dev/null 2>&1; then log "docker: a daemon is already running ($(docker version --format '{{.Server.Version}}' 2>/dev/null)); using it"; return; fi
  if ! have_version "docker --version" "version ${DOCKER_VERSION},"; then
    log "docker ${DOCKER_VERSION}: static bundle"
    local t="$WORK/dl"; mkdir -p "$t"
    fetch "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_VERSION}.tgz" "$t/docker.tgz" "$DOCKER_SHA"
    $SUDO tar -xzf "$t/docker.tgz" -C /usr/local/bin --strip-components=1 --no-same-owner
  fi
  log "docker: starting dockerd"
  $SUDO mkdir -p /etc/docker /var/lib/docker
  $SUDO sh -c "nohup dockerd -G '$(id -gn)' --log-level warn --default-address-pool base=172.24.0.0/13,size=24 >'$WORK/dockerd.log' 2>&1 &"
  local i
  for i in $(seq 1 90); do docker info >/dev/null 2>&1 && break; sleep 1; done
  docker info >/dev/null 2>&1 || { tail -20 "$WORK/dockerd.log" >&2 || true; die 3 "dockerd did not come up in 90 s"; }
}

install_tools() {
  [ "$(uname -m)" = x86_64 ] || die 3 "this runner pins linux amd64 binaries; this machine is $(uname -m)"
  mkdir -p "$WORK"
  $SUDO mkdir -p "$TOOLS"; $SUDO chown "$(id -u):$(id -g)" "$TOOLS"
  install_apt
  install_docker
  local t="$WORK/dl"; mkdir -p "$t"
  if ! have_version "kind version" "^kind ${KIND_VERSION} "; then
    log "kind ${KIND_VERSION}"
    fetch "https://github.com/kubernetes-sigs/kind/releases/download/${KIND_VERSION}/kind-linux-amd64" "$t/kind" "$KIND_SHA"
    $SUDO install -m 0755 "$t/kind" /usr/local/bin/kind
  fi
  if ! have_version "kubectl version --client" "Client Version: ${KUBECTL_VERSION}"; then
    log "kubectl ${KUBECTL_VERSION}"
    fetch "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" "$t/kubectl" "$KUBECTL_SHA"
    $SUDO install -m 0755 "$t/kubectl" /usr/local/bin/kubectl
  fi
  local v sha dir
  if ! have_version "helm version --template '{{.Version}}'" "^${HELM_VERSION}\$"; then
    log "helm ${HELM_VERSION}"
    fetch "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" "$t/helm3.tgz" "$HELM_SHA"
    mkdir -p "$t/helm3" && tar -xzf "$t/helm3.tgz" -C "$t/helm3"
    $SUDO install -m 0755 "$t/helm3/linux-amd64/helm" /usr/local/bin/helm
  fi
  for v in "3b:${HELM3B_VERSION}:${HELM3B_SHA}" "4:${HELM4_VERSION}:${HELM4_SHA}"; do
    IFS=: read -r _ ver sha <<<"$v"
    dir="$TOOLS/helm-${ver}"
    if [ ! -x "$dir/helm" ] || ! "$dir/helm" version --template '{{.Version}}' 2>/dev/null | grep -q "^${ver}\$"; then
      log "helm ${ver} (side by side)"
      fetch "https://get.helm.sh/helm-${ver}-linux-amd64.tar.gz" "$t/helm-${ver}.tgz" "$sha"
      mkdir -p "$dir" && tar -xzf "$t/helm-${ver}.tgz" -C "$dir" --strip-components=1
    fi
  done
  if ! helm plugin list 2>/dev/null | grep -qE "^unittest[[:space:]]+${UNITTEST_VERSION}[[:space:]]"; then
    log "helm-unittest ${UNITTEST_VERSION}"
    fetch "https://github.com/helm-unittest/helm-unittest/releases/download/v${UNITTEST_VERSION}/helm-unittest-linux-amd64-${UNITTEST_VERSION}.tgz" "$t/unittest.tgz" "$UNITTEST_SHA"
    dir="$(helm env HELM_PLUGINS)/helm-unittest"; rm -rf "$dir"; mkdir -p "$dir"; tar -xzf "$t/unittest.tgz" -C "$dir"
    helm plugin list | grep -qE "^unittest[[:space:]]+${UNITTEST_VERSION}[[:space:]]" || die 3 "helm-unittest ${UNITTEST_VERSION} did not register"
  fi
  if ! have_version "$TOOLS/go/bin/go version" "go${GO_VERSION} "; then
    log "go ${GO_VERSION}"
    fetch "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" "$t/go.tgz" "$GO_SHA"
    rm -rf "$TOOLS/go"; tar -xzf "$t/go.tgz" -C "$TOOLS"
  fi
  if [ ! -x "$TOOLS/venv/bin/python3" ] || ! "$TOOLS/venv/bin/python3" -c 'import yaml, jsonschema, openapi_spec_validator' 2>/dev/null; then
    log "python packages (hash-checked)"
    python3 -m venv "$TOOLS/venv"
    "$TOOLS/venv/bin/pip" install -q --disable-pip-version-check --require-hashes --only-binary=:all: -r "$SELF_DIR/run-suites-requirements.txt"
  fi
  # several kind clusters at once need more inotify instances than the default (kind's own known-issues page)
  $SUDO sysctl -qw fs.inotify.max_user_instances=1024 fs.inotify.max_user_watches=1048576 >/dev/null 2>&1 \
    || log "warning: could not raise the inotify limits; kind suites running together may fail with 'too many open files'"
}

setup_env() {
  export PATH="$TOOLS/venv/bin:$TOOLS/go/bin:/usr/local/bin:$PATH"
  export GOPATH="$WORK/gopath" GOCACHE="$WORK/gocache"
  export RS_HELM3B="$TOOLS/helm-${HELM3B_VERSION}/helm" RS_HELM4="$TOOLS/helm-${HELM4_VERSION}/helm"
  export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
}

# ----------------------------------------------------------------------------------------------------------------------
# Pull images once
# ----------------------------------------------------------------------------------------------------------------------
pull_one() { # pull_one REF  -> 0, or exits 3 on a rate limit or a failure that survived its retries
  local ref="$1" try out
  for try in 1 2 3 4; do
    if out="$(docker pull -q "$ref" 2>&1)"; then return 0; fi
    if printf '%s' "$out" | grep -qiE 'toomanyrequests|429|rate limit'; then
      die 3 "REGISTRY RATE LIMIT (HTTP 429) pulling $ref. This is not a test result: no suite was run. Wait, or log in to the registry (RUN_SUITES_REGISTRY_USER and RUN_SUITES_REGISTRY_TOKEN_FILE), then run again. Registry said: $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-300)"
    fi
    log "pull $ref failed (attempt $try of 4): $(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)"
    sleep $((try * try * 5))
  done
  die 3 "could not pull $ref after 4 attempts"
}

prepull() {
  if [ -n "${RUN_SUITES_REGISTRY_USER:-}" ] && [ -n "${RUN_SUITES_REGISTRY_TOKEN_FILE:-}" ]; then
    docker login -u "$RUN_SUITES_REGISTRY_USER" --password-stdin <"$RUN_SUITES_REGISTRY_TOKEN_FILE" >/dev/null || die 3 "registry login failed"
  fi
  local want=() s a line
  for s in "${SELECTED[@]}"; do
    line="$(cat_line "$s")"
    for a in $(field 5 "$line"); do
      [ "$a" = none ] && continue
      [ -n "${IMG[$a]:-}" ] || die 2 "suite $s names the image alias $a, which is not defined"
      want+=("${IMG[$a]}")
    done
  done
  want+=("${PREPULL_EXTRA[@]}")
  local imgs; imgs="$(printf '%s\n' "${want[@]}" | sed '/^$/d' | sort -u)"
  [ -n "$imgs" ] || return 0
  log "pulling $(printf '%s\n' "$imgs" | wc -l | tr -d ' ') image(s)"
  while IFS= read -r a; do pull_one "$a"; done <<<"$imgs"
}

# ----------------------------------------------------------------------------------------------------------------------
# Running one suite
# ----------------------------------------------------------------------------------------------------------------------
TIMEOUT_BIN="${RUN_SUITES_TIMEOUT_BIN:-timeout}"
TIME_BIN=""   # set after the install: GNU time comes from the apt package of the same name

run_suite() { # runs in a background subshell; writes $dir/result as "rc seconds rss_kb"
  local name="$1" class="$2" limit="$3" group="$4" cmd="$5"
  local dir="$WORK/suites/$name" start rc=0 rss=""
  $SUDO rm -rf "$dir"; mkdir -p "$dir/tmp" "$dir/tree"
  start="$(date +%s)"
  {
    echo "== suite $name ($class, limit ${limit}s) started $(date -u +%FT%TZ)"
    # a private copy of the tree: a suite that writes into it cannot disturb another
    tar -C "$ROOT" --exclude=./.old --exclude=./.extra -cf - . | tar -C "$dir/tree" -xf -
  } >"$dir/log" 2>&1 || { echo "== could not prepare the suite's tree" >>"$dir/log"; rc=125; }
  if [ "$rc" -eq 0 ]; then
    local cluster="" inner="$cmd"
    export RS_ROOT="$ROOT" RS_TREE="$dir/tree" RS_OLD="$ROOT/.old" RS_EXTRA="$ROOT/.extra" RS_RESULTS="$OUT" RS_SUITE="$name" RS_TMP="$dir/tmp" TMPDIR="$dir/tmp"
    if [ "$class" = kindext ]; then
      cluster="rs-$(printf '%s' "$name" | cksum | cut -d' ' -f1)"
      export KUBECONFIG="$dir/kubeconfig"
      inner="kind create cluster --name $cluster --kubeconfig $dir/kubeconfig --wait 120s --image '$KIND_NODE' && { $cmd ; }"
    fi
    set +e
    # shellcheck disable=SC2086
    ( cd "$dir/tree" && exec ${TIME_BIN:+$TIME_BIN -f %M -o "$dir/rss"} "$TIMEOUT_BIN" -k 30 "$limit" bash -c "set -euo pipefail; $inner" ) >>"$dir/log" 2>&1
    rc=$?
    set -e
    [ "$rc" -ne 124 ] || echo "== TIMED OUT: the suite was stopped after ${limit}s and counts as a failure" >>"$dir/log"
    if [ "$class" = kindext ]; then kind delete cluster --name "$cluster" --kubeconfig "$dir/kubeconfig" >>"$dir/log" 2>&1 || true; fi
    if [ -n "$group" ] && [ "$class" = kind ]; then kind delete cluster --name "$group" >>"$dir/log" 2>&1 || true; fi
    [ -r "$dir/rss" ] && rss="$(tail -1 "$dir/rss" | tr -dc 0-9)"
  fi
  # the tree copy and the scratch directory can hold root-owned files from the suite's containers; only the log is kept
  $SUDO rm -rf "$dir/tree" "$dir/tmp" 2>/dev/null || true
  echo "$rc $(( $(date +%s) - start )) ${rss:-0}" >"$dir/result.tmp"
  mv "$dir/result.tmp" "$dir/result"
}

# ----------------------------------------------------------------------------------------------------------------------
# Scheduling
# ----------------------------------------------------------------------------------------------------------------------
declare -A S_CLASS S_LIMIT S_GROUP S_CMD S_PID
PENDING=(); RUNNING=()

load_selected() {
  local s line
  for s in "${SELECTED[@]}"; do
    line="$(cat_line "$s")"
    S_CLASS[$s]="$(field 2 "$line")"
    S_LIMIT[$s]="$(field 3 "$line")"; [ -n "${S_LIMIT[$s]}" ] || S_LIMIT[$s]="$DEFAULT_TIMEOUT"
    S_GROUP[$s]="$(field 4 "$line")"
    S_CMD[$s]="$(printf '%s\n' "$line" | awk -F'|' '{c=$6; for(i=7;i<=NF;i++) c=c "|" $i; print c}')"
  done
}

order_pending() { # kind first (longest), then the rest, `alone` last
  local s
  for s in "${SELECTED[@]}"; do [ "${S_CLASS[$s]}" = kind ] || [ "${S_CLASS[$s]}" = kindext ] && PENDING+=("$s"); done
  for s in "${SELECTED[@]}"; do case "${S_CLASS[$s]}" in kind|kindext|alone) ;; *) PENDING+=("$s") ;; esac; done
  for s in "${SELECTED[@]}"; do [ "${S_CLASS[$s]}" = alone ] && PENDING+=("$s"); done
  return 0
}

collect_finished() {
  local still=() s
  for s in "${RUNNING[@]}"; do
    if [ -e "$WORK/suites/$s/result" ]; then
      log "finished $s: $(cat "$WORK/suites/$s/result")"
    elif ! kill -0 "${S_PID[$s]}" 2>/dev/null; then
      echo "255 0 0" >"$WORK/suites/$s/result"   # the wrapper died without a result: a crash, never a pass
      echo "== the suite's wrapper process vanished without writing a result" >>"$WORK/suites/$s/log"
      log "finished $s: wrapper vanished"
    else
      still+=("$s")
    fi
  done
  RUNNING=("${still[@]}")
}

can_start() { # can_start SUITE
  local s="$1" r nk=0 n="${#RUNNING[@]}" c="${S_CLASS[$1]}"
  for r in "${RUNNING[@]}"; do
    [ "${S_CLASS[$r]}" = alone ] && return 1
    case "${S_CLASS[$r]}" in kind|kindext) nk=$((nk + 1)) ;; esac
    if [ -n "${S_GROUP[$s]}" ] && [ "${S_GROUP[$s]}" = "${S_GROUP[$r]}" ]; then return 1; fi
  done
  case "$c" in
    alone) [ "$n" -eq 0 ] ;;
    kind|kindext) [ "$n" -lt "$JOBS" ] && [ "$nk" -lt "$KIND_JOBS" ] ;;
    *) [ "$n" -lt "$JOBS" ] ;;
  esac
}

schedule() {
  local waiting s next
  while [ "${#PENDING[@]}" -gt 0 ] || [ "${#RUNNING[@]}" -gt 0 ]; do
    next=()
    for s in "${PENDING[@]}"; do
      if can_start "$s"; then
        log "start $s (${S_CLASS[$s]}, limit ${S_LIMIT[$s]}s; running $((${#RUNNING[@]} + 1)))"
        run_suite "$s" "${S_CLASS[$s]}" "${S_LIMIT[$s]}" "${S_GROUP[$s]}" "${S_CMD[$s]}" &
        S_PID[$s]=$!; RUNNING+=("$s")
      else
        next+=("$s")
      fi
    done
    PENDING=("${next[@]}")
    [ "${#RUNNING[@]}" -gt 0 ] || { [ "${#PENDING[@]}" -eq 0 ] || die 3 "scheduler has nothing running and cannot start ${PENDING[*]}"; }
    waiting="${#RUNNING[@]}"
    [ "$waiting" -gt 0 ] && { wait -n 2>/dev/null || true; }
    collect_finished
  done
}

# ----------------------------------------------------------------------------------------------------------------------
# Results
# ----------------------------------------------------------------------------------------------------------------------
write_versions() {
  {
    echo "date_utc: $(date -u +%FT%TZ)"
    echo "commit_tested: $(cat "$ROOT/.run-suites-commit" 2>/dev/null || echo 'unknown (no .run-suites-commit in the upload)')"
    echo "os: $(grep -E '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"') kernel $(uname -r) $(uname -m)"
    echo "cpus: $(nproc) memory_mb: $(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)"
    echo "--- tools"
    docker version --format 'docker client {{.Client.Version}} server {{.Server.Version}} api {{.Server.APIVersion}}' 2>&1 || true
    docker info --format 'storage driver {{.Driver}}, cgroup {{.CgroupVersion}}, runc {{.RuncCommit.ID}}, containerd {{.ContainerdCommit.ID}}' 2>&1 || true
    kind version 2>&1 || true
    kubectl version --client 2>&1 | head -1 || true
    echo "helm $(helm version --template '{{.Version}}' 2>&1) (on PATH)"
    echo "helm $("$RS_HELM3B" version --template '{{.Version}}' 2>&1) and $("$RS_HELM4" version --template '{{.Version}}' 2>&1) (side by side)"
    helm plugin list 2>&1 | grep -E '^(NAME|unittest)' || true
    go version 2>&1 || true
    python3 --version 2>&1; git --version
    echo "--- python packages"
    python3 -m pip freeze 2>&1 || true
    echo "--- images (docker images --digests)"
    docker images --digests --no-trunc --format '{{.Repository}}:{{.Tag}} {{.Digest}} {{.ID}}' 2>&1 | sort || true
  } >"$OUT/versions.txt" 2>&1
}

write_results() {
  local s f rc secs rss result tmp="$WORK/summary.rows" n_fail=0 n_pass=0 n_total=0
  : >"$tmp"
  for s in "${SELECTED[@]}"; do
    n_total=$((n_total + 1))
    if [ -e "$WORK/suites/$s/result" ]; then
      read -r rc secs rss <"$WORK/suites/$s/result"
      if [ "$rc" -eq 0 ]; then result=PASS
      elif [ "$rc" -eq 124 ] || { { [ "$rc" -eq 137 ] || [ "$rc" -eq 143 ]; } && [ "$secs" -ge "${S_LIMIT[$s]}" ]; }; then result=TIMEOUT
      elif [ "$rc" -gt 128 ] && [ "$rc" -ne 255 ]; then result=CRASH
      else result=FAIL; fi
    else
      rc=-; secs=0; rss=0; result=NOT-RUN   # still pending or running when the runner stopped: a failure, never a skip
      [ -d "$WORK/suites/$s" ] || { mkdir -p "$WORK/suites/$s"; echo "== never started" >"$WORK/suites/$s/log"; }
      echo "== NOT FINISHED: the runner stopped before this suite did" >>"$WORK/suites/$s/log"
    fi
    [ "$result" = PASS ] && n_pass=$((n_pass + 1)) || n_fail=$((n_fail + 1))
    printf '%s\t%s\t%s\t1\t%s\t%s\t%s\n' "$s" "$result" "$secs" "$rc" "$(( ${rss:-0} / 1024 ))" "${S_CLASS[$s]}" >>"$tmp"
  done
  { printf 'suite\tresult\tseconds\tattempts\texit_code\tpeak_rss_mb\tclass\n'
    awk -F'\t' '$2!="PASS"' "$tmp" | sort -t$'\t' -k1,1
    awk -F'\t' '$2=="PASS"' "$tmp" | sort -t$'\t' -k1,1; } >"$OUT/summary.tsv"
  mkdir -p "$OUT/logs"
  {
    echo "run-suites: $n_total suite(s), $n_pass passed, $n_fail failed. Commit: $(cat "$ROOT/.run-suites-commit" 2>/dev/null || echo unknown)"
    echo "Results in $OUT. No suite was retried; peak_rss_mb is the largest process of the suite's own tree (its containers are not counted)."
    if [ -s "$WORK/memavail.min" ]; then echo "Machine memory in use at its peak (all suites together): $(cat "$WORK/memavail.min") MB of $(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo)."; fi
    if [ "$n_fail" -gt 0 ]; then
      echo; echo "FAILED:"
      awk -F'\t' 'NR>1 && $2!="PASS" {printf "  %-9s %-40s %6ss exit %s\n", $2, $1, $3, $5}' "$OUT/summary.tsv"
      echo
      awk -F'\t' 'NR>1 && $2!="PASS" {print $1}' "$OUT/summary.tsv" | while read -r s; do
        echo "---- $s: last 40 lines of its log"
        tail -40 "$WORK/suites/$s/log"
        if grep -qiE 'toomanyrequests|429 Too Many|rate limit' "$WORK/suites/$s/log"; then
          echo "NOTE: this log mentions a registry rate limit; the failure may be the registry, not the test. Run it again later or log in to the registry."
        fi
        echo
      done
    fi
    echo "PASSED:"
    awk -F'\t' 'NR>1 && $2=="PASS" {printf "  %-40s %6ss %6s MB\n", $1, $3, $6}' "$OUT/summary.tsv"
    for f in "$OUT"/*.tsv "$OUT"/*.txt; do
      case "$f" in */summary.tsv|*/summary.txt|*/versions.txt|*/leftovers.txt) ;; *) [ -e "$f" ] && echo "Also written: $f" ;; esac
    done
  } >"$OUT/summary.txt"
  for s in "${SELECTED[@]}"; do gzip -9 -c "$WORK/suites/$s/log" >"$OUT/logs/$s.log.gz"; done
  {
    echo "--- containers left behind (docker ps -a)"; docker ps -a --format '{{.Names}} {{.Status}}' 2>&1 | head -50 || true
    echo "--- kind clusters left behind"; kind get clusters 2>&1 | head -20 || true
    echo "--- networks left behind"; docker network ls --format '{{.Name}}' 2>&1 | grep -vE '^(bridge|host|none|kind)$' | head -50 || true
  } >"$OUT/leftovers.txt" 2>&1
  [ "$n_fail" -eq 0 ]
}

# ----------------------------------------------------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------------------------------------------------
OUT="${RUN_SUITES_OUT:-/tmp/results}"
JOBS=""; KIND_JOBS=2; DO_INSTALL=1; DO_PREPULL=1; DRY=0; LIST=0; CHECK=0
NAMES=(); PREPULL_EXTRA=()

while [ $# -gt 0 ]; do
  case "$1" in
    --list) LIST=1 ;;
    --dry-run) DRY=1 ;;
    --check) CHECK=1 ;;
    --out) OUT="${2:?--out needs a directory}"; shift ;;
    --jobs) JOBS="${2:?--jobs needs a number}"; shift ;;
    --kind-jobs) KIND_JOBS="${2:?--kind-jobs needs a number}"; shift ;;
    --timeout) DEFAULT_TIMEOUT="${2:?--timeout needs seconds}"; shift ;;
    --no-install) DO_INSTALL=0 ;;
    --no-prepull) DO_PREPULL=0 ;;
    --prepull-extra) PREPULL_EXTRA+=("${2:?--prepull-extra needs an image}"); shift ;;
    -h|--help) sed -n '2,/^set -euo/p' "$SELF" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die 2 "unknown option $1 (see --help)" ;;
    *) NAMES+=("$1") ;;
  esac
  shift
done
[[ "$DEFAULT_TIMEOUT" =~ ^[0-9]+$ ]] || die 2 "--timeout must be a number of seconds"
[[ "$KIND_JOBS" =~ ^[1-9][0-9]*$ ]] || die 2 "--kind-jobs must be a positive number"
if [ -z "$JOBS" ]; then
  cpus="$(nproc 2>/dev/null || echo 2)"; gb="$(awk '/MemTotal/{printf "%d", $2/1048576}' /proc/meminfo 2>/dev/null || echo 8)"
  JOBS=$(( cpus / 2 )); [ $(( gb / 4 )) -lt "$JOBS" ] && JOBS=$(( gb / 4 )); [ "$JOBS" -ge 1 ] || JOBS=1
fi
[[ "$JOBS" =~ ^[1-9][0-9]*$ ]] || die 2 "--jobs must be a positive number"
[ "$KIND_JOBS" -le "$JOBS" ] || KIND_JOBS="$JOBS"

build_catalog
trap 'rm -f "$CATALOG_FILE"' EXIT

if [ "$LIST" -eq 1 ]; then
  printf '%-34s %-9s %7s  %-22s %s\n' SUITE CLASS SECONDS GROUP IMAGES
  sort -t'|' -k1,1 "$CATALOG_FILE" | while IFS='|' read -r n c t g i _; do printf '%-34s %-9s %7s  %-22s %s\n' "$n" "$c" "${t:-$DEFAULT_TIMEOUT}" "$g" "$i"; done
  echo; echo "profiles: $PROFILES"
  exit 0
fi
if [ "$CHECK" -eq 1 ]; then do_check; exit 0; fi

[ "${#NAMES[@]}" -gt 0 ] || die 2 "name at least one suite or profile (--list shows them)"
SELECTED=()
for n in "${NAMES[@]}"; do
  if is_profile "$n"; then
    mapfile -t members < <(profile_members "$n")
    [ "${#members[@]}" -gt 0 ] || die 2 "profile $n has no suites in this tree (backup needs charts/krateo-store-backup/tests; upload the branch that has it)"
    SELECTED+=("${members[@]}")
  elif suite_exists "$n"; then
    SELECTED+=("$n")
  else
    die 2 "unknown suite or profile '$n' (--list shows them)"
  fi
done
mapfile -t SELECTED < <(printf '%s\n' "${SELECTED[@]}" | awk '!seen[$0]++')
# suites that name no image (the self-test) need no tool: nothing is installed or pulled for them
needs_tools=0; for s in "${SELECTED[@]}"; do [ -z "$(field 5 "$(cat_line "$s")")" ] || needs_tools=1; done
if [ "$needs_tools" -eq 0 ]; then DO_INSTALL=0; DO_PREPULL=0; fi
load_selected

if [ "$DRY" -eq 1 ]; then
  echo "would run ${#SELECTED[@]} suite(s): jobs=$JOBS kind-jobs=$KIND_JOBS default-timeout=${DEFAULT_TIMEOUT}s out=$OUT install=$DO_INSTALL prepull=$DO_PREPULL"
  for s in "${SELECTED[@]}"; do printf '  %-34s %-9s %6ss group=%s\n    %s\n' "$s" "${S_CLASS[$s]}" "${S_LIMIT[$s]}" "${S_GROUP[$s]:--}" "${S_CMD[$s]}"; done
  exit 0
fi

mkdir -p "$OUT" "$WORK"
# files a suite's containers made as root are removed with sudo: an earlier run on this machine may have left some
$SUDO rm -rf "$WORK/suites"; mkdir -p "$WORK/suites"
rm -f "$OUT"/summary.* "$OUT"/versions.txt "$OUT"/leftovers.txt
if [ "$DO_INSTALL" -eq 1 ]; then install_tools; fi
setup_env
if [ -x /usr/bin/time ] && /usr/bin/time -f %M true >/dev/null 2>&1; then TIME_BIN=/usr/bin/time; fi
command -v "$TIMEOUT_BIN" >/dev/null 2>&1 || die 3 "no $TIMEOUT_BIN on this machine (GNU coreutils)"
if [ "$needs_tools" -eq 1 ]; then
  docker info >/dev/null 2>&1 || die 3 "docker is not running (install without --no-install, or start it)"
  if [ ! -d "$ROOT/.git" ]; then
    # a throwaway repository, so that suites that read git state (HEAD, ls-files) have one; it is not the upload's history
    git -C "$ROOT" init -q && git -C "$ROOT" add -A >/dev/null 2>&1 \
      && git -C "$ROOT" -c user.name=run-suites -c user.email=run-suites@example.invalid -c commit.gpgsign=false commit -q -m "tree under test" >/dev/null
  fi
  [ "$DO_PREPULL" -eq 0 ] || prepull
fi

# peak memory of the machine: the lowest MemAvailable seen, sampled every 5 s
( min=""; while sleep 5; do v="$(awk '/MemAvailable/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)"; t="$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null)"
    [ -n "$v" ] && { [ -z "$min" ] || [ "$v" -lt "$min" ]; } && { min="$v"; echo $((t - min)) >"$WORK/memavail.min"; }; done ) &
SAMPLER=$!
rm -f "$WORK/memavail.min"

finish() {
  kill "$SAMPLER" 2>/dev/null || true
  local s
  for s in "${RUNNING[@]}"; do kill -TERM "${S_PID[$s]}" 2>/dev/null || true; done
  return 0
}
trap 'finish; rm -f "$CATALOG_FILE"; write_versions || true; write_results || true; exit 130' INT TERM

order_pending
log "running ${#SELECTED[@]} suite(s): jobs=$JOBS kind-jobs=$KIND_JOBS out=$OUT"
schedule
finish
write_versions
rc=0
write_results || rc=1
cat "$OUT/summary.txt"
exit "$rc"
