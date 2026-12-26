#!/usr/bin/env python3
"""krateo-llm-usage-writer: older windows, refused records and the time limit, with the chart's real script.

The script and its env are rendered from the chart; it runs in the chart's client image (uid 65534, read-only root) against ClickHouse
26.10.3.7 with the collectors' otel_logs, through the view the chart's own ddl.sh makes, and against tests/fixtures/fake-showback.py.
The control is the same with chart 0.3.5, checked out from its tag: where a case says so, that version must come out differently, or the case
proves nothing. Every scenario writes under its own `org`, which is part of a record's id, so the scenarios share one ledger.

  1. older_block alone: within 17 passes in a row every window up to 30.5 hours old has its turn, on the 5-minute schedule; an hourly schedule
     reaches every block too; the ranges are whole 5-minute windows and never overlap the current ones.
  2. Disturbances: showback answers 503 for 2 hours and for 23 hours, 401 for 1 hour, and passes that are stopped halfway. Every window is in the
     ledger with the right sum after 17 passes. A repeat of all passes changes nothing. A late line corrects its window.
  3. Requests: at most maxRecords and maxBytes; a refused record in the middle is found and all the others arrive; its line names no owner; each
     part has its own budget of extra requests; a size limit below the batch size is met by halving; nothing accepted = no record is blamed.
  4. The fixed lines and exit codes: a failing older block, 401/403, no time left, ClickHouse away.
  5. A call exported twice across the edge of the range counts once.
  6. observed.enabled: the older block sends its totals, no heartbeat; a refused observed call does not hold up the older block's records.

Run: python3 tests/llm-usage-writer-catchup-docker.py [repo-root] [checkout of tag krateo-llm-usage-writer-0.3.5, default <repo-root>/writer-0.3.5]
Exit 0 = every check passed.
"""
import calendar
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
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
from free_ports import free_port  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
OLD = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else ROOT / "writer-0.3.5").resolve()
WRITER = "charts/krateo-llm-usage-writer"
PY_IMAGE = "python:3.12-alpine"
PID = os.getpid()
NET, CH_NAME, FAKE_NAME = f"llm-catchup-net-{PID}", f"llm-catchup-ch-{PID}", f"llm-catchup-fake-{PID}"
USER, PW = "catchup", "p" + secrets.token_hex(16)
W, H = 300, 3600
failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        failures.append(msg)
    return ok


spec = importlib.util.spec_from_file_location("chusers", ROOT / "tests/clickhouse-users-docker.py")
chusers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chusers)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def epoch(s):
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


def render(root, *extra):
    r = subprocess.run(["helm", "template", "t", str(root / WRITER), "-n", "krateo-system", "--set", "enabled=true", *extra], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"helm template of {root / WRITER} failed: {r.stderr[-400:]}")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    data = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
    pod = next(d for d in docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    env = lambda c: {e["name"]: e["value"] for e in c["env"] if "value" in e}  # noqa: E731
    return {"run": data["run.sh"], "ddl": data["ddl.sh"], "env": env(pod["containers"][0]), "ddl_env": env(pod["initContainers"][0]),
            "image": pod["containers"][0]["image"]}


def changed(text, old, new):
    """The script with one place changed: a counter-test. The place must be there exactly once."""
    if text.count(old) != 1:
        raise SystemExit(f"counter-test: {text.count(old)} places hold {old!r}, wanted 1")
    return text.replace(old, new)


# ------------------------------------------------------------------------------------------------------ rows --
# Days relative to the clock (otel_logs drops rows after 7 days). BASE is a boundary of a 2-hour block, 72 hours ago.
BASE = int(time.time()) // 7200 * 7200 - 72 * H
TRAFFIC_END = BASE + 36 * H


def row(t, owner, cost, tid="", sid=""):
    return {"Timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + ".000000000", "ServiceName": "krateo-agent-gateway", "ScopeName": "request",
            "SeverityText": "INFO", "Body": "request", "LogAttributes": {"owner": owner, "cost_usd": repr(cost), "tokens_in": "5"}, "TraceId": tid, "SpanId": sid}


def model_block(end, lookback=6):
    """The older block of the pass that ends at `end`, computed on its own: search the last 17 blocks for the one with the pass's remainder."""
    cur = end // 7200
    for b in range(cur, cur - 17, -1):
        if b % 17 == end // W % 17:
            f, e = b * 7200, min((b + 1) * 7200, end - lookback * W)
            return (f, e) if e > f else None
    raise AssertionError("no block")


OWNERS = [f"o-{i:04d}" for i in range(1100)]
BAD = "o-0600"   # position 601 of 1100: in the middle of the second batch of 500
# P: the window with 1100 owners; the pass that has it as its newest window also has a whole older block at least 2 blocks back, away from the traffic.
P = next(p for p in range(BASE + 60 * H, BASE + 64 * H, W)
         if model_block(p + W) and model_block(p + W)[1] - model_block(p + W)[0] == 7200 and 2 <= (p + W) // 7200 - model_block(p + W)[0] // 7200 <= 7)
P_NOW = P + W + 30
Q = model_block(P + W)[0] + 600   # a window inside that older block, with the same 1100 owners
EDGE = BASE + 40 * H              # the window that begins the range of the edge case

TRAFFIC = [r for i, t in enumerate(range(BASE, TRAFFIC_END, W)) for r in (row(t + 20, "acme", (i % 97 + 1) / 1000), row(t + 200, "zen", (i % 89 + 1) / 500))]
WANT = {}
for i, t in enumerate(range(BASE, TRAFFIC_END, W)):
    WANT[("acme", iso(t))], WANT[("zen", iso(t))] = (i % 97 + 1) / 1000, (i % 89 + 1) / 500
ROWS = (TRAFFIC + [row(P + 10, o, 0.25) for o in OWNERS] + [row(Q + 10, o, 0.5) for o in OWNERS]
        + [row(EDGE - 1, "edge", 1.0, "t-edge", "s-edge"), row(EDGE + 1, "edge", 1.0, "t-edge", "s-edge"), row(EDGE + 100, "edge", 0.5)])


def main():
    if not (OLD / WRITER / "Chart.yaml").is_file() or yaml.safe_load((OLD / WRITER / "Chart.yaml").read_text())["version"] != "0.3.5":
        raise SystemExit(f"{OLD} is not a checkout of tag krateo-llm-usage-writer-0.3.5: the controls need it")
    new, old, obs = render(ROOT), render(OLD), render(ROOT, "--set", "observed.enabled=true")
    check(new["env"].get("PASS_BUDGET") == "150" and new["env"].get("CATCH_UP") == "true" and new["env"].get("BATCH_MAX_RECORDS") == "500"
          and new["env"].get("BATCH_MAX_BYTES") == "1048576" and new["env"].get("SPLIT_REQUESTS") == "40", "the chart's defaults reach the script as plain numbers")

    work = pathlib.Path(tempfile.mkdtemp(prefix="llm-catchup-"))
    os.chmod(work, 0o755)
    tok, state, scripts = work / "tok", work / "state", work / "scripts"
    for d in (tok, state, scripts):
        d.mkdir()
        os.chmod(d, 0o777)
    (tok / "token").write_text("tok-1\n")
    os.chmod(tok / "token", 0o644)
    # Several passes in one container, each with an empty /work as a new pod has it.
    (scripts / "passes.sh").write_text('for n in $PASSES; do rm -rf /work/*; LLM_USAGE_NOW=$n sh /scripts/run.sh; echo "@@ $?"; done\n')
    os.chmod(scripts / "passes.sh", 0o644)
    seq = [0]

    def sh(*cmd):
        return subprocess.run(list(cmd), capture_output=True, text=True)

    def ch(sql, data=None):
        cmd = ["docker", "exec"] + (["-i"] if data is not None else []) + [CH_NAME, "clickhouse-client", "--user", USER, f"--password={PW}", "-q", sql]
        r = subprocess.run(cmd, capture_output=True, text=True, **({"input": data} if data is not None else {}))
        return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr).strip()

    def insert(rows):
        return ch("INSERT INTO default.otel_logs (Timestamp, ServiceName, ScopeName, SeverityText, Body, LogAttributes, TraceId, SpanId) FORMAT JSONEachRow",
                  "\n".join(json.dumps(r) for r in rows))

    def scenario(**kw):
        for name, text in (("scenario.json", json.dumps(kw)), ("requests.jsonl", "")):
            f = state / name
            f.unlink(missing_ok=True)
            f.write_text(text)
            os.chmod(f, 0o666)

    def requests_seen():
        return [json.loads(x) for x in (state / "requests.jsonl").read_text().splitlines() if x.strip()]

    def ledger(org):
        led = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/ledger", timeout=15).read())
        return [r for r in led.values() if r["org"] == org]

    def parse(text):
        out = []
        for x in text.splitlines():
            try:
                out.append(json.loads(x))
            except ValueError:
                out.append({"unparsed": x})
        return out

    def command(chart, org, nows, env, script, detach=False):
        seq[0] += 1
        f = scripts / f"s{seq[0]}"
        f.mkdir()
        (f / "run.sh").write_text(script or chart["run"])
        (f / "ddl.sh").write_text(chart["ddl"])
        shutil.copy(scripts / "passes.sh", f / "passes.sh")
        os.chmod(f, 0o755)
        for x in f.iterdir():
            os.chmod(x, 0o644)
        e = {**chart["env"], "CH_HOST": "llm-ch", "CH_PORT": "9000", "CH_USER": USER, "CH_PASSWORD": PW, "SHOWBACK_URL": "http://showback-fake:8080", "SHOWBACK_ORG": org,
             "RETRY_ATTEMPTS": "2", "RETRY_INITIAL_BACKOFF": "1", "RETRY_MAX_BACKOFF": "1", "REQUEST_TIMEOUT": "5", "PASSES": " ".join(str(n) for n in nows), **env}
        name = f"llm-catchup-run-{PID}-{seq[0]}"
        cmd = ["docker", "run", "-d" if detach else "--rm", "--name", name, "--network", NET, "--user", "65534", "--read-only", "--tmpfs", "/work:rw,mode=1777",
               "-v", f"{f}:/scripts:ro", "-v", f"{tok}:/var/run/secrets/showback:ro"]
        for k, v in e.items():
            cmd += ["-e", f"{k}={v}"]
        return name, cmd + [chart["image"], "sh", "/scripts/passes.sh"]

    def run(chart, org, nows, script=None, **env):
        """One entry per pass: (exit code, log lines). Every stdout line of a pass must be JSON and stderr empty."""
        _, cmd = command(chart, org, nows, env, script)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        out, text = [], ""
        for x in r.stdout.splitlines():
            if x.startswith("@@ "):
                out.append((int(x[3:]), parse(text)))
                text = ""
            else:
                text += x + "\n"
        if len(out) != len(nows) or r.stderr.strip() or any("unparsed" in x for _, logs in out for x in logs):
            check(False, f"{org}: {len(out)} of {len(nows)} passes ended, stderr {r.stderr.strip()[:200]!r}")
        return out + [(None, [])] * (len(nows) - len(out))

    def fixed(logs, msg, part=None):
        return [x for x in logs if x.get("msg") == msg and part in (None, x.get("part"))]

    def missing(org, a, b):
        """The (tenant, window) pairs of the traffic in [a, b) that are not in the ledger with the right sum."""
        have = {(r["tenant"], r["windowStart"]): r["quantity"] for r in ledger(org)}
        return [k for k, q in WANT.items() if a <= epoch(k[1]) < b and abs(have.get(k, -1) - q) > 1e-9]

    def twice(org):
        recs = ledger(org)
        return len(recs) - len({(r["tenant"], r["windowStart"]) for r in recs})

    started = []
    fake_port = free_port()
    try:
        sh("docker", "network", "create", NET)
        started.append(("net", NET))
        subprocess.run(["docker", "run", "-d", "--name", CH_NAME, "--network", NET, "--network-alias", "llm-ch", "-e", f"CLICKHOUSE_USER={USER}",
                        "-e", f"CLICKHOUSE_PASSWORD={PW}", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", chusers.IMAGE], check=True, capture_output=True)
        started.append(("ctr", CH_NAME))
        subprocess.run(["docker", "run", "-d", "--name", FAKE_NAME, "--network", NET, "--network-alias", "showback-fake", "-p", f"127.0.0.1:{fake_port}:8080",
                        "-v", f"{ROOT}/tests/fixtures/fake-showback.py:/app/fake.py:ro", "-v", f"{tok}:/tok", "-v", f"{state}:/state",
                        PY_IMAGE, "python", "/app/fake.py", "8080"], check=True, capture_output=True)
        started.append(("ctr", FAKE_NAME))
        for _ in range(90):
            # The image starts a first server for its own setup, without the network: ask over the network name, from outside localhost.
            if sh("docker", "exec", CH_NAME, "clickhouse-client", "--host", "llm-ch", "--user", USER, f"--password={PW}", "-q", "SELECT 1").stdout.strip() == "1":
                break
            time.sleep(1)
        else:
            return check(False, "ClickHouse answers")
        for _ in range(30):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/healthz", timeout=2)
                break
            except Exception:  # noqa: BLE001
                time.sleep(1)
        else:
            return check(False, "the fake showback answers")

        def ddl(host):
            _, cmd = command(new, "ddl", [], {**new["ddl_env"], "CH_HOST": host, "CH_PORT": "9000", "CH_CONNECT_TIMEOUT": "3"}, None)
            r = subprocess.run(cmd[:-1] + ["/scripts/ddl.sh"], capture_output=True, text=True, timeout=300)
            return r.returncode, parse(r.stdout)
        check(ch("CREATE DATABASE IF NOT EXISTS llm_usage")[0] and ch((ROOT / "tests/fixtures/otel_logs.sql").read_text())[0], "(setup) the database and otel_logs")
        rc, logs = ddl("llm-ch")
        check(rc == 0, f"(setup) the chart's ddl.sh makes the view ({rc}, {[x.get('error') for x in logs]})")
        ok, out = insert(ROWS)
        check(ok and ch("SELECT count() FROM llm_usage.gateway_cost") == (True, str(len(ROWS))), f"(setup) {len(ROWS)} rows are in the view {out[:200]}")

        # ------------------------------------------------------------------------------ 1. older_block --
        body = new["run"]
        a = body.index("OLDER_BLOCK=7200")
        func = body[a:body.index("\n}\n", a) + 3]

        def blocks(text, ends):
            f = scripts / "blocks.sh"
            f.write_text('W=300; CATCH_UP=true\n' + text + 'for PASS_END in $PASSES; do CURRENT_FROM=$(( PASS_END - 1800 )); echo "$PASS_END $(older_block)"; done\n')
            os.chmod(f, 0o644)
            r = sh("docker", "run", "--rm", "--user", "65534", "-v", f"{f}:/b.sh:ro", "-e", "PASSES=" + " ".join(map(str, ends)), new["image"], "sh", "/b.sh")
            got = [tuple(map(int, x.split())) for x in r.stdout.splitlines()]
            check(len(got) == len(ends) and not r.stderr.strip(), f"older_block ran for {len(ends)} passes {r.stderr.strip()[:200]}")
            return got

        def uncovered(got, n, age):
            """Windows between the current ones and `age` seconds that n passes in a row, from any of them on, do not send."""
            bad = 0
            for i in range(len(got) - n + 1):
                sent = {t for x in got[i:i + n] if len(x) == 3 for t in range(x[1], x[2], W)}
                bad += sum(1 for t in range(got[i][0] - age, got[i][0] - 1800, W) if t not in sent)
            return bad
        five = blocks(func, [BASE + i * W for i in range(17 * 24 + 17)])
        check(all((x[1:] or None) == model_block(x[0]) for x in five), "older_block: the same block as the test's own search among the last 17, for 425 passes")
        check(all(len(x) == 1 or (x[1] % W == 0 and x[2] % W == 0 and x[2] <= x[0] - 1800 and x[1] >= x[0] - 34 * H) for x in five),
              "older_block: whole windows, never one of the current part's, never older than 34 hours")
        check(uncovered(five, 17, int(30.5 * H)) == 0, "older_block: any 17 passes in a row send every window up to 30.5 hours old")
        check(uncovered(five, 16, int(30.5 * H)) > 0, "CONTROL: 16 passes in a row do not")
        hourly = blocks(func, [BASE + i * H for i in range(40)])
        check(uncovered(hourly, 17, 14 * H) == 0, "older_block on an hourly schedule: 17 passes send every window up to 14 hours old")
        twelve = blocks(changed(func, "OLDER_BLOCKS=17", "OLDER_BLOCKS=12"), [BASE + i * H for i in range(40)])
        check(uncovered(twelve, 17, 14 * H) > 0, "COUNTER-TEST: with 12 blocks, which is not prime, the hourly schedule leaves blocks out")
        off = run(new, "off", [P_NOW], CATCH_UP="false")[0]
        check(off[0] == 0 and [r["windowStart"] for r in ledger("off") if r["windowStart"] != iso(P)] == [] and len(ledger("off")) == 1100
              and not [x for x in off[1] if x.get("part") == "older"], "catchUp.enabled false: only the current windows, no line for an older part")

        # ----------------------------------------------------------------------------- 2. disturbances --
        def disturbance(name, hours, start, **kw):
            """One good pass at `start`, no success until `start + hours`, then 17 good passes, 5 minutes apart. The writer keeps no state and showback
            stores nothing meanwhile, so the passes in between are represented by the first, one in the middle and the last."""
            end = start + hours * H
            during = [start + W + 30, start + hours * H // 2 // W * W + 30, end - W + 30]
            after = [end + i * W + 30 for i in range(17)]
            res = {}
            for label, chart in (("new", new), ("old", old)):
                org = f"{name}-{label}"
                scenario()
                run(chart, org, [start + 30])
                scenario(**kw)
                bad = run(chart, org, during)
                scenario()
                good = run(chart, org, after)
                res[label] = (org, bad, good, missing(org, start - 1800, after[-1] - 30))
            org, bad, good, miss = res["new"]
            check(all(rc == 0 for rc, _ in good) and not miss, f"{name}: after 17 passes every window is in the ledger with the right sum ({len(miss)} missing, exit codes {sorted({rc for rc, _ in good})})")
            check(twice(org) == 0, f"{name}: no window is there twice")
            check(all(len(fixed(logs, "usage not accepted", "current")) == 1 and not fixed(logs, "usage accepted") and not [x for x in logs if x.get("part") == "older"] for _, logs in bad),
                  f"{name}: each pass during the disturbance writes one 'usage not accepted' for the current part and does not start an older one")
            want_miss = 2 * (hours * 12 - 6)
            check(len(res["old"][3]) == want_miss, f"{name}: CONTROL: chart 0.3.5 comes out differently, by {want_miss} records ({len(res['old'][3])})")
            return after, bad

        after2h, bad = disturbance("away-2h", 2, BASE + 4 * H, always=503)
        check(all(rc == 1 and fixed(logs, "usage not accepted")[0]["reason"] == "no answer or a server error" and fixed(logs, "usage not accepted")[0]["http_status"] == 503 for rc, logs in bad),
              "away-2h: the reason is 'no answer or a server error', with the status, exit 1")
        disturbance("away-23h", 23, BASE + 6 * H, always=503)
        _, bad = disturbance("account-1h", 1, BASE + 20 * H, always=401)
        check(all(rc == 2 and fixed(logs, "usage not accepted")[0]["reason"] == "account refused" and fixed(logs, "usage not accepted")[0]["http_status"] == 401 for rc, logs in bad),
              "account-1h: the reason is 'account refused', exit 2")

        before = {(r["tenant"], r["windowStart"]): r["quantity"] for r in ledger("away-2h-new")}
        scenario()
        run(new, "away-2h-new", after2h)
        again = {(r["tenant"], r["windowStart"]): r["quantity"] for r in ledger("away-2h-new")}
        check(again == before and twice("away-2h-new") == 0, f"all 17 passes repeated: the ledger is the same, nothing counts twice ({len(before)} records)")
        run(new, "away-2h-new", after2h, REC_SOURCE="another")
        check(twice("away-2h-new") > 0, "CONTROL: the same passes under another record.source do count twice, so the ledger can show it")

        # Passes that are stopped halfway, then 40 minutes without any pass, then 17 good ones.
        k0 = BASE + 10 * H
        for label, chart, hang, stored in (("new", new, 2, 1), ("old", old, 1, 0)):
            org = f"stopped-{label}"
            for n in (k0 + 30, k0 + W + 30):
                scenario(hang_at=hang, hang_seconds=120)
                name, cmd = command(chart, org, [n], {"BATCH_MAX_RECORDS": "6", "REQUEST_TIMEOUT": "60"}, None, detach=True)
                started.append(("ctr", name))
                subprocess.run(cmd, check=True, capture_output=True)
                for _ in range(60):
                    # busy in the request that gets no answer: the ones before it are stored, and wget is running
                    if len(requests_seen()) == stored and "/v1/usage" in sh("docker", "top", name).stdout:
                        break
                    time.sleep(0.5)
                else:
                    check(False, f"{org}: the pass reaches request {hang}")
                sh("docker", "kill", name)
            half = missing(org, k0 - 1800, k0 + W)
            scenario()
            resume = [k0 + 9 * W + i * W + 30 for i in range(17)]
            run(chart, org, resume)
            miss = missing(org, k0 - 1800, resume[-1] - 30)
            if label == "new":
                check(0 < len(half) < 14 and not miss and twice(org) == 0,
                      f"stopped halfway twice: part of the records is there before ({14 - len(half)} of 14), after 17 passes all are, none twice ({len(miss)} missing)")
            else:
                check(len(miss) > 0, f"stopped: CONTROL: chart 0.3.5 comes out differently, by {len(miss)} records")

        # A line that arrives late, for a window that was sent hours ago.
        t_late = BASE + 12 * H
        late_passes = [t_late + 5 * H + i * W + 30 for i in range(17)]
        insert([row(t_late + 5, "late", 0.5)])
        for label, chart in (("new", new), ("old", old)):
            scenario()
            run(chart, f"late-{label}", [t_late + W + 30])
        insert([row(t_late + 6, "late", 0.25)])
        got = {}
        for label, chart in (("new", new), ("old", old)):
            run(chart, f"late-{label}", late_passes)
            got[label] = [r["quantity"] for r in ledger(f"late-{label}") if r["tenant"] == "late"]
        check(got["new"] == [0.75], f"a line that arrives 5 hours late corrects its window: one record, 0.75 ({got['new']})")
        check(got["old"] == [0.5], f"CONTROL: chart 0.3.5 comes out differently, 0.5 ({got['old']})")

        # --------------------------------------------------------------- 3. requests and refused records --
        one = {"CATCH_UP": "false"}
        scenario()
        rc, logs = run(new, "sizes", [P_NOW], **one)[0]
        sizes = [len(json.loads(r["body"])) for r in requests_seen()]
        check(rc == 0 and sizes == [500, 500, 100] and len(ledger("sizes")) == 1100, f"1100 records go in requests of 500, 500 and 100 ({sizes}, exit {rc})")
        acc = fixed(logs, "usage accepted", "current")
        check(len(acc) == 1 and (acc[0]["records"], acc[0]["requests"], acc[0]["refused"]) == (1100, 3, 0) and acc[0]["window_end"] == iso(P + W), f"one 'usage accepted' with the counts ({acc})")
        check(all(len({x["source"] for x in json.loads(r["body"])}) == 1 for r in requests_seen()), "every request holds records of one source only")
        scenario()
        rc, logs = run(new, "bytes", [P_NOW], BATCH_MAX_BYTES="10000", **one)[0]
        lens = [len(r["body"].encode()) for r in requests_seen()]
        check(rc == 0 and max(lens) <= 10000 and max(lens) > 9000 and len(ledger("bytes")) == 1100, f"with maxBytes 10000 no request is longer and the space is used ({len(lens)} requests, longest {max(lens)})")

        scenario(refuse_tenants=[BAD])
        rc, logs = run(new, "bad", [P_NOW], **one)[0]
        have = {r["tenant"] for r in ledger("bad")}
        ref = fixed(logs, "usage record refused")
        check(have == set(OWNERS) - {BAD}, f"one refused record in the middle: the other 1099 are in the ledger ({len(have)})")
        check(len(ref) == 1 and (ref[0]["window_start"], ref[0]["metric"], ref[0]["http_status"], ref[0]["reason"], ref[0]["part"]) == (iso(P), "llm_cost_usd", 400, "record not valid", "current"),
              f"one 'usage record refused' with window, metric, status and reason ({ref})")
        check(rc == 3 and len(fixed(logs, "usage accepted", "current")) == 1 and not fixed(logs, "usage not accepted"), f"the rest of the part is 'usage accepted', exit 3 (exit {rc})")
        extra = len(requests_seen()) - 3
        check(10 <= extra <= 18, f"it takes {extra} extra requests, at most 18")
        check(not any(o in json.dumps(logs) for o in OWNERS), "no log line names an owner")
        check(any(BAD in x for x in [r["body"] for r in requests_seen()]), "CONTROL: the owner's name was in the requests, so the line before can fail")
        scenario(refuse_tenants=[BAD])
        rc, _ = run(old, "bad-old", [P_NOW])[0]
        check(rc == 3 and not ledger("bad-old"), f"CONTROL: chart 0.3.5 comes out differently (exit {rc}, {len(ledger('bad-old'))} records)")

        # The same record refused in both parts, with a budget that is enough for one of them.
        def both(org, script=None):
            scenario(refuse_tenants=[BAD])
            rc, logs = run(new, org, [P_NOW], script=script, SPLIT_REQUESTS="20")[0]
            return logs, len([r for r in ledger(org) if r["windowStart"] == iso(P)]), len([r for r in ledger(org) if r["windowStart"] == iso(Q)])
        logs, cur, older = both("both")
        check((cur, older) == (1099, 1099) and sorted(x["part"] for x in fixed(logs, "usage record refused")) == ["current", "older"] and len(fixed(logs, "usage accepted")) == 2,
              f"refused in both parts: each part has its own 20 extra requests, 1099 records arrive in each ({cur}, {older})")
        logs, cur, older = both("both-shared", changed(new["run"], "SPLITS=$SPLIT_REQUESTS;", "SPLITS=${SPLITS:-$SPLIT_REQUESTS};"))
        check(cur == 1099 and older < 1099 and [x["reason"] for x in fixed(logs, "usage not accepted", "older")] == ["too many records refused"],
              f"COUNTER-TEST: with one budget for both the older part stops early and says 'too many records refused' ({cur}, {older})")

        scenario(max_bytes=40000)
        rc, logs = run(new, "small", [P_NOW], **one)[0]
        check(rc == 0 and len(ledger("small")) == 1100 and not fixed(logs, "usage record refused"), f"a limit of showback below the batch size: halving meets it, all 1100 arrive, none is called refused (exit {rc})")
        scenario(always=400)
        rc, logs = run(new, "all-bad", [P_NOW], **one)[0]
        na = fixed(logs, "usage not accepted")
        check(rc == 3 and len(na) == 1 and na[0]["reason"] == "every record refused" and na[0]["accepted"] == 0 and not fixed(logs, "usage record refused") and len(requests_seen()) <= 43,
              f"everything refused: one 'usage not accepted', no record is blamed, at most 40 extra requests ({len(requests_seen())} requests, exit {rc})")

        # ------------------------------------------------------------------ 4. the fixed lines and exit codes --
        scenario(before=iso(P - 1800), before_status=503)
        rc, logs = run(new, "older-fails", [P_NOW])[0]
        na = fixed(logs, "usage not accepted")
        check(rc == 0 and len(fixed(logs, "usage accepted", "current")) == 1 and [(x["part"], x["window_start"]) for x in na] == [("older", iso(Q - 600))],
              f"the older block fails while the current windows go through: 'usage not accepted' with part older and its block, exit 0 ({na}, exit {rc})")
        check([r["status"] for r in requests_seen()].count(503) == 1, "the older block gets one try")
        for code in (401, 403):
            scenario(always=code)
            rc, logs = run(new, f"refused-{code}", [P_NOW])[0]
            check(rc == 2 and len(requests_seen()) == 1 and [(x["part"], x["reason"]) for x in fixed(logs, "usage not accepted")] == [("current", "account refused")],
                  f"{code}: one request, not halved, not retried, no older block, exit 2 ({len(requests_seen())} requests, exit {rc})")

        slow = {"BATCH_MAX_RECORDS": "50", "PASS_BUDGET": "20"}
        guard = '''if [ "$(left)" -lt "$REQUEST_TIMEOUT" ] &&'''
        for org, script in (("slow", None), ("slow-mutant", changed(new["run"], guard, "if false &&"))):
            scenario(delay=2)
            t0 = time.time()
            rc, logs = run(new, org, [P_NOW], script=script, **slow)[0]
            took, na = time.time() - t0, fixed(logs, "usage not accepted")
            if script is None:
                check(rc == 1 and took < 35 and [(x["part"], x["reason"]) for x in na] == [("current", "no time left")] and 0 < na[0]["accepted"] == len(ledger(org)) < 1100,
                      f"a slow showback: the pass stops by itself inside its 20 s and says so, with what was accepted ({took:.0f} s, {na}, exit {rc})")
            else:
                check(took > 40 and not [x for x in na if x["part"] == "current"], f"COUNTER-TEST: without the time check the same pass goes on for {took:.0f} s")
        scenario()
        rc, logs = run(new, "short", [P_NOW], PASS_BUDGET="30")[0]
        check(rc == 0 and len(fixed(logs, "usage accepted", "current")) == 1 and [(x["part"], x["reason"]) for x in fixed(logs, "usage not accepted")] == [("older", "no time left")],
              f"no time left for the older block: the current windows are accepted, the older part says so, exit 0 (exit {rc})")

        scenario()
        rc, logs = run(new, "no-ch", [P_NOW], CH_HOST="llm-ch-away", CH_CONNECT_TIMEOUT="3")[0]
        check(rc == 4 and not requests_seen() and [(x["part"], x["reason"]) for x in fixed(logs, "usage not accepted")] == [("current", "clickhouse")], f"ClickHouse away: one line with the reason clickhouse, exit 4 (exit {rc})")
        rc, logs = ddl("llm-ch-away")
        check(rc == 4 and [(x["part"], x["reason"]) for x in fixed(logs, "usage not accepted")] == [("current", "clickhouse")], f"ClickHouse away: the initContainer writes the same line, since run.sh does not start (exit {rc})")
        scenario()
        rc, logs = run(new, "idle", [BASE - 40 * H])[0]
        check(rc == 0 and not requests_seen() and not [x for x in logs if x.get("part")] and fixed(logs, "nothing to send"), "nothing to send in either part: none of the fixed lines, exit 0")

        # ----------------------------------------------------------------------------- 5. the edge of the range --
        qty = {}
        for label, chart in (("new", new), ("old", old)):
            scenario()
            run(chart, f"edge-{label}", [EDGE + 6 * W + 30], **one)
            qty[label] = [r["quantity"] for r in ledger(f"edge-{label}") if r["tenant"] == "edge" and r["windowStart"] == iso(EDGE)]
        check(qty["new"] == [0.5], f"a call exported again in the first window of the range, first seen one window before it, is not counted again ({qty['new']})")
        check(qty["old"] == [1.5], f"CONTROL: chart 0.3.5 comes out differently, 1.5 ({qty['old']})")

        # ------------------------------------------------------------------------------- 6. observed.enabled --
        def paths(org, **kw):
            scenario(**kw)
            rc, logs = run(obs, org, [P_NOW], KUBE_TOKEN_FILE="/nonexistent", BATCH_MAX_RECORDS="2000")[0]
            return rc, logs, [(r["path"], r["status"]) for r in requests_seen()]
        rc, logs, got = paths("obs")
        check(rc == 0 and got == [("/v1/usage", 202), ("/v1/observed", 202), ("/v1/heartbeat", 202), ("/v1/usage", 202), ("/v1/observed", 202)],
              f"observed.enabled: the current part with its totals and heartbeat, then the older block with its totals and no heartbeat ({got}, exit {rc})")
        hb = json.loads(next(r["body"] for r in requests_seen() if r["path"] == "/v1/heartbeat"))
        check(hb["observed_at"] == iso(P + W) and hb["status"] == "ok", f"the heartbeat tells about the current windows ({hb})")
        rc, logs, got = paths("obs-403", statuses=[202, 403])
        check(rc == 2 and got == [("/v1/usage", 202), ("/v1/observed", 403), ("/v1/usage", 202)] and not fixed(logs, "usage not accepted"),
              f"a 403 on /v1/observed: exit 2, the older block's records still go, no 'usage not accepted' ({got}, exit {rc})")
    finally:
        for kind, name in reversed(started):
            if kind == "ctr":
                if failures and name in (CH_NAME, FAKE_NAME):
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
