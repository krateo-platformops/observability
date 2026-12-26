#!/usr/bin/env python3
"""No secret reaches a log, a process argument, system.query_log, system.backups or the store.

The chart gives ClickHouse the object-store keys inside the BACKUP statement (a named collection would need server
configuration this chart does not own, and CREATE NAMED COLLECTION stores the keys on the server). So what ClickHouse masks
is the whole defence, and this measures it: full, incremental, and three failing runs (wrong object-store keys, wrong
ClickHouse password, a table that does not exist) of the chart's own scripts, and then every place a secret could land is
scanned for the object-store secret key, the ClickHouse password, and the wrong ones the failing runs were given.

  sinks   stage output (stdout and stderr of every container), the server's stdout/stderr and its log files, every table of
          the system database (query_log, text_log, backups, backup_log, processes, session_log, ...), every object in
          the bucket (.backup files, metadata.json, data), and every argument vector of clickhouse-client and aws (recorded
          by a wrapper placed first on PATH, so even a process that lives for a millisecond is seen)
  control for each sink a string is planted by the same route a leak would take, and the scan must find it. A scan that
          cannot find a planted string proves nothing.

The lab's credentials here all start with "-" (a real password can), so every run above is also a run of the shipped scripts with such values.

Run: python3 charts/krateo-store-backup/tests/backup-secrets-docker.py        Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import pathlib
import secrets
import sys
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import lab  # noqa: E402

ok = lab.Checks()
L = lab.Lab(databases=["appdb"], dash=True)       # the store key and secret and the ClickHouse passwords START with "-": the shipped scripts must take them
SET = {"name": "audit", "databases": ["appdb"], "schedule": "0 * * * *", "mode": "incremental", "retentionDays": 30}
MARK = "PLANTED" + secrets.token_hex(8)


def system_dump():
    names = L.ch("SELECT name FROM system.tables WHERE database = 'system' AND (engine LIKE '%MergeTree' OR name IN ('backups', 'processes', 'tables', 'databases', 'settings_changes', 'named_collections')) ORDER BY name").split()
    out = {}
    for n in names:
        r = L.ch(f"SELECT * FROM system.{n} FORMAT TSVRaw", check=False)
        out[f"system.{n}"] = r
    return out


def scan(needles, sinks):
    """{sink: [needle, ...]} for every needle found in a sink."""
    found = {}
    for name, text in sinks.items():
        hit = [n for n in needles if n in text]
        if hit:
            found[name] = hit
    return found


try:
    L.start()
    shims = L.tmp / "shim"
    shims.mkdir()
    shims.chmod(0o755)
    for tool, real in (("clickhouse-client", "/usr/bin/clickhouse-client"), ("aws", "/usr/local/bin/aws")):
        (shims / tool).write_text(f'#!/bin/sh\nfor a in "$@"; do printf \'%s\\n\' "$a" >> /work/argv.log; done\nexec {real} "$@"\n')
        (shims / tool).chmod(0o755)
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now(), number FROM numbers(100)")
    docs = L.render(L.sets_values([SET]))
    wrong_key, wrong_secret, wrong_pw = "AKIA" + secrets.token_hex(6), "ws" + secrets.token_urlsafe(24), "wp" + secrets.token_hex(10)
    outputs, argv = [], []

    def go(**kw):
        rc, outs, line = L.run(docs if "docs" not in kw else kw.pop("docs"), "audit", shims=shims, **kw)
        outputs.extend(o for _, _, o in outs)
        argv.append((L.last_work / "argv.log").read_text() if (L.last_work / "argv.log").exists() else "")
        return rc, outs, line

    rc1, o1, l1 = go()
    L.ch("INSERT INTO appdb.events SELECT now(), number FROM numbers(50)")
    rc2, o2, l2 = go()
    ok(rc1 == 0 and rc2 == 0 and l1["kind"] == "full" and l2["kind"] == "incremental", "CONTROL a full and an incremental ran (the incremental sends base_backup, which carries the keys too)", (l1, l2))
    rc3, o3, l3 = go(key=wrong_key, secret=wrong_secret)
    rc4, o4, l4 = go(ch_pw=wrong_pw)
    rc5, o5, l5 = go(docs=L.render(L.sets_values([dict(SET, tables=["appdb.nosuch"])])))
    ok(rc3 != 0 and rc4 != 0 and rc5 != 0, "CONTROL the three failing runs failed", (rc3, rc4, rc5, l3, l4, l5))
    ok(argv[0].count("\n") > 20 and "--endpoint-url" in argv[0] and "--host" in argv[0], "CONTROL the wrappers recorded the arguments of the real tools", argv[0][:300])

    needles = [L.root_secret, L.user_pw, wrong_secret, wrong_pw]
    ok(all(len(n) >= 16 for n in needles), "CONTROL the needles are long, so a hit is not chance")

    # What the server logged. flush first.
    L.ch("SYSTEM FLUSH LOGS")
    srv_logs = lab.sh("docker", "logs", L.srv, check=False)
    files = lab.sh("docker", "exec", L.srv, "sh", "-c", "cat /var/log/clickhouse-server/*.log 2>/dev/null", check=False).stdout
    # The whole bucket in one call, every object read as bytes.
    dump = L.tmp / "store"
    dump.mkdir()
    dump.chmod(0o777)
    L.aws("s3", "sync", f"s3://{lab.BUCKET}", "/host/store", "--only-show-errors")
    store = {f"store:{f.relative_to(dump)}": f.read_bytes().decode("latin-1") for f in dump.rglob("*") if f.is_file()}
    sinks = {"stage output": "\n".join(outputs), "server stdout/stderr": srv_logs.stdout + srv_logs.stderr, "server log files": files,
             "argument vectors": "\n".join(argv), **store, **system_dump()}
    ok(len(store) >= 6 and any(k.endswith(".backup") for k in store), "CONTROL the store holds the backups' files, .backup included", list(store)[:5])
    ok("system.query_log" in sinks and "system.text_log" in sinks and "system.backups" in sinks, "CONTROL the scan reads query_log, text_log and backups", [k for k in sinks if k.startswith("system.")])
    ok(len(sinks["system.query_log"]) > 5000 and "BACKUP DATABASE" in sinks["system.query_log"], "CONTROL query_log holds the BACKUP statements (masked or not)", len(sinks["system.query_log"]))

    # Controls: a planted string, by the route a leak would take, found in every kind of sink.
    L.ch(f"SELECT '{MARK}-query'")
    L.ch(f"BACKUP DATABASE appdb TO S3('{L.endpoint}/{lab.BUCKET}/c/{MARK}', '{L.root_key}', '{L.root_secret}') SETTINGS id = '{MARK}-id'")
    L.put("c/planted.txt", MARK + "-object")
    plant_stage = lab.sh("docker", "run", "--rm", "--entrypoint", "echo", lab.S3CLI, MARK + "-stage").stdout
    ctl = L.tmp / "ctl"
    ctl.mkdir()
    ctl.chmod(0o777)
    lab.sh("docker", "run", "--rm", "-v", f"{shims}:/shim:ro", "-v", f"{ctl}:/work", "--entrypoint", "/shim/aws", lab.S3CLI, "--version", MARK + "-arg", check=False)
    L.ch("SYSTEM FLUSH LOGS")
    planted = {"stage output": plant_stage, "argument vectors": (ctl / "argv.log").read_text() if (ctl / "argv.log").exists() else "",
               "store": L.get("c/planted.txt"), **{k: v for k, v in system_dump().items() if k in ("system.query_log", "system.text_log", "system.backups")},
               "server log files": lab.sh("docker", "exec", L.srv, "sh", "-c", "cat /var/log/clickhouse-server/*.log 2>/dev/null", check=False).stdout,
               "server stdout/stderr": (lambda r: r.stdout + r.stderr)(lab.sh("docker", "logs", L.srv, check=False))}
    for sink, what in (("stage output", "-stage"), ("argument vectors", "-arg"), ("store", "-object"), ("system.query_log", "-query"), ("system.backups", "-id"), ("system.text_log", "-query")):
        ok(MARK + what in planted[sink], f"CONTROL the scan finds a planted string in {sink}", planted[sink][:120])
    ok(MARK + "-query" in planted["server log files"] or MARK + "-query" in planted["server stdout/stderr"], "CONTROL the scan finds a planted string in the server's own log", planted["server log files"][-200:])

    # The result.
    hits = scan(needles, sinks)
    ok(not hits, "no object-store secret key and no ClickHouse password (right or wrong) in any sink", {k: [n[:4] + "..." for n in v] for k, v in hits.items()})
    ql = sinks["system.query_log"]
    ok("[HIDDEN]" in ql, "MEASURED: ClickHouse replaces the secret key of S3(...) in the query text with [HIDDEN]")
    print(f"INFO  the access key ID (not a secret: it cannot authenticate alone) is in query_log: {L.root_key in ql}", flush=True)
    print(f"INFO  a wrong secret key given on the failing run is in no sink: {wrong_secret not in ''.join(sinks.values())}", flush=True)
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
