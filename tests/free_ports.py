"""Ports for tests that hand a number to another program (docker run -p, kubectl port-forward).

A port taken with bind(0) and closed again lies in the kernel's ephemeral range (32768-60999 on Linux). Every outgoing connection, docker-proxy and every
test running beside this one draws from that same range, so between the close and the other program's bind somebody else can take the number ("port is
already allocated"). The ports here come from a fixed range below it, LOW to HIGH, so nothing the kernel hands out can be in the way:

  free_port()                                   a port that is free now and was not handed out before in this process
  run_with_ports(run, ports=1, attempts=5, cleanup=None)
                                                run(*ports) with new ports; repeats, with new ports, ONLY when the failure says "port is already
                                                allocated" or "address already in use"; any other error is raised at once

Every process starts at a random place in the range, so tests running in parallel on one machine do not meet. A number that is not free when drawn (something
listens on it, on 127.0.0.1 or on every address) is skipped.
"""
import os
import random
import socket
import threading

LOW, HIGH = 20000, 31999  # inclusive; below the ephemeral range (32768-60999)
RETRY_TEXTS = ("port is already allocated", "address already in use")

_lock = threading.Lock()
_given = set()
_rng = random.Random(int.from_bytes(os.urandom(16), "big"))  # not seeded by the clock or the pid: two processes started together differ
_cursor = _rng.randrange(LOW, HIGH + 1)


def _is_free(port):
    for host in ("127.0.0.1", "0.0.0.0"):
        s = socket.socket()
        try:
            s.bind((host, port))
        except OSError:
            return False
        finally:
            s.close()
    return True


def free_port():
    """The next free port of the range, walking on from a random start; never the same number twice in one process."""
    global _cursor
    with _lock:
        for _ in range(HIGH - LOW + 1):
            port = _cursor
            _cursor = LOW if _cursor >= HIGH else _cursor + 1
            if port in _given:
                continue
            if _is_free(port):
                _given.add(port)
                return port
    raise RuntimeError(f"no free port in {LOW}-{HIGH}")


def _text(x):
    parts = [str(x)]
    for attr in ("stderr", "stdout", "output"):
        v = getattr(x, attr, None)
        if v is not None:
            parts.append(v.decode(errors="replace") if isinstance(v, bytes) else str(v))
    return " ".join(parts).lower()


def retryable(x):
    """True when the failure x (an exception or a finished process) is a port that was taken in between, and nothing else."""
    t = _text(x)
    return any(m in t for m in RETRY_TEXTS)


def run_with_ports(run, ports=1, attempts=5, cleanup=None):
    """Call run(*ports) with fresh ports. run may raise, or return a finished process (an object with a non-zero returncode); both count as a failure
    when their text names a port that was taken. Then cleanup(*ports) is called (a container that was created and could not start still holds its name)
    and run is called again with new ports, at most `attempts` times in all. Every other failure is raised or returned at once, as it was."""
    for attempt in range(1, attempts + 1):
        got = [free_port() for _ in range(ports)]
        try:
            res = run(*got)
        except Exception as e:
            if attempt == attempts or not retryable(e):
                raise
        else:
            failed = bool(getattr(res, "returncode", 0))
            if not failed or attempt == attempts or not retryable(res):
                return res
        if cleanup:
            cleanup(*got)
    raise RuntimeError("unreachable")
