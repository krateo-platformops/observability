#!/usr/bin/env python3
"""Every status line is valid: each call of emit in the rendered scripts is run with the chart's own lib.sh and a ClickHouse without any table (clickhouse local), and what comes out is
one JSON object with the status and the text of the call. The variables of a call hold sample values.

  usage: tests/status-lines-docker.py [chart-dir]      (IMAGE=... for another version)
"""
import json, os, pathlib, re, subprocess, sys, tempfile
import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "tests"))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent)
IMAGE = os.environ.get("IMAGE", "clickhouse/clickhouse-server:24.8.14.39-alpine")
CALL = re.compile(r"^\s*(?:line\(\) \{ )?(?:EVENT=(\S+) )?emit (.*?)(?: ;;|; \})?$")
NAME = re.compile(r"\$\{?([A-Za-z_][A-Za-z_0-9]*)")
# what the variables of a call hold here; every other one holds 7. EX and 5 are map entries of their own, which may be empty.
VALUES = {"EX": "", "SEV_TEXT": "ERROR", "R_SEV": "ERROR"}
passed, failed = 0, []


def check(good, what, seen=""):
    global passed
    if good:
        passed += 1
        print(f"PASS  {what}", flush=True)
    else:
        failed.append(what)
        print(f"FAIL  {what}   saw: {str(seen)[:500]}", flush=True)


def calls(scripts):
    """[(where, event, the arguments as written)] of every emit, and the lines that name emit and are not understood"""
    found, odd = [], []
    for script, text in sorted(scripts.items()):
        for n, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith("#") or not re.search(r"\bemit\s", line):
                continue
            m = CALL.match(line)
            (found if m else odd).append((f"{script}:{n}", m[1] or "", m[2]) if m else f"{script}:{n}: {line.strip()[:120]}")
    return found, odd


def program(calls_):
    """a shell script that runs the calls one by one: a WANT line with status and text as the shell sees them, then what emit writes, then its exit code"""
    names = sorted({n for _, _, a, *_ in calls_ for n in NAME.findall(a)})
    out = [". /scripts/lib.sh", "trap - EXIT", 'CHQ() { [ "$NO_ANSWER" = "0" ] || return "$NO_ANSWER"; clickhouse local "$@"; }',
           "one() { _fn=$1; shift; printf 'WANT\\t%s\\t%s\\n' \"$2\" \"$5\"; rc=0; \"$_fn\" \"$@\" || rc=$?; printf 'RC\\t%s\\n' \"$rc\"; }"]
    out += [f"{n}='{VALUES.get(n, '7')}'" for n in names]
    for _, event, args, *more in calls_:
        writer, no_answer = more or ("emit", 0)
        out += ["set -- 7 ERROR 7 7 ''" if '"$SVC" "$1" "$2"' in args else "set -- 7 7 7 7 ''", f"EVENT={event}; NO_ANSWER={no_answer}", f"one {writer} {args}"]
    return "\n".join(out) + "\n"


def run(text, scripts_dir):
    (scripts_dir / "calls.sh").write_text(text)
    r = subprocess.run(["docker", "run", "--rm", "-v", f"{scripts_dir}:/scripts:ro", "--entrypoint", "sh", IMAGE, "/scripts/calls.sh"], text=True, capture_output=True, timeout=600)
    blocks = [b.split("\n") for b in ("\n" + r.stdout).split("\nWANT\t")[1:]]
    return [(b[0].split("\t"), [x for x in b[1:] if x and not x.startswith("RC\t")], [x[3:] for x in b[1:] if x.startswith("RC\t")]) for b in blocks], r.stderr


def judge(want, lines, rc, kind="complete"):
    """complete: one JSON object with the status and the text; reduced: the same, and it says so; none: no line, and the call answers with an error"""
    if kind == "none":
        return len(rc) == 1 and rc[0] != "0" and lines == []
    status, text = want[0], want[1] if len(want) > 1 else ""
    if rc != ["0"] or len(lines) != 1:
        return False
    try:
        got = json.loads(lines[0])
    except ValueError:
        return False
    if (got["attributes"].get("krateo.audit.line.reduced") == "1") != (kind == "reduced"):
        return False
    return got["attributes"]["krateo.audit.status"] == status and got["body"] == re.sub(r'["\\]', " ", text)


def main():
    cm = subprocess.run(["helm", "template", "t", str(CHART), "--show-only", "templates/configmap-scripts.yaml"], text=True, capture_output=True, check=True).stdout
    scripts = {k: v for k, v in yaml.safe_load(cm)["data"].items() if k.endswith(".sh")}
    found, odd = calls(scripts)
    found = [c for c in found if not c[2].startswith("()")]
    check(odd == [], "every line that names emit is a call this test understands", odd)
    check(len(found) >= 18, f"{len(found)} calls of emit in {len(scripts)} scripts", [c[0] for c in found])
    quoted = r'''"it's \"quoted\", a \\ and 100% of it; (all)"'''
    # (name, event, arguments, the function, what the database answers: 0 = it works, another number = that exit code every time), and the kind of line wanted
    samples = [(("sample text", "", f'svc sample ERROR 17 {quoted} ""', "emit", 0), "complete"),
               (("sample text, emit_local", "", f'svc sample ERROR 17 {quoted} "sample"', "emit_local", 0), "complete"),
               (("sample entries 1", "", '''svc sample ERROR 17 "a sample text" ",'a','it's'"''', "emit", 0), "reduced"),
               (("sample entries 1, WARN", "", '''svc sample WARN 13 "a sample text" ",'a','it's'"''', "emit", 0), "reduced"),
               (("sample entries 2", "", '''svc sample ERROR 17 "a sample text" ",'a'"''', "emit", 0), "reduced"),
               (("sample entries 3", "", '''svc sample ERROR 17 "a sample text" ",'a',sample"''', "emit", 0), "reduced"),
               (("sample entries 1, INFO", "", '''svc sample INFO 9 "a sample text" ",'a','it's'"''', "emit", 0), "none"),
               (("no answer 210", "", 'svc sample ERROR 17 "a sample text" ""', "emit", 210), "none"),
               (("no answer 159", "", 'svc sample ERROR 17 "a sample text" ""', "emit", 159), "none"),
               (("no answer 1", "", 'svc sample ERROR 17 "a sample text" ""', "emit", 1), "none")]
    every = [(c, "complete") for c in found] + samples
    subprocess.run([sys.executable, str(HERE / "images.py"), "pull", IMAGE], check=True)
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        d.chmod(0o755)
        for k, v in scripts.items():
            (d / k).write_text(v)
        got, err = run(program([c for c, _ in every]), d)
        check(len(got) == len(every), "every call was reached", (len(got), err[-400:]))
        for (call, kind), (want, lines, rc) in zip(every, got):
            check(judge(want, lines, rc, kind), f"{call[0]}: status '{want[0]}', {kind}", (want, lines, rc, err[-300:]))
        # control: a line that is not valid must be found
        lib = scripts["lib.sh"]
        plain = lib.replace("""tr '"\\\\\\n\\t' '    '""", "cat")
        check(lib != plain, "CONTROL the sample library is another one", "")
        (d / "lib.sh").write_text(plain)
        got, _ = run(program([samples[1][0]]), d)
        check(len(got) == 1 and not judge(*got[0]), "CONTROL an invalid line is found", got)
    planned = 5 + len(every)
    print(f"\n{passed} passed, {len(failed)} failed, {planned} planned")
    return 1 if failed or passed != planned else 0


if __name__ == "__main__":
    sys.exit(main())
