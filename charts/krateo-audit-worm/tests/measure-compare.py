#!/usr/bin/env python3
"""What the compare costs, measured: made-up rows in a real ClickHouse, the rendered compare.sh as the read-only login, wall time and the server's peak memory.

For each size (70,000 and 1,000,000 rows by default) the source holds N rows of about 400 bytes spread over 35 days, the copy holds the same rows hashed as the chart does, and
one seal covers them. It times (1) a night run over all 35 days with nothing changed (the hour sums), (2) the same with one changed row (the sums, the second read and the row-by-row
count of one hour), and reads the biggest memory any of the compare's queries used from the server's own query log. Then it says what that is per row and what 1, 35 and 730 days
of that many rows a day would take, by the formula in the README.

Run: python3 charts/krateo-audit-worm/tests/measure-compare.py OUTFILE [SIZES]       Needs docker, helm, PyYAML. Not for a laptop: one machine, a few minutes. Exit 0 = it measured.
"""
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
CHART, OBS = ROOT / "charts/krateo-audit-worm", ROOT / "charts/krateo-observability"
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS_VALUES = yaml.safe_load((OBS / "values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
CLIENT = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
SERVER = "clickhouse/clickhouse-server:" + OBS_VALUES["containerTemplate"]["image"]["tag"]
PROFILES = OBS_VALUES["settings"]["extraUsersConfig"]["profiles"]
OUT = pathlib.Path(sys.argv[1])
SIZES = [int(x) for x in (sys.argv[2] if len(sys.argv) > 2 else "70000,1000000").split(",")]
DAYS = 35
DDL = ("CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String),"
       " ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String),"
       " LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
lines = []


def say(s):
    print(s, flush=True)
    lines.append(s)


def sh(*a, check=True, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, **k)


net, srv = "awm-" + uuid.uuid4().hex[:8], "awm-srv-" + uuid.uuid4().hex[:8]
ok = True
with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    tmp.chmod(0o755)
    (tmp / "scripts").mkdir()
    docs = [d for d in yaml.safe_load_all(sh("helm", "template", "t", str(CHART)).stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts"))["data"]
    for n, body in cm.items():
        (tmp / "scripts" / n).write_text(body)
        (tmp / "scripts" / n).chmod(0o644)
    ROWHASH = re.search(r'XS="(.*?)"\n', cm["compare.sh"]).group(1)
    (tmp / "users.yaml").write_text(yaml.safe_dump({"profiles": {"audit_readonly": PROFILES.get("audit_readonly", {"readonly": 2})}, "users": {
        "admin": {"password": "admin", "profile": "default", "quota": "default", "access_management": 1},
        "audit_comparer": {"password": "comparer", "profile": "audit_readonly",
                           "grants": [{"query": "GRANT SELECT ON default.krateo_audit, SELECT ON default.krateo_audit_worm, SELECT ON default.krateo_audit_seal"}]}}}))
    (tmp / "users.yaml").chmod(0o644)

    def ch(q, user="admin", pw="admin", stdin=None, multi=False):
        r = sh("docker", "exec", *(["-i"] if stdin is not None else []), srv, "clickhouse-client", "--user", user, "--password", pw, *(["--multiquery"] if multi else ["-q", q]), check=False, input=stdin)
        return r.stdout.strip() if r.returncode == 0 else "ERR " + r.stderr[:200]

    def run(mode="night", cycle=1):
        env = {"CH_HOST": srv, "CH_PORT": "9000", "CH_DB": "default", "CLICKHOUSE_USER": "audit_comparer", "CLICKHOUSE_PASSWORD": "comparer", "CH_QUERY_TIMEOUT": "900", "COMPARE_MODE": mode,
               "COMPARE_FAST_DAYS": "2", "COMPARE_CYCLE_DAYS": str(cycle), "COMPARE_MARGIN_MINUTES": "0", "COMPARE_RECHECK_SECONDS": "1", "COMPARE_SOURCE_RETENTION_DAYS": "730", "COMPARE_ACKS": ""}
        cmd = ["docker", "run", "--rm", "--network", net, "--memory", "256m", "--user", "65534:65534", "--read-only", "--tmpfs", "/work:mode=1777,size=16m", "-v", f"{tmp}/scripts:/scripts:ro",
               "--entrypoint", "sh", *[x for k, v in env.items() for x in ("-e", f"{k}={v}")], CLIENT, "/scripts/compare.sh"]
        t = time.time()
        r = sh(*cmd, check=False)
        return time.time() - t, r.returncode, r.stdout

    try:
        images.pull_images([SERVER, CLIENT])
        sh("docker", "network", "create", net)
        sh("docker", "run", "-d", "--name", srv, "--network", net, "-v", f"{tmp}/users.yaml:/etc/clickhouse-server/users.d/t.yaml:ro", SERVER)
        for _ in range(90):
            if ch("SELECT 1") == "1":
                break
            time.sleep(1)
        say(f"server {SERVER}, client {CLIENT}, {DAYS} days")
        for n in SIZES:
            for t in ("krateo_audit_worm", "krateo_audit_seal", "krateo_audit"):
                ch(f"DROP TABLE IF EXISTS {t} SYNC")
            ch(DDL)
            ch(cm["schema.sql"], multi=True, stdin=cm["schema.sql"])
            ch("DROP TABLE IF EXISTS krateo_audit_worm_mv SYNC")
            t0 = time.time()
            span = DAYS * 86400
            ch(f"INSERT INTO krateo_audit SELECT toDateTime64(toUnixTimestamp(toStartOfDay(now())) - {3 * 86400 + span} + (number * 2654435761) % {span}, 9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'svc', "
               f"concat('row-', toString(number), repeat('x', 300)), map('a', '1', 'b', toString(number % 97)), map('c', '2') FROM numbers({n})")
            ch(f"INSERT INTO krateo_audit_worm SELECT now64(9) - INTERVAL 60 DAY, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, {ROWHASH} FROM krateo_audit")
            ch("INSERT INTO krateo_audit_seal (seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, seal_hash, sealed_at) SELECT 1, now64(9) - INTERVAL 70 DAY, now64(9) - INTERVAL 5 SECOND, 0, '', '', '', now64(9)")
            say(f"\n== {n} rows over {DAYS} days (built in {time.time() - t0:.0f} s) ==")
            size = ch("SELECT round(avg(length(Body) + length(toString(ResourceAttributes)) + length(toString(LogAttributes)) + 64)) FROM krateo_audit")
            say(f"bytes a row, content: {size}; rows a day: {n // DAYS}")
            ch("SYSTEM FLUSH LOGS")
            mark = ch("SELECT now64(3)")
            tw, rc, out = run()
            is_ok = '"krateo.audit.status":"ok"' in out
            say(f"night run over all {DAYS} days, nothing changed: {tw:.1f} s, exit {rc}, status {'ok' if is_ok else out[-200:]}")
            ok = ok and rc == 0
            ch("ALTER TABLE krateo_audit UPDATE Body = concat(Body, 'z') WHERE Body LIKE concat('row-', toString(intDiv(" + str(n) + ", 2)), 'x%') SETTINGS mutations_sync = 2")
            tc, rc2, out2 = run()
            say(f"the same with one changed row (the sums, the second read after 1 s, one hour read row by row): {tc:.1f} s, exit {rc2} (1 expected), first_bad_hour set: {'first_bad_hour' in out2}")
            ok = ok and rc2 == 1
            ch("SYSTEM FLUSH LOGS")
            peak = ch(f"SELECT max(memory_usage), count() FROM system.query_log WHERE user = 'audit_comparer' AND type = 'QueryFinish' AND event_time_microseconds > '{mark}'")
            say(f"the biggest memory one of the compare's queries used on the server, and how many queries: {peak}")
            per = tw / n
            say(f"per row, read and hashed: {per * 1e6:.2f} microseconds (whole run, nothing changed)")
            say(f"calculated for {n // DAYS} rows a day: 1 day {per * (n // DAYS):.1f} s, 35 days {per * n:.1f} s, 730 days {per * (n // DAYS) * 730:.1f} s; one differing hour adds about {tc - tw:.1f} s")
            say(f"calculated for the same days at 10 times the rows a day: 1 day {per * (n // DAYS) * 10:.1f} s, 35 days {per * n * 10:.1f} s, 730 days {per * (n // DAYS) * 7300:.1f} s")
    finally:
        sh("docker", "rm", "-f", srv, check=False)
        sh("docker", "network", "rm", net, check=False)
say(f"\nVERDICT: {'MEASURED' if ok else 'A RUN WAS NOT AS EXPECTED'}")
OUT.write_text("\n".join(lines) + "\n")
sys.exit(0 if ok else 1)
