#!/usr/bin/env python3
"""Self-test of tests/docker_guard.py: a fake `docker` on PATH that sleeps is stopped at a 2 s limit, the report is printed and the run ends red with a line "HANG:".

Needs python3 only (no docker). Run: python3 tests/docker-guard-test.py        Exit 0 = every check passed.
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time

HERE = pathlib.Path(__file__).resolve().parent
fails = 0


def check(ok, what, detail=""):
    global fails
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:800]}", flush=True)
    if not ok:
        fails += 1


FAKE = """#!/bin/sh
# a fake docker: the report's own commands answer at once, everything else sleeps. Every call is written to $FAKE_LOG.
echo "$*" >> "$FAKE_LOG"
case "$1" in
  ps) printf 'srv1\\tclickhouse/clickhouse-server:1\\tUp 2 minutes\\n' ;;
  inspect) case "$*" in *Config.Image*) echo clickhouse/clickhouse-server:1 ;; *) echo '{"Status":"running","Running":true}' ;; esac ;;
  top) [ -z "$FAKE_SLOW" ] || exec sleep 30; echo 'PID COMMAND'; echo '1 clickhouse-client --user u --password hunter2' ;;
  quick) exit 0 ;;
  three) sleep 3 ;;
  exec) case "$*" in *system.processes*) printf 'qid1\\tu\\t5.1\\tSELECT sleep(100)\\n'
      # the hanging call's own query, for as long as that call is alive (a killed one that nobody has waited for is a Z)
      case "$(ps -o stat= -p "$(cat "$FAKE_LOG.pid")" 2>/dev/null)" in ""|Z*) ;; *) printf 'qid2\\tu\\t2.0\\tINSERT the hanging one\\n' ;; esac ;;
    *) echo $$ > "$FAKE_LOG.pid"; exec sleep 30 ;; esac ;;
  *) exec sleep 30 ;;
esac
"""

with tempfile.TemporaryDirectory() as d:
    d = pathlib.Path(d)
    (d / "bin").mkdir()
    fake = d / "bin" / "docker"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    log = d / "calls.log"

    def child(code, limit="2", extra_env=None):
        env = {**os.environ, "PATH": f"{d / 'bin'}:{os.environ['PATH']}", "FAKE_LOG": str(log), "PYTHONPATH": str(HERE)}
        env.pop("DOCKER_GUARD_LIMIT", None)
        if limit:
            env["DOCKER_GUARD_LIMIT"] = limit
        env.update(extra_env or {})
        log.write_text("")
        t0 = time.monotonic()
        # a pipe, not a terminal: the output is block-buffered unless the guard makes it line-buffered
        r = subprocess.run([sys.executable, "-c", "import subprocess, sys\nimport docker_guard\n" + textwrap.dedent(code)], capture_output=True, text=True, env=env, timeout=120)
        return r, time.monotonic() - t0, log.read_text().splitlines()

    # 1. a docker call that sleeps is stopped at the limit; the report names everything; the run is red
    r, took, calls = child("""
        print("before the call", flush=False)
        subprocess.run(["docker", "exec", "-e", "CHPASS=hunter2", "srv1", "clickhouse-client", "--user", "u", "--password", "hunter2", "-q", "SELECT 1"], capture_output=True)
        print("after the call: never printed")
    """)
    out = r.stdout
    check(r.returncode == 1, "a docker call that sleeps ends the run with status 1", (r.returncode, out[-300:], r.stderr[-300:]))
    check(took < 30, "and it stops at the limit (2 s), not at the fake's 30 s", took)
    check(any(l.startswith("HANG:") for l in out.splitlines()), "a line begins with HANG:", out[-500:])
    check("before the call" in out, "what the test printed before the stop is there although the output was a pipe (line-buffered)", out[-300:])
    check("after the call" not in out, "the test does not go on after the stop")
    check("--- docker ps -a" in out and "srv1" in out, "the report has docker ps -a", out[-600:])
    check("--- docker inspect (state) srv1" in out and '"Running":true' in out, "the report has the state of the container the command names", out[-600:])
    check("--- docker top srv1" in out, "the report has docker top of it", out[-600:])
    check("running queries in srv1" in out and "SELECT sleep(100)" in out, "for a ClickHouse container the report has its running queries (a second exec)", out[-600:])
    check("hunter2" not in out and "hunter2" not in r.stderr, "no password is printed: not in the command, not in docker top", out[-600:])
    check("exec -e CHPASS=***" in out or "CHPASS=***" in out, "the environment variable of a password is masked in the command", out[-600:])
    n_hung = sum(1 for l in calls if l.startswith("exec") and "-q SELECT 1" in l)
    check(n_hung == 1, "the hung call was made once: it is not repeated", (n_hung, calls))
    check(r.stdout.count("HANG:") == 1, "one HANG line", out[-300:])

    # the report is read while the call is alive, and the call is killed afterwards, also when the report stands still or fails
    def hung_call_alive():
        stat = subprocess.run(["ps", "-o", "stat=", "-p", pathlib.Path(f"{log}.pid").read_text().strip()], capture_output=True, text=True).stdout.strip()
        return bool(stat) and not stat.startswith("Z")

    check("INSERT the hanging one" in out, "the hanging query is in the picture: the report is read before the call is killed", out[-600:])
    check(not hung_call_alive(), "and the call is killed after the report")
    HANGING = 'subprocess.run(["docker", "exec", "srv1", "clickhouse-client", "-q", "INSERT"], capture_output=True)'
    r, took, calls = child(f"""
        docker_guard.REPORT_LIMIT = 1
        {HANGING}
    """, extra_env={"FAKE_SLOW": "1"})
    check(r.returncode == 1 and "HANG:" in r.stdout and "ran past its own limit of 1 s" in r.stdout and took < 25 and not hung_call_alive(),
          "a report command that stands still is given up at its own limit, and the call is killed all the same", (r.returncode, took, r.stdout[-400:]))
    r, took, calls = child(f"""
        def broken(*a):
            raise ValueError("no report")
        docker_guard.report = broken
        {HANGING}
    """)
    check(r.returncode == 1 and "HANG:" in r.stdout and "the report failed: no report" in r.stdout and not hung_call_alive(),
          "a report that fails does not keep the call alive either", (r.returncode, r.stdout[-400:], r.stderr[-300:]))

    # 2. calls that are fine are left alone
    r, took, calls = child("""
        r = subprocess.run(["docker", "quick"], capture_output=True)
        print("quick:", r.returncode)
        r = subprocess.run(["sleep", "3"])
        print("not docker, longer than the limit:", r.returncode)
        try:
            subprocess.run(["docker", "slow"], timeout=1)
        except subprocess.TimeoutExpired:
            print("own timeout kept")
        with docker_guard.limit(8):
            subprocess.run(["docker", "three"], capture_output=True)
        print("limit() raised it for the block")
        print("done")
    """)
    check(r.returncode == 0 and "quick: 0" in r.stdout and "not docker, longer than the limit: 0" in r.stdout and "own timeout kept" in r.stdout and "limit() raised it for the block" in r.stdout and "done" in r.stdout,
          "a quick docker call, a program that is not docker, and a call with its own timeout are not touched, and limit() raises the limit for its block", (r.returncode, r.stdout, r.stderr[-300:]))

    # 3. Popen and wait / communicate are guarded too
    r, took, calls = child("""
        p = subprocess.Popen(["docker", "logs", "-f", "srv1"], stdout=subprocess.PIPE)
        p.wait()
    """)
    check(r.returncode == 1 and "HANG:" in r.stdout, "a Popen that is waited for is stopped as well", (r.returncode, r.stdout[-300:]))

    # 4. check_output
    r, took, calls = child("""
        subprocess.check_output(["docker", "pull", "-q", "x"])
    """)
    check(r.returncode == 1 and "HANG:" in r.stdout, "check_output is stopped as well", (r.returncode, r.stdout[-300:]))

    # 5. the table: run 1200, pull 900, exec 300, others 120
    r, took, calls = child("""
        import docker_guard as g
        for c, want in ((["docker", "run", "--rm", "x"], 1200), (["docker", "run", "-d", "x"], 1200), (["docker", "pull", "x"], 900), (["docker", "exec", "-e", "A=1", "-u", "0", "n", "sh"], 300),
                        (["docker", "rm", "-f", "n"], 120), (["docker", "logs", "-f", "n"], 300), (["docker", "logs", "n"], 120), (["docker", "-H", "tcp://x", "ps"], 120)):
            got = g.limit_for(c)
            print("limit", " ".join(c[:3]), got, "ok" if got == want else "WRONG want %s" % want)
    """, limit="")
    wrong = [l for l in r.stdout.splitlines() if l.startswith("limit") and not l.endswith(" ok")]
    check(r.returncode == 0 and r.stdout.count("limit") == 8 and not wrong, "the limits by kind of call", (wrong, r.stdout[-400:], r.stderr[-300:]))
    r, took, calls = child("""
        import docker_guard as g
        print("scaled", g.limit_for(["docker", "ps"]))
    """, limit="", extra_env={"DOCKER_GUARD_SCALE": "10"})
    check("scaled 1200.0" in r.stdout, "DOCKER_GUARD_SCALE multiplies the table", r.stdout)

    # 6. docker exec -i without input is refused before it starts; every other form goes through
    for what, call in (("run", '["docker", "exec", "-i", "srv1", "cat"], capture_output=True'), ("a group of options", '["docker", "exec", "-it", "srv1", "cat"]'),
                       ("the long option after another one", '["docker", "exec", "-e", "CHPASS=hunter2", "--interactive", "srv1", "cat"]'), ("input=None", '["docker", "exec", "-i", "srv1", "cat"], input=None')):
        r, took, calls = child(f"""
            try:
                subprocess.run({call})
            except Exception:
                print("swallowed")
            print("after the call: never printed")
        """)
        refused = [l for l in r.stdout.splitlines() if l.startswith("REFUSED: docker exec -i without input")]
        check(r.returncode == 1 and len(refused) == 1 and not calls and "after the call" not in r.stdout and "swallowed" not in r.stdout and "hunter2" not in r.stdout,
              f"docker exec -i with no input is refused with one sentence and never started ({what})", (r.returncode, r.stdout[-300:], calls))
    r, took, calls = child("""
        import docker_guard as g
        for call, kw in ((["docker", "exec", "-i", "srv1", "sleepy"], dict(input="x", text=True)), (["docker", "exec", "-i", "srv1", "sleepy"], dict(stdin=subprocess.DEVNULL)),
                         (["docker", "exec", "srv1", "grep", "-i", "x"], {}), (["docker", "exec", "-e", "-i", "srv1", "cat"], {}), (["docker", "run", "--rm", "-i", "x"], {})):
            try:
                subprocess.run(call, timeout=1, **kw)
            except subprocess.TimeoutExpired:
                print("started")
    """)
    check(r.returncode == 0 and r.stdout.count("started") == 5 and "REFUSED" not in r.stdout and len(calls) == 5,
          "with input, with a stdin, with -i in the container's own command or as a value, and docker run -i, the call is made", (r.returncode, r.stdout[-300:], r.stderr[-300:], calls))

print(f"\n{fails} failed")
sys.exit(1 if fails else 0)
