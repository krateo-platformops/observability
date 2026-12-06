#!/usr/bin/env python3
"""otel-dedup-window (krateo-observability 0.1.87), end to end: the chart's real job and user, ClickHouse 26.10.3.7, the real exporter.

Rendered here, not copied: charts/krateo-observability's ClickHouseCluster users.d YAML and startup_scripts, and its otel-dedup-window
ConfigMap (run.sh) and CronJob env. Run in Docker: ClickHouse 26.10.3.7 (what krateo-057 runs) with those users, the collector's
clickhouse exporter (otel/opentelemetry-collector-contrib 0.158.0, the collectors' appVersion, create_schema true) making the tables
the way the collector charts do, and the chart's own client image running run.sh as uid 65534 on a read-only root.

  1. FRESH INSTALL. ClickHouse is up with its startup scripts and no otel_* table. The job runs: exit 0, nothing to change (a missing table
     is not an error). The exporter then creates the tables (after the startup scripts, as in a real install): the seven collector
     tables AND krateo_audit, with no window (the control). The next run sets the window on exactly the seven, and not on krateo_audit.
  2. UPGRADE over tables created without the setting: the window is reset on every table (what a pre-0.1.87 install holds), the job runs and
     every one of the seven shows it again; an older value (the window 100) is replaced by the chart's. A second run changes nothing.
  3. The user. otel_dedup's SHOW GRANTS is ALTER SETTINGS on exactly the seven tables; ALTER on krateo_audit is refused (497), and so are
     SELECT, INSERT, DROP and another setting.
  4. The regression. The same block inserted twice leaves ONE copy; a second block that shares one row with the first is kept whole (that
     row twice, by design: it is another insert); with async_insert=1 and async_insert_deduplicate=0, as the exporter forces, the same
     holds. The control: krateo_audit has no window, and the same block inserted twice is stored twice.
  5. SHOW CREATE TABLE of the seven shows the window in its SETTINGS, and the table's other settings (index_granularity,
     ttl_only_drop_parts) and its TTL are still there.
Credentials are generated here and never printed.

Run: python3 tests/otel-dedup-window-docker.py [repo-root]
Exit 0 = every check passed.
"""
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
COLLECTOR_IMAGE = "otel/opentelemetry-collector-contrib:0.158.0"
PID = os.getpid()
NET, CH_NAME, COLL_NAME = f"dedup-net-{PID}", f"dedup-ch-{PID}", f"dedup-coll-{PID}"
SEVEN = ["otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
         "otel_metrics_exponential_histogram", "otel_metrics_summary"]
failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        failures.append(msg)
    return ok


spec = importlib.util.spec_from_file_location("chusers", ROOT / "tests/clickhouse-users-docker.py")
sys.path.insert(0, str(ROOT / "tests"))
chusers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chusers)
ch, wait_ready, free_port = chusers.ch, chusers.wait_ready, chusers.free_port


def sh(*cmd, **kw):
    return subprocess.run(list(cmd), capture_output=True, text=True, **kw)


def helm():
    r = sh("helm", "template", "t", str(ROOT / "charts/krateo-observability"), "-n", "krateo-system")
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit("helm template failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def window_of(port, table):
    """The window a table holds, from system.tables (None: it holds none)."""
    ok, out = ch(port, f"SELECT engine_full FROM system.tables WHERE database = 'default' AND name = '{table}' FORMAT TSVRaw")
    m = re.search(r"non_replicated_deduplication_window = (\d+)", out) if ok else None
    return int(m.group(1)) if m else None


ROWS = [{"Timestamp": f"2026-12-06 10:00:0{i}.000000000", "ServiceName": "dedup-test", "SeverityText": "INFO",
         "Body": f"line {n}"} for i, n in enumerate("ABCD")]


def block(*idx):
    return "\n".join(json.dumps(ROWS[i]) for i in idx)


def insert(port, table, rows, settings=""):
    cols = "Timestamp, ServiceName, SeverityText, Body"
    return ch(port, f"INSERT INTO default.{table} ({cols}) {settings} FORMAT JSONEachRow\n" + rows)


def main():
    docs = helm()
    chc = next(d for d in docs if d["kind"] == "ClickHouseCluster")
    euc = chc["spec"]["settings"]["extraUsersConfig"]
    startup = chc["spec"]["settings"]["extraConfig"]["startup_scripts"]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "otel-dedup-window-scripts")
    cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"] == "otel-dedup-window")
    container = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    image = container["image"]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    WINDOW = int(env["WINDOW"])
    check(WINDOW == 30000, f"the chart's default window is 30000 ({WINDOW})")
    check(image == "clickhouse/clickhouse-server:26.10.3.7", f"the job runs the server image the cluster runs ({image})")
    check("otel_dedup" in euc["users"] and len(euc["users"]["otel_dedup"]["grants"]) == 1, "krateo-observability renders user otel_dedup with exactly one grants item")
    check(not any("non_replicated_deduplication_window" in s.get("query", "") for s in startup["scripts"]),
          "no startup script touches the window (it would run before the exporter has made the tables)")
    check(cm["data"]["run.sh"].count("krateo_") == 0, "the job's script names no krateo_* table")

    work = pathlib.Path(tempfile.mkdtemp(prefix="otel-dedup-"))
    os.chmod(work, 0o755)
    pws = {u: secrets.token_urlsafe(24) for u in chusers.USERS}
    pws["default"] = secrets.token_urlsafe(24)
    usersd, configd, envfile, script = work / "users.yaml", work / "config.yaml", work / "env", work / "run.sh"
    usersd.write_text(yaml.safe_dump(euc, sort_keys=True))
    configd.write_text(yaml.safe_dump({"startup_scripts": startup}, sort_keys=True))
    script.write_text(cm["data"]["run.sh"])
    for p in (usersd, configd, script):
        os.chmod(p, 0o755)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        for u, (var, *_r) in chusers.USERS.items():
            f.write(f"{var}={hashlib.sha256(pws[u].encode()).hexdigest()}\n")
        f.write(f"{chusers.DEFAULT_PW[0]}={hashlib.sha256(pws['default'].encode()).hexdigest()}\n")
        f.write(f"{chusers.DEFAULT_OPEN_VAR}={hashlib.sha256(b'').hexdigest()}\n")
        f.write("CLICKHOUSE_SKIP_USER_SETUP=1\n")
    jobenv = work / "job.env"
    fd = os.open(jobenv, os.O_WRONLY | os.O_CREAT, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write("CH_USER=otel_dedup\n")
        f.write(f"CH_PASSWORD={pws['otel_dedup']}\n")
    (work / "coll.yaml").write_text(yaml.safe_dump({
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "exporters": {
            "clickhouse": {"endpoint": "tcp://dedup-ch:9000", "database": "default", "logs_table_name": "otel_logs",
                           "traces_table_name": "otel_traces", "metrics_table_name": "otel_metrics", "create_schema": True, "ttl": "168h"},
            "clickhouse/audit": {"endpoint": "tcp://dedup-ch:9000", "database": "default", "logs_table_name": "krateo_audit",
                                 "create_schema": True, "ttl": "8760h"}},
        "service": {"pipelines": {
            "logs": {"receivers": ["otlp"], "exporters": ["clickhouse", "clickhouse/audit"]},
            "traces": {"receivers": ["otlp"], "exporters": ["clickhouse"]},
            "metrics": {"receivers": ["otlp"], "exporters": ["clickhouse"]}}}}))
    os.chmod(work / "coll.yaml", 0o644)

    port = free_port()
    seq = [0]

    def run_job(window=WINDOW):
        """The CronJob's container: the chart's run.sh, the otel_dedup login only, uid 65534, read-only root."""
        seq[0] += 1
        r = sh("docker", "run", "--rm", "--name", f"dedup-job-{PID}-{seq[0]}", "--network", NET, "--user", "65534", "--read-only",
               "--tmpfs", "/work:rw,mode=1777", "--env-file", str(jobenv), "-v", f"{script}:/scripts/run.sh:ro",
               "-e", "CH_HOST=dedup-ch", "-e", "CH_PORT=9000", "-e", f"WINDOW={window}", image, "sh", "/scripts/run.sh", timeout=180)
        logs = []
        for l in r.stdout.splitlines():
            try:
                logs.append(json.loads(l))
            except ValueError:
                logs.append({"unparsed": l})
        return r.returncode, logs, r.stderr

    started = []
    try:
        sh("docker", "network", "create", NET)
        started.append(NET)
        subprocess.run(["docker", "run", "-d", "--name", CH_NAME, "--network", NET, "--network-alias", "dedup-ch", "-p", f"127.0.0.1:{port}:8123",
                        "--env-file", str(envfile),
                        "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro",
                        "-v", f"{configd}:/etc/clickhouse-server/config.d/99-extra-config.yaml:ro", chusers.IMAGE],
                       check=True, capture_output=True)
        started.append(CH_NAME)
        if not check(wait_ready(port), "ClickHouse answers"):
            return
        # ------------------------------------------------------------------------------- 1. fresh install --
        check(ch(port, "SELECT value FROM system.metrics WHERE metric = 'StartupScriptsExecutionState'") == (True, "1"), "[ch] startup scripts succeeded")
        check(ch(port, "SELECT count() FROM system.tables WHERE database = 'default' AND name LIKE 'otel\\\\_%'") == (True, "0"),
              "[ch] fresh install: no otel_* table when the startup scripts have run")
        rc, logs, err = run_job()
        check(rc == 0 and [l.get("msg") for l in logs] == ["nothing to change"] and not any(l.get("level") == "error" for l in logs),
              f"FRESH: the job with no table: exit 0, 'nothing to change', no error ({rc}, {[l.get('msg') for l in logs]} {err[:100]})")
        subprocess.run(["docker", "run", "-d", "--name", COLL_NAME, "--network", NET, "-v", f"{work}/coll.yaml:/c.yaml:ro", COLLECTOR_IMAGE,
                        "--config", "/c.yaml"], check=True, capture_output=True)
        started.append(COLL_NAME)
        want = SEVEN + ["krateo_audit"]
        for _ in range(60):
            ok, out = ch(port, "SELECT groupArray(name) FROM system.tables WHERE database = 'default' AND engine = 'MergeTree' AND name IN "
                         "('" + "','".join(want) + "') FORMAT TSVRaw")
            if ok and all(f"'{t}'" in out for t in want):
                break
            time.sleep(1)
        else:
            print(sh("docker", "logs", COLL_NAME).stderr[-1500:])
            return check(False, "the exporter created the seven tables and krateo_audit")
        check(True, "[ch] the exporter (create_schema) created the seven tables and krateo_audit, after ClickHouse's startup scripts")
        check(all(window_of(port, t) is None for t in want), "[ch] control: a fresh table has no window, so a startup ALTER would have missed it")
        rc, logs, err = run_job()
        sets = sorted(l["table"].split(".")[1] for l in logs if l.get("msg") == "window set")
        check(rc == 0 and sets == sorted(SEVEN), f"FRESH: the next run sets the window on exactly the seven tables ({rc}, {sets} {err[:100]})")
        for t in SEVEN:
            check(window_of(port, t) == WINDOW, f"[ch] {t}: window {WINDOW}")
        check(window_of(port, "krateo_audit") is None, "[ch] krateo_audit: no window (out of scope, untouched)")
        rc, logs, err = run_job()
        check(rc == 0 and [l.get("msg") for l in logs] == ["nothing to change"], "the run after that changes nothing (idempotent)")

        # ----------------------------------------------------------------------------------- 2. upgrade --
        for t in SEVEN:
            ch(port, f"ALTER TABLE default.{t} RESET SETTING non_replicated_deduplication_window")
        check(all(window_of(port, t) is None for t in SEVEN), "[ch] (setup) every table back to none: an install from before 0.1.87")
        rc, logs, err = run_job()
        check(rc == 0 and all(window_of(port, t) == WINDOW for t in SEVEN) and window_of(port, "krateo_audit") is None,
              "UPGRADE over tables created without the setting: the seven have the window, krateo_audit does not")
        ch(port, "ALTER TABLE default.otel_logs MODIFY SETTING non_replicated_deduplication_window = 100")
        rc, logs, err = run_job()
        check(rc == 0 and [l["table"] for l in logs if l.get("msg") == "window set"] == ["default.otel_logs"] and window_of(port, "otel_logs") == WINDOW,
              "UPGRADE from an older value (100): only that table is altered, and now holds the chart's window")
        # a missing table beside the others is not a failure
        ch(port, "RENAME TABLE default.otel_metrics_summary TO default.otel_metrics_summary_away")
        ch(port, "ALTER TABLE default.otel_metrics_gauge RESET SETTING non_replicated_deduplication_window")
        rc, logs, err = run_job()
        check(rc == 0 and window_of(port, "otel_metrics_gauge") == WINDOW, "one table missing: exit 0, the others are still handled")
        ch(port, "RENAME TABLE default.otel_metrics_summary_away TO default.otel_metrics_summary")

        # -------------------------------------------------------------------------------------- 3. user --
        u, k = "otel_dedup", pws["otel_dedup"]
        ok, out = ch(port, "SHOW GRANTS", u, k)
        check(ok and sorted(out.splitlines()) == sorted(f"GRANT ALTER SETTINGS ON default.{t} TO otel_dedup" for t in SEVEN),
              "[ch] otel_dedup: SHOW GRANTS is ALTER SETTINGS on exactly the seven tables")
        for sql, what in (("ALTER TABLE default.krateo_audit MODIFY SETTING non_replicated_deduplication_window = 5", "ALTER SETTINGS on krateo_audit"),
                          ("SELECT count() FROM default.otel_logs", "SELECT"), ("INSERT INTO default.otel_logs (Body) VALUES ('x')", "INSERT"),
                          ("DROP TABLE default.otel_logs", "DROP TABLE"), ("ALTER TABLE default.otel_logs DELETE WHERE 1", "ALTER DELETE"),
                          ("ALTER TABLE default.otel_logs MODIFY TTL toDateTime(Timestamp) + INTERVAL 1 DAY", "ALTER TTL"),
                          ("ALTER TABLE default.otel_logs ADD COLUMN x UInt8", "ADD COLUMN")):
            check(ch(port, sql, u, k) == (False, "497"), f"[ch] otel_dedup refused (497): {what}")
        check(window_of(port, "krateo_audit") is None, "[ch] krateo_audit still has no window after the refused ALTER")

        # ------------------------------------------------------------------------ 5. SHOW CREATE TABLE --
        for t in SEVEN:
            ok, show = ch(port, f"SHOW CREATE TABLE default.{t} FORMAT TSVRaw")
            flat = " ".join(show.replace("\\n", " ").split())
            check(ok and f"non_replicated_deduplication_window = {WINDOW}" in flat and "ttl_only_drop_parts = 1" in flat and "TTL " in flat
                  and "index_granularity = 8192" in flat, f"[ch] SHOW CREATE TABLE {t}: window {WINDOW}, and the TTL and the other settings are intact")
        ok, show = ch(port, "SHOW CREATE TABLE default.krateo_audit FORMAT TSVRaw")
        check(ok and "non_replicated_deduplication_window" not in show, "[ch] SHOW CREATE TABLE krateo_audit: no window")

        # ----------------------------------------------------------------------------- 4. regression --
        def count(table):
            return ch(port, f"SELECT count() FROM default.{table} WHERE ServiceName = 'dedup-test'")

        for table, with_window in (("otel_logs", True), ("krateo_audit", False)):
            tag = f"{table} ({'window' if with_window else 'NO window, the control'})"
            check(insert(port, table, block(0, 1))[0], f"[ch] {tag}: block 1 (rows A, B) inserted")
            check(insert(port, table, block(0, 1))[0], f"[ch] {tag}: the same block sent again (a retry after a lost reply)")
            want_n = "2" if with_window else "4"
            check(count(table) == (True, want_n), f"[ch] {tag}: {'ONE copy of the block' if with_window else 'the block stored TWICE'}: {want_n} rows ({count(table)[1]})")
            check(insert(port, table, block(1, 2))[0], f"[ch] {tag}: block 2 (rows B, C), sharing row B with block 1, inserted")
            want_n = "4" if with_window else "6"
            check(count(table) == (True, want_n), f"[ch] {tag}: a different block sharing a row is kept whole: {want_n} rows ({count(table)[1]})")
            ok, out = ch(port, f"SELECT Body, count() FROM default.{table} WHERE ServiceName = 'dedup-test' GROUP BY Body ORDER BY Body FORMAT TSVRaw")
            want_rows = "line A\t1\nline B\t2\nline C\t1" if with_window else "line A\t2\nline B\t3\nline C\t1"
            check(ok and out == want_rows, f"[ch] {tag}: rows per body {out.replace(chr(10), ' | ')}")
        # as the exporter sends it: async_insert forced on, the server's async_insert_deduplicate off
        s = "SETTINGS async_insert=1, wait_for_async_insert=1, async_insert_deduplicate=0"
        check(insert(port, "otel_logs", block(3), s)[0] and insert(port, "otel_logs", block(3), s)[0], "[ch] otel_logs: block 3 sent twice with async_insert=1, async_insert_deduplicate=0")
        check(ch(port, "SELECT count() FROM default.otel_logs WHERE Body = 'line D'") == (True, "1"),
              "[ch] otel_logs: async_insert as the exporter forces it: ONE copy of the block")
    finally:
        for n in reversed(started):
            if n == NET:
                sh("docker", "network", "rm", NET)
            else:
                sh("docker", "rm", "-f", n)
        for p in sorted(work.iterdir()):
            p.unlink()
        work.rmdir()
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
