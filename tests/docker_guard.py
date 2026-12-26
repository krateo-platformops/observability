"""Every docker call of a test has a time limit, and a call that passes it says where it stopped.

Importing this module is all a test does:

    import docker_guard  # noqa: F401

It replaces subprocess.Popen (which subprocess.run, check_output and check_call all use) with a class that, for a command whose program is `docker`, waits at most
a limit and not for ever. A command that is not docker is not touched, and a call that sets its own timeout= keeps it.

The limit, in seconds:   run (foreground or -d, it may pull) 1200   pull, push, load, save, build, commit, manifest 900   exec, wait, logs -f, events 300   anything else 120
A test whose file name ends in -kind.py has the table times 4.
DOCKER_GUARD_LIMIT=N sets it for every call (the self-test uses 2); DOCKER_GUARD_SCALE=N multiplies the table (a machine test with a long single call: 10);
`with docker_guard.limit(600):` sets it for the docker calls inside the block, in this thread.

A `docker exec -i` whose stdin is not given is refused before it starts: it would hand the test's own stdin to the program in the container, and a program that reads
until the end of its input (clickhouse-client does for an INSERT) then waits for a stream that is not the test's to end. Pass -i only with input=, or with a stdin=.

A call that passes its limit is NOT repeated (a repeat would hide the cause). The program prints, each line masked of passwords and tokens: the command, how long it
ran, `docker ps -a`, the state and `docker top` of the container the command names, and for a ClickHouse container the queries it is running (a second exec with its own
short limit). The call is still running while this is read, and is killed right after, also when the report fails. Then the program prints a line that begins with
"HANG:" and exits with status 1 at once, without running the test's own clean-up (which would call docker again).
Output is line-buffered from the moment this module is imported, so what a test said before the stop is there.
"""
import contextlib
import os
import re
import shlex
import subprocess
import sys
import threading
import time

_REAL_POPEN = subprocess.Popen if not hasattr(subprocess.Popen, "_docker_guard") else subprocess.Popen.__mro__[1]
_local = threading.local()

TABLE = (
    (("run", "create"), 1200),
    (("pull", "push", "load", "save", "build", "buildx", "commit", "manifest", "import", "export"), 900),
    (("exec", "wait", "events", "attach"), 300),
)
DEFAULT = 120
REPORT_LIMIT = 15      # each command of the report has its own short limit

_VALUE_FLAGS = {"-e", "--env", "-u", "--user", "-w", "--workdir", "--env-file", "--detach-keys", "-H", "--host", "--context", "-l", "--log-level", "--config"}
_MASKS = (
    (re.compile(r"(--password(?:=|\s+))\S+", re.I), r"\1***"),
    (re.compile(r"(?i)((?:PASS(?:WORD|WD)?|SECRET|TOKEN|KEY|CREDENTIAL)\w*=)\S+"), r"\1***"),
    (re.compile(r"(?i)(authorization:\s*\w+\s+)\S+"), r"\1***"),
)


def mask(text):
    for rx, rep in _MASKS:
        text = rx.sub(rep, text)
    return text


def _argv(args, shell=False):
    try:
        if isinstance(args, (list, tuple)):
            return [os.fspath(a) if not isinstance(a, bytes) else a.decode() for a in args]
        return shlex.split(str(args)) if shell or isinstance(args, str) else [str(args)]
    except (ValueError, TypeError):
        return []


def is_docker(argv):
    return bool(argv) and os.path.basename(argv[0]) == "docker"


def subcommand(argv):
    i = 1
    while i < len(argv):
        t = argv[i]
        if t in _VALUE_FLAGS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t
    return ""


def exec_interactive(argv):
    """True for a `docker exec` with -i (also --interactive, or -i inside a group such as -it) among its own options, before the container's name."""
    if not is_docker(argv) or subcommand(argv) != "exec":
        return False
    i = 1
    while argv[i] != "exec":
        i += 2 if argv[i] in _VALUE_FLAGS else 1
    i += 1
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "--":
        t = argv[i]
        if t in ("--interactive", "--interactive=true") or re.fullmatch(r"-[dit]*i[dit]*", t):
            return True
        i += 2 if t in _VALUE_FLAGS else 1
    return False


def limit_for(argv):
    forced = getattr(_local, "limit", None)
    env = os.environ.get("DOCKER_GUARD_LIMIT")
    if forced:
        return float(forced)
    if env:
        return float(env)
    sub = subcommand(argv)
    base = DEFAULT
    if sub == "logs" and any(t in ("-f", "--follow") for t in argv):
        base = 300
    else:
        for names, secs in TABLE:
            if sub in names:
                base = secs
                break
    default_scale = "4" if os.path.basename(sys.argv[0] or "").endswith("-kind.py") else "1"     # a kind test also runs long commands inside a node
    return base * float(os.environ.get("DOCKER_GUARD_SCALE", default_scale))


@contextlib.contextmanager
def limit(seconds):
    """The docker calls inside the block (in this thread) may take this long."""
    before = getattr(_local, "limit", None)
    _local.limit = seconds
    try:
        yield
    finally:
        _local.limit = before


def _q(cmd, secs=None):
    """One command of the report, with its own limit, never through the guard."""
    secs = secs or REPORT_LIMIT
    try:
        p = _REAL_POPEN(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
    except OSError as e:
        return f"(could not start {cmd[0]}: {e})"
    try:
        out, _ = p.communicate(timeout=secs)
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return f"(the report command ran past its own limit of {secs} s: {' '.join(cmd[:4])} ...)"
    return out


def _flag_value(argv, *names):
    for i, t in enumerate(argv):
        for n in names:
            if t == n and i + 1 < len(argv):
                return argv[i + 1]
            if t.startswith(n + "="):
                return t.split("=", 1)[1]
    return None


def report(argv, seconds, started, ran):
    out = []
    p = out.append
    p(f"docker call passed its limit of {seconds:g} s (it ran {ran:.1f} s; the test had been running {time.monotonic() - _T0:.0f} s): {mask(' '.join(shlex.quote(a) for a in argv))}")
    ps = _q(["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"])
    p("--- docker ps -a\n" + ps.rstrip())
    names = [l.split("\t")[0] for l in ps.splitlines() if "\t" in l]
    seen = []
    for t in argv[1:]:
        for cand in (t, t.split(":", 1)[0]):
            if cand in names and cand not in seen:
                seen.append(cand)
    for name in seen:
        p(f"--- docker inspect (state) {name}\n" + _q(["docker", "inspect", "-f", "{{json .State}}", name]).rstrip())
        p(f"--- docker top {name}\n" + _q(["docker", "top", name]).rstrip())
        image = _q(["docker", "inspect", "-f", "{{.Config.Image}}", name]).strip()
        if "clickhouse" in image.lower() or "clickhouse-client" in argv:
            cmd = ["docker", "exec", name, "clickhouse-client"]
            user, pw = _flag_value(argv, "--user"), _flag_value(argv, "--password")
            if user:
                cmd += ["--user", user]
            if pw:
                cmd += ["--password", pw]
            cmd += ["-q", "SELECT query_id, user, round(elapsed, 1) AS seconds, substring(replaceAll(query, '\\n', ' '), 1, 200) AS query FROM system.processes FORMAT TSV"]
            p(f"--- running queries in {name}\n" + mask(_q(cmd, 10)).rstrip())
    return mask("\n".join(out))


def _hang(popen, argv, seconds):
    ran = time.monotonic() - popen._guard_t0
    # the picture first: a killed docker call closes the stdin of its program, which may then end before anybody has looked. The kill comes whatever the report does
    try:
        text = report(argv, seconds, popen._guard_t0, ran)
    except Exception as e:   # noqa: BLE001
        text = f"(the report failed: {mask(str(e))})"
    finally:
        try:
            popen.kill()
        except OSError:
            pass
    sys.stdout.write("\n" + text + "\n")
    sys.stdout.write(f"HANG: {mask(' '.join(argv[:3]))} ... did not finish in {seconds:g} s. The state above is all there is: the call is not repeated.\n")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(1)


_T0 = time.monotonic()


class GuardedPopen(_REAL_POPEN):
    _docker_guard = True

    def __init__(self, args, *a, **k):
        # a shell line is not looked into; the static check (hack/check-test-docker-limit.py) refuses docker inside one
        self._guard_argv = [] if k.get("shell", False) else _argv(args)
        self._guard_t0 = time.monotonic()
        # Popen(args, bufsize, executable, stdin, ...): run(input=...) gives stdin=PIPE
        if k.get("stdin", a[2] if len(a) > 2 else None) is None and exec_interactive(self._guard_argv):
            print(f"REFUSED: docker exec -i without input: leave -i out, or pass input= or stdin= ({mask(' '.join(shlex.quote(x) for x in self._guard_argv))[:300]})", flush=True)
            raise SystemExit(1)
        super().__init__(args, *a, **k)

    def _limit(self, timeout):
        """None when the call is not guarded (not docker, or the caller set a timeout), else the limit in seconds."""
        if timeout is not None or not is_docker(self._guard_argv):
            return None
        return limit_for(self._guard_argv)

    def communicate(self, input=None, timeout=None):
        secs = self._limit(timeout)
        if secs is None:
            return super().communicate(input, timeout)
        try:
            return super().communicate(input, secs)
        except subprocess.TimeoutExpired:
            _hang(self, self._guard_argv, secs)

    def wait(self, timeout=None):
        secs = self._limit(timeout)
        if secs is None:
            return super().wait(timeout)
        try:
            return super().wait(secs)
        except subprocess.TimeoutExpired:
            _hang(self, self._guard_argv, secs)


def install():
    if subprocess.Popen is not GuardedPopen:
        subprocess.Popen = GuardedPopen
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass


install()
