#!/usr/bin/env python3
"""The tests run as a ClickHouse user with exactly the profile of the platform's backup user (max_execution_time 21600,
max_memory_usage 2 GiB, max_threads 4, readonly 0, max_concurrent_queries_for_user 8, with its constraints), and:

  1. TWO SETS AT THE SAME TIME, three rounds, under that one user: both succeed every round, in their own prefixes, the
     second round on each is an incremental of its own chain.
  2. A TIMEOUT FROM THE PROFILE: a user whose profile says max_execution_time 5 and a store that never answers. The server stops the
     async backup itself (code 159) before the chart's own limit, and the run must say backup_timeout, with the profile named in the
     detail, not a generic failure.
  3. A USER AT ITS LIMIT of concurrent queries (code 202): reason query_limit, not clickhouse_unreachable.
Needs docker, helm, PyYAML. Run through ~/krateo/heavy.sh.
"""
import json
import pathlib
import sys
import threading
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
A = {"name": "alpha", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35}
B = {"name": "beta", "tables": ["otherdb.t1"], "schedule": "30 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 35}

L = lab.Lab(databases=["appdb"], tables=["otherdb.t1"])
try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE DATABASE otherdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("CREATE TABLE otherdb.t1 (a UInt32) ENGINE = MergeTree ORDER BY a")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(500)")
    L.ch("INSERT INTO otherdb.t1 SELECT number FROM numbers(300)")
    prof = L.ch("SELECT name, value FROM system.settings WHERE name IN ('max_execution_time','max_memory_usage','max_threads','readonly','max_concurrent_queries_for_user') ORDER BY name",
                user=L.user, pw=L.user_pw)
    print("INFO  the user's effective settings:", prof.replace("\n", "; "), flush=True)
    ok("max_execution_time\t21600" in prof and "max_concurrent_queries_for_user\t8" in prof, "CONTROL the user runs under the platform backup profile", prof)
    docs = L.render(L.sets_values([A, B]))
    lines = {}
    for rnd in range(3):
        res = {}

        def go(name):
            res[name] = L.run(docs, name)
        ts = [threading.Thread(target=go, args=(n,)) for n in ("alpha", "beta")]
        [t.start() for t in ts]
        [t.join() for t in ts]
        for n in ("alpha", "beta"):
            rc, outs, ln = res[n]
            ok(rc == 0 and ln and ln["result"] == "success" and ln["kind"] == ("full" if rnd == 0 else "incremental"),
               f"round {rnd + 1}: set {n} succeeds as {'a full' if rnd == 0 else 'an incremental'} while the other set runs", (rc, ln, [o[2][-300:] for o in outs]))
            lines.setdefault(n, []).append(ln)
        L.ch("INSERT INTO appdb.events SELECT now(), 1000 + number FROM numbers(20)")
        L.ch("INSERT INTO otherdb.t1 SELECT 1000 + number FROM numbers(20)")
    for n in ("alpha", "beta"):
        ks = L.keys(f"pre/{n}/")
        chains = {k.split("/")[2] for k in ks}
        ok(len(chains) == 1 and all(k.startswith(f"pre/{n}/") for k in ks), f"set {n}: one chain, only under its own prefix", chains)
finally:
    L.stop()

# 2. a profile timeout
L = lab.Lab(databases=["appdb"], profile={"max_execution_time": 5, "constraints": {"max_execution_time": {"max": 21600}, "max_threads": {"max": 4},
            "max_concurrent_queries_for_user": {"const": True}, "max_memory_usage": {"max": 2147483648}}})
try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(100)")
    docs = L.render(L.sets_values([A]))
    rc, outs, ln = L.run(docs, "alpha", stage_env={"backup": {"S3_ENDPOINT": "http://10.255.255.1:9000", "BACKUP_TIMEOUT_SECONDS": "300"}})
    bo = "\n".join(o[2] for o in outs)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "backup_timeout", "the profile's max_execution_time stops the backup: reason backup_timeout, non-zero exit", (rc, ln, bo[-500:]))
    ok("profile" in bo and ("TIMEOUT_EXCEEDED" in bo or "159" in bo), "and the detail names the ClickHouse profile and the code", bo[-500:])
finally:
    L.stop()

# 3. the user's limit on concurrent queries (the platform's first release had 2): overlapping work fails with a reason of its own
import subprocess  # noqa: E402
import time  # noqa: E402
L = lab.Lab(databases=["appdb"], profile={"max_concurrent_queries_for_user": 2})
try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(100)")
    docs = L.render(L.sets_values([A]))
    busy = [subprocess.Popen(["docker", "exec", L.srv, "clickhouse-client", "--user", L.user, "--password", L.user_pw, "-q",
                              "SELECT sleepEachRow(1) FROM numbers(90) SETTINGS max_block_size = 1 FORMAT Null"]) for _ in range(2)]
    time.sleep(3)
    try:
        rc, outs, ln = L.run(docs, "alpha")
    finally:
        [b.kill() for b in busy]
    bo = "\n".join(o[2] for o in outs)
    ok(rc != 0 and ln and ln["result"] == "failed" and ln["reason"] == "query_limit", "a user at its limit of concurrent queries: reason query_limit, not clickhouse_unreachable", (rc, ln, bo[-400:]))
    ok("max_concurrent_queries_for_user" in bo, "and the detail names the setting", bo[-400:])
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
