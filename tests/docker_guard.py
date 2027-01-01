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

A docker call that FAILS with check=True says why: the text of its CalledProcessError (what a traceback or a print shows) has docker's own message, also when
capture_output=True took it, and the command up to the image or the container, with every environment value and password masked.

The image of a `docker run` or `docker create` that is not on the machine is fetched first, in a `docker pull` of its own with a few tries and growing pauses
(pull_image, which charts/krateo-audit-worm/tests/images.py uses too). Only the fetching is repeated: the run itself is started once, whatever came of it, so a real fault
stays visible and a test that wants a missing image gets docker's own answer. Nothing is fetched for --pull=never or always, for an image that is here (one the test built),
or when an option is not in the lists below, so that the image cannot be told for certain. A registry that says the image does not exist is asked once.

published_port(name, 8123) gives the port docker chose for a container started with `-p 127.0.0.1::8123`: no number is taken beforehand that somebody else could take.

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


# The options of docker run/create and of docker exec, by whether they take a value. An option that is in neither list makes walk() give up: nothing is guessed.
_RUN_BOOL = set("""-d --detach --disable-content-trust --help --init -i --interactive --no-healthcheck --oom-kill-disable --privileged -P --publish-all -q --quiet --read-only
    --rm --sig-proxy -t --tty --use-api-socket""".split())
_RUN_VALUE = set("""--add-host --annotation -a --attach --blkio-weight --blkio-weight-device --cap-add --cap-drop --cgroup-parent --cgroupns --cidfile --cpu-period --cpu-quota
    --cpu-rt-period --cpu-rt-runtime -c --cpu-shares --cpus --cpuset-cpus --cpuset-mems --detach-keys --device --device-cgroup-rule --device-read-bps --device-read-iops
    --device-write-bps --device-write-iops --dns --dns-option --dns-search --domainname --entrypoint -e --env --env-file --expose --gpus --group-add --health-cmd
    --health-interval --health-retries --health-start-interval --health-start-period --health-timeout -h --hostname --ip --ip6 --ipc --isolation -l --label --label-file --link
    --link-local-ip --log-driver --log-opt --mac-address -m --memory --memory-reservation --memory-swap --memory-swappiness --mount --name --network --net --network-alias
    --net-alias --oom-score-adj --pid --pids-limit --platform -p --publish --pull --restart --runtime --security-opt --shm-size --stop-signal --stop-timeout --storage-opt
    --sysctl --tmpfs --ulimit -u --user --userns --uts -v --volume --volume-driver --volumes-from -w --workdir""".split())
_EXEC_BOOL = set("-d --detach -i --interactive --privileged -t --tty".split())
_EXEC_VALUE = set("--detach-keys -e --env --env-file -u --user -w --workdir".split())


def walk(argv):
    """For `docker run|create|exec ...`: (the options as [(name, value or None)], the position of the image or the container). None when it cannot be told for certain."""
    if not is_docker(argv) or len(argv) < 2 or argv[1] not in ("run", "create", "exec"):
        return None
    flags, valued = (_EXEC_BOOL, _EXEC_VALUE) if argv[1] == "exec" else (_RUN_BOOL, _RUN_VALUE)
    opts, i = [], 2
    while i < len(argv):
        t = argv[i]
        i += 1
        if t == "--":
            return (opts, i) if i < len(argv) else None
        if not t.startswith("-"):
            return (opts, i - 1) if t else None
        if t.startswith("--"):
            name, eq, value = t.partition("=")
            if name in flags:
                opts.append((name, value if eq else None))
                continue
            if name not in valued:
                return None
            if not eq:
                if i >= len(argv):
                    return None
                value = argv[i]
                i += 1
            opts.append((name, value))
            continue
        rest = t[1:]                     # one or more short options, the last one perhaps with its value attached: -it, -dp 80:80, -eA=1
        if not rest:
            return None
        while rest:
            name, rest = "-" + rest[0], rest[1:]
            if name in flags:
                opts.append((name, None))
                continue
            if name not in valued:
                return None
            if rest:
                value, rest = rest.removeprefix("="), ""
            elif i < len(argv):
                value = argv[i]
                i += 1
            else:
                return None
            opts.append((name, value))
    return None


def image_to_fetch(argv):
    """The image of a docker run/create that docker itself would pull when it is missing; None when it would not, or when the image cannot be told for certain."""
    w = walk(argv) if len(argv) > 1 and argv[1] in ("run", "create") else None
    if not w:
        return None
    pull = [v for n, v in w[0] if n == "--pull"]
    if (pull and pull[-1] != "missing") or any(n == "--platform" for n, _ in w[0]):
        return None
    return argv[w[1]]


MIRROR = "mirror.gcr.io"
# Images that Docker Hub and the mirror hold under the same manifest digest (the digest of the manifest list): charts/krateo-audit-worm/tests/images.py says how they were compared.
PINS = {
    "clickhouse/clickhouse-server:24.8.14.39-alpine": "sha256:b002e56ed5c16e224c312527f6fcba7e77216fec5d7a88a7828f59efc614feb5",
    "clickhouse/clickhouse-server:26.10.3.7-alpine": "sha256:1b09f476eb1109522cfc0e8e4ddf6a4305263e7cdd310f7bd1d3fd29dfcb8b33",
    "clickhouse/clickhouse-server:24.8.14.39": "sha256:1ffa82edee000a42c09313bd9f1293d94c570aee74babc1b3ca9983a35fa597b",
    "clickhouse/clickhouse-server:26.10.3.7": "sha256:739e099abd1157390960a59e4532d21781d8fde57e6e4151cb920ea02c30b1ce",
    "alpine/openssl:3.5.10": "sha256:72ac6c059a033219aa3360ed623af5f77e875f03e8ed652c6a122b40c940e272",
}
# What a registry says when it refuses this client (not when the image or the network is missing): the words from a run on 2026-12-24 were
# "failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 403 Forbidden".
REFUSED = re.compile(r"toomanyrequests|too many requests|\b429\b|\b403\b|forbidden|failed to fetch oauth token|failed to authorize|rate limit|data limit exceeded", re.I)
# An answer, not a hiccup: asking again gives the same one.
FINAL = re.compile(r"not found|manifest unknown|no such manifest|does not exist|invalid reference format|cannot connect to the docker daemon", re.I)
PULL_WAIT = 10         # seconds after the first failed try, twice that after the second, and so on
_here = set()          # images seen on this machine by this process
_pull_lock = threading.Lock()


def _run(*args):
    return subprocess.run(list(args), capture_output=True, text=True)


def present(img):
    return _run("docker", "image", "inspect", img).returncode == 0


def bare(img):
    """repository:tag without a leading docker.io/ ; None for an image that is not on Docker Hub (a registry host in the first part)."""
    host, slash, rest = img.partition("/")
    ref = rest if slash and host == "docker.io" else img
    first = ref.split("/")[0] if "/" in ref else ""
    if "." in first or ":" in first or first == "localhost":
        return None
    return ref


def pull_from_mirror(img, digest):
    """The image from the mirror, BY digest, tagged as `img`. Raises when the mirror does not hold exactly that manifest."""
    ref = bare(img)
    repo = ref.rsplit(":", 1)[0]
    by_digest = f"{MIRROR}/{repo}@{digest}"
    last = ""
    for attempt in range(3):
        r = _run("docker", "pull", "-q", by_digest)
        if r.returncode == 0:
            break
        last = (r.stderr or "") + (r.stdout or "")
        if re.search(r"not found|manifest unknown|no such manifest|does not exist", last, re.I):
            break   # that is an answer, not a hiccup
        time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"could not pull {by_digest}: {last[-300:]}")
    if r.returncode != 0:
        raise RuntimeError(f"the mirror does not hold {by_digest} (refused): {last[-300:]}")
    got = _run("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", by_digest).stdout
    if digest not in got:
        raise RuntimeError(f"the mirror gave another digest than {digest}: {got[:200]}")
    r = _run("docker", "tag", by_digest, img)
    if r.returncode != 0:
        raise RuntimeError(f"could not tag {by_digest} as {img}: {r.stderr[-200:]}")


def pull_image(img, attempts=3, wait=None):
    """The image on this machine, or a RuntimeError that names it and has the registry's last words. Only the pull is repeated, with a growing pause."""
    if present(img):
        return
    wait = PULL_WAIT if wait is None else wait
    pin = PINS.get(bare(img) or "")
    err, tries = "", 0
    while tries < attempts:
        if tries:
            time.sleep(wait * tries)
        tries += 1
        if os.environ.get("IMAGES_TEST_REFUSE"):   # a test hook: Docker Hub answers this client as it did in CI (see REFUSED), so the whole fallback runs for real
            err = "failed to authorize: failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 403 Forbidden"
        else:
            r = _run("docker", "pull", "-q", img)
            if r.returncode == 0:
                return
            err = mask((r.stderr or "") + (r.stdout or "")).strip()
        if REFUSED.search(err):
            if pin:
                break   # this runner is refused: waiting does not help, the mirror might
        elif FINAL.search(err):
            break
    if not pin or not REFUSED.search(err):
        raise RuntimeError(f"could not pull {img} in {tries} tries: {err[-400:]}")
    # stderr: a caller may read a test's stdout
    print(f"INFO  {img} refused by its registry ({err.splitlines()[-1][-160:]}); taking it from {MIRROR} by the pinned digest {pin[:19]}...", file=sys.stderr, flush=True)
    pull_from_mirror(img, pin)


def _fetch_first(argv):
    """Before a docker run/create: its image, when it is not here. Never raises for a failed fetch: the run that follows gives docker's own answer."""
    img = image_to_fetch(argv)
    if not img or img in _here:
        return
    with _pull_lock:
        if img in _here:
            return
        try:
            pull_image(img, attempts=4)
            _here.add(img)
        except RuntimeError as e:
            print(f"IMAGE: {e}", file=sys.stderr, flush=True)


def published_port(name, port):
    """The port on this machine that docker chose for the container's TCP port (`-p 127.0.0.1::PORT`). A container that is started again gets another one: ask again."""
    out = subprocess.run(["docker", "port", name, f"{port}/tcp"], check=True, capture_output=True, text=True).stdout
    return int(out.split()[0].rsplit(":", 1)[1])


def brief(argv):
    """The command for a message: docker's own part, up to the image or the container, with no environment value; never the command that runs inside."""
    if len(argv) > 1 and argv[1] in ("run", "create", "exec"):
        w = walk(argv)
        if not w:
            return f"docker {argv[1]} ..."
        parts = ["docker", argv[1]]
        for name, value in w[0]:
            if name in ("-e", "--env"):
                value = value.split("=", 1)[0] + "=***"
            parts += [name] if value is None else [name, value]
        parts.append(argv[w[1]])
        return mask(" ".join(shlex.quote(x) if "***" not in x else x for x in parts)) + (" ..." if len(argv) > w[1] + 1 else "")
    return mask(" ".join(argv))[:400]


def _secrets(argv):
    """The values of the command that must not stand in a message: every environment value (also one handed on by name) and every --password, from six characters."""
    w = walk(argv)
    vals = []
    for name, value in (w[0] if w else []):
        if name in ("-e", "--env"):
            k, eq, v = value.partition("=")
            vals.append(v if eq else os.environ.get(k, ""))
    for i, t in enumerate(argv):
        if t == "--password" and i + 1 < len(argv):
            vals.append(argv[i + 1])
        elif t.startswith("--password="):
            vals.append(t.split("=", 1)[1])
    return sorted({v for v in vals if len(v) >= 6}, key=len, reverse=True)


def _said(e, argv):
    """What docker wrote, masked: stderr, or stdout when stderr is empty or went into it."""
    for v in (e.stderr, e.output):
        text = (v.decode(errors="replace") if isinstance(v, bytes) else str(v or "")).strip()
        if text:
            for secret in _secrets(argv):
                text = text.replace(secret, "***")
            return "docker said: " + mask(text)[-2000:]
    return "docker said nothing" if e.stderr is not None else "docker's message was not captured: what it wrote stands above"


def _with_message(cls, what):
    """str() of cls for a docker command: the masked command and docker's message. Any other command keeps the text it had."""
    plain = cls.__str__

    def text(e):
        argv = _argv(e.cmd)
        if not is_docker(argv):
            return plain(e)
        return f"Command '{brief(argv)}' {what(e)}\n{_said(e, argv)}"
    text._docker_guard = True
    if not hasattr(plain, "_docker_guard"):
        cls.__str__ = text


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
        if is_docker(self._guard_argv):
            _fetch_first(self._guard_argv)
            self._guard_t0 = time.monotonic()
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
    _with_message(subprocess.CalledProcessError, lambda e: f"returned non-zero exit status {e.returncode}.")
    _with_message(subprocess.TimeoutExpired, lambda e: f"timed out after {e.timeout} seconds")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass


install()
