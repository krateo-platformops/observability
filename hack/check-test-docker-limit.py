#!/usr/bin/env python3
"""Every Python test that calls docker imports tests/docker_guard.py, which gives each docker call a time limit and a report of where it stopped.

A docker call with no limit that hangs is cancelled by the workflow's own limit (45 minutes) with no word about which call it was. docker_guard replaces
subprocess.Popen (so subprocess.run, check_output and check_call too) for a command whose program is docker.

This check reads tests/*.py, charts/*/tests/*.py and hack/*.py (except the helper, its self-test and this file) and fails for a file that
  - has a docker call (a "docker" string literal, or `docker run`-like words in a shell line) and neither imports docker_guard nor imports a local module that does, or
  - has docker inside a shell line (shell=True, os.system): the guard looks only at a command given as a list, or
  - imports run, Popen, check_output, call or check_call by name from subprocess (that binds the original before the guard replaces it).

Run: python3 hack/check-test-docker-limit.py [repo-root]      python3 hack/check-test-docker-limit.py --self-test
"""
import io
import pathlib
import re
import sys
import tempfile
import tokenize

GUARD = "docker_guard"
SKIP = {"tests/docker_guard.py", "tests/docker-guard-test.py", "hack/check-test-docker-limit.py",
        "tests/free-ports-test.py"}   # the last one fakes docker errors in text and runs no docker
DOCKER_LITERAL = re.compile(r"""["']docker["']\s*[,\]\)]""")
DOCKER_WORDS = re.compile(r"""\bdocker\s+(run|exec|pull|rm|build|cp|inspect|logs|ps|network|volume|kill|stop|start|restart|create|wait|top|tag|save|load|manifest|image)\b""")
SHELL = re.compile(r"shell\s*=\s*True|os\.system\(|os\.popen\(")
FROM_SUBPROCESS = re.compile(r"^\s*from\s+subprocess\s+import\s+(.*)$")
IMPORT = re.compile(r"^\s*(?:import\s+([A-Za-z_][\w]*)|from\s+([A-Za-z_][\w]*)\s+import\b)")
BARE = {"run", "Popen", "check_output", "call", "check_call"}


def code_lines(text):
    """(line number, the line without its comment) for every line that has code; the comment is found by the tokenizer, so a # inside a string stays."""
    lines = text.split("\n")
    cut = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type == tokenize.COMMENT:
                cut[tok.start[0]] = tok.start[1]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    for n, line in enumerate(lines, 1):
        code = line[:cut[n]] if n in cut else line
        if code.strip():
            yield n, code


def imports_guard(path, dirs, seen=None):
    seen = seen if seen is not None else set()
    if path in seen:
        return False
    seen.add(path)
    for _, line in code_lines(path.read_text()):
        m = IMPORT.match(line)
        if not m:
            continue
        mod = m.group(1) or m.group(2)
        if mod == GUARD:
            return True
        for d in dirs:
            cand = d / f"{mod}.py"
            if cand.is_file() and cand != path and imports_guard(cand, dirs, seen):
                return True
    return False


PATH_INSERT = re.compile(r"^_?sys\.path\.(?:insert|append)\(")
GUARD_IMPORT = re.compile(r"^(?:import docker_guard\b|from docker_guard\b)")


def path_before_import(rel, text):
    """A test that imports docker_guard must put the tests folder on sys.path first, at module level: under `python3 -I` the script's own folder is not on it."""
    inserted = False
    for n, line in enumerate(text.split("\n"), 1):
        if PATH_INSERT.match(line):
            inserted = True
        elif GUARD_IMPORT.match(line) and not inserted:
            return [f"{rel}:{n}: imports docker_guard with no sys.path.insert(0, ...) of the tests folder before it at module level: under `python3 -I` the script's folder is not on the path"]
    return []


def scan_file(rel, path, dirs):
    text = path.read_text()
    out = []
    docker_call = False
    for n, line in code_lines(text):
        shell = SHELL.search(line)
        if DOCKER_LITERAL.search(line):
            docker_call = True
        if DOCKER_WORDS.search(line) and (shell or "subprocess" in line or "os." in line or re.search(r"""["']\s*docker\s""", line)):
            docker_call = True
            if shell:
                out.append(f"{rel}:{n}: docker inside a shell line is not guarded ({line.strip()[:90]}): give the command as a list")
        m = FROM_SUBPROCESS.match(line)
        if m and BARE & {x.strip().split(" as ")[0] for x in m.group(1).strip("() ").split(",")}:
            out.append(f"{rel}:{n}: `from subprocess import {m.group(1).strip()}` binds the original before docker_guard replaces it: use `subprocess.run(...)`")
    out += path_before_import(rel, text)
    if docker_call and not imports_guard(path, dirs):
        out.append(f"{rel}: calls docker and does not import docker_guard (tests/docker_guard.py), directly or through a local module: every docker call needs a time limit")
    return out


def scan_root(root):
    root = pathlib.Path(root)
    files = []
    for pat in ("tests/*.py", "charts/*/tests/*.py", "hack/*.py"):
        files += sorted(root.glob(pat))
    out = []
    n = 0
    for p in files:
        rel = p.relative_to(root).as_posix()
        if rel in SKIP:
            continue
        n += 1
        out += scan_file(rel, p, [p.parent, root / "tests"])
    return n, out


def self_test():
    cases = [
        ("plain call, no import", {"tests/a.py": 'import subprocess\nsubprocess.run(["docker", "ps"])\n'}, 1),
        ("with the import", {"tests/a.py": 'import subprocess\nsys.path.insert(0, \"tests\")\nimport docker_guard  # noqa\nsubprocess.run(["docker", "ps"])\n'}, 0),
        ("through a local helper that imports it", {"tests/a.py": 'import lab\nlab.sh("docker", "ps")\nimport subprocess\nsubprocess.run(["docker", "ps"])\n', "tests/lab.py": "sys.path.insert(0, \"tests\")\nimport docker_guard\n"}, 0),
        ("through a local helper that does not", {"tests/a.py": 'import lab\nimport subprocess\nsubprocess.run(["docker", "ps"])\n', "tests/lab.py": "import os\n"}, 1),
        ("a chart test, the helper in tests/", {"charts/x/tests/a.py": 'sys.path.insert(0, \"tests\")\nimport docker_guard\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 0),
        ("a chart test with no import", {"charts/x/tests/a.py": 'import subprocess\nsubprocess.run(["docker", "ps"])\n'}, 1),
        ("docker in a shell line", {"tests/a.py": 'sys.path.insert(0, \"tests\")\nimport docker_guard\nimport subprocess\nsubprocess.run("docker ps | wc -l", shell=True)\n'}, 1),
        ("from subprocess import run", {"tests/a.py": 'sys.path.insert(0, \"tests\")\nimport docker_guard\nfrom subprocess import run\nrun(["docker", "ps"])\n'}, 1),
        ("from subprocess import CompletedProcess", {"tests/a.py": 'sys.path.insert(0, \"tests\")\nimport docker_guard\nfrom subprocess import CompletedProcess\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 0),
        ("docker only in a comment", {"tests/a.py": '# needs docker run\nx = 1  # subprocess.run(["docker"])\n'}, 0),
        ("no docker", {"tests/a.py": 'import subprocess\nsubprocess.run(["helm", "template"])\n'}, 0),
        ("the import with no sys.path insert before it", {"tests/a.py": 'import sys\nimport docker_guard\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 1),
        ("the insert before the import", {"tests/a.py": 'import sys\nsys.path.insert(0, "tests")\nimport docker_guard\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 0),
        ("the insert after the import", {"tests/a.py": 'import sys\nimport docker_guard\nsys.path.insert(0, "tests")\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 1),
        ("a chart test's form of the insert", {"charts/x/tests/a.py": 'import sys as _sys\n_sys.path.insert(0, "tests")\nimport docker_guard\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 0),
        ("the insert only inside a function", {"tests/a.py": 'import sys\ndef f():\n    sys.path.insert(0, "tests")\nimport docker_guard\nimport subprocess\nsubprocess.run(["docker", "ps"])\n'}, 1),
        ("a git call in a shell line", {"tests/a.py": 'import subprocess\nsubprocess.run("git archive x | tar -x", shell=True)\n'}, 0),
    ]
    bad = 0
    for name, files, want in cases:
        with tempfile.TemporaryDirectory() as d:
            for rel, body in files.items():
                p = pathlib.Path(d) / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body)
            _, got = scan_root(d)
            if len(got) != want:
                print(f"self-test FAIL: {name}: {len(got)} finding(s), want {want}: {got}")
                bad += 1
    if bad:
        return 1
    print(f"check-test-docker-limit: self-test ok ({len(cases)} cases, each planted violation is caught and each allowed form passes)")
    return 0


def main(args):
    if args[:1] == ["--self-test"]:
        return self_test()
    root = pathlib.Path(args[0] if args else ".").resolve()
    n, problems = scan_root(root)
    if not (root / "tests/docker_guard.py").is_file():
        problems.append("tests/docker_guard.py is missing")
    for x in problems:
        print("FAIL", x)
    print(f"check-test-docker-limit: {n} files, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
