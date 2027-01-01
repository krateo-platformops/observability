#!/usr/bin/env python3
"""Every test is run by a workflow, or is listed with the reason it is not.

A test that nothing runs protects nothing, and nobody notices when it rots. This check takes every tests/*-docker.py, tests/*-kind.py and
tests/*-render.py and looks for `tests/<name>` in the files of .github/workflows and in hack/static-checks.yaml (the static checks that
run in the one job of check-static.yaml are entries there, not workflow steps). A test that is named nowhere must be listed in
hack/tests-not-in-ci.txt (`<file name>: <reason>`, one line each, the reason not empty). It also fails for
  - an entry whose file is gone (the list would keep a name nobody checks),
  - an entry that a workflow now runs (take it out of the list).

A test that a workflow runs in several jobs (SPLIT) names its parts in PARTS; the job's matrix `part` must hold each of them exactly once.

Run: python3 hack/check-tests-run.py [repo-root]      python3 hack/check-tests-run.py --self-test
"""
import ast
import pathlib
import sys

PATTERNS = ("*-docker.py", "*-kind.py", "*-render.py")
LIST = "hack/tests-not-in-ci.txt"
MANIFEST = "hack/static-checks.yaml"
SPLIT = {"tests/events-missing-kind.py": (".github/workflows/kind-suites.yaml", "events-missing")}


def split_parts(test, source, workflow, job):
    """The problems of one split test: `source` is the test, `workflow` the parsed workflow file that holds `job`."""
    names = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and getattr(node.targets[0], "id", "") in ("PARTS", "ALIASES"):
            names[node.targets[0].id] = ast.literal_eval(node.value)
    parts, aliases = names.get("PARTS"), names.get("ALIASES", {})
    if not parts:
        return [f"{test}: no PARTS"]
    j = (workflow.get("jobs") or {}).get(job) or {}
    matrix = (j.get("strategy") or {}).get("matrix") or {}
    runs = [s["run"].strip() for s in j.get("steps") or [] if test in s.get("run", "")]
    want = f"python3 {test} . --part ${{{{ matrix.part }}}}"
    if runs != [want] or set(matrix) != {"part"}:
        return [f"job {job}: a matrix of `part` only and one step `{want}` are wanted, got matrix keys {sorted(matrix)} and {runs}"]
    held, out = [], []
    for value in matrix["part"]:
        if value not in parts and value not in aliases:
            out.append(f"job {job}: {test} has no part {value!r}")
        held += aliases.get(value, [value])
    out += [f"job {job}: part {p!r} of {test} is in {held.count(p)} jobs, exactly one is wanted" for p in parts if held.count(p) != 1]
    return out


def parse_list(text):
    entries, problems = {}, []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, reason = line.partition(":")
        name, reason = name.strip(), reason.strip()
        if not sep or not name.endswith(".py") or len(reason) < 10:
            problems.append(f"{LIST}:{n}: '<file name>: <reason>' with a reason of some words is wanted, got {line[:60]!r}")
            continue
        if name in entries:
            problems.append(f"{LIST}:{n}: {name} is listed twice")
        entries[name] = reason
    return entries, problems


def check(tests, workflow_text, entries):
    out = []
    for t in sorted(tests):
        named = f"tests/{t}" in workflow_text
        if not named and t not in entries:
            out.append(f"tests/{t} is run by no workflow and is not listed in {LIST} with a reason")
        if named and t in entries:
            out.append(f"{LIST}: {t} is run by a workflow now: take it out of the list")
    for e in sorted(entries):
        if e not in tests:
            out.append(f"{LIST}: {e} is listed but does not exist (or is not a *-docker.py, *-kind.py or *-render.py test)")
    return out


def self_test():
    tests = {"a-docker.py", "b-kind.py", "c-render.py"}
    wf = "run: python3 tests/a-docker.py .\n- tests/b-kind.py"
    bad = 0
    manifest = "- id: c\n  cmd: [python3, tests/c-render.py, .]\n"
    if check(tests, wf + "\n" + manifest, {}):
        print("self-test FAIL: a test named only in the static-checks manifest counts as run")
        bad += 1
    for label, ents, want in (
        ("c is run by nothing and not listed", {}, 1),
        ("c listed with a reason", {"c-render.py": "a measurement script that is kept for reference"}, 0),
        ("a listed entry that a workflow runs", {"c-render.py": "a measurement script that is kept for reference", "a-docker.py": "left over from before it had a job"}, 1),
        ("a listed entry whose file is gone", {"c-render.py": "a measurement script that is kept for reference", "gone-docker.py": "this file was deleted"}, 1),
    ):
        got = len(check(tests, wf, ents))
        if got != want:
            print(f"self-test FAIL: {label}: {got} finding(s), want {want}")
            bad += 1
    e, p = parse_list("x-docker.py: short\nnocolon\n# c\n")
    if len(p) != 2:
        print(f"self-test FAIL: a short reason and a line with no colon are both refused ({len(p)})")
        bad += 1
    source = 'PARTS = ("one", "two", "three")\nALIASES = {"both": ("two", "three")}\n'
    step = {"run": "python3 tests/x-kind.py . --part ${{ matrix.part }}"}
    for label, values, steps, want in (
        ("each part in one job", ["one", "two", "three"], [step], 0),
        ("a group of two parts in one job", ["one", "both"], [step], 0),
        ("a forgotten part", ["one", "two"], [step], 1),
        ("a part in two jobs", ["one", "two", "both"], [step], 1),
        ("a value the test does not know", ["one", "two", "three", "four"], [step], 1),
        ("a step that drops the switch", ["one", "two", "three"], [{"run": "python3 tests/x-kind.py ."}], 1),
    ):
        workflow = {"jobs": {"x": {"strategy": {"matrix": {"part": values}}, "steps": steps}}}
        got = len(split_parts("tests/x-kind.py", source, workflow, "x"))
        if got != want:
            print(f"self-test FAIL: {label}: {got} finding(s), want {want}")
            bad += 1
    if bad:
        return 1
    print("check-tests-run: self-test ok (a test run by nothing, a stale entry and a bad line are each caught; a test named only in the manifest counts; a part in no job or in two is caught)")
    return 0


def main(args):
    if args[:1] == ["--self-test"]:
        return self_test()
    root = pathlib.Path(args[0] if args else ".").resolve()
    tests = {p.name for pat in PATTERNS for p in (root / "tests").glob(pat)}
    wf = "\n".join(p.read_text() for p in sorted((root / ".github/workflows").glob("*.y*ml")))
    if (root / MANIFEST).is_file():
        wf += "\n" + (root / MANIFEST).read_text()
    lst = root / LIST
    entries, problems = parse_list(lst.read_text()) if lst.is_file() else ({}, [f"{LIST} is missing"])
    problems += check(tests, wf, entries)
    for test, (file, job) in SPLIT.items():
        import yaml  # only here: the self-test of the other rules needs the standard library alone
        problems += split_parts(test, (root / test).read_text(), yaml.safe_load((root / file).read_text()), job)
    for x in problems:
        print("FAIL", x)
    print(f"check-tests-run: {len(tests)} tests, {len(entries)} listed as run by no workflow, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
