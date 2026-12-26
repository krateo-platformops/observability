#!/bin/bash
# Self-test of judge.sh on two short made-up outputs (text only, no cluster, seconds): samples/mutant-nofault.out and samples/mutant-nospan.out have the shape of the real ones.
# Usage: judge-selftest.sh [folder with mutant-nofault.out and mutant-nospan.out, default: samples/ beside this file]. Exit 0 only if every case is as predicted.
here="$(cd "$(dirname "$0")" && pwd)"; d=${1:-$here/samples}; . "$here/judge.sh"; fail=0
t=$(mktemp -d)
exp() { # exp <name> <want 0|1> <judge> <file> <rc>
  local out; out=$($3 "$4" "$5"); local r=$?
  [ "$r" = "$2" ] && echo "PASS  $1 (judge returned $r)" || { echo "FAIL  $1: judge returned $r, wanted $2 ($out)"; fail=1; }; }
exp "saved nofault output is red for the predicted reasons" 0 judge_nofault "$d/mutant-nofault.out" 1
exp "saved nospan output is red for the predicted reasons" 0 judge_nospan "$d/mutant-nospan.out" 1
# the judge must still refuse a wrong output
sed 's/^ok   one: the front opened/FAIL one: the front opened/' "$d/mutant-nospan.out" > $t/a; exp "nospan with the VOID row of one red is refused" 1 judge_nospan $t/a 1
sed 's/^FAIL one: the where counts nothing/ok   one: the where counts nothing/' "$d/mutant-nospan.out" > $t/b; exp "nospan where one is not counted-red is refused" 1 judge_nospan $t/b 1
{ cat "$d/mutant-nospan.out"; echo "FAIL calm: neither where counts anything"; } > $t/c; exp "nospan with an unpredicted FAIL is refused" 1 judge_nospan $t/c 1
exp "nospan with rc 0 is refused" 1 judge_nospan "$d/mutant-nospan.out" 0
sed 's/^FAIL one: the front opened/ok   one: the front opened/' "$d/mutant-nofault.out" > $t/e; exp "nofault with the front of one green is refused" 1 judge_nofault $t/e 1
{ cat "$d/mutant-nofault.out"; echo "FAIL calm: neither where counts anything"; } > $t/f; exp "nofault with an unpredicted FAIL is refused" 1 judge_nofault $t/f 1
sed 's/^ok   calm: no pull failure row/FAIL calm: no pull failure row/' "$d/mutant-nofault.out" > $t/g; exp "nofault with calm red is refused" 1 judge_nofault $t/g 1
rm -rf $t; [ $fail = 0 ] && echo "JUDGE SELF-TEST GREEN" || echo "JUDGE SELF-TEST RED"; exit $fail
