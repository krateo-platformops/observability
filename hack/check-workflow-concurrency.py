#!/usr/bin/env python3
"""Check that every workflow with a `pull_request` trigger cancels its own superseded pull-request runs, and only those.

Each such workflow must carry, at the top level:

    concurrency:
      group: <this file's name>-${{ github.event.pull_request.number || github.run_id }}
      cancel-in-progress: ${{ github.event_name == 'pull_request' }}

WHY THE FILE NAME AND NOT github.workflow. release-candidate.yaml calls these workflows with `workflow_call`, and in a
called workflow `github.workflow` is the CALLER's name: every one of them would land in one group and cancel the others.
A literal, per-file prefix cannot collide. Outside a pull request the group ends in the run id (unique) and
cancel-in-progress is false, so a push to main, a schedule, a dispatch and the release gate never cancel anything.

This fails when a workflow with a `pull_request` trigger has no such block, the group does not start with its own file
name (a copy-paste kept another file's name), the suffix or the cancel expression differs, or two files use one group
prefix.

Run:  python3 hack/check-workflow-concurrency.py [repo-root] [--self-test]
Needs PyYAML. --self-test plants each defect in a temporary tree; every one must be reported.
"""
import pathlib
import shutil
import sys
import tempfile

import yaml

SUFFIX = "-${{ github.event.pull_request.number || github.run_id }}"
CANCEL = "${{ github.event_name == 'pull_request' }}"


def triggers(doc):
    on = doc.get(True, doc.get("on"))  # PyYAML reads the key `on` as True
    if isinstance(on, dict):
        return set(on)
    if isinstance(on, list):
        return set(on)
    return {on} if on else set()


def check(root):
    errors, prefixes = [], {}
    files = sorted(list((root / ".github" / "workflows").glob("*.yaml")) + list((root / ".github" / "workflows").glob("*.yml")))
    for f in files:
        doc = yaml.safe_load(f.read_text()) or {}
        if "pull_request" not in triggers(doc):
            continue
        c = doc.get("concurrency")
        if not isinstance(c, dict):
            errors.append("%s: has a pull_request trigger and no concurrency block" % f.name)
            continue
        group = str(c.get("group", ""))
        if group != f.name + SUFFIX:
            errors.append("%s: concurrency.group is %r, want %r" % (f.name, group, f.name + SUFFIX))
        if str(c.get("cancel-in-progress", "")) != CANCEL:
            errors.append("%s: concurrency.cancel-in-progress is %r, want %r" % (f.name, c.get("cancel-in-progress"), CANCEL))
        prefix = group.split("${{", 1)[0]
        if prefix in prefixes and prefixes[prefix] != f.name:
            errors.append("%s: uses the same group prefix %r as %s" % (f.name, prefix, prefixes[prefix]))
        prefixes.setdefault(prefix, f.name)
    return errors, len(prefixes)


GOOD = """name: x
on:
  pull_request:
  workflow_call:
concurrency:
  group: %s%s
  cancel-in-progress: %s
jobs:
  j:
    runs-on: ubuntu-latest
    steps: [{run: "true"}]
"""


def self_test():
    cases = {
        "a pull_request workflow with no block": ("a.yaml", "name: x\non: [pull_request]\njobs: {}\n"),
        "a group copied from another file": ("b.yaml", GOOD % ("a.yaml", SUFFIX, CANCEL)),
        "github.workflow in the group": ("c.yaml", GOOD % ("${{ github.workflow }}", SUFFIX, CANCEL)),
        "no run id fallback": ("d.yaml", GOOD % ("d.yaml", "-${{ github.event.pull_request.number }}", CANCEL)),
        "cancel-in-progress always true": ("e.yaml", GOOD % ("e.yaml", SUFFIX, "true")),
    }
    ok = True
    for what, (name, text) in cases.items():
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / name).write_text(text)
            errors, _ = check(root)
            print("%-4s planted: %s" % ("ok" if errors else "FAIL", what))
            ok = ok and bool(errors)
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        w = root / ".github" / "workflows"
        w.mkdir(parents=True)
        (w / "f.yaml").write_text(GOOD % ("f.yaml", SUFFIX, CANCEL))
        (w / "g.yaml").write_text("name: g\non: [push]\njobs: {}\n")
        errors, _ = check(root)
        print("%-4s a correct block, and a workflow with no pull_request, pass" % ("ok" if not errors else "FAIL"))
        ok = ok and not errors
    shutil.rmtree(d, ignore_errors=True)
    return 0 if ok else 1


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--self-test" in sys.argv[1:]:
        return self_test()
    root = pathlib.Path(args[0] if args else ".")
    errors, n = check(root)
    for e in errors:
        print("FAIL: " + e)
    if n == 0 and not errors:
        print("FAIL: found no workflow with a pull_request trigger; the check examined nothing")
        return 1
    if errors:
        return 1
    print("every pull_request workflow (%d) cancels only superseded pull-request runs, in a group of its own" % n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
