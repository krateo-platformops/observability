#!/usr/bin/env python3
"""Tests take their ports from one helper (tests/free_ports.py), never from the kernel with bind(0).

A port taken with bind(("127.0.0.1", 0)), read with getsockname()[1] and closed again lies in the kernel's ephemeral range; every outgoing connection,
docker-proxy and every parallel test draws from the same range, so between the close and the `docker run -p` that follows somebody else can take it
("port is already allocated"). tests/free_ports.py hands out ports from a range below the ephemeral one.

This check reads every tests/*.py (and hack/*.py) except the helper and fails for a line that
  - binds a socket to port 0 (`.bind((host, 0))`), or
  - reads a port with `.getsockname()[1]`,
unless the line says why it is not a free port with the words `free-ports: ok` in a comment (a server inside the same process may bind port 0 and keep its
socket; the local port of a client connection is not handed to anything).

Run: python3 hack/check-test-ports.py [repo-root]      python3 hack/check-test-ports.py --self-test
"""
import pathlib
import re
import sys

BIND0 = re.compile(r"\.bind\(\(\s*[^,()]*,\s*0\s*\)\)")
SOCKNAME = re.compile(r"\.getsockname\(\)\s*\[\s*1\s*\]")
OK = "free-ports: ok"
HELPER = "tests/free_ports.py"


def scan(name, text):
    out = []
    for n, line in enumerate(text.split("\n"), 1):
        code, _, comment = line.partition("#")
        if (BIND0.search(code) or SOCKNAME.search(code)) and OK not in comment:
            out.append(f"{name}:{n}: takes a port from the kernel ({line.strip()[:100]}): use free_port() from tests/free_ports.py, or say why with '# {OK} (reason)'")
    return out


PATH_INSERT = re.compile(r"^_?sys\.path\.(?:insert|append)\(")
HELPER_IMPORT = re.compile(r"^(?:import free_ports\b|from free_ports\b)")


def scan_path(name, text):
    """A test that imports tests/free_ports.py must put the tests folder on sys.path first, at module level: under `python3 -I` the script's own folder is not on it."""
    out = []
    inserted = False
    for n, line in enumerate(text.split("\n"), 1):
        if PATH_INSERT.match(line):
            inserted = True
        elif HELPER_IMPORT.match(line) and not inserted:
            out.append(f"{name}:{n}: imports free_ports with no sys.path.insert(0, ...) of the tests folder before it at module level: under `python3 -I` the script's folder is not on the path")
            break
    return out


def self_test():
    cases = [
        ('s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]', 1),  # one line, one finding
        ('with socket.socket() as s:\n    s.bind(("", 0))\n    return s.getsockname()[1]', 2),
        ('port = free_port()', 0),
        ('s.bind(("127.0.0.1", 0))  # free-ports: ok (an in-process server keeps its socket)', 0),
        ('local = conn.sock.getsockname()[1]  # free-ports: ok (local port of a client)', 0),
        ('# s.bind(("127.0.0.1", 0)) was the old way', 0),
        ('srv.bind((HOST, port))', 0),
    ]
    path_cases = [
        ("import sys\nimport pathlib\nfrom free_ports import free_port\n", 1),                       # the import with no insert: fails under python3 -I
        ("import sys\nsys.path.insert(0, 'tests')\nfrom free_ports import free_port\n", 0),
        ("import sys\nfrom free_ports import free_port\nsys.path.insert(0, 'tests')\n", 1),            # the insert comes too late
        ("import sys as _sys\n_sys.path.insert(0, 'tests')\nimport free_ports\n", 0),                  # the chart tests' form
        ("def f():\n    sys.path.insert(0, 'tests')\nfrom free_ports import free_port\n", 1),        # inside a function does not count
        ("import os\n", 0),                                                                               # no helper, nothing to say
    ]
    bad = 0
    for text, want in cases:
        got = len(scan("x.py", text))
        if got != want:
            print(f"self-test FAIL: {text!r} -> {got}, want {want}")
            bad += 1
    for text, want in path_cases:
        got = len(scan_path("x.py", text))
        if got != want:
            print(f"self-test FAIL (sys.path before the import): {text!r} -> {got}, want {want}")
            bad += 1
    if bad:
        return 1
    print(f"check-test-ports: self-test ok ({len(cases) + len(path_cases)} cases, each planted way is caught and each excused way passes)")
    return 0


def main(args):
    if args[:1] == ["--self-test"]:
        return self_test()
    root = pathlib.Path(args[0] if args else ".").resolve()
    problems = []
    n = 0
    for d in ("tests", "hack"):
        for p in sorted((root / d).glob("*.py")):
            rel = f"{d}/{p.name}"
            if rel == HELPER or rel == "hack/check-test-ports.py":
                continue
            n += 1
            problems += scan(rel, p.read_text())
            problems += scan_path(rel, p.read_text())
    for p in sorted((root / "charts").glob("*/tests/*.py")):
        n += 1
        problems += scan_path(p.relative_to(root).as_posix(), p.read_text())
    if not (root / HELPER).is_file():
        problems.append(f"{HELPER} is missing")
    for x in problems:
        print("FAIL", x)
    print(f"check-test-ports: {n} files, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
