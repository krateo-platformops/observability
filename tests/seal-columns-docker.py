#!/usr/bin/env python3
"""The seal table can take four more columns (0.1.140): the schema Job adds them to a table that krateo-audit-worm made, on the pinned ClickHouse.

The server has this checkout's rendered users and schema. The seal table and the sealed copy are made and written only by krateo-audit-worm's own Jobs: its scripts, taken from
the TAG of each version, run in a container of their own like the chart's pod (charts/krateo-audit-worm/tests/seal-race-podargs.py), as audit_sealer and audit_verifier. This test
writes test records into krateo_audit only, as the collectors' login. It reads the seal table as audit_verifier.

For the versions 0.2.11, 0.2.3 and 0.2.8, each on a new server:
  1  the schema Job before krateo-audit-worm: exit 0, the step says `not yet`, no ALTER of the seal table
  2  the version's seal Job makes the tables; three records; its seal and verify Jobs: ok, 2 seals. The table has 8 columns (0.2.11: 12)
  3  what is there is written down: the seals in the 8 columns, the columns' names and types, the engine with its settings
  4  control first: the schema Job without the step leaves 8 columns. Then the schema Job: one ALTER, as chart_ddl with the shared query id; 12 columns, the same as in a table that
     0.2.11 made; the seals, the engine and the parts are as before, the old seals read the defaults. A second Job changes nothing. (0.2.11: no ALTER at all)
  5  three more records, the version's seal and verify: ok, 3 seals, the new one with the defaults
  6  0.2.11 on a table that 0.2.3 or 0.2.8 made: verify ok before its first seal, then a seal, ok, 4 seals; then that version again: ok, 5 seals
  7  the way back: the schema and the users of krateo-observability 0.1.139: exit 0, only that version's page view is put back, 12 columns; the version's seal and verify: ok
Then:
  8  at the same time: the schema Job on a table with 8 columns while a seal Job runs, SEAL_COLUMNS_ROUNDS times (20), each on a new server. The two starts are moved until they meet.
Controls, each on a server of its own:
  without-right   chart_ddl without the new right: the Job is red and names the right, also when the table is not there yet; no ALTER is sent
  three-columns   a statement with three of the four columns: the Job is red, and 0.2.11's seal Job refuses with `seal_columns`
The parts that ran are counted against this plan; one that did not run is red. SCHEMA_REPLICATED=1 makes `default` a Replicated database first, as on a cluster.

Needs docker, helm with the chart's subchart vendored under charts/, PyYAML, git with the tags krateo-audit-worm-0.2.3, -0.2.8 and -0.2.11 and krateo-observability-0.1.139
(SEAL_COLUMNS_BEFORE names another commit for the last one).
Run: python3 tests/seal-columns-docker.py [repo-root]
     --self-test   the helpers' own controls (no docker, no helm, no git)
Exit 0 = every check passed and every part ran, 1 = not."""
import contextlib
import copy
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

spec = importlib.util.spec_from_file_location("audit_page_table", HERE / "audit-page-table-docker.py")
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
check, info = P.check, P.info

SEAL = "krateo_audit_seal"
STEP = f"columns-{SEAL}"
FIRST = ["seal_seq", "window_start", "window_end", "row_count", "segment_hash", "prev_seal_hash", "seal_hash", "sealed_at"]
MORE = ["seal_form", "newest_ns", "period_days", "earlier"]
DEFAULTS = "1\t0\t0\t[]"
NEWEST, OLDER = "0.2.11", ("0.2.3", "0.2.8")
RIGHT = re.compile(r",\s*ALTER ADD COLUMN\(earlier, newest_ns, period_days, seal_form\) ON default\.krateo_audit_seal")
FOURTH = ",\n    ADD COLUMN IF NOT EXISTS earlier Array(Tuple(UInt64, Int64)) DEFAULT []"
REPLICATED = bool(os.environ.get("SCHEMA_REPLICATED"))
ROUNDS = int(os.environ.get("SEAL_COLUMNS_ROUNDS") or 20)
PLAN = [f"{NEWEST} part {p}" for p in (1, 2, 3, 4, 5, 7)] + [f"{v} part {p}" for v in OLDER for p in range(1, 8)] + ["part 8", "without-right", "three-columns"]
ran = []
JOBS = {}        # version: {"scripts": folder, "seal"/"verify": (docker arguments, environment, image)}
REFERENCE = []   # the 12 columns of a table that 0.2.11 made


# --- small things without a server --------------------------------------------------------------------------------------

def without_step(cm):
    data = {k: v for k, v in cm["data"].items() if not re.match(rf"\d+-{STEP}\.", k)}
    assert len(data) < len(cm["data"]), "the step is not in the ConfigMap"
    return dict(cm, data=data)


def with_three(cm):
    key = next(k for k in cm["data"] if re.fullmatch(rf"\d+-{STEP}\.sql", k))
    assert cm["data"][key].count(FOURTH) == 1, "the fourth column is not where the control expects it"
    return dict(cm, data={**cm["data"], key: cm["data"][key].replace(FOURTH, "")})


def without_right(chc):
    chc = copy.deepcopy(chc)
    item = chc["spec"]["settings"]["extraUsersConfig"]["users"]["chart_ddl"]["grants"][0]
    item["query"], n = RIGHT.subn("", item["query"])
    assert n == 1, "chart_ddl's right on the seal table is not where the control expects it"
    return chc


def verdict(out):
    """(status, checked seals) of the last line a verify Job wrote; (None, None) without one."""
    got = (None, None)
    for line in out.splitlines():
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                a = json.loads(line).get("attributes") or {}
                if a.get("event.name") == "krateo.audit.integrity" and "krateo.audit.checked_seals" in a:
                    got = (a.get("krateo.audit.status"), a["krateo.audit.checked_seals"])
    return got


def missing(plan, done):
    return [p for p in plan if done.count(p) != 1] + sorted(set(done) - set(plan))


def self_test():
    bad = 0

    def t(ok, what):
        nonlocal bad
        bad += not ok
        print(("ok   " if ok else "FAIL ") + what)
    sql = "ALTER TABLE default.krateo_audit_seal\n    ADD COLUMN IF NOT EXISTS period_days UInt32 DEFAULT 0" + FOURTH
    cm = {"data": {f"006-{STEP}.sql": sql, f"006-{STEP}.right": "x", "007-other.sql": "y"}}
    t(set(without_step(cm)["data"]) == {"007-other.sql"}, "the control without the step leaves the other steps")
    t(with_three(cm)["data"][f"006-{STEP}.sql"].endswith("period_days UInt32 DEFAULT 0") and cm["data"][f"006-{STEP}.sql"] == sql, "the control with three columns takes out the fourth only")
    grant = "GRANT SHOW TABLES ON default.a,\n ALTER ADD COLUMN(earlier, newest_ns, period_days, seal_form) ON default.krateo_audit_seal"
    chc = {"spec": {"settings": {"extraUsersConfig": {"users": {"chart_ddl": {"grants": [{"query": grant}]}}}}}}
    t(without_right(chc)["spec"]["settings"]["extraUsersConfig"]["users"]["chart_ddl"]["grants"][0]["query"] == "GRANT SHOW TABLES ON default.a", "the control without the right takes out that right only")
    line = lambda s, n: json.dumps({"attributes": {"event.name": "krateo.audit.integrity", "krateo.audit.status": s, "krateo.audit.checked_seals": n}})
    t(verdict("text\n" + line("ok", "1") + "\n{broken\n" + line("stale", "2")) == ("stale", "2"), "the last line of a verify Job counts")
    t(verdict('no line\n{"attributes": {"event.name": "krateo.audit.integrity", "krateo.audit.status": "store_unreachable"}}') == (None, None), "a line without a number of seals is no verdict")
    t(missing(["a", "b"], ["a", "b"]) == [] and missing(["a", "b"], ["a"]) == ["b"] and missing(["a"], ["a", "a"]) == ["a"] and missing(["a"], ["a", "c"]) == ["c"], "a part that did not run, ran twice or is not in the plan is named")
    t(len(PLAN) == len(set(PLAN)) == 23, f"the plan has 23 parts ({len(PLAN)})")
    return 1 if bad else 0


# --- the Jobs of krateo-audit-worm ----------------------------------------------------------------------------------------

def unpack(root, ref, chart, into):
    a = subprocess.run(["git", "-C", str(root), "archive", ref, chart], capture_output=True)
    if a.returncode:
        raise SystemExit(f"FAIL git has no {ref} with {chart}: {a.stderr.decode()[:300]}")
    into.mkdir(parents=True)
    subprocess.run(["tar", "-x", "-C", str(into)], input=a.stdout, check=True)
    return into / chart


def load_jobs(root, work):
    images = set()
    for v in (NEWEST, *OLDER):
        chart = unpack(root, f"krateo-audit-worm-{v}", "charts/krateo-audit-worm", work / v)
        out = subprocess.run(["helm", "template", "t", str(chart), "--set", "seal.lagSeconds=0"], capture_output=True, text=True, check=True).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        scripts = work / f"{v}-scripts"
        scripts.mkdir()
        for d in docs:
            if d["kind"] == "ConfigMap" and "seal.sh" in (d.get("data") or {}):
                for name, body in d["data"].items():
                    (scripts / name).write_text(body)
                    (scripts / name).chmod(0o644)
        scripts.chmod(0o755)
        JOBS[v] = {"scripts": scripts}
        for kind in ("seal", "verify"):
            args = subprocess.run([sys.executable, str(root / "charts/krateo-audit-worm/tests/seal-race-podargs.py"), str(chart), kind], capture_output=True, text=True, check=True).stdout
            job = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith(f"-{kind}"))
            pod = job["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            c = next(x for x in pod.get("initContainers", []) + pod["containers"] if x["name"] == kind)
            env = {e["name"]: str(e["value"]) for e in c["env"] if "value" in e and not e["name"].startswith("CH_") or e["name"] in ("CH_DB", "CH_CONNECT_TIMEOUT", "CH_QUERY_TIMEOUT")}
            JOBS[v][kind] = (shlex.split(args), env, c["image"])
            images.add(c["image"])
        env = JOBS[v]["seal"][1]
        check(env.get("SEAL_PERIOD_DAYS", "0") == "0" and env.get("CP_ENABLED") == "0" and env.get("LAG_SECONDS") == "0" and (scripts / "seal.sh").exists() and (scripts / "verify.sh").exists(),
              f"(setup) krateo-audit-worm {v}: its scripts and its Jobs' settings are the tag's, the seals stay as they are (periodDays 0)")
    subprocess.run([sys.executable, str(root / "charts/krateo-audit-worm/tests/images.py"), "pull", *sorted(images)], check=True)


def job(srv, v, kind):
    """One run of the version's seal or verify Job, in a container of its own. (exit code, output)"""
    args, env, image = JOBS[v][kind]
    user = {"seal": "audit_sealer", "verify": "audit_verifier"}[kind]
    host = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", srv.name], capture_output=True, text=True, check=True).stdout.strip()
    env = {**env, "CH_HOST": host, "CH_PORT": "9000", "CLICKHOUSE_USER": user, "CLICKHOUSE_PASSWORD": srv.pws[user]}
    p = subprocess.run(["docker", "run", "--rm", "--name", f"{srv.name}-{kind}", *args, "-v", f"{JOBS[v]['scripts']}:/scripts:ro", *[x for k, w in env.items() for x in ("-e", f"{k}={w}")],
                        "--entrypoint", "sh", image, f"/scripts/{kind}.sh"], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def tail(out):
    return " | ".join(out.strip().splitlines()[-4:])[:600]


def seal(srv, v, label):
    rc, out = job(srv, v, "seal")
    return check(rc == 0, f"{label}: {v}'s seal Job exits 0{'' if rc == 0 else f' (exit {rc}: {tail(out)})'}")


def verify(srv, v, seals, label):
    rc, out = job(srv, v, "verify")
    got = verdict(out)
    good = rc == 0 and got == ("ok", str(seals))
    return check(good, f"{label}: {v}'s verify Job says ok over {seals} seals{'' if good else f' (exit {rc}, {got}: {tail(out)})'}")


def records(srv, count, label):
    """Test records for krateo_audit, written with the collectors' login."""
    now = srv.s("SELECT toString(now64(9))")
    rows = [json.dumps({"Timestamp": now, "SeverityText": "INFO", "ServiceName": "made-up", "Body": f"made-up record {label} {i}", "LogAttributes": {"krateo.action": "made-up"}}) for i in range(count)]
    ok, out = srv.cli("INSERT INTO default.krateo_audit FORMAT JSONEachRow", "otel_writer", "\n".join(rows) + "\n")
    time.sleep(1.1)
    return check(ok, f"{label}: {count} test records are in krateo_audit{'' if ok else ': ' + out}")


# --- what the server says about the seal table ------------------------------------------------------------------------------

def columns(srv):
    return srv.s(f"SELECT concat(name, '|', type, '|', default_kind, '|', default_expression, '|') FROM system.columns WHERE database = 'default' AND table = '{SEAL}' ORDER BY position").splitlines()


def names(srv):
    return [c.split("|")[0] for c in columns(srv)]


def engine(srv):
    return srv.s(f"SELECT engine_full FROM system.tables WHERE database = 'default' AND name = '{SEAL}'")


def seals(srv, what, where="1"):
    return srv.s(f"SELECT {', '.join(what)} FROM default.{SEAL} WHERE {where} ORDER BY seal_seq FORMAT TSV", "audit_verifier")


def alters(srv, since):
    """Every ALTER of the seal table that reached the server, whoever sent it: ['user query-id', ...]"""
    srv.s("SYSTEM FLUSH LOGS")
    out = srv.s("SELECT concat(user, ' ', query_id) FROM system.query_log WHERE is_initial_query AND type IN ('QueryStart', 'ExceptionBeforeStart') AND query_kind = 'Alter' "
                f"AND position(query, '{SEAL}') > 0 AND event_time_microseconds >= toDateTime64('{since}', 6) ORDER BY event_time_microseconds")
    return out.splitlines()


def step_lines(log):
    return [line for line in log.splitlines() if STEP in line]


def last(log):
    return (log.strip().splitlines() or [""])[-1][:300]


@contextlib.contextmanager
def server(B, chc):
    srv, (work, usersd, envfile) = B.start(chc)
    try:
        if not srv.ready():
            raise RuntimeError("ClickHouse does not answer")
        if REPLICATED:
            P.make_replicated(srv)
        srv.usersd = usersd
        yield srv
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", srv.name], capture_output=True)
        for f in (usersd, envfile):
            os.unlink(f)
        os.rmdir(work)


# --- the parts ----------------------------------------------------------------------------------------------------------------

def one_version(B, v, new, old):
    """Parts 1 to 7 for a seal table that version v made."""
    chc, cm = new
    was = 12 if v == NEWEST else 8
    done = lambda p: ran.append(f"{v} part {p}")
    with server(B, chc) as srv:
        start = P.mark(srv)
        srv.load_schema(cm)
        rc, log = srv.apply()
        check(rc == 0 and any(": not yet" in x for x in step_lines(log)) and alters(srv, start) == [] and names(srv) == [],
              f"{v} 1: before krateo-audit-worm the schema Job exits 0, the step says `not yet` and sends no ALTER (rc {rc}, {step_lines(log)}, {last(log)})")
        done(1)

        seal(srv, v, f"{v} 2, the first seal")
        records(srv, 3, f"{v} 2")
        seal(srv, v, f"{v} 2")
        verify(srv, v, 2, f"{v} 2")
        check(names(srv) == FIRST + (MORE if was == 12 else []), f"{v} 2: the table has {was} columns ({len(names(srv))})")
        done(2)

        before, eng, cols = seals(srv, FIRST), engine(srv), columns(srv)
        sha = hashlib.sha256(before.encode()).hexdigest()
        check(len(before.splitlines()) == 2 and "non_replicated_deduplication_window = 1000" in eng, f"{v} 3: two seals are written down (SHA-256 {sha[:16]}), the engine is {eng[:120]}")
        if v == NEWEST:
            REFERENCE[:] = cols
        done(3)

        if v != NEWEST:
            srv.load_schema(without_step(cm))
            rc, log = srv.apply()
            check(rc == 0 and names(srv) == FIRST, f"{v} 4, control: without the step the Job leaves the table with 8 columns (rc {rc}, {len(names(srv))})")
            srv.load_schema(cm)
        since = P.mark(srv)
        rc, log = srv.apply()
        sent = alters(srv, since)
        if v == NEWEST:
            check(rc == 0 and sent == [] and step_lines(log) == [], f"{v} 4: a table with 12 columns is in place: no ALTER, no line (rc {rc}, {sent}, {step_lines(log)})")
        else:
            check(rc == 0 and any(x.endswith(": applied") for x in step_lines(log)), f"{v} 4: the schema Job exits 0 and says `applied` (rc {rc}, {step_lines(log)})")
            check(sent == [f"chart_ddl {P.SCHEMA_ID}"], f"{v} 4: one ALTER of the seal table, as chart_ddl with the shared query id ({sent})")
        check(names(srv) == FIRST + MORE and columns(srv)[:8] == cols[:8] and len(REFERENCE) == 12 and columns(srv) == REFERENCE,
              f"{v} 4: 12 columns, names, types and defaults as in a table that {NEWEST} made ({columns(srv)[8:]})")
        after = seals(srv, FIRST)
        check(after == before, f"{v} 4: the seals are the same in the 8 columns (SHA-256 {hashlib.sha256(after.encode()).hexdigest()[:16]})")
        check(engine(srv) == eng, f"{v} 4: the engine and its settings are the same ({engine(srv)[:120]})")
        check(srv.s(f"SELECT count() FROM system.mutations WHERE database = 'default' AND table = '{SEAL}'") == "0", f"{v} 4: no part was rewritten: no mutation of the table")
        check(seals(srv, MORE).splitlines() == [DEFAULTS] * 2, f"{v} 4: the old seals read the defaults ({seals(srv, MORE).splitlines()})")
        since = P.mark(srv)
        rc, log = srv.apply()
        P.no_ddl(srv, since, rc, f"{v} 4: a second Job finds the columns in place and changes nothing")
        check(step_lines(log) == [] and alters(srv, since) == [], f"{v} 4: the second Job has no line about the step ({step_lines(log)})")
        done(4)

        records(srv, 3, f"{v} 5")
        seal(srv, v, f"{v} 5")
        verify(srv, v, 3, f"{v} 5")
        check(seals(srv, MORE, "seal_seq = 3") == DEFAULTS, f"{v} 5: the new seal has the defaults ({seals(srv, MORE, 'seal_seq = 3')!r})")
        done(5)

        count = 3
        if v != NEWEST:
            verify(srv, NEWEST, 3, f"{v} 6, before {NEWEST}'s first seal")
            records(srv, 3, f"{v} 6")
            seal(srv, NEWEST, f"{v} 6")
            verify(srv, NEWEST, 4, f"{v} 6")
            seal(srv, v, f"{v} 6, {v} again")
            verify(srv, v, 5, f"{v} 6, {v} again")
            count = 5
            done(6)

        way_back(srv, v, old, count + 1)
        check(seals(srv, FIRST, "seal_seq <= 2") == before and seals(srv, MORE).splitlines() == [DEFAULTS] * (count + 1), f"{v} 7: the first two seals are still the same, and every seal has the defaults")
        done(7)


def way_back(srv, v, old, count):
    chc, cm = old
    with open(srv.usersd, "w") as f:     # the same file, so the container sees it; the variables with the passwords have the same names in both versions
        yaml.safe_dump(chc["spec"]["settings"]["extraUsersConfig"], f, sort_keys=True)
    up = srv.restart()
    right = srv.s(f"CHECK GRANT ALTER ADD COLUMN(seal_form) ON default.{SEAL}", "chart_ddl")
    check(up and right == "0", f"{v} 7: (setup) the server runs with the users of the version before: chart_ddl has no right on the seal table ({right})")
    srv.load_schema(cm)
    since = P.mark(srv)
    rc, log = srv.apply()
    # A version before 0.1.145 makes its own table of the Audit page and its views, as the login page_ddl (docs/audit-page-table.md, "The way back"): not this test's subject.
    srv.s("SYSTEM FLUSH LOGS")
    own = srv.s("SELECT count() FROM system.query_log WHERE user = 'chart_ddl' AND type = 'QueryFinish' AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') "
                f"AND event_time_microseconds >= toDateTime64('{since}', 6)")
    check(rc == 0 and own == "0", f"{v} 7: the schema Job of the version before changes nothing but the Audit page's own objects (rc {rc}, other DDL {own}, first statements: {P.ddl_what(srv, since) or 'none'})")
    again = P.mark(srv)
    rc, _ = srv.apply()
    P.no_ddl(srv, again, rc, f"{v} 7: its second run changes nothing")
    check(step_lines(log) == [] and names(srv) == FIRST + MORE, f"{v} 7: the 12 columns stay ({len(names(srv))})")
    records(srv, 3, f"{v} 7")
    seal(srv, v, f"{v} 7")
    verify(srv, v, count, f"{v} 7")


def at_the_same_time(B, new):
    """Part 8. `lead` is how many seconds the seal Job starts before the schema Job; each round moves it by what the last one missed."""
    chc, cm = new
    good = met = rounds = 0
    lead = 0.0
    for i in range(1, ROUNDS + 1):
        v = OLDER[i % 2]
        with server(B, chc) as srv:
            srv.load_schema(cm)
            ready = srv.apply()[0] == 0 and job(srv, v, "seal")[0] == 0 and names(srv) == FIRST
            ready = records(srv, 3, f"8, round {i}") and ready
            since, res = P.mark(srv), {}
            go = threading.Barrier(2)

            def schema():
                go.wait()
                time.sleep(max(0.0, lead))
                res["schema"] = srv.apply()

            def sealer():
                go.wait()
                time.sleep(max(0.0, -lead))
                res["seal"] = job(srv, v, "seal")
            threads = [threading.Thread(target=f) for f in (schema, sealer)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            sent = alters(srv, since)
            checked = verdict(job(srv, v, "verify")[1])
            rcs = {k: r[0] for k, r in res.items()}
            fine = ready and rcs == {"schema": 0, "seal": 0} and names(srv) == FIRST + MORE and checked == ("ok", "2") and len(sent) == 1 and seals(srv, MORE).splitlines() == [DEFAULTS] * 2
            # where the ALTER lies in the seal Job's time, in seconds from its middle, and half of that time
            where = srv.s("WITH (SELECT (min(query_start_time_microseconds), max(event_time_microseconds)) FROM system.query_log WHERE user = 'audit_sealer' AND is_initial_query AND "
                          f"event_time_microseconds >= toDateTime64('{since}', 6)) AS span SELECT toUnixTimestamp64Micro(min(query_start_time_microseconds)) / 1e6 - (toUnixTimestamp64Micro(span.1) + "
                          "toUnixTimestamp64Micro(span.2)) / 2e6, (toUnixTimestamp64Micro(span.2) - toUnixTimestamp64Micro(span.1)) / 2e6 FROM system.query_log WHERE user = 'chart_ddl' AND "
                          f"is_initial_query AND query_kind = 'Alter' AND position(query, '{SEAL}') > 0 AND event_time_microseconds >= toDateTime64('{since}', 6)")
            try:
                off, half = map(float, where.split("\t"))
            except ValueError:
                off, half = 0.0, -1.0
            inside = abs(off) <= half
            check(fine, f"8, round {i} ({v}): both Jobs exit 0, 12 columns, verify ok over 2 seals (ready {ready}, exits {rcs}, {len(sent)} ALTER, {checked}; the ALTER {off:+.2f} s from the middle of "
                        f"the seal Job's {2 * half:.2f} s)" + ("" if fine else f": {tail(res.get('seal', (0, ''))[1])} | {tail(res.get('schema', (0, ''))[1])}"))
            good, met, rounds = good + fine, met + inside, rounds + 1
            if half > 0 and abs(off) < 60:     # the next round aims at the next of five places in the seal Job's time
                lead = max(-20.0, min(20.0, lead + half * 0.35 * ((i + 1) % 5 - 2) - off))
    check(rounds == ROUNDS and good == rounds, f"8: {good} of {ROUNDS} rounds are good")
    check(met * 2 >= rounds > 0, f"8: in at least half of the rounds the ALTER came while the seal Job was at work ({met} of {rounds}; fewer prove too little)")
    ran.append("part 8")


def no_right(B, new):
    chc, cm = new
    fast = {"SCHEMA_ACCESS_WAIT": "5", "SCHEMA_ACCESS_STEP": "1"}
    with server(B, without_right(chc)) as srv:
        start = P.mark(srv)
        srv.load_schema(cm)

        def red(label):
            rc, log = srv.apply(extra_env=fast)
            named = any("last answer for step" in x and "does not have the right this step needs" in x and "ALTER ADD COLUMN(" in x for x in step_lines(log))
            check(rc == 1 and named and log.count("schema: FAILED step") == 1, f"without-right, {label}: the Job is red, names the right, and no other step fails (rc {rc}, {step_lines(log)[-2:]})")
        red("no table yet")
        seal(srv, OLDER[-1], "without-right, (setup)")
        red("a table with 8 columns")
        check(alters(srv, start) == [] and names(srv) == FIRST, f"without-right: no ALTER was sent, the table has 8 columns ({alters(srv, start)}, {len(names(srv))})")
    ran.append("without-right")


def three_columns(B, new):
    chc, cm = new
    with server(B, chc) as srv:
        srv.load_schema(with_three(cm))
        rc, log = srv.apply()
        check(rc == 0, f"three-columns, (setup) the first run exits 0 (rc {rc}, {last(log)})")
        seal(srv, OLDER[-1], "three-columns, (setup)")
        rc, log = srv.apply()
        check(rc == 1 and any("the guard still says 1" in x for x in step_lines(log)) and names(srv) == FIRST + MORE[:3],
              f"three-columns: the Job looks again after its statement and is red (rc {rc}, {step_lines(log)[-1:]}, {len(names(srv))} columns)")
        rc, out = job(srv, NEWEST, "seal")
        check(rc != 0 and '"krateo.audit.status":"seal_columns"' in out and seals(srv, ["seal_seq"]) == "1", f"three-columns: {NEWEST}'s seal Job refuses with `seal_columns` and writes no seal (exit {rc})")
    ran.append("three-columns")


def attempt(label, f, *a):
    """A part that breaks off is red and the next one still runs."""
    print(f"\n== {label}", flush=True)
    t0 = time.time()
    try:
        f(*a)
    except Exception as e:   # noqa: BLE001
        check(False, f"{label} broke off: {type(e).__name__}: {str(e)[:300]}")
        traceback.print_exc()
    info(f"{label}: {time.time() - t0:.0f} s")


def main():
    if "--self-test" in sys.argv:
        return self_test()
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    B = P.load_billing(root)
    before = os.environ.get("SEAL_COLUMNS_BEFORE") or "krateo-observability-0.1.139"
    work = pathlib.Path(tempfile.mkdtemp(prefix="seal-columns-"))
    work.chmod(0o755)    # the Jobs' user reads the scripts
    # read=source: no step of the page that waits for a later run
    values = ("--set", "global.clickhouseDefaultUser.closed=false", "--set", "auditPage.read=source")

    def load(where):
        docs = B.render(where, *values)
        return next(d for d in docs if d["kind"] == "ClickHouseCluster"), B.schema_cm(docs)
    try:
        load_jobs(root, work)
        unpack(root, before, P.CHART, work / "before")
        new, old = load(root), load(work / "before")
        variables = lambda chc: set(re.findall(r"'@from_env': '(\w+)'", str(chc["spec"]["settings"]["extraUsersConfig"])))
        check(not any(STEP in k for k in old[1]["data"]) and any(STEP in k for k in new[1]["data"]) and variables(old[0]) <= variables(new[0]),
              f"(setup) the version before ({before[:40]}) has no such step, and its users read no other variable ({sorted(variables(old[0]) - variables(new[0]))})")
        for v in (NEWEST, *OLDER):      # 0.2.11 first: its table is what the others are compared with
            attempt(f"a table made by krateo-audit-worm {v}", one_version, B, v, new, old)
        attempt("at the same time", at_the_same_time, B, new)
        attempt("control: without the right", no_right, B, new)
        attempt("control: three columns", three_columns, B, new)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print()
    left = missing(PLAN, ran)
    check(left == [], f"every one of the {len(PLAN)} parts ran once{'' if not left else ': not so for ' + ', '.join(left)}")
    print(f"\n{len(P.failures)} failure(s){', default is a Replicated database' if REPLICATED else ''}")
    return 1 if P.failures else 0


if __name__ == "__main__":
    sys.exit(main())
