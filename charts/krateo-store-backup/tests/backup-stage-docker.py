#!/usr/bin/env python3
"""Two behaviours of the backup stage that only show against a real server.

  1. THE TIME LIMIT. A store the server cannot reach does not make BACKUP fail: its S3 client retries, and the backup stays in
     CREATING_BACKUP. With a limit of a few seconds the stage must cancel it on the server, the run must log a failed line with
     reason backup_timeout and exit non-zero, system.backups must no longer say CREATING_BACKUP, and the next run (store
     reachable again) must succeed as a FULL backup, the failed one never being a base.
  2. ONE SERVER. The host name may point at several servers. Two servers (the same user, the same table) sit behind one name,
     and every run is repeated: a run that polled another server than it submitted to would report the backup as gone.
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
P = "pre/audit/"

try:
    L.start()
    L.ch("CREATE DATABASE appdb")
    L.ch("CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts")
    L.ch("INSERT INTO appdb.events SELECT now() - number, number FROM numbers(200)")
    docs = L.render(L.sets_values([SET]))

    # 1. the time limit: the server is given an address nothing answers on (the plan and finalize stages keep the real store)
    t0 = time.time()
    rc, outs, line = L.run(docs, "audit", stage_env={"backup": {"S3_ENDPOINT": "http://10.255.255.1:9000", "BACKUP_TIMEOUT_SECONDS": "25"}})
    took = time.time() - t0
    err = "\n".join(o[2] for o in outs)
    ok(rc != 0 and line and line["result"] == "failed" and line["reason"] == "backup_timeout", "an unreachable store: the run fails with reason backup_timeout and a non-zero exit", (rc, line, err[-600:]))
    ok(took < 240, "and does not wait for the S3 client's own retries", took)
    bid = line["backup_id"] if line else ""
    st = L.ch(f"SELECT status FROM system.backups WHERE id = '{bid}'", check=False)
    print(f"INFO  system.backups after the cancel says: {st!r}", flush=True)
    ok(st and st != "CREATING_BACKUP", "the backup was cancelled on the server (system.backups no longer says CREATING_BACKUP)", st)
    ok(not L.keys(P), "nothing of it is left in the store, and no metadata.json", L.keys(P)[:3])
    rc, outs, l2 = L.run(docs, "audit")
    ok(rc == 0 and l2 and l2["result"] == "success" and l2["kind"] == "full", "the next run, with the store reachable, is a FULL backup: the timed-out one was never a base", (rc, l2))

    # 1b. a store whose certificate the server does not trust: the client retries here as well, and does not fail
    tls = f"{L.s3}-tls"
    certs = L.tmp / "certs"
    certs.mkdir()
    certs.chmod(0o755)
    lab.sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(certs / "private.key"), "-out", str(certs / "public.crt"), "-days", "1",
           "-subj", f"/CN={tls}", "-addext", f"subjectAltName=DNS:{tls}")
    for f in certs.iterdir():
        f.chmod(0o644)
    lab.sh("docker", "run", "-d", "--name", tls, "--network", L.net, "--tmpfs", "/data", "-v", f"{certs}:/certs:ro",
           "-e", "MINIO_BROWSER=off", "-e", f"MINIO_ROOT_USER={L.root_key}", "-e", f"MINIO_ROOT_PASSWORD={L.root_secret}", lab.MINIO, "server", "/data", "--certs-dir", "/certs")
    L.created.append(("container", tls))
    time.sleep(5)
    t0 = time.time()
    rc, outs, lt = L.run(docs, "audit", stage_env={"backup": {"S3_ENDPOINT": f"https://{tls}:9000", "BACKUP_TIMEOUT_SECONDS": "25"}})
    err = "\n".join(o[2] for o in outs)
    ok(rc != 0 and lt and lt["result"] == "failed" and lt["reason"] == "backup_timeout", "an untrusted certificate: the run fails with reason backup_timeout and a non-zero exit (the client does not give up by itself)", (rc, lt, err[-500:]))
    ok(time.time() - t0 < 240, "and it takes the time limit, not the client's retries", time.time() - t0)
    st = L.ch(f"SELECT status FROM system.backups WHERE id = '{lt['backup_id']}'", check=False) if lt else ""
    print(f"INFO  system.backups after the cancel (untrusted certificate) says: {st!r}", flush=True)
    ok(st and st != "CREATING_BACKUP", "the backup was cancelled on the server", st)

    # 3. a server upgraded since the full backup: the next one is a new FULL, not an incremental on a base made by another version
    rc, outs, l3 = L.run(docs, "audit")
    ok(rc == 0 and l3 and l3["kind"] == "incremental", "CONTROL with the same server version the next run is an incremental", (rc, l3))
    base = l2["backup_id"]
    mk = f"{P}{base}/{base}/metadata.json"
    m = json.loads(L.get(mk))
    m["clickhouse_version"] = "25.1.1.1"
    L.put(mk, json.dumps(m))
    rc, outs, l4 = L.run(docs, "audit")
    ok(rc == 0 and l4 and l4["kind"] == "full" and l4["result"] == "success", "a base taken by another ClickHouse version: the run is a new FULL backup", (rc, l4))
    meta4 = json.loads(L.get(f"{P}{l4['backup_id']}/{l4['backup_id']}/metadata.json")) if l4 else {}
    ok(meta4.get("kind") == "full" and meta4.get("chain") == l4["backup_id"] and meta4.get("base") is None, "in a chain of its own (chain = its own id, no base)", meta4.get("chain"))
    ok("a new full backup instead of an incremental" in "\n".join(o[2] for o in outs), "and says why", [o[2][-200:] for o in outs if o[0] == "backup"])
    rc, outs, l5 = L.run(docs, "audit")
    ok(rc == 0 and l5 and l5["kind"] == "incremental" and json.loads(L.get(f"{P}{l4['backup_id']}/{l5['backup_id']}/metadata.json"))["base"] == l4["backup_id"], "and the run after it is an incremental on that new full", (rc, l5))

    # 2. one server for the whole run
    other = f"{L.srv}-b"
    lab.sh("docker", "network", "disconnect", L.net, L.srv)
    lab.sh("docker", "network", "connect", "--alias", "chshared", L.net, L.srv)
    lab.sh("docker", "run", "-d", "--name", other, "--network", L.net, "--network-alias", "chshared", "-v", f"{L.tmp / 'users.yaml'}:/etc/clickhouse-server/users.d/backup.yaml:ro",
           "-e", "CLICKHOUSE_USER=admin", "-e", f"CLICKHOUSE_PASSWORD={L.ch_admin_pw}", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", lab.SERVER)
    L.created.append(("container", other))
    for _ in range(120):
        if lab.sh("docker", "exec", other, "clickhouse-client", "--user", "admin", "--password", L.ch_admin_pw, "-q", "SELECT 1", check=False).stdout.strip() == "1":
            break
        time.sleep(1)
    for q in ("CREATE DATABASE appdb", "CREATE TABLE appdb.events (ts DateTime, k UInt32) ENGINE = MergeTree ORDER BY ts", "INSERT INTO appdb.events SELECT now(), number FROM numbers(77)"):
        lab.sh("docker", "exec", other, "clickhouse-client", "--user", "admin", "--password", L.ch_admin_pw, "-q", q)
    names = lab.sh("docker", "run", "--rm", "--network", L.net, "--entrypoint", "getent", lab.CLIENT, "ahostsv4", "chshared", check=False).stdout
    print("INFO  the name chshared answers with:", sorted({ln.split()[0] for ln in names.splitlines() if ln.strip()}), flush=True)
    seen, fails = set(), []
    for i in range(6):
        rc, outs, ln = L.run(docs, "audit", stage_env={"backup": {"CH_HOST": "chshared"}})
        bo = next(o[2] for o in outs if o[0] == "backup")
        for x in bo.splitlines():
            if x.startswith("backup: using ClickHouse server"):
                seen.add(x.split()[-4] if False else x)
        if not (rc == 0 and ln and ln["result"] == "success"):
            fails.append((i, rc, ln, bo[-300:]))
    ok(not fails, "six runs against one name that answers with two servers all succeed (each polls the server it submitted to)", fails[:1])
    print("INFO  servers used:", sorted(seen), flush=True)
finally:
    L.stop()

print(f"\n{'ALL PASSED' if not ok.fails else str(ok.fails) + ' FAILED'}")
sys.exit(1 if ok.fails else 0)
