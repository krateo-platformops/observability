#!/usr/bin/env python3
"""The rendered compare.sh against a real ClickHouse: the source table against the sealed copy.

Every scenario builds its own small tables (the source, the copy written by hand with the chart's own row hash and an ingestion time of its choosing, and a seal row), changes one
thing, runs the script as the read-only login of the compare, and reads the one line it prints. Then each MUTANT breaks one property in a copy of the script and re-runs the
scenarios that cover it: a property whose scenario stays green under its mutant is not tested.

Run: python3 charts/krateo-audit-worm/tests/compare-docker.py [repo-root]       Needs docker, helm, PyYAML. Exit 0 = every check passed.
Environment: COMPARE_ONLY=name,name (scenarios), COMPARE_NO_MUTANTS=1, SERVER_TZ=Europe/Rome (the server's time zone; UTC by default).
"""
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[3]).resolve()
CHART, OBS = ROOT / "charts/krateo-audit-worm", ROOT / "charts/krateo-observability"
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS_VALUES = yaml.safe_load((OBS / "values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
CLIENT = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
SERVER = "clickhouse/clickhouse-server:" + OBS_VALUES["containerTemplate"]["image"]["tag"]
USERS = OBS_VALUES["settings"]["extraUsersConfig"]["users"]
PROFILES = OBS_VALUES["settings"]["extraUsersConfig"]["profiles"]
# The login of the compare as krateo-observability defines it (the same statement, in its grants fixture); until that release is in the tree under test, this is the statement.
COMPARER = USERS.get("audit_comparer") or {"profile": "audit_readonly", "grants": [{"query": "GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_worm, SELECT ON default.krateo_audit_seal"}]}
DDL = ("CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String),"
       " ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String),"
       " LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
TZ = os.environ.get("SERVER_TZ", "UTC")
ONLY = [x for x in os.environ.get("COMPARE_ONLY", "").split(",") if x]
results = []   # (ok, what) of the run in progress
fails = 0
QUIET = False


def sh(*a, check=True, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, **k)


def check(ok, what, detail=""):
    global fails
    results.append((bool(ok), what))
    if not ok:
        fails += 1
    if not QUIET:
        print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:600]}", flush=True)


net, srv = "awc-" + uuid.uuid4().hex[:8], "awc-srv-" + uuid.uuid4().hex[:8]
with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    tmp.chmod(0o755)
    (tmp / "scripts").mkdir()
    out = sh("helm", "template", "t", str(CHART)).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    scripts_cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts"))["data"]
    for n, body in scripts_cm.items():
        (tmp / "scripts" / n).write_text(body)
        (tmp / "scripts" / n).chmod(0o644)
    ROWHASH = re.search(r'XS="(.*?)"\n', scripts_cm["compare.sh"]).group(1)
    verify_hash = re.search(r"countIf\(row_hash != (.*?)\) FROM", scripts_cm["verify.sh"]).group(1)
    check(ROWHASH == verify_hash, "the compare hashes a source row with the very expression the copy's row hash is made with", (ROWHASH[:80], verify_hash[:80]))
    pristine = scripts_cm["compare.sh"]
    cjs = {d["metadata"]["name"]: d for d in docs if d["kind"] == "CronJob" and "compare" in d["metadata"]["name"]}
    check(len(cjs) == 3, "the default render has the fast, the night and the full compare Jobs", sorted(cjs))
    pod = next(iter(cjs.values()))["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    check(any(m["mountPath"] == "/work" for m in pod["containers"][0]["volumeMounts"]) and any(v["name"] == "work" and "emptyDir" in v for v in pod["volumes"]),
          "the compare Job mounts a writable /work (the script needs it; the test gives no other)")

    users = {"audit_comparer": "comparer", "nograntseal": "nogseal", "nograntworm": "nogworm"}
    prof = {p: PROFILES[p] for p in {COMPARER["profile"]} if p in PROFILES}
    (tmp / "users.yaml").write_text(yaml.safe_dump({
        "profiles": prof,
        "users": {"admin": {"password": "admin", "profile": "default", "quota": "default", "access_management": 1},
                  "audit_comparer": {"password": "comparer", "profile": COMPARER["profile"], "grants": COMPARER["grants"]},
                  "nograntseal": {"password": "nogseal", "profile": COMPARER["profile"], "grants": [{"query": "GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_worm"}]},
                  "nograntworm": {"password": "nogworm", "profile": COMPARER["profile"], "grants": [{"query": "GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_seal"}]}}}))
    (tmp / "users.yaml").chmod(0o644)

    def ch_multi(sql):
        r = sh("docker", "exec", "-i", srv, "clickhouse-client", "--user", "admin", "--password", "admin", "--multiquery", check=False, input=sql)
        return r.returncode == 0, r.stderr[:300]

    def ch(q, user="admin", pw="admin", stdin=None, args=()):
        r = sh("docker", "exec", *(["-i"] if stdin is not None else []), srv, "clickhouse-client", "--user", user, "--password", pw, *args, "-q", q, check=False, input=stdin)
        m = re.search(r"Code: (\d+)", r.stderr)
        return r.stdout.strip() if r.returncode == 0 else "ERR " + (m.group(1) if m else r.stderr[:120])

    def run_compare(mode="fast", user="audit_comparer", pw="comparer", acks="", recheck=1, cycle=3, retention=730, margin=0, fastdays=2, timeout=60, popen=False, host=None, login=True):
        env = {"CH_HOST": host or srv, "CH_PORT": "9000", "CH_DB": "default", **({"CLICKHOUSE_USER": user, "CLICKHOUSE_PASSWORD": pw} if login else {}), "CH_QUERY_TIMEOUT": str(timeout), "COMPARE_MODE": mode,
               "COMPARE_FAST_DAYS": str(fastdays), "COMPARE_CYCLE_DAYS": str(cycle), "COMPARE_MARGIN_MINUTES": str(margin), "COMPARE_RECHECK_SECONDS": str(recheck),
               "COMPARE_SOURCE_RETENTION_DAYS": str(retention), "COMPARE_ACKS": acks}
        # as the chart's Job runs it: not root, a read-only root filesystem, and /work as the chart mounts it
        cmd = ["docker", "run", "--rm", "--network", net, "--user", "65534:65534", "--read-only", "--tmpfs", "/work:mode=1777,size=16m", "-v", f"{tmp}/scripts:/scripts:ro", "--entrypoint", "sh",
               *[x for k, v in env.items() for x in ("-e", f"{k}={v}")], CLIENT, "/scripts/compare.sh"]
        if popen:
            return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        r = sh(*cmd, check=False)
        return parse(r.returncode, r.stdout, r.stderr)

    def parse(rc, stdout, stderr):
        lines = []
        for l in stdout.splitlines():
            if l.startswith("{"):
                try:
                    lines.append(json.loads(l))
                except ValueError:
                    pass
        verdict = next((x for x in reversed(lines) if x["severity_text"] != "WARN"), None)
        a = (verdict or {}).get("attributes", {})
        return {"rc": rc, "lines": lines, "verdict": verdict, "attrs": a, "status": a.get("krateo.audit.status"), "all": stdout + stderr}

    P = "krateo.audit.compare."

    def f(res, k):
        return res["attrs"].get(P + k)

    # ---- building blocks
    # The moment the rows of a scenario are placed by. fresh() reads the server's clock once, so that a new hour or day during the scenario moves nothing.
    base_at = {"sql": "now64(9)"}

    def fresh(at=None):
        base_at["sql"] = f"toDateTime64({at or int(ch('SELECT toUnixTimestamp(now())'))}, 9)"
        for t in ("krateo_audit_worm_mv", "krateo_audit_worm", "krateo_audit_seal", "krateo_audit"):
            ch(f"DROP TABLE IF EXISTS {t} SYNC")
        ch(DDL)
        ok_, err_ = ch_multi(scripts_cm["schema.sql"])
        if not ok_:
            check(False, "(setup) the chart's schema applies", err_)
        ch("DROP TABLE IF EXISTS krateo_audit_worm_mv SYNC")   # the copy is written by hand below, with the ingestion time of the scenario's choosing

    def seal(end="now64(9) - INTERVAL 5 SECOND", start="now64(9) - INTERVAL 40 DAY", seq=1):
        ch(f"INSERT INTO krateo_audit_seal (seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, seal_hash, sealed_at) SELECT {seq}, {start}, {end}, 0, '', '', '', now64(9)")

    def put(tag, ts, n=3, copy=True, source=True, ingest="now64(9) - INTERVAL 30 DAY"):
        """n rows named tag-0..tag-(n-1), their time `ts` (a SQL expression, plus a minute for each), in the source and (hashed as the chart does) in the copy.
        The rows are always made in the source first, so the copy row is hashed from the table's own column types; with source=False they are removed from the source again."""
        ch(f"INSERT INTO krateo_audit SELECT ({ts}) + toIntervalMinute(number), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'svc', concat('{tag}-', toString(number)), map('a', '1'), map('b', '2') FROM numbers({n})")
        if copy:
            ch(f"INSERT INTO krateo_audit_worm SELECT {ingest}, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, {ROWHASH} FROM krateo_audit WHERE Body LIKE '{tag}-%'")
        if not source:
            ch(f"ALTER TABLE krateo_audit DELETE WHERE Body LIKE '{tag}-%' SETTINGS mutations_sync = 2")

    def planted(src, cpy, what):
        """The state a scenario needs, read back before the step that depends on it: otherwise the step is NOT JUDGED (a failed check, named so)."""
        got = (count("krateo_audit"), count("krateo_audit_worm"))
        ok_ = got == (str(src), str(cpy))
        check(ok_, f"(setup) NOT JUDGED unless {what}: the source holds {src} rows and the copy {cpy} before the step", got)
        return ok_

    H = lambda k: f"toStartOfHour({base_at['sql']}) - toIntervalHour({k})"          # k hours before the scenario's hour began
    # 05:00 UTC, k days before the scenario's day. The day is a UTC day, as in compare.sh: on the server's clock (Rome) it is already the next one from 23:00 (in summer 22:00) to 24:00 UTC.
    DAY = lambda k: f"toStartOfDay({base_at['sql']}, 'UTC') - toIntervalDay({k}) + toIntervalHour(5)"
    count = lambda t: ch(f"SELECT count() FROM {t}")
    mutate = lambda tag, new: ch(f"ALTER TABLE krateo_audit UPDATE Body = '{new}' WHERE Body = '{tag}' SETTINGS mutations_sync = 2")
    remove = lambda cond: ch(f"ALTER TABLE krateo_audit DELETE WHERE {cond} SETTINGS mutations_sync = 2")

    def base(hours=(2, 3, 4)):
        fresh()
        for k in hours:
            put(f"h{k}", H(k))
        seal()

    # ---- the scenarios. Each returns nothing; it calls check().
    S = {}

    def scenario(fn):
        S[fn.__name__] = fn
        return fn

    @scenario
    def equal():
        base()
        before = (count("krateo_audit"), count("krateo_audit_worm"), count("krateo_audit_seal"))
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok", "equal tables: ok, exit 0", (r["rc"], r["status"], r["all"][-400:]))
        check(r["verdict"] and r["verdict"]["attributes"].get("event.name") == "krateo.audit.compare" and r["verdict"]["attributes"].get("service.name") == "krateo-audit-comparer",
              "the line has its own event name and its own service name", r["attrs"])
        check(all(f(r, k) == "0" for k in ("rows_missing_in_source", "rows_only_in_source", "rows_different", "rows_duplicates", "rows_acknowledged", "days_missing_in_source", "days_only_in_source", "days_different")),
              "equal tables: every class is zero", r["attrs"])
        check(f(r, "hours_compared") == "3" and f(r, "rows_source") == "9" and f(r, "rows_copy") == "9" and f(r, "days_checked") in ("1", "2") and f(r, "days_equal") == f(r, "days_checked"),
              "equal tables: three hours, nine rows each side, every day equal", r["attrs"])
        check(f(r, "column_types_differ") == "none", "equal tables: the line says no column type differs between the tables", r["attrs"])
        check(f(r, "server_time_zone") == TZ, f"equal tables: the line names the server's time zone ({TZ})", r["attrs"])
        after = (count("krateo_audit"), count("krateo_audit_worm"), count("krateo_audit_seal"))
        check(before == after, "the compare changed nothing in any of the three tables", (before, after))
        ok_w = ch("INSERT INTO krateo_audit_worm SELECT * FROM krateo_audit_worm LIMIT 1", "audit_comparer", "comparer")
        ok_s = ch("ALTER TABLE krateo_audit DELETE WHERE 1", "audit_comparer", "comparer")
        ok_c = ch("CREATE TABLE krateo_audit_compare (x UInt8) ENGINE = MergeTree ORDER BY x", "audit_comparer", "comparer")
        check(ok_w.startswith("ERR") and ok_s.startswith("ERR") and ok_c.startswith("ERR"), "CONTROL the compare's login cannot insert, delete or create", (ok_w, ok_s, ok_c))

    @scenario
    def changed_row():
        base()
        mutate("h3-1", "changed")
        r = run_compare()
        check(r["rc"] == 1 and r["status"] == "compare_mismatch", "one changed row: compare_mismatch, exit 1", (r["rc"], r["status"], r["all"][-300:]))
        check(f(r, "rows_different") == "1" and f(r, "rows_missing_in_source") == "0" and f(r, "rows_only_in_source") == "0" and f(r, "days_different") == "1",
              "a changed row is one row different (not one missing and one only), on one day", r["attrs"])
        hour = ch(f"SELECT formatDateTime({H(3)}, '%Y-%m-%dT%H:%i:%SZ', 'UTC')")
        check(f(r, "first_bad_hour") == hour, "the line names the hour of the changed row, and no content", (f(r, "first_bad_hour"), hour))
        check("changed" not in r["all"] and "h3-1" not in r["all"], "no content of any row is on the line")

    @scenario
    def deleted_row():
        base()
        remove("Body = 'h2-0'")
        r = run_compare()
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1" and f(r, "rows_only_in_source") == "0" and f(r, "rows_different") == "0" and f(r, "days_missing_in_source") == "1",
              "one row deleted from the source: one row missing in the source", (r["rc"], r["status"], r["attrs"]))
        check(r["verdict"]["body"].index("no longer has") < r["verdict"]["body"].index("only in the source"), "the text names the rows the copy holds and the source no longer has first", r["verdict"]["body"])

    @scenario
    def added_row():
        base()
        put("extra", H(4), n=1, copy=False)
        r = run_compare()
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_only_in_source") == "1" and f(r, "rows_missing_in_source") == "0" and f(r, "rows_different") == "0" and f(r, "days_only_in_source") == "1",
              "one row inserted into the source only (the view detached): one row only in the source", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def many_hours():
        base(hours=(2, 3, 4, 5))
        remove("Body = 'h5-0'")
        mutate("h2-2", "changed")
        put("extra", H(3), n=2, copy=False)
        r = run_compare()
        check(f(r, "rows_missing_in_source") == "1" and f(r, "rows_different") == "1" and f(r, "rows_only_in_source") == "2",
              "three kinds of change in three hours are counted one by one", r["attrs"])

    @scenario
    def source_ttl():
        # the source has dropped a day's rows by itself (its retention is shorter than the copy's): not a difference. The same deletion inside its retention is.
        fresh()
        put("old", DAY(25), n=3)
        put("young", DAY(10), n=3)
        seal()
        remove("Body LIKE 'old-%'")
        r = run_compare(mode="night", cycle=1, retention=20)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "floor") == "ttl", "rows the source's own retention would have dropped are not compared: ok, floor ttl", (r["rc"], r["status"], r["attrs"]))
        r = run_compare(mode="night", cycle=1, retention=730)
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "3", "CONTROL the same deletion, with the retention that covers that day, is a difference", (r["status"], r["attrs"]))
        remove("Body LIKE 'young-%'")
        r = run_compare(mode="night", cycle=1, retention=20)
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "3", "a deletion inside the retention is a difference", (r["status"], r["attrs"]))

    @scenario
    def before_the_copy():
        # rows of the source from before the copy began have no copy: not a difference
        fresh()
        put("early", DAY(35), n=3, copy=False)
        put("now", DAY(10), n=3)
        seal()
        r = run_compare(mode="night", cycle=1)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "floor") == "before_copy" and f(r, "rows_source") == "3", "rows from before the copy began are left out: ok, floor before_copy, only the later rows counted", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def copy_expired():
        # the oldest sealed windows are gone: the source may hold rows the copy dropped
        fresh()
        put("gone", DAY(12), n=3, source=True, copy=False)
        put("kept", DAY(8), n=3)
        seal(start="now64(9) - INTERVAL 10 DAY")
        r = run_compare(mode="night", cycle=1)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "floor") == "copy_expired", "hours before the oldest retained sealed window are left out: ok, floor copy_expired", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def acknowledged():
        base()
        remove("Body LIKE 'h3-%'")
        hs = ch(f"SELECT toUnixTimestamp({H(3)})")
        he = ch(f"SELECT toUnixTimestamp({H(3)} + toIntervalHour(1))")
        r = run_compare(acks=f"{hs}:{he}:3:0:0")
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "rows_acknowledged") == "3" and f(r, "rows_missing_in_source") == "0",
              "three rows missing in an acknowledged hour, within its numbers: ok, counted as acknowledged", (r["rc"], r["status"], r["attrs"]))
        r = run_compare(acks=f"{hs}:{he}:2:0:0")
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "3" and f(r, "rows_acknowledged") == "0",
              "more than the acknowledged number: all of it is alarm again", (r["rc"], r["status"], r["attrs"]))
        r = run_compare(acks=f"{hs}:{he}:3:0:0")
        remove("Body = 'h2-1'")
        r = run_compare(acks=f"{hs}:{he}:3:0:0")
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1" and f(r, "rows_acknowledged") == "3",
              "a deletion outside the acknowledged hours is not covered by it", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def duplicates():
        base()
        ch("INSERT INTO krateo_audit SELECT * FROM krateo_audit WHERE Body = 'h4-2'")
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "rows_duplicates") == "1" and any(x["attributes"].get("krateo.audit.status") == "compare_duplicates" and x["severity_text"] == "WARN" for x in r["lines"]),
              "the same row twice in the source only: counted as a duplicate, a WARN line, no mismatch", (r["rc"], r["status"], r["attrs"], len(r["lines"])))
        ch("INSERT INTO krateo_audit_worm SELECT * FROM krateo_audit_worm WHERE Body = 'h4-2'")
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "rows_duplicates") == "0" and len(r["lines"]) == 1, "the same row twice in both tables is equal", (r["rc"], r["status"], r["attrs"], len(r["lines"])))

    @scenario
    def late_row():
        # a row can arrive hours after its own time: it lands in an old hour with an ingestion time after the last seal. The hour is counted for what the seals cover.
        base()
        put("late", H(3), n=1, ingest="now64(9)")
        time.sleep(1.1)
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "hours_skipped_unsealed") == "1" and f(r, "hours_compared") == "2" and f(r, "rows_source") == "10",
              "a late row (ingested after the last seal) in an old hour, equal in both tables: ok, the hour is said to be left partly undecided", (r["rc"], r["status"], r["attrs"]))
        seal(end="now64(9)", seq=2)
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "hours_skipped_unsealed") == "0" and f(r, "hours_compared") == "3" and f(r, "rows_source") == "10",
              "once a seal covers the late row, the hour is compared whole, and equal", (r["rc"], r["status"], r["attrs"]))
        remove("Body = 'late-0'")
        r = run_compare()
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1", "and the late row deleted afterwards is a difference", (r["status"], r["attrs"]))

    @scenario
    def sealed_missing_in_late_hour():
        # a sealed row missing in the source counts also in an hour that holds a late, unsealed row
        base()
        put("late", H(3), n=1, ingest="now64(9)")
        time.sleep(1.1)
        remove("Body = 'h3-1'")
        r = run_compare()
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1" and f(r, "rows_only_in_source") == "0",
              "a sealed row missing in the source counts also in an hour with unsealed rows", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def unsealed_copy_row():
        # a copy row that no seal covers yet, with no row in the source, is not decided: only sealed copy rows must be in the source
        base()
        put("late", H(3), n=1, source=False, ingest="now64(9)")
        time.sleep(1.1)
        if not planted(9, 10, "the late copy row is in the copy"):
            return
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "rows_missing_in_source") == "0" and f(r, "hours_skipped_unsealed") == "1",
              "an unsealed copy row with no row in the source is left undecided, the sealed rows of the hour are equal: ok", (r["rc"], r["status"], r["attrs"]))
        seal(end="now64(9)", seq=2)
        r = run_compare()
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1", "once a seal covers it, a copy row with no row in the source is a difference", (r["status"], r["attrs"]))

    @scenario
    def full_run():
        # the full run takes every day, one at a time; the night run takes one slice
        fresh()
        for k in (3, 4, 5):
            put(f"d{k}", DAY(k), n=2)
        seal()
        for k in (3, 4, 5):
            remove(f"Body = 'd{k}-0'")
        r = run_compare(mode="full", cycle=3)
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "3" and f(r, "mode") == "full" and f(r, "days_missing_in_source") == "3",
              "the full run finds a deleted row on every day, and says its mode", (r["rc"], r["status"], r["attrs"]))
        r = run_compare(mode="night", cycle=3)
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1", "CONTROL the night run finds one slice of them", (r["status"], r["attrs"]))
        fresh()
        for k in (3, 4, 5):
            put(f"d{k}", DAY(k), n=2)
        seal()
        r = run_compare(mode="full", cycle=3)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "mode") == "full" and f(r, "days_checked") == "3", "the full run on equal tables: ok, three days", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def full_ends_the_alert():
        # the mismatch Alert holds until a full run says ok, and a mismatch after that opens it again
        mm = next(d for d in docs if d["kind"] == "Alert" and d["metadata"]["name"].endswith("-compare-mismatch"))
        ALERT_NS, mm = mm["metadata"]["namespace"], mm["spec"]["where"]
        ch("DROP TABLE IF EXISTS otel_logs SYNC")
        ch("CREATE TABLE otel_logs (Timestamp DateTime64(9), ServiceName LowCardinality(String), Body String, ScopeName String, ResourceAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")

        def line(status, mode, ago):
            body = json.dumps({"attributes": {"event.name": "krateo.audit.compare", "krateo.audit.status": status, "krateo.audit.compare.mode": mode}})
            ch(f"INSERT INTO otel_logs SELECT now64(9) - INTERVAL {ago} SECOND, 'krateo-audit-worm', '{body}', '', map('k8s.namespace.name', '{ALERT_NS}')")
        firing = lambda: ch(f"SELECT toUInt8({mm})")
        check(firing() == "0", "no line: the Alert is quiet", firing())
        line("compare_mismatch", "night", 1000)
        check(firing() == "1", "a mismatch line: firing", firing())
        line("ok", "night", 500)
        check(firing() == "1", "a later ok line of the night run does not end it", firing())
        line("ok", "fast", 400)
        check(firing() == "1", "nor does a later ok line of the fast run", firing())
        line("ok", "full", 100)
        check(firing() == "0", "a later ok line of the full run ends it", firing())
        line("compare_mismatch", "fast", 10)
        check(firing() == "1", "a mismatch after the full run opens it again", firing())

    @scenario
    def column_types():
        # a time precision changed on the source after the rows were hashed gives another text for every older row: the line names the column
        base()
        ch("ALTER TABLE krateo_audit MODIFY COLUMN SeverityText String SETTINGS mutations_sync = 2")
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "column_types_differ") == "none",
              "a LowCardinality wrapper added or removed on one side is not a type difference (same text): ok, none", (r["rc"], r["status"], r["attrs"]))
        base()
        # Timestamp is in the sorting key, which ClickHouse does not let ALTER change: the same rows are moved to a table made with the other precision
        ch(DDL.replace("TABLE krateo_audit ", "TABLE krateo_audit_new ").replace("Timestamp DateTime64(9)", "Timestamp DateTime64(6)"))
        ch("INSERT INTO krateo_audit_new SELECT * FROM krateo_audit")
        ch("DROP TABLE krateo_audit SYNC")
        ch("RENAME TABLE krateo_audit_new TO krateo_audit")
        got = ch("SELECT type FROM system.columns WHERE database = 'default' AND table = 'krateo_audit' AND name = 'Timestamp'")
        if got != "DateTime64(6)":
            check(False, "(setup) NOT JUDGED unless the source's Timestamp has another precision than the copy's", got)
            return
        r = run_compare()
        check(r["rc"] == 1 and r["status"] == "compare_mismatch" and f(r, "column_types_differ") == "Timestamp",
              "the Timestamp precision of the source changed: still compare_mismatch (never ok), and the line names the column whose type differs", (r["rc"], r["status"], r["attrs"], r["all"][-300:]))
        check("type of a hashed column differs" in (r["verdict"] or {}).get("body", ""), "and the text says to look at the column types first", (r["verdict"] or {}).get("body"))

    @scenario
    def through_the_view():
        # rows that reach the copy through the chart's own view hash as the compare hashes them, whatever types and map order the insert carried
        fresh()
        put("early", H(6), n=1)     # an old row in both tables, made before the view exists: the copy then began long ago, and the hours of the rows below are not its first hour
        ok_, err_ = ch_multi(scripts_cm["schema.sql"])        # fresh() drops the view; here it stays, as in the chart
        check(ok_ and ch("SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_audit_worm_mv'") == "1", "(setup) the chart's view exists for this scenario", err_)
        ch(f"INSERT INTO krateo_audit SELECT toDateTime64(({H(3)}) + toIntervalMinute(number), 3), 'a1', 'b1', 'INFO', 'svc', concat('p-', toString(number)), map('b', '2', 'a', '1'), map('z', '1', 'y', '2', 'x', '3') FROM numbers(3)")
        ch(f"INSERT INTO krateo_audit SELECT toDateTime(({H(3)}) + toIntervalMinute(number + 10)), 'a2', 'b2', 'WARN', 'svc2', concat('q-', toString(number)), map('k', 'v'), map() FROM numbers(2)")
        ch(f"INSERT INTO krateo_audit SELECT ({H(2)}) + toIntervalMinute(number) + toIntervalMillisecond(123), '', '', 'ERROR', 'svc', concat('r-', toString(number)), map('é', 'ü'), map('b', '2', 'a', '1') FROM numbers(2)")
        time.sleep(1.1)
        seal(end="now64(9)")
        if not planted(8, 8, "all rows reached the copy through the view"):
            return
        r = run_compare()
        if int(f(r, "hours_compared") or 0) < 2:
            check(False, "(setup) NOT JUDGED unless the hours of the rows were compared (at least two closed hours)", (r["status"], r["attrs"]))
            return
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "rows_missing_in_source") == "0" and f(r, "rows_only_in_source") == "0" and f(r, "rows_different") == "0" and f(r, "rows_source") == "8",
              "rows inserted through the view with other time precisions, an unsorted map, an empty map and non-ASCII text: the stored hash equals the hash the compare computes (ok, 8 rows)", (r["rc"], r["status"], r["attrs"]))
        ch("ALTER TABLE krateo_audit UPDATE Body = 'changed' WHERE Body = 'q-1' SETTINGS mutations_sync = 2")
        r = run_compare()
        check(r["status"] == "compare_mismatch" and f(r, "rows_different") == "1", "CONTROL one changed row among them is one row different", (r["status"], r["attrs"]))

    @scenario
    def recheck():
        # a difference that is gone when the hours are read again is not a difference (a block inserted between the two reads of the two tables)
        base()
        put("flight", H(3), n=1, copy=True, source=False)      # the copy has the row; the source's insert is "still in flight"
        if not planted(9, 10, "the copy row is in the copy and not in the source"):
            return
        p = run_compare(recheck=30, popen=True)
        time.sleep(12)
        ch("INSERT INTO krateo_audit SELECT Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes FROM krateo_audit_worm WHERE Body = 'flight-0'")
        # what the second read will see, read back at once: the row is in the source now, once, and hashes as the copy's row does; nothing else changed
        same = ch(f"SELECT (SELECT {ROWHASH} FROM krateo_audit WHERE Body = 'flight-0') = (SELECT row_hash FROM krateo_audit_worm WHERE Body = 'flight-0')")
        counts = (count("krateo_audit"), count("krateo_audit_worm"))
        check(same == "1" and counts == ("10", "10"), "(setup) NOT JUDGED unless the healed source row hashes as the copy row and both tables hold 10 rows, each row once", (same, counts))
        out, err = p.communicate(timeout=120)
        r = parse(p.returncode, out, err)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "hours_rechecked_equal") == "1", "a difference that is gone at the second read is not called: ok, hours_rechecked_equal 1", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def nothing_closed():
        fresh()
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "compare_nothing_to_compare" and f(r, "hours_compared") == "0", "no seal and no row: compare_nothing_to_compare, never ok", (r["rc"], r["status"], r["attrs"]))
        seal()
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "compare_nothing_to_compare", "a seal and no copy row: compare_nothing_to_compare", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def not_permitted():
        base()
        r = run_compare(user="nograntseal", pw="nogseal")
        check(r["rc"] == 1 and r["status"] == "compare_not_permitted" and f(r, "table") == "krateo_audit_seal", "a login that may not read the seal table: compare_not_permitted, naming it", (r["rc"], r["status"], r["attrs"], r["all"][-300:]))
        r = run_compare(user="nograntworm", pw="nogworm")
        check(r["rc"] == 1 and r["status"] == "compare_not_permitted" and f(r, "table") == "krateo_audit_worm", "a login that may not read the copy: compare_not_permitted, naming it", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def login():
        # the login is optional in the pod: until it exists the run says so and compares nothing; a login the server refuses is another status text; a server that cannot be reached is store_unreachable
        base()
        for what, kw in (("no login set (the Secret is not there)", dict(login=False)), ("an empty user and an empty password", dict(user="", pw="")),
                         ("a user and an empty password", dict(user="audit_comparer", pw="")), ("no login set and no server to ask", dict(login=False, host="no-such-host.invalid"))):
            r = run_compare(**kw)
            check(r["rc"] == 0 and r["status"] == "compare_not_permitted" and (r["verdict"] or {}).get("body") == "the comparer login is not set up yet; nothing was compared" and r["attrs"].get("krateo.audit.store.error") == "no login" and f(r, "mode") == "fast",
                  f"{what}: one line, compare_not_permitted, 'the comparer login is not set up yet; nothing was compared', exit 0, in the fast run's mode", (r["rc"], r["status"], r["verdict"] and r["verdict"].get("body"), r["attrs"]))
            check(len(r["lines"]) == 1 and not f(r, "hours_compared"), f"{what}: it compared nothing and said it once", r["attrs"])
        r = run_compare(user="audit_comparer", pw="wrong")
        check(r["rc"] == 1 and r["status"] == "compare_not_permitted" and (r["verdict"] or {}).get("body") == "the comparer login was refused; nothing was compared" and f(r, "code") == "516" and r["attrs"].get("krateo.audit.store.error") == "login refused",
              "a login the server refuses: compare_not_permitted with the text 'the comparer login was refused; nothing was compared' (code 516, error 'login refused'), exit 1", (r["rc"], r["status"], r["verdict"] and r["verdict"].get("body"), r["attrs"]))
        r = run_compare(user="nobody", pw="x")
        check(r["rc"] == 1 and r["status"] == "compare_not_permitted" and (r["verdict"] or {}).get("body") == "the comparer login was refused; nothing was compared", "a user the server does not know: refused too", (r["rc"], r["status"], r["attrs"]))
        r = run_compare(host="no-such-host.invalid")
        check(r["rc"] == 1 and r["status"] == "store_unreachable", "a server that cannot be reached stays store_unreachable", (r["rc"], r["status"], r["attrs"]))
        r = run_compare()
        check(r["rc"] == 0 and r["status"] == "ok", "CONTROL the right login afterwards: ok again (the Alert's all-clear)", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def time_zone():
        # Rows at absolute instants around midnight UTC, midnight in Rome, and the two clock changes of Europe/Rome (the last Sunday of March and of October, 01:00 UTC): the hours and
        # the days are cut on the epoch, and the hash holds the time as text in the server's zone, so the same results must come out on a server on UTC and on one that is not. In
        # Rome the hour after the autumn change exists twice (the two instants below have the same text) and the hour after the spring change not at all.
        today = datetime.datetime.now(datetime.timezone.utc).date()

        def last_sunday(y, m):
            d = datetime.date(y, m, 31)
            while d.weekday() != 6:
                d -= datetime.timedelta(days=1)
            return d

        def change(m):
            d = last_sunday(today.year, m)
            return d if d + datetime.timedelta(days=2) < today else last_sunday(today.year - 1, m)

        oct_d, mar_d = change(10), change(3)
        first = min(oct_d, mar_d)

        def at(d, days, hhmm):
            return (d + datetime.timedelta(days=days)).isoformat() + " " + hhmm + ":00"

        spots = [(-1, "22:30"), (-1, "23:30"), (0, "00:30"), (0, "01:30"), (0, "02:30"), (0, "22:30"), (0, "23:30"), (1, "00:30")]
        T = lambda iso: f"toDateTime64('{iso}', 9, 'UTC')"  # noqa: E731
        PAIR = ("00", "01")   # the two instants that have one text in Rome after the autumn change; made with the same body, trace and span

        def row(iso, body, copy=True, source=True, ingest=None):
            ch(f"INSERT INTO krateo_audit SELECT {T(iso)}, 'aaaaaaaaaaaaaaaa', 'bbbbbbbbbbbbbbbb', 'INFO', 'svc', '{body}', map('a', '1'), map('b', '2')")
            if copy:
                ch(f"INSERT INTO krateo_audit_worm SELECT {ingest or T(at(first, -3, '00:00'))}, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, {ROWHASH} "
                   f"FROM krateo_audit WHERE Timestamp = {T(iso)} AND Body = '{body}'")
            if not source:
                ch(f"ALTER TABLE krateo_audit DELETE WHERE Timestamp = {T(iso)} AND Body = '{body}' SETTINGS mutations_sync = 2")

        fresh()
        n = 0
        for ev, d in (("oct", oct_d), ("mar", mar_d)):
            for days, hhmm in spots:
                same = ev == "oct" and days == 0 and hhmm[:2] in PAIR
                row(at(d, days, hhmm), "rep" if same else f"{ev}-{n}")
                n += 1
        seal(start=T(at(first, -5, "00:00")))
        check(count("krateo_audit") == "16" and count("krateo_audit_worm") == "16", "(setup) NOT JUDGED unless both tables hold the 16 rows", (count("krateo_audit"), count("krateo_audit_worm")))
        ret_all, ret_oct = (today - first).days + 6, (today - oct_d).days + 6
        r = run_compare(mode="full", retention=ret_all, margin=0)
        check(r["rc"] == 0 and r["status"] == "ok" and f(r, "hours_compared") == "16" and f(r, "rows_source") == "16" and f(r, "rows_copy") == "16" and f(r, "days_checked") == "6"
              and all(f(r, k) == "0" for k in ("rows_missing_in_source", "rows_only_in_source", "rows_different", "rows_duplicates")) and f(r, "column_types_differ") == "none",
              f"{TZ}: rows around both midnights and both clock changes: ok, 16 hours, 6 days, nothing different (the full run)", (r["rc"], r["status"], r["attrs"]))
        # a change of one of the two rows that have one text in Rome: found, as on UTC
        ch(f"ALTER TABLE krateo_audit UPDATE Body = 'rep-changed' WHERE Timestamp = {T(at(oct_d, 0, '01:30'))} SETTINGS mutations_sync = 2")
        r = run_compare(mode="full", retention=ret_oct, margin=0)
        check(r["status"] == "compare_mismatch" and f(r, "rows_different") == "1" and f(r, "rows_missing_in_source") == "0" and f(r, "rows_only_in_source") == "0",
              f"{TZ}: the second row of the repeated hour changed: found as one different row", (r["rc"], r["status"], r["attrs"]))
        ch(f"ALTER TABLE krateo_audit UPDATE Body = 'rep' WHERE Timestamp = {T(at(oct_d, 0, '01:30'))} SETTINGS mutations_sync = 2")
        r = run_compare(mode="full", retention=ret_oct, margin=0)
        check(r["status"] == "ok" and f(r, "hours_compared") == "8", f"{TZ}: put back: ok again (the Oct rows only)", (r["rc"], r["status"], r["attrs"]))
        # a row that moved by one hour inside the repeated hour: out of one hour of the copy, into another of the source
        ch(f"ALTER TABLE krateo_audit DELETE WHERE Timestamp = {T(at(oct_d, 0, '00:30'))} SETTINGS mutations_sync = 2")
        row(at(oct_d, 0, "01:30"), "rep", copy=False)
        r = run_compare(mode="full", retention=ret_oct, margin=0)
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1", f"{TZ}: a row moved one hour (the text of its time the same in Rome): found, missing from the hour it left", (r["rc"], r["status"], r["attrs"]))

    @scenario
    def slices():
        # the night run takes the days whose number leaves the same remainder: a change on that day is found, one on another day is not, and the line says which slice it was.
        # The clock of the script is set: midnight cannot fall between two of its runs, and the moments around UTC midnight, when the day in Rome is already the next one, run every time.
        path, clock = tmp / "scripts" / "compare.sh", "toUnixTimestamp(now())"
        script = path.read_text()
        n = script.count(clock)
        check(n == 1, "(setup) NOT JUDGED unless the script reads the clock in exactly one place", n)
        if n != 1:
            return
        now = int(ch("SELECT toUnixTimestamp(now())"))
        last = lambda h, m, sec: now - (now - (h * 3600 + m * 60 + sec)) % 86400      # the newest moment with this time of day, in UTC
        try:
            for name, t in (("now", now), ("23:00:52 UTC", last(23, 0, 52)), ("23:30:00 UTC", last(23, 30, 0)), ("23:59:59 UTC", last(23, 59, 59)), ("00:00:01 UTC", last(0, 0, 1))):
                path.write_text(script.replace(clock, str(t)))
                slices_at(name, t)
        finally:
            path.write_text(script)

    def slices_at(name, t):
        fresh(t)
        for k in (3, 4, 5):
            put(f"d{k}", DAY(k), n=2)
        seal()
        today = t // 86400
        days = ch("SELECT arrayStringConcat(arraySort(groupUniqArray(toString(intDiv(toUnixTimestamp(Timestamp), 86400)))), ' ') FROM krateo_audit")
        want = " ".join(str(today - k) for k in (5, 4, 3))
        check(days == want, f"(setup) {name}: NOT JUDGED unless the rows are 3, 4 and 5 UTC days old", (days, want))
        if days != want:
            return
        r0 = run_compare(mode="night", cycle=3)
        check(r0["status"] == "ok" and f(r0, "slice") == f"{today % 3}/3", f"{name}: the night run says which slice it covered, the one of the UTC day", (r0["status"], r0["attrs"]))
        if r0["status"] != "ok":
            return
        mine = next(k for k in (3, 4, 5) if (today - k) % 3 == today % 3)
        other = next(k for k in (3, 4, 5) if (today - k) % 3 != today % 3)
        remove(f"Body = 'd{other}-0'")
        r = run_compare(mode="night", cycle=3)
        check(r["status"] == "ok", f"{name}: a deleted row on a day that is not in today's slice is not looked at (the night run)", (r["status"], r["attrs"]))
        r = run_compare(mode="fast")
        check(r["status"] == "ok" and f(r, "hours_compared") in ("0", None) or r["status"] == "compare_nothing_to_compare", f"{name}: and the fast run (the newest two days) does not look at it either", (r["status"], r["attrs"]))
        remove(f"Body = 'd{mine}-0'")
        r = run_compare(mode="night", cycle=3)
        day = datetime.datetime.fromtimestamp((today - mine) * 86400, datetime.timezone.utc).strftime("%Y-%m-%dT05:00:00Z")
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "1" and f(r, "first_bad_hour") == day, f"{name}: a deleted row on a day in today's slice is found by the night run, on that day", (r["status"], f(r, "first_bad_hour"), day))
        # CONTROL: with a cycle of 1 every day is in the slice
        r = run_compare(mode="night", cycle=1)
        check(r["status"] == "compare_mismatch" and f(r, "rows_missing_in_source") == "2", f"{name}: CONTROL a cycle of 1 compares every older day: both deletions", (r["status"], r["attrs"]))

    # mutant name: (what is broken, [(old, new)] in compare.sh, [scenarios that cover it], a substring of the check that must go red)
    MUTANTS = {
        "refused-is-unreachable": ("a refused login (code 516) is told as store_unreachable", [("grep -q -E 'Code: 516|AUTHENTICATION_FAILED'", "grep -q -E 'NO-SUCH-TEXT'")], ["login"], "the comparer login was refused"),
        "no-login-asks-anyway": ("a missing login is not looked for before the database is asked", [("if [ -z \"${CLICKHOUSE_USER:-}\" ] || [ -z \"${CLICKHOUSE_PASSWORD:-}\" ]; then", "if false; then")], ["login"], "the comparer login is not set up yet"),
        "count-only": ("the hour's sums are not compared, only its count", [(" AND s.a = c.a AND s.b = c.b", "")], ["changed_row"], "one changed row"),
        "changed-is-two": ("a changed row is not paired: it counts as one missing and one only", [("d = $5; if (d > $3) d = $3; if (d > $4) d = $4;", "d = 0;")], ["changed_row"], "one row different"),
        "unsealed-hour-skipped": ("an hour with a copy row that is not sealed is left out whole", [("{ un++; print $1 \"\\t1\" > out; next }", "{ un++; next }")], ["sealed_missing_in_late_hour"], "a sealed row missing"),
        "unsealed-counted": ("a copy row that is not sealed is counted like a sealed one", [("[ \"$PART\" != \"1\" ] || CP=", "CP=\"\"; [ -z \"$PART\" ] || CPX=")], ["unsealed_copy_row"], "an unsealed copy row"),
        "types-not-compared": ("the types of the hashed columns are not compared", [("WHERE s.t != c.t ORDER BY name FORMAT TSV", "WHERE 0 ORDER BY name FORMAT TSV")], ["column_types"], "the line names the column whose type differs"),
        "full-is-a-slice": ("the full run takes one slice of the days, as the night run", [("elif [ \"$MODE\" = \"full\" ]; then", "elif false; then")], ["full_run"], "a deleted row on every day"),
        "no-recheck": ("the hours that differ are not read again", [("awk -F'\\t' 'NR == FNR { a[$1] = $2; next } ($1 in a) { print $1 \"\\t\" a[$1] }' \"$W/cmp.diff2\" \"$W/cmp.diff1\" > \"$W/cmp.diff\"", "cp \"$W/cmp.diff1\" \"$W/cmp.diff\"")], ["recheck"], "gone at the second read"),
        "no-ttl-floor": ("the source's own retention is not taken into account", [("F_TTL=$(( (NOW - (SRCRET - 2) * 86400 + 3599) / 3600 * 3600 ))", "F_TTL=0")], ["source_ttl"], "retention would have dropped"),
        "acks-without-caps": ("an acknowledged period hides everything in it, whatever its numbers", [("if (g && sm[g] <= gm[g] && so[g] <= go[g] && sd[g] <= gd[g])", "if (g)")], ["acknowledged"], "more than the acknowledged number"),
        "copy-first": ("the copy's first hour is compared too", [("F_COPY=$(( TFIRST / 3600 * 3600 + 3600 ))", "F_COPY=0")], ["before_the_copy"], "rows from before the copy began"),
        "all-days": ("the night run takes every day, not today's slice", [("if [ $(( D % CYCLE )) -eq \"$K\" ]; then", "if true; then")], ["slices"], "not in today's slice"),
        "local-day": ("today's slice is the one of a clock an hour ahead of UTC", [("K=$(( (NOW / 86400) % CYCLE ))", "K=$(( ((NOW + 3600) / 86400) % CYCLE ))")], ["slices"], "the one of the UTC day"),
        "duplicates-are-differences": ("a row present a different number of times is a difference", [("rm += MI[j]; ro += ON[j]; rd += DI[j]", "rm += MI[j] + DU[j]; ro += ON[j]; rd += DI[j]")], ["duplicates"], "counted as a duplicate"),
    }

    if not set(ONLY) <= set(S):
        raise SystemExit(f"COMPARE_ONLY names a scenario that does not exist: {ONLY} (there are {', '.join(S)})")
    # ---------------------------------------------------------------------------------------------------------------------------------------------
    try:
        images.pull_images([SERVER, CLIENT])
        sh("docker", "network", "create", net)
        sh("docker", "run", "-d", "--name", srv, "--network", net, "-e", f"TZ={TZ}", "-v", f"{tmp}/users.yaml:/etc/clickhouse-server/users.d/t.yaml:ro", SERVER)
        for _ in range(90):
            if ch("SELECT 1") == "1":
                break
            time.sleep(1)
        check(ch("SELECT timezone()") == TZ, f"the server runs in the time zone asked for ({TZ})", ch("SELECT timezone()"))
        print(f"server {SERVER} in {TZ}, client {CLIENT}")
        for u, pw in users.items():
            check(ch("SELECT currentUser()", u, pw) == u, f"{u} logs in", ch("SELECT currentUser()", u, pw))
        for name, fn in S.items():
            if ONLY and name not in ONLY:
                continue
            print(f"\n== {name} ==", flush=True)
            fn()
        if not os.environ.get("COMPARE_NO_MUTANTS"):
            for mname, (what, subs, scs, named) in MUTANTS.items():
                if ONLY and not any(s in ONLY for s in scs):
                    continue
                print(f"\n== mutant {mname}: {what} ==", flush=True)
                text = pristine
                for old, new in subs:
                    n = text.count(old)
                    check(n == 1, f"mutant {mname}: the text to break occurs exactly once", n)
                    text = text.replace(old, new)
                (tmp / "scripts" / "compare.sh").write_text(text)
                mark = len(results)
                saved = fails
                QUIET = True
                for s in scs:
                    S[s]()
                QUIET = False
                red = [w for ok, w in results[mark:] if not ok]
                (tmp / "scripts" / "compare.sh").write_text(pristine)
                # the checks of the mutant's runs were counted as failures above; only the property check says whether the mutant was caught
                fails = saved
                check(any(named in w for w in red), f"mutant {mname} is caught: a check named '{named}' went red", red)
    finally:
        sh("docker", "rm", "-f", srv, check=False)
        sh("docker", "network", "rm", net, check=False)

print(f"\n{fails} failed")
sys.exit(1 if fails else 0)
