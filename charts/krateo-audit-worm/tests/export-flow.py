#!/usr/bin/env python3
"""The daily export, end to end: the chart's own two containers against a real ClickHouse and a real S3 server (MinIO).

    python3 tests/export-flow.py [--only a,b,...] [--mutant chain|overwrite|retain] [--tz Europe/Rome]

Scenarios (each starts from a clean chain, bucket and bookkeeping table):
  boundaries   the day rule on a chain with a window ending exactly at midnight, an empty day, a day no window starts in; the auditors' script on the output
  blocked      an unsealed day and the grace period block a day; nothing is written; then the day goes out
  resume       the Job killed after each of several objects, then run again: the result is the one of a clean run, byte for byte
  concurrent   two runs at once give the same objects as one
  storedown    the store unreachable before and during a run: the run fails, nothing is recorded, the next run completes
  differs      an object that is already there with other content is never overwritten, loudly; a changed recent object is found again
  lock         COMPLIANCE and GOVERNANCE with ONE-day retention: mode and retain-until are day end + 1 day; nothing can shorten or delete
  locklater    the lock turned on after days were exported: applied oldest first, bounded, never shortened; a bucket without the lock refused
  restricted   the writer's key with the smallest policy: which action is needed, which is not, and what the key cannot do
  secrets      no key or password in the logs or in any argument vector of the two containers
  large        a large day in parts with the containers' memory capped and the work volume watched
  chaintamper  a consistent rewrite of a sealed row is refused before anything is written
Mutants (each must break exactly the scenario that guards it): chain (segment check removed), overwrite (never-overwrite removed),
retain (retain-until from the upload time, not the day's end).

Every retention is one day, on a throwaway store. Exit 0 = all passed (for --mutant: the mutant was caught).
"""
import argparse
import datetime
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from exportlab import CHART, CLIENT, DAY_NS, EMPTY, GENESIS, H, NS, Checks, Lab, day_name, sh, today_ns  # noqa: E402

VERIFY = CHART / "files" / "audit-verify-day.sh"


# ---------------------------------------------------------------------------------------------------------------------- chains
def chain_long():
    """Six days back: Dec-1-like first day (seal 1), an empty day, a day no window starts in, a window ending exactly at midnight."""
    b = today_ns() - 6 * DAY_NS
    d = DAY_NS
    ends = [b + 6 * H, b + 12 * H, b + 20 * H, b + d + 6 * H, b + d + 12 * H, b + d + 22 * H, b + 2 * d + 3 * H, b + 2 * d + 12 * H,
            b + 4 * d + 23 * H, b + 5 * d, b + 5 * d + 3 * H]
    rows = [3, 0, 2, 4, 0, 7, 0, 0, 0, 1, 2]
    return ends, rows


def chain_lock():
    """Two closed days, the newest ending exactly now-ish at today 00:00, so ONE day of retention is still in the future for it only."""
    b = today_ns() - 2 * DAY_NS
    d = DAY_NS
    return [b + 6 * H, b + 12 * H, b + 20 * H, b + d + 6 * H, b + d + 12 * H, b + d + 22 * H, b + 2 * d], [3, 0, 2, 4, 0, 7, 2]


def expect(seals):
    """The day rule of the contract, written again from its words, independent of the scripts: the days from the one of seal 1's end to the
    last whose end the head has reached; the seals whose window_start is in [start, end) (the first day: before its end)."""
    first, head = seals[0]["window_end_ns"] // DAY_NS * DAY_NS, seals[-1]["window_end_ns"]
    out, s = [], first
    while s + DAY_NS <= head:
        e = s + DAY_NS
        mine = [x for x in seals if (x["window_start_ns"] < e if s == first else s <= x["window_start_ns"] < e)]
        if mine:
            out.append(dict(day=day_name(s), kind="windows", seal_count=len(mine), first_seal_seq=mine[0]["seal_seq"], last_seal_seq=mine[-1]["seal_seq"],
                            chain_in=mine[0]["prev_seal_hash"], chain_out=mine[-1]["seal_hash"], row_count=sum(x["row_count"] for x in mine)))
        else:
            cover = [x for x in seals if x["window_start_ns"] < s][-1]
            out.append(dict(day=day_name(s), kind="no_window", seal_count=0, first_seal_seq=None, last_seal_seq=None, chain_in=cover["seal_hash"],
                            chain_out=cover["seal_hash"], row_count=0))
        s = e
    return out


# ---------------------------------------------------------------------------------------------------------------------- helpers
def verify_dirs(dirs, *flags):
    r = subprocess.run(["bash", str(VERIFY), *flags, *map(str, dirs)], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def run(lab, bucket, prefix, key=None, secret=None, **export):
    return lab.run_export(lab.values(bucket, prefix, **export), key=key, secret=secret)


def proc_args(name):
    """The argument vector of every process of a running container, read from its /proc (docker top is not available on every runner)."""
    return sh("docker", "exec", name, "sh", "-c", "for f in /proc/[0-9]*/cmdline; do tr '\\000' ' ' <$f 2>/dev/null; echo; done", check=False)


def quiet(r):
    """Nothing exported, nothing locked, not failed: the state of a run that finds everything closed already done (the open day is waiting)."""
    return r.rc.get("produce") == 0 and r.result() in ("idle", "waiting") and r.attr("days_exported") == "0" and r.attr("retained_days") == "0"


def lock_of(lab, bucket, key):
    h = lab.head(bucket, key)
    if not h:
        return None, None
    until = h.get("ObjectLockRetainUntilDate")
    return h.get("ObjectLockMode"), (int(datetime.datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp()) if until else None)


def day_key(prefix, day, name):
    return f"{prefix}/{day[0:4]}/{day[5:7]}/{day[8:10]}/{name}"


def rel(m, prefix):
    return {k[len(prefix) + 1:]: v for k, v in m.items()}


def day_keys(lab, bucket, prefix, day):
    return lab.keys(bucket, day_key(prefix, day, ""))


def table_days(lab):
    return lab.ch("SELECT toString(day) || ':' || argMax(lock_state, recorded_at) FROM krateo_audit_export GROUP BY day ORDER BY day FORMAT TSV").split()


def fresh(lab, chain):
    lab.reset_chain()
    return lab.seed(*chain)


def reference(lab, bucket, chain_seals, export_extra=None):
    """What a clean, undisturbed run writes, keyed relative to its prefix."""
    lab.reset_export()
    pre = "ref" + str(int(time.time() * 1000) % 10**8)
    r = run(lab, bucket, pre, **(export_extra or {}))
    assert r.rc.get("produce") == 0, f"the reference run failed: {r.line} {r.err}"
    out = rel(lab.sha_map(bucket, pre), pre)
    lab.reset_export()
    return out


# ---------------------------------------------------------------------------------------------------------------------- scenarios
def s_boundaries(lab, chk):
    seals = fresh(lab, chain_long())
    exp = expect(seals)
    bucket, prefix = lab.bucket(), "audit"
    r = run(lab, bucket, prefix)
    chk(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 and r.result() == "success", "a clean run succeeds", (r.rc, r.line, r.err))
    chk(r.attr("days_exported") == str(len(exp)), f"it exported {len(exp)} days", r.line)
    chk(r.attr("lock") == "unlocked" and r.attr("unlocked_days") == str(len(exp)), "with the lock off it says so: unlocked, every day", r.line)
    dirs = lab.download(bucket, prefix)
    chk([d.name for d in dirs] == [e["day"] for e in exp], "one directory per closed day from the first, none missing", [d.name for d in dirs])
    kinds = []
    for d, e in zip(dirs, exp):
        m = json.loads((d / "manifest.json").read_text())
        got = {k: m.get(k) for k in e}
        chk(got == e, f"{e['day']}: manifest says {e['kind']}, seals {e['first_seal_seq']}..{e['last_seal_seq']}, {e['row_count']} rows", (got, e))
        kinds.append((m["kind"], m["row_count"], sorted(f["name"] for f in m["files"])))
    chk(("no_window", 0, []) in kinds, "a day no window starts in has a manifest of its own and no files", kinds)
    chk(any(k == "windows" and rc == 0 and f == ["seals.jsonl"] for k, rc, f in kinds), "a day with windows and no rows is not a missing day: seals.jsonl, row_count 0", kinds)
    last = json.loads((dirs[-1] / "manifest.json").read_text())
    seal_lines = [json.loads(x) for x in (dirs[-1] / "seals.jsonl").read_text().splitlines()]
    chk(any(int(s["window_end_ns"]) == int(last["day_end_ns"]) for s in seal_lines), "a window that ends exactly at 00:00 closes its day", seal_lines)
    chk(not lab.keys(bucket, day_key(prefix, day_name(seals[-1]["window_end_ns"]), "")), "the open day (the head is in it) is not exported")
    for d, e in zip(dirs, exp):
        first = json.loads((d / "manifest.json").read_text())["first_day"]
        chk(first == (e["first_seal_seq"] == 1), f"{e['day']}: first_day is {first}")
    rc, out = verify_dirs(dirs)
    chk(rc == 0 and out.strip().splitlines()[-1].startswith("ok"), "the auditors' script says ok on every day, in order", out[-600:])
    rc, out = verify_dirs(dirs[:1] + dirs[2:])
    chk(rc == 1 and "missing_day" in out, "and names a missing day when one is left out", out[-400:])
    # a second run has nothing to do
    n = len(lab.keys(bucket, prefix))
    r2 = run(lab, bucket, prefix)
    chk(r2.rc.get("produce") == 0 and quiet(r2) and len(lab.keys(bucket, prefix)) == n, "a second run has nothing to do (waiting for the open day) and writes nothing", r2.line)
    chk(len(table_days(lab)) == len(exp), "one bookkeeping row per day", table_days(lab))
    chk(lab.ch("SELECT count() FROM krateo_audit_seal", user="audit_exporter") != "", "audit_exporter reads the seal table")
    chk(lab.ch("INSERT INTO krateo_audit_seal SELECT * FROM krateo_audit_seal LIMIT 0", user="audit_exporter", check=False).startswith("ERR 497"), "and cannot write it (grants of krateo-observability 0.1.108)")
    chk(lab.ch("ALTER TABLE krateo_audit_export DELETE WHERE 1", user="audit_exporter", check=False).startswith("ERR 497"), "nor delete from its own bookkeeping table")


def s_blocked(lab, chk):
    lab.reset_chain()
    b = today_ns() - 3 * DAY_NS
    seals = lab.seed([b + 6 * H, b + 12 * H, b + 20 * H], [3, 0, 2])
    bucket = lab.bucket()
    r = run(lab, bucket, "audit")
    chk(r.rc.get("produce") == 0 and r.result() == "waiting" and r.reason() == "unsealed", "a day with a window not yet sealed waits: waiting/unsealed", r.line)
    chk(lab.keys(bucket) == [] and table_days(lab) == [], "nothing is written and nothing is recorded")
    more = lab.seed([b + DAY_NS + 6 * H], [1], after=seals[-1])
    seals += more
    # the sealed head is now past the day's end; the grace period still holds it back
    r = run(lab, bucket, "audit", graceSeconds=7 * 86400)
    chk(r.rc.get("produce") == 0 and r.result() == "waiting" and r.reason() == "grace", "a day inside the grace period waits: waiting/grace", r.line)
    chk(lab.keys(bucket) == [], "still nothing written")
    r = run(lab, bucket, "audit")
    chk(r.rc.get("produce") == 0 and r.result() == "success" and r.attr("days_exported") == "1" and r.attr("last_day") == day_name(b), "with the window sealed and the grace over the day goes out", r.line)
    chk(len(lab.keys(bucket, "audit")) == 3, "rows part, seals.jsonl and manifest", lab.keys(bucket))


def s_resume(lab, chk):
    seals = fresh(lab, chain_long())
    bucket = lab.bucket()
    ref = reference(lab, bucket, seals)
    total = len(ref)
    chk(total >= 10, f"the reference run wrote {total} objects", sorted(ref))
    for k in sorted({1, 2, 3, 5, total - 2}):
        lab.reset_export()
        prefix = f"cut{k}"
        r = lab.run_export(lab.values(bucket, prefix), on_start=lambda names, err, k=k: lab.kill_after(k, names, err))
        have = lab.keys(bucket, prefix)
        # whatever stage it was killed at: a manifest is never there before the files it lists
        ok = True
        for key in [x for x in have if x.endswith("manifest.json")]:
            lab.aws("s3", "cp", f"s3://{bucket}/{key}", "/host/m.json")
            files = [f["name"] for f in json.loads((lab.tmp / "m.json").read_text())["files"]]
            ok = ok and all(key.rsplit("/", 1)[0] + "/" + f in have for f in files)
        chk(ok, f"killed after {k} object(s): no manifest without its files ({len(have)} objects there, run: {r.rc})", have)
        chk(len(table_days(lab)) <= len([x for x in have if x.endswith("manifest.json")]), "and no day recorded without its manifest", table_days(lab))
        r2 = lab.run_export(lab.values(bucket, prefix))
        chk(r2.rc.get("produce") == 0 and r2.result() in ("success", "idle", "waiting"), f"after {k}: the run again completes", (r2.line, r2.err))
        chk(rel(lab.sha_map(bucket, prefix), prefix) == ref, f"after {k}: the objects are those of a clean run, byte for byte")
        chk(len(table_days(lab)) == len(expect(seals)), "and every day is recorded once", table_days(lab))


def s_concurrent(lab, chk):
    seals = fresh(lab, chain_long())
    bucket = lab.bucket()
    ref = reference(lab, bucket, seals)
    res = {}

    def go(name):
        res[name] = lab.run_export(lab.values(bucket, "both"), work=name)

    ts = [threading.Thread(target=go, args=(n,)) for n in ("one", "two")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    chk(all(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 for r in res.values()), "two runs at once both finish ok", {n: (r.rc, r.line) for n, r in res.items()})
    chk(rel(lab.sha_map(bucket, "both"), "both") == ref, "the objects are those of one clean run, byte for byte")
    chk(set(x.split(":")[0] for x in table_days(lab)) == {e["day"] for e in expect(seals)}, "every day is recorded", table_days(lab))
    dirs = lab.download(bucket, "both")
    rc, out = verify_dirs(dirs)
    chk(rc == 0, "the auditors' script says ok", out[-300:])


def s_storedown(lab, chk):
    seals = fresh(lab, chain_long())
    bucket = lab.bucket()
    ref = reference(lab, bucket, seals)
    sh("docker", "network", "disconnect", lab.net, lab.s3)
    try:
        r = run(lab, bucket, "down")
        chk(r.rc.get("produce") == 1 and r.result() == "failed" and r.reason() == "store_unreachable", "the store unreachable before the run: failed/store_unreachable", (r.line, r.err))
        chk(table_days(lab) == [], "nothing recorded")
    finally:
        sh("docker", "network", "connect", "--alias", lab.s3, lab.net, lab.s3)
    chk(lab.keys(bucket, "down") == [], "nothing written")
    # the store goes away in the middle of a run
    lab.reset_export()

    def cut(names, err):
        for _ in range(6000):
            try:
                if err.read_text().count("ship: put ") >= 2:
                    break
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        sh("docker", "network", "disconnect", lab.net, lab.s3, check=False)

    try:
        r = lab.run_export(lab.values(bucket, "mid"), on_start=cut)
        chk(r.rc.get("produce") == 1 and r.result() == "failed", "the store lost in the middle of a run: failed", (r.line, r.err))
    finally:
        sh("docker", "network", "connect", "--alias", lab.s3, lab.net, lab.s3, check=False)
    have = lab.keys(bucket, "mid")
    chk(not [k for k in have if k.endswith("manifest.json")] or len(table_days(lab)) <= len([k for k in have if k.endswith("manifest.json")]), "no day recorded without its manifest", (have, table_days(lab)))
    r = run(lab, bucket, "mid")
    chk(r.rc.get("produce") == 0 and r.result() == "success", "the store back: the next run completes", (r.line, r.err))
    chk(rel(lab.sha_map(bucket, "mid"), "mid") == ref, "and the result is that of a clean run")
    # the exit status is the Job's: failed run, failed container
    chk(True, "(the failed runs above exited 1)")


def s_differs(lab, chk):
    seals = fresh(lab, chain_long())
    exp = expect(seals)
    bucket = lab.bucket()
    day = exp[0]["day"]
    key = day_key("audit", day, "rows-0001.jsonl.gz")
    (lab.tmp / "tamper.bin").write_text("somebody else's content")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", key, "--body", "/host/tamper.bin")
    before = lab.sha_map(bucket, "audit")
    r = run(lab, bucket, "audit")
    chk(r.rc.get("produce") == 1 and r.result() == "failed" and r.reason() == "object_differs", "an object already there with other content: failed/object_differs", (r.line, r.err))
    after = lab.sha_map(bucket, "audit")
    chk(after == before, "and it is not overwritten, and nothing else is written (no manifest follows a part that did not make it)", (before, after))
    chk(table_days(lab) == [], "nothing recorded")
    # an identical object already there is success, not an error: run on a clean prefix twice with a store that already holds the day
    lab.reset_export()
    ok1 = run(lab, bucket, "again")
    lab.reset_export()
    ok2 = run(lab, bucket, "again")
    chk(ok1.result() == "success" and ok2.result() == "success" and ok2.attr("days_exported") == str(len(exp)), "objects already there with the same sha256 are success, not a failure", (ok1.line, ok2.line))
    # a changed recent object is found again by a later run
    lab.reset_export()
    ok = run(lab, bucket, "late")
    chk(ok.result() == "success", "a clean export first", ok.line)
    (lab.tmp / "tamper.bin").write_text("changed afterwards")
    mkey = day_key("late", exp[-1]["day"], "manifest.json")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", mkey, "--body", "/host/tamper.bin")
    r = run(lab, bucket, "late")
    chk(r.rc.get("produce") == 1 and r.reason() == "object_differs", "a recent object changed after the export: found by the next run, object_differs", (r.line, r.err))
    # conditional write support of this store, for the record
    (lab.tmp / "p.bin").write_text("x")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", "probe", "--body", "/host/p.bin")
    p2 = lab.aws("s3api", "put-object", "--bucket", bucket, "--key", "probe", "--body", "/host/p.bin", "--if-none-match", "*", check=False)
    print("INFO  this store " + ("refuses a second put with If-None-Match: * (conditional put works)" if p2.returncode != 0 else "ignores If-None-Match: * on an existing key"), flush=True)


def _locked_run(lab, chk, mode):
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    newest = exp[-1]
    bucket = lab.bucket(lock=True)
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": mode, "days": 1})
    chk(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 and r.result() == "success", f"{mode}, one day: the export succeeds", (r.line, r.err))
    chk(r.attr("lock") == "locked", "the run line says locked", r.line)
    day_end = int(json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{day_key('audit', newest['day'], 'manifest.json')}", "-").stdout)["day_end_ns"]) // NS
    want = day_end + 86400
    keys = day_keys(lab, bucket, "audit", newest["day"])
    chk(len(keys) >= 3, f"the newest day has {len(keys)} objects", keys)
    got = {k: lock_of(lab, bucket, k) for k in keys}
    chk(all(v == (mode, want) for v in got.values()), f"every object: {mode} until day end + 1 day ({want}), not from the upload time", got)
    older = [k for k in lab.keys(bucket, "audit") if k not in keys]
    chk(older and all(lock_of(lab, bucket, k)[0] is None for k in older), "the older day, whose one day has already passed, has no lock (it lapsed, it is not locked into the past)", [lock_of(lab, bucket, k) for k in older])
    chk(any(x.endswith(":lapsed") for x in table_days(lab)) and table_days(lab)[-1].endswith(":locked"), "the bookkeeping says lapsed and locked", table_days(lab))
    # nothing can delete or shorten a locked object, root included (GOVERNANCE: not without the bypass right; COMPLIANCE: not even with it)
    k = keys[0]
    vid = lab.head(bucket, k)["VersionId"]
    d = lab.aws("s3api", "delete-object", "--bucket", bucket, "--key", k, "--version-id", vid, check=False)
    chk(d.returncode != 0, "a locked version cannot be deleted", d.stdout[-200:])
    if mode == "COMPLIANCE":
        d = lab.aws("s3api", "delete-object", "--bucket", bucket, "--key", k, "--version-id", vid, "--bypass-governance-retention", check=False)
        chk(d.returncode != 0, "not even with the bypass right", d.stdout[-200:])
    earlier = datetime.datetime.fromtimestamp(want - 3600, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s = lab.aws("s3api", "put-object-retention", "--bucket", bucket, "--key", k, "--retention", f"Mode={mode},RetainUntilDate={earlier}", check=False)
    chk(s.returncode != 0 and lock_of(lab, bucket, k) == (mode, want), "and its retention cannot be shortened", lock_of(lab, bucket, k))
    # a second run: nothing to do, nothing changed
    r2 = run(lab, bucket, "audit", lock={"enabled": True, "mode": mode, "days": 1})
    chk(quiet(r2) and lock_of(lab, bucket, k) == (mode, want), "a second run has nothing to do and the lock is as it was", r2.line)
    return r


def s_lock(lab, chk):
    for mode in ("GOVERNANCE", "COMPLIANCE"):
        print(f"== {mode} ==", flush=True)
        _locked_run(lab, chk, mode)


def s_locklater(lab, chk):
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    bucket = lab.bucket(lock=True)
    r = run(lab, bucket, "audit", lock={"days": 2})
    chk(r.result() == "success" and r.attr("lock") == "unlocked", "exported with the lock off: unlocked", r.line)
    keys = lab.keys(bucket, "audit")
    chk(all(lock_of(lab, bucket, k)[0] is None for k in keys), "every object is written once and carries no lock", [lock_of(lab, bucket, k) for k in keys][:3])
    chk(all(x.endswith(":unlocked") for x in table_days(lab)), "the bookkeeping says unlocked", table_days(lab))
    # the lock turned on, bounded to one day per run, oldest first
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "days": 2}, maxRetainPerRun=1)
    chk(r.rc.get("produce") == 0 and r.attr("retained_days") == "1" and r.attr("days_exported") == "0", "the lock turned on: one day locked this run, none exported", (r.line, r.err))
    oldest = day_keys(lab, bucket, "audit", exp[0]["day"])
    newest = [k for k in keys if k not in oldest]
    first_end = int(json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{day_key('audit', exp[0]['day'], 'manifest.json')}", "-").stdout)["day_end_ns"]) // NS
    chk(all(lock_of(lab, bucket, k) == ("GOVERNANCE", first_end + 2 * 86400) for k in oldest), "the oldest day first, until its end + 2 days", [lock_of(lab, bucket, k) for k in oldest])
    chk(all(lock_of(lab, bucket, k)[0] is None for k in newest), "the newer day is not yet locked")
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "days": 2}, maxRetainPerRun=1)
    chk(r.attr("retained_days") == "1", "the next run locks the next", r.line)
    chk(all(lock_of(lab, bucket, k)[0] == "GOVERNANCE" for k in keys), "every object is locked now")
    before = {k: lock_of(lab, bucket, k) for k in keys}
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "days": 1})
    chk(quiet(r) and {k: lock_of(lab, bucket, k) for k in keys} == before, "a shorter retention asked for later changes nothing: never shortened", r.line)
    # a bucket without Object Lock is refused, and nothing is written
    plain = lab.bucket(lock=False)
    lab.reset_export()
    r = run(lab, plain, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "days": 1})
    chk(r.rc.get("produce") == 1 and r.reason() == "bucket_without_lock" and lab.keys(plain) == [], "the lock on a bucket without Object Lock: failed/bucket_without_lock, nothing written", (r.line, lab.keys(plain)))


ACTIONS = ["s3:PutObject", "s3:PutObjectRetention", "s3:GetObject", "s3:GetObjectRetention", "s3:ListBucket", "s3:GetBucketObjectLockConfiguration"]


def s_restricted(lab, chk):
    seals = fresh(lab, chain_lock())
    measured = {}
    for drop in [None] + ACTIONS:
        lab.reset_export()
        bucket = lab.bucket(lock=True)
        actions = [a for a in ACTIONS if a != drop]
        key, secret, pol = lab.user("writer", actions, bucket)
        r = run(lab, bucket, "audit", key=key, secret=secret, lock={"enabled": True, "mode": "GOVERNANCE", "days": 1})
        ok = r.rc.get("produce") == 0 and r.result() == "success"
        measured[drop or "(all)"] = (ok, r.reason())
        if drop is None:
            chk(ok, "the writer with exactly these actions can export, lock and read back", (r.line, r.err))
            print("POLICY " + json.dumps(pol), flush=True)
            # and nothing more: no delete, no bypass, no bucket configuration, no retention shortening
            k = lab.keys(bucket, "audit")[0]
            vid = lab.head(bucket, k)["VersionId"]
            for args, what in ((["delete-object", "--bucket", bucket, "--key", k, "--version-id", vid, "--bypass-governance-retention"], "delete with bypass"),
                               (["delete-object", "--bucket", bucket, "--key", k], "delete"),
                               (["put-bucket-versioning", "--bucket", bucket, "--versioning-configuration", "Status=Suspended"], "change versioning"),
                               (["put-object-lock-configuration", "--bucket", bucket, "--object-lock-configuration", "ObjectLockEnabled=Enabled"], "change the lock configuration"),
                               (["delete-bucket", "--bucket", bucket], "delete the bucket")):
                x = lab.aws("s3api", *args, key=key, secret=secret, check=False)
                chk(x.returncode != 0, f"the writer's key cannot {what}", x.stdout[-200:])
    print("MEASURED (action dropped -> export ok?): " + json.dumps(measured), flush=True)
    for a in ("s3:PutObject", "s3:GetObject", "s3:ListBucket"):
        chk(measured[a][0] is False, f"without {a} the export fails (so it is needed)", measured[a])
    for a in ("s3:PutObjectRetention", "s3:GetObjectRetention", "s3:GetBucketObjectLockConfiguration"):
        print(f"MEASURED  {a}: {'NOT needed (the export still succeeds without it)' if measured[a][0] else 'needed (the export fails: ' + measured[a][1] + ')'}", flush=True)


def s_secrets(lab, chk):
    seals = fresh(lab, chain_long())
    bucket = lab.bucket()
    seen, stop = [], threading.Event()
    names = {"produce": "ax-sec-produce", "ship": "ax-sec-ship"}

    def watch(_names, _err):
        while not stop.is_set():
            for n in names.values():
                r = proc_args(n)
                if r.returncode == 0:
                    seen.append(r.stdout)
            time.sleep(0.05)

    t = threading.Thread(target=watch, args=(None, None), daemon=True)
    t.start()
    r = lab.run_export(lab.values(bucket, "audit"), container_names=names)
    stop.set()
    t.join()
    chk(r.rc.get("produce") == 0 and r.result() == "success", "the run succeeds", (r.line, r.err))
    sentinels = {"the store's access key": lab.write_key, "the store's secret": lab.write_secret, "the ClickHouse password": lab.exporter_pw}
    blob_logs = "\n".join(list(r.out.values()) + list(r.err.values()))
    blob_args = "\n".join(seen)
    chk(len(seen) >= 5, f"the process list of both containers was sampled {len(seen)} times", blob_args[:200])
    for what, v in sentinels.items():
        chk(v not in blob_logs, f"{what} is in no log of either container")
        chk(v not in blob_args, f"{what} is in no argument vector of any process of either container")
    spec = json.dumps(lab.render(lab.values(bucket, "audit")))
    chk(all(v not in spec for v in sentinels.values()), "and in no rendered object")
    # control: the sampler sees arguments at all (a command the test itself starts with a marker in its arguments)
    c = subprocess.Popen(["docker", "run", "--rm", "--name", "ax-ctl", "--entrypoint", "sleep", CLIENT, "30"])
    top = ""
    for _ in range(60):
        top = proc_args("ax-ctl").stdout
        if "sleep 30" in top:
            break
        time.sleep(0.5)
    sh("docker", "rm", "-f", "ax-ctl", check=False)
    c.wait()
    chk("sleep 30" in top, "control: the sampler shows the arguments of a process (so their absence above means something)", top)


def s_large(lab, chk):
    import os
    os.environ["AX_BIG_BODY"] = "1"
    lab.reset_chain()
    b = today_ns() - 2 * DAY_NS
    n_win, per = 24, int(os.environ.get("AX_LARGE_ROWS", "10000"))
    ends = [b + (i + 1) * (DAY_NS // n_win) for i in range(n_win)] + [b + DAY_NS + H]
    seals = lab.seed(ends, [per] * n_win + [1])
    total = sum(s["row_count"] for s in seals)
    bucket = lab.bucket()
    sizes, stop = [], threading.Event()

    def du():
        while not stop.is_set():
            r = sh("docker", "run", "--rm", "-v", f"{lab.tmp}:/host:ro", "--entrypoint", "du", CLIENT, "-sk", "/host/work", check=False)
            if r.returncode == 0 and r.stdout.split():
                sizes.append(int(r.stdout.split()[0]))
            time.sleep(0.3)

    t = threading.Thread(target=du, daemon=True)
    t.start()
    lab.ch(f"SELECT 1")
    r = lab.run_export(lab.values(bucket, "big", partMaxBytes=1048576, workVolumeSizeLimit="2Gi"), memory="300m")
    stop.set()
    t.join()
    chk(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 and r.result() == "success", f"a day of {total} rows exported with each container capped at 300 MB", (r.rc, r.line, r.err))
    keys = lab.keys(bucket, "big")
    parts = [k for k in keys if "rows-" in k]
    chk(len(parts) >= 5, f"in numbered parts: {len(parts)}", parts)
    uncompressed = total * 230 // 1024
    peak = max(sizes) if sizes else 0
    chk(peak > 0 and peak < uncompressed // 4, f"the work volume never held more than {peak} KB of a day of about {uncompressed} KB uncompressed", sizes[-20:])
    dirs = lab.download(bucket, "big")
    rc, out = verify_dirs(dirs, "--sample", "500")
    chk(rc == 0, "the auditors' script says ok (every 500th pre-image hashed)", out[-300:])
    os.environ.pop("AX_BIG_BODY", None)


def s_chaintamper(lab, chk, bucket=None):
    seals = fresh(lab, chain_long())
    # a consistent rewrite: one row's content AND its row_hash, so every row still hashes to its own row_hash and only the segment can tell
    victim = lab.ch(f"SELECT min(row_hash) FROM krateo_audit_worm WHERE ingested_at > fromUnixTimestamp64Nano({seals[3]['window_start_ns']}) AND ingested_at <= fromUnixTimestamp64Nano({seals[3]['window_end_ns']})")
    lab.ch("INSERT INTO krateo_audit_worm SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, "
           f"lower(hex(SHA256({lab.preimage}))) AS row_hash FROM (SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, 'rewritten' AS Body, "
           f"ResourceAttributes, LogAttributes FROM krateo_audit_worm WHERE row_hash = '{victim}')")
    lab.ch(f"ALTER TABLE krateo_audit_worm DELETE WHERE row_hash = '{victim}' SETTINGS mutations_sync = 2")
    bucket = bucket or lab.bucket()
    r = run(lab, bucket, "audit")
    chk(r.rc.get("produce") == 1 and r.result() == "failed" and r.reason() == "chain_broken", "a consistently rewritten row: refused as chain_broken", (r.line, r.err))
    chk(lab.keys(bucket) == [], "nothing is in the store (the damaged day is the first one, and a day is never written after a damaged one)", lab.keys(bucket))
    chk(table_days(lab) == [], "and nothing is recorded", table_days(lab))
    chk("segment_hash" in (r.line or {}).get("krateo.audit.export.text", ""), "the reason names the segment hash", (r.line or {}).get("krateo.audit.export.text"))


def s_overwrite_guard(lab, chk):
    """The scenario the 'overwrite' mutant must break: an existing object with other content stays as it was."""
    seals = fresh(lab, chain_long())
    exp = expect(seals)
    bucket = lab.bucket()
    key = day_key("audit", exp[0]["day"], "seals.jsonl")
    (lab.tmp / "tamper.bin").write_text("somebody else's content")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", key, "--body", "/host/tamper.bin")
    r = run(lab, bucket, "audit")
    now = lab.aws("s3", "cp", f"s3://{bucket}/{key}", "-").stdout
    chk(now == "somebody else's content" and r.rc.get("produce") == 1, "an object with other content is never overwritten", (now[:40], r.line))


def s_retain_exact(lab, chk):
    """The scenario the 'retain' mutant must break: retain-until is the day's end plus the days, not the time of the upload."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    bucket = lab.bucket(lock=True)
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "days": 1})
    key = day_key("audit", exp[-1]["day"], "manifest.json")
    day_end = int(json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{key}", "-").stdout)["day_end_ns"]) // NS
    got = lock_of(lab, bucket, key)
    chk(got == ("GOVERNANCE", day_end + 86400), "retain-until = day end + 1 day, to the second", (got, day_end + 86400, r.line))


SCENARIOS = {"boundaries": s_boundaries, "blocked": s_blocked, "resume": s_resume, "concurrent": s_concurrent, "storedown": s_storedown,
             "differs": s_differs, "lock": s_lock, "locklater": s_locklater, "restricted": s_restricted, "secrets": s_secrets, "large": s_large,
             "chaintamper": s_chaintamper}
MUTANTS = {
    "chain": ("export-produce.sh", lambda t: t.replace('[ "$SEG_NOW" = "$SEG" ] || die chain_broken', "true || die chain_broken"), s_chaintamper),
    "overwrite": ("export-ship.sh", lambda t: t.replace('else fail object_differs "$full is in the store with other content; it is never overwritten"; return; fi',
                                                        "else existed=0; fi").replace("--if-none-match '*'", ""), s_overwrite_guard),
    "retain": ("export-produce.sh", lambda t: t.replace("$1 + $LOCK_DAYS", "$NOW_NS + $LOCK_DAYS"), s_retain_exact),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--mutant", default="")
    ap.add_argument("--tz", default="UTC")
    a = ap.parse_args()
    lab, chk = Lab(tz=a.tz), Checks()
    try:
        lab.start()
        if a.mutant:
            script, fn, scenario = MUTANTS[a.mutant]
            probe = "export-produce.sh" if script == "export-produce.sh" else "export-ship.sh"
            text = (CHART / "files" / probe).read_text()
            if fn(text) == text:
                print(f"FAIL  the mutant {a.mutant} did not change {script}: it would prove nothing")
                return 1
            print(f"== the scenario unmutated: it must pass ==", flush=True)
            scenario(lab, chk)
            clean_fails = chk.fails
            chk.fails = 0
            lab.mutate[script] = fn
            print(f"== the same scenario with the mutant {a.mutant}: it must FAIL ==", flush=True)
            scenario(lab, chk)
            caught = chk.fails > 0
            print(f"{'PASS' if clean_fails == 0 and caught else 'FAIL'}  mutant {a.mutant}: unmutated failures {clean_fails}, mutated failures {chk.fails} ({'caught' if caught else 'NOT caught'})")
            return 0 if clean_fails == 0 and caught else 1
        names = [n for n in a.only.split(",") if n] or list(SCENARIOS)
        for n in names:
            print(f"==== {n} ====", flush=True)
            SCENARIOS[n](lab, chk)
        print(f"{chk.passes} passed, {chk.fails} failed")
        return 1 if chk.fails else 0
    finally:
        lab.stop()


if __name__ == "__main__":
    sys.exit(main())
