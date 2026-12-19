#!/usr/bin/env python3
"""The maintenance-window sync (charts/krateo-observability: templates/maintenance-sync.yaml, files/maintenance-sync.sh).

The CronJob's own script, rendered by helm and run in docker on the ClickHouse image the chart pins (as the chart runs it: user 101,
read-only root filesystem, a writable /work, no capabilities), against a real ClickHouse and a fake Kubernetes API over TLS
(tests/fixtures/fake-kube-api.py) whose list the test scripts. The ClickHouse user is the chart's maintenance_sync with the grant the
chart renders; the table is made by the chart's own schema step.

What is held:
  1. RENDER. The ClusterRole lets the job `list` maintenancewindows.observability.krateo.io and nothing else; the CronJob runs the
     image the schema Job runs (no image of its own), the user's Secret, a read-only root filesystem and no capabilities; the user
     has ONE grants item, one statement, SELECT and INSERT on the one table; chart_ddl alone can create it; with
     maintenanceSync.enabled false or schemaApplier.enabled false nothing of it renders.
  2. A FIRST SYNC inserts every window, with its start, end (NULL for an open window), settle (default 10m, "1h30m" = 5400 s, "0s"),
     reason and declared_late (the object was created after spec.start).
  3. A SECOND IDENTICAL SYNC sends no INSERT and no DDL, and the table is byte-for-byte what it was (`SELECT *`, hashed).
  4. A CHANGED END (an open window closed) writes ONE new row; the latest row of the uid is the new state; the old row is kept.
  5. A REMOVED OBJECT writes one row with deleted = 1 and the other windows are untouched; the same object coming back is not
     possible (uids are unique), but a window whose latest row is deleted and that is present again is written live again.
  6. A FAILED LIST changes nothing and fails the pass (exit 1): HTTP 500, 403, 401 (a wrong token), 200 with something that is not a
     MaintenanceWindowList (a proxy's page, a Status object), a connection that cannot be made, a certificate from another CA.
     CONTROL: the same windows with an empty list the API ANSWERED mark every stored window deleted: the difference between "the
     list failed" and "the list is empty" is what protects the table.
  7. THE KIND NOT SERVED (404) is a healthy no-op: exit 0, nothing written, even with live windows stored.
  8. NO WINDOW AT ALL (an empty list on an empty table) is a healthy no-op: exit 0, nothing written.
  9. An object that cannot be read exactly (an end or a settle that does not parse, no start) fails the whole pass and writes nothing:
     a typo must not turn a window into an open one. The table missing fails the pass (the schema applier makes it) and writes nothing.
 10. LEAST PRIVILEGE. As maintenance_sync a CREATE, ALTER, DROP, TRUNCATE, ALTER DELETE and a SELECT of another table are refused;
     SELECT and INSERT on the one table work.
 11. A new row's synced_at is after every stored one, even when the pod's clock is behind the one that wrote them.

Run: python3 tests/maintenance-sync-docker.py [repo-root]     (needs docker, helm, openssl, PyYAML)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CHART = ROOT / "charts/krateo-observability"
NET = f"mwsync-{os.getpid()}"
CH = f"mwsync-ch-{os.getpid()}"
FAKE = f"mwsync-kube-{os.getpid()}"
FAKE_BAD = f"mwsync-kube2-{os.getpid()}"
ALIAS = "kube-api.test"
# Pinned by digest (the multi-arch index): the fake Kubernetes API runs in it, and a tag moves.
PY_IMAGE = "python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc"
TABLE = "default.krateo_maintenance_windows"
fails = 0


def check(ok, msg):
    global fails
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    fails += not ok
    return ok


def sh(*a, **kw):
    return subprocess.run(a, capture_output=True, text=True, **kw)


def helm(*extra):
    r = subprocess.run(["helm", "template", "obs", str(CHART), "-n", "krateo-system", *extra], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("helm template failed: " + r.stderr[-600:])
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def win(name, uid, start, end=None, settle=None, reason="planned work", created=None):
    spec = {"start": start, "reason": reason}
    if end is not None:
        spec["end"] = end
    if settle is not None:
        spec["settle"] = settle
    return {"apiVersion": "observability.krateo.io/v1alpha1", "kind": "MaintenanceWindow",
            "metadata": {"name": name, "uid": uid, "creationTimestamp": created or "2026-12-01T00:00:00Z"}, "spec": spec}


def main():
    # ---- 1. render
    docs = helm()
    kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
    name = "krateo-observability-maintenance-sync"
    cr = next(d for d in docs if d["kind"] == "ClusterRole" and d["metadata"]["name"] == name)
    check(cr["rules"] == [{"apiGroups": ["observability.krateo.io"], "resources": ["maintenancewindows"], "verbs": ["list"]}],
          f"the ClusterRole is `list` on maintenancewindows.observability.krateo.io and nothing else ({cr['rules']})")
    crb = next(d for d in docs if d["kind"] == "ClusterRoleBinding" and d["metadata"]["name"] == name)
    check(crb["subjects"] == [{"kind": "ServiceAccount", "name": name, "namespace": "krateo-system"}] and crb["roleRef"]["name"] == name,
          "bound to the job's own ServiceAccount only")
    cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"] == name)
    pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    ctr = pod["containers"][0]
    schema_job = next(d for d in docs if d["kind"] == "Job" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
    schema_image = schema_job["spec"]["template"]["spec"]["containers"][0]["image"]
    check(ctr["image"] == schema_image, f"it runs the image the schema Job runs, no image of its own ({ctr['image']})")
    check(ctr["securityContext"]["readOnlyRootFilesystem"] is True and ctr["securityContext"]["capabilities"] == {"drop": ["ALL"]}
          and ctr["securityContext"]["allowPrivilegeEscalation"] is False and pod["securityContext"]["runAsNonRoot"] is True
          and pod["serviceAccountName"] == name and cj["spec"]["concurrencyPolicy"] == "Forbid",
          "read-only root filesystem, no capabilities, non-root, its own ServiceAccount, concurrencyPolicy Forbid")
    secrets_used = {e["valueFrom"]["secretKeyRef"]["name"] for e in ctr["env"] if "valueFrom" in e}
    check(secrets_used == {"clickhouse-maintenance-sync-credentials"}, f"its credentials are the user's own Secret only ({secrets_used})")
    check(("Secret", "clickhouse-maintenance-sync-credentials") in kinds, "and the chart generates that Secret")
    chc = next(d for d in docs if d["kind"] == "ClickHouseCluster")
    users = chc["spec"]["settings"]["extraUsersConfig"]["users"]
    grant = users["maintenance_sync"]["grants"]
    check(len(grant) == 1 and grant[0]["query"] == "GRANT SELECT, INSERT ON default.krateo_maintenance_windows",
          f"maintenance_sync has ONE grants item, one statement: SELECT and INSERT on the one table ({grant})")
    check(users["maintenance_sync"]["password_sha256_hex"] == {"@from_env": "CLICKHOUSE_USER_MAINTENANCE_SYNC_SHA256"}
          and any(e["name"] == "CLICKHOUSE_USER_MAINTENANCE_SYNC_SHA256" for e in chc["spec"]["containerTemplate"]["env"]),
          "its password hash is read from the environment, not written in values")
    check("CREATE TABLE ON default.krateo_maintenance_windows" in users["chart_ddl"]["grants"][0]["query"], "chart_ddl alone may CREATE the table")
    check("default.krateo_maintenance_windows" in users["hyperdx"]["grants"][0]["query"], "hyperdx may read it (the dashboard's connection when it is not `app`)")
    for flag, label in ((("--set", "maintenanceSync.enabled=false"), "maintenanceSync.enabled=false"),
                        (("--set", "schemaApplier.enabled=false"), "schemaApplier.enabled=false")):
        off = helm(*flag)
        check(not any(d["metadata"].get("name") == name and d["kind"] in ("CronJob", "ClusterRole", "ClusterRoleBinding", "ServiceAccount", "ConfigMap") for d in off),
              f"{label}: nothing of the sync renders")
    steps = yaml.safe_load(re.sub(r"\{\{.*?\}\}", "0", (CHART / "files/clickhouse-schema.yaml").read_text()))
    ddl = next(s for s in steps if s["name"] == "table-krateo_maintenance_windows")["query"]
    sync_script = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == name)["data"]["sync.sh"]
    check(sync_script == (CHART / "files/maintenance-sync.sh").read_text(), "the ConfigMap holds files/maintenance-sync.sh as it is")

    work = pathlib.Path(tempfile.mkdtemp(prefix="mwsync-"))
    os.chmod(work, 0o755)
    try:
        return run(work, ctr, ddl, grant[0]["query"], sync_script)
    finally:
        for n in (FAKE, FAKE_BAD, CH):
            sh("docker", "rm", "-f", n)
        sh("docker", "network", "rm", NET)
        shutil.rmtree(work, ignore_errors=True)


def run(work, ctr, ddl, grant_sql, sync_script):
    scripts, ktok, state, tlsd, jobtok = work / "scripts", work / "ktok", work / "state", work / "tls", work / "jobtok"
    for d in (scripts, ktok, state, tlsd, jobtok):
        d.mkdir()
        os.chmod(d, 0o777 if d == state else 0o755)
    (scripts / "sync.sh").write_text(sync_script)
    os.chmod(scripts / "sync.sh", 0o755)
    (ktok / "token").write_text("test-token\n")
    os.chmod(ktok / "token", 0o644)

    def openssl(*a):
        r = subprocess.run(["openssl", *a], cwd=tlsd, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"openssl {' '.join(a[:2])} failed: {r.stderr[-300:]}")
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-subj", "/CN=test-ca", "-days", "2")
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca2.key", "-out", "ca2.crt", "-subj", "/CN=other-ca", "-days", "2")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", f"/CN={ALIAS}")
    (tlsd / "ext").write_text(f"subjectAltName=DNS:{ALIAS}\n")
    (tlsd / "ext2").write_text(f"subjectAltName=DNS:{ALIAS}2\n")
    openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "good.crt", "-days", "2", "-extfile", "ext")
    # the second server has the right NAME but a certificate from another CA: only the CA is wrong
    openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca2.crt", "-CAkey", "ca2.key", "-CAcreateserial", "-out", "bad.crt", "-days", "2", "-extfile", "ext2")
    for f in tlsd.iterdir():
        os.chmod(f, 0o644)
    shutil.copy(tlsd / "ca.crt", jobtok / "ca.crt")
    (jobtok / "token").write_text("test-token\n")
    for f in (jobtok / "ca.crt", jobtok / "token"):
        os.chmod(f, 0o644)

    pw = secrets.token_urlsafe(18)
    sh("docker", "network", "create", NET)
    sh("docker", "run", "-d", "--name", CH, "--network", NET, "--network-alias", "ch", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", IMAGE_OF(ctr))
    for alias, ctr_name, port, cert in ((ALIAS, FAKE, 8443, "good"), (ALIAS + "2", FAKE_BAD, 8444, "bad")):
        sh("docker", "run", "-d", "--name", ctr_name, "--network", NET, "--network-alias", alias,
           "-v", f"{ROOT}/tests/fixtures/fake-kube-api.py:/app/fake.py:ro", "-v", f"{ktok}:/ktok:ro", "-v", f"{tlsd}:/tls:ro", "-v", f"{state}:/state",
           PY_IMAGE, "python", "/app/fake.py", str(port), "/tls", cert)
    # the bad-certificate server is reached under the same name on another port: the name matches, the CA does not
    for _ in range(90):
        r = sh("docker", "exec", CH, "clickhouse-client", "-q", "SELECT 1")
        if r.stdout.strip() == "1":
            break
        time.sleep(1)
    else:
        check(False, "ClickHouse never answered")
        return 1

    def ch(sql, user=None, password=None, fmt=None, check_rc=True):
        args = ["docker", "exec", "-i", CH, "clickhouse-client"]
        if user:
            args += ["--user", user, "--password", password]
        if fmt:
            args += ["--format", fmt]
        r = subprocess.run(args + ["--query", sql], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r

    for q in (ddl, f"CREATE USER maintenance_sync IDENTIFIED BY '{pw}'", f"{grant_sql} TO maintenance_sync",
              "CREATE TABLE default.some_other_table (x UInt8) ENGINE = Memory"):
        r = ch(q)
        assert r.returncode == 0, r.stderr
    for _ in range(60):
        r = sh("docker", "run", "--rm", "--network", NET, PY_IMAGE, "python", "-c",
               f"import socket;socket.create_connection(('{ALIAS}',8443),2);socket.create_connection(('{ALIAS}2',8444),2)")
        if r.returncode == 0:
            break
        time.sleep(1)

    env = {e["name"]: e["value"] for e in ctr["env"] if "value" in e}

    def scenario(**sc):
        (state / "scenario.json").write_text(json.dumps(sc))
        os.chmod(state / "scenario.json", 0o644)

    def sync(api=f"https://{ALIAS}:8443", token_file=None, table=TABLE, ca=None, faketime=None):
        """One pass of the rendered script as the chart runs it. Returns (exit code, the JSON log lines)."""
        (jobtok / "token").write_text(token_file or "test-token\n")
        args = ["docker", "run", "--rm", "--network", NET, "--user", "101:101", "--read-only", "--tmpfs", "/work:rw,mode=1777",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "-v", f"{scripts}:/scripts:ro", "-v", f"{jobtok}:/var/run/secrets/kubernetes.io/serviceaccount:ro",
                "-e", "CH_HOST=ch", "-e", "CH_USER=maintenance_sync", "-e", f"CLICKHOUSE_PASSWORD={pw}", "-e", f"KUBE_API={api}",
                "-e", f"MW_TABLE={table}", "-e", f"WORK={env['WORK']}", "--entrypoint", "sh", IMAGE_OF(ctr), "/scripts/sync.sh"]
        r = subprocess.run(args, capture_output=True, text=True)
        logs = []
        for line in r.stdout.splitlines():
            try:
                logs.append(json.loads(line))
            except ValueError:
                pass
        return r.returncode, logs, r.stdout + r.stderr

    def rows(where=""):
        r = ch(f"SELECT name, uid, toString(start) AS start, toString(end) AS end, settle_seconds, reason, declared_late, deleted FROM {TABLE} {where} "
               f"ORDER BY uid, synced_at DESC LIMIT 1 BY uid FORMAT JSONEachRow")
        return {j["uid"]: j for j in map(json.loads, r.stdout.splitlines())}

    def snapshot():
        r = ch(f"SELECT * FROM {TABLE} ORDER BY uid, synced_at FORMAT JSONEachRow")
        return r.stdout

    def stats():
        ch("SYSTEM FLUSH LOGS")
        r = ch("SELECT countIf(query_kind = 'Insert'), countIf(query_kind IN ('Create', 'Alter', 'Drop', 'Rename')) FROM system.query_log "
               "WHERE user = 'maintenance_sync' AND type = 'QueryFinish'")
        ins, ddl_n = r.stdout.split()
        return int(ins), int(ddl_n)

    # ---- 2. first sync
    print("== first sync")
    A = win("nightly", "uid-a", "2026-12-02T01:49:00Z", end="2026-12-02T07:02:00Z", created="2026-12-02T01:50:00Z")   # created AFTER start: late, default settle
    B = win("open-one", "uid-b", "2026-12-03T10:00:00Z", settle="1h30m", created="2026-12-03T09:00:00Z")              # open, on time, settle 5400
    C = win("short", "uid-c", "2026-12-04T10:00:00Z", end="2026-12-04T11:00:00Z", settle="0s", created="2026-12-04T09:00:00Z")
    scenario(items=[A, B, C])
    rc, logs, raw = sync()
    got = rows()
    want = {
        "uid-a": ("nightly", "2026-12-02 01:49:00.000", "2026-12-02 07:02:00.000", 600, 1),
        "uid-b": ("open-one", "2026-12-03 10:00:00.000", "\\N", 5400, 0),
        "uid-c": ("short", "2026-12-04 10:00:00.000", "2026-12-04 11:00:00.000", 0, 0),
    }
    check(rc == 0 and set(got) == set(want) and all(
        (got[u]["name"], got[u]["start"], got[u]["end"] if got[u]["end"] is not None else "\\N", got[u]["settle_seconds"], int(got[u]["declared_late"])) == w
        and not got[u]["deleted"] and got[u]["reason"] == "planned work" for u, w in want.items()),
        f"the first sync inserts the three windows: start, end (NULL = open), settle (10m by default, 1h30m = 5400, 0s), declared_late ({rc}, {got})")
    check(any(l.get("msg") == "synced" and l.get("windows") == 3 and l.get("rows_written") == 3 for l in logs), f"and says so ({logs})")
    ins1, ddl1 = stats()
    check(ddl1 == 0, f"no DDL: the job only reads and inserts ({ddl1})")

    # ---- 3. second identical sync
    print("== a second identical sync")
    before = snapshot()
    rc, logs, _ = sync()
    ins2, ddl2 = stats()
    check(rc == 0 and snapshot() == before and ins2 == ins1 and ddl2 == 0,
          f"exit 0, no INSERT (inserts {ins1} -> {ins2}), no DDL ({ddl2}), the table is what it was ({len(before.splitlines())} rows)")
    check(any("in sync" in l.get("msg", "") for l in logs), "and the log says it was in sync")
    # control: a changed object IS written (the check above cannot pass because the script never writes)
    # ---- 4. a changed end
    print("== a changed end")
    OPEN_CLOSED = win("open-one", "uid-b", "2026-12-03T10:00:00Z", end="2026-12-03T12:00:00Z", settle="1h30m", created="2026-12-03T09:00:00Z")
    scenario(items=[A, OPEN_CLOSED, C])
    n_before = len(snapshot().splitlines())
    rc, logs, _ = sync()
    got = rows()
    check(rc == 0 and len(snapshot().splitlines()) == n_before + 1 and got["uid-b"]["end"] == "2026-12-03 12:00:00.000"
          and got["uid-a"]["end"] == "2026-12-02 07:02:00.000" and got["uid-c"]["settle_seconds"] == 0,
          "the open window is closed by ONE new row (latest row = the new end); the old row stays; the others are untouched")
    r = ch(f"SELECT count() FROM {TABLE} WHERE uid = 'uid-b'")
    check(r.stdout.strip() == "2", "the history of the uid is two rows (open, then closed)")
    r = ch(f"SELECT groupArray(synced_at) = arraySort(groupArray(synced_at)) AND count() = uniqExact(synced_at) FROM (SELECT synced_at FROM {TABLE} WHERE uid = 'uid-b' ORDER BY synced_at)")
    check(r.stdout.strip() == "1", "and the new row's synced_at is after the old one's")

    # ---- 5. a removed object
    print("== a removed object")
    scenario(items=[A, OPEN_CLOSED])
    rc, logs, _ = sync()
    got = rows()
    check(rc == 0 and got["uid-c"]["deleted"] is True and got["uid-c"]["name"] == "short" and got["uid-c"]["end"] == "2026-12-04 11:00:00.000"
          and not got["uid-a"]["deleted"] and not got["uid-b"]["deleted"],
          "a window that is gone gets a deleted row (its values kept); the others stay live")
    check(any(l.get("marked_deleted") == 1 for l in logs), f"the log counts it ({logs})")
    rc, logs, _ = sync()
    check(rc == 0 and any("in sync" in l.get("msg", "") for l in logs), "the next identical pass is quiet again (a deleted window is not deleted twice)")
    scenario(items=[A, OPEN_CLOSED, C])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-c"]["deleted"] is False, "a window whose latest row is deleted and that is present again is written live again")

    # ---- 6. a failed list changes nothing; an empty answered list marks deleted
    print("== a failed list changes nothing")
    scenario(items=[A, OPEN_CLOSED, C])
    sync()
    base = snapshot()
    base_rows = rows()
    failures = [
        ("HTTP 500", dict(scenario=dict(status=500)), {}),
        ("HTTP 403", dict(scenario=dict(status=403)), {}),
        ("a wrong token (401)", dict(scenario=dict(items=[])), dict(token_file="not-the-token")),
        ("200 with a proxy's page", dict(scenario=dict(raw="<html>bad gateway</html>")), {}),
        ("200 with a Status object", dict(scenario=dict(raw=json.dumps({"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 200}))), {}),
        ("200 with a list of another kind", dict(scenario=dict(raw=json.dumps({"kind": "PodList", "items": []}))), {}),
        ("200 with an empty body", dict(scenario=dict(raw="")), {}),
        ("no server on that port", dict(scenario=dict(items=[])), dict(api=f"https://{ALIAS}:9")),
        ("a certificate from another CA", dict(scenario=dict(items=[])), dict(api=f"https://{ALIAS}2:8444")),
        ("a server that does not resolve", dict(scenario=dict(items=[])), dict(api="https://no-such-host.test:8443")),
    ]
    for label, sc, kw in failures:
        scenario(**sc["scenario"])
        rc, logs, raw = sync(**kw)
        check(rc == 1 and snapshot() == base and any(l.get("level") == "error" for l in logs),
              f"{label}: exit 1, an error is logged, and the table is byte-for-byte what it was")
    print("== control: an EMPTY list the API answered does mark every window deleted")
    scenario(items=[])
    rc, logs, _ = sync()
    got = rows()
    check(rc == 0 and all(got[u]["deleted"] is True for u in base_rows) and len(snapshot().splitlines()) == len(base.splitlines()) + 3,
          "zero objects, answered with 200: all three windows get a deleted row (so the failures above were refused for being failures, not for being empty)")
    # ---- 8. no window at all
    print("== no window at all, and the kind not served")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(items=[])
    rc, logs, _ = sync()
    check(rc == 0 and snapshot() == "" and any("in sync" in l.get("msg", "") for l in logs), "no window and no row: exit 0, nothing written")
    # ---- 7. kind not served
    scenario(items=[A, OPEN_CLOSED])
    sync()
    base = snapshot()
    scenario(status=404)
    rc, logs, _ = sync()
    # the fake answers 404 with a Status object for the list path when the scenario says so
    check(rc == 0 and snapshot() == base and any("not served" in l.get("msg", "") for l in logs),
          "404 (the kind is not served): exit 0, 'not served' in the log, and the live windows stored earlier are NOT marked deleted")
    (state / "scenario.json").unlink()
    rc, logs, _ = sync(api=f"https://{ALIAS}:8443")
    # ---- 9. unreadable objects
    print("== objects that cannot be read exactly")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(items=[A])
    sync()
    base = snapshot()
    bad = {
        "an end that does not parse": win("typo", "uid-x", "2026-12-05T10:00:00Z", end="tomorrow morning"),
        "a settle that does not parse": win("typo", "uid-x", "2026-12-05T10:00:00Z", end="2026-12-05T11:00:00Z", settle="ten minutes"),
        "no start": {"apiVersion": "observability.krateo.io/v1alpha1", "kind": "MaintenanceWindow",
                     "metadata": {"name": "typo", "uid": "uid-x", "creationTimestamp": "2026-12-05T09:00:00Z"}, "spec": {"reason": "x"}},
        "no uid": {**win("typo", "", "2026-12-05T10:00:00Z")},
    }
    for label, obj in bad.items():
        scenario(items=[A, OPEN_CLOSED, obj])
        rc, logs, _ = sync()
        check(rc == 1 and snapshot() == base, f"{label}: exit 1 and the good objects of the same list are not written either")
    scenario(items=[A, win("fine", "uid-y", "2026-12-05T10:00:00Z", end="2026-12-05T11:00:00Z", settle="1.5m")])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-y"]["settle_seconds"] == 90, "control: a settle with a fraction (1.5m) reads as 90 s")
    scenario(items=[A])
    rc, _, _ = sync(table="default.no_such_table")
    check(rc == 1 and snapshot() != "", "the table missing: exit 1 (retry next run) and nothing was created")
    r = ch("SELECT count() FROM system.tables WHERE name = 'no_such_table'")
    check(r.stdout.strip() == "0", "no table was created by the job")

    # ---- 10. least privilege
    print("== what maintenance_sync may do")
    for label, sql in (("CREATE TABLE", "CREATE TABLE default.x (a UInt8) ENGINE = Memory"),
                       ("ALTER ADD COLUMN", f"ALTER TABLE {TABLE} ADD COLUMN z UInt8"),
                       ("ALTER DELETE", f"ALTER TABLE {TABLE} DELETE WHERE 1"),
                       ("DROP TABLE", f"DROP TABLE {TABLE}"),
                       ("TRUNCATE", f"TRUNCATE TABLE {TABLE}"),
                       ("SELECT of another table", "SELECT * FROM default.some_other_table"),
                       ("INSERT into another table", "INSERT INTO default.some_other_table VALUES (1)")):
        r = ch(sql, user="maintenance_sync", password=pw)
        check(r.returncode != 0 and "ACCESS_DENIED" in r.stderr, f"{label} is refused")
    r = ch(f"SELECT count() FROM {TABLE}", user="maintenance_sync", password=pw)
    check(r.returncode == 0, "SELECT on the table works")

    # ---- 11. a clock behind the stored rows
    print("== a clock behind")
    ch(f"TRUNCATE TABLE {TABLE}")
    ch(f"INSERT INTO {TABLE} VALUES ('nightly','uid-a','2026-12-02 01:49:00',NULL,600,'planned work','2026-12-02 01:50:00',1,0,'2099-01-01 00:00:00')")
    scenario(items=[win("nightly", "uid-a", "2026-12-02T01:49:00Z", end="2026-12-02T07:02:00Z", created="2026-12-02T01:50:00Z")])
    rc, _, _ = sync()
    r = ch(f"SELECT argMax(toString(end), synced_at), count() FROM {TABLE}")
    check(rc == 0 and r.stdout.split("\t")[0].strip() == "2026-12-02 07:02:00.000" and r.stdout.strip().endswith("2"),
          "a stored row stamped far in the future does not hide a newer state: the new row is stamped after it")
    print(f"\n{'ALL OK' if not fails else f'{fails} FAILED'}")
    return 1 if fails else 0


def IMAGE_OF(ctr):
    """The image the chart runs, as docker names it locally."""
    return ctr["image"].replace("docker.io/", "", 1)


if __name__ == "__main__":
    sys.exit(main())
