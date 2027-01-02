#!/usr/bin/env python3
"""The set's earlier copies are not listed any more: the lines each run writes (krateo.backup.copies), the alert <set>-copies-missing over them, the
README's example policies and its two commands that bring hidden copies back. A real ClickHouse server and a real S3 server (MinIO).

  1. the alert's `where`, as rendered, over planted lines: what fires it and what does not, each with the line that would turn it round
  2. real runs on a bucket with Object Lock and a one-day default, with EXACTLY the README's writer policy; each run's own lines go into otel_logs and the
     alert is asked after each: a first run, an increment, a clearing, a clearing that is stopped in the middle, one that the store refuses (all quiet); every
     copy hidden, one older chain hidden (both fire); a confirmed removal, a changed prefix, a new set (quiet)
  3. the README's commands, cut out of the README: every file is listed again and a copy of before is restored with the README's reader policy
  4. what the writer policy names as refused is refused; the same calls work for the store's administrator (so they are well formed)

Run: python3 charts/krateo-store-backup/tests/backup-copies-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import pathlib
import re
import secrets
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
SVC = "krateo-store-backup"
README = (lab.CHART / "README.md").read_text()
DDL = ("CREATE TABLE otel_logs (Timestamp DateTime64(9), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String)) "
       "ENGINE = MergeTree ORDER BY (ServiceName, Timestamp)")


def rendered(sets=None, **extra):
    return L.render(L.sets_values(sets or [SET], copiesCheck={"enabled": True}, **extra))


def alert(docs, name="audit"):
    return next(d for d in docs if d["kind"] == "Alert" and d["metadata"]["name"] == f"{SVC}-{name}-copies-missing")


def fires(docs, name="audit", only=None):
    """As HyperDX asks: the pipeline's rows of the last 15 minutes under the where, `above` is count >= threshold. only: read a part of the lines."""
    a = alert(docs, name)["spec"]
    w = a["where"]
    if only:
        assert w.count("FROM otel_logs WHERE ") == 1, w
        w = w.replace("FROM otel_logs WHERE ", f"FROM otel_logs WHERE {only} AND ")
    return int(L.ch(f"SELECT count() FROM otel_logs WHERE Timestamp >= now() - INTERVAL 15 MINUTE AND ({w})")) >= a["threshold"]


def put_line(body, ago=None, ns=None, svc=SVC):
    t = f"now64(9) - INTERVAL {ago} SECOND" if ago else "now64(9)"
    L.ch(f"INSERT INTO otel_logs VALUES ({t}, '{svc}', '{body}', map('k8s.namespace.name', '{ns or NS}'))")


def line(at, chains, newest, place="http://s/b/pre/audit", name="audit"):
    return json.dumps({"event": "krateo.backup.copies", "set": name, "at": at, "place": place, "chains": chains, "newest": newest}, separators=(",", ":"))


def fresh():
    L.ch("DROP TABLE IF EXISTS otel_logs SYNC")
    L.ch(DDL)
    put_line("unrelated pipeline row", 30, svc="somebody-else")


def run(docs, name="audit", **kw):
    """One run of the chart's CronJob; its copies lines go into otel_logs. Returns the exit code, the run line, the copies lines and all output."""
    rc, outs, ln = L.run(docs, name, key=W[0], secret=W[1], **kw)
    text = "\n".join(o[2] for o in outs)
    mine = [x for x in text.splitlines() if x.startswith('{"event":"krateo.backup.copies"')]
    for x in mine:
        put_line(x)
    return rc, ln or {}, [json.loads(x) for x in mine], text


def seen(lines):
    return [(x["at"], x["chains"], x["newest"]) for x in lines]


def age(chain, bid, days):
    m = json.loads(L.get(f"{P}{chain}/{bid}/metadata.json"))
    m["start_time"] = m["end_time"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    L.put(f"{P}{chain}/{bid}/metadata.json", json.dumps(m))


def policy(title):
    """The JSON of the README's policy, for this bucket and prefix."""
    part = README[README.index(f"**The {title}** ("):]
    return part[part.index("```json") + 7:part.index("```", part.index("```json") + 7)].replace("<bucket>", L.bucket).replace("<prefix>", "*")


def user(name):
    (L.tmp / f"{name}.json").write_text(policy(name))
    (L.tmp / f"{name}.json").chmod(0o644)
    k, s = "u" + secrets.token_hex(6), "s" + secrets.token_hex(16)
    L.mc("admin", "policy", "create", "l", name, f"/host/{name}.json")
    L.mc("admin", "user", "add", "l", k, s)
    L.mc("admin", "policy", "attach", "l", name, "--user", k)
    return k, s


def block(name, **env):
    """Runs a block of the README, as it stands there, with the administrator's key."""
    text = README[README.index(f"# BEGIN {name}\n"):README.index(f"# END {name}")]
    f = L.tmp / "readme.env"
    f.write_text("".join(f"{k}={v}\n" for k, v in {"AWS_ACCESS_KEY_ID": L.root_key, "AWS_SECRET_ACCESS_KEY": L.root_secret, "AWS_DEFAULT_REGION": "us-east-1", "AWS_PAGER": "",
                                                "ENDPOINT": L.endpoint, "BUCKET": L.bucket, **env}.items()))
    f.chmod(0o600)
    return lab.sh("docker", "run", "--rm", "--network", L.net, "--env-file", str(f), "--entrypoint", "bash", lab.S3CLI, "-c", text, check=False, timeout=900)


NS, W = "", (None, None)
try:
    L.start()
    docs = rendered()
    a = alert(docs)
    NS = a["metadata"]["namespace"]
    sp = a["spec"]
    ok(sp["thresholdType"] == "above" and sp["threshold"] == 1 and sp["interval"] == "15m" and sp["severity"] == "High", "above 1, every 15 minutes, High", sp)

    # --- 1. planted lines. c1 < c2 < c3 in time
    c1, c2, c3 = "20270101T000000Z-aaaaaaaa", "20270102T000000Z-aaaaaaaa", "20270103T000000Z-aaaaaaaa"
    fresh()
    ok(not fires(docs), "no line at all: quiet")
    put_line(line("start", 0, ""), 9000)
    ok(not fires(docs), "the first run ever finds nothing: quiet")
    put_line(line("end", 1, c1), 8900)
    put_line(line("start", 1, c1), 8000)
    ok(not fires(docs), "the next one finds what the first left: quiet")
    put_line(line("start", 0, ""), 7000)
    ok(fires(docs), "a run that finds no chain although the one before left one: fires")
    put_line(line("end", 1, c2), 6900)
    put_line(line("start", 1, c2), 600)
    ok(fires(docs), "and stays when later runs are good: the earlier copies are still missing")
    fresh()
    put_line(line("end", 3, c3), 9000)
    put_line(line("start", 2, c3), 8000)
    ok(fires(docs), "one chain fewer, the newest still there: fires")
    fresh()
    put_line(line("end", 3, c3), 9000)
    put_line(line("end", 2, c3), 8990)
    put_line(line("start", 2, c3), 8000)
    ok(not fires(docs), "one fewer because the run cleared one: quiet")
    fresh()
    put_line(line("end", 2, c3), 9000)
    put_line(line("start", 2, c2), 8000)
    ok(fires(docs), "as many chains, but the newest complete one is older: fires")
    fresh()
    put_line(line("end", 3, c3), 9000)
    put_line(line("start", 0, "", place="http://s/b/other/audit"), 8000)
    ok(not fires(docs), "another prefix, nothing there yet: quiet")
    put_line(line("start", 0, "", place="http://s/b/other/audit"), 7000)
    ok(not fires(docs), "and its second run, after a first one that failed: quiet")
    put_line(line("start", 0, ""), 6000)
    ok(fires(docs), "CONTROL the same line at the old place fires")
    fresh()
    put_line(line("end", 3, c3), 9000)
    put_line(line("start", 0, "", name="billing"), 8000)
    put_line(line("start", 0, ""), 8000, svc="another-service")
    put_line(line("start", 0, ""), 8000, ns="tenant-x")
    ok(not fires(docs), "another set, another service, and another namespace's first run with the same place: quiet")
    put_line(line("end", 1, c1), 7000, ns="tenant-x")
    put_line(line("start", 0, ""), 6000, ns="tenant-x")
    ok(fires(docs), "another namespace whose own copies are gone: fires (it must reach us)")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ok(fires(rendered([dict(SET, copiesConfirmedAt=now)])), "and our own copiesConfirmedAt does not confirm theirs")
    fresh()
    put_line(line("end", 3, c3), 9 * 86400 - 60)
    put_line(line("start", 0, ""), 8 * 86400)
    ok(not fires(docs), "older than the log retention (7d): quiet")
    ok(not fires(rendered(alerting={"enabled": True, "logRetention": "30d"})), "with logs kept for 30 days a finding is left out after 7 days too")
    put_line(line("end", 3, c3), 6 * 86400 + 60)
    put_line(line("start", 0, ""), 6 * 86400)
    ok(fires(docs), "CONTROL one of 6 days ago is not")

    # --- 2. real runs, with the README's writer policy, on a bucket with a default lock
    L.bucket = "bk-copies"
    L.mc("mb", "--with-lock", f"l/{L.bucket}")
    L.mc("retention", "set", "--default", "GOVERNANCE", "1d", f"l/{L.bucket}")
    W, R = user("writer"), user("reader")
    docs = rendered()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now(), number FROM numbers(100)")
    fresh()
    rc, l1, cp, txt = run(docs)
    k1 = l1.get("backup_id")
    ok(rc == 0 and l1.get("kind") == "full" and seen(cp) == [("start", 0, ""), ("end", 1, k1)], "a first run with the README's writer policy: found 0, left 1", (rc, l1, cp, txt[-500:]))
    ok(cp and cp[0]["place"] == f"{L.endpoint}/{L.bucket}/pre/audit", "the line names the place", cp[:1])
    ok(not fires(docs), "a first run: quiet")
    rc, l1b, cp, _ = run(docs)
    ok(rc == 0 and l1b.get("kind") == "incremental" and seen(cp) == [("start", 1, k1), ("end", 1, k1)] and not fires(docs), "an increment: found 1, left 1, quiet", (rc, cp))
    age(k1, k1, 20)
    age(k1, l1b["backup_id"], 10)
    rc, l2, cp, _ = run(docs)
    k2 = l2.get("backup_id")
    ok(l2.get("kind") == "full" and seen(cp) == [("start", 1, k1), ("end", 2, k2)] and not fires(docs), "a second chain: left 2, quiet", cp)
    age(k1, k1, 100)
    age(k1, l1b["backup_id"], 90)
    rc, l2b, cp, txt = run(docs)
    ok(rc == 0 and f"prune: chain {k1}: " in txt and seen(cp) == [("start", 2, k2), ("end", 1, k2), ("end", 1, k2)], "a run that clears a chain says 1 before it clears and 1 at its end", (rc, cp, txt[-400:]))
    r = L.aws("s3api", "list-objects-v2", "--bucket", L.bucket, "--prefix", P, "--delimiter", "/", "--query", "CommonPrefixes[].Prefix", "--output", "json")
    ok(f"{P}{k1}/" in json.loads(r.stdout) and not L.keys(f"{P}{k1}/"), "CONTROL this store still names the cleared chain's folder, with nothing listed in it", r.stdout[-300:])
    rc, l2c, cp, _ = run(docs)
    ok(seen(cp)[:1] == [("start", 1, k2)] and not fires(docs), "the next run finds 1: quiet", cp)
    ok(fires(docs, only="JSONExtractString(Body, 'at') = 'start'"), "CONTROL without the end lines the same clearing would fire")

    # a clearing that is stopped in the middle: the second `s3 rm` (metadata.json, after which the chain is gone) ends the whole stage
    age(k2, k2, 20)
    for b in (l2b, l2c):
        age(k2, b["backup_id"], 10)
    _, l3, cp, _ = run(docs)
    k3 = l3.get("backup_id")
    for b in (k2, l2b["backup_id"], l2c["backup_id"]):
        age(k2, b, 90)
    shims = L.tmp / "shim"
    shims.mkdir()
    (shims / "aws").write_text('''#!/bin/bash
all=" $* "
if [[ "$all" == *" s3 rm "* ]]; then
  echo x >> /work/rm.calls
  /usr/local/bin/aws "$@"; rc=$?
  if [ "$(wc -l < /work/rm.calls)" -ge 2 ]; then kill -TERM 1; sleep 20; fi
  exit $rc
fi
exec /usr/local/bin/aws "$@"
''')
    shims.chmod(0o755)
    (shims / "aws").chmod(0o755)
    rc, lk, cp, txt = run(docs, shims=shims)
    left = [k for k in L.keys(P) if k.startswith(f"{P}{k2}/")]
    ok(rc != 0 and lk.get("reason") == "deadline" and not left, "CONTROL a run is stopped right after it cleared a chain", (rc, lk, left[:3], txt[-400:]))
    ok(seen(cp) == [("start", 2, k3), ("end", 1, k3)], "its last line already counts that chain as gone", cp)
    rc, l3c, cp, _ = run(docs)
    ok(rc == 0 and seen(cp)[:1] == [("start", 1, k3)] and not fires(docs), "the next run finds 1: quiet", (rc, cp))

    # a store that refuses every delete: the chain stays, and the count says so
    for d in (20, 90):
        for b in sorted({k.split("/")[3] for k in L.keys(f"{P}{k3}/") if k.endswith("/metadata.json")}):
            age(k3, b, d if d == 90 else (20 if b == k3 else 10))
        if d == 20:
            _, l4, cp, _ = run(docs)
            k4 = l4.get("backup_id")
    lab.sh("docker", "run", "-d", "--name", f"{L.s3}-deny", "--network", L.net, "-v", f"{pathlib.Path(__file__).resolve().parent}:/p:ro",
           "--entrypoint", "python3", lab.S3CLI, "/p/deny-delete-proxy.py", L.s3, "9000", "9001")
    L.created.append(("container", f"{L.s3}-deny"))
    time.sleep(2)
    rc, _, cp, txt = run(docs, stage_env={"finalize": {"S3_ENDPOINT": f"http://{L.s3}-deny:9001"}})
    ok(rc == 0 and "a delete was refused" in txt and [x["chains"] for x in cp] == [2, 1, 2], "a refused clearing: 1 before it, 2 at the end, because the chain is still there", (rc, cp, txt[-400:]))

    # every copy is hidden by something else. (The refused run above wrote its end lines with the proxy's address, so the place's last line is that run's start: 2.)
    before = [k for k in L.keys(P) if not k.endswith("/.lock")]
    want = L.ch("SELECT count() FROM appdb.events")
    time.sleep(2)
    at = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    time.sleep(2)
    L.aws("s3", "rm", f"s3://{L.bucket}/{P}", "--recursive", key=W[0], secret=W[1])
    ok(len(before) > 8 and not L.keys(P), "CONTROL nothing of the set is listed", (len(before), L.keys(P)[:3]))
    ok(not fires(docs), "CONTROL quiet before the next run looks")
    rc, l5, cp, _ = run(docs)
    k5 = l5.get("backup_id")
    ok(rc == 0 and l5.get("result") == "success" and l5.get("kind") == "full" and seen(cp)[:1] == [("start", 0, "")], "the next run succeeds with a full copy and finds 0 chains", (rc, l5, cp))
    ok(fires(docs), "EARLIER COPIES GONE: fires")
    run(docs)
    ok(fires(docs), "and after one more good run it still does")
    m = re.search(r"SELECT .*? ORDER BY Timestamp DESC", alert(docs)["spec"]["runbook"])
    out = L.ch(m.group(0) + " FORMAT TSV") if m else ""
    ok("\tstart\t0\t" in out and f"/{L.bucket}/pre/audit" in out, "the runbook's query shows the moment", out[:400])
    done = rendered([dict(SET, copiesConfirmedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1)))])
    time.sleep(2)
    ok(not fires(done), "confirmed with copiesConfirmedAt: quiet")

    # --- 3. the README's commands
    r = block("hidden-count", P=P, AT=at)
    ok(r.stdout.strip().isdigit() and int(r.stdout) >= len(before), f"the README's count finds the {len(before)} hidden files", (r.stdout, r.stderr[-300:]))
    r = block("hidden-back", P=P, AT=at)
    now_listed = set(L.keys(P))
    ok(r.returncode == 0 and not r.stdout.strip() and not [k for k in before if k not in now_listed], "the README's command brings every file back", (r.returncode, r.stdout[-300:], r.stderr[-300:]))
    ok(f"{P}{k5}/{k5}/metadata.json" in now_listed, "and the copy taken since is still there")
    newest = max(k.split("/")[3] for k in before if k.startswith(f"{P}{k4}/") and k.endswith("/metadata.json"))
    L.ch("CREATE DATABASE scratch")
    r = lab.sh("docker", "exec", "-i", L.srv, "clickhouse-client", "--user", "admin", f"--password={L.ch_admin_pw}", check=False,
               input=f"RESTORE TABLE appdb.events AS scratch.events FROM S3('{L.endpoint}/{L.bucket}/{P}{k4}/{newest}', '{R[0]}', '{R[1]}')")
    ok(r.returncode == 0 and L.ch("SELECT count() FROM scratch.events", check=False) == want, "a copy of before is restored with the README's reader policy", r.stderr[-400:])
    rc, _, cp, _ = run(docs)
    ok(rc == 0 and not fires(done), "the next run finds more chains than were left: quiet", cp)

    # one older chain only
    L.aws("s3", "rm", f"s3://{L.bucket}/{P}{k4}/", "--recursive", key=W[0], secret=W[1])
    rc, l6, cp, _ = run(docs)
    ok(rc == 0 and l6.get("kind") == "incremental" and fires(done), "one older chain is gone, the run is an ordinary increment: fires, the earlier confirmation does not cover it", (rc, l6, cp))

    # a changed prefix and a new set
    time.sleep(1)
    t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))
    time.sleep(2)
    both = [dict(SET, copiesConfirmedAt=t, s3={"prefix": "moved"}), dict(SET, name="billing")]
    moved = rendered(both)
    ok(not fires(moved), "CONTROL quiet before the prefix changes")
    rc, l7, cp, _ = run(moved)
    ok(rc == 0 and l7.get("kind") == "full" and seen(cp)[:1] == [("start", 0, "")] and cp[0]["place"].endswith("/moved/audit") and not fires(moved), "another prefix: a full copy, 0 chains found, quiet", (rc, l7, cp))
    rc, _, cp, _ = run(moved, name="billing")
    ok(rc == 0 and seen(cp)[:1] == [("start", 0, "")] and not fires(moved, "billing") and not fires(moved), "a new set: quiet", (rc, cp))

    # --- 4. what the policy names as refused
    L.aws("s3api", "put-object", "--bucket", L.bucket, "--key", "pre/scrap", "--body", "/host/put.bin")
    vid = json.loads(L.aws("s3api", "list-object-versions", "--bucket", L.bucket, "--prefix", "pre/scrap", "--output", "json").stdout)["Versions"][0]["VersionId"]
    one = ["--bucket", L.bucket, "--key", "pre/scrap", "--version-id", vid]
    soon = json.dumps({"Mode": "GOVERNANCE", "RetainUntilDate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))})
    calls = [("the rule for old versions", ["put-bucket-lifecycle-configuration", "--bucket", L.bucket, "--lifecycle-configuration",
                                            json.dumps({"Rules": [{"ID": "x", "Status": "Enabled", "Filter": {"Prefix": ""}, "NoncurrentVersionExpiration": {"NoncurrentDays": 9}}]})]),
             ("the default lock", ["put-object-lock-configuration", "--bucket", L.bucket, "--object-lock-configuration",
                                   json.dumps({"ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 1}}})]),
             ("a shorter lock, with the bypass header", ["put-object-retention", *one, "--bypass-governance-retention", "--retention", soon]),
             ("a legal hold", ["put-object-legal-hold", *one, "--legal-hold", "Status=OFF"]),
             ("an old version, with the bypass header", ["delete-object", *one, "--bypass-governance-retention"])]
    for what, args in calls:
        for who, (k, s) in (("writer", W), ("reader", R)):
            r = L.aws("s3api", *args, key=k, secret=s, check=False)
            ok(r.returncode != 0 and "AccessDenied" in r.stderr, f"{who}: {what} is refused", r.stderr[-300:] or "it was done")
    for what, args in calls:
        r = L.aws("s3api", *args, check=False)
        ok(r.returncode == 0, f"CONTROL the store's administrator may: {what}", r.stderr[-300:])
    r = L.aws("s3api", "put-bucket-versioning", "--bucket", L.bucket, "--versioning-configuration", "Status=Suspended", key=W[0], secret=W[1], check=False)
    ok(r.returncode != 0 and "AccessDenied" in r.stderr, "writer: versioning can't be suspended", r.stderr[-300:])
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
