#!/usr/bin/env python3
"""The rendered seal.sh and verify.sh, as audit_sealer and audit_verifier, against a real ClickHouse.

The grants are read from krateo-observability's values, so a grant that changes there is tested here.
The server is the version krateo-observability pins; the scripts run from this chart's own client image.

Run: python3 charts/krateo-audit-worm/tests/users-docker.py [repo-root]
Needs docker, helm, PyYAML. Exit 0 = all passed.
"""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images  # noqa: E402  (one place that pulls the test images, with a second source for the ones that have it)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parents[3]).resolve()
CHART, OBS = ROOT / "charts/krateo-audit-worm", ROOT / "charts/krateo-observability"
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS_VALUES = yaml.safe_load((OBS / "values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
CLIENT = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
SERVER = "clickhouse/clickhouse-server:" + OBS_VALUES["containerTemplate"]["image"]["tag"]
USERS = OBS_VALUES["settings"]["extraUsersConfig"]["users"]
PROFILES = OBS_VALUES["settings"]["extraUsersConfig"]["profiles"]
DDL = ("CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String),"
       " ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String),"
       " LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
fails = 0


def sh(*a, check=True, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, **k)


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:400]}", flush=True)


net, srv = "awu-" + uuid.uuid4().hex[:8], "awu-srv-" + uuid.uuid4().hex[:8]
with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    tmp.chmod(0o755)
    out = sh("helm", "template", "t", str(CHART), "--set", "seal.lagSeconds=0").stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    for n, body in next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts"))["data"].items():
        (tmp / n).write_text(body)
        (tmp / n).chmod(0o644)

    def secret_of(job):
        c = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-" + job))
        env = c["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
        return {e["valueFrom"]["secretKeyRef"]["name"] for e in env if e["name"] in ("CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD")}

    def mounts_work(job):
        c = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-" + job))
        pod = c["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        return any(m["mountPath"] == "/work" for m in pod["containers"][0]["volumeMounts"]) and any(v["name"] == "work" and "emptyDir" in v for v in pod["volumes"])

    # script() below gives a container /work only if the chart does, with the default values: a folder that only the test provides would hide a gap in the Job
    work_mount = {j: ["--tmpfs", "/work:mode=1777,size=4m"] if mounts_work(j) else [] for j in ("seal", "verify")}
    check(mounts_work("verify") and mounts_work("verify-full"), "both verify Jobs mount a writable /work by default (the error text of a failed query is kept there)")
    check(secret_of("seal") == {"clickhouse-audit-sealer-credentials"}, "the sealer reads audit_sealer's Secret", secret_of("seal"))
    check(secret_of("verify") == {"clickhouse-audit-verifier-credentials"}, "the verifier reads audit_verifier's Secret", secret_of("verify"))
    ON = ["--set", "checkpoint.enabled=true", "--set", "checkpoint.signer.transit.address=https://key-service.example:8200", "--set", "checkpoint.signer.transit.keyName=audit-checkpoint",
          "--set", "checkpoint.signer.transit.auth.sealRole=seal", "--set", "checkpoint.signer.transit.auth.verifyRole=verify", "--set", "checkpoint.signer.transit.auth.audience=audit-worm"]
    for label, extra in (("checkpoints off", []), ("checkpoints on", ON)):
        one = sh("helm", "template", "t", str(CHART), "--set", "clickhouse.credentialsSecret.name=mine", *extra).stdout
        jobs = [d for d in yaml.safe_load_all(one) if d and d["kind"] == "CronJob"]
        pods = [d["spec"]["jobTemplate"]["spec"]["template"]["spec"] for d in jobs]   # seal, verify, verify-full and (0.2.8) the three compare CronJobs: each reads the Secret
        sv = [d for d in jobs if "-compare" not in d["metadata"]["name"]]
        db_secrets = {e["valueFrom"]["secretKeyRef"]["name"] for pod in pods for c in pod.get("initContainers", []) + pod["containers"] for e in c.get("env", [])
                      if e["name"] in ("CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD") and "valueFrom" in e}
        check(sorted(d["metadata"]["name"].rsplit("-", 1)[-1] for d in sv if not d["metadata"]["name"].endswith("-verify-full")) == ["seal", "verify"] and len(sv) == 3 and len(jobs) == 6 and any(d["metadata"]["name"].endswith("-verify-full") for d in sv) and sorted(d["metadata"]["name"].split("-compare")[-1] for d in jobs if "-compare" in d["metadata"]["name"]) == ["", "-full", "-night"] and db_secrets == {"mine"} and "clickhouse-audit-" not in one, f"a named clickhouse.credentialsSecret overrides both jobs, every database step ({label})", db_secrets)
    users = {"audit_sealer": "sealer", "audit_verifier": "verifier"}
    (tmp / "users.yaml").write_text(yaml.safe_dump({
        "profiles": {p: PROFILES[p] for p in {USERS[u]["profile"] for u in users} if p in PROFILES},
        "users": {"admin": {"password": "admin", "profile": "default", "quota": "default", "access_management": 1},
                  **{u: {"password": pw, "profile": USERS[u]["profile"], "grants": USERS[u]["grants"]} for u, pw in users.items()}}}))
    (tmp / "users.yaml").chmod(0o644)
    try:
        images.pull_images([SERVER, CLIENT])
        sh("docker", "network", "create", net)
        sh("docker", "run", "-d", "--name", srv, "--network", net, "-v", f"{tmp}/users.yaml:/etc/clickhouse-server/users.d/t.yaml:ro", SERVER)

        def ch(q, user="admin", pw="admin"):
            r = sh("docker", "exec", srv, "clickhouse-client", "--user", user, "--password", pw, "-q", q, check=False)
            m = re.search(r"Code: (\d+)", r.stderr)
            return (r.stdout.strip() if r.returncode == 0 else "ERR " + (m.group(1) if m else r.stderr[:80]))

        def script(name, user, pw, env=()):
            # As the chart's Job runs it: not root, a read-only root filesystem, and /work only when the chart mounts it for this script
            r = sh("docker", "run", "--rm", "--network", net, "--user", "65534:65534", "--read-only", *work_mount[name], "-v", f"{tmp}:/scripts:ro", "--entrypoint", "sh", "-e", f"CH_HOST={srv}", "-e", "CH_PORT=9000",
                   "-e", "CH_DB=default", "-e", f"CLICKHOUSE_USER={user}", "-e", f"CLICKHOUSE_PASSWORD={pw}", "-e", "LAG_SECONDS=0", *[x for e in env for x in ("-e", e)],
                   CLIENT, f"/scripts/{name}.sh", check=False)
            return r.returncode, r.stdout + r.stderr

        def status(user="audit_verifier", pw="verifier"):
            rc, o = script("verify", user, pw)
            lines = [x for x in o.splitlines() if '"krateo.audit.status"' in x]
            return (rc, json.loads(lines[-1])["attributes"]["krateo.audit.status"] if lines else o[-300:])

        for _ in range(90):
            if ch("SELECT 1") == "1":
                break
            time.sleep(1)
        ch(DDL)
        print(f"server {SERVER}, client {CLIENT}")
        for u, pw in users.items():
            check(ch("SELECT currentUser()", u, pw) == u, f"{u} logs in", ch("SELECT currentUser()", u, pw))
        # The collectors' insert: the materialized view must feed the WORM table without the sealer's help.
        put = lambda n: ch(f"INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), '', 'INFO', 'audit', toString(number), map('a','1'), map('b','2') FROM numbers({n})")
        rc, o = script("seal", "audit_sealer", "sealer")
        check(rc == 0, "first seal creates the tables, the view and the first seal", o[-400:])
        check(ch("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default'")
              == "krateo_audit,krateo_audit_seal,krateo_audit_worm,krateo_audit_worm_mv", "all four objects exist")
        # Every CREATE the sealer sent, from the server's own query log. The first run must create the three
        # objects (the negative control: the counter does see DDL); the three runs after it, against a
        # complete schema, must send none, because in a DatabaseReplicated database each one is a Keeper
        # DDL log entry even when the object exists.
        def creates(user="audit_sealer"):
            ch("SYSTEM FLUSH LOGS")
            return ch(f"SELECT count() FROM system.query_log WHERE user = '{user}' AND type = 'QueryFinish' AND query_kind = 'Create'")
        check(creates() == "3", "CONTROL the first seal sent exactly the 3 CREATEs (table, view, table)", creates())
        for n in (3, 0, 2):
            put(n) if n else None
            time.sleep(1.1)
            rc, o = script("seal", "audit_sealer", "sealer")
            check(rc == 0, f"seal after {n} rows", o[-400:])
        check(creates() == "3", "three seals on a complete schema sent no DDL (still 3 CREATEs in the query log)", creates())
        check(ch("SELECT sum(row_count) FROM krateo_audit_seal") == "5", "the seals cover the 5 rows", ch("SELECT sum(row_count) FROM krateo_audit_seal"))
        check(status() == (0, "ok"), "audit_verifier: ok", status())
        # 0.2.2: "not initialized yet" is decided from the age of the tables; the verifier's own login must see metadata_modification_time of the three of them
        ages = ch("SELECT countIf(metadata_modification_time > toDateTime('2020-01-01 00:00:00')) FROM system.tables WHERE database = 'default' AND name IN ('krateo_audit_worm', 'krateo_audit_worm_mv', 'krateo_audit_seal')", "audit_verifier", "verifier")
        check(ages == "3", "audit_verifier sees the age of the log table, the view and the seal table (the 'not initialized yet' decision)", ages)
        # 0.2.0: the checkpoint tables and their steps, as the users that run them (the grants are krateo-observability 0.1.108's).
        # Every directory the steps need is made here, by this process, before the first container touches /work, and the containers run as
        # this process's uid: nothing in it is owned by a uid the host process cannot chmod, read or remove (on Linux a root-written directory
        # is not, and a test that passes only where Docker maps ownership, as Docker Desktop does, is not a test).
        work = tmp / "work"
        for d in ("",):
            (work / d).mkdir(exist_ok=True)
            (work / d).chmod(0o777)

        def step(name, user, pw, **env):
            r = sh("docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--network", net, "-v", f"{tmp}:/scripts:ro", "-v", f"{work}:/work", "--entrypoint", "sh", "-e", f"CH_HOST={srv}",
                   "-e", "CH_PORT=9000", "-e", "CH_DB=default", "-e", f"CLICKHOUSE_USER={user}", "-e", f"CLICKHOUSE_PASSWORD={pw}", "-e", "LAG_SECONDS=0",
                   *[x for k, v in env.items() for x in ("-e", f"{k}={v}")], CLIENT, f"/scripts/{name}.sh", check=False)
            return r.returncode, r.stdout + r.stderr

        cp = dict(CP_ENABLED="1", CP_GRACE_SECONDS="3600")
        rc, o = step("seal", "audit_sealer", "sealer", **cp)
        check(rc == 0 and "creating krateo_audit_checkpoint" in o,
              "audit_sealer creates the checkpoint table after sealing", o[-300:])
        check(ch("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'default' AND name LIKE 'krateo_audit%'")
              == "krateo_audit,krateo_audit_checkpoint,krateo_audit_seal,krateo_audit_worm,krateo_audit_worm_mv", "the new table exists, and no signer-state table")
        # a signed head as the steps before `copy` leave it (the signature is not checked here: the grants are what this proves)
        fingerprint = "0123456789abcdef"
        msg = ("krateo-audit-head/v1\nalg=ecdsa-p256-sha256\nkind=head\nkey" + "_id=k.v1\nkey" + "_fp=" + fingerprint + "\nseq=1\nsigned_at_ns=1700000000000000000\n"
               "prev_head_seq=0\nprev_head_sha256=" + "0" * 64 + "\n")
        (work / "head.msg").write_text(msg)
        (work / "head.sig").write_text("vault:v1:AAAA")
        rc, o = step("copy", "audit_verifier", "verifier", **cp)
        check(rc != 0, "CONTROL the copy step as audit_verifier is refused (it cannot write)", o[-200:])
        rc, o = step("copy", "audit_sealer", "sealer", **cp)
        check(rc == 0 and ch("SELECT count() FROM krateo_audit_checkpoint") == "1", "audit_sealer copies a signed head", o[-300:])
        rc, o = step("dump", "audit_verifier", "verifier", **cp)
        check(rc == 0 and "dump: batch 0 of 1: mode=full total=1 selected=1 over=0 batches=1; 1 copies to check" in o, "audit_verifier reads the copies and the seals it rebuilds their messages from", o[-300:])
        # What each must NOT be able to do.
        for u, pw, q in (("audit_sealer", "sealer", "ALTER TABLE krateo_audit_seal DELETE WHERE 1"), ("audit_sealer", "sealer", "TRUNCATE TABLE krateo_audit_worm"),
                         ("audit_sealer", "sealer", "DROP TABLE krateo_audit_seal"), ("audit_sealer", "sealer", "INSERT INTO krateo_audit (Body) VALUES ('x')"),
                         ("audit_verifier", "verifier", "INSERT INTO krateo_audit_seal (seal_seq) VALUES (9)"), ("audit_verifier", "verifier", "DROP VIEW krateo_audit_worm_mv")):
            got = ch(q, u, pw)
            check(got in ("ERR 497", "ERR 164"), f"{u} refused: {q[:46]}", got)
        # The verifier sees damage, and an unprotected trail, as this user.
        ch("CREATE TABLE keep AS krateo_audit_seal")
        ch("INSERT INTO keep SELECT * FROM krateo_audit_seal")
        ch("ALTER TABLE krateo_audit_seal UPDATE segment_hash = repeat('0', 64) WHERE seal_seq = 2 SETTINGS mutations_sync = 2")
        check(status()[1] == "tampered", "audit_verifier: an edited seal is tampered", status())
        ch("TRUNCATE TABLE krateo_audit_seal")
        ch("INSERT INTO krateo_audit_seal SELECT * FROM keep")
        check(status() == (0, "ok"), "restored: ok", status())
        ch("DROP VIEW krateo_audit_worm_mv")
        check(status()[1] == "unprotected", "audit_verifier: a missing view is unprotected", status())
        # A view missing from a schema that is otherwise complete is created again, and only it.
        before = creates()
        rc, o = script("seal", "audit_sealer", "sealer")
        check(rc != 0 and creates() == str(int(before) + 1) and "creating krateo_audit_worm_mv" in o,
              "CONTROL a dropped view is created again by the next seal (one CREATE; the Job fails to flag the gap)", (rc, before, o[-300:]))
        # Controls: without one grant, each script fails instead of reporting success.
        rc, o = script("seal", "audit_verifier", "verifier")
        check(rc != 0, "CONTROL the sealer script as audit_verifier fails", rc)
        rc, o = script("seal", "audit_sealer", "wrong")
        check(rc != 0, "CONTROL a wrong password fails", rc)
        # 0.2.2, as audit_verifier with the platform's real grants (not as an administrator): the two decisions that read system.tables or probe a table.
        def vattrs(env=()):
            rc, o = script("verify", "audit_verifier", "verifier", env)
            lines = [x for x in o.splitlines() if '"krateo.audit.status"' in x]
            return rc, (json.loads(lines[-1])["attributes"] if lines else {"krateo.audit.status": "none: " + o[-200:]})

        def fresh():
            """Drop all three objects as the administrator and let the sealer create them again and seal five rows: young tables, one seal."""
            for t in ("krateo_audit_worm_mv", "krateo_audit_worm", "krateo_audit_seal"):
                ch(f"DROP TABLE IF EXISTS {t}")
            ch("TRUNCATE TABLE krateo_audit")
            script("seal", "audit_sealer", "sealer")
            put(5)
            time.sleep(1.1)
            return script("seal", "audit_sealer", "sealer")

        print("\n== not initialized yet, and the unreadable probe, as audit_verifier ==")
        rc, o = fresh()
        check(rc == 0 and vattrs()[0] == 0, "CONTROL a fresh chain of one seal: audit_verifier says ok, exit 0", (rc, vattrs()))
        ch("DROP TABLE krateo_audit_seal")
        rc, a = vattrs()
        check((rc, a["krateo.audit.status"], a.get("krateo.audit.verify.initializing")) == (0, "ok", "1"),
              "audit_verifier: the seal table not created yet, the other tables young, no seal: ok, initializing=1 (reads system.tables)", (rc, a.get("krateo.audit.status"), a.get("krateo.audit.verify.initializing")))
        time.sleep(3)
        rc, a = vattrs(("VERIFY_INIT_SECONDS=1",))
        check(rc == 1 and a["krateo.audit.status"] == "tampered" and "seal_table:missing" in a.get("krateo.audit.problem_seals", ""),
              "CONTROL the same with tables older than the limit: tampered at once, naming seal_table:missing", (rc, a.get("krateo.audit.status"), a.get("krateo.audit.problem_seals")))
        # the unreadable probe: a damaged byte in the worm table's data
        fresh()
        ch("OPTIMIZE TABLE krateo_audit_worm FINAL")
        check(vattrs()[1]["krateo.audit.status"] == "ok", "CONTROL before the damage: audit_verifier says ok", vattrs())
        part = ch("SELECT path FROM system.parts WHERE database = 'default' AND table = 'krateo_audit_worm' AND active LIMIT 1")
        check(part.startswith("/"), "the worm table has a part to damage", part)
        sh("docker", "exec", "-u", "0", srv, "sh", "-c", 'for f in "$1"*.bin; do [ "$(wc -c < "$f")" -gt 40 ] && printf "\\377" | dd of="$f" bs=1 seek=30 conv=notrunc 2>/dev/null; done; true', "sh", part, check=False)
        ch("SYSTEM DROP MARK CACHE")
        ch("SYSTEM DROP UNCOMPRESSED CACHE")
        rc, a = vattrs(("VERIFY_MODE=full",))
        err = a.get("krateo.audit.store.error", "")
        check(rc == 1 and a["krateo.audit.status"] == "unreadable" and "table=krateo_audit_worm" in err and "code=40" in err,
              "audit_verifier: a damaged byte in the worm table is unreadable, exit 1, naming the worm table and error 40 (the probe reads one table as audit_verifier)", (rc, a.get("krateo.audit.status"), err))
        keep_mount, work_mount["verify"] = work_mount["verify"], []
        rc, a = vattrs(("VERIFY_MODE=full",))
        check(rc == 1 and a["krateo.audit.status"] == "unreadable" and "table=none" in a.get("krateo.audit.store.error", ""),
              "CONTROL the same without /work: still unreadable and exit 1, but no table is named (so the check above covers the mount)", (rc, a.get("krateo.audit.status"), a.get("krateo.audit.store.error")))
        work_mount["verify"] = keep_mount
    finally:
        sh("docker", "rm", "-f", srv, check=False)
        sh("docker", "network", "rm", net, check=False)
print(f"{fails} failed")
sys.exit(1 if fails else 0)
