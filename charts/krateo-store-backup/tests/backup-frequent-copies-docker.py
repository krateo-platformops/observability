#!/usr/bin/env python3
"""A frequent set and the copies check together (`mode: frequent` with `copiesCheck.enabled`): an ordinary set and a frequent one in a bucket of its own, on a real
ClickHouse server and a real S3 server (MinIO). The chart's own scripts run as its CronJobs run them, each job's `krateo.backup.copies` lines go into otel_logs, and
both sets' alerts are asked after each step.

  1. who writes lines: the ordinary set in every run, the frequent one in its clean-up only, each with its own place
  2. the normal life of both is quiet: copies that reach their age, a clean-up stopped in the middle, one the store refuses, a new full and a cleared chain of the ordinary set
  3. a folder that the store still names although nothing in it is listed is neither counted nor removed again
  4. a frequent copy that something else removed: only the frequent set's alert fires; one chain of the ordinary set: only that set's

Run: python3 charts/krateo-store-backup/tests/backup-frequent-copies-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "tests"))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"])
MAIN, SHORT = lab.BUCKET, "bk-short"
BASE = {"name": "audit", "databases": ["appdb"], "schedule": "25 * * * *", "mode": "incremental", "fullEvery": "1d", "retentionDays": 35}
SET = {"name": "recent", "mode": "frequent", "schedule": "1-59/5 * * * *", "retentionDays": 2, "s3": {"bucket": SHORT}, "frequent": {"baseSet": "audit"}}
SVC = "krateo-store-backup"
DDL = ("CREATE TABLE otel_logs (Timestamp DateTime64(9), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String)) "
       "ENGINE = MergeTree ORDER BY (ServiceName, Timestamp)")


def rendered(base=None, recent=None, **extra):
    return L.render(L.sets_values([{**BASE, **(base or {})}, {**SET, **(recent or {})}], s3={"endpoint": L.endpoint, "bucket": MAIN, "prefix": "pre"}, **{"copiesCheck": {"enabled": True}, **extra}))


def alert(docs, name):
    return next(d for d in docs if d["kind"] == "Alert" and d["metadata"]["name"] == f"{SVC}-{name}-copies-missing")


def fires(docs, name, only=None):
    """As HyperDX asks: the pipeline's rows of the last 15 minutes under the where, `above` is count >= threshold. only: read a part of the lines."""
    a = alert(docs, name)["spec"]
    w = a["where"]
    if only:
        assert w.count("FROM otel_logs WHERE ") == 1, w
        w = w.replace("FROM otel_logs WHERE ", f"FROM otel_logs WHERE {only} AND ")
    return int(L.ch(f"SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL 15 MINUTE AND ({w})")) >= a["threshold"]


def quiet(docs):
    return not fires(docs, "audit") and not fires(docs, "recent")


def put_line(body, svc=SVC):
    L.ch(f"INSERT INTO otel_logs VALUES (now64(9), '{svc}', '{body}', map('k8s.namespace.name', '{NS}'))")


def run(docs, name, **kw):
    """One job of the chart; its copies lines go into otel_logs. Returns the exit code, its result line, the copies lines and all output."""
    rc, outs, ln = L.run(docs, name, **kw)
    text = "\n".join(o[2] for o in outs)
    mine = [x for x in text.splitlines() if x.startswith('{"event":"krateo.backup.copies"')]
    for x in mine:
        put_line(x)
    return rc, ln or {}, [json.loads(x) for x in mine], text


def clean(docs, **kw):
    return run(docs, "recent", job="cleanup", **kw)


def seen(lines):
    return [(x["at"], x["chains"]) for x in lines]


def short(f, *a):
    """A call of the lab against the frequent set's bucket."""
    L.bucket = SHORT
    try:
        return f(*a)
    finally:
        L.bucket = MAIN


def old_copy(n, good=True):
    """A copy of the frequent set that is long past its retention. Returns its path."""
    p = f"pre/recent/20200101/20200101T00{n:02d}00Z-aaaaaaaa"
    short(L.put, f"{p}/data/x", "x")
    if good:
        short(L.put, f"{p}/metadata.json", "{}")
    return p


def path(ln):
    return f"pre/recent/{ln['backup_id'].split('T')[0]}/{ln['backup_id']}"


def age(chain, bid, days):
    k = f"pre/audit/{chain}/{bid}/metadata.json"
    m = json.loads(L.get(k))
    m["start_time"] = m["end_time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    L.put(k, json.dumps(m))


NS = ""
try:
    L.start()
    L.mc("mb", "--with-lock", f"l/{SHORT}")
    L.mc("retention", "set", "--default", "GOVERNANCE", "1d", f"l/{SHORT}")
    for q in ["CREATE DATABASE appdb", "CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts", "INSERT INTO appdb.events SELECT now(), number FROM numbers(1000)", DDL]:
        L.ch(q)
    docs = rendered()
    NS = alert(docs, "recent")["metadata"]["namespace"]
    put_line("unrelated pipeline row", svc="somebody-else")
    off = [d["metadata"]["name"] for d in rendered(copiesCheck={"enabled": False}) if d["kind"] == "Alert" and d["metadata"]["name"].endswith("-copies-missing")]
    ok(not off, "with copiesCheck off neither set has the alert", off)

    # --- 1. who writes lines
    rc, full, cp, txt = run(docs, "audit")
    ok(rc == 0 and seen(cp) == [("start", 0), ("end", 1)], "the ordinary set's first run: found 0, left 1", (rc, full, cp, txt[-400:]))
    rc, _, cp, txt = clean(docs)
    ok(rc == 0 and seen(cp) == [("start", 0), ("end", 0)] and quiet(docs), "a clean-up before the first frequent copy: found 0, quiet", (rc, cp, txt[-400:]))
    copies = []
    for i in range(3):
        L.ch(f"INSERT INTO appdb.events SELECT now(), number FROM numbers({10 + i})")
        rc, ln, cp, txt = run(docs, "recent")
        ok(rc == 0 and ln.get("base") == full["backup_id"] and not cp, f"frequent copy {i + 1} builds on the ordinary set's backup and writes no copies line", (rc, ln, cp, txt[-400:]))
        copies.append(ln)
    rc, ln, cp, txt = clean(docs)
    ok(rc == 0 and ln["deleted"] == 0 and seen(cp) == [("start", 3), ("end", 3)] and cp[0]["newest"] == copies[-1]["backup_id"], "the clean-up finds 3 good copies and names the newest", (rc, ln, cp, txt[-400:]))
    ok(cp and cp[0]["place"] == f"{L.endpoint}/{SHORT}/pre/recent", "the place is the frequent set's own bucket and path", cp[:1])
    ok(quiet(docs), "both alerts are quiet")

    # --- 2. and 3. the normal life of both
    p1, p2, p3 = old_copy(1), old_copy(2), old_copy(3, good=False)
    rc, ln, cp, txt = clean(docs)
    ok(rc == 0 and ln["deleted"] == 3 and seen(cp) == [("start", 5), ("end", 4), ("end", 3), ("end", 3)], "copies that reached their age: said before each good one goes, 3 left; the unfinished one is removed and not counted", (rc, ln, cp, txt[-400:]))
    r = L.aws("s3api", "list-objects-v2", "--bucket", SHORT, "--prefix", "pre/recent/20200101/", "--delimiter", "/", "--query", "CommonPrefixes[].Prefix", "--output", "json")
    ok(f"{p1}/" in (json.loads(r.stdout or "null") or []) and not short(L.keys, "pre/recent/20200101/"), "CONTROL this store still names the removed copies, with nothing listed in them", r.stdout[-300:])
    rc, ln, cp, _ = clean(docs)
    ok(rc == 0 and ln["deleted"] == 0 and seen(cp) == [("start", 3), ("end", 3)], "the next clean-up neither counts nor removes them again", (rc, ln, cp))
    ok(quiet(docs), "copies that reached their age fire nothing")
    ok(fires(docs, "recent", only="JSONExtractString(Body, 'at') = 'start'"), "CONTROL without the end lines the same clean-up would fire")

    # stopped right after a copy's metadata.json went: the job is killed from outside, as at a node's end
    old_copy(4)
    shims = L.tmp / "shim"
    shims.mkdir()
    (shims / "aws").write_text('''#!/bin/bash
if [[ " $* " == *" s3 rm "* ]]; then /usr/local/bin/aws "$@"; touch /work/removed; sleep 120; exit 0; fi
exec /usr/local/bin/aws "$@"
''')
    shims.chmod(0o755)
    (shims / "aws").chmod(0o755)

    def kill(stage, name, proc):
        for _ in range(90):
            if list(L.tmp.glob("work-*/removed")):
                break
            time.sleep(1)
        lab.sh("docker", "kill", name, check=False)

    rc, ln, cp, txt = clean(docs, shims=shims, watch=kill)
    ok(rc != 0 and not ln and seen(cp) == [("start", 4), ("end", 3)], "a clean-up killed in the middle: its last line already counts the copy as gone", (rc, ln, cp, txt[-400:]))
    rc, ln, cp, _ = clean(docs)
    ok(rc == 0 and ln["deleted"] == 1 and seen(cp) == [("start", 3), ("end", 3)] and quiet(docs), "the next one finds 3, removes the rest of it, and nothing fires", (rc, ln, cp))

    # a store that refuses the delete
    old_copy(5)
    key, secret, _ = L.make_user("nodelete", ["s3:ListBucket", "s3:GetObject", "s3:PutObject"], bucket=SHORT)
    rc, ln, cp, _ = clean(docs, key=key, secret=secret)
    ok(rc != 0 and ln.get("reason") == "delete_refused" and seen(cp) == [("start", 4), ("end", 3), ("end", 4)], "a refused delete: 4 at the end, because the copy is still there", (rc, ln, cp))
    rc, ln, cp, _ = clean(docs)
    ok(rc == 0 and seen(cp) == [("start", 4), ("end", 3), ("end", 3)] and quiet(docs), "the next clean-up removes it: quiet", (rc, ln, cp))

    # the ordinary set takes a new full, and later clears its old chain
    k1 = full["backup_id"]
    mine = sorted(short(L.keys, "pre/recent/"))
    age(k1, k1, 2)
    rc, full2, cp, _ = run(docs, "audit")
    ok(rc == 0 and full2.get("kind") == "full" and seen(cp) == [("start", 1), ("end", 2)], "the ordinary set's next full: left 2", (rc, full2, cp))
    rc, ln, cp, _ = run(docs, "recent")
    ok(rc == 0 and ln.get("base") == full2["backup_id"], "the next frequent copy builds on it", (rc, ln))
    copies.append(ln)
    age(k1, k1, 100)
    rc, ln, cp, txt = run(docs, "audit")
    ok(rc == 0 and f"prune: chain {k1}: " in txt and seen(cp) == [("start", 2), ("end", 1), ("end", 1)], "the ordinary set clears its old chain: left 1", (rc, ln, cp, txt[-400:]))
    ok(set(mine) <= set(short(L.keys, "pre/recent/")), "and nothing of the frequent set went with it")
    rc, ln, cp, _ = clean(docs)
    ok(rc == 0 and seen(cp) == [("start", 4), ("end", 4)] and quiet(docs), "the frequent set's clean-up finds its 4: both quiet", (rc, ln, cp))

    # --- 4. something else removed a copy
    L.aws("s3", "rm", f"s3://{SHORT}/{path(copies[0])}/", "--recursive")
    ok(quiet(docs), "CONTROL quiet before the next clean-up looks")
    rc, ln, cp, _ = clean(docs)
    ok(rc == 0 and ln["result"] == "success" and seen(cp)[:1] == [("start", 3)] and fires(docs, "recent"), "ONE FREQUENT COPY GONE before its age: the clean-up succeeds, and the frequent set's alert fires", (rc, ln, cp))
    ok(not fires(docs, "audit"), "the ordinary set's alert stays quiet")
    done = rendered(recent={"copiesConfirmedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))})
    time.sleep(3)
    ok(not fires(done, "recent"), "confirmed with the frequent set's own copiesConfirmedAt: quiet")
    for c in copies[1:]:
        L.aws("s3", "rm", f"s3://{SHORT}/{path(c)}/", "--recursive")
    L.ch("INSERT INTO appdb.events SELECT now(), number FROM numbers(9)")
    rc, ln, _, _ = run(done, "recent")
    ok(rc == 0 and ln.get("result") == "success", "every copy gone: the next copy is taken as usual", (rc, ln))
    rc, ln, cp, _ = clean(done)
    ok(rc == 0 and seen(cp)[:1] == [("start", 1)] and fires(done, "recent") and not fires(done, "audit"), "the clean-up finds 1 where 3 were left: fires, the earlier confirmation does not cover it", (rc, ln, cp))

    # the other way round: a chain of the ordinary set
    age(full2["backup_id"], full2["backup_id"], 2)
    rc, full3, cp, _ = run(done, "audit")
    ok(rc == 0 and full3.get("kind") == "full" and seen(cp)[-1:] == [("end", 2)], "the ordinary set has two chains", (rc, full3, cp))
    done = rendered(recent={"copiesConfirmedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))})
    time.sleep(3)
    L.aws("s3", "rm", f"s3://{MAIN}/pre/audit/{full2['backup_id']}/", "--recursive")
    run(done, "audit")
    clean(done)
    ok(fires(done, "audit") and not fires(done, "recent"), "ONE CHAIN OF THE ORDINARY SET GONE: that set's alert fires, the frequent set's does not")
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
