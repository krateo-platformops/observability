#!/bin/bash
# The two counter-checks of tests/image-pull-registry-kind.py, each judged by judge.sh. Run it after the test itself passed (same machine, same needs: docker, kind, kubectl, helm).
# Usage: run-counter-checks.sh <repo-root> <results folder>     Exit 0 only if both mutants are red for the predicted reasons.
#  nofault: the registry fails nothing (FRONT_FAULTS empty, 2 minutes): the rows that prove the failure happened must turn red, and only the predicted rows.
#  nospan : the alert's where without its span term (4 minutes): one and two are counted, so their "counts nothing" rows are red while the VOID rows stay green.
set -u
root=$(cd "${1:?repo root}" && pwd); R=${2:?results folder}; mkdir -p "$R"; here="$(cd "$(dirname "$0")" && pwd)"; . "$here/judge.sh"; fails=0
w=$(mktemp -d); mkdir "$w/nofault" "$w/nospan"
for m in nofault nospan; do cp -R "$root/charts" "$root/tests" "$w/$m/"; done
( cd "$w/nofault" && FRONT_FAULTS="" OBSERVE=2 python3 -u tests/image-pull-registry-kind.py . ) >"$R/mutant-nofault.out" 2>&1; rc=$?
if j=$(judge_nofault "$R/mutant-nofault.out" $rc); then echo "PASS mutant-nofault is red for the predicted reasons"; else echo "FAIL mutant-nofault: $j"; fails=$((fails+1)); fi
python3 "$here/mutate-nospan.py" "$w/nospan" >"$R/mutant-nospan.out" 2>&1 || { echo "FAIL mutant-nospan: the mutation did not apply"; fails=$((fails+1)); }
( cd "$w/nospan" && OBSERVE=4 python3 -u tests/image-pull-registry-kind.py . ) >>"$R/mutant-nospan.out" 2>&1; rc=$?
if j=$(judge_nospan "$R/mutant-nospan.out" $rc); then echo "PASS mutant-nospan is red for the predicted reasons"; else echo "FAIL mutant-nospan: $j"; fails=$((fails+1)); fi
rm -rf "$w"; [ $fails = 0 ]
