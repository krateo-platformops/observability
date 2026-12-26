"""When is a ClickHouse container of a test ready?

The image's entrypoint starts the server twice when CLICKHOUSE_DB is set or an init script is mounted: a first one for the setup, which it stops again, and then
the real one, as process 1. Both answer `SELECT 1`. A statement that reaches the first one while it stops can be executed AND come back as a network error; a test
that then repeats it finds its own table ("already exists"). So a container is ready when process 1 is the server and no longer the entrypoint script.

    import ch_ready
    ch_ready.wait(name, lambda: <run "SELECT 1", return its output>)
"""
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)


def is_final(name):
    """True when process 1 of the container is the server (the entrypoint script has replaced itself with it)."""
    r = subprocess.run(["docker", "exec", name, "cat", "/proc/1/cmdline"], capture_output=True, text=True)
    args = r.stdout.split("\0")
    return r.returncode == 0 and "clickhouse" in args[0] and not any("entrypoint" in a for a in args)


def wait(name, select_one, tries=120):
    """Wait for the final server's answer. Ends the test with the container's last lines when it does not come."""
    for _ in range(tries):
        if is_final(name) and select_one().strip() == "1":
            return
        time.sleep(1)
    log = subprocess.run(["docker", "logs", "--tail", "20", name], capture_output=True, text=True)
    raise SystemExit(f"ClickHouse in {name} was not ready after {tries} tries\n{(log.stdout + log.stderr)[-2000:]}")
