#!/usr/bin/env python3
"""Every test is run by a workflow, or is listed with the reason it is not.

A test that nothing runs protects nothing, and nobody notices when it rots. This check takes every tests/*-docker.py, tests/*-kind.py and
tests/*-render.py and looks for `tests/<name>` in the files of .github/workflows and in hack/static-checks.yaml (the static checks that
run in the one job of check-static.yaml are entries there, not workflow steps). A test that is named nowhere must be listed in
hack/tests-not-in-ci.txt (`<file name>: <reason>`, one line each, the reason not empty). It also fails for
  - an entry whose file is gone (the list would keep a name nobody checks),
  - an entry that a workflow now runs (take it out of the list).

Run: python3 hack/check-tests-run.py [repo-root]      python3 hack/check-tests-run.py --self-test
"""
import pathlib
import sys

PATTERNS = ("*-docker.py", "*-kind.py", "*-render.py")
LIST = "hack/tests-not-in-ci.txt"
MANIFEST = "hack/static-checks.yaml"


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
    if bad:
        return 1
    print("check-tests-run: self-test ok (a test run by nothing, a stale entry and a bad line are each caught; a test named only in the manifest counts)")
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
    for x in problems:
        print("FAIL", x)
    print(f"check-tests-run: {len(tests)} tests, {len(entries)} listed as run by no workflow, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
