#!/usr/bin/env python3
"""Pruning, against a real ClickHouse server and a real S3 server (MinIO), by the chart's own scripts.

Chains are real (each made by a run of the chart's scripts); their ages are set by rewriting the times in their
metadata.json, which is all the pruner reads.

  - a chain whose NEWEST backup is older than retentionDays is deleted, whole (every backup of it, metadata.json last)
  - a chain whose FULL is older than the retention but whose newest incremental is not is kept, whole
  - the newest complete chain is never deleted, even when it is older than the retention (retentionDays 0 here)
  - other sets and other prefixes in the bucket are never touched
  - leftovers of a failed full (no metadata.json) go after two days, not before
  - a delete the store refuses (a bucket retention lock answers 403) is logged and the run still succeeds, leaves the chain
    exactly as it was, and the next run, when the store allows it, deletes it

Run: python3 charts/krateo-store-backup/tests/backup-prune-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import subprocess
import sys
import time
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "incremental", "fullEvery": "7d", "retentionDays": 30}
P = "pre/audit/"


def age(chain, bid, days):
    """Set a backup's metadata end_time (and start_time) to `days` days ago."""
    m = json.loads(L.get(f"{P}{chain}/{bid}/metadata.json"))
    t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    m["start_time"] = m["end_time"] = t
    L.put(f"{P}{chain}/{bid}/metadata.json", json.dumps(m))


def chain_keys(chain):
    return [k for k in L.keys(P) if k.startswith(f"{P}{chain}/")]


def run(docs, **kw):
    rc, outs, line = L.run(docs, "audit", **kw)
    return rc, line, outs[-1][2]


proxy = None
try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now(), number FROM numbers(100)")
    docs = L.render(L.sets_values([SET]))
    L.put("pre/otherset/keepme/keepme/metadata.json", json.dumps({"end_time": "2001-01-01T00:00:00Z"}))
    L.put("elsewhere/audit/keepme", "x")

    # chain 1: full and an incremental, both old
    _, l1, _ = run(docs)
    _, l1b, _ = run(docs)
    c1, c1b = l1["backup_id"], l1b["backup_id"]
    ok(l1["kind"] == "full" and l1b["kind"] == "incremental", "CONTROL chain 1 is a full and an incremental", (l1, l1b))
    # Every successful run prunes, so chain 1 is aged in two steps: past fullEvery (a new chain starts) but inside the retention
    # (the run that starts it leaves chain 1 alone: its newest backup is 10 days old, retention 30), and later past the retention.
    age(c1, c1, 20)
    age(c1, c1b, 10)
    # chain 2: an OLD full whose newest incremental is recent
    rc, l2, _ = run(docs)
    ok(l2["kind"] == "full" and l2["backup_id"] != c1, "CONTROL a full older than fullEvery starts chain 2", l2)
    c2 = l2["backup_id"]
    rc, l2b, _ = run(docs)
    c2b = l2b["backup_id"]
    ok(l2b["kind"] == "incremental", "CONTROL chain 2's incremental", l2b)
    ok(len(chain_keys(c1)) > 4, "CONTROL chain 1 (newest backup 10 days old, retention 30) survived the run that started chain 2", len(chain_keys(c1)))
    age(c1, c1, 100)
    age(c1, c1b, 90)
    age(c2, c2, 60)
    age(c2, c2b, 5)
    # chain 3 is made by this run, which then prunes
    rc, l3, err = run(docs)
    c3 = l3["backup_id"]
    ok(rc == 0 and l3["kind"] == "full" and c3 not in (c1, c2), "run 3 starts chain 3 and succeeds", (rc, l3))
    ok(not chain_keys(c1), "chain 1 (newest backup 90 days old, retention 30) is deleted whole", chain_keys(c1)[:3])
    ok(f"prune: chain {c1}: " in err, "and the run says so", err[-300:])
    ok(len(chain_keys(c2)) > 4 and f"{P}{c2}/{c2b}/metadata.json" in chain_keys(c2) and f"{P}{c2}/{c2}/metadata.json" in chain_keys(c2),
       "chain 2 (full 60 days old, newest incremental 5 days) is kept whole: only the newest backup decides", len(chain_keys(c2)))
    ok(f"{P}{c3}/{c3}/metadata.json" in chain_keys(c3), "chain 3 is kept")
    ok(L.keys("pre/otherset/") and L.keys("elsewhere/"), "another set's chain and another prefix are untouched", (L.keys("pre/otherset/"), L.keys("elsewhere/")))

    # leftovers of a failed full: the old go, the recent stay
    L.put(f"{P}20200101T000000Z-aaaaaaaa/20200101T000000Z-aaaaaaaa/.backup", "partial")
    recent = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() - 3600)) + "-bbbbbbbb"
    L.put(f"{P}{recent}/{recent}/.backup", "partial")
    rc, l4, err = run(docs)
    c3i = l4["backup_id"]
    ok(rc == 0 and l4["kind"] == "incremental", "run 4 is an incremental on chain 3", l4)
    ok(not chain_keys("20200101T000000Z-aaaaaaaa"), "a chain with no metadata.json older than two days is deleted", chain_keys("20200101T000000Z-aaaaaaaa"))
    ok(len(chain_keys(recent)) == 1, "one that is an hour old is left (a backup may be running)", chain_keys(recent))
    L.aws("s3api", "delete-object", "--bucket", lab.BUCKET, "--key", f"{P}{recent}/{recent}/.backup")

    # the newest complete chain is never deleted: retention 0 makes every chain older than the cutoff
    rc, l5, err = run(docs, env_extra={"RETENTION_DAYS": "0"})
    ok(rc == 0 and not chain_keys(c2), "with retention 0 the older chain 2 is deleted", chain_keys(c2)[:3])
    ok(f"{P}{c3}/{c3}/metadata.json" in chain_keys(c3) and f"{P}{c3}/{l5['backup_id']}/metadata.json" in chain_keys(c3),
       "but the newest complete chain, the one this run just wrote into, is not, though every backup is older than the cutoff", chain_keys(c3)[:4])

    # a refused delete
    docker_run = ["docker", "run", "-d", "--name", f"{L.s3}-deny", "--network", L.net, "-v", f"{pathlib.Path(__file__).resolve().parent}:/p:ro",
                  "--entrypoint", "python3", lab.S3CLI, "/p/deny-delete-proxy.py", L.s3, "9000", "9001"]
    lab.sh(*docker_run)
    L.created.append(("container", f"{L.s3}-deny"))
    time.sleep(2)
    age(c3, c3, 100)
    age(c3, l5["backup_id"], 90)
    age(c3, c3i, 80)
    deny = {"S3_ENDPOINT": f"http://{L.s3}-deny:9001"}
    n3 = sorted(chain_keys(c3))
    rc, l6, err = run(docs, stage_env={"finalize": deny})
    c6 = l6["backup_id"]
    ok(rc == 0 and l6["result"] == "success" and l6["kind"] == "full", "with the store refusing every delete the run still succeeds", (rc, l6, err[-300:]))
    ok("a delete was refused" in err and f"chain {c3}" in err, "and says which chain it could not delete", err[-400:])
    ok(sorted(chain_keys(c3)) == n3, "the refused chain is exactly as it was, metadata.json included (the data goes first, metadata.json last)", set(n3) ^ set(chain_keys(c3)))
    ok(f"{P}{c6}/{c6}/metadata.json" in chain_keys(c6), "and the new backup was recorded")
    # The AWS CLI exits 255 on some client-side errors. One such error in the middle of a prune must not leave the rest of the
    # chain behind (the listing afterwards decides, and the delete is retried): the first `s3 rm` of this run exits 255 at once.
    shims = L.tmp / "shim"
    shims.mkdir()
    shims.chmod(0o755)
    (shims / "aws").write_text('''#!/bin/sh
ep=""; opts=""
while :; do
  case "$1" in
    --endpoint-url) ep=$2; shift 2 ;;
    --cli-read-timeout|--cli-connect-timeout) opts="$opts $1 $2"; shift 2 ;;
    *) break ;;
  esac
done
if [ "$1" = s3 ] && [ "$2" = rm ] && [ ! -e /work/rm255 ]; then touch /work/rm255; echo "simulated client-side error" >&2; exit 255; fi
exec /usr/local/bin/aws --endpoint-url "$ep" $opts "$@"
''')
    (shims / "aws").chmod(0o755)
    rc, l7, err = run(docs, shims=shims)
    ok(rc == 0 and not chain_keys(c3), "a client-side exit 255 in the middle of a prune leaves nothing behind: the delete is checked by listing and retried", (rc, l7, len(chain_keys(c3)), err[-600:]))
    ok((L.last_work / "rm255").exists(), "CONTROL the simulated exit 255 happened (the shim left its marker)", err[-300:])
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
