#!/usr/bin/env python3
"""Check that release-candidate.yaml runs every workflow in .github/workflows, or says why not.

The check-* workflows are path-filtered on push, so a commit that changes only a test starts none of them.
The release-candidate gate calls every one of them on the exact commit to be tagged. That is only a gate
while nothing is left out, so this fails when:

  1. a workflow file is neither called by release-candidate.yaml nor listed in EXCLUDED below with a reason;
  2. an EXCLUDED entry names no file (stale), is also called (contradiction), or has an empty reason;
  3. release-candidate.yaml calls a workflow that does not exist;
  4. a called workflow has no `workflow_call` trigger with a string input `ref`;
  5. a called workflow has an actions/checkout step that does not set `ref: ${{ inputs.ref || github.sha }}`
     (the gate would test the default branch, not the candidate);
  6. a called job is missing from the `gate` job's `needs`, or does not pass `ref` to the workflow it calls.
  7. the gate references more workflows than GitHub lets one workflow reference (MAX_CALLED): it could not be dispatched
     at all. Counted as GitHub counts: every job-level `uses:` of the gate (local or from another repository), plus
     every one in a local workflow the gate calls (nested).

Run:  python3 hack/check-release-candidate-coverage.py [repo-root] [--self-test]
Needs PyYAML. Exit 0 = covered. --self-test plants each defect in a temporary tree; every one must be reported.
"""
import pathlib
import shutil
import sys
import tempfile

import yaml

GATE = "release-candidate.yaml"
WORKFLOWS = ".github/workflows"
CHECKOUT_REF = "${{ inputs.ref || github.sha }}"

# Workflows the gate does not call, and why. Adding a workflow here is a decision to leave it out of the gate.
# The most workflows one workflow may reference (GitHub's limit, from its own refusal message).
MAX_CALLED = 50

EXCLUDED = {
    "preflight-refs.yaml": "the gate calls the shared reference check directly (job preflight-refs), because GitHub "
                           "starts no workflow that references more than 50 others, nested ones included",
    "release-oci.yaml": "publishes the charts; a gate must not publish",
    "release-notes.yaml": "publishes the release body and CHANGELOG; a gate must not publish",
    "security.yml": "org-wide shared scan: takes no ref (scans the triggering commit), needs the org's credentials, "
                    "and has no path filter, so it is present on every push",
    "run-suites.yaml": "proof of the scripts that run the heavy suites on a throwaway machine (hack/run-suites.sh): started by hand "
                       "or by a change to those scripts, it tests the runner, not a commit to be tagged",
    "check-vendored-upstream.yaml": "weekly provenance job that pulls every subchart from its upstream registry: "
                                    "a check of external systems, not of this commit (check-static, which IS called, holds the bytes)",
}


def load(path):
    doc = yaml.safe_load(path.read_text())
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: not a workflow mapping")
    # PyYAML reads the key `on` as the boolean True.
    doc["_on"] = doc.get("on", doc.get(True)) or {}
    return doc


def called_workflows(gate):
    """job id -> (workflow file name, with-block) for every job that calls a local workflow."""
    out = {}
    for job_id, job in (gate.get("jobs") or {}).items():
        uses = job.get("uses") if isinstance(job, dict) else None
        if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
            out[job_id] = (uses.rsplit("/", 1)[1], job.get("with") or {})
    return out


def count_references(wfdir, gate):
    """How many workflows GitHub counts for the gate: its own job-level `uses:` (local or remote) plus those inside the
    local workflows it calls. Returns (total, local, remote, nested)."""
    local = remote = nested = 0
    for job in (gate.get("jobs") or {}).values():
        uses = job.get("uses") if isinstance(job, dict) else None
        if not isinstance(uses, str):
            continue
        if uses.startswith("./.github/workflows/"):
            local += 1
            path = wfdir / uses.rsplit("/", 1)[1]
            if path.is_file():
                for inner in (load(path).get("jobs") or {}).values():
                    if isinstance(inner, dict) and isinstance(inner.get("uses"), str):
                        nested += 1
        else:
            remote += 1
    return local + remote + nested, local, remote, nested


def check(root):
    """Return the list of problems; empty means covered."""
    root = pathlib.Path(root)
    wfdir = root / WORKFLOWS
    problems = []
    files = sorted(p.name for p in wfdir.iterdir() if p.suffix in (".yaml", ".yml"))
    if GATE not in files:
        return [f"{WORKFLOWS}/{GATE} does not exist"]
    gate = load(wfdir / GATE)
    calls = called_workflows(gate)
    called = {name for name, _ in calls.values()}
    # GitHub refuses to start a workflow that references more than MAX_CALLED others ("too many workflows are
    # referenced, total: 51, limit: 50", seen 2026-12-17 when the gate reached 51: no run, no check, only a failed
    # dispatch at release time). Counted here so a pull request fails first. The remedy is to put a new test in a
    # job of an existing check workflow that covers the same chart, or, for a static check, an entry of
    # hack/static-checks.yaml, not in a workflow of its own.
    total, n_local, n_remote, n_nested = count_references(wfdir, gate)
    if total > MAX_CALLED:
        problems.append(f"{GATE} references {total} workflows ({n_local} local, {n_remote} from other repositories, {n_nested} nested) "
                        f"and GitHub allows {MAX_CALLED}: the gate cannot be dispatched. Add the new test as a job of an existing check "
                        f"workflow, or a static check as an entry of hack/static-checks.yaml, instead of a new workflow file")

    for name in sorted(called - set(files)):
        problems.append(f"{GATE} calls {name}, which does not exist")
    for name, reason in EXCLUDED.items():
        if name not in files:
            problems.append(f"EXCLUDED lists {name}, which does not exist (stale entry)")
        if name in called:
            problems.append(f"{name} is both called by {GATE} and in EXCLUDED")
        if not str(reason).strip():
            problems.append(f"EXCLUDED entry {name} has no reason")
    for name in files:
        if name == GATE or name in called or name in EXCLUDED:
            continue
        problems.append(f"{name} is neither called by {GATE} nor in EXCLUDED: add a job that calls it "
                        f"(with a workflow_call trigger and a checkout of inputs.ref), or list it in EXCLUDED with a reason")

    needs = (gate.get("jobs", {}).get("gate") or {}).get("needs")
    if not isinstance(needs, list):
        problems.append(f"{GATE} has no `gate` job with a needs list")
        needs = []
    for job_id, (name, with_) in sorted(calls.items()):
        if job_id not in needs:
            problems.append(f"{GATE}: job {job_id} ({name}) is not in the gate job's needs")
        if not str(with_.get("ref", "")).strip():
            problems.append(f"{GATE}: job {job_id} ({name}) does not pass `ref`")
        if name not in files:
            continue
        wf = load(wfdir / name)
        on = wf["_on"]
        wc = on.get("workflow_call") if isinstance(on, dict) else None
        if not isinstance(wc, dict) or "ref" not in (wc.get("inputs") or {}):
            problems.append(f"{name} is called but has no `workflow_call` trigger with an `inputs.ref`")
        checkouts = 0
        for jid, job in (wf.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    checkouts += 1
                    ref = (step.get("with") or {}).get("ref")
                    if ref != CHECKOUT_REF:
                        problems.append(f"{name}: job {jid} checks out {ref!r}, not `ref: {CHECKOUT_REF}`")
        if checkouts == 0:
            problems.append(f"{name} is called but has no actions/checkout step to pin (or it is not under a plain job)")
    return problems


# --- self-test: a tree in which everything passes, then one planted defect at a time ---

def wf_text(call=True, ref=True, nested=0):
    on = "on:\n  push:\n  workflow_dispatch:\n"
    if call:
        on += "  workflow_call:\n    inputs:\n      ref:\n        type: string\n        default: ''\n"
    co = "      - uses: actions/checkout@v7\n"
    if ref:
        co += "        with:\n          ref: ${{ inputs.ref || github.sha }}\n"
    out = f"name: x\n{on}jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n{co}      - run: true\n"
    for i in range(nested):
        out += f"  n{i}:\n    uses: org/other/.github/workflows/n{i}.yaml@abc\n"
    return out


def gate_text(jobs, needs=None, with_ref=True, shared=0):
    needs = jobs if needs is None else needs
    out = "name: release-candidate\non:\n  workflow_dispatch:\njobs:\n"
    for j in jobs:
        out += f"  {j}:\n    uses: ./.github/workflows/{j}.yaml\n"
        if with_ref:
            out += "    with:\n      ref: abc\n"
    for i in range(shared):
        out += f"  shared{i}:\n    uses: org/other/.github/workflows/s{i}.yaml@abc\n"
        needs = list(needs) + [f"shared{i}"]
    out += "  gate:\n    needs:\n" + "".join(f"      - {n}\n" for n in needs)
    out += "    runs-on: ubuntu-latest\n    steps:\n      - run: true\n"
    return out


def plant(root, files, gate):
    d = pathlib.Path(root) / WORKFLOWS
    d.mkdir(parents=True)
    for name, text in files.items():
        (d / name).write_text(text)
    (d / GATE).write_text(gate)


def self_test():
    failures = []
    saved = dict(EXCLUDED)

    def run(label, files, gate, excluded, expect):
        EXCLUDED.clear()
        EXCLUDED.update(excluded)
        tmp = tempfile.mkdtemp()
        try:
            plant(tmp, files, gate)
            problems = check(tmp)
        finally:
            shutil.rmtree(tmp)
        hit = any(expect in p for p in problems) if expect else not problems
        print(f"{'ok  ' if hit else 'FAIL'} {label}" + ("" if hit else f": problems={problems}"))
        if not hit:
            failures.append(label)

    good = {"a.yaml": wf_text(), "b.yaml": wf_text()}
    try:
        run("control: everything called, pinned and in needs passes", good, gate_text(["a", "b"]), {}, None)
        run("a workflow neither called nor excluded fails",
            {**good, "c.yaml": wf_text()}, gate_text(["a", "b"]), {}, "c.yaml is neither called")
        run("the same workflow, listed with a reason, passes",
            {**good, "c.yaml": wf_text()}, gate_text(["a", "b"]), {"c.yaml": "publishes"}, None)
        run("an exclusion with no reason fails",
            {**good, "c.yaml": wf_text()}, gate_text(["a", "b"]), {"c.yaml": " "}, "has no reason")
        run("a stale exclusion fails", good, gate_text(["a", "b"]), {"gone.yaml": "r"}, "stale entry")
        run("an exclusion that is also called fails", good, gate_text(["a", "b"]), {"b.yaml": "r"}, "both called")
        run("a call to a missing workflow fails", good, gate_text(["a", "b", "ghost"]), {}, "ghost.yaml, which does not exist")
        run("a called workflow without workflow_call fails",
            {"a.yaml": wf_text(), "b.yaml": wf_text(call=False)}, gate_text(["a", "b"]), {}, "no `workflow_call` trigger")
        run("a checkout that does not pin the ref fails",
            {"a.yaml": wf_text(), "b.yaml": wf_text(ref=False)}, gate_text(["a", "b"]), {}, "checks out None")
        run("a called job missing from the gate's needs fails",
            good, gate_text(["a", "b"], needs=["a"]), {}, "is not in the gate job's needs")
        run("a call that does not pass ref fails", good, gate_text(["a", "b"], with_ref=False), {}, "does not pass `ref`")
        many = [f"w{i:02d}" for i in range(MAX_CALLED + 1)]
        run("one workflow more than GitHub allows fails", {f"{n}.yaml": wf_text() for n in many}, gate_text(many), {}, "the gate cannot be dispatched")
        run("control: exactly the allowed number passes", {f"{n}.yaml": wf_text() for n in many[:-1]}, gate_text(many[:-1]), {}, None)
        # the references of other repositories count too: the shared preflight-refs job and a nested shared lint (today 48 + 1 + 1)
        m49 = many[:49]
        run("49 local and 2 shared references (51) fail", {f"{n}.yaml": wf_text() for n in m49}, gate_text(m49, shared=2), {}, "references 51 workflows")
        m48 = many[:48]
        run("48 local and 2 shared references (50) pass", {f"{n}.yaml": wf_text() for n in m48}, gate_text(m48, shared=2), {}, None)
        run("48 local, 1 shared and 1 nested in a called workflow (50) pass",
            {**{f"{n}.yaml": wf_text() for n in m48[:-1]}, f"{m48[-1]}.yaml": wf_text(nested=1)}, gate_text(m48, shared=1), {}, None)
        run("48 local, 1 shared and 2 nested (51) fail",
            {**{f"{n}.yaml": wf_text() for n in m48[:-1]}, f"{m48[-1]}.yaml": wf_text(nested=2)}, gate_text(m48, shared=1), {}, "references 51 workflows")
        tmp = tempfile.mkdtemp()
        (pathlib.Path(tmp) / WORKFLOWS).mkdir(parents=True)
        (pathlib.Path(tmp) / WORKFLOWS / "a.yaml").write_text(wf_text())
        EXCLUDED.clear()
        ok = any("does not exist" in p for p in check(tmp))
        shutil.rmtree(tmp)
        print(f"{'ok  ' if ok else 'FAIL'} no release-candidate.yaml at all fails")
        if not ok:
            failures.append("no gate")
    finally:
        EXCLUDED.clear()
        EXCLUDED.update(saved)
    return failures


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if "--self-test" in argv:
        failures = self_test()
        if failures:
            print(f"self-test: {len(failures)} control(s) did not behave: {failures}")
            return 1
        print("self-test: every planted defect was reported")
        return 0
    root = args[0] if args else str(pathlib.Path(__file__).resolve().parent.parent)
    problems = check(root)
    for p in problems:
        print(f"::error::{p}")
    files = [p for p in (pathlib.Path(root) / WORKFLOWS).iterdir() if p.suffix in (".yaml", ".yml")]
    if problems:
        print(f"{len(problems)} problem(s) in {len(files)} workflow file(s)")
        return 1
    gate = load(pathlib.Path(root) / WORKFLOWS / GATE)
    total, n_local, n_remote, n_nested = count_references(pathlib.Path(root) / WORKFLOWS, gate)
    print(f"ok: {len(files)} workflow file(s): {len(called_workflows(gate))} called by {GATE}, "
          f"{len(EXCLUDED)} excluded with a reason, {GATE} itself; {total} of {MAX_CALLED} references "
          f"({n_local} local, {n_remote} other repositories, {n_nested} nested)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
