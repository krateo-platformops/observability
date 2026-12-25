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
  verifier     the separate verifier (the reader's key, its own login and table): verified, differs and the one repair, foreign versions, the two
               users cannot write each other's table, a reader that cannot list versions says which check it could not make
  squat        a full, consistent fake day planted before the real export: alarm, the real day as a further version, the auditors' script picks the
               version the database recorded (and says origin not proven without it)
  restore      a database older than the bucket: the rerun makes identical bytes and ends verified, in both modes
  ceiling      a squatter who plants after every repair: at most maxRepairsPerDay repairs, then repair_ceiling
  future       a seal window ending in 2099 is refused (window_in_future) before anything is uploaded or locked, in both modes
  helperbound  the store helper alone refuses a lock date beyond now + the days + 2 (put, repair put, retention call)
  ignored      a store that ignores If-None-Match (a proxy that strips it): detected by the probe, identical versions accepted, a different one an alarm
  secrets      no key or password in the logs or in any argument vector of the two containers
  large        a large day in parts with the containers' memory capped and the work volume watched
  chaintamper  a consistent rewrite of a sealed row is refused before anything is written
  signed       export.signing against a real key service (OpenBao): every day gets manifest.<sha256>.<16 hex>.sig with the day's lock; the auditors' script, given the
               pinned public key and the bucket and NO database and no recorded hash, proves the origin; a squatter's consistent false day, one signed by another key, a
               changed signature, another chain's or another installation's day, a day with no signature are all refused; the signed heads in checkpoints.jsonl
  signdown     the key service cut off: the days are exported unsigned (signing=down, unsigned_days), nothing blocks; a late head for a day's last seal appears; when the
               key service is back a later run signs the days that are LOCKED already, as objects of their own, and the manifests are never touched
  signrefused  a wrong pin, a role that cannot sign, a token of another audience: nothing is uploaded unsigned-as-signed, the export goes on, the state says why
Mutants (each must break exactly the scenario that guards it): chain (segment check removed), overwrite (never-overwrite removed),
retain (retain-until from the upload time, not the day's end), final412 (a 412 is final: the repair is never sent unconditionally),
sigcheck (the auditors' script does not check the signature), sigorigin (it does not compare the chain origin), check (the export's check step verifies nothing).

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
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from exportlab import CHART, CLIENT, DAY_NS, EMPTY, GENESIS, H, NS, Checks, Lab, day_name, sh, today_ns  # noqa: E402

VERIFY = CHART / "files" / "audit-verify-day.sh"
HKEY, MKEY = "audit-checkpoint", "audit-manifest"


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
    """Three closed days, windows ending at midnights: the two older days' retention of ONE day has passed (lapsed), the newest day's has not."""
    b = today_ns() - 3 * DAY_NS
    d = DAY_NS
    return [b + 6 * H, b + 12 * H, b + d, b + d + 12 * H, b + 2 * d, b + 2 * d + 6 * H, b + 3 * d], [3, 0, 2, 4, 0, 7, 2]


def expect(seals):
    """The day rule of the contract, written again from its words, independent of the scripts: the days from the one of seal 1's end to the
    last whose end the head has reached; the seals whose window_start is in [start, end) (the first day: before its end)."""
    first, head = seals[0]["window_end_ns"] // DAY_NS * DAY_NS, seals[-1]["window_end_ns"]
    out, s = [], first
    while s + DAY_NS <= head:
        e = s + DAY_NS
        mine = [x for x in seals if (x["window_start_ns"] < e if s == first else s <= x["window_start_ns"] < e)]
        if mine:
            last_end = max(x["window_end_ns"] for x in mine)
            out.append(dict(day=day_name(s), covers_until_ns=str(max(e, -(-last_end // DAY_NS) * DAY_NS)), kind="windows", seal_count=len(mine), first_seal_seq=mine[0]["seal_seq"], last_seal_seq=mine[-1]["seal_seq"],
                            chain_in=mine[0]["prev_seal_hash"], chain_out=mine[-1]["seal_hash"], row_count=sum(x["row_count"] for x in mine)))
        else:
            cover = [x for x in seals if x["window_start_ns"] < s][-1]
            out.append(dict(day=day_name(s), covers_until_ns=str(e), kind="no_window", seal_count=0, first_seal_seq=None, last_seal_seq=None, chain_in=cover["seal_hash"],
                            chain_out=cover["seal_hash"], row_count=0))
        s = e
    return out


# ---------------------------------------------------------------------------------------------------------------------- helpers
def verify_dirs(dirs, *flags):
    r = subprocess.run(["bash", str(VERIFY), *flags, *map(str, dirs)], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def run(lab, bucket, prefix, key=None, secret=None, env_patch=None, **export):
    return lab.run_export(lab.values(bucket, prefix, **export), key=key, secret=secret, env_patch=env_patch)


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
        if e["row_count"] > 0:
            mine = [x for x in seals if e["first_seal_seq"] <= x["seal_seq"] <= e["last_seal_seq"]]
            lo = lab.ch(f"SELECT toString(toUnixTimestamp64Nano(min(ingested_at)) - 5000000000) || ' ' || toString(toUnixTimestamp64Nano(max(ingested_at)) - 5000000000) FROM krateo_audit_worm "
                        f"WHERE ingested_at > fromUnixTimestamp64Nano({mine[0]['window_start_ns']}) AND ingested_at <= fromUnixTimestamp64Nano({mine[-1]['window_end_ns']})")
            chk(f"{m['event_time_min_ns']} {m['event_time_max_ns']}" == lo, f"{e['day']}: event_time_min/max are the day's earliest and latest event", (m["event_time_min_ns"], m["event_time_max_ns"], lo))
        else:
            chk(m["event_time_min_ns"] is None and m["event_time_max_ns"] is None, f"{e['day']}: no rows, no event times")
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
    # the render refuses a one-day COMPLIANCE lock (as it should); the program itself is tested with a one-day lock of either mode by
    # setting the mode in the containers' environment after the render
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "retentionDays": 1, "allowShortRetention": True}, env_patch={"LOCK_MODE": mode})
    chk(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 and r.result() == "success", f"{mode}, one day: the export succeeds", (r.line, r.err))
    chk(r.attr("lock") == "locked", "the run line says locked", r.line)
    man = json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{day_key('audit', newest['day'], 'manifest.json')}", "-").stdout)
    covers = int(man["covers_until_ns"]) // NS
    want = covers + 86400
    keys = day_keys(lab, bucket, "audit", newest["day"])
    chk(len(keys) >= 3, f"the newest day has {len(keys)} objects", keys)
    got = {k: lock_of(lab, bucket, k) for k in keys}
    chk(all(v == (mode, want) for v in got.values()), f"every object, the lock record included: {mode} until covers_until + 1 day ({want}), not from the upload time", got)
    older = [k for k in lab.keys(bucket, "audit") if k not in keys]
    chk(older and all(lock_of(lab, bucket, k)[0] is None for k in older), "the older day, whose one day has already passed, has no lock (it lapsed, it is not locked into the past)", [lock_of(lab, bucket, k) for k in older])
    recs = [k for k in keys if "/lock-" in k]
    chk(len(recs) == 1, "the newest day has exactly one lock record", keys)
    if recs:
        rec = json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{recs[0]}", "-").stdout)
        mk = day_key('audit', newest['day'], 'manifest.json')
        msha = lab.sha_map(bucket, mk)[mk]
        chk(rec["mode"] == mode and int(rec["retain_until_ns"]) // NS == want and rec["retention_days"] == 1 and rec["manifest_sha256"] == msha,
            "the lock record says mode, retain-until, days and the manifest it belongs to", rec)
    dl = lab.download(bucket, "audit")
    rc, out = verify_dirs(dl[-1:], "--retention-days", "1")
    chk(rc == 0 and "locked since" in out, "the auditors' script reads the lock record and says ok", out[-500:])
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
    r2 = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "retentionDays": 1, "allowShortRetention": True}, env_patch={"LOCK_MODE": mode})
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
    LOCK_FIVE = {"enabled": True, "mode": "GOVERNANCE", "retentionDays": 5, "allowShortRetention": True}
    r = run(lab, bucket, "audit", lock={"retentionDays": 5, "allowShortRetention": True})
    chk(r.result() == "success" and r.attr("lock") == "unlocked", "exported with the lock off: unlocked", r.line)
    keys = lab.keys(bucket, "audit")
    chk(all(lock_of(lab, bucket, k)[0] is None for k in keys), "every object is written once and carries no lock", [lock_of(lab, bucket, k) for k in keys][:3])
    chk(not [k for k in keys if "/lock-" in k], "and there is no lock record: never locked")
    chk(all(x.endswith(":unlocked") for x in table_days(lab)), "the bookkeeping says unlocked", table_days(lab))
    # the lock turned on, bounded to one day per run, oldest first
    r = run(lab, bucket, "audit", lock=LOCK_FIVE, maxRetainPerRun=1)
    chk(r.rc.get("produce") == 0 and r.attr("retained_days") == "1" and r.attr("days_exported") == "0", "the lock turned on: one day locked this run, none exported", (r.line, r.err))
    oldest = day_keys(lab, bucket, "audit", exp[0]["day"])
    newest = [k for k in keys if k not in oldest]
    covers0 = int(json.loads(lab.aws("s3", "cp", f"s3://{bucket}/{day_key('audit', exp[0]['day'], 'manifest.json')}", "-").stdout)["covers_until_ns"]) // NS
    chk(all(lock_of(lab, bucket, k) == ("GOVERNANCE", covers0 + 5 * 86400) for k in oldest), "the oldest day first, until covers_until + 5 days", [lock_of(lab, bucket, k) for k in oldest])
    chk(len([k for k in oldest if "/lock-" in k]) == 1, "with one lock record beside it, written after the lock was applied", oldest)
    chk(all(lock_of(lab, bucket, k)[0] is None for k in newest), "the newer days are not yet locked")
    r = run(lab, bucket, "audit", lock=LOCK_FIVE, maxRetainPerRun=1)
    chk(r.attr("retained_days") == "1", "the next run locks the next", r.line)
    r = run(lab, bucket, "audit", lock=LOCK_FIVE, maxRetainPerRun=1)
    keys = lab.keys(bucket, "audit")
    chk(all(lock_of(lab, bucket, k)[0] == "GOVERNANCE" for k in keys), "every object is locked after three bounded runs, lock records included")
    before = {k: lock_of(lab, bucket, k) for k in keys}
    r = run(lab, bucket, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "retentionDays": 1, "allowShortRetention": True})
    chk(quiet(r) and {k: lock_of(lab, bucket, k) for k in keys} == before, "a shorter retention asked for later changes nothing: never shortened", r.line)
    # a bucket without Object Lock is refused, and nothing is written
    plain = lab.bucket(lock=False)
    lab.reset_export()
    r = run(lab, plain, "audit", lock={"enabled": True, "mode": "GOVERNANCE", "retentionDays": 1, "allowShortRetention": True})
    chk(r.rc.get("produce") == 1 and r.reason() == "bucket_without_lock" and lab.keys(plain) == [], "the lock on a bucket without Object Lock: failed/bucket_without_lock, nothing written", (r.line, lab.keys(plain)))


WRITER = ["s3:PutObject", "s3:PutObjectRetention"]
READER = ["s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:GetBucketLocation", "s3:GetObjectRetention", "s3:ListBucketVersions"]
VERON = {"enabled": True, "credentials": {"existingSecret": {"name": "rkeys"}}}
WO = {"mode": "writeOnly", "verify": VERON}
LOCK_ONE = {"enabled": True, "mode": "GOVERNANCE", "retentionDays": 1, "allowShortRetention": True}


def s_restricted(lab, chk):
    """The writer's key holds PutObject and PutObjectRetention and nothing else: no list, no get, no head. The whole suite of one run, with it."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    measured = {}
    for drop in [None, *WRITER]:
        lab.reset_export()
        bucket = lab.bucket(lock=True)
        actions = [a for a in WRITER if a != drop]
        key, secret, pol = lab.user("writer", actions, bucket)
        r = run(lab, bucket, "audit", key=key, secret=secret, lock=LOCK_ONE, **WO)
        ok = r.rc.get("produce") == 0 and r.result() == "success"
        measured[drop or "(both)"] = (ok, r.reason())
        if drop is None:
            chk(ok, "the writer with only PutObject and PutObjectRetention exports, locks every object and finishes", (r.line, r.err))
            chk(r.attr("readback") == "not_verified", "and says so: readback not_verified (the key cannot head)", r.line)
            print("POLICY " + json.dumps(pol), flush=True)
            chk(all(a["Action"] and set(a["Action"]) <= set(WRITER) for a in pol["Statement"]), "the policy holds the two actions and no more", pol)
            dirs = lab.download(bucket, "audit")
            rc, out = verify_dirs(dirs[-1:], "--retention-days", "1")
            chk(rc == 0, "the reader's check (the auditors' script, a key that may read) says ok on what was written", out[-400:])
            newest = day_keys(lab, bucket, "audit", exp[-1]["day"])
            chk(newest and all(lock_of(lab, bucket, k)[0] == "GOVERNANCE" for k in newest), "every object of the newest day carries its lock (set by the put itself)", [lock_of(lab, bucket, k) for k in newest])
            # the second run, the writer still unable to read: nothing to do, nothing asked of the store that it may not do
            r2 = run(lab, bucket, "audit", key=key, secret=secret, lock=LOCK_ONE, **WO)
            chk(quiet(r2), "a second run with the same key is quiet", (r2.line, r2.err))
            chk(r.attr("mode") == "writeOnly" and r.attr("conditional") == "works", "the run says: write-only, and the store honours the condition (the probe's second put was refused)", r.line)
            seen = "".join(r.err.values()) + "".join(r2.err.values())
            chk("head-object" not in seen and "list-objects" not in seen and "get-object" not in seen, "no head, get or list is named in either run's log", seen[-300:])
            k = lab.keys(bucket, "audit")[0]
            vid = lab.head(bucket, k)["VersionId"]
            for args, what in ((["delete-object", "--bucket", bucket, "--key", k, "--version-id", vid, "--bypass-governance-retention"], "delete with bypass"),
                               (["delete-object", "--bucket", bucket, "--key", k], "delete"),
                               (["get-object", "--bucket", bucket, "--key", k, "/dev/null"], "read"),
                               (["head-object", "--bucket", bucket, "--key", k], "head"),
                               (["list-objects-v2", "--bucket", bucket], "list"),
                               (["put-bucket-versioning", "--bucket", bucket, "--versioning-configuration", "Status=Suspended"], "change versioning"),
                               (["put-object-lock-configuration", "--bucket", bucket, "--object-lock-configuration", "ObjectLockEnabled=Enabled"], "change the lock configuration"),
                               (["delete-bucket", "--bucket", bucket], "delete the bucket")):
                x = lab.aws("s3api", *args, key=key, secret=secret, check=False)
                chk(x.returncode != 0, f"the writer's key cannot {what}", x.stdout[-200:])
    print("MEASURED (action dropped -> export ok?): " + json.dumps(measured), flush=True)
    for a in WRITER:
        chk(measured[a][0] is False, f"without {a} the export fails (so it is needed)", measured[a])
    # the same key with reading allowed: the read-back is done, and a different object is found
    lab.reset_export()
    bucket = lab.bucket(lock=True)
    key, secret, pol = lab.user("reader-writer", [*WRITER, "s3:GetObject", "s3:ListBucket", "s3:GetObjectRetention"], bucket)
    r = run(lab, bucket, "audit", key=key, secret=secret, lock=LOCK_ONE)  # the default mode: it reads back
    chk(r.result() == "success" and r.attr("readback") == "verified", "with GetObject and ListBucket as well the same run reads everything back: readback verified", r.line)


def s_denied_is_error(lab, chk):
    """The default mode never turns an AccessDenied into 'not verified': a writer that cannot read is an ERROR in that mode."""
    fresh(lab, chain_lock())
    bucket = lab.bucket(lock=True)
    key, secret, _ = lab.user("writer", WRITER, bucket)
    r = run(lab, bucket, "audit", key=key, secret=secret, lock=LOCK_ONE)
    chk(r.result() == "failed" and r.reason() == "store_denied", "the default mode with a key that cannot read: failed, store_denied (no silent switch)", (r.line, r.err))


def s_nolock(lab, chk):
    """With lock.enabled false no lock header and no retention call is sent; tested on the requests the store saw, not on the setting."""
    seals = fresh(lab, chain_lock())
    bucket = lab.bucket(lock=True)
    lab.trace_start()
    r = run(lab, bucket, "off", lock={"enabled": False, "retentionDays": 1, "allowShortRetention": True})
    off = lab.trace_stop()
    chk(r.result() == "success" and r.attr("lock") == "unlocked", "the export with the lock off succeeds", (r.line, r.err))
    chk(off["puts"] > 5, f"the trace saw the puts ({off['puts']})", off)
    chk(off["lock_headers"] == 0 and off["retention_calls"] == 0, "no lock header and no retention call in any request", off)
    lab.reset_export()
    lab.trace_start()
    r = run(lab, bucket, "on", lock=LOCK_ONE)
    on = lab.trace_stop()
    chk(on["lock_headers"] > 0, f"control: with the lock on the same trace shows the lock headers ({on['lock_headers']})", on)
    chk(on["retention_calls"] == 0, "and the lock rides in the put: no separate retention call for a fresh day", on)
    # the same without a lock decided, as it will run: the writer's key may only put (no PutObjectRetention at all), the reader's key may not read a
    # retention. Nothing may ask for one: the export succeeds, no retention call is seen, and the verifier ends `verified` (not `incomplete`).
    lab.reset_export()
    bucket2 = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", ["s3:PutObject"], bucket2)
    rk, rs, _ = lab.user("reader", [a for a in READER if a != "s3:GetObjectRetention"], bucket2)
    off_lock = {"enabled": False, "retentionDays": 1, "allowShortRetention": True}
    lab.trace_start()
    r = run(lab, bucket2, "audit", key=wk, secret=ws, lock=off_lock, **WO)
    chk(r.result() == "success" and r.attr("lock") == "unlocked", "lock off, a writer that may only PutObject: the export succeeds", (r.line, r.err))
    v = verify_run(lab, bucket2, "audit", rk, rs, lock=off_lock, **WO)
    both = lab.trace_stop()
    chk(both["retention_calls"] == 0 and both["lock_headers"] == 0, "no retention call and no lock header, in the export or in the verifier", both)
    exp = expect(seals)
    chk(v.attr("verify.verified") == str(len(exp)) and v.attr("verify.findings") == "0",
        "and the verifier, whose key may not read a retention, ends every day verified with no finding", (v.line, v.err))
    chk(not any(vrow(lab, e["day"]).startswith("incomplete|") for e in exp if e["row_count"] > 0), "no day is `incomplete`", vstate(lab))


def s_rangeguard(lab, chk):
    """A date outside retentionDays-1 .. +2 after the covered instant is refused before anything is sent. The producer is made to ask for a
    date nine days too far (a wrong unit or a wrong clock); the store's container must stop it."""
    seals = fresh(lab, chain_lock())
    bucket = lab.bucket(lock=True)
    lab.mutate["export-produce.sh"] = lambda t: t.replace("$LOCK_DAYS * 86400 * 1000000000", "($LOCK_DAYS + 9) * 86400 * 1000000000")
    if lab.mutate["export-produce.sh"]("$LOCK_DAYS * 86400 * 1000000000") == "$LOCK_DAYS * 86400 * 1000000000":
        chk(False, "the test's own change did not apply")
    lab.trace_start()
    r = run(lab, bucket, "audit", lock=LOCK_ONE)
    t = lab.trace_stop()
    lab.mutate.pop("export-produce.sh", None)
    chk(r.rc.get("produce") == 1 and r.reason() == "lock_date_out_of_range", "a date outside the allowed range: failed/lock_date_out_of_range", (r.line, r.err))
    chk(t["puts"] == 0 and lab.keys(bucket) == [], "nothing was sent to the store and nothing is there", t)


def s_versions(lab, chk):
    """No conditional write on this store (conditionalWrite false) and a writer that cannot read: a crash between the upload and the database
    row makes the rerun upload the same objects again, as a second VERSION. The bytes are identical, and the verifier accepts that and refuses a
    version that differs."""
    seals = fresh(lab, chain_lock())
    bucket = lab.bucket(lock=True)
    key, secret, pol = lab.user("writer", WRITER, bucket)
    ref = reference(lab, bucket, seals, {"lock": LOCK_ONE})
    lab.reset_export()
    # a store that ignores the condition (the proxy strips it) and a writer that cannot read: a crash between the upload and the database row makes the
    # rerun put the same objects again, and the store keeps both as versions
    proxy = lab.strip_proxy("If-None-Match", key, secret)
    vals = lambda: lab.values(bucket, "v", s3={"endpoint": proxy}, lock=LOCK_ONE, **WO)
    # The kill must land BEFORE the day is recorded, or the rerun has nothing to put again (seen in CI: the third object was the day's manifest, and the
    # row was written before the kill arrived). So the store container holds after a manifest is in the store and before it says so to the producer.
    said = 'echo "ship: put $key existed=$existed readback=not_verified" >&2'

    before = lab.mutate.get("export-ship.sh", lambda t: t)          # a mutant under test stays in place, now and after

    def hold(text):
        text = before(text)
        assert text.count(said) == 1, "the store script's line after an unverified put has changed: update this hold"
        return text.replace(said, said + '\n    case "$key" in *manifest.json) sleep 600 ;; esac')

    lab.mutate["export-ship.sh"] = hold
    try:
        r = lab.run_export(vals(), key=key, secret=secret, on_start=lambda names, err: lab.kill_after(3, names, err))
    finally:
        lab.mutate["export-ship.sh"] = before
    chk(not table_days(lab), "CONTROL the kill landed before any day was recorded", table_days(lab))
    r2 = lab.run_export(vals(), key=key, secret=secret)
    chk(r2.rc.get("produce") == 0 and r2.result() == "success", "killed after 3 objects and run again with the read-less writer: completes", (r2.line, r2.err))
    versions = lab.list_versions(bucket, "v/")
    multi = {k: v for k, v in versions.items() if len(v) > 1}
    chk(multi, "some objects now have two versions (what the lead's consequence predicts)", {k: len(v) for k, v in versions.items()})
    chk(all(len(set(x[1] for x in v)) == 1 for v in versions.values()), "and the versions of each object have identical bytes (sha256)", versions)
    cur = {k: v for k, v in rel(lab.sha_map(bucket, "v"), "v").items() if "/lock-" not in k and not k.startswith("probe/")}
    chk(cur == {k: v for k, v in ref.items() if "/lock-" not in k}, "the current objects (lock records apart: they carry a time) are those of a clean run")
    dirs = lab.download(bucket, "v", versions=True)
    rc, out = verify_dirs(dirs[-1:], "--retention-days", "1")
    chk(rc == 0, "the auditors' script accepts several identical versions", out[-400:])
    if multi:
        cands = sorted(x for x in multi if not x.endswith("manifest.json") and "/lock-" not in x and "/probe/" not in x)
        if not cands:
            chk(False, "an object other than the manifest has two versions to alter", sorted(multi))
            return
        k = cands[0]
        (lab.tmp / "other.bin").write_text("a different version")
        lab.aws("s3api", "put-object", "--bucket", bucket, "--key", k, "--body", "/host/other.bin")
        dirs = lab.download(bucket, "v", versions=True)
        dayname = "-".join(k.split("/")[1:4])
        rc, out = verify_dirs([d for d in dirs if d.name == dayname], "--retention-days", "1")
        chk(rc == 1 and "version_differs" in out, "a version that differs is refused as version_differs", out[-400:])


def s_lifecycle(lab, chk):
    """The bucket's lifecycle is what deletes after the retention, since the writer cannot. On MinIO: a rule that is already due removes an
    unlocked version and leaves a locked one. Whether MinIO's scanner runs in the time of a test is measured, not assumed."""
    bucket = lab.bucket(lock=True)
    (lab.tmp / "o.bin").write_text("x")
    until = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", "p/locked", "--body", "/host/o.bin", "--object-lock-mode", "GOVERNANCE", "--object-lock-retain-until-date", until)
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", "p/free", "--body", "/host/o.bin")
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    rule = {"Rules": [{"ID": "due", "Status": "Enabled", "Filter": {"Prefix": "p/"}, "Expiration": {"Date": today}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
                      {"ID": "markers", "Status": "Enabled", "Filter": {"Prefix": "p/"}, "Expiration": {"ExpiredObjectDeleteMarker": True}}]}
    (lab.tmp / "lc.json").write_text(json.dumps(rule))
    x = lab.aws("s3api", "put-bucket-lifecycle-configuration", "--bucket", bucket, "--lifecycle-configuration", "file:///host/lc.json", check=False)
    chk(x.returncode == 0, "the store accepts the lifecycle rule", x.stdout[-300:] + x.stderr[-300:] if hasattr(x, "stderr") else "")
    lab.mc("admin", "config", "set", "l", "scanner", "speed=fastest", check=False)
    marked = False
    for _ in range(36):
        time.sleep(10)
        if any(m["Key"] == "p/free" for m in lab.versions_json(bucket, "p/").get("DeleteMarkers", [])):
            marked = True
            break
    vs = lab.versions_json(bucket, "p/")
    locked_there = any(v["Key"] == "p/locked" for v in vs.get("Versions", []))
    chk(locked_there, "the locked version is still there after the lifecycle ran", vs)
    if marked:
        chk(True, "the due rule acted: the unlocked object got its delete marker")
    print("INFO  lifecycle on MinIO: " + ("the scanner ran the rule within the test (delete marker made)" if marked else "NOT MEASURED, the scanner did not run the rule within 6 minutes") +
          "; removal of noncurrent versions counts whole days and is to be measured on the real store with a one-day lock", flush=True)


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
    r = run(lab, bucket, "audit", lock=LOCK_ONE)
    key = day_key("audit", exp[-1]["day"], "manifest.json")
    x = lab.aws("s3", "cp", f"s3://{bucket}/{key}", "-", check=False)
    if x.returncode != 0:
        chk(False, "the newest day's manifest is in the store (the run was refused before it)", (r.reason(), r.line))
        return
    covers = int(json.loads(x.stdout)["covers_until_ns"]) // NS
    got = lock_of(lab, bucket, key)
    chk(got == ("GOVERNANCE", covers + 86400), "retain-until = covers_until + 1 day, to the second", (got, covers + 86400, r.line))


def verify_run(lab, bucket, prefix, rk, rs, **export):
    return lab.run_export(lab.values(bucket, prefix, **export), key=rk, secret=rs, job="export-verify", work="vwork")


def vrow(lab, day):
    """The newest verify row of a day: result, versions, foreign, missing, not_checked."""
    return lab.ch(f"SELECT concat(result, '|', toString(versions_seen), '|', toString(foreign_versions), '|', arrayStringConcat(missing, ','), '|', arrayStringConcat(not_checked, ',')) "
                  f"FROM krateo_audit_export_verify WHERE day = toDate('{day}') ORDER BY recorded_at DESC LIMIT 1", user="audit_export_verifier")


def vstate(lab):
    return lab.ch("SELECT toString(day) || ':' || argMax(result, recorded_at) FROM krateo_audit_export_verify GROUP BY day ORDER BY day FORMAT TSV", user="audit_export_verifier").split()


def s_verifier(lab, chk):
    """Write-only upload, then the separate verifier with the reader's key: uploaded -> verified; a removed object is `differs` and is put again once;
    the two database users cannot write each other's table; a reader that cannot list versions says so and does not count it as passed."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    # no lock here: a locked object cannot be removed to make the finding, and the verifier's lock checks have their own scenario (squat, lock)
    bucket = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", WRITER, bucket)
    rk, rs, _ = lab.user("reader", READER, bucket)
    r = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    chk(r.result() == "success" and r.attr("readback") == "not_verified", "the write-only run uploads every closed day, not verified", (r.line, r.err))
    chk(lab.ch("SELECT count() FROM system.tables WHERE name = 'krateo_audit_export_verify'") == "0", "before the verifier ran there is no verify table: nothing is verified", "")
    v = verify_run(lab, bucket, "audit", rk, rs, **WO)
    chk(v.rc.get("verify") == 0 and v.result() == "success" and v.attr("verify.verified") == str(len(exp)), "the verifier marks every uploaded day verified", (v.line, v.err))
    chk(all(x.endswith(":verified") for x in vstate(lab)) and len(vstate(lab)) == len(exp), "and its table says so, day by day", vstate(lab))
    # the two users cannot write each other's table
    w = lab.ch("INSERT INTO krateo_audit_export_verify (day, recorded_at, manifest_sha256, result, detail, objects_checked, versions_seen, foreign_versions, missing, not_checked) "
               "VALUES (toDate('2020-01-01'), now64(3), '', 'verified', '', 0, 0, 0, [], [])", user="audit_exporter", check=False)
    chk(w.startswith("ERR"), "the writer's login cannot write the verifier's table (so it cannot mark a day verified)", w)
    w2 = lab.ch("INSERT INTO krateo_audit_export (day, recorded_at, kind) VALUES (toDate('2020-01-01'), now64(3), 'windows')", user="audit_export_verifier", check=False)
    chk(w2.startswith("ERR"), "the verifier's login cannot write the writer's table", w2)
    # a day with objects and no export row (an upload in flight, or planted early) is not looked at: only days with a row count
    stray = "2031/01/01/manifest.json"
    (lab.tmp / "stray.bin").write_text("half uploaded\n")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", "audit/" + stray, "--body", "/host/stray.bin")
    vs0 = lab.run_export(lab.values(bucket, "audit", **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    chk("2031-01-01" not in " ".join(vstate(lab)) and vs0.attr("verify.differs") == "0", "an object of a day with no export row is not a finding", (vstate(lab), vs0.line))
    # a second verifier run looks at nothing new
    v2 = verify_run(lab, bucket, "audit", rk, rs, **WO)
    chk(v2.rc.get("verify") == 0 and v2.attr("verify.days") == "0", "a second verifier run has nothing to look at", (v2.line, v2.err))
    # an object removed (the bucket has no lock here: this is a store whose versions were deleted): the verifier says differs
    day = next(e["day"] for e in exp if e["row_count"] > 0)
    victim = day_key("audit", day, "seals.jsonl")
    vid = lab.head(bucket, victim)["VersionId"]
    lab.aws("s3api", "delete-object", "--bucket", bucket, "--key", victim, "--version-id", vid)
    # a day is looked at again only when the recheck interval has passed: ask for every day
    v3 = lab.run_export(lab.values(bucket, "audit", **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    chk(vrow(lab, day).startswith("differs|") and "seals.jsonl" in vrow(lab, day), "a removed object is `differs` and names the object", vrow(lab, day))
    chk(v3.attr("verify.differs") == "1" and v3.attr("verify.findings") == "1", "the verifier's line counts the finding", v3.line)
    # a read failure is never a finding that triggers a repair: here a bad key for the reader
    bad = lab.run_export(lab.values(bucket, "audit", **WO), key="nokey", secret="nosecret", job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    chk(bad.result() == "failed" or bad.attr("verify.unreadable") not in ("", "0"), "a reader the store refuses ends failed or unreadable, never `differs`", (bad.line, bad.err))
    # the writer's next run puts the missing object again, once
    r2 = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    chk(r2.attr("repaired_days") == "1", "the next export run repairs the day once", (r2.line, r2.err))
    vs = lab.list_versions(bucket, victim)
    chk(len(vs.get(victim, [])) == 1, "the object is back, as one version", vs)
    chk(day in lab.ch("SELECT toString(day) FROM krateo_audit_export WHERE finding_at > toDateTime64(0, 3, 'UTC') FORMAT TSV"), "the export row that answers the finding names it", "")
    # no loop: removed again with no new finding, the writer does not put it a second time
    vid2 = lab.head(bucket, victim)["VersionId"]
    lab.aws("s3api", "delete-object", "--bucket", bucket, "--key", victim, "--version-id", vid2)
    r3 = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    chk(r3.attr("repaired_days") == "0" and lab.head(bucket, victim) is None, "without a new finding nothing is uploaded again (at most one upload per finding)", (r3.line, r3.err))
    # the verifier finds it again (a new finding) and the writer answers it once more
    lab.run_export(lab.values(bucket, "audit", **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})


def plant(lab, bucket, ref, day):
    """A full, internally consistent day that is NOT the one the database will record: the real files reformatted (the manifest and seals.jsonl
    re-serialised, so they have other sha256), uploaded under the real key names with GOVERNANCE one-day locks by the root key (a squatter's)."""
    dl = lab.tmp / "plant"
    sh("docker", "run", "--rm", "-v", f"{lab.tmp}:/host", "--entrypoint", "rm", CLIENT, "-rf", "/host/plant", check=False)
    dl.mkdir()
    dl.chmod(0o777)
    lab.aws("s3", "cp", f"s3://{bucket}/{ref}/{day[0:4]}/{day[5:7]}/{day[8:10]}/", "/host/plant/", "--recursive")
    seals = (dl / "seals.jsonl").read_text().splitlines()
    (dl / "seals.jsonl").write_text("".join(json.dumps(json.loads(x), indent=None, separators=(", ", ": ")) + "\n" for x in seals))
    m = json.loads((dl / "manifest.json").read_text())
    for f in m["files"]:
        if f["name"] == "seals.jsonl":
            data = (dl / "seals.jsonl").read_bytes()
            f["bytes"], f["sha256"] = len(data), hashlib.sha256(data).hexdigest()
    (dl / "manifest.json").write_text(json.dumps(m, separators=(",", ":")) + "\n")
    # the squatter locks as the real export will (covers_until + the one test day): a squatter's SHORTER lock on identical bytes is a `retention` finding of its own
    until = datetime.datetime.fromtimestamp(int(m["covers_until_ns"]) // NS + 86400, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for f in sorted(p.name for p in dl.iterdir() if not p.name.startswith("lock-")):
        lab.aws("s3api", "put-object", "--bucket", bucket, "--key", day_key("audit", day, f), "--body", f"/host/plant/{f}",
                "--object-lock-mode", "GOVERNANCE", "--object-lock-retain-until-date", until)
    return dl


def s_squat(lab, chk):
    """The database is the authority. A squatter holds the real key names with a full, consistent fake day (one-day GOVERNANCE locks, so the test cleans
    itself up): every conditional put of the real export is refused. The verifier raises the alarm, the next export run puts the real objects as a
    further version with the lock, and the auditors' script picks the version the database recorded."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    day = [e["day"] for e in exp if e["row_count"] > 0][-1]  # the newest day: its one-day lock has not lapsed
    bucket = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", WRITER, bucket)
    rk, rs, _ = lab.user("reader", READER, bucket)
    # the reference (what the real export writes) goes to its own prefix, then the fake day over the real names
    ref = reference(lab, bucket, seals, export_extra={"lock": {"enabled": False}})
    del ref
    refp = [k for k in lab.keys(bucket, "") if k.startswith("ref")]
    refprefix = refp[0].split("/")[0]
    plant(lab, bucket, refprefix, day)
    fake = lab.download(bucket, "audit")
    rc, out = verify_dirs([d for d in fake if d.name == day], "--retention-days", "1")
    chk(rc == 0, "the fake day is internally consistent: the auditors' script, given no hash, finds nothing wrong", out[-300:])
    chk("origin not proven" in out, "and says it cannot prove where it comes from", out[-300:])
    r = run(lab, bucket, "audit", key=wk, secret=ws, lock=LOCK_ONE, **WO)
    chk(r.result() == "success", "the real export finishes (a 412 is `exists, not compared`, not a failure)", (r.line, r.err))
    chk(day_keys(lab, bucket, "audit", day) != [] and len(lab.list_versions(bucket, day_key("audit", day, "manifest.json")).get(day_key("audit", day, "manifest.json"), [])) == 1,
        "the squatter's manifest is the only version there", "")
    recorded = lab.ch(f"SELECT argMax(manifest_sha256, recorded_at) FROM krateo_audit_export WHERE day = toDate('{day}')", user="audit_exporter")
    held = lab.list_versions(bucket, day_key("audit", day, "manifest.json"))[day_key("audit", day, "manifest.json")]
    chk(recorded not in [h for _, h in held], "the bucket holds a manifest that is not the recorded one (the premise)", (recorded, held))
    v = verify_run(lab, bucket, "audit", rk, rs, lock=LOCK_ONE, **WO)
    chk(vrow(lab, day).startswith("differs|"), "the verifier records `differs` for the day: the alarm", (vrow(lab, day), v.line))
    chk(v.attr("verify.findings") not in ("", "0"), "and the run line carries the findings count the alert reads", v.line)
    r2 = run(lab, bucket, "audit", key=wk, secret=ws, lock=LOCK_ONE, **WO)
    chk(r2.attr("repaired_days") == "1", "the next export run repairs the day: the real objects, unconditionally, once", (r2.line, r2.err))
    man = day_key("audit", day, "manifest.json")
    held = lab.list_versions(bucket, man)[man]
    chk(len(held) == 2 and recorded in [h for _, h in held], "the real manifest is now a further version beside the squatter's", held)
    lk = [lock_of(lab, bucket, man)]
    chk(lk[0][0] == "GOVERNANCE", "and carries the lock", lk)
    v2 = verify_run(lab, bucket, "audit", rk, rs, lock=LOCK_ONE, **WO)
    chk(vrow(lab, day).startswith("foreign|"), "the verifier now finds everything recorded in place, and the extra version: `foreign` (verified, with an incident)", (vrow(lab, day), v2.line))
    chk(v2.attr("verify.late") == "0", "and it is not counted as an unverified day", v2.line)
    chk(v2.attr("verify.new_findings") == "1" and v2.attr("verify.findings") == "1", "the extra version is a NEW finding the first time it is seen", v2.line)
    again = lambda: lab.run_export(lab.values(bucket, "audit", lock=LOCK_ONE, **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    v2b = again()
    chk(v2b.attr("verify.new_findings") == "0" and v2b.attr("verify.findings") == "1" and v2b.attr("verify.foreign_versions") not in ("", "0"),
        "the next look: the same locked version rings no more, but the line still counts it", v2b.line)
    chk(vrow(lab, day).startswith("foreign|"), "and the day stays `foreign` in the table for the operator (the open ones are the latest row per day)", vrow(lab, day))
    (lab.tmp / "second.bin").write_text("a second squatter\n")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", day_key("audit", day, "seals.jsonl"), "--body", "/host/second.bin")
    v2c = again()
    chk(v2c.attr("verify.new_findings") == "1", "a second foreign version is new again", v2c.line)
    r3 = run(lab, bucket, "audit", key=wk, secret=ws, lock=LOCK_ONE, **WO)
    chk(r3.attr("repaired_days") == "0", "no further upload follows the answered finding", (r3.line, r3.err))
    # a reader that may not read retention: the verifier names the check it could not make, and the day is not verified
    rk3, rs3, _ = lab.user("reader-noret", [a for a in READER if a != "s3:GetObjectRetention"], bucket)
    v4 = lab.run_export(lab.values(bucket, "audit", lock=LOCK_ONE, **WO), key=rk3, secret=rs3, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    chk(vrow(lab, day).startswith("incomplete|") and "retention" in vrow(lab, day), "a reader without GetObjectRetention: `incomplete`, naming retention", (vrow(lab, day), v4.line))
    lab.run_export(lab.values(bucket, "audit", lock=LOCK_ONE, **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    # the auditors' script
    dirs = [d for d in lab.download(bucket, "audit", versions=True) if d.name == day]
    rc, out = verify_dirs(dirs, "--manifest-sha256", recorded, "--retention-days", "1")
    chk("the record of this check is" in out and recorded in out, "with the recorded hash the script names the version it uses", out[-500:])
    chk("version_differs" in out and rc == 1, "and reports the squatter's version as an incident", out[-500:])
    rc2, out2 = verify_dirs(dirs, "--retention-days", "1")
    chk("origin not proven" not in out2 or "version_differs" in out2, "without the hash the script never claims the origin is proven", out2[-300:])
    rc3, out3 = verify_dirs(dirs, "--manifest-sha256", "0" * 64)
    chk(rc3 == 1 and "no version of manifest.json has a sha256 the database recorded" in out3, "a hash that is none of the versions is refused", out3[-300:])


def s_ignored(lab, chk):
    """A store that ignores If-None-Match (a proxy in front of MinIO that strips the header): the probe sees the second put succeed and says so; the
    duplicate versions are identical, so the verifier accepts them; a different second version is an alarm."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    bucket = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", WRITER, bucket)
    rk, rs, _ = lab.user("reader", READER, bucket)
    proxy = lab.strip_proxy("If-None-Match", wk, ws)
    r = lab.run_export(lab.values(bucket, "audit", **WO, s3={"endpoint": proxy}), key=wk, secret=ws)
    chk(r.result() == "success" and r.attr("conditional") == "ignored", "the probe says the condition is ignored", (r.line, r.err))
    r2 = lab.run_export(lab.values(bucket, "audit", **WO, s3={"endpoint": proxy}), key=wk, secret=ws)
    v = verify_run(lab, bucket, "audit", rk, rs, **WO)
    chk(all(x.endswith(":verified") for x in vstate(lab)) or all(x.split(":")[1] in ("verified", "foreign") for x in vstate(lab)), "identical second versions are not a finding", vstate(lab))
    # a restored (older) database on a store that ignores the condition: the rerun adds identical second versions, and that ends verified
    lab.reset_export()
    r3 = lab.run_export(lab.values(bucket, "audit", **WO, s3={"endpoint": proxy}), key=wk, secret=ws)
    chk(r3.result() == "success", "the rerun after a restore succeeds", (r3.line, r3.err))
    v3 = verify_run(lab, bucket, "audit", rk, rs, **WO)
    chk(v3.attr("verify.verified") == str(len(exp)) and v3.attr("verify.findings") == "0", "and ends verified with no finding (identical versions)", (v3.line, v3.err))
    day = next(e["day"] for e in exp if e["row_count"] > 0)
    man = day_key("audit", day, "manifest.json")
    (lab.tmp / "other.bin").write_text("not the manifest\n")
    lab.aws("s3api", "put-object", "--bucket", bucket, "--key", man, "--body", "/host/other.bin")
    v2 = lab.run_export(lab.values(bucket, "audit", **WO), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
    chk(vrow(lab, day).split("|")[0] in ("foreign", "differs"), "a second version that differs is a finding", (vrow(lab, day), v2.line))
    del r2, v




def s_restore(lab, chk):
    """After a restore the database can be OLDER than the bucket: days exist there that the database does not know. The rerun makes identical bytes,
    so the end is `verified`, with no further version and no incident -- in both modes."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    for mode in ("writeOnly", "readBack"):
        lab.reset_export()
        bucket = lab.bucket(lock=True)
        wk, ws, _ = lab.user("writer", WRITER if mode == "writeOnly" else [*WRITER, "s3:GetObject", "s3:ListBucket", "s3:GetObjectRetention"], bucket)
        rk, rs, _ = lab.user("reader", READER, bucket)
        extra = WO if mode == "writeOnly" else {"verify": VERON}
        r = run(lab, bucket, "audit", key=wk, secret=ws, lock=LOCK_ONE, **extra)
        chk(r.result() == "success", f"{mode}: the first export", (r.line, r.err))
        v = verify_run(lab, bucket, "audit", rk, rs, lock=LOCK_ONE, **extra)
        chk(v.attr("verify.verified") == str(len(exp)), f"{mode}: every day verified", (v.line, v.err))
        before = {k: len(x) for k, x in lab.list_versions(bucket, "audit").items() if "/lock-" not in k}
        # the database is restored from before: it knows nothing of these days
        lab.reset_export()
        r2 = run(lab, bucket, "audit", key=wk, secret=ws, lock=LOCK_ONE, **extra)
        chk(r2.result() == "success" and r2.attr("days_exported") == str(len(exp)), f"{mode}: the rerun exports the days again without failing", (r2.line, r2.err))
        after = {k: len(x) for k, x in lab.list_versions(bucket, "audit").items() if "/lock-" not in k}
        chk(before == after, f"{mode}: and adds no version of any object (the bytes are the same)", (before, after))
        v2 = verify_run(lab, bucket, "audit", rk, rs, lock=LOCK_ONE, **extra)
        chk(v2.attr("verify.verified") == str(len(exp)) and v2.attr("verify.findings") == "0", f"{mode}: the verifier ends with every day verified and no finding", (v2.line, v2.err))


def s_ceiling(lab, chk):
    """A squatter who plants again after each repair: one upload per finding, and at most maxRepairsPerDay of them, then repair_ceiling."""
    seals = fresh(lab, chain_lock())
    exp = expect(seals)
    bucket = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", WRITER, bucket)
    rk, rs, _ = lab.user("reader", READER, bucket)
    ver = {**VERON, "maxRepairsPerDay": 2}
    run(lab, bucket, "audit", key=wk, secret=ws, mode="writeOnly", verify=ver)
    day = next(e["day"] for e in exp if e["row_count"] > 0)
    victim = day_key("audit", day, "seals.jsonl")
    outcomes = []
    for n in range(3):
        vid = lab.head(bucket, victim)["VersionId"]
        lab.aws("s3api", "delete-object", "--bucket", bucket, "--key", victim, "--version-id", vid)
        lab.run_export(lab.values(bucket, "audit", mode="writeOnly", verify=ver), key=rk, secret=rs, job="export-verify", work="vwork", env_patch={"VERIFY_RECHECK_SECONDS": "0"})
        r = run(lab, bucket, "audit", key=wk, secret=ws, mode="writeOnly", verify=ver)
        outcomes.append((r.result(), r.reason(), r.attr("repaired_days")))
    chk(outcomes[0][0] != "failed" and outcomes[0][2] == "1" and outcomes[1][0] != "failed" and outcomes[1][2] == "1", "the first two findings are answered", outcomes)
    chk(outcomes[2][0] == "failed" and outcomes[2][1] == "repair_ceiling", "the third is refused with repair_ceiling", outcomes)
    chk(lab.head(bucket, victim) is None, "and nothing is uploaded for it", "")


def future_chain():
    """A consistent chain whose LAST window ends in 2099 (a sealer with a wrong clock, or somebody with its login). Its window_start is in a closed day."""
    b = today_ns() - 3 * DAY_NS
    return [b + 6 * H, b + 12 * H, 4_070_908_800 * NS], [3, 0, 2]


def lock_dates(lab, bucket):
    """The latest retain-until of any object of the bucket, as epoch seconds (0 when none is locked)."""
    top = 0
    for k in lab.keys(bucket, ""):
        m, u = lock_of(lab, bucket, k)
        top = max(top, u or 0)
    return top


def s_future(lab, chk):
    """A window that ends in the future must never pull a lock date with it: the producer refuses before anything of the day is uploaded, in either mode."""
    for mode in ("GOVERNANCE", "COMPLIANCE"):
        fresh(lab, future_chain())
        bucket = lab.bucket(lock=True)
        r = run(lab, bucket, "audit", lock=LOCK_ONE, env_patch={"LOCK_MODE": mode})
        chk(r.result() == "failed" and r.reason() == "window_in_future", f"{mode}: a seal window ending in 2099 is refused with window_in_future", (r.line, r.err))
        chk(lab.keys(bucket, "") == [], f"{mode}: nothing was uploaded", lab.keys(bucket, ""))
        chk(lock_dates(lab, bucket) == 0, f"{mode}: nothing is locked", "")


def s_helper_bound(lab, chk):
    """The store helper alone, with its own clock: whatever covers and retain-until a task carries, a date beyond now + the days + 2 is refused, for a put,
    a put without the condition (the repair) and a retention call. A control task with a date of today is accepted."""
    bucket = lab.bucket(lock=True)
    now = int(time.time())
    iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cov_ok = (now // 86400 + 1) * 86400
    cov_far = cov_ok + 30 * 86400  # a 30-day lie, consistent with the retain-until it carries: the producer's own range check cannot see it
    vals = lab.values(bucket, "audit", lock=LOCK_ONE)
    body = b"x" * 100
    t = lambda key, covers, retain, **kw: dict(op="put", key=key, covers=str(covers * NS), retain=iso(retain), content=body, **kw)
    # one container per case: after a refusal the helper answers "skipped_after_failure" to every later task, by design
    r0 = lab.ship_alone(vals, [t("2026/12/01/ok.bin", cov_ok, cov_ok + 86400), dict(op="end")], work="a0")
    r1 = lab.ship_alone(vals, [t("2026/12/01/far.bin", cov_far, cov_far + 86400), dict(op="end")], work="a1")
    r2 = lab.ship_alone(vals, [t("2026/12/01/far2.bin", cov_far, cov_far + 86400, uncond="1"), dict(op="end")], work="a2")
    r3 = lab.ship_alone(vals, [dict(op="retain", key="2026/12/01/ok.bin", bytes=str(len(body)), sha256=hashlib.sha256(body).hexdigest(), covers=str(cov_far * NS), retain=iso(cov_far + 86400)),
                               dict(op="end")], work="a3")
    res = [r0[0], r1[0], r2[0], r3[0]]
    chk(res[0].get("status") == "ok", "control: a date of today is accepted", res[0])
    chk(res[1].get("reason") == "lock_date_out_of_range", "a put with covers 30 days ahead is refused", res[1])
    chk(res[2].get("reason") == "lock_date_out_of_range", "so is the repair's unconditional put", res[2])
    chk(res[3].get("reason") == "lock_date_out_of_range", "and a retention call", res[3])
    chk(lab.keys(bucket, "audit") == ["audit/2026/12/01/ok.bin"], "only the control object is in the store", lab.keys(bucket, "audit"))



# ---------------------------------------------------------------------------------------------------------------------- the signature
def openssl_local(*args, inp=None):
    return subprocess.run(["openssl", *args], capture_output=True, input=inp, check=True).stdout


def fp_of(pem):
    """The first 16 hex of the sha256 of the DER public key: what a signed message carries as key_fp."""
    der = openssl_local("pkey", "-pubin", "-outform", "DER", inp=pem.encode())
    return hashlib.sha256(der).hexdigest()[:16]


def ensure_cp_table(lab):
    lab.ch("DROP TABLE IF EXISTS krateo_audit_checkpoint SYNC")
    docs = lab.render({})
    schema = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts") and "checkpoint-schema.sql" in d["data"])["data"]["checkpoint-schema.sql"]
    r = subprocess.run(["docker", "exec", "-i", lab.srv, *lab.cli(), "--user", "admin", "--password", lab.admin_pw, "--multiquery"], input=schema, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("checkpoint-schema.sql: " + r.stderr[-300:])


def plant_head(lab, s, fp, key=HKEY, version=1):
    """A signed head over seal s, as the sealer would have copied it: the message of the chart's own format, signed by the key service."""
    signed = s["window_end_ns"] + 3 * NS
    msg = ("krateo-audit-head/v1\nalg=ecdsa-p256-sha256\nkind=head\nkey_id=%s.v%d\nkey_fp=%s\nseq=%d\nwindow_start_ns=%d\nwindow_end_ns=%d\nrow_count=%d\nsegment_hash=%s\n"
           "prev_seal_hash=%s\nseal_hash=%s\nsealed_at_ns=%d\nsigned_at_ns=%d\nprev_head_seq=0\nprev_head_sha256=%s\n"
           % (key, version, fp, s["seal_seq"], s["window_start_ns"], s["window_end_ns"], s["row_count"], s["segment_hash"], s["prev_seal_hash"], s["seal_hash"],
              s["window_end_ns"] + NS, signed, "0" * 64)).encode()
    sig = lab.bao_sign(key, msg)
    lab.ch(f"INSERT INTO krateo_audit_checkpoint SELECT {s['seal_seq']}, 'head', '{key}.v{version}', '{fp}', fromUnixTimestamp64Nano(toInt64({signed})), 0, '{'0' * 64}', unhex('{msg.hex()}'), '{sig}'")


def pins(lab):
    d = lab.tmp / "pins"
    d.mkdir(exist_ok=True)
    (d / "manifest.pem").write_text(lab.key_pem(MKEY))
    (d / "head.pem").write_text(lab.key_pem(HKEY))
    return str(d / "manifest.pem"), str(d / "head.pem")


def attacker_key(lab, name="attacker"):
    """A key of another party, made now: returns (private key path, public PEM). Nothing is kept."""
    d = lab.tmp / "pins"
    d.mkdir(exist_ok=True)
    priv = d / f"{name}.key"
    openssl_local("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv))
    pub = openssl_local("ec", "-in", str(priv), "-pubout").decode()
    (d / f"{name}.pem").write_text(pub)
    return priv, pub, str(d / f"{name}.pem")


def forge_sig(priv, pub, day_dir, origin, install="lab", key_id="attacker.v1"):
    """A signature object over the manifest that is in day_dir, made with a key that is not pinned: a squatter signing his own day."""
    man = (day_dir / "manifest.json").read_bytes()
    h = hashlib.sha256(man).hexdigest()
    m = json.loads(man)
    msg = (f"krateo-audit-manifest/v1\nalg=ecdsa-p256-sha256\nkey_id={key_id}\nkey_fp={fp_of(pub)}\nday={m['day']}\nmanifest_sha256={h}\nchain_origin={origin}\n"
           f"installation={install}\nsigned_at_ns={int(m['day_end_ns']) + 5 * NS}\n").encode()
    (day_dir / "m.txt").write_bytes(msg)
    der = openssl_local("dgst", "-sha256", "-sign", str(priv), str(day_dir / "m.txt"))
    (day_dir / "m.txt").unlink()
    obj = {"schema": "krateo-audit-export-sig/v1", "day": m["day"], "manifest_sha256": h, "key_id": key_id, "message_b64": base64_of(msg), "signature": "vault:v1:" + base64_of(der)}
    (day_dir / f"manifest.{h}.0123456789abcdef.sig").write_text(json.dumps(obj, indent=0) + "\n")


def base64_of(b):
    import base64
    return base64.b64encode(b).decode()


def refake(day_dir):
    """The squatter's consistent false day: the real files re-serialised (so the manifest and seals.jsonl have other sha256), every listing and count still true."""
    for stale in [*day_dir.glob("manifest.*.sig"), *day_dir.glob("lock-*.json")]:  # the signature and the lock records name the genuine manifest, not the squatter's
        stale.unlink()
    seals = (day_dir / "seals.jsonl").read_text().splitlines()
    (day_dir / "seals.jsonl").write_text("".join(json.dumps(json.loads(x), separators=(", ", ": ")) + "\n" for x in seals))
    m = json.loads((day_dir / "manifest.json").read_text())
    for f in m["files"]:
        if f["name"] == "seals.jsonl":
            data = (day_dir / "seals.jsonl").read_bytes()
            f["bytes"], f["sha256"] = len(data), hashlib.sha256(data).hexdigest()
    (day_dir / "manifest.json").write_text(json.dumps(m, separators=(",", ":")) + "\n")


def problems(out):
    """What the auditors' script found, without its informational lines."""
    return "\n".join(l for l in out.splitlines() if not l.startswith(("info", "ok:", "locked")))[-700:]


def copy_days(lab, dirs, name):
    import shutil
    root = lab.tmp / f"var-{name}"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir()
    out = []
    for d in dirs:
        shutil.copytree(d, root / d.name)
        out.append(root / d.name)
    return out


def sig_objects(lab, bucket, prefix="audit"):
    return [k for k in lab.keys(bucket, prefix) if k.endswith(".sig")]


def s_signed(lab, chk):
    """Signing end to end, against a real key service. The auditors' script, given only the pinned public keys and the downloaded bucket, tells the genuine export
    from a squatter's consistent false one, with no database and no recorded hash."""
    lab.start_keyservice()
    seals = fresh(lab, chain_lock())
    ensure_cp_table(lab)
    hfp = fp_of(lab.key_pem(HKEY))
    for s in seals:
        plant_head(lab, s, hfp)
    origin = seals[0]["seal_hash"]
    bucket = lab.bucket(lock=True)
    vals = lab.values(bucket, "audit", top=lab.signing(), lock=LOCK_ONE)
    r = lab.run_export(vals)
    n = int(r.attr("days_exported") or 0)
    chk(r.result() == "success" and n >= 3 and r.attr("signing") == "ok", "the export of closed days succeeds, and the run line says signing=ok", (r.line, r.err))
    chk(r.attr("signed_days") == str(n) and r.attr("unsigned_days") == "0" and r.attr("unsigned_late_days") == "0", "every day exported was signed, none is owed", r.line)
    sigs = sig_objects(lab, bucket)
    chk(len(sigs) == n, f"one signature object per day ({n})", sigs)
    dirs = lab.download(bucket, "audit")
    named = all(len(list(d.glob("manifest." + hashlib.sha256((d / "manifest.json").read_bytes()).hexdigest() + ".*.sig"))) == 1 for d in dirs)
    chk(named and len(dirs) == n, "each signature object is named by the sha256 of the manifest of its day", [p.name for d in dirs for p in d.glob("manifest.*.sig")])
    # the retention of ONE day has passed for the two older days (lapsed: written without a lock, as their manifests are) and not for the newest
    newest = sorted(sigs)[-1]
    nm, nu = lock_of(lab, bucket, newest)
    chk(nm == "GOVERNANCE" and nu, "the newest day's signature carries the day's lock", (nm, nu))
    chk(lock_of(lab, bucket, newest.rsplit("/", 1)[0] + "/manifest.json")[0] == nm, "the same mode as that day's manifest", nm)
    rows = lab.ch("SELECT count() FROM krateo_audit_export WHERE arrayExists(x -> x LIKE '%.sig|%', objects)", user="audit_exporter")
    chk(int(rows) >= n, "the database records the signature objects with the day's others", rows)
    chk(not any("BEGIN" in x for x in (r.out.get("sign", ""), r.err.get("sign", ""), r.out.get("check", ""), r.err.get("check", ""))), "no key material in the signing containers' output", "")
    pm, ph = pins(lab)
    rc, out = verify_dirs(dirs, "--manifest-pubkey", pm, "--head-pubkey", ph, "--chain-origin", origin, "--installation", "lab", "--retention-days", "1")
    chk(rc == 0 and "signed by a pinned key, with no database" in out, "the auditors' script proves the origin of every day from the pinned key and the bucket alone", out[-500:])
    chk("signed head(s) verified" in out and "FAILED" not in out, "and checks the signed heads of checkpoints.jsonl against the pinned head key", out[-600:])
    chk(any(d for d in dirs if (d / "checkpoints.jsonl").exists()), "checkpoints.jsonl is in the days with more than one seal", [d.name for d in dirs])
    rc2, out2 = verify_dirs(dirs, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc2 == 0, "the heads are optional: without --head-pubkey the same days pass (and the script says the heads were not checked)", out2[-300:])
    rc3, out3 = verify_dirs(dirs, "--retention-days", "1")
    chk(rc3 == 0 and "origin not proven" in out3, "control: with no key and no hash the script still says only that the days are consistent", out3[-300:])

    # ---- a squatter's consistent false day: no signature of its manifest
    v = copy_days(lab, dirs, "fake")
    refake(v[-1])
    rc, out = verify_dirs(v, "--retention-days", "1")
    chk(rc == 0, "control: the squatter's false day is consistent (re-serialised, every listing true): without a key the script cannot tell", problems(out))
    rc, out = verify_dirs(v, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc == 1 and "signature " in out, "with the pinned key the false day is refused as `signature`, with no recorded hash", out[-400:])
    # ---- the squatter signs his day with his own key
    priv, pub, apem = attacker_key(lab)
    forge_sig(priv, pub, v[-1], origin)
    rc, out = verify_dirs(v, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc == 1 and "no pinned manifest key has the fingerprint" in out, "a false day signed by another key is refused: that key is not pinned", out[-400:])
    rc, out = verify_dirs(v[-1:], "--manifest-pubkey", apem)
    chk("the signature does not verify" not in out and "no pinned manifest key" not in out, "control: the forged signature object is well formed (the same day passes the signature checks given the attacker's key)", problems(out))
    # ---- a changed signature
    v = copy_days(lab, dirs, "flip")
    sf = next(v[-1].glob("manifest.*.sig"))
    o = json.loads(sf.read_text())
    sig = o["signature"]
    o["signature"] = sig[:-6] + ("AAAA" if not sig[:-6].endswith("AAAA") else "BBBB") + sig[-2:]
    sf.write_text(json.dumps(o) + "\n")
    rc, out = verify_dirs(v, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc == 1 and "signature " in out, "a signature with a changed byte is refused", out[-400:])
    # ---- the message changed under a good signature
    v = copy_days(lab, dirs, "msg")
    sf = next(v[-1].glob("manifest.*.sig"))
    o = json.loads(sf.read_text())
    import base64
    m = base64.b64decode(o["message_b64"]).replace(b"installation=lab", b"installation=zzz")
    o["message_b64"] = base64.b64encode(m).decode()
    sf.write_text(json.dumps(o) + "\n")
    rc, out = verify_dirs(v, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc == 1 and "signature " in out, "a message changed under its signature is refused", out[-400:])
    # ---- another chain's or another installation's genuine day
    rc, out = verify_dirs(dirs, "--manifest-pubkey", pm, "--chain-origin", "0" * 64, "--retention-days", "1")
    chk(rc == 1 and "signed for another chain" in out, "a genuine signed day presented for another chain (another seal 1) is refused", out[-400:])
    rc, out = verify_dirs(dirs, "--manifest-pubkey", pm, "--installation", "another", "--retention-days", "1")
    chk(rc == 1 and "signed for installation" in out, "and for another installation", out[-400:])
    # ---- a day with no signature at all
    v = copy_days(lab, dirs, "nosig")
    for f in v[-1].glob("manifest.*.sig"):
        f.unlink()
    rc, out = verify_dirs(v, "--manifest-pubkey", pm, "--retention-days", "1")
    chk(rc == 1 and "no signature object" in out, "a day whose signature is missing is refused", out[-400:])
    # ---- the heads
    withheads = [d for d in dirs if (d / "checkpoints.jsonl").exists()]
    if withheads:
        v = copy_days(lab, dirs, "heads")
        hd = [d for d in v if (d / "checkpoints.jsonl").exists()][0]
        lines = (hd / "checkpoints.jsonl").read_text().splitlines()
        first = json.loads(lines[0])
        msg = base64.b64decode(first["message_b64"]).replace(b"row_count=", b"row_count=1")
        first["message_b64"] = base64.b64encode(msg).decode()
        lines[0] = json.dumps(first, separators=(",", ":"))
        body = ("\n".join(lines) + "\n").encode()
        (hd / "checkpoints.jsonl").write_bytes(body)
        mm = json.loads((hd / "manifest.json").read_text())
        for f in mm["files"]:
            if f["name"] == "checkpoints.jsonl":
                f["bytes"], f["sha256"] = len(body), hashlib.sha256(body).hexdigest()
        (hd / "manifest.json").write_text(json.dumps(mm, separators=(",", ":")) + "\n")
        rc, out = verify_dirs(v, "--head-pubkey", ph, "--retention-days", "1")
        chk(rc == 1 and "signature " in out, "a head whose message was changed is refused (the manifest re-listed it, so only the head's own signature can see it)", out[-400:])
        rc, out = verify_dirs(dirs, "--head-pubkey", ph, "--retention-days", "1")
        chk(rc == 0, "control: the unchanged heads pass", out[-300:])
        priv2, pub2, apem2 = attacker_key(lab, "attacker-head")
        rc, out = verify_dirs(dirs, "--head-pubkey", apem2, "--retention-days", "1")
        chk(rc == 1 and "no pinned head key has the fingerprint" in out, "heads checked against a key that did not sign them are refused", out[-300:])


def s_signdown(lab, chk):
    """The key service is cut off from the network: nothing blocks. The days are exported and locked unsigned and the run line says so; a late head for a day's last
    seal appears (the file of heads is regenerated byte for byte all the same); when the key service is back a later run signs the LOCKED days, as objects of their
    own, and never touches a manifest."""
    lab.start_keyservice()
    seals = fresh(lab, chain_lock())
    ensure_cp_table(lab)
    hfp = fp_of(lab.key_pem(HKEY))
    lasts = {e["last_seal_seq"] for e in exp_days(seals)}
    for s in seals:
        if s["seal_seq"] not in lasts:  # the newest seal of each day is signed later, as it is in life
            plant_head(lab, s, hfp)
    origin = seals[0]["seal_hash"]
    bucket = lab.bucket(lock=True)
    vals = lab.values(bucket, "audit", top=lab.signing(alertAfterSeconds=600), lock=LOCK_ONE)
    lab.bao_offline()
    try:
        r = lab.run_export(vals)
        n = int(r.attr("days_exported") or 0)
        chk(r.result() == "success" and n >= 3, "with the key service unreachable the export still writes and locks its days", (r.line, r.err))
        chk(r.attr("signing").startswith("down:") and r.attr("signed_days") == "0" and r.attr("unsigned_days") == str(n), "the run line says signing=down:<reason> and counts the unsigned days", r.line)
        chk(sig_objects(lab, bucket) == [], "no signature object exists", sig_objects(lab, bucket))
        chk(r.attr("unsigned_late_days") == "0", "a day that has been unsigned for no time is not yet late (no alert)", r.line)
        mans = [k for k in lab.keys(bucket, "audit") if k.endswith("/manifest.json")]
        before = {k: [h for _, h in lab.list_versions(bucket, k)[k]] for k in mans}
        chk(len(mans) == n and all(len(v) == 1 for v in before.values()), "every day has its manifest, once", before)
        # age the days: a copy of each row, a day older, so that the first record of the day is older than alertAfterSeconds
        lab.ch("INSERT INTO krateo_audit_export SELECT day, recorded_at - INTERVAL 1 DAY, kind, first_seal_seq, last_seal_seq, chain_in, chain_out, row_count, parts, manifest_sha256,"
               " manifest_bytes, objects, lock_state, lock_mode, retain_until_ns, covers_until_ns, finding_at, readback FROM krateo_audit_export")
        r2 = lab.run_export(vals)
        chk(r2.result() in ("idle", "waiting", "success") and r2.attr("unsigned_late_days") == str(n) and r2.attr("signing").startswith("down:"), "a day unsigned for longer than the limit is counted late: the input of the Alert", r2.line)
        # a late head for each day's last seal, written after the day was exported
        for day in exp_days(seals):
            if day["last_seal_seq"]:
                plant_head(lab, seals[day["last_seal_seq"] - 1], hfp)
    finally:
        lab.bao_online()
    time.sleep(2)
    r3 = lab.run_export(vals)
    chk(r3.result() in ("success", "waiting", "idle") and r3.attr("signing") == "ok" and r3.attr("signed_late_days") == str(n) and r3.attr("unsigned_days") == "0",
        "back online, the next run signs every owed day (the regenerated manifest hashed as recorded: a late head changed nothing)", (r3.line, r3.err))
    sigs = sig_objects(lab, bucket)
    chk(len(sigs) == n, "one signature object per day, written to days that were already locked", sigs)
    newest = sorted(sigs)[-1]
    nm, nu = lock_of(lab, bucket, newest)
    chk(nm == "GOVERNANCE" and nu, "the newest day is LOCKED, and its signature, which came later, carries that lock", (nm, nu))
    after = {k: [h for _, h in lab.list_versions(bucket, k)[k]] for k in mans}
    chk(after == before, "no manifest was touched: one version each, the same sha256", (before, after))
    r4 = lab.run_export(vals)
    chk(r4.attr("signed_days") == "0" and r4.attr("signed_late_days") == "0" and r4.attr("unsigned_days") == "0" and len(sig_objects(lab, bucket)) == n, "a further run signs nothing more", (r4.line, sig_objects(lab, bucket)))
    dirs = lab.download(bucket, "audit")
    pm, ph = pins(lab)
    rc, out = verify_dirs(dirs, "--manifest-pubkey", pm, "--head-pubkey", ph, "--chain-origin", origin, "--installation", "lab", "--retention-days", "1")
    chk(rc == 0 and "signed by a pinned key, with no database" in out, "the auditors' script proves the late-signed days from the pinned key and the bucket alone", out[-500:])
    man_key = newest.rsplit("/", 1)[0] + "/manifest.json"
    ms, mu = lock_of(lab, bucket, man_key)
    chk(ms == nm and abs(mu - nu) <= 2 * 86400, "the signature's retention is the day's (same mode, the same date within the range guard)", (ms, mu, nm, nu))


def exp_days(seals):
    return [e for e in expect(seals) if e["kind"] == "windows"]


def s_signrefused(lab, chk):
    """Nothing that is not verified against the pin is ever uploaded, and a key service that cannot be used is a state, not a failure."""
    lab.start_keyservice()
    seals = fresh(lab, chain_lock())

    def case(name, top_patch, token=None, want_sig="", want_files=0):
        lab.reset_export()
        bucket = lab.bucket(lock=True)
        top = lab.signing()
        top = deep_merge_all(top, top_patch)
        lab.set_token(**(token or {}))
        r = lab.run_export(lab.values(bucket, "audit", top=top, lock=LOCK_ONE))
        n = int(r.attr("days_exported") or 0)
        chk(r.result() == "success" and n >= 3, f"{name}: the export itself succeeds (the days are written)", (r.line, r.err))
        chk(r.attr("signing").startswith(want_sig), f"{name}: the run line says signing={want_sig}...", r.line)
        chk(len(sig_objects(lab, bucket)) == want_files, f"{name}: signature objects in the store: {want_files}", sig_objects(lab, bucket))
        chk(r.attr("unsigned_days") == str(n - want_files), f"{name}: the unsigned days are counted", r.line)
        lab.set_token()

    # a pin that is another key's under the same key id
    _, other_pub, _ = attacker_key(lab, "wrongpin")
    case("a wrong pin", {"export": {"signing": {"publicKeys": [{"keyId": f"{MKEY}.v1", "pem": other_pub}]}}}, want_sig="refused")
    # a role that may read the key and may not sign
    case("a role without the sign path", {"export": {"signing": {"role": "nosign-role"}}}, token={"sub": "sa-nosign"}, want_sig="down:policy_denied")
    # a token for another audience
    case("a token of another audience", {}, token={"aud": "somewhere-else"}, want_sig="down:auth_failed")
    # control: the right pin, role and token sign
    case("control", {}, want_sig="ok", want_files=3)


def deep_merge_all(a, b):
    from exportlab import deep_merge
    return deep_merge(a, b)


def s_deadline(lab, chk):
    """The Job's time limit with a store that hangs: the kubelet sends TERM and kills 30 s later. The producer writes its last line in that time, with the
    reason `deadline`, the seconds, the tasks given to the shipper and the days exported, although the shipper is stuck (the test's hold sleeps 600 s after the
    manifest, as a hanging call would). Without the shorter wait of finish() the line comes after the KILL, which is to say never."""
    seals = fresh(lab, chain_lock())
    bucket = lab.bucket(lock=True)
    key, secret, pol = lab.user("writer", WRITER, bucket)
    lab.reset_export()
    said = 'echo "ship: put $key existed=$existed readback=not_verified" >&2'
    before = lab.mutate.get("export-ship.sh", lambda t: t)

    def hold(text):
        text = before(text)
        assert text.count(said) == 1, "the store script's line after an unverified put has changed: update this hold"
        return text.replace(said, said + '\n    case "$key" in *manifest.json) sleep 600 ;; esac')

    lab.mutate["export-ship.sh"] = hold
    before_p = lab.mutate.get("export-produce.sh", lambda t: t)

    def once(slow):
        """One run; slow: a producer made artificially slow (it waits 25 s instead of 10 s for the shipper) to show that the measurement CAN exceed 15 s."""
        lab.term_at = lab.line_at = None
        if slow:
            def slowed(text):
                text = before_p(text)
                assert text.count("_max=50") == 1, "the producer's wait for the shipper has changed: update this control"
                return text.replace("_max=50", "_max=125")
            lab.mutate["export-produce.sh"] = slowed
        try:
            lab.reset_export()
            r = lab.run_export(lab.values(bucket, "dl", lock=LOCK_ONE, **WO), key=key, secret=secret, env_patch={"JOB_DEADLINE_SECONDS": "5"},
                               on_start=lambda names, err: lab.term_after(3, names, err))
        finally:
            lab.mutate["export-produce.sh"] = before_p
        t0 = lab.term_at or time.time()
        # When the PRODUCER ended and when its last line appeared, not when the run ended: the store container is held by the test's own sleep and ends at the kubelet's KILL.
        end = r.ended.get("produce", time.time()) - t0
        line = (lab.line_at - t0) if lab.line_at else None
        shipper = r.ended.get("ship", time.time()) - t0
        print(f"deadline {'(slow producer control)' if slow else ''}: TERM at 0 s, the producer's last line at {line if line is None else round(line, 1)} s, the producer ended at {end:.1f} s, the store container ended at {shipper:.1f} s", flush=True)
        return r, line, end

    try:
        r, line, end = once(False)
        chk(lab.term_at is not None, "CONTROL the TERM was sent")
        chk(r.line is not None and r.result() == "failed" and r.reason() == "deadline", "the last line is there: failed, reason deadline", (r.line, r.err))
        chk(line is not None and line < 15 and end < 15, f"the line appeared {line if line is None else round(line, 1)} s after the TERM and the producer ended at {end:.1f} s: both within 15 s, well inside the kubelet's 30 s", (line, end))
        chk("stopped by SIGTERM" in (r.attr("text") or json.dumps(r.line or {})), "the line says what happened (stopped by SIGTERM, tasks, days)", r.line)
        r2, line2, end2 = once(True)
        chk(line2 is not None and line2 > 15, f"CONTROL a producer made slow shows more than 15 s ({line2 if line2 is None else round(line2, 1)} s): the measurement can turn red", (line2, end2))
    finally:
        lab.mutate["export-ship.sh"] = before


# ONE rule for what counts as a client's query when the server's query log is read by is_secure (s_tls and tls_final): left out are exactly two things, the server's own async-insert
# flush (query_kind AsyncInsertFlush, empty client_name; the log shows it under the caller's login) and an empty user (the server's own work, such as a refreshable view's insert).
# Never by client_name alone, which a client sets itself.
OWN_WORK = "((query_kind = 'AsyncInsertFlush' AND client_name = '') OR user = '')"
CLIENT_QUERIES = f"type != 'QueryStart' AND NOT {OWN_WORK}"


def print_own_work(lab):
    """The rows the rule leaves out, named (query_kind, client_name, user, is_secure, count): nobody has to guess what is not counted."""
    own = lab.ch(f"SELECT query_kind, client_name, if(user = '', '(empty user)', user), is_secure, count() FROM system.query_log WHERE type != 'QueryStart' AND {OWN_WORK} "
                 "GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4 FORMAT TSV")
    print("INFO  left out of the rule (the server's own work; query_kind, client_name, user, is_secure, count): " + (own.replace("\t", " | ").replace("\n", "; ") or "none"), flush=True)


def s_tls(lab, chk):
    """The export and its verifier over the encrypted ports only (run with --tls: the server has no plain port, the chart is rendered with clickhouse.tls.enabled): the real
    scripts do the whole day-by-day export and the verification; the SERVER's query log counts their queries by is_secure; a wrong CA ends the run with a line that names the
    certificate and leaves no trace in the store or the bookkeeping; the right CA again, the same run completes."""
    chk(lab.tls, "CONTROL the lab is a TLS lab (--tls)")
    if not lab.tls:
        return
    plain = sh("docker", "exec", lab.srv, "clickhouse-client", "--port", "9000", "--user", "admin", f"--password={lab.admin_pw}", "-q", "SELECT 1", check=False)
    chk(plain.returncode != 0, "CONTROL the plain port does not exist in the server (a client on 9000 is refused)", (plain.stdout, plain.stderr[-200:]))
    seals = fresh(lab, chain_lock())   # the chain s_verifier uses: its days are the ones the verifier counts
    exp = expect(seals)
    # as s_verifier: write-only upload with the writer's key, the separate verifier with the reader's key (each a store user with exactly those actions)
    bucket = lab.bucket(lock=True)
    wk, ws, _ = lab.user("writer", WRITER, bucket)
    rk, rs, _ = lab.user("reader", READER, bucket)
    # 1. a wrong CA first: the run fails, says why, writes nothing, records nothing
    lab.ca_dir = lab.tmp / "ca-wrong"
    bad = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    said = " ".join(bad.err.values()) + " " + " ".join(bad.out.values())
    chk(any(rc not in (0, None) for rc in bad.rc.values()) and bad.result() != "success", "a wrong CA: the export fails", (bad.rc, bad.line))
    chk(re.search(r"certificate|CERTIFICATE|SSL|handshake", said) is not None, "and its output names the certificate / the handshake", said[-600:])
    chk(bad.reason().startswith("clickhouse") and re.search(r"certificate|SSL|handshake", bad.attr("text"), re.I) is not None,
        "the run's own last line carries the class (a clickhouse_* reason) and the client's words about the certificate", (bad.reason(), bad.attr("text")))
    chk("audit_exporter" not in bad.attr("text"), "and the login's name is not in that text")
    chk(lab.exporter_pw not in said, "and prints no password")
    chk(lab.keys(bucket, "audit") == [], "nothing is written to the store")
    tab = lab.ch("SELECT count() FROM krateo_audit_export", check=False)
    chk(tab in ("0",) or tab.startswith("ERR"), "and nothing is recorded in the bookkeeping table", tab)
    # 2. the right CA: the whole export, the auditors' script, the verifier
    lab.ca_dir = lab.tmp / "ca-good"
    lab.reset_export()
    r = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    chk(r.rc.get("produce") == 0 and r.rc.get("ship") == 0 and r.result() == "success" and r.attr("days_exported") == str(len(exp)), f"the right CA: the export succeeds, {len(exp)} days", (r.rc, r.line, r.err))
    dirs = lab.download(bucket, "audit")
    rc, out = verify_dirs(dirs)
    chk(rc == 0 and out.strip().splitlines()[-1].startswith("ok"), "and the auditors' script says ok on the days it wrote", out[-400:])
    v = verify_run(lab, bucket, "audit", rk, rs, **WO)
    chk(v.rc.get("verify") == 0 and v.result() == "success" and v.attr("verify.verified") == str(len(exp)), "the verifier marks every day verified over the same encrypted port", (v.line, v.err))
    r2 = run(lab, bucket, "audit", key=wk, secret=ws, **WO)
    chk(r2.rc.get("produce") == 0 and quiet(r2), "a second export run has nothing to do", r2.line)
    # 3. counted in the server
    lab.ch("SYSTEM FLUSH LOGS")
    print_own_work(lab)
    rows = lab.ch(f"SELECT user, is_secure, count() FROM system.query_log WHERE {CLIENT_QUERIES} AND user IN ('audit_exporter', 'audit_export_verifier') GROUP BY user, is_secure ORDER BY user, is_secure FORMAT TSV")
    got = {tuple(l.split("\t")[:2]): int(l.split("\t")[2]) for l in rows.splitlines()}
    print(f"INFO  the server's count of the two logins' queries by (user, is_secure): {got}", flush=True)
    for u in ("audit_exporter", "audit_export_verifier"):
        chk(got.get((u, "1"), 0) > 0, f"the server saw queries of {u} with is_secure = 1", got)
        chk(got.get((u, "0"), 0) == 0, f"and none of {u} with is_secure = 0", got)
    chk(len(table_days(lab)) == len(exp), "one bookkeeping row per day", table_days(lab))


def tls_final(lab, chk):
    """At the end of a --tls run: every login that appears in the server's query log over the WHOLE run, counted by is_secure. None may have a query with is_secure = 0 except the
    test's own `admin` login (which the lab's own client uses, over the encrypted port too: its count is printed all the same)."""
    lab.ch("SYSTEM FLUSH LOGS")
    print_own_work(lab)
    rows = lab.ch(f"SELECT user, is_secure, count() FROM system.query_log WHERE {CLIENT_QUERIES} GROUP BY user, is_secure ORDER BY user, is_secure FORMAT TSV")
    got = {}
    for line in rows.splitlines():
        u, sec, n = line.split("\t")
        got.setdefault(u, {})[sec] = int(n)
    print(f"INFO  the server's query log over the whole run, by login: {got}", flush=True)
    chk(len(got) > 1, "the query log holds queries of more than one login", got)
    for u, c in sorted(got.items()):
        if u == "admin":
            print(f"INFO  the test's own admin login: is_secure=1 {c.get('1', 0)}, is_secure=0 {c.get('0', 0)} (exempt from the rule, named here)", flush=True)
            continue
        chk(c.get("0", 0) == 0 and c.get("1", 0) > 0, f"{u}: {c.get('1', 0)} queries over the encrypted port, {c.get('0', 0)} over a plain one", c)


SCENARIOS = {"tls": s_tls, "deadline": s_deadline, "boundaries": s_boundaries, "blocked": s_blocked, "resume": s_resume, "concurrent": s_concurrent, "storedown": s_storedown,
             "differs": s_differs, "lock": s_lock, "locklater": s_locklater, "restricted": s_restricted, "denied": s_denied_is_error, "verifier": s_verifier, "squat": s_squat, "future": s_future, "helperbound": s_helper_bound, "restore": s_restore, "ceiling": s_ceiling, "ignored": s_ignored, "nolock": s_nolock, "rangeguard": s_rangeguard,
             "versions": s_versions, "lifecycle": s_lifecycle, "secrets": s_secrets, "large": s_large,
             "chaintamper": s_chaintamper, "signed": s_signed, "signdown": s_signdown, "signrefused": s_signrefused}
MUTANTS = {
    "future-producer": ("export-produce.sh", lambda t: t.replace('[ "$_mx" -gt $((NOW_NS + CLOCK_SKEW_SECONDS * 1000000000)) ] || [ "$COVERS" -gt "$TODAY_END_NS" ]', "false"), s_future),
    "future-helper": ("export-ship.sh", lambda t: t.replace('[ "$want" -le $(($(date -u +%s) + (LOCK_DAYS + 2) * 86400)) ] ||', "true ||"), s_helper_bound),
    "final412": ("export-ship.sh", lambda t: t.replace('{ [ "$COND_UNSUPPORTED" = 1 ] || [ "$uncond" = 1 ]; }', '{ [ "$COND_UNSUPPORTED" = 1 ]; }'), s_squat),
    "chain": ("export-produce.sh", lambda t: t.replace('[ "$SEG_NOW" = "$SEG" ] || die chain_broken', "true || die chain_broken"), s_chaintamper),
    "overwrite": ("export-ship.sh", lambda t: t.replace('else fail object_differs "$full is in the store with other content; it is never overwritten"; return; fi',
                                                        "else existed=0; fi").replace("--if-none-match '*'", ""), s_overwrite_guard),
    "retain": ("export-produce.sh", lambda t: t.replace("$1 + $LOCK_DAYS", "$NOW_NS + $LOCK_DAYS"), s_retain_exact),
    "sigcheck": ("audit-verify-day.sh", lambda t: t.replace('openssl dgst -sha256 -verify "$3" -signature "$WORK/sig.der" "$1" >/dev/null 2>&1', "true"), s_signed),
    "sigorigin": ("audit-verify-day.sh", lambda t: t.replace('if [ -n "$CHAIN_ORIGIN" ] && [ "$mor" != "$CHAIN_ORIGIN" ]; then', "if false; then"), s_signed),
    "check": ("export-check.sh", lambda t: t.replace('openssl dgst -sha256 -verify "$_pem" -signature "$SQ/$_n.chk.der" "$_m" >/dev/null 2>&1 ||', "true ||").replace('[ "$_fp" = "$_kfp" ] ||', "true ||"), s_signrefused),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--mutant", default="")
    ap.add_argument("--tz", default="UTC")
    ap.add_argument("--tls", action="store_true", help="ClickHouse with only the encrypted ports; the chart rendered with clickhouse.tls.enabled (every scenario then runs over TLS)")
    ap.add_argument("--dash", action="store_true", help="store secrets and database passwords that start with a dash")
    a = ap.parse_args()
    lab, chk = Lab(tz=a.tz, dash=a.dash, tls=a.tls), Checks()
    try:
        wants = [a.mutant] if a.mutant else [n for n in a.only.split(",") if n] or list(SCENARIOS)
        lab.start(keyservice=any(n in ("signed", "signdown", "signrefused", "sigcheck", "sigorigin", "check") for n in wants))
        if a.mutant:
            script, fn, scenario = MUTANTS[a.mutant]
            text = (CHART / "files" / script).read_text()
            if fn(text) == text:
                print(f"FAIL  the mutant {a.mutant} did not change {script}: it would prove nothing")
                return 1
            print(f"== the scenario unmutated: it must pass ==", flush=True)
            scenario(lab, chk)
            clean_fails = chk.fails
            chk.fails = 0
            lab.mutate[script] = fn
            if script == "audit-verify-day.sh":  # the auditors' script is run from the file, not from the ConfigMap: run the mutated copy
                global VERIFY
                mutated = lab.tmp / "audit-verify-day.mutant.sh"
                mutated.write_text(fn(text))
                VERIFY = mutated
            print(f"== the same scenario with the mutant {a.mutant}: it must FAIL ==", flush=True)
            scenario(lab, chk)
            caught = chk.fails > 0
            print(f"{'PASS' if clean_fails == 0 and caught else 'FAIL'}  mutant {a.mutant}: unmutated failures {clean_fails}, mutated failures {chk.fails} ({'caught' if caught else 'NOT caught'})")
            return 0 if clean_fails == 0 and caught else 1
        names = [n for n in a.only.split(",") if n] or [n for n in SCENARIOS if n != "tls" or a.tls]
        for n in names:
            print(f"==== {n} ====", flush=True)
            SCENARIOS[n](lab, chk)
        if a.tls:
            print("==== tls: the whole run's query log ====", flush=True)
            tls_final(lab, chk)
        print(f"scenarios run: {','.join(names)}", flush=True)
        print(f"{chk.passes} passed, {chk.fails} failed")
        return 1 if chk.fails else 0
    finally:
        lab.stop()


if __name__ == "__main__":
    sys.exit(main())
