#!/usr/bin/env python3
"""Time and peak memory of `SELECT count() FROM t FINAL` on a ReplacingMergeTree shaped like a usage table.

The table: a window start, a composition id and a metric name in the sorting key, monthly partitions of the window start,
a version column. Inserts do not collapse duplicates inside a block (optimize_on_insert = 0), as the platform's writers do not. About a tenth of the rows are a second, newer version of a key that already exists, so FINAL has
something to collapse. For each size (default 10, 50 and 70 million rows) the script loads the table, lets background
merges settle, then runs the count with and without `do_not_merge_across_partitions_select_final` (3 runs each by default,
the two settings interleaved so that machine noise lands on both) and takes the server's own figures for each run from
system.query_log (duration and peak memory of the query), next to the wall time it measured. Caches that would make a
later run faster (mark and uncompressed caches, the OS page cache is left alone) are dropped before every run.

The count each run returns is compared with the number of distinct keys, computed once per size with GROUP BY; a run that
returns something else makes the script exit 1 (the setting is only safe when no key spans two partitions, which holds here
because the window start is in the key and the partition is a function of it).

Output: one TSV row per run on --out (and on stdout):
  rows  setting  run  wall_seconds  server_seconds  peak_memory_mb  count  distinct_keys  parts  disk_mb  stored_rows  merges
where setting is `default` or `do_not_merge_across_partitions`, stored_rows is the row count of the table before FINAL (background
merges may have collapsed duplicates already) and merges is `settled` (merges left to finish before measuring) or `stopped` (--stop-merges).

Needs docker (it starts one ClickHouse server container and removes it at the end) and python3 (standard library only).
Run:  python3 hack/final-counts-bench.py [--sizes 10000000,50000000,70000000] [--runs 3] [--out results.tsv]
      [--image clickhouse/clickhouse-server:26.10.3.7] [--memory 0] [--keep]
A small smoke run: --sizes 200000,400000 --runs 1
"""
import argparse
import json
import re
import secrets
import subprocess
import sys
import time
import uuid

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
SETTINGS = (("default", 0), ("do_not_merge_across_partitions", 1))
BATCH = 5_000_000
MONTHS = 12
COMPOSITIONS = 2000
METRICS = 20


def sh(*args, check=True, input=None):
    r = subprocess.run(list(args), capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise SystemExit(f"{' '.join(args[:5])} failed ({r.returncode}): {(r.stderr or r.stdout)[-600:]}")
    return r


class Server:
    def __init__(self, image, memory):
        self.name = "final-bench-" + uuid.uuid4().hex[:8]
        self.pw = secrets.token_hex(8)
        cmd = ["docker", "run", "-d", "--name", self.name, "-e", "CLICKHOUSE_USER=bench", "-e", f"CLICKHOUSE_PASSWORD={self.pw}",
               "--ulimit", "nofile=262144:262144"]
        if memory:
            cmd += ["--memory", memory]
        sh(*cmd, image)
        for _ in range(120):
            if self.q("SELECT 1", check=False) == "1":
                return
            time.sleep(1)
        sh("docker", "logs", "--tail", "20", self.name, check=False)
        raise SystemExit("the server did not come up in 120 s")

    def q(self, sql, check=True):
        r = sh("docker", "exec", "-i", self.name, "clickhouse-client", "--user", "bench", "--password", self.pw,
               "--multiquery", input=sql, check=check)
        return r.stdout.strip() if r.returncode == 0 else None

    def drop(self):
        sh("docker", "rm", "-f", "-v", self.name, check=False)


def load(srv, rows, stop_merges):
    """Rows are generated on the server. Key k = n % unique: the first `unique` rows are the keys, the rest are second versions."""
    unique = int(rows * 0.9)
    srv.q("DROP TABLE IF EXISTS t SYNC")
    srv.q("SYSTEM START MERGES")
    srv.q(f"""CREATE TABLE t (window_start DateTime, composition_id String, metric LowCardinality(String), value Float64, version UInt64)
              ENGINE = ReplacingMergeTree(version) PARTITION BY toYYYYMM(window_start)
              ORDER BY (window_start, composition_id, metric)""")
    if stop_merges:
        srv.q("SYSTEM STOP MERGES t")
    done = 0
    while done < rows:
        n = min(BATCH, rows - done)
        srv.q(f"""INSERT INTO t SELECT
                    toDateTime('2026-01-01 00:00:00') + intDiv(cityHash64(k, 1) % ({MONTHS} * 30 * 96), 1) * 900 AS window_start,
                    concat('comp-', toString(cityHash64(k, 2) % {COMPOSITIONS})) AS composition_id,
                    concat('metric_', toString(cityHash64(k, 3) % {METRICS})) AS metric,
                    toFloat64(cityHash64(k, 4) % 100000) / 10 AS value,
                    n AS version
                  FROM (SELECT number + {done} AS n, (number + {done}) % {unique} AS k FROM numbers({n}))
                  SETTINGS max_insert_threads = 4, max_partitions_per_insert_block = 100, optimize_on_insert = 0""")
        done += n
    # let background merges settle: no merge running and the part count unchanged for 20 s (at most 15 minutes)
    last, stable, deadline = None, 0, time.time() + 900
    while not stop_merges and time.time() < deadline and stable < 4:
        parts = srv.q("SELECT count() FROM system.parts WHERE table = 't' AND active")
        running = srv.q("SELECT count() FROM system.merges WHERE table = 't'")
        stable = stable + 1 if (parts == last and running == "0") else 0
        last = parts
        time.sleep(5)
    parts = int(srv.q("SELECT count() FROM system.parts WHERE table = 't' AND active"))
    disk = int(srv.q("SELECT sum(bytes_on_disk) FROM system.parts WHERE table = 't' AND active")) // 1048576
    stored = int(srv.q("SELECT count() FROM t"))  # background merges may already have collapsed some duplicates
    distinct = int(srv.q("SELECT count() FROM (SELECT 1 FROM t GROUP BY window_start, composition_id, metric) "
                         "SETTINGS max_bytes_before_external_group_by = 8000000000"))
    return parts, disk, distinct, stored


def measure(srv, flag):
    qid = "bench-" + uuid.uuid4().hex
    srv.q("SYSTEM DROP MARK CACHE; SYSTEM DROP UNCOMPRESSED CACHE")
    t0 = time.time()
    out = srv.q(f"SELECT count() FROM t FINAL SETTINGS do_not_merge_across_partitions_select_final = {flag}, log_queries = 1, "
                f"log_comment = '{qid}'")
    wall = time.time() - t0
    srv.q("SYSTEM FLUSH LOGS")
    row = srv.q(f"SELECT query_duration_ms, memory_usage FROM system.query_log WHERE type = 'QueryFinish' AND log_comment = '{qid}' "
                f"ORDER BY event_time_microseconds DESC LIMIT 1 FORMAT TSV")
    if not row:
        raise SystemExit("the query is not in system.query_log")
    ms, mem = row.split("\t")
    return wall, int(ms) / 1000.0, int(mem) / 1048576.0, int(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sizes", default="10000000,50000000,70000000")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default="final-counts.tsv")
    ap.add_argument("--image", default=IMAGE)
    ap.add_argument("--memory", default="", help="docker --memory for the server container (default: no limit)")
    ap.add_argument("--stop-merges", action="store_true", help="SYSTEM STOP MERGES before loading: FINAL on every part as inserted (the worst case)")
    ap.add_argument("--keep", action="store_true", help="leave the server container in place")
    a = ap.parse_args()
    sizes = [int(x) for x in a.sizes.split(",") if x]
    if not sizes or a.runs < 1 or any(s < 1000 for s in sizes):
        raise SystemExit("--sizes must be row counts of at least 1000 and --runs at least 1")
    header = "rows\tsetting\trun\twall_seconds\tserver_seconds\tpeak_memory_mb\tcount\tdistinct_keys\tparts\tdisk_mb\tstored_rows\tmerges"
    srv = Server(a.image, a.memory)
    bad = 0
    try:
        digest = sh("docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", a.image, check=False).stdout.strip()
        version = srv.q("SELECT version()")
        print(f"# image {a.image} digest {digest or 'unknown'} server {version}", file=sys.stderr, flush=True)
        with open(a.out, "w") as f:
            for line in (header,):
                f.write(line + "\n"); print(line, flush=True)
            for rows in sizes:
                print(f"# loading {rows} rows", file=sys.stderr, flush=True)
                parts, disk, distinct, stored = load(srv, rows, a.stop_merges)
                print(f"# {rows} rows: {parts} parts, {disk} MB, {distinct} distinct keys", file=sys.stderr, flush=True)
                for run in range(1, a.runs + 1):
                    for name, flag in SETTINGS:
                        wall, secs, mem, count = measure(srv, flag)
                        if count != distinct:
                            bad += 1
                            print(f"# WRONG: {rows} rows, {name}, run {run}: count {count}, distinct keys {distinct}", file=sys.stderr, flush=True)
                        line = f"{rows}\t{name}\t{run}\t{wall:.2f}\t{secs:.2f}\t{mem:.0f}\t{count}\t{distinct}\t{parts}\t{disk}\t{stored}\t{'stopped' if a.stop_merges else 'settled'}"
                        f.write(line + "\n"); f.flush(); print(line, flush=True)
    finally:
        if not a.keep:
            srv.drop()
    if bad:
        raise SystemExit(f"{bad} run(s) returned a count that is not the number of distinct keys")


if __name__ == "__main__":
    main()
