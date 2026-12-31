#!/usr/bin/env bash
# Stages a clean upload for hack/run-suites.sh and prints the command that runs it on a throwaway machine; runs it only
# with --go, and only while the status file says LIVE.
#
#   run-suites-on-machine.sh [options] PROFILE|SUITE ...
#
#   --ref REF         the tree to test (default: the profile's own ref, else HEAD). Only what git archive writes for this
#                     ref goes into the upload: never the working tree, never .git, never an untracked file.
#   --runner-ref REF  where hack/run-suites.sh, hack/final-counts-bench.py and the requirements file come from (default HEAD),
#                     laid over the tree, so a ref that predates them can still be run
#   --extra [NAME=]FILE  one more file for the machine, placed in .extra/ as NAME (default: the file's own name); repeatable.
#                     The suite list names the ones it uses (replprobe.py)
#   --owner NAME      the machine's owner label (or $RUN_SUITES_OWNER); required to print or run the command
#   --size NAME       machine size (default small: 8 vCPU / 32 GB)
#   --hours N         the machine's hard limit in hours (default by profile)
#   --results DIR     where the results come back (default ./suite-results/PROFILE-STAMP)
#   --stage DIR       only build the upload in DIR (must not exist) and scan it; print nothing else
#   --keep            keep the upload directory after --go
#   --go              run the command. Refused unless the first line of the status file is exactly LIVE.
#
# Profiles take their tree from a branch when the work lives there; override with --ref. Names:
#   backup           origin/feat/store-backup          ($RUN_SUITES_REF_BACKUP)
#   url-masking-cpu  origin/feat/mask-url-credentials  ($RUN_SUITES_REF_URL_MASKING_CPU)
#   anything else    HEAD
#
# Variables: RUN_SUITES_TOOL (the machine tool, default ~/krateo/cloud-tools/vmctl/vmctl), RUN_SUITES_STATUS (the status
# file, default ~/krateo/cloud-tools/STATUS), RUN_SUITES_OWNER, GITLEAKS (default gitleaks), GITLEAKS_ALLOW_PATHS (a regular
# expression of upload paths the scan skips: the default is one committed test fixture, an OTLP log whose attribute "key" fields
# the generic-api-key rule takes for keys; everything else, every --extra file included, is scanned).
#
# Exit codes: 0 done (printed, or the run's own result with --go: 1 = a suite failed, 3 = setup failed, see run-suites.sh);
# 2 usage or a bad ref; 4 refused (status not LIVE, or a finding in the upload).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOL="${RUN_SUITES_TOOL:-$HOME/krateo/cloud-tools/vmctl/vmctl}"
STATUS="${RUN_SUITES_STATUS:-$HOME/krateo/cloud-tools/STATUS}"
OWNER="${RUN_SUITES_OWNER:-}"
GITLEAKS="${GITLEAKS:-gitleaks}"
GITLEAKS_ALLOW_PATHS="${GITLEAKS_ALLOW_PATHS:-(^|/)tests/fixtures/gateway-access-log\\.otlp\\.jsonl\$}"
REF=""; RUNNER_REF=HEAD; SIZE=small; HOURS=""; RESULTS=""; STAGE=""; KEEP=0; GO=0
EXTRAS=(); NAMES=()

die() { local c="$1"; shift; printf 'run-suites-on-machine: %s\n' "$*" >&2; exit "$c"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ref) REF="${2:?--ref needs a ref}"; shift ;;
    --runner-ref) RUNNER_REF="${2:?--runner-ref needs a ref}"; shift ;;
    --extra) EXTRAS+=("${2:?--extra needs a file}"); shift ;;
    --owner) OWNER="${2:?--owner needs a name}"; shift ;;
    --size) SIZE="${2:?--size needs a name}"; shift ;;
    --hours) HOURS="${2:?--hours needs a number}"; shift ;;
    --results) RESULTS="${2:?--results needs a directory}"; shift ;;
    --stage) STAGE="${2:?--stage needs a new directory}"; shift ;;
    --keep) KEEP=1 ;;
    --go) GO=1 ;;
    -h|--help) sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die 2 "unknown option $1 (see --help)" ;;
    *) NAMES+=("$1") ;;
  esac
  shift
done
[ "${#NAMES[@]}" -gt 0 ] || die 2 "name at least one profile or suite"

# the refusal comes first: nothing is built, scanned or printed for a run that may not start
if [ "$GO" -eq 1 ]; then
  [ -r "$STATUS" ] || die 4 "refusing --go: the status file $STATUS cannot be read"
  first="$(head -n 1 "$STATUS" | tr -d '\r')"
  [ "$first" = LIVE ] || die 4 "refusing --go: the first line of $STATUS is not exactly LIVE (it is: ${first:0:100})"
  [ -x "$TOOL" ] || die 4 "refusing --go: $TOOL is not an executable"
fi

first_name="${NAMES[0]}"
if [ -z "$REF" ]; then
  case "$first_name" in
    backup) REF="${RUN_SUITES_REF_BACKUP:-origin/feat/store-backup}" ;;
    url-masking-cpu) REF="${RUN_SUITES_REF_URL_MASKING_CPU:-origin/feat/mask-url-credentials}" ;;
    *) REF=HEAD ;;
  esac
fi
if [ -z "$HOURS" ]; then
  case "$first_name" in
    all) HOURS=8 ;; url-masking-cpu) HOURS=1 ;; final-counts|backup) HOURS=2 ;; *) HOURS=3 ;;
  esac
fi
[[ "$HOURS" =~ ^[0-9]+$ ]] || die 2 "--hours must be a whole number"

TREE_SHA="$(git -C "$REPO" rev-parse --verify --quiet "${REF}^{commit}")" || die 2 "ref $REF is not a commit of this repository (git fetch it first)"
RUNNER_SHA="$(git -C "$REPO" rev-parse --verify --quiet "${RUNNER_REF}^{commit}")" || die 2 "runner ref $RUNNER_REF is not a commit of this repository"
for f in "${EXTRAS[@]}"; do [ -f "${f#*=}" ] || die 2 "--extra ${f#*=} is not a file"; done

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
if [ -n "$STAGE" ]; then
  [ ! -e "$STAGE" ] || die 2 "--stage $STAGE exists"
  UP="$STAGE"
else
  UP="$(mktemp -d "${TMPDIR:-/tmp}/suite-run.XXXXXX")"
fi
mkdir -p "$UP"
trap '[ "$GO" -eq 1 ] && [ "$KEEP" -eq 0 ] && rm -rf "$UP"; true' EXIT

# the tree: exactly what git archive writes for the ref (tracked files of that commit, no .git)
git -C "$REPO" archive --format=tar "$TREE_SHA" | tar -x -C "$UP"
# the runner files from the runner ref, laid over the tree
git -C "$REPO" archive --format=tar "$RUNNER_SHA" hack/run-suites.sh hack/final-counts-bench.py hack/run-suites-requirements.txt | tar -x -C "$UP"
# the old charts a clickstack upgrade entry upgrades from, one directory each, read from the commits kind-suites.yaml names
if [ -f "$UP/.github/workflows/kind-suites.yaml" ]; then
  while read -r sha; do
    if git -C "$REPO" cat-file -e "${sha}^{commit}" 2>/dev/null; then
      mkdir -p "$UP/.old/$sha"
      git -C "$REPO" archive --format=tar "$sha" charts/krateo-observability | tar -x -C "$UP/.old/$sha"
    else
      printf 'run-suites-on-machine: warning: commit %s (an old chart for a clickstack upgrade suite) is not in this repository; that suite will fail on the machine\n' "$sha" >&2
    fi
  done < <(grep -oE '^[[:space:]]*- old: [0-9a-f]{40}' "$UP/.github/workflows/kind-suites.yaml" | awk '{print $3}' | sort -u)
fi
if [ "${#EXTRAS[@]}" -gt 0 ]; then
  mkdir -p "$UP/.extra"
  for f in "${EXTRAS[@]}"; do
    case "$f" in *=*) cp "${f#*=}" "$UP/.extra/${f%%=*}" ;; *) cp "$f" "$UP/.extra/$(basename "$f")" ;; esac
  done
fi
printf 'tree %s (%s)\nrunner files %s (%s)\n' "$TREE_SHA" "$REF" "$RUNNER_SHA" "$RUNNER_REF" >"$UP/.run-suites-commit"

[ ! -e "$UP/.git" ] || die 4 "the upload contains .git"
find "$UP" -name .git -prune -print | grep -q . && die 4 "the upload contains a .git"
# scan the upload for secrets; a finding refuses the run
if ! command -v "$GITLEAKS" >/dev/null 2>&1; then die 4 "$GITLEAKS is not installed: the upload cannot be scanned, so it is not sent"; fi
GL_CFG="$(mktemp "${TMPDIR:-/tmp}/gitleaks.XXXXXX")"
printf '[extend]\nuseDefault = true\n\n[[allowlists]]\ndescription = "committed test fixtures"\npaths = ['"'%s'"']\n' "$GITLEAKS_ALLOW_PATHS" >"$GL_CFG"
if "$GITLEAKS" dir --help >/dev/null 2>&1; then scan=("$GITLEAKS" dir --no-banner --redact --config "$GL_CFG" "$UP"); else scan=("$GITLEAKS" detect --no-git --no-banner --redact --config "$GL_CFG" --source "$UP"); fi
if ! "${scan[@]}" >&2; then rm -f "$GL_CFG"; die 4 "gitleaks found something in the upload (above); nothing was sent"; fi
rm -f "$GL_CFG"

if [ -n "$STAGE" ]; then
  printf 'staged %s (tree %s, runner %s); scanned clean\n' "$UP" "$TREE_SHA" "$RUNNER_SHA"
  exit 0
fi

[ -n "$OWNER" ] || die 2 "--owner (or RUN_SUITES_OWNER) names the machine's owner label"
[ -n "$RESULTS" ] || RESULTS="$PWD/suite-results/${first_name}-${STAMP}"
UPNAME="$(basename "$UP")"
REMOTE_CMD="bash /tmp/${UPNAME}/hack/run-suites.sh --out /tmp/results ${NAMES[*]}"
RUN=("$TOOL" run --owner "$OWNER" --size "$SIZE" --hours "$HOURS" --upload "$UP" --results "/tmp/results:${RESULTS}" -- "$REMOTE_CMD")

printf 'upload %s: tree %s, scanned clean, %s files\n' "$UP" "$TREE_SHA" "$(find "$UP" -type f | wc -l | tr -d ' ')"
printf 'command:\n  '; printf '%q ' "${RUN[@]}"; printf '\n'
if [ "$GO" -eq 0 ]; then
  printf 'not run (no --go). The upload stays in %s until you remove it.\n' "$UP"
  trap - EXIT
  exit 0
fi
mkdir -p "$RESULTS"
set +e
"${RUN[@]}"
rc=$?
set -e
[ "$rc" -ne 4 ] || printf 'run-suites-on-machine: the tool exited 4: the machine'"'"'s deletion could not be verified; run its delete command until it returns 0 or 5\n' >&2
printf 'results in %s (exit %s)\n' "$RESULTS" "$rc"
exit "$rc"
