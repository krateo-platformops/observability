#!/usr/bin/env python3
"""krateo-llm-usage-writer, end to end: the real chart's script, the real ClickHouse users, a fake showback.

Rendered here, not copied: charts/krateo-llm-usage-writer's ConfigMap (run.sh) and CronJob env, and
charts/krateo-observability's users.d YAML and startup_scripts. Run in Docker: ClickHouse 26.10.3.7 (what krateo-057
runs) with those users, the chart's own client image (clickhouse-client and busybox wget, as the CronJob runs it, as
uid 65534 on a read-only root) and tests/fixtures/fake-showback.py, which refuses what showback 0.3.0 refuses.

  1. ClickHouse access. Before otel_logs exists the view is skipped without an error and the writer says the view is
     missing (exit 4). With otel_logs and rows in it, every user's row count on otel_logs, and their SHOW GRANTS, are
     taken; the server restarts (what creates the view); they are taken again and must be identical. The view is
     created WITH `SQL SECURITY DEFINER`; llm_usage_writer's SHOW GRANTS is exactly one line, SELECT on the view; it
     reads the view, cannot read otel_logs (497), nor a column the view does not expose, nor write.
  2. The records. One batch, exact body, one record per (owner, window), sums per owner per window, a quote and a
     non-ASCII character in an owner, no record id; lines of another service, unpriced lines, an unusable cost
     (text, negative, nan), the open window and the windows older than 6 are not in any record; owner-less lines are
     not posted and are counted per window in a structured log line. A second pass re-sends the same 6 windows; a
     pass 5 minutes later slides by one window.
  3. The client. The token is read from its file on every request (the fake rotates it after each request and refuses
     a stale one); 503 is retried and then succeeds; 401 and 403 are not retried and exit 2; another 4xx exits 3;
     retries run out with exit 1; an unreachable showback and a missing token file are retryable, never a hang.
Credentials are generated here and never printed.

Run: python3 tests/llm-usage-writer-docker.py [repo-root]
Exit 0 = every check passed.
"""
import calendar
import hashlib
import importlib.util
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
WRITER = "charts/krateo-llm-usage-writer"
PY_IMAGE = "python:3.12-alpine"
PID = os.getpid()
NET, CH_NAME, FAKE_NAME = f"llm-writer-net-{PID}", f"llm-writer-ch-{PID}", f"llm-writer-fake-{PID}"
FAKE_ALIAS = "showback-fake"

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


def helm(chart, *extra):
    r = subprocess.run(["helm", "template", "t", str(ROOT / chart), "-n", "krateo-system", *extra],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit(f"helm template {chart} failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def ts(y, mo, d, h, mi, s=0):
    return calendar.timegm((y, mo, d, h, mi, s))


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def sh(*cmd, **kw):
    return subprocess.run(list(cmd), capture_output=True, text=True, **kw)


# ---------------------------------------------------------------------------------------------- fixtures --
NOW = ts(2026, 12, 5, 10, 7, 30)        # END is 10:05, the 6 windows start at 09:35
OLD = "2026-12-05 "                      # the day of every row below, UTC
W = lambda hm, s=10: f"{OLD}{hm}:{s:02d}.000000000"  # noqa: E731


def line(when, owner, cost, service="krateo-agent-gateway"):
    la = {}
    if owner is not None:
        la["owner"] = owner
    if cost is not None:
        la["cost_usd"] = cost
    la["tenant"] = "ignored-by-the-writer"
    return {"Timestamp": when, "ServiceName": service, "SeverityText": "INFO", "Body": "request", "LogAttributes": la}


ROWS = [
    # window 10:00 (the newest complete one): alice has three lines, bob one; two lines have no owner
    line(W("10:01"), "alice", "0.1"), line(W("10:02"), "alice", "0.2"), line(W("10:04", 59), "alice", "0.05"),
    line(W("10:03"), "bob", "1.5"),
    line(W("10:01", 20), "", "0.7"), line(W("10:02", 20), None, "0.3"),
    # window 09:55: alice 0.25, and three priced lines whose cost is not usable
    line(W("09:56"), "alice", "0.25"), line(W("09:57"), "alice", "abc"), line(W("09:58"), "alice", "-1"),
    line(W("09:59"), "alice", "nan"),
    # window 09:50: an owner with a quote and a non-ASCII character
    line(W("09:52"), 'o"wner é', "0.5"),
    # window 09:35, the oldest of the six
    line(W("09:36"), "bob", "2.0"),
    # not in any record: before the 6 windows, the open window, another service, unpriced, an empty cost
    line(W("09:34", 59), "alice", "9.0"), line(W("10:05"), "alice", "5.0"),
    line(W("10:01"), "alice", "100", service="krateo-agent-gateway-platform"),
    line(W("10:01", 30), "alice", None), line(W("10:01", 40), "alice", ""),
]
# one owner-less window by itself, on another day: a pass over it has nothing to post
LONELY_NOW = ts(2026, 12, 1, 10, 7, 30)
ROWS += [line("2026-12-01 10:01:10.000000000", "", "0.4"), line("2026-12-01 10:02:10.000000000", None, "0.6")]


def rec(tenant, ws, qty, blueprint="", org="default"):
    return {"org": org, "tenant": tenant, "blueprint": blueprint, "metric": "llm_cost_usd", "quantity": qty, "unit": "USD",
            "windowStart": iso(ws), "windowEnd": iso(ws + 300), "source": "gateway"}


def body(recs):
    """The batch as the script sends it: one array, no spaces, quantities without a trailing .0."""
    def enc(r):
        q = r["quantity"]
        r = {**r, "quantity": "@Q@"}
        return json.dumps(r, separators=(",", ":"), ensure_ascii=False).replace('"@Q@"', repr(q) if q != int(q) else str(int(q)))
    return "[" + ",".join(enc(r) for r in recs) + "]"


T = ts(2026, 12, 5, 9, 35)
EXPECT = [rec("bob", T, 2), rec('o"wner é', T + 900, 0.5), rec("alice", T + 1200, 0.25),
          rec("alice", T + 1500, 0.35), rec("bob", T + 1500, 1.5)]
EXPECT_NEXT = [rec('o"wner é', T + 900, 0.5), rec("alice", T + 1200, 0.25), rec("alice", T + 1500, 0.35),
               rec("bob", T + 1500, 1.5), rec("alice", T + 1800, 5)]


def main():
    chart_docs = helm(WRITER, "--set", "enabled=true")
    cm = next(d for d in chart_docs if d["kind"] == "ConfigMap")
    cj = next(d for d in chart_docs if d["kind"] == "CronJob")
    container = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    image = container["image"]
    base_env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    obs = helm("charts/krateo-observability")
    chc = next(d for d in obs if d["kind"] == "ClickHouseCluster")
    euc = chc["spec"]["settings"]["extraUsersConfig"]
    startup = chc["spec"]["settings"]["extraConfig"]["startup_scripts"]
    check("llm_usage_writer" in euc["users"] and len(euc["users"]["llm_usage_writer"]["grants"]) == 1,
          "krateo-observability renders user llm_usage_writer with exactly one grants item")
    check(base_env["CH_VIEW"] == "llm_usage.gateway_cost" and "llm_usage.gateway_cost" in euc["users"]["llm_usage_writer"]["grants"][0]["query"],
          "the writer chart reads the view the user is granted")

    work = pathlib.Path(tempfile.mkdtemp(prefix="llm-writer-"))
    os.chmod(work, 0o755)
    tok, state, cfg = work / "tok", work / "state", work / "cfg"
    for d in (tok, state, cfg):
        d.mkdir()
        os.chmod(d, 0o777 if d != cfg else 0o700)
    script = cfg / "run.sh"
    script.write_text(cm["data"]["run.sh"])
    os.chmod(script, 0o755)
    pws = {u: secrets.token_urlsafe(24) for u in chusers.USERS}
    pws["default"] = secrets.token_urlsafe(24)
    usersd, configd, envfile = cfg / "users.yaml", cfg / "config.yaml", cfg / "env"
    usersd.write_text(yaml.safe_dump(euc, sort_keys=True))
    configd.write_text(yaml.safe_dump({"startup_scripts": startup}, sort_keys=True))
    for p in (usersd, configd):
        os.chmod(p, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        for u, (var, *_r) in chusers.USERS.items():
            f.write(f"{var}={hashlib.sha256(pws[u].encode()).hexdigest()}\n")
        f.write(f"{chusers.DEFAULT_PW[0]}={hashlib.sha256(pws['default'].encode()).hexdigest()}\n")
        f.write(f"{chusers.DEFAULT_OPEN_VAR}={hashlib.sha256(b'').hexdigest()}\n")
        f.write("CLICKHOUSE_SKIP_USER_SETUP=1\n")
    wenv = cfg / "writer.env"
    fd = os.open(wenv, os.O_WRONLY | os.O_CREAT, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write("CH_USER=llm_usage_writer\n")
        f.write(f"CH_PASSWORD={pws['llm_usage_writer']}\n")
    os.chmod(wenv, 0o644)  # read by docker, not by the container's user; a throwaway value

    port = free_port()
    fake_port = free_port()
    started = []
    try:
        sh("docker", "network", "create", NET)
        started.append(("net", NET))
        subprocess.run(["docker", "run", "-d", "--name", CH_NAME, "--network", NET, "--network-alias", "llm-ch",
                        "-p", f"127.0.0.1:{port}:8123", "--env-file", str(envfile),
                        "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro",
                        "-v", f"{configd}:/etc/clickhouse-server/config.d/99-extra-config.yaml:ro", chusers.IMAGE],
                       check=True, capture_output=True)
        started.append(("ctr", CH_NAME))
        subprocess.run(["docker", "run", "-d", "--name", FAKE_NAME, "--network", NET, "--network-alias", FAKE_ALIAS,
                        "-p", f"127.0.0.1:{fake_port}:8080",
                        "-v", f"{ROOT}/tests/fixtures/fake-showback.py:/app/fake.py:ro",
                        "-v", f"{tok}:/tok", "-v", f"{state}:/state", PY_IMAGE, "python", "/app/fake.py", "8080"],
                       check=True, capture_output=True)
        started.append(("ctr", FAKE_NAME))
        if not check(wait_ready(port), "ClickHouse answers"):
            return
        for _ in range(30):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/healthz", timeout=2)
                break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        else:
            return check(False, "the fake showback answers")

        seq = [0]

        def put(path, text, mode=0o666):
            """Replace a file the fake (root in its container) may have created: unlink first, the directory is ours."""
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            path.write_text(text)
            os.chmod(path, mode)

        def set_scenario(**kw):
            put(state / "scenario.json", json.dumps(kw))
            put(state / "requests.jsonl", "")

        def set_token(v):
            put(tok / "token", v + "\n", 0o644)

        def requests_seen():
            txt = (state / "requests.jsonl").read_text()
            return [json.loads(l) for l in txt.splitlines() if l.strip()]

        def run_writer(now=NOW, **env):
            seq[0] += 1
            name = f"llm-writer-run-{PID}-{seq[0]}"
            e = {**base_env, "CH_HOST": "llm-ch", "CH_PORT": "9000", "SHOWBACK_URL": f"http://{FAKE_ALIAS}:8080",
                 "RETRY_INITIAL_BACKOFF": "1", "RETRY_MAX_BACKOFF": "2", "REQUEST_TIMEOUT": "5",
                 "LLM_USAGE_NOW": str(now), **env}
            cmd = ["docker", "run", "--rm", "--name", name, "--network", NET, "--user", "65534", "--read-only",
                   "--tmpfs", "/work:rw,mode=1777", "--env-file", str(wenv),
                   "-v", f"{script}:/scripts/run.sh:ro", "-v", f"{tok}:/var/run/secrets/showback:ro"]
            for k, v in e.items():
                cmd += ["-e", f"{k}={v}"]
            cmd += [image, "sh", "/scripts/run.sh"]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            logs = []
            for l in r.stdout.splitlines():
                try:
                    logs.append(json.loads(l))
                except ValueError:
                    logs.append({"unparsed": l})
            return r.returncode, logs, r.stderr

        # ----------------------------------------------------------------------- 1. ClickHouse access --
        check(ch(port, "SELECT value FROM system.metrics WHERE metric = 'StartupScriptsExecutionState'") == (True, "1"),
              "[ch] startup scripts succeeded on a server with no otel_logs (the view's condition skipped it)")
        check(ch(port, "SELECT engine FROM system.databases WHERE name = 'llm_usage'") == (True, "Atomic"),
              "[ch] database llm_usage exists (Atomic)")
        check(ch(port, "EXISTS TABLE llm_usage.gateway_cost") == (True, "0"), "[ch] no view yet: otel_logs does not exist")
        check(not chusers.server_errors(chusers.server_log(CH_NAME) or ["unreadable"]),
              "[ch] no server <Error> at that start (the skipped view is not an error)")
        set_token("tok-1")
        set_scenario()
        rc, logs, err = run_writer()
        check(rc == 4 and any(l.get("msg") == "view missing" for l in logs) and not requests_seen(),
              f"the writer with no view: exit 4, 'view missing' logged, nothing posted (exit {rc})")

        ddl = (ROOT / "tests/fixtures/otel_logs.sql").read_text()
        check(ch(port, ddl)[0], "[ch] (setup) default.otel_logs, the collectors' real DDL")
        for f in ("otel_traces.sql", "krateo_audit.sql"):  # real tables, so a refusal below is ACCESS_DENIED and not UNKNOWN_TABLE
            check(ch(port, (ROOT / "tests/fixtures" / f).read_text())[0], f"[ch] (setup) default.{f[:-4]}")
        payload = "\n".join(json.dumps(r) for r in ROWS)
        check(ch(port, "INSERT INTO default.otel_logs (Timestamp, ServiceName, SeverityText, Body, LogAttributes) FORMAT JSONEachRow\n"
                 + payload)[0], f"[ch] (setup) {len(ROWS)} gateway lines inserted")

        all_users = {**{u: k for u, k in pws.items() if u != "default"}, "default": "",
                     **{u: euc["users"][u]["password"] for u in ("app", "otelcollector")}}
        pre = {u: u for u in all_users if u != "llm_usage_writer"}

        def snapshot():
            return {u: (ch(port, "SELECT count() FROM default.otel_logs", u, all_users[u]),
                        ch(port, "SHOW GRANTS", u, all_users[u])) for u in pre}
        s0 = snapshot()
        total = ch(port, "SELECT count() FROM default.otel_logs")
        check(total == (True, str(len(ROWS))) and s0["analyst"][0] == total and s0["sse_proxy"][0] == total,
              f"[ch] the instrument: analyst and sse_proxy count all {len(ROWS)} rows of otel_logs before the view exists")
        check(s0["usage_collector"][0] == (False, "497"),
              "[ch] and a user without the grant is refused (497), so the counts tell readers from non-readers")
        check(ch(port, "SELECT count() FROM default.otel_logs", "llm_usage_writer", pws["llm_usage_writer"]) == (False, "497"),
              "[ch] before the restart, llm_usage_writer cannot count otel_logs (497)")

        subprocess.run(["docker", "restart", CH_NAME], check=True, capture_output=True)
        check(wait_ready(port), "[ch] ClickHouse answered after the restart that creates the view")
        check(ch(port, "SELECT value FROM system.metrics WHERE metric = 'StartupScriptsExecutionState'") == (True, "1"),
              "[ch] startup scripts succeeded with otel_logs present")
        check(not chusers.server_errors(chusers.server_log(CH_NAME) or ["unreadable"]), "[ch] no server <Error> at that start")
        check(ch(port, "EXISTS TABLE llm_usage.gateway_cost") == (True, "1"), "[ch] the view exists after the restart")
        ok, show = ch(port, "SHOW CREATE VIEW llm_usage.gateway_cost")
        flat = " ".join(show.replace("\\n", " ").split())
        check(ok and "DEFINER = default SQL SECURITY DEFINER" in flat, "[ch] the view is DEFINER = default SQL SECURITY DEFINER")
        print("     " + flat[:420])
        check(ok and "TimestampTime" in flat and "owner" in flat and "cost_usd" in flat and "Body" not in flat.split("AS SELECT")[-1].split("FROM")[0],
              "[ch] the view selects TimestampTime, owner, cost_usd and nothing else")

        s1 = snapshot()
        check(s1 == s0, f"[ch] every pre-existing user's otel_logs row count AND SHOW GRANTS are unchanged by the view and the new user ({len(s0)} users)")
        for u in sorted(s0):
            if s1[u] != s0[u]:
                print(f"     {u}: before {s0[u]} after {s1[u]}")

        u, k = "llm_usage_writer", pws["llm_usage_writer"]
        check(ch(port, "SHOW GRANTS", u, k) == (True, "GRANT SELECT ON llm_usage.gateway_cost TO llm_usage_writer"),
              "[ch] llm_usage_writer: SHOW GRANTS is exactly one line, SELECT on llm_usage.gateway_cost")
        priced = [r for r in ROWS if r["ServiceName"] == "krateo-agent-gateway" and r["LogAttributes"].get("cost_usd")]
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost", u, k) == (True, str(len(priced))),
              f"[ch] llm_usage_writer reads the view: {len(priced)} priced gateway lines of {len(ROWS)} rows")
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost WHERE owner = 'alice'", u, k)[0], "[ch] and filters it")
        for sql, want, what in (
                ("SELECT count() FROM default.otel_logs", (False, "497"), "count() on default.otel_logs"),
                ("SELECT * FROM default.otel_logs", (False, "497"), "SELECT * on default.otel_logs"),
                ("SELECT Body FROM llm_usage.gateway_cost", (False, "47"), "a column the view does not expose (Body)"),
                ("SELECT LogAttributes FROM llm_usage.gateway_cost", (False, "47"), "LogAttributes through the view"),
                ("SELECT count() FROM default.otel_traces", (False, "497"), "another telemetry table"),
                ("SELECT count() FROM default.krateo_audit", (False, "497"), "krateo_audit"),
                ("SELECT count() FROM system.query_log", (False, "497"), "system.query_log"),
                ("INSERT INTO default.otel_logs (Body) VALUES ('x')", (False, "497"), "INSERT into otel_logs"),
                ("CREATE VIEW llm_usage.mine AS SELECT 1", (False, "497"), "CREATE VIEW"),
                ("DROP VIEW llm_usage.gateway_cost", (False, "497"), "DROP VIEW")):
            got = ch(port, sql, u, k)
            check(got[0] is False and got[1] in {want[1], "164"}, f"[ch] llm_usage_writer refused ({got[1]}): {what}")
        for g, want in (("SELECT ON default.otel_logs", "0"), ("SELECT ON llm_usage.gateway_cost", "1"),
                        ("INSERT ON llm_usage.gateway_cost", "0"), ("SELECT ON default.*", "0")):
            check(ch(port, f"CHECK GRANT {g}", u, k) == (True, want), f"[ch] llm_usage_writer: CHECK GRANT {g} = {want}")
        check(ch(port, "SELECT 1", "llm_usage_writer", "wrong")[0] is False, "[ch] a wrong password is refused")

        # ------------------------------------------------------------------------------- 2. the records --
        set_token("tok-1")
        set_scenario()
        rc, logs, err = run_writer()
        reqs = requests_seen()
        check(rc == 0 and len(reqs) == 1, f"pass 1: exit 0, one POST (exit {rc}, {len(reqs)} requests)")
        r0 = reqs[0] if reqs else {}
        check(r0.get("body") == body(EXPECT), "pass 1: the body is exactly the 5 expected records, one array, in this order")
        if r0.get("body") != body(EXPECT):
            g, w = str(r0.get("body")), body(EXPECT)
            i = next((i for i, (a, b) in enumerate(zip(g, w)) if a != b), min(len(g), len(w)))
            print(f"     differs at {i} of {len(g)}/{len(w)}:\n     got:  {g[max(0, i - 50):i + 90]!r}\n     want: {w[max(0, i - 50):i + 90]!r}")
        check(r0.get("path") == "/v1/usage" and r0.get("method") == "POST", "pass 1: POST /v1/usage")
        check(r0.get("authorization") == "Bearer tok-1" and r0.get("content_type") == "application/json",
              "pass 1: Authorization: Bearer <token file>, Content-Type: application/json")
        parsed = json.loads(r0.get("body") or "[]")
        check(all(set(r) == {"org", "tenant", "blueprint", "metric", "quantity", "unit", "windowStart", "windowEnd", "source"}
                  for r in parsed) and not any("recordId" in r or "record_id" in r for r in parsed),
              "pass 1: no record id; fields org, tenant, blueprint, metric, quantity, unit, windowStart, windowEnd, source")
        by = {(r["tenant"], r["windowStart"]): r["quantity"] for r in parsed}
        check(by.get(("alice", iso(T + 1500))) == 0.35 and by.get(("bob", iso(T + 1500))) == 1.5 and by.get(("alice", iso(T + 1200))) == 0.25,
              "pass 1: sums per owner per window (alice 0.1+0.2+0.05 = 0.35, bob 1.5, alice's 09:55 line 0.25 without the three unusable ones)")
        check(all(r["blueprint"] == "" and r["source"] == "gateway" and r["metric"] == "llm_cost_usd" and r["unit"] == "USD" for r in parsed),
              "pass 1: source gateway, blueprint '', metric llm_cost_usd, unit USD")
        check(all(r["windowStart"] != "" and r["windowEnd"] > r["windowStart"] for r in parsed)
              and all(int(r["windowStart"][14:16]) % 5 == 0 and r["windowStart"].endswith(":00Z") for r in parsed),
              "pass 1: windows are 5-minute UTC boundaries")
        check(all(not l.get("unparsed") and {"time", "level", "msg"} <= set(l) for l in logs) and not err.strip(),
              f"pass 1: every stdout line is a JSON log line with time, level, msg; stderr empty ({err.strip()[:100]!r})")
        un = [l for l in logs if l.get("msg") == "unattributable"]
        check(len(un) == 1 and un[0].get("window_start") == iso(T + 1500) and un[0].get("lines") == 2 and un[0].get("cost_usd") == 1
              and un[0].get("level") == "warn", f"pass 1: the 2 owner-less lines of 10:00 are counted and logged as unattributable ({un})")
        bad = [l for l in logs if l.get("msg") == "unusable cost"]
        check(len(bad) == 1 and bad[0].get("window_start") == iso(T + 1200) and bad[0].get("lines") == 3,
              f"pass 1: the 3 unusable costs of 09:55 are counted and logged ({bad})")
        done = [l for l in logs if l.get("msg") == "posted"]
        check(len(done) == 1 and done[0].get("records") == 5 and done[0].get("unattributable_lines") == 2 and done[0].get("http_status") == 202,
              f"pass 1: 'posted' says 5 records, 2 unattributable lines, 202 ({done})")

        rc, logs, err = run_writer()
        reqs2 = requests_seen()
        check(rc == 0 and len(reqs2) == 2 and reqs2[1]["body"] == reqs2[0]["body"] == body(EXPECT),
              "pass 2 (same time): the same last 6 windows are sent again, byte for byte")
        rc, logs, err = run_writer(NOW + 300)
        reqs3 = requests_seen()
        check(rc == 0 and len(reqs3) == 3 and reqs3[2]["body"] == body(EXPECT_NEXT),
              "pass 3 (5 minutes later): the window slides by one: 10:05 is in, 09:35 is out, the rest is as before")
        rc, logs, err = run_writer(ts(2026, 1, 1, 0, 3))
        check(rc == 0 and len(requests_seen()) == 3 and any(l.get("msg") == "nothing to send" for l in logs),
              "a pass over empty windows: exit 0, nothing posted, 'nothing to send'")
        rc, logs, err = run_writer(LONELY_NOW)
        un = [l for l in logs if l.get("msg") == "unattributable"]
        check(rc == 0 and len(requests_seen()) == 3 and len(un) == 1 and un[0].get("lines") == 2 and un[0].get("cost_usd") == 1,
              f"a pass over a window with only owner-less lines: nothing posted, the 2 lines counted ({un})")

        # ------------------------------------------------------------------------------- 3. the client --
        set_token("tok-100")
        set_scenario(statuses=[503, 503], rotate=True)
        rc, logs, err = run_writer()
        reqs = requests_seen()
        auth = [r["authorization"] for r in reqs]
        check(rc == 0 and [r["status"] for r in reqs] == [503, 503, 202], f"503, 503, then 202: retried, exit 0 ({[r['status'] for r in reqs]}, exit {rc})")
        check(len(set(auth)) == 3 and all(r["authorization"] == f"Bearer {r['token_at_request']}" for r in reqs),
              f"the token file is read again for every request: {len(set(auth))} different tokens, each the file's content at that moment")
        check(len({r["body"] for r in reqs}) == 1, "the retries carry the same body")
        check([l.get("msg") for l in logs].count("retrying") == 2 and any(l.get("http_status") == 503 for l in logs if l.get("msg") == "retrying"),
              "each retry is logged with its status")
        set_token("tok-200")
        for code in (401, 403):
            set_scenario(statuses=[code])
            rc, logs, err = run_writer()
            reqs = requests_seen()
            check(rc == 2 and len(reqs) == 1 and any(l.get("level") == "error" and l.get("http_status") == code for l in logs),
                  f"{code}: not retried (one request), error logged, exit 2 (exit {rc}, {len(reqs)} requests)")
        check(all("tok-200" not in json.dumps(l) for l in logs), "the token is not in any log line")
        set_scenario(statuses=[400])
        rc, logs, err = run_writer()
        check(rc == 3 and len(requests_seen()) == 1, f"400: permanent, not retried, exit 3 (exit {rc})")
        set_scenario(statuses=[503] * 6)
        rc, logs, err = run_writer(RETRY_ATTEMPTS="3")
        check(rc == 1 and len(requests_seen()) == 3 and any(l.get("msg") == "retries exhausted" for l in logs),
              f"503 forever with 3 attempts: 3 requests, 'retries exhausted', exit 1 (exit {rc}, {len(requests_seen())})")
        set_scenario(statuses=[429, 500, 408])
        rc, logs, err = run_writer()
        check(rc == 0 and [r["status"] for r in requests_seen()] == [429, 500, 408, 202], "429, 500 and 408 are retryable")
        set_scenario()
        t0 = time.time()
        rc, logs, err = run_writer(SHOWBACK_URL="http://127.0.0.1:9", RETRY_ATTEMPTS="2")
        check(rc == 1 and time.time() - t0 < 60 and [l.get("http_status") for l in logs if l.get("msg") == "retrying"] == [0],
              f"showback unreachable: one retry, exit 1, no hang ({time.time() - t0:.0f}s)")
        (tok / "token").unlink()  # the directory is ours, the file may be the fake's
        rc, logs, err = run_writer(RETRY_ATTEMPTS="2")
        check(rc == 1 and not requests_seen() and any(l.get("msg") == "retries exhausted" for l in logs),
              "no token file: retryable, nothing is sent, exit 1")
        set_token("tok-300")
        set_scenario(validate=True)
        rc, logs, err = run_writer()
        rq = requests_seen()
        check(rc == 3 and [r["status"] for r in rq] == [400] and json.loads(rq[0]["body"])[0]["blueprint"] == "",
              "OPEN QUESTION, as the fake models showback 0.3.0: Validate refuses the agreed blueprint '' (400, not retried, exit 3)")
        set_scenario(validate=True)
        rc, logs, err = run_writer(REC_BLUEPRINT="llm-gateway")
        reqs = requests_seen()
        check(rc == 0 and reqs and all(r["blueprint"] == "llm-gateway" for r in json.loads(reqs[-1]["body"])),
              "with record.blueprint set, the same batch passes 0.3.0's validation")
    finally:
        for kind, name in reversed(started):
            if kind == "ctr":
                if failures:
                    out = sh("docker", "logs", "--tail", "15", name)
                    print(f"--- last log lines of {name}\n{(out.stdout + out.stderr)[-1500:]}")
                sh("docker", "rm", "-f", name)
            else:
                sh("docker", "network", "rm", name)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
    print(f"\n{len(failures)} failure(s)")
    sys.exit(1 if failures else 0)
