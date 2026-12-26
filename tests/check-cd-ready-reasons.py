#!/usr/bin/env python3
"""Shows hack/check-cd-ready-reasons.py REFUSING what it must, and passing what it must.

A gate seen only passing proves nothing. This runs the real script against a saved copy of the Ready
rows of core-provider 2.13.136's reason table (tests/fixtures/cd-ready-reasons-2.13.136-ready-rows.json)
and against variants of it, offline:

  the saved table, as is                              -> exit 0
  a converging or next-pass reason with no bound, a
  bound removed, stale or with the wrong status       -> exit 1, naming it
  an extra HEALTHY pair (status True)                 -> exit 0 (the alert never fires on a True)
  a "healthy" pair whose status is False              -> exit 1 (the alert would fire on it)
  healthy Ready/Unknown/ReconcilePaused               -> exit 0 only while the where holds %NOT_PAUSED% and the
                                                         template's witness names the pair; token absent, witness
                                                         unparsable, or the pair on the NOT IN list -> exit 1
  an extra CONVERGING pair, an extra UNEVALUATED pair -> exit 1 each, naming it
  a converging pair the table dropped                 -> exit 1 (the alert lists one that is gone)
  a FAILED pair that is True, or now converging       -> exit 1
  an extra FAILED pair                                -> exit 0 (definition-not-ready fires on it; the
                                                         reconcile-error exclusion is by reconcileID, not by reason)
  the reconcile-error exclusion absent, reading a
  renamed msg or key, a verdict the contract lacks,
  or a contract that cannot be read                   -> exit 1, naming it
  the same reason under another status               -> told apart (the pairs, not the reasons)
  fewer Ready rows than the floor, and none           -> exit 1 (a comparison over nothing)
  a verdict the gate does not know                    -> exit 1
  a table that is not JSON                            -> exit 1
  a URL that cannot be fetched                        -> exit 1 (fail closed)

It also runs the gate over the real table at the pinned tag when --online is given (CI does).

Run: python3 tests/check-cd-ready-reasons.py [--online]
"""
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
GATE = ROOT / "hack" / "check-cd-ready-reasons.py"
CONTRACT = ROOT / "tests/fixtures/engine-log-lines-2.13.153.md"
BASE = json.loads((ROOT / "tests/fixtures/cd-ready-reasons-2.13.136-ready-rows.json").read_text())
FAILS = 0


def with_values(mutate, table=None):
    """The gate against the repo's values.yaml after mutate(values), and the saved table or `table`."""
    import yaml
    values = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    mutate(values)
    with tempfile.TemporaryDirectory() as d:
        v, t = pathlib.Path(d) / "v.yaml", pathlib.Path(d) / "t.json"
        v.write_text(yaml.safe_dump(values))
        t.write_text(json.dumps(table or BASE))
        return run("--table", str(t), "--values", str(v))


def run(*args):
    extra = [] if "--contract" in args or "--url" in args else ["--contract", str(CONTRACT)]
    r = subprocess.run([sys.executable, str(GATE), "--root", str(ROOT), *extra, *args], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def check(name, ok, detail=""):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not ok else ""))
    FAILS += not ok


def with_table(table):
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / "t.json"
        f.write_text(table if isinstance(table, str) else json.dumps(table))
        return run("--table", str(f))


def variant(fn):
    t = copy.deepcopy(BASE)
    fn(t["reasons"])
    return t


def add(verdict, reason, status="True"):
    return lambda rows: rows.append({"condition": "Ready", "status": status, "reason": reason, "verdict": verdict,
                                      "clearance": {"kind": "indefinite" if verdict == "failed" else "steady"}})


assert sum(r["condition"] == "Ready" for r in BASE["reasons"]) == 12, "the fixture is the 12 Ready rows"

rc, out = with_table(BASE)
check("the saved 2.13.136 table passes", rc == 0, out)
rc, out = with_table(variant(add("healthy", "AdoptedByPolicy")))
check("an extra healthy pair (True) passes: the alert never fires on a True", rc == 0, out)
rc, out = with_table(variant(add("healthy", "AdoptedByPolicy", status="False")))
check("a healthy pair whose status is False is refused and named", rc == 1 and "AdoptedByPolicy" in out, out)
PAUSED = add("healthy", "ReconcilePaused", status="Unknown")
rc, out = with_values(lambda v: None, variant(PAUSED))
check("a healthy Ready/Unknown/ReconcilePaused passes while the where holds %NOT_PAUSED%", rc == 0 and "silenced" in out, out)


def alert(fn):
    def mutate(v):
        for a in v["defaultAlerts"]["alerts"]:
            if a["name"] == "sre-krateo-definition-not-ready":
                a["where"] = fn(a["where"])
    return mutate


rc, out = with_values(alert(lambda w: w.replace("%NOT_PAUSED%", "1")), variant(PAUSED))
check("the same pair fails when the where has no %NOT_PAUSED%", rc == 1 and "ReconcilePaused" in out, out)
rc, out = with_values(alert(lambda w: w.replace("))", "), ('Unknown', 'ReconcilePaused'))", 1) if "NOT IN" in w else w), variant(PAUSED))
check("the witness pair on the NOT IN list is refused", rc == 1 and "NOT IN" in out, out)
rc, out = with_values(lambda v: None, variant(add("healthy", "Elsewhere", status="Unknown")))
check("a healthy non-True pair that is not a witness triple still fails", rc == 1 and "Elsewhere" in out, out)
rc, out = with_values(lambda v: None, variant(add("healthy", "ReconcilePaused", status="False")))
check("a healthy False/ReconcilePaused (a Synced triple, not a Ready one) still fails", rc == 1 and "ReconcilePaused" in out, out)
for verdict, reason, status in (("converging", "Upgrading", "False"), ("unevaluated", "Pending", "Unknown")):
    rc, out = with_table(variant(add(verdict, reason, status=status)))
    check(f"an extra {verdict} pair is refused and named", rc == 1 and reason in out, out)


def drop_converging(rows):
    # One converging row replaced by a failed one, so the count stays at the floor.
    rows.remove(next(r for r in rows if r["reason"] == "Deleting" and r["condition"] == "Ready"))
    add("failed", "SomethingNewBroke", status="False")(rows)


rc, out = with_table(variant(drop_converging))
check("a converging pair the table dropped is refused and named", rc == 1 and "Deleting" in out, out)


def failed_true(rows):
    for r in rows:
        if r["reason"] == "ValuesSchemaMissing":
            r["status"] = "True"


rc, out = with_table(variant(failed_true))
check("a failed pair with status True is refused and named", rc == 1 and "ValuesSchemaMissing" in out, out)


def now_converging(rows):
    for r in rows:
        if r["reason"] == "ValuesSchemaMissing":
            r["verdict"] = "converging"


rc, out = with_table(variant(now_converging))
check("a failed reason that became converging is refused and named", rc == 1 and "ValuesSchemaMissing" in out, out)
# Same reason, another status: the pair is what counts. Creating under Unknown is not Creating under False.
rc, out = with_table(variant(add("converging", "Creating", status="Unknown")))
check("Creating under another status is a different pair, refused", rc == 1 and "Unknown" in out and "Creating" in out, out)
rc, out = with_table(variant(add("failed", "SomethingNewBroke", status="False")))
check("an extra failed reason passes: definition-not-ready fires on it, and the reconcile-error exclusion does not list reasons",
      rc == 0, out)
rc, out = with_table(variant(lambda rows: rows.remove(next(r for r in rows if r["reason"] == "ScaledToZero"))))
check("one Ready row fewer than the floor is refused", rc == 1 and "fewer than" in out, out)
# The bounds of sre-krateo-definition-converging-too-long.
rc, out = with_table(variant(add("converging", "Upgrading", status="False")))
check("a new converging reason with no bound is refused and named", rc == 1 and "Upgrading" in out and "no bound" in out, out)
rc, out = with_table(variant(lambda rows: rows.append({"condition": "Ready", "status": "Unknown", "reason": "Waiting",
                                                       "verdict": "unevaluated", "clearance": {"kind": "next pass"}})))
check("a new next-pass reason with no bound is refused and named", rc == 1 and "Waiting" in out and "no bound" in out, out)
rc, out = with_values(lambda v: v["defaultAlerts"]["definitionConvergenceBounds"].pop("Deleting"))
check("a bound removed is refused and named", rc == 1 and "Deleting" in out and "no bound" in out, out)
rc, out = with_values(lambda v: v["defaultAlerts"]["definitionConvergenceBounds"].update({"Available": {"status": "True", "minutes": 5}}))
check("a bound for a healthy reason is refused", rc == 1 and "Available" in out, out)
rc, out = with_values(lambda v: v["defaultAlerts"]["definitionConvergenceBounds"]["Creating"].update({"status": "True"}))
check("a bound with the wrong status is refused", rc == 1 and "status" in out, out)
rc, out = with_values(lambda v: v["defaultAlerts"].pop("definitionConvergenceBounds"))
check("no bounds at all is refused", rc == 1, out)
def drop_status_clause(v):
    a = next(a for a in v["defaultAlerts"]["alerts"] if a["name"] == "sre-krateo-definition-not-ready")
    a["where"] = a["where"].replace("JSONExtractString(c, 'status') != 'True' AND ", "")


rc, out = with_values(drop_status_clause)
check("a where without the status != 'True' clause is refused", rc == 1 and "status" in out, out)
# The refusal exclusion of sre-krateo-composition-reconcile-error, held to the log-line contract.


def reconcile(fn):
    def mutate(v):
        a = next(a for a in v["defaultAlerts"]["alerts"] if a["name"] == "sre-krateo-composition-reconcile-error")
        a["where"] = fn(a["where"])
    return mutate


def contract_text(fn):
    return fn(CONTRACT.read_text())


def with_contract(text):
    with tempfile.TemporaryDirectory() as d:
        c, t = pathlib.Path(d) / "c.md", pathlib.Path(d) / "t.json"
        c.write_text(text)
        t.write_text(json.dumps(BASE))
        return run("--table", str(t), "--contract", str(c))


rc, out = with_contract(CONTRACT.read_text())
check("the saved 2.13.153 contract passes", rc == 0 and "refusal exclusion reads the contract" in out, out)
rc, out = with_values(reconcile(lambda w: w.replace("= 'definition refused'", "= 'definition rejected'")))
check("a renamed msg in the alert is refused and named", rc == 1 and "definition rejected" in out, out)
rc, out = with_values(reconcile(lambda w: w.replace("JSONExtractString(Body, 'reconcileID') FROM otel_logs", "JSONExtractString(Body, 'reconcile_id') FROM otel_logs")))
check("a key the contract lacks, in the subquery, is refused and named", rc == 1 and "reconcile_id" in out, out)
rc, out = with_values(reconcile(lambda w: w.replace("'verdict') = 'failed'", "'verdict') = 'refused'")))
check("a verdict literal the contract does not carry is refused", rc == 1 and "refused" in out, out)
rc, out = with_contract(contract_text(lambda t: t.replace("`definition refused` |", "`definition declined` |", 1)))
check("a contract whose msg was renamed fails the alert, naming both", rc == 1 and "definition declined" in out and "definition refused" in out, out)
rc, out = with_contract(contract_text(lambda t: t.replace("| `reconcileID` |", "| `reconcile_id` |", 1)))
check("a contract whose key was renamed is refused", rc == 1 and "reconcileID" in out, out)
rc, out = with_contract(contract_text(lambda t: t.replace("`CreateWithheldByPolicy` error", "other error")))
check("a contract that does not cover the observe-only CreateWithheldByPolicy error is refused", rc == 1 and "observe-only" in out, out)
rc, out = with_contract("# nothing here\n")
check("a contract that cannot be read is refused", rc == 1 and "cannot read it" in out, out)
rc, out = with_values(reconcile(lambda w: w.replace("AND NOT (JSONExtractString(Body, 'controllerKind') = 'CompositionDefinition' AND ", "AND (")))
check("a where with no CompositionDefinition exclusion is refused", rc == 1 and "exclusion" in out, out)
rc, out = with_values(reconcile(lambda w: w.replace("AND JSONExtractString(Body, 'reconcileID') != '' AND JSONExtractString(Body, 'reconcileID') IN", "AND JSONExtractString(Body, 'name') IN")))
check("an exclusion that does not read the error line's reconcileID is refused", rc == 1 and "reconcileID" in out, out)
rc, out = with_table({"reasons": []})
check("an empty table is refused", rc == 1 and "0 Ready rows" in out, out)
rc, out = with_table(variant(add("mystery", "Odd", status="False")))
check("a verdict the gate does not know is refused", rc == 1 and "mystery" in out, out)
rc, out = with_table("<html>not json</html>")
check("a table that is not JSON is refused", rc == 1, out)
os.environ["FETCH_PAUSES"] = "0 0"  # nobody listens there: no need to wait between the tries
rc, out = run("--url", "http://127.0.0.1:9/cd-ready-reasons.json")
del os.environ["FETCH_PAUSES"]
check("a URL that cannot be fetched is refused", rc == 1 and "cannot fetch" in out, out)
if "--online" in sys.argv:
    rc, out = run()
    check("the real table at the pinned tag passes", rc == 0, out)
print(f"\n{FAILS} failure(s)")
sys.exit(1 if FAILS else 0)
