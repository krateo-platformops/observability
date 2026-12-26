#!/usr/bin/env python3
"""The chart on a plain bucket, a versioned bucket and a bucket with Object Lock and a default retention, with a store key that
holds exactly the policy the chart needs (not the root key); and which action of that policy each part of a run really needs.

  * the writer policy is the JSON the README gives; every action is removed in turn and the run is observed;
  * a full, an incremental, pruning and a restore with a list-and-get key, on each of the three buckets;
  * on a versioned or locked bucket a delete writes a delete marker: the keys stop being listed, the versions stay, the prune
    line says so, and the planner ignores the chain hidden by the marker;
  * the writer has neither DeleteObjectVersion nor a governance bypass and never needs them.
Needs docker, helm, PyYAML. Run through ~/krateo/heavy.sh.
"""
import json
import pathlib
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
WRITER = ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads", "s3:GetObject", "s3:PutObject",
          "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts", "s3:DeleteObject"]
OPTIONAL = ["s3:ListBucketVersions", "s3:GetBucketVersioning"]  # only for the prune line's versions_kept
P = "pre/audit/"


def versions(prefix):
    r = L.aws("s3api", "list-object-versions", "--bucket", L.bucket, "--prefix", prefix, "--output", "json")
    d = json.loads(r.stdout or "{}")
    cur = [v for v in d.get("Versions", []) if v.get("IsLatest")]
    old = [v for v in d.get("Versions", []) if not v.get("IsLatest")]
    return len(cur), len(old), len(d.get("DeleteMarkers", []))


def age(chain, bid, days):
    m = json.loads(L.get(f"{P}{chain}/{bid}/metadata.json"))
    t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    m["start_time"] = m["end_time"] = t
    L.put(f"{P}{chain}/{bid}/metadata.json", json.dumps(m))


try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(300)")
    # a part file over the multipart threshold (16 MiB): ClickHouse writes it with a multipart upload
    L.ch("CREATE TABLE appdb.big (k UInt32, v String CODEC(NONE)) ENGINE = MergeTree ORDER BY k")
    L.ch("INSERT INTO appdb.big SELECT number, randomString(1024) FROM numbers(40000) SETTINGS max_block_size = 40000")

    # --- the writer policy, action by action, on a plain bucket
    key, secret, pol = L.make_user("writer", WRITER + OPTIONAL)
    print("INFO  writer policy:", json.dumps(pol), flush=True)
    docs = L.render(L.sets_values([SET]))
    mp0 = int(L.ch("SELECT coalesce(sum(value), 0) FROM system.events WHERE event = 'S3CreateMultipartUpload'") or 0)
    rc, outs, line = L.run(docs, "audit", key=key, secret=secret)
    mp1 = int(L.ch("SELECT coalesce(sum(value), 0) FROM system.events WHERE event = 'S3CreateMultipartUpload'") or 0)
    ok(mp1 > mp0, "CONTROL ClickHouse really used a multipart upload for the 40 MB part file (S3CreateMultipartUpload rose), so the writer policy below is measured with it", (mp0, mp1))
    ok(rc == 0 and line and line["result"] == "success" and line["kind"] == "full", "a full backup with the writer policy (not the root key)", (rc, line, [o[2][-500:] for o in outs]))
    rc, outs, line = L.run(docs, "audit", key=key, secret=secret)
    ok(rc == 0 and line and line["result"] == "success" and line["kind"] == "incremental", "and an incremental, which reads its base", (rc, line, [o[2][-500:] for o in outs]))
    for act in WRITER:
        k2, s2, _ = L.make_user("w-" + act.split(":")[1].lower()[:20], [a for a in WRITER + OPTIONAL if a != act])
        rc, outs, line = L.run(docs, "audit", key=k2, secret=s2)
        good = rc == 0 and line and line["result"] == "success"
        print(f"INFO  without {act}: {'the run still succeeds (not needed here)' if good else 'the run FAILS (' + str(line and line['reason']) + ')'}", flush=True)
        L.last_without = getattr(L, "last_without", {})
        L.last_without[act] = bool(good)
    needed = [a for a, g in L.last_without.items() if not g]
    print("INFO  actions the run needs:", needed, flush=True)
    ok("s3:PutObject" in needed and "s3:GetObject" in needed and "s3:ListBucket" in needed, "CONTROL the basic actions are needed (the test can tell a missing one)", needed)
    k3, s3_, _ = L.make_user("w-noversions", [a for a in WRITER])
    rc, outs, line = L.run(docs, "audit", key=k3, secret=s3_)
    ok(rc == 0 and line and line["result"] == "success", "without the two optional version actions the run still succeeds", (rc, line))

    # --- three buckets
    for kind in ("plain", "versioned", "locked", "compliance"):
        b = f"bk-{kind}"
        if kind in ("locked", "compliance"):
            L.mc("mb", "--with-lock", f"l/{b}")
            L.mc("retention", "set", "--default", "GOVERNANCE" if kind == "locked" else "COMPLIANCE", "1d", f"l/{b}")
        else:
            L.mc("mb", f"l/{b}")
            if kind == "versioned":
                L.mc("version", "enable", f"l/{b}")
        L.bucket = b
        wk, ws, wp = L.make_user(f"w-{kind}", WRITER + OPTIONAL, bucket=b)
        rk, rs, _ = L.make_user(f"r-{kind}", ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"], bucket=b)
        docs = L.render(L.sets_values([SET]))
        rc, outs, l1 = L.run(docs, "audit", key=wk, secret=ws)
        ok(rc == 0 and l1 and l1["result"] == "success" and l1["kind"] == "full", f"[{kind}] full backup, ClickHouse's own writes succeed (Content-MD5 or not)", (rc, l1, [o[2][-600:] for o in outs]))
        if not (l1 and l1["result"] == "success"):
            continue
        L.ch("INSERT INTO appdb.events SELECT now(), 1000 + number FROM numbers(50)")
        expected = L.ch("SELECT count() FROM appdb.events")
        rc, outs, l2 = L.run(docs, "audit", key=wk, secret=ws)
        ok(rc == 0 and l2 and l2["result"] == "success" and l2["kind"] == "incremental", f"[{kind}] incremental backup", (rc, l2, [o[2][-600:] for o in outs]))
        chain = l1["backup_id"]
        cur, old, markers = versions(f"{P}{chain}/")
        print(f"INFO  [{kind}] after two backups: {cur} current versions, {old} noncurrent, {markers} delete markers", flush=True)
        # restore with the list-and-get key, in a scratch database
        L.ch("DROP DATABASE IF EXISTS scratch SYNC")
        L.ch("CREATE DATABASE scratch")
        inc = l2["backup_id"]
        q = f"RESTORE TABLE appdb.events AS scratch.events FROM S3('{L.endpoint}/{b}/{P}{chain}/{inc}', '{rk}', '{rs}')"
        r = lab.sh("docker", "exec", L.srv, "clickhouse-client", "--user", "admin", "--password", L.ch_admin_pw, "-q", q, check=False)
        n = L.ch("SELECT count() FROM scratch.events", check=False) if r.returncode == 0 else r.stderr[-300:]
        ok(n == expected, f"[{kind}] RESTORE with a store key that can only list and read", n)
        # a second chain (the first one is made older than fullEvery but inside the retention), then the first goes past the retention
        age(chain, chain, 10)
        age(chain, inc, 9)
        rc, outs, l3 = L.run(docs, "audit", key=wk, secret=ws)
        ok(rc == 0 and l3 and l3["result"] == "success" and l3["kind"] == "full", f"[{kind}] a full older than fullEvery starts chain 2", (rc, l3))
        age(chain, chain, 100)
        age(chain, inc, 90)
        before_keys = len(L.keys(f"{P}{chain}/"))
        rc, outs, l4 = L.run(docs, "audit", key=wk, secret=ws)
        err = "\n".join(o[2] for o in outs)
        listed = len(L.keys(f"{P}{chain}/"))
        cur, old, markers = versions(f"{P}{chain}/")
        print(f"INFO  [{kind}] after prune: {listed} keys listed of {before_keys}, {cur} current, {old} noncurrent versions, {markers} delete markers", flush=True)
        print("INFO  [" + kind + "] prune line:", [ln for ln in err.splitlines() if ln.startswith("prune:")][-1:], flush=True)
        ok(rc == 0 and l4 and l4["result"] == "success", f"[{kind}] the run succeeds while pruning", (rc, l4, err[-500:]))
        ok(listed == 0, f"[{kind}] no key of the pruned chain is listed any more", L.keys(f"{P}{chain}/")[:3])
        if kind == "plain":
            ok(cur == 0 and old == 0, "[plain] the objects are really gone", (cur, old, markers))
            ok("versions_kept=0" in err, "[plain] the prune line reports versions_kept=0", err[-400:])
        else:
            ok(old > 0 or cur > 0, f"[{kind}] the versions are still stored under a delete marker (the space is not freed)", (cur, old, markers))
            ok(markers > 0, f"[{kind}] delete markers were written", (cur, old, markers))
            ok("versions_kept=" in err and "versions_kept=0" not in err, f"[{kind}] and the prune line says so (versions_kept > 0), not that space was freed", err[-500:])
        # the planner ignores the chain hidden by delete markers
        rc, outs, l5 = L.run(docs, "audit", key=wk, secret=ws)
        m5 = json.loads(L.get(f"{P}{l3['backup_id']}/{l5['backup_id']}/metadata.json")) if l5 and l5.get("backup_id") else {}
        ok(rc == 0 and l5 and l5["kind"] == "incremental" and m5.get("base") == l3["backup_id"], f"[{kind}] with the old chain hidden by delete markers the next run is an incremental on chain 2", (rc, l5, m5.get("base")))
        # a governance retention is never bypassed: the writer holds no bypass, and the chart never asks
        if kind in ("locked", "compliance"):
            r = L.aws("s3api", "get-object-retention", "--bucket", b, "--key", L.keys(f"{P}")[0], check=False)
            print(f"INFO  [{kind}] retention of a current object:", (r.stdout or r.stderr)[-200:].strip().replace("\n", " "), flush=True)
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
