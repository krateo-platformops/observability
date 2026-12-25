# The judges of the two counter-checks (mutants), as functions. Input: the output file of the mutated test and its exit code. Each prints its reasons and returns 0 only if the mutant was red for exactly the predicted reasons.
# The test prints its rows as "ok   <text>" or "FAIL <text>" (never "PASS"): the pr2 judge looked for "PASS" and so judged both counter-checks red although they were right.
judge_nofault() { # judge_nofault <file> <rc>: the registry fails nothing; the VOID rows of one and two must turn red, and only the predicted rows
  local f=$1 rc=$2 bad ok=1
  bad=$(grep '^FAIL ' "$f" | grep -vc "the front opened\|carry a failed pull image row\|the failure lasted under\|recorded the failed pull twice\|control, the where of before\|^FAIL wrong:")
  [ "$rc" = 1 ] || { echo "rc is $rc, not 1"; ok=0; }
  grep -q "^FAIL one: the front opened" "$f" || { echo "no FAIL for the front of one"; ok=0; }
  grep -q "^FAIL two: the front opened" "$f" || { echo "no FAIL for the front of two"; ok=0; }
  grep -q "^ok   calm: no pull failure row" "$f" || { echo "calm is not green"; ok=0; }
  [ "$bad" = 0 ] || { echo "FAIL rows outside the predicted: $bad"; ok=0; }
  [ $ok = 1 ]
}
judge_nospan() { # judge_nospan <file> <rc>: the where without its span term; one and two must be counted (their where-counts-nothing rows red), the VOID rows stay green
  local f=$1 rc=$2 bad ok=1
  [ "$rc" = 1 ] || { echo "rc is $rc, not 1"; ok=0; }
  grep -q "^FAIL one: the where counts nothing" "$f" || { echo "no FAIL for one"; ok=0; }
  grep -q "^FAIL two: the where counts nothing" "$f" || { echo "no FAIL for two"; ok=0; }
  grep -q "^ok   one: the front opened" "$f" && grep -q "^ok   two: the front opened" "$f" || { echo "the VOID rows of one and two should stay green"; ok=0; }
  grep -q "^ok   calm: no pull failure row" "$f" || { echo "calm is not green"; ok=0; }
  bad=$(grep '^FAIL ' "$f" | grep -vc "^FAIL one: the where counts nothing\|^FAIL two: the where counts nothing\|^FAIL wrong:\|where ends in the 180\|^FAIL the control where")
  [ "$bad" = 0 ] || { echo "FAIL rows outside the predicted: $bad"; ok=0; }
  [ $ok = 1 ]
}
