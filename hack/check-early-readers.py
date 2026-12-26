#!/usr/bin/env python3
"""A shell script with pipefail does not judge an output through a pipe into `grep -q` or `grep -m`.

Such a grep stops at its first match. A command that is still writing then ends on the closed pipe, and with pipefail the pipe's result is the command's, not
grep's. Read the output into a variable first: OUT=$(command); grep -q TEXT <<<"$OUT". `| head` is not looked at: a line does not tell whether its result decides.
Not seen: a pipe whose grep stands on the next line, and scripts inside YAML.

Run: python3 hack/check-early-readers.py [repo-root]      python3 hack/check-early-readers.py --self-test
"""
import pathlib
import re
import sys

PIPE = re.compile(r"(?<!\|)\|\s*grep\s+(?:-[-A-Za-z]+\s+)*-(?:[A-Za-z]*[qm]|-quiet|-max-count)")
LATER = {"charts/krateo-certificate-probe/files/probe.sh"}  # packaged: changes with the chart's next version


def scan(text):
    if not re.search(r"^\s*set\s.*pipefail", text, re.M):
        return []
    return [n for n, line in enumerate(text.split("\n"), 1) if not line.lstrip().startswith("#") and PIPE.search(line)]


def self_test():
    head = "set -uo pipefail\n"
    red = ["a | grep -q x", "if a | grep -Fq x; then", "a | grep -E -q x", "a |grep -m1 x", "a | grep --quiet x"]
    green = ["grep -q x <<<\"$OUT\"", "grep -q x file", "a | grep x", "a || grep -q x file", "# a | grep -q x", "a | grep -vE '-q'"]
    bad = [c for c in red if scan(head + c) != [2]] + [c for c in green if scan(head + c)] + (["no pipefail"] if scan("a | grep -q x") else [])
    print("self-test:", "ok" if not bad else f"WRONG for {bad}")
    return bool(bad)


def main():
    if sys.argv[1:] == ["--self-test"]:
        return self_test()
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    files = [p for p in sorted(root.rglob("*.sh")) if ".git" not in p.parts]
    found = [(p.relative_to(root).as_posix(), n) for p in files for n in scan(p.read_text(errors="replace"))]
    for name, n in found:
        print(f"{'later' if name in LATER else 'RED  '} {name}:{n}: a pipe into a grep that stops early, under pipefail")
    red = [f for f in found if f[0] not in LATER]
    print(f"{len(files)} scripts read, {len(red)} place(s) to change")
    return bool(red) or not files


if __name__ == "__main__":
    sys.exit(main())
