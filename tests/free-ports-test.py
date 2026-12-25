#!/usr/bin/env python3
"""tests/free_ports.py: no duplicate in parallel processes, a taken port is skipped, a taken-port failure is repeated once and any other failure is not.

Run: python3 tests/free-ports-test.py      (stdlib only, no docker)
"""
import multiprocessing
import pathlib
import socket
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import free_ports as fp  # noqa: E402

fails = 0


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1


def draw(n):
    import free_ports
    return [free_ports.free_port() for _ in range(n)]


def main():
    # 200 draws in 8 processes: all in range, no duplicate in one process, and the processes did not all start at the same number
    with multiprocessing.get_context("spawn").Pool(8) as pool:
        sets = pool.map(draw, [25] * 8)
    flat = [p for s in sets for p in s]
    check(len(flat) == 200 and all(fp.LOW <= p <= fp.HIGH for p in flat), "200 draws in 8 processes, all in the fixed range below the ephemeral range")
    check(all(len(set(s)) == len(s) for s in sets), "no process was given the same number twice")
    check(len({s[0] for s in sets}) > 1, "the processes start at different places (the first numbers are not all the same)")
    check(fp.HIGH < 32768, "the range ends below 32768, where the kernel's ephemeral range starts")

    # a port occupied on purpose is skipped, on 127.0.0.1 and on every address
    start = fp._cursor
    for host in ("127.0.0.1", "0.0.0.0"):
        fp._cursor = start
        fp._given.discard(start)
        s = socket.socket()
        s.bind((host, start))
        s.listen()
        try:
            got = fp.free_port()
            check(got != start, f"a port taken on {host} is skipped (wanted {start}, got {got})")
        finally:
            s.close()
    # the same number is never given twice in one process, also when the cursor comes round to it again
    first = fp.free_port()
    fp._cursor = first
    second = fp.free_port()
    check(second != first, "a number that was given is not given again, even when the cursor is put back on it")

    # retry only for a taken port
    calls = []

    def taken_once(p):
        calls.append(p)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(125, "docker run", stderr=b"docker: Error response from daemon: Bind for 127.0.0.1:%d failed: port is already allocated." % p)
        return "started"
    cleaned = []
    check(fp.run_with_ports(taken_once, cleanup=lambda p: cleaned.append(p)) == "started" and len(calls) == 2 and calls[0] != calls[1] and cleaned == [calls[0]],
          "a planted 'port is already allocated' once: the second try works, with another port, and the first was cleaned up")

    calls.clear()

    def in_use_once(p):
        calls.append(p)
        if len(calls) == 1:
            return subprocess.CompletedProcess("x", 1, stdout="", stderr="listen tcp 127.0.0.1:%d: bind: Address already in use" % p)
        return subprocess.CompletedProcess("x", 0, stdout="ok", stderr="")
    r = fp.run_with_ports(in_use_once)
    check(r.returncode == 0 and len(calls) == 2, "'address already in use' in a finished process with a non-zero code: repeated")

    calls.clear()

    def other_error(p):
        calls.append(p)
        raise subprocess.CalledProcessError(125, "docker run", stderr=b"docker: Error response from daemon: pull access denied for x")
    try:
        fp.run_with_ports(other_error)
        raised = False
    except subprocess.CalledProcessError:
        raised = True
    check(raised and len(calls) == 1, "another docker error is raised at once and not repeated")

    calls.clear()

    def other_code(p):
        calls.append(p)
        return subprocess.CompletedProcess("x", 125, stdout="", stderr="no such image")
    r = fp.run_with_ports(other_code)
    check(r.returncode == 125 and len(calls) == 1, "another failure of a finished process is returned at once and not repeated")

    calls.clear()

    def always_taken(p):
        calls.append(p)
        raise RuntimeError("port is already allocated")
    try:
        fp.run_with_ports(always_taken, attempts=5)
        raised = False
    except RuntimeError:
        raised = True
    check(raised and len(calls) == 5 and len(set(calls)) == 5, "a port that is always taken: five tries with five different ports, then the error")

    calls.clear()

    def two(p, q):
        calls.append((p, q))
        return "ok"
    fp.run_with_ports(two, ports=2)
    check(len(calls) == 1 and calls[0][0] != calls[0][1], "two ports are two different numbers")

    # the text match is exact: a similar sentence is not a reason to repeat
    check(not fp.retryable(RuntimeError("port is allocated")) and not fp.retryable(RuntimeError("already allocated")), "similar words do not count")
    print(f"\n{fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
