"""Before the collector starts: looks at each queue file and at the room on the volume.

usage: queue-file-check.py DIRECTORY FREE_BYTES [WAIT_SECONDS]

1. A file the collector could not start with is moved aside as <file>.damaged-<seconds>, and the collector begins with a new one. The collector's own
   `recreate` covers what it finds in its first step only: it walks through the file's pages in a second thread, and a fault there ends the process, at
   every start. So the same walk is done here first: both headers, the length, and every page the records hang on (its number, its kind, its place and
   the places of its entries). The records themselves have no checksum in this format (bbolt, version 2), so damage inside one is not seen.
2. A file that cannot be READ is left where it is, and a line says so: that is a fault of the volume, not of the file. A file that another process
   has open (a collector that outlives its pod) is neither judged nor moved: the check waits until it is free, and a line says so.
3. With less than FREE_BYTES free, a starting collector cannot move the batches that were being sent back into the queue, and drops them without
   counting. So nothing starts until there is room; a line says so, again every 10 minutes.
4. One file kept aside per queue file: the newest. Copies that an interrupted compaction left (tempdb*) are removed, before the room is measured.
Every line is JSON. Only the standard library."""
import fcntl
import json
import os
import signal
import struct
import sys
import time

MAGIC, VERSION = 0xED0CDAED, 2
BRANCH, LEAF, BUCKET = 1, 2, 1


class Damaged(Exception):
    pass


def say(msg, **more):
    print(json.dumps({"level": "error", "msg": msg, **more}, separators=(",", ":")), flush=True)


def read(f, at, n):
    f.seek(at)
    b = f.read(n)
    if len(b) != n:
        raise OSError(f"{len(b)} of {n} bytes at {at}")
    return b


def header(f, at, size):
    """(transaction, pages, page size, root page) of a valid header at this place, or None."""
    if size < at + 80:
        return None
    m = read(f, at + 16, 64)
    magic, version, page, _, root, _, _, pages, txid, checksum = struct.unpack("<4I6Q", m)
    h = 0xCBF29CE484222325
    for c in m[:56]:
        h = (h ^ c) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
    return (txid, pages, page, root) if (magic, version, checksum) == (MAGIC, VERSION, h) else None


def walk(f, root, pages, page):
    """Every page that hangs on the root page, as the collector's library walks them."""
    seen, todo = bytearray(pages), [root]  # one byte a page: a queue of several GiB fits in the container's memory
    while todo:
        n = todo.pop()
        if not 2 <= n < pages:
            raise Damaged(f"page {n} is outside the file")
        number, kind, count, more = struct.unpack("<QHHI", read(f, n * page, 16))
        if number != n:
            raise Damaged(f"page {n} says it is page {number}")
        if kind not in (BRANCH, LEAF):
            raise Damaged(f"page {n} is of an unknown kind")
        if n + more >= pages:
            raise Damaged(f"page {n} ends outside the file")
        if any(seen[n:n + more + 1]):
            raise Damaged(f"page {n} is used twice")
        seen[n:n + more + 1] = b"\1" * (more + 1)
        end = (more + 1) * page
        if 16 + 16 * count > end or (kind == BRANCH and not count):
            raise Damaged(f"page {n} has an impossible number of entries")
        entries = read(f, n * page + 16, 16 * count)
        for i in range(count):
            if kind == BRANCH:
                pos, key, child = struct.unpack_from("<IIQ", entries, 16 * i)
                value, flags = 0, 0
                todo.append(child)
            else:
                flags, pos, key, value = struct.unpack_from("<4I", entries, 16 * i)
            at = 16 + 16 * i + pos
            if pos < 16 * (count - i) or at + key + value > end:
                raise Damaged(f"page {n} has an entry outside itself")
            if flags & BUCKET:
                if value < 16:
                    raise Damaged(f"page {n} has a bucket that is too short")
                child = struct.unpack("<Q", read(f, n * page + at + key, 8))[0]
                if child:  # 0: a small bucket, kept inside this entry
                    todo.append(child)


def look(f):
    """Raises Damaged when the collector could not start with the file, OSError when it cannot be read."""
    size = os.fstat(f.fileno()).st_size
    if not size:
        return  # a new file
    first = header(f, 0, size)
    second = None
    for page in ([first[2]] if first else []) + [4096, 8192, 16384, 65536]:
        second = header(f, page, size)
        if second and second[2] == page:
            break
        second = None
    best = max((h for h in (first, second) if h), default=None)
    if not best:
        raise Damaged("no valid header")
    _, pages, page, root = best
    if page < 512 or size < pages * page:
        raise Damaged(f"shorter than its header says ({pages * page} bytes)")
    walk(f, root, pages, page)


def locked(f):
    """The lock the collector holds on a file it has open (flock). True: another process has it. Else it is ours until the file is closed."""
    try:
        fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


def check(path):
    """One queue file. False while another process has it open: it changes under our eyes, so it is neither judged nor moved."""
    name, size = os.path.basename(path), None
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as f:
            if locked(f) or os.stat(path).st_ino != os.fstat(f.fileno()).st_ino:  # or the other process put a new file in its place
                return False
            try:
                look(f)
            except Damaged as why:
                try:
                    os.rename(path, f"{path}.damaged-{int(time.time())}")
                    say("queue file damaged, moved aside, its records are not delivered", file=name, bytes=size, reason=str(why))
                except OSError as e:
                    say("queue file damaged and cannot be moved aside", file=name, bytes=size, reason=str(why), error=str(e))
    except Exception as e:  # also a fault of this check: a file is never moved for that
        say("queue file could not be read, left in place", file=name, bytes=size, error=f"{type(e).__name__}: {e}")
    return True


def files(directory):
    return sorted(e.path for e in os.scandir(directory) if e.is_file(follow_symlinks=False))


def aside(name):
    """The queue file a file kept aside belongs to, or None. The collector names its own <file>.<date>T<time>.<ms>Z.backup."""
    if name.endswith(".backup"):
        return name.rsplit(".", 3)[0]
    return name.rsplit(".damaged-", 1)[0] if ".damaged-" in name else None


def wait_until(done, msg, wait):
    """Until done() gives None. What it gives instead goes into the line, at once and every 10 minutes."""
    said = None
    while (more := done()) is not None:
        if said is None or time.monotonic() - said >= 600:
            said = time.monotonic()
            say(msg, **more)
        time.sleep(wait)


def tidy(directory):
    """Copies that an interrupted compaction left, and all files kept aside but the newest per queue file."""
    newest = {}
    for path in files(directory):
        if os.path.basename(path).startswith("tempdb"):
            with open(path, "rb") as f:
                if not locked(f):
                    os.remove(path)
        elif aside(path):
            newest.setdefault(aside(path), []).append((os.stat(path).st_mtime, path))
    for kept in newest.values():
        for _, path in sorted(kept)[:-1]:
            os.remove(path)


def main(directory, free, wait=10):
    if not os.path.isdir(directory):
        return
    try:
        for path in files(directory):
            name = os.path.basename(path)
            if not aside(name) and not name.startswith("tempdb"):
                wait_until(lambda: None if check(path) else {"file": name}, "queue file is in use by another process, the collector starts when it is free", wait)
        tidy(directory)
    except OSError as e:
        say("queue directory could not be tidied", error=f"{type(e).__name__}: {e}")

    def room():
        s = os.statvfs(directory)
        return None if s.f_bavail * s.f_frsize >= free else {"free": s.f_bavail * s.f_frsize, "needed": free}
    wait_until(room, "queue volume is full, the collector starts when there is room", wait)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # the first process of a container ignores it otherwise
    main(sys.argv[1], int(sys.argv[2]), float(sys.argv[3]) if len(sys.argv) > 3 else 10)
