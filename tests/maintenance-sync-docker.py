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
     a typo must not turn a window into an open one. The table missing fails the pass (the schema applier makes it) and writes nothing,
     EXCEPT when the kind is confirmed not served: then the pass has nothing to do and exits 0 with one WARN (table missing, ClickHouse down).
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
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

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


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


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
    name = "krateo-system-obs-maintenance-sync"   # <namespace>-<release>-maintenance-sync: two releases cannot collide. The CronJob is <release>-maintenance-sync
    cr = next(d for d in docs if d["kind"] == "ClusterRole" and d["metadata"]["name"] == name)
    check(cr["rules"] == [{"apiGroups": ["observability.krateo.io"], "resources": ["maintenancewindows"], "verbs": ["list"]}],
          f"the ClusterRole is `list` on maintenancewindows.observability.krateo.io and nothing else ({cr['rules']})")
    crb = next(d for d in docs if d["kind"] == "ClusterRoleBinding" and d["metadata"]["name"] == name)
    check(crb["subjects"] == [{"kind": "ServiceAccount", "name": name, "namespace": "krateo-system"}] and crb["roleRef"]["name"] == name,
          "bound to the job's own ServiceAccount only")
    r2 = subprocess.run(["helm", "template", "second", str(CHART), "-n", "other-ns"], capture_output=True, text=True)
    other = {(d["kind"], d["metadata"]["name"]) for d in yaml.safe_load_all(r2.stdout) if d}
    check(r2.returncode == 0 and ("ClusterRole", "other-ns-second-maintenance-sync") in other and ("ClusterRole", name) not in other
          and ("ClusterRoleBinding", "other-ns-second-maintenance-sync") in other,
          "the cluster-scoped names carry the namespace and the release name: a second release in the same cluster does not collide")
    cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"] == "obs-maintenance-sync")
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

    pw = "p" + secrets.token_urlsafe(18)  # begins with a letter: a client reads an argument that begins with "-" as an option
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
        args = ["docker", "exec", CH, "clickhouse-client"]
        if user:
            args += ["--user", user, f"--password={password}"]  # one argument, whatever the password begins with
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

    def sync_proc(api=f"https://{ALIAS}:8443", token_file=None, table=TABLE, timeout=None, ch_host="ch", deadline=12, password=None):
        """Starts one pass of the rendered script as the chart runs it. `deadline` is MW_DEADLINE_SECONDS (the Job's activeDeadlineSeconds): the
        default is short so that a pass that cannot succeed gives up quickly; the retries are bounded by it, as in the chart (120 there)."""
        (jobtok / "token").write_text(token_file or "test-token\n")
        args = ["docker", "run", "--rm", "--network", NET, "--user", "101:101", "--read-only", "--tmpfs", "/work:rw,mode=1777",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "-v", f"{scripts}:/scripts:ro", "-v", f"{jobtok}:/var/run/secrets/kubernetes.io/serviceaccount:ro",
                "-e", f"CH_HOST={ch_host}", "-e", "CH_USER=maintenance_sync", "-e", f"CLICKHOUSE_PASSWORD={password or pw}", "-e", f"KUBE_API={api}",
                "-e", f"MW_TABLE={table}", "-e", f"WORK={env['WORK']}", "-e", f"KUBE_TIMEOUT={timeout or 20}", "-e", f"MW_DEADLINE_SECONDS={deadline}",
                "--entrypoint", "sh", IMAGE_OF(ctr), "/scripts/sync.sh"]
        return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def finish(proc):
        out, err = proc.communicate()
        logs = []
        for line in out.splitlines():
            try:
                logs.append(json.loads(line))
            except ValueError:
                pass
        return proc.returncode, logs, out + err

    def sync(**kw):
        """One pass. Returns (exit code, the JSON log lines, everything printed)."""
        return finish(sync_proc(**kw))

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
        ("an API that does not answer in time", dict(scenario=dict(items=[], hang=8)), dict(timeout=2)),
        ("a failure on the SECOND page (the first alone lacks two windows)", dict(scenario=dict(pages=[[A], [OPEN_CLOSED, C]], fail_page=1)), {}),
        ("a list of 404 whose discovery fails", dict(scenario=dict(status=404, discovery_status=500)), {}),
        ("a list of 404 whose discovery is a proxy's page", dict(scenario=dict(status=404, discovery_raw="<html>not found</html>")), {}),
        ("a list of 404 that discovery contradicts (the kind IS served)", dict(scenario=dict(status=404)), {}),
    ]
    for label, sc, kw in failures:
        scenario(**sc["scenario"])
        t0 = time.time()
        rc, logs, raw = sync(**kw)
        dt_ = time.time() - t0
        check(rc == 1 and snapshot() == base and any(l.get("level") == "error" for l in logs),
              f"{label}: exit 1, an error is logged, and the table is byte-for-byte what it was" + ("" if rc == 1 else f" (exit {rc} after {dt_:.1f}s, scenario {sc['scenario']}: {raw[-400:]})"))
    print("== control: an EMPTY list the API answered does mark every window deleted")
    scenario(items=[])
    rc, logs, raw = sync()
    got = rows()
    check(rc == 0 and all(got[u]["deleted"] is True for u in base_rows) and len(snapshot().splitlines()) == len(base.splitlines()) + 3,
          "zero objects, answered with 200: all three windows get a deleted row (so the failures above were refused for being failures, not for being empty)"
          + f" [rc={rc}, deleted per base uid={ {u: got.get(u, {}).get('deleted') for u in base_rows} }, snapshot lines={len(snapshot().splitlines())} vs base+3={len(base.splitlines()) + 3}, output tail: {raw[-400:]!r}]")
    # ---- 8. no window at all, pages
    print("== no window at all, and a list in pages")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(items=[])
    rc, logs, _ = sync()
    check(rc == 0 and snapshot() == "" and any("in sync" in l.get("msg", "") for l in logs), "no window and no row: exit 0, nothing written")
    scenario(pages=[[A], [OPEN_CLOSED], [C]])
    rc, logs, _ = sync()
    check(rc == 0 and set(rows()) == {"uid-a", "uid-b", "uid-c"} and any(l.get("windows") == 3 for l in logs),
          "a list of three pages (the continue token needs URL-encoding) is read to the end: all three windows")
    scenario(pages=[[A], [OPEN_CLOSED]])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-c"]["deleted"] is True and not rows()["uid-a"]["deleted"],
          "a window missing from a COMPLETE paged list is marked deleted (the failure on page two above changed nothing)")
    # ---- 7. the kind is not served: decided by discovery
    print("== the kind is not served")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(served=False)
    rc, logs, raw = sync()
    check(rc == 0 and snapshot() == "" and any("not served" in l.get("msg", "") for l in logs),
          f"never served, nothing stored: exit 0, 'not served' in the log, nothing written [rc={rc}, tail: {raw[-400:]!r}]")
    open_b = win("open-one", "uid-b", "2026-12-03T10:00:00Z", settle="1h30m", created="2026-12-03T09:00:00Z")
    for label, sc in (("the group is gone from discovery (a CRD removed)", dict(served=False)),
                      ("the group is served but not the resource", dict(resource_missing=True))):
        ch(f"TRUNCATE TABLE {TABLE}")
        scenario(items=[A, open_b])
        sync()
        scenario(**sc)
        rc, logs, _ = sync()
        got = rows()
        check(rc == 0 and all(got[u]["deleted"] is True for u in ("uid-a", "uid-b")) and any(l.get("marked_deleted") == 2 for l in logs)
              and any("not served" in l.get("msg", "") for l in logs),
              f"{label}: the kind is absent, so the OPEN window and the closed one are marked deleted (an open window must stop excluding), one INFO line")
        rc, logs, _ = sync()
        check(rc == 0 and any("in sync" in l.get("msg", "") for l in logs), f"{label}: the next pass is quiet")
    scenario(items=[A, open_b])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-b"]["deleted"] is False, "and the kind coming back writes the windows live again")
    # ---- 4b. an end moved earlier
    print("== an end moved earlier after a sync: the earlier end wins")
    ch(f"TRUNCATE TABLE {TABLE}")
    late = win("moved", "uid-m", "2026-12-06T10:00:00Z", end="2026-12-06T12:00:00Z", settle="0s", created="2026-12-06T09:00:00Z")
    early = win("moved", "uid-m", "2026-12-06T10:00:00Z", end="2026-12-06T11:00:00Z", settle="0s", created="2026-12-06T09:00:00Z")
    scenario(items=[late])
    sync()
    scenario(items=[early])
    rc, _, _ = sync()
    r = ch(f"SELECT count(), toString(max(end)) FROM {TABLE} WHERE uid = 'uid-m'")
    check(rc == 0 and rows()["uid-m"]["end"] == "2026-12-06 11:00:00.000" and r.stdout.split("\t")[0] == "2" and r.stdout.split("\t")[1].strip() == "2026-12-06 12:00:00.000",
          "the stored latest row has the EARLIER end (11:00) while max(end) over the history is 12:00: a reader taking max(end) would be wrong, the fixture can tell")
    # ---- 9. unreadable objects
    print("== objects that cannot be read exactly")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(items=[A, OPEN_CLOSED, C])
    sync()
    stored_b = ch(f"SELECT * FROM {TABLE} WHERE uid = 'uid-b' FORMAT JSONEachRow").stdout
    bad = {
        "an end that does not parse": win("open-one", "uid-b", "2026-12-03T10:00:00Z", end="tomorrow morning"),
        "a settle that does not parse": win("open-one", "uid-b", "2026-12-03T10:00:00Z", end="2026-12-03T11:00:00Z", settle="ten minutes"),
        "a settle over 24 h": win("open-one", "uid-b", "2026-12-03T10:00:00Z", end="2026-12-03T11:00:00Z", settle="2000000h"),
        "a settle of 25h": win("open-one", "uid-b", "2026-12-03T10:00:00Z", end="2026-12-03T11:00:00Z", settle="25h"),
        "no start": {"apiVersion": "observability.krateo.io/v1alpha1", "kind": "MaintenanceWindow",
                     "metadata": {"name": "open-one", "uid": "uid-b", "creationTimestamp": "2026-12-05T09:00:00Z"}, "spec": {"reason": "x"}},
    }
    C_NEW = win("short", "uid-c", "2026-12-04T10:00:00Z", end="2026-12-04T10:30:00Z", settle="0s", created="2026-12-04T09:00:00Z")
    for label, obj in bad.items():
        scenario(items=[A, obj, C_NEW])
        rc, logs, _ = sync()
        warn = [l for l in logs if "cannot be read" in l.get("msg", "")]
        check(rc == 1 and rows()["uid-c"]["end"] == "2026-12-04 10:30:00.000" and not rows()["uid-b"]["deleted"]
              and ch(f"SELECT * FROM {TABLE} WHERE uid = 'uid-b' FORMAT JSONEachRow").stdout == stored_b
              and warn and warn[0].get("objects") == "open-one",
              f"{label}: the other objects ARE synced (uid-c changed), the bad one keeps its stored row (not updated, not deleted), it is named in the log, and the pass exits 1")
        scenario(items=[A, OPEN_CLOSED, C])
        sync()  # back to the original C for the next case
    scenario(items=[A, win("nameless", "uid-z", "2026-12-05T10:00:00Z", end="2026-12-05T11:00:00Z", settle="0")])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-z"]["settle_seconds"] == 0, "control: a settle of \"0\" (a valid Go duration) reads as 0 s")
    scenario(items=[A, win("fine", "uid-y", "2026-12-05T10:00:00Z", end="2026-12-05T11:00:00Z", settle="1.5m"), win("full", "uid-f", "2026-12-05T10:00:00Z", settle="24h")])
    rc, _, _ = sync()
    check(rc == 0 and rows()["uid-y"]["settle_seconds"] == 90 and rows()["uid-f"]["settle_seconds"] == 86400, "control: 1.5m reads as 90 s and 24h (the bound) as 86400")
    scenario(items=[A])
    rc, _, _ = sync(table="default.no_such_table")
    check(rc == 1 and snapshot() != "", "the table missing: exit 1 (retry next run) and nothing was created")
    r = ch("SELECT count() FROM system.tables WHERE name = 'no_such_table'")
    check(r.stdout.strip() == "0", "no table was created by the job")
    # The kind confirmed NOT served and the store not ready (an upgrade before the schema pass, ClickHouse down): nothing to do, so exit 0 with
    # one WARN and no change; where the kind IS served the same failures above stay exit 1.
    before = snapshot()
    for kind_label, sc in (("the group gone from discovery", dict(served=False)), ("the resource missing from the group", dict(resource_missing=True))):
        scenario(**sc)
        for why, kw in (("the table does not exist", dict(table="default.no_such_table")), ("ClickHouse is unreachable", dict(ch_host="no-such-ch.test"))):
            rc, logs, raw = sync(**kw)
            warns = [l for l in logs if l.get("level") == "warn" and "nothing to do" in l.get("msg", "")]
            check(rc == 0 and len(warns) == 1 and not any(l.get("level") == "error" for l in logs) and snapshot() == before,
                  f"{kind_label} and {why}: exit 0, one WARN naming why, nothing changed" + ("" if rc == 0 else f" (exit {rc}: {raw[-300:]})"))
    scenario(items=[A])
    rc, logs, _ = sync(ch_host="no-such-ch.test")
    check(rc == 1 and any(l.get("level") == "error" for l in logs), "the kind SERVED and ClickHouse unreachable: still exit 1")
    # ---- 9b. times beyond what the store can sensibly hold
    print("== times out of range are clamped, visibly")
    ch(f"TRUNCATE TABLE {TABLE}")
    far = [win("far-end", "uid-1", "2026-12-07T10:00:00Z", end="9999-12-31T23:59:59Z"),
           win("far-start", "uid-2", "9999-01-01T00:00:00Z", end="9999-12-31T23:59:59Z"),
           win("year-one", "uid-3", "0001-01-01T00:00:00Z", end="2026-12-07T11:00:00Z"),
           win("in-2262", "uid-4", "2262-06-01T00:00:00Z", end="2299-12-31T23:59:59Z")]
    scenario(items=far)
    rc, logs, _ = sync()
    got = rows()
    check(rc == 0 and got["uid-1"]["end"] == "2200-01-01 00:00:00.000" and got["uid-2"]["start"] == "2200-01-01 00:00:00.000"
          and got["uid-2"]["end"] == "2200-01-01 00:00:00.000" and got["uid-3"]["start"] == "1970-01-01 00:00:00.000"
          and got["uid-4"]["start"] == "2200-01-01 00:00:00.000" and got["uid-1"]["start"] == "2026-12-07 10:00:00.000",
          f"an end in 9999, a start in 9999, a start in year 1 and a time in 2262 are stored as 2200-01-01 or 1970-01-01 ({ {u: (g['start'], g['end']) for u, g in got.items()} })")
    warn = [l for l in logs if "clamped" in l.get("msg", "")]
    check(warn and set(warn[0]["objects"].split(",")) == {"far-end:end", "far-start:start+end", "year-one:start", "in-2262:start+end"},
          f"and the pass names each object and field in a WARN line ({warn})")
    scenario(items=far)
    rc, logs, _ = sync()
    check(rc == 0 and any("in sync" in l.get("msg", "") for l in logs), "the clamped values are stable: the next pass writes nothing")
    # ---- 9c. declared_late
    print("== declared_late")
    ch(f"TRUNCATE TABLE {TABLE}")
    def with_status(w, late):
        w = json.loads(json.dumps(w))
        w["status"] = {"declaredLate": late}
        return w
    scenario(items=[with_status(win("p", "uid-p", "2026-12-08T10:00:00Z", created="2026-12-08T10:00:00Z"), False),   # created at start: by creationTimestamp > start would be false anyway
                    with_status(win("q", "uid-q", "2026-12-08T10:00:00Z", created="2026-12-08T09:00:00Z"), True),     # created before start, the provider says late
                    with_status(win("r", "uid-r", "2026-12-08T10:00:00Z", created="2026-12-08T11:00:00Z"), False),    # created after start, the provider says not late
                    win("s", "uid-s", "2026-12-08T10:00:00Z", created="2026-12-08T11:00:00Z")])                      # no status: compared
    rc, _, _ = sync()
    got = rows()
    check(rc == 0 and [got[u]["declared_late"] for u in ("uid-p", "uid-q", "uid-r", "uid-s")] == [False, True, False, True],
          "declared_late is the provider's status.declaredLate when the object has it, and creationTimestamp > start only when it has no status")

    # ---- 9d. the store is not ready: retries within the same pass
    print("== the store is not ready (a ClickHouse pod being replaced, the schema Job not through yet)")
    ch(f"TRUNCATE TABLE {TABLE}")
    scenario(items=[A, OPEN_CLOSED, C])
    # (a) ClickHouse is DOWN when the pass starts and comes up in the middle of it: the pass succeeds, in one run.
    sh("docker", "stop", CH)
    t0 = time.time()
    proc = sync_proc(deadline=90)
    time.sleep(12)
    sh("docker", "start", CH)
    rc, logs, raw = finish(proc)
    dt_a = time.time() - t0
    for _ in range(90):
        if ch("SELECT 1").stdout.strip() == "1":
            break
        time.sleep(1)
    tries = [l for l in logs if "trying again" in l.get("msg", "")]
    check(rc == 0 and len(rows()) == 3 and tries and any(l.get("msg") == "synced" and l.get("rows_written") == 3 for l in logs),
          f"ClickHouse down at the start, up 12 s later: ONE pass retried ({len(tries)} times, {dt_a:.0f} s), then synced the three windows and exited 0 [rc={rc}: {raw[-300:]}]")
    check(all("error" in l for l in tries) and any(re.search(r"Code: (209|210|198)", l.get("error", "")) for l in tries),
          f"each retry names the error that caused it, a connection-class code ({[l.get('error') for l in tries][:3]})")
    # (b) the table does not exist when the pass starts (UNKNOWN_TABLE, 60) and is created in the middle of it
    ch(f"TRUNCATE TABLE {TABLE}")
    ch("DROP TABLE IF EXISTS default.mw_late")
    proc = sync_proc(table="default.mw_late", deadline=60)
    time.sleep(5)
    r = ch(ddl.replace("default.krateo_maintenance_windows", "default.mw_late"))
    r2 = ch(f"GRANT SELECT, INSERT ON default.mw_late TO maintenance_sync")
    rc, logs, raw = finish(proc)
    tries = [l for l in logs if "trying again" in l.get("msg", "")]
    n_late = ch("SELECT count() FROM default.mw_late").stdout.strip()
    check(r.returncode == 0 and r2.returncode == 0 and rc == 0 and tries and n_late == "3" and any("60" in l.get("error", "") for l in tries),
          f"the table missing (60 UNKNOWN_TABLE) when the pass starts and made 5 s later: the same pass retries and writes the three windows [rc={rc}, rows={n_late}, {raw[-200:]}]")
    ch("DROP TABLE default.mw_late")
    # (c) a failure that persists: exit 1, inside the deadline, after more than one attempt
    scenario(items=[A, OPEN_CLOSED, C])
    before = snapshot()
    sh("docker", "stop", CH)
    t0 = time.time()
    rc, logs, raw = sync(deadline=25)
    dt_c = time.time() - t0
    errs = [l for l in logs if l.get("level") == "error"]
    sh("docker", "start", CH)
    for _ in range(90):
        if ch("SELECT 1").stdout.strip() == "1":
            break
        time.sleep(1)
    check(rc == 1 and dt_c < 25 and errs and errs[-1].get("attempts", 0) >= 2 and snapshot() == before,
          f"ClickHouse down for the whole pass: exit 1 after {dt_c:.0f} s (inside the 25 s deadline, margin kept), {errs[-1].get('attempts') if errs else None} attempts, nothing changed [rc={rc}: {raw[-300:]}]")
    # (d) the same, with the chart's own default deadline of 120 s: the time is bounded by it (checked on a short pass above; here only the arithmetic of the render)
    check(next(e for e in ctr["env"] if e["name"] == "MW_DEADLINE_SECONDS")["value"] == "120",
          "the CronJob passes its own activeDeadlineSeconds (120) to the script as MW_DEADLINE_SECONDS")
    # (e) a non-retryable error fails at once: no retry, one attempt, quickly
    for label, kw in (("a table the user may not read (ACCESS_DENIED)", dict(table="default.some_other_table")),
                      ("a wrong password (AUTHENTICATION_FAILED)", dict(password="wrong-password"))):
        t0 = time.time()
        rc, logs, raw = sync(deadline=60, **kw)
        dt_e = time.time() - t0
        check(rc == 1 and dt_e < 20 and not any("trying again" in l.get("msg", "") for l in logs) and any(l.get("attempts") == 1 for l in logs),
              f"{label}: exit 1 at once ({dt_e:.0f} s of a 60 s deadline), one attempt, no retry [rc={rc}: {raw[-300:]}]")
    # (f) a Kubernetes API that cannot be reached is retried too, then fails: exit 1, inside the deadline; an HTTP status is not retried
    scenario(items=[A])
    t0 = time.time()
    rc, logs, raw = sync(api=f"https://{ALIAS}:9", deadline=20)
    dt_f = time.time() - t0
    check(rc == 1 and dt_f < 20 and any("the Kubernetes API is not reachable" in l.get("msg", "") for l in logs) and snapshot() == before,
          f"no server on the API's port: retried within the pass, exit 1 after {dt_f:.0f} s (deadline 20), nothing changed [rc={rc}: {raw[-200:]}]")
    scenario(status=500)
    rc, logs, raw = sync(deadline=60)
    check(rc == 1 and not any("trying again" in l.get("msg", "") or "not reachable" in l.get("msg", "") for l in logs), "an HTTP 500 from the API is not retried: exit 1 at once")
    scenario(items=[A, OPEN_CLOSED, C])
    rc, _, _ = sync(api=f"https://{ALIAS}2:8444", deadline=60)
    check(rc == 1, "a certificate from another CA is not retried (it would not become right by waiting): exit 1")

    # ---- 10. least privilege
    print("== what maintenance_sync may do")

    def why(r, *hide):
        """The end of a check's message when it fails: the return code and the first line of stderr, without the passwords."""
        line = next((x for x in r.stderr.splitlines() if x.strip()), "nothing on stderr")
        for h in hide:
            line = line.replace(h, "***")
        return f" [rc={r.returncode}: {line[:300]}]"
    for label, sql in (("CREATE TABLE", "CREATE TABLE default.x (a UInt8) ENGINE = Memory"),
                       ("ALTER ADD COLUMN", f"ALTER TABLE {TABLE} ADD COLUMN z UInt8"),
                       ("ALTER DELETE", f"ALTER TABLE {TABLE} DELETE WHERE 1"),
                       ("DROP TABLE", f"DROP TABLE {TABLE}"),
                       ("TRUNCATE", f"TRUNCATE TABLE {TABLE}"),
                       ("SELECT of another table", "SELECT * FROM default.some_other_table"),
                       ("INSERT into another table", "INSERT INTO default.some_other_table VALUES (1)")):
        r = ch(sql, user="maintenance_sync", password=pw)
        good = r.returncode != 0 and "ACCESS_DENIED" in r.stderr
        check(good, f"{label} is refused" + ("" if good else why(r, pw)))
    r = ch(f"SELECT count() FROM {TABLE}", user="maintenance_sync", password=pw)
    check(r.returncode == 0, "SELECT on the table works" + ("" if r.returncode == 0 else why(r, pw)))
    # a password that begins with "-": one argument (--password=...) logs in, two arguments do not
    dash = "-abc" + secrets.token_hex(8)
    r = ch(f"CREATE USER dash_login IDENTIFIED BY '{dash}'")
    check(r.returncode == 0, "(setup) a user whose password begins with a dash" + ("" if r.returncode == 0 else why(r, dash)))
    r = ch("SELECT currentUser()", user="dash_login", password=dash)
    good = r.returncode == 0 and r.stdout.strip() == "dash_login"
    check(good, "a password that begins with a dash logs in as one argument" + ("" if good else why(r, dash)))
    r = subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "dash_login", "--password", dash, "--query", "SELECT 1"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    check(r.returncode != 0, "control: the same password as an argument of its own is read as an option" + why(r, dash, dash[1:]))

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
