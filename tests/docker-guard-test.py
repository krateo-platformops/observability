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
  image) exit 0 ;;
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
    check(r.returncode == 0 and r.stdout.count("started") == 5 and "REFUSED" not in r.stdout and len([c for c in calls if c != "image inspect x"]) == 5,
          "with input, with a stdin, with -i in the container's own command or as a value, and docker run -i, the call is made", (r.returncode, r.stdout[-300:], r.stderr[-300:], calls))

# A second fake: images live in $FAKE_DIR/images, `pull` fails $FAKE_FAILS times with $FAKE_WORDS, and `run` answers as docker does (125 and a message when $FAKE_RUN is set).
FAKE2 = """#!/bin/sh
echo "$*" >> "$FAKE_DIR/calls"
last() { for a in "$@"; do :; done; echo "$a"; }
has() { grep -qxF -- "$1" "$FAKE_DIR/images"; }
case "$1" in
  image) has "$(last "$@")" && last "$@" ;;
  pull) n=$(cat "$FAKE_DIR/n"); echo $((n+1)) > "$FAKE_DIR/n"
    img=$(last "$@")
    case "$img" in mirror.gcr.io/*) echo "$img" >> "$FAKE_DIR/images"; exit 0 ;; esac
    if [ "$n" -lt "$FAKE_FAILS" ]; then echo "$FAKE_WORDS" >&2; exit 1; fi
    echo "$img" >> "$FAKE_DIR/images" ;;
  tag) echo "$3" >> "$FAKE_DIR/images" ;;
  port) [ "$2" = srv ] || { echo "Error: No public port '$3' published for $2" >&2; exit 1; }; echo 127.0.0.1:49153 ;;
  run|create|exec) [ -z "$FAKE_RUN" ] || { echo "$FAKE_RUN" >&2; exit 125; }; echo started ;;
esac
"""
PORT_TAKEN = "docker: Error response from daemon: Bind for 127.0.0.1:20001 failed: port is already allocated."

with tempfile.TemporaryDirectory() as d:
    d = pathlib.Path(d)
    (d / "bin").mkdir()
    (d / "bin" / "docker").write_text(FAKE2)
    (d / "bin" / "docker").chmod(0o755)

    def child2(code, images="", fails=0, words="net/http: TLS handshake timeout", run="", wait="0"):
        for name, text in (("images", images + "\n"), ("calls", ""), ("n", "0\n")):
            (d / name).write_text(text)
        env = {**os.environ, "PATH": f"{d / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(d), "PYTHONPATH": str(HERE), "FAKE_FAILS": str(fails), "FAKE_WORDS": words, "FAKE_RUN": run}
        for k in ("DOCKER_GUARD_LIMIT", "IMAGES_TEST_REFUSE"):
            env.pop(k, None)
        r = subprocess.run([sys.executable, "-c", f"import subprocess, sys\nimport docker_guard\ndocker_guard.PULL_WAIT = {wait}\n" + textwrap.dedent(code)], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr, [c.split()[0] if c.split()[0] != "image" else "inspect" for c in (d / "calls").read_text().splitlines()]

    # 7. a docker call that fails says why, and shows no secret
    RUN = """subprocess.run(["docker", "run", "-d", "--name", "srv", "-e", "PLAIN=visible-value", "-eDB_PASSWORD=hunter2hunter2", "-p", "1:2", "here:1", "prog", "inner-argument"], check=True, capture_output=True)"""
    r, out, calls = child2(RUN, images="here:1", run=PORT_TAKEN + " visible-value TOKEN=abcdef")
    check(r.returncode == 1 and "docker said: docker: Error response from daemon: Bind for 127.0.0.1:20001 failed: port is already allocated." in out and "status 125" in out,
          "docker run with check=True and capture_output=True: docker's message is in the error that ends the test", out[-500:])
    check("docker run -d --name srv" in out and "here:1 ..." in out, "and the command up to the image", out[-500:])
    last = out[out.rfind("CalledProcessError"):]
    check(not any(x in last for x in ("visible-value", "hunter2", "abcdef", "inner-argument")), "no environment value, no password, no token, nothing of the command inside", last)
    check(calls.count("run") == 1, "the run is started once: a port that is taken is not tried again", calls)
    r, out, calls = child2(f"""
        try:
            {RUN}
        except Exception as e:
            print("caught:", e, "|", e.returncode, e.stderr)
    """, images="here:1", run=PORT_TAKEN)
    check("caught:" in r.stdout and r.stdout.count("port is already allocated") == 2, "a test that catches and prints the error shows it too, and the error's own fields are as before", out[-400:])
    r, out, calls = child2("""subprocess.run(["docker", "exec", "-e", "A=visible-value", "srv", "clickhouse-client", "--password", "hunter2hunter2", "-q", "SELECT 1"], check=True, capture_output=True, text=True)""",
                           run="Code: 516. the login with hunter2hunter2 was refused")
    last = out[out.rfind("CalledProcessError"):]
    check("Code: 516" in last and "hunter2" not in last and "visible-value" not in last and "docker exec -e 'A'" not in last and "srv ..." in last, "docker exec: the message with the password masked in it", last)
    r, out, calls = child2("""
        r = subprocess.run(["docker", "run", "here:1"], capture_output=True, text=True)
        print("rc", r.returncode, r.stderr)
        try:
            subprocess.run(["sh", "-c", "exit 3"], check=True)
        except subprocess.CalledProcessError as e:
            print("other:", e)
    """, images="here:1", run=PORT_TAKEN)
    check(r.returncode == 0 and "rc 125" in out and "docker said" not in out and "exit 3" in out.split("other:")[-1] and "returned non-zero exit status 3." in out,
          "control: a call without check=True, and a program that is not docker, are as before", out[-400:])

    # 8. the image is fetched first, with a few tries; the run is never repeated
    PLAINRUN = 'r = subprocess.run(["docker", "run", "--rm", "x/y:1", "prog"], capture_output=True, text=True); print("rc", r.returncode, r.stdout, r.stderr)'
    r, out, calls = child2(PLAINRUN, fails=2)
    check("rc 0 started" in out and calls == ["inspect", "pull", "pull", "pull", "run"], "an image that is not here: two failed fetches, a third one, then one run", (calls, out[-300:]))
    r, out, calls = child2(PLAINRUN, images="x/y:1", fails=9)
    check(calls == ["inspect", "run"], "an image that is here is not fetched", calls)
    r, out, calls = child2(PLAINRUN + "\n" + PLAINRUN)
    check(calls == ["inspect", "pull", "run", "run"], "and is looked for once", calls)
    r, out, calls = child2(PLAINRUN, fails=9, run="docker: no such image")
    check(calls == ["inspect"] + ["pull"] * 4 + ["run"] and "IMAGE: could not pull x/y:1 in 4 tries: net/http: TLS handshake timeout" in out and "rc 125" in out,
          "fetches that all fail: the image and the last message are named, and the one run gives docker's own answer", (calls, out[-400:]))
    r, out, calls = child2(PLAINRUN, fails=9, words="Error: pull access denied for x/y, repository does not exist", run="docker: no such image")
    check(calls == ["inspect", "pull", "run"] and "rc 125" in out, "an image that does not exist is asked for once: a test that wants that answer gets it at once", (calls, out[-300:]))
    r, out, calls = child2(PLAINRUN, run="docker: a real fault")
    check(calls == ["inspect", "pull", "run"] and "rc 125" in out and "a real fault" in out, "control: a run that fails after a good fetch is not repeated", (calls, out[-300:]))
    pinned = "clickhouse/clickhouse-server:26.10.3.7"
    r, out, calls = child2(f'subprocess.run(["docker", "run", "-d", "{pinned}"], check=True)', fails=9, words="toomanyrequests: rate limit")
    check(r.returncode == 0 and calls == ["inspect", "pull", "pull", "inspect", "tag", "run"] and "taking it from mirror.gcr.io by the pinned digest" in out,
          "an image that Docker Hub refuses is asked for once there, and taken from the mirror by its pinned digest", (calls, out[-400:]))
    r, out, calls = child2("""
        import time
        waits = []
        time.sleep = waits.append
        try:
            docker_guard.pull_image("x/y:1", attempts=4)
        except RuntimeError:
            print("waits", waits)
    """, fails=9, wait="10")
    check("waits [10, 20, 30]" in out, "the pauses grow, and there is none after the last try", out[-300:])
    for what, args in (("--pull=never", '"--pull=never", "x/y:1"'), ("--pull always", '"--pull", "always", "x/y:1"'), ("an option that is not known", '"--brand-new", "v", "x/y:1"')):
        r, out, calls = child2(f'subprocess.run(["docker", "run", {args}])')
        check(calls == ["run"], f"nothing is looked for or fetched with {what}", calls)
    r, out, calls = child2("""
        g = docker_guard
        for args, want in ((["-d", "--name", "n", "-p", "1:2", "a:1", "sh", "-c", "b:2"], "a:1"), (["--rm", "-it", "-eA=b", "-v/x:/y", "a@sha256:00"], "a@sha256:00"), (["--rm=true", "--cpus=2", "--", "a"], "a"),
                           (["-dp", "1:2", "--entrypoint", "sh", "localhost:5000/a:1", "-c", "x"], "localhost:5000/a:1"), (["--pull=missing", "a"], "a"), (["--pull", "missing", "a"], "a"), (["--rm"], None), (["-e"], None),
                           (["--platform", "linux/arm64", "a"], None)):
            for sub in ("run", "create"):
                got = g.image_to_fetch(["docker", sub, *args])
                print("image", "ok" if got == want else f"WRONG {args} {got}")
        for argv in (["docker", "exec", "n", "sh"], ["docker", "ps"], ["docker"], ["helm", "run", "x"], ["docker", "-H", "tcp://x", "run", "a"]):
            print("image", "ok" if g.image_to_fetch(argv) is None else f"WRONG {argv}")
    """)
    check(out.count("image ok") == 23 and "WRONG" not in out, "the image is told from the options; where it cannot be told, nothing is fetched", out[-500:])

    # 9. the port that docker chose
    r, out, calls = child2("""
        print("port", docker_guard.published_port("srv", 8123))
        docker_guard.published_port("gone", 8123)
    """)
    check("port 49153" in out and r.returncode == 1 and "docker said: Error: No public port '8123/tcp' published for gone" in out, "published_port reads docker's own choice, and a container without one says so", out[-400:])

print(f"\n{fails} failed")
sys.exit(1 if fails else 0)
