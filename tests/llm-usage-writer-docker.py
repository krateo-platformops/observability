#!/usr/bin/env python3
"""krateo-llm-usage-writer, end to end: the real chart's script, the real ClickHouse users, a fake showback.

Rendered here, not copied: charts/krateo-llm-usage-writer's ConfigMap (run.sh) and CronJob env, and
charts/krateo-observability's users.d YAML and the schema applier. Run in Docker: ClickHouse 26.10.3.7 (what a production cluster
runs) with those users, the chart's own client image (clickhouse-client and busybox wget, as the CronJob runs it, as
uid 65534 on a read-only root) and tests/fixtures/fake-showback.py, which refuses what showback 0.3.0 refuses.

  1. ClickHouse access. With no otel_logs the chart's initContainer script (ddl.sh) logs one structured error and exits
     4, creates nothing, and the writer says the view is missing (exit 4). Once otel_logs exists, with rows in it, every
     user's row count on otel_logs and their SHOW GRANTS are taken; the next init creates the view (no ClickHouse
     restart); they are taken again and must be identical. The view is `DEFINER = llm_usage_ddl SQL SECURITY DEFINER`.
     llm_usage_ddl's SHOW GRANTS is exactly CREATE VIEW on llm_usage.* and SELECT on three columns of otel_logs, and it
     is refused everything else; llm_usage_writer's SHOW GRANTS is exactly one line, SELECT on the view; it reads the
     view, cannot read otel_logs (497), nor a column the view does not expose, nor write.
  2. The records. One batch, exact body, one record per (owner, instance, window) (the public route's records carry the
     line's tenant as resourceId, an agent gateway's leave the field out), sums per owner per window, a quote and a
     non-ASCII character in an owner, no record id; lines of another service, unpriced lines, an unusable cost
     (text, negative, nan), the open window and the windows older than 6 are not in any record; owner-less lines are
     not posted and are counted per window in a structured log line. A second pass re-sends the same 6 windows; a
     pass 5 minutes later slides by one window.
  3. The client. The token is read from its file on every request (the fake rotates it after each request and refuses
     a stale one); 503 is retried and then succeeds; 401 and 403 are not retried and exit 2; another 4xx exits 3;
     retries run out with exit 1; an unreachable showback and a missing token file are retryable, never a hang.
  4. Catch-up and the ledger check. A pass starts at the end of the last window showback says was completely written, not only at the fixed
     look-back: a gap of 25 windows is sent in one pass, a longer one over several slices (the heartbeat moves by the slice), a gap older than
     the store keeps its rows logs one error and starts at the oldest row left, an unreadable checkpoint falls back to the look-back and says
     so, and a checkpoint newer than the look-back changes nothing. The ledger check finds the owner whose ledger is short of the store
     (mismatch), finds nothing once the gap is filled (ok), says "not done" for a caller that is not a reader (403), and logs no owner's name.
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

DDL_GRANT = "GRANT CREATE VIEW, DROP VIEW ON llm_usage.*, SELECT(TimestampTime, ServiceName, ScopeName, LogAttributes, TraceId, SpanId) ON default.otel_logs"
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
# The days are relative to the clock, never fixed. The table is built from the collectors' real DDL, whose
# TTL TimestampTime + toIntervalDay(7) (ttl_only_drop_parts = 1) drops a row once it is 7 days old: with fixed dates
# the two 2026-12-01 rows vanished on 2026-12-08 and this test failed with 28 rows instead of 30. Same times of day
# as before, so every window and expected record keeps its meaning; the days stay well inside the TTL.
_TODAY = time.gmtime()
BASE_DAY = calendar.timegm((_TODAY.tm_year, _TODAY.tm_mon, _TODAY.tm_mday, 0, 0, 0)) - 86400   # yesterday 00:00 UTC
LONELY_DAY = BASE_DAY - 2 * 86400                                                               # two days earlier
NOW = BASE_DAY + 10 * 3600 + 7 * 60 + 30  # END is 10:05, the 6 windows start at 09:35
OLD = time.strftime("%Y-%m-%d ", time.gmtime(BASE_DAY))  # the day of every row below, UTC
W = lambda hm, s=10: f"{OLD}{hm}:{s:02d}.000000000"  # noqa: E731


def line(when, owner, cost, service="krateo-agent-gateway", tid="", sid="", tokens=None, scope="request", tenant=None, status=None):
    la = {}
    if tokens:
        la.update(tokens)
    if owner is not None:
        la["owner"] = owner
    if cost is not None:
        la["cost_usd"] = cost
    if tenant is not None:  # the agent gateways' rows carry no tenant; the public route's rows carry the key's tenant (the instance name)
        la["tenant"] = tenant
    if status is not None:
        la["cost_status"] = status
    return {"Timestamp": when, "ServiceName": service, "ScopeName": scope, "SeverityText": "INFO", "Body": "request",
            "LogAttributes": la, "TraceId": tid, "SpanId": sid}


ROWS = [
    # window 10:00 (the newest complete one): alice has three lines, bob one; two lines have no owner
    # (the 10:02 line has the scope agentgateway >= 1.6 names its access log, the others `request`: both must bill)
    line(W("10:01"), "alice", "0.1"), line(W("10:02"), "alice", "0.2", scope="agentgateway.access"), line(W("10:04", 59), "alice", "0.05"),
    line(W("10:03"), "bob", "1.5"),
    line(W("10:01", 20), "", "0.7"), line(W("10:02", 20), None, "0.3"),
    # window 09:55: alice 0.25, and three priced lines whose cost is not usable
    line(W("09:56"), "alice", "0.25"), line(W("09:57"), "alice", "abc"), line(W("09:58"), "alice", "-1"),
    line(W("09:59"), "alice", "nan"),
    # window 09:55 also: two priced-at-zero lines (a model outside the cost catalog), one with an owner, one without;
    # a 0 is unpriced: never posted, counted as unpriced
    line(W("09:59", 20), "alice", "0", tokens={"tokens_in": "12"}), line(W("09:59", 30), "", "0.0", tokens={"gen_ai.usage.input_tokens": "5"}),
    # a model line with no cost at all and tokens: the view lets it through, the job counts it as unpriced
    line(W("09:59", 35), "alice", None, tokens={"tokens_in": "7"}),
    # a refusal (403): cost "0", no tokens. Not a model call: not posted, not warned, counted in the summary
    line(W("09:59", 40), "alice", "0"), line(W("09:59", 45), "alice", "0", tokens={"tokens_in": "0"}),
    # window 09:50: an owner with a quote and a non-ASCII character
    line(W("09:52"), 'o"wner é', "0.5"),
    # window 09:40: one call exported twice (same TraceId and SpanId, an OTLP retry) counts once; two id-less lines with
    # the same cost both count; a line with a TraceId and no SpanId is not merged with its twin either
    line(W("09:41"), "dave", "0.4", tid="t1", sid="s1"), line(W("09:41", 5), "dave", "0.4", tid="t1", sid="s1"),
    line(W("09:42"), "dave", "0.01"), line(W("09:42"), "dave", "0.01"),
    line(W("09:43"), "dave", "0.03", tid="t2"), line(W("09:43"), "dave", "0.03", tid="t2"),
    # window 09:35, the oldest of the six
    line(W("09:36"), "bob", "2.0"),
    # not in any record: before the 6 windows, the open window, another service, unpriced, an empty cost
    line(W("09:34", 59), "alice", "9.0"), line(W("10:05"), "alice", "5.0"),
    line(W("10:01"), "alice", "100", service="some-other-service"),
    line(W("10:01", 30), "alice", None), line(W("10:01", 40), "alice", ""),
    # NOT billed: what a tenant child's stdout reaches otel_logs as. The host's filelog ships the child gateway's stdout under the
    # gateway's ServiceName from a tenant namespace, and such a row has no instrumentation scope (ScopeName is empty). Even with the
    # priced attributes written into it (forged here: the worst case), it must not bill. In a closed window, in range, owner and cost
    # usable, so any record for these owners is the guard failing; the positive controls are the `request` and
    # `agentgateway.access` rows above, which do bill in the same run.
    line(W("10:02", 40), "mallory", "9.5", scope=""), line(W("10:03", 40), "mallory", "9.5", scope="", service="krateo-agent-gateway-platform"),
    line(W("10:03", 45), "mallory", "9.5", scope="some.other.logger"),
    line(W("10:03", 50), "mallory", "9.5", scope="", service="krateo-gateway", tenant="evil", status="priced"),
    # The PUBLIC LLM route (ServiceName krateo-gateway, OTLP scope agentgateway.access, owner and tenant from the API key's metadata).
    # In window 10:00: acme-user bills on tenant acme (resourceId acme); one owner on two instances is two records; a JWT call has owner ''
    # and tenant '' and is unattributable.
    line(W("10:01", 50), "acme-user", "0.002", scope="agentgateway.access", service="krateo-gateway", tenant="acme", status="priced"),
    line(W("10:02", 50), "multi-user", "0.25", scope="agentgateway.access", service="krateo-gateway", tenant="tenant-a", status="priced"),
    line(W("10:02", 55), "multi-user", "0.5", scope="agentgateway.access", service="krateo-gateway", tenant="tenant-b", status="priced"),
    line(W("10:03", 55), "", "0.4", scope="agentgateway.access", service="krateo-gateway", tenant="", status="priced"),
    # In window 09:55, with model tokens: unpriced, and missing, with no cost (the gateway leaves cost_usd out); one `unpriced` that still
    # carries a cost (the status wins). None may bill: the positive control is acme-user's 10:00 record, in the same run.
    line(W("09:56", 30), "acme-user", None, scope="agentgateway.access", service="krateo-gateway", tenant="acme", status="missing", tokens={"tokens_in": "9"}),
    line(W("09:56", 40), "acme-user", None, scope="agentgateway.access", service="krateo-gateway", tenant="acme", status="unpriced", tokens={"tokens_in": "4"}),
    line(W("09:56", 50), "acme-user", "0.3", scope="agentgateway.access", service="krateo-gateway", tenant="acme", status="unpriced", tokens={"tokens_in": "6"}),
]
# one owner-less window by itself, on another day: a pass over it has nothing to post
LONELY_NOW = LONELY_DAY + 10 * 3600 + 7 * 60 + 30
LONELY = time.strftime("%Y-%m-%d ", time.gmtime(LONELY_DAY))
ROWS += [line(f"{LONELY}10:01:10.000000000", "", "0.4"), line(f"{LONELY}10:02:10.000000000", None, "0.6")]


def rec(tenant, ws, qty, blueprint="_gateway", org="default", res=None):
    """res: the instance (resourceId); None for an agent-gateway record, which leaves the field out."""
    r = {"org": org, "tenant": tenant, "blueprint": blueprint}
    if res:
        r["resourceId"] = res
    return {**r, "metric": "llm_cost_usd", "quantity": qty, "unit": "USD",
            "windowStart": iso(ws), "windowEnd": iso(ws + 300), "source": "gateway"}


def body(recs):
    """The batch as the script sends it: one array, no spaces, quantities without a trailing .0."""
    def enc(r):
        q = r["quantity"]
        r = {**r, "quantity": "@Q@"}
        return json.dumps(r, separators=(",", ":"), ensure_ascii=False).replace('"@Q@"', repr(q) if q != int(q) else str(int(q)))
    return "[" + ",".join(enc(r) for r in recs) + "]"


T = BASE_DAY + 9 * 3600 + 35 * 60
EXPECT = [rec("bob", T, 2), rec("dave", T + 300, 0.48), rec('o"wner é', T + 900, 0.5), rec("alice", T + 1200, 0.25),
          rec("acme-user", T + 1500, 0.002, res="acme"), rec("alice", T + 1500, 0.35), rec("bob", T + 1500, 1.5),
          rec("multi-user", T + 1500, 0.25, res="tenant-a"), rec("multi-user", T + 1500, 0.5, res="tenant-b")]
EXPECT_NEXT = [rec("dave", T + 300, 0.48), rec('o"wner é', T + 900, 0.5), rec("alice", T + 1200, 0.25),
               rec("acme-user", T + 1500, 0.002, res="acme"), rec("alice", T + 1500, 0.35), rec("bob", T + 1500, 1.5),
               rec("multi-user", T + 1500, 0.25, res="tenant-a"), rec("multi-user", T + 1500, 0.5, res="tenant-b"), rec("alice", T + 1800, 5)]


# ----------------------------------------------------------------------- interval-source fixtures (section 5) --
# An interval-kind cost source (here named as the session relay is: the chart hard-codes no name) writes one record per 60 s of
# an open session, plus a final one. Its own day (two days ago, inside the 7-day TTL), so the sections above never see it.
IV_DAY = BASE_DAY - 86400
IV_NOW = IV_DAY + 10 * 3600 + 7 * 60 + 30   # END is 10:05, the 6 windows start at 09:35
IT = IV_DAY + 9 * 3600 + 35 * 60
IVD = time.strftime("%Y-%m-%d ", time.gmtime(IV_DAY))
RELAY, RELAY_SCOPE = "krateo-llm-relay", "krateo.llm.relay"


def iw(hm, s=0):
    return f"{IVD}{hm}:{s:02d}.000000000"


def iline(when, owner, tenant, session, seq, secs, cost=None, status="priced", final=False, close=None, scope=RELAY_SCOPE):
    """One interval record: every LogAttribute is a string; cost_usd is ABSENT when unpriced; TraceId per session, SpanId per record."""
    end = calendar.timegm(time.strptime(when[:19], "%Y-%m-%d %H:%M:%S"))
    la = {"tenant": tenant, "owner": owner, "plan": "standard", "route": "chat", "provider": "p", "model": "m",
          "session_id": session, "seq": str(seq), "interval_start": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(end - int(secs))),
          "interval_seconds": str(secs), "cost_status": status, "final": "true" if final else "false"}
    if cost is not None:
        la["cost_usd"] = cost
    if close:
        la["close_reason"] = close
    return {"Timestamp": when, "ServiceName": RELAY, "ScopeName": scope, "SeverityText": "INFO", "Body": "interval",
            "LogAttributes": la, "TraceId": f"trace-{session}", "SpanId": f"span-{session}-{seq}"}


_S1 = [iline(iw("09:58"), "iv-alice", "inst1", "s1", 0, 60, "0.011"), iline(iw("09:59"), "iv-alice", "inst1", "s1", 1, 60, "0.012"),
       iline(iw("10:00"), "iv-alice", "inst1", "s1", 2, 60, "0.013"),
       iline(iw("10:01"), "iv-alice", "inst1", "s1", 3, 30, "0.0065", final=True, close="closed")]
_S2 = [iline(iw("09:58", 30), "iv-bob", "inst3", "s2", 0, 60, None, "unpriced"), iline(iw("09:59", 30), "iv-bob", "inst3", "s2", 1, 60, None, "unpriced"),
       iline(iw("10:00", 15), "iv-bob", "inst3", "s2", 2, 45, None, "unpriced", final=True, close="closed")]
# a session whose final record never arrived (the relay crashed): seq 0 and 1 only, unpriced
_S4 = [iline(iw("10:02"), "iv-carol", "inst4", "s4", 0, 60, None, "unpriced"), iline(iw("10:03"), "iv-carol", "inst4", "s4", 1, 60, None, "unpriced")]
IV_ROWS = (_S1 + [_S1[1], _S1[3]] + _S2 + [_S2[2], _S2[0]] + _S4   # the duplicates: the same TraceId and SpanId again, an exporter retry
           + [iline(iw("10:01", 30), "", "x", "s3", 0, 30, "0.003", final=True, close="closed")]   # priced, no owner: observed _unknown only
           # an interval row of the source's service under a scope that is not listed: never read
           + [iline(iw("10:02", 10), "iv-alice", "inst1", "s9", 0, 60, "9.0", scope="krateo.llm.other")]
           # request-kind rows of the same owners in the same window: behave as always
           + [line(iw("10:02"), "iv-alice", "0.1", service="krateo-gateway", scope="agentgateway.access", tenant="inst1", status="priced", tokens={"tokens_in": "5"}),
              line(iw("10:03"), "iv-bob", None, service="krateo-gateway", scope="agentgateway.access", tenant="inst3", status="unpriced", tokens={"tokens_in": "5"})])


def main():
    chart_docs = helm(WRITER, "--set", "enabled=true")
    cm = next(d for d in chart_docs if d["kind"] == "ConfigMap")
    cj = next(d for d in chart_docs if d["kind"] == "CronJob")
    podspec = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    container, init = podspec["containers"][0], podspec["initContainers"][0]
    image = container["image"]
    ddl_env = {e["name"]: e["value"] for e in init["env"] if "value" in e}
    base_env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    # Window 0: this test starts on a server with NO otel_logs (the collectors make it later). With the default window the schema Job
    # (0.1.87) makes the collector tables at the first apply; tests/otel-dedup-window-docker.py holds that.
    obs = helm("charts/krateo-observability", "--set", "global.otelDedup.window=0", "--set", "global.clickhouseDefaultUser.closed=false")
    chc = next(d for d in obs if d["kind"] == "ClickHouseCluster")
    euc = chc["spec"]["settings"]["extraUsersConfig"]
    schema = next(d for d in obs if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))["data"]
    check("llm_usage_writer" in euc["users"] and len(euc["users"]["llm_usage_writer"]["grants"]) == 1,
          "krateo-observability renders user llm_usage_writer with exactly one grants item")
    check("llm_usage_ddl" in euc["users"] and euc["users"]["llm_usage_ddl"]["grants"] == [{"query": DDL_GRANT}],
          "krateo-observability renders user llm_usage_ddl with exactly one grants item, the one statement")
    check(base_env["CH_VIEW"] == "llm_usage.gateway_cost" and "llm_usage.gateway_cost" in euc["users"]["llm_usage_writer"]["grants"][0]["query"],
          "the writer chart reads the view the user is granted")

    work = pathlib.Path(tempfile.mkdtemp(prefix="llm-writer-"))
    os.chmod(work, 0o755)
    tok, state, cfg, ktok = work / "tok", work / "state", work / "cfg", work / "ktok"
    for d in (tok, state, cfg, ktok):
        d.mkdir()
        os.chmod(d, 0o777 if d != cfg else 0o700)
    script = cfg / "run.sh"
    script.write_text(cm["data"]["run.sh"])
    os.chmod(script, 0o755)
    # The same chart with observed.enabled: its script and env (NS_SELECTOR, TENANT_LABEL) are what section 4 runs.
    obs_docs = helm(WRITER, "--set", "enabled=true", "--set", "observed.enabled=true")
    obs_cm = next(d for d in obs_docs if d["kind"] == "ConfigMap")
    obs_pod = next(d for d in obs_docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    obs_env = {e["name"]: e["value"] for e in obs_pod["containers"][0]["env"] if "value" in e}
    obs_script = cfg / "run-observed.sh"
    obs_script.write_text(obs_cm["data"]["run.sh"])
    os.chmod(obs_script, 0o755)
    # With the ledger check too (section 6): catchUp is on by default, so this render has both.
    lc_docs = helm(WRITER, "--set", "enabled=true", "--set", "observed.enabled=true", "--set", "ledgerCheck.enabled=true")
    lc_cm = next(d for d in lc_docs if d["kind"] == "ConfigMap")
    lc_pod = next(d for d in lc_docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    lc_env = {e["name"]: e["value"] for e in lc_pod["containers"][0]["env"] if "value" in e}
    lc_script = cfg / "run-ledger.sh"
    lc_script.write_text(lc_cm["data"]["run.sh"])
    os.chmod(lc_script, 0o755)
    (ktok / "token").write_text("test-token\n")  # the Kubernetes API token (not showback's), obviously fake
    os.chmod(ktok / "token", 0o644)
    # A test CA made now, and a second one for the negative control: the fake serves the namespace list over HTTPS on 8443 with a
    # certificate from the first and on 8444 with one from the second. The pod's ca.crt (here in ktok) is the first CA's.
    tlsd = work / "tls"
    tlsd.mkdir()

    def openssl(*a):
        r = subprocess.run(["openssl", *a], cwd=tlsd, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"openssl {' '.join(a[:2])} failed: {r.stderr[-300:]}")
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-subj", "/CN=test-ca", "-days", "2")
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca2.key", "-out", "ca2.crt", "-subj", "/CN=other-ca", "-days", "2")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", f"/CN={FAKE_ALIAS}")
    (tlsd / "ext").write_text(f"subjectAltName=DNS:{FAKE_ALIAS}\n")
    openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "good.crt", "-days", "2", "-extfile", "ext")
    openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca2.crt", "-CAkey", "ca2.key", "-CAcreateserial", "-out", "bad.crt", "-days", "2", "-extfile", "ext")
    for f in tlsd.iterdir():
        os.chmod(f, 0o644)
    os.chmod(tlsd, 0o755)
    shutil.copy(tlsd / "ca.crt", ktok / "ca.crt")
    os.chmod(ktok / "ca.crt", 0o644)
    ddl_script = cfg / "ddl.sh"
    ddl_script.write_text(cm["data"]["ddl.sh"])
    os.chmod(ddl_script, 0o755)
    pws = {u: secrets.token_urlsafe(24) for u in [*chusers.USERS, *chusers.PLAIN, "default"]}
    usersd, envfile = cfg / "users.yaml", cfg / "env"
    usersd.write_text(yaml.safe_dump(euc, sort_keys=True))
    os.chmod(usersd, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(chusers.env_file_lines(pws)) + "\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
    wenv = cfg / "writer.env"
    fd = os.open(wenv, os.O_WRONLY | os.O_CREAT, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write("CH_USER=llm_usage_writer\n")
        f.write(f"CH_PASSWORD={pws['llm_usage_writer']}\n")
    os.chmod(wenv, 0o644)  # read by docker, not by the container's user; a throwaway value
    denv = cfg / "ddl.env"
    fd = os.open(denv, os.O_WRONLY | os.O_CREAT, 0o644)
    with os.fdopen(fd, "w") as f:
        f.write("CH_USER=llm_usage_ddl\n")
        f.write(f"CH_PASSWORD={pws['llm_usage_ddl']}\n")

    port = free_port()
    fake_port = free_port()
    started = []
    try:
        sh("docker", "network", "create", NET)
        started.append(("net", NET))
        subprocess.run(["docker", "run", "-d", "--name", CH_NAME, "--network", NET, "--network-alias", "llm-ch",
                        "-p", f"127.0.0.1:{port}:8123", "--env-file", str(envfile),
                        "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro", chusers.IMAGE],
                       check=True, capture_output=True)
        started.append(("ctr", CH_NAME))
        subprocess.run(["docker", "run", "-d", "--name", FAKE_NAME, "--network", NET, "--network-alias", FAKE_ALIAS,
                        "-p", f"127.0.0.1:{fake_port}:8080",
                        "-v", f"{ROOT}/tests/fixtures/fake-showback.py:/app/fake.py:ro",
                        "-v", f"{tok}:/tok", "-v", f"{ktok}:/ktok:ro", "-v", f"{tlsd}:/tls:ro", "-v", f"{state}:/state", PY_IMAGE, "python", "/app/fake.py", "8080", "/tls"],
                       check=True, capture_output=True)
        started.append(("ctr", FAKE_NAME))
        if not check(wait_ready(port), "ClickHouse answers"):
            return
        schema_rc = chusers.apply_schema(CH_NAME, schema, "chart_ddl", pws["chart_ddl"])[0]  # the schema Job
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

        def requests_seen(everything=False):
            """The fake's request log. The catch-up's reads (GET /v1/feeds, GET /v1/usage/sum) are left out unless `everything`: the sections
            before 6 count requests exactly and do not mean those."""
            txt = (state / "requests.jsonl").read_text()
            rs = [json.loads(l) for l in txt.splitlines() if l.strip()]
            return rs if everything else [r for r in rs if not r["path"].startswith(("/v1/feeds", "/v1/usage/sum"))]

        def run_ddl(_env=None, _script=None):
            """The initContainer: the chart's ddl.sh, the DDL user's credentials only, no showback token, read-only root."""
            seq[0] += 1
            cmd = ["docker", "run", "--rm", "--name", f"llm-writer-ddl-{PID}-{seq[0]}", "--network", NET, "--user", "65534",
                   "--read-only", "--tmpfs", "/work:rw,mode=1777", "--env-file", str(denv),
                   "-v", f"{_script or ddl_script}:/scripts/ddl.sh:ro", "-e", "CH_HOST=llm-ch", "-e", "CH_PORT=9000"]
            for k in ("CH_VIEW", "COST_WHERE", "COST_INTERVAL_COND"):
                cmd += ["-e", f"{k}={(_env or ddl_env)[k]}"]
            r = subprocess.run(cmd + [image, "sh", "/scripts/ddl.sh"], capture_output=True, text=True, timeout=180)
            logs = []
            for l in r.stdout.splitlines():
                try:
                    logs.append(json.loads(l))
                except ValueError:
                    logs.append({"unparsed": l})
            return r.returncode, logs, r.stderr

        def run_writer(now=NOW, _script=None, _base=None, **env):
            seq[0] += 1
            name = f"llm-writer-run-{PID}-{seq[0]}"
            e = {**(_base or base_env), "CH_HOST": "llm-ch", "CH_PORT": "9000", "SHOWBACK_URL": f"http://{FAKE_ALIAS}:8080",
                 "RETRY_INITIAL_BACKOFF": "1", "RETRY_MAX_BACKOFF": "2", "REQUEST_TIMEOUT": "5",
                 "LLM_USAGE_NOW": str(now), **env}
            cmd = ["docker", "run", "--rm", "--name", name, "--network", NET, "--user", "65534", "--read-only",
                   "--tmpfs", "/work:rw,mode=1777", "--env-file", str(wenv),
                   "-v", f"{_script or script}:/scripts/run.sh:ro", "-v", f"{tok}:/var/run/secrets/showback:ro",
                   "-v", f"{ktok}:/var/run/secrets/kubernetes.io/serviceaccount:ro"]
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
        check(schema_rc == 0, "[ch] the schema applier succeeded on a server with no otel_logs")
        check(ch(port, "SELECT engine FROM system.databases WHERE name = 'llm_usage'") == (True, "Atomic"),
              "[ch] database llm_usage exists (Atomic)")
        check(ch(port, "EXISTS TABLE llm_usage.gateway_cost") == (True, "0"), "[ch] no view yet: nothing at ClickHouse start creates it")
        check(not chusers.server_errors(chusers.server_log(CH_NAME) or ["unreadable"]),
              "[ch] no server <Error> at that start")
        # Window 0 still makes otel_logs at the first start (0.1.89: the chart's otel_logs CREATE and its TimestampTime column do not depend on the
        # window). This test starts from a cluster whose collectors have not made it yet, so drop it.
        check(ch(port, "DROP TABLE IF EXISTS default.otel_logs SYNC")[0], "[ch] (setup) the chart's otel_logs is dropped: the state of a cluster before its collectors wrote")
        # The initContainer with no otel_logs: it logs that, as JSON, and fails; the view does not exist; the writer would not run.
        rc, logs, err = run_ddl()
        check(rc == 4 and len(logs) == 1 and logs[0].get("level") == "error" and "otel_logs does not exist yet" in logs[0].get("msg", "")
              and not logs[0].get("unparsed"),
              f"INIT with no otel_logs: one structured error line 'otel_logs does not exist yet', exit 4 ({rc}, {[l.get('msg') for l in logs]})")
        check(ch(port, "EXISTS TABLE llm_usage.gateway_cost") == (True, "0"), "[ch] the failed init created nothing")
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
        check(ch(port, "INSERT INTO default.otel_logs (Timestamp, ServiceName, ScopeName, SeverityText, Body, LogAttributes, TraceId, SpanId) FORMAT JSONEachRow\n"
                 + payload)[0], f"[ch] (setup) {len(ROWS)} gateway lines inserted")

        all_users = {**{u: k for u, k in pws.items() if u != "default"}, "default": ""}
        pre = {u: u for u in all_users if u not in ("llm_usage_writer", "llm_usage_ddl")}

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

        # No ClickHouse restart: the next scheduled pass's initContainer builds the view, and the writer then posts.
        rc, logs, err = run_ddl()
        check(rc == 0 and [l.get("msg") for l in logs] == ["view ready"], f"INIT once otel_logs exists: the view is created, exit 0 ({rc}, {[l.get('msg') for l in logs]} {[l.get('error') for l in logs]})")
        rc, logs, err = run_ddl()
        check(rc == 0, "INIT again: CREATE OR REPLACE with the same definition, exit 0")
        check(ch(port, "EXISTS TABLE llm_usage.gateway_cost") == (True, "1"), "[ch] the view exists, with no ClickHouse restart")
        ok, show = ch(port, "SHOW CREATE VIEW llm_usage.gateway_cost")
        flat = " ".join(show.replace("\\n", " ").split())
        check(ok and "DEFINER = llm_usage_ddl SQL SECURITY DEFINER" in flat and "DEFINER = default" not in flat,
              "[ch] the view is DEFINER = llm_usage_ddl SQL SECURITY DEFINER (not default)")
        print("     " + flat[:420])
        check(ok and all(c in flat for c in ("TimestampTime", "owner", "tenant", "cost_usd", "cost_status", "input_tokens", "TraceId", "SpanId", "interval_seconds", "session_id")) and "Body" not in flat.split("AS SELECT")[-1].split("FROM")[0]
              and "krateo-gateway\\'" in flat,
              "[ch] the view selects TimestampTime, owner, tenant, cost_usd, cost_status, input_tokens, TraceId, SpanId and nothing else, and reads the public route's Gateway")

        # An upgrade from writer 0.1.0: the view has its old three-column shape. The new initContainer replaces it by itself
        # (CREATE OR REPLACE VIEW, which needs DROP VIEW on llm_usage.*), and the writer's grant on the view still holds.
        old_view = ("CREATE OR REPLACE VIEW llm_usage.gateway_cost DEFINER = CURRENT_USER SQL SECURITY DEFINER AS "
                    "SELECT TimestampTime, LogAttributes['owner'] AS owner, LogAttributes['cost_usd'] AS cost_usd FROM default.otel_logs "
                    "WHERE ServiceName = 'krateo-agent-gateway' AND LogAttributes['cost_usd'] != '' SETTINGS optimize_functions_to_subcolumns = 0")
        check(ch(port, old_view, "llm_usage_ddl", pws["llm_usage_ddl"])[0], "[ch] (setup) the view in its chart 0.1.0 shape, three columns")
        ok, show_old = ch(port, "SHOW CREATE VIEW llm_usage.gateway_cost")
        check(ok and "TraceId" not in show_old and "input_tokens" not in show_old, "[ch] the 0.1.0 view has no TraceId, SpanId or input_tokens")
        rc, logs, err = run_ddl()
        ok, show_new = ch(port, "SHOW CREATE VIEW llm_usage.gateway_cost")
        check(rc == 0 and [l.get("msg") for l in logs] == ["view ready"] and ok and "TraceId" in show_new and "SpanId" in show_new and "input_tokens" in show_new,
              f"upgrade from 0.1.0: the initContainer replaces the old view by itself, exit 0, now exposing TraceId, SpanId, input_tokens ({rc}, {[l.get('error') for l in logs]})")
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost", "llm_usage_writer", pws["llm_usage_writer"])[0],
              "[ch] after the replace llm_usage_writer still reads the view (its grant is on the name)")

        s1 = snapshot()
        check(s1 == s0, f"[ch] every pre-existing user's otel_logs row count AND SHOW GRANTS are unchanged by the view and the two new users ({len(s0)} users)")
        for u in sorted(s0):
            if s1[u] != s0[u]:
                print(f"     {u}: before {s0[u]} after {s1[u]}")

        # The DDL user: its grants are EXACTLY the one statement, and it can do nothing else.
        d, dk = "llm_usage_ddl", pws["llm_usage_ddl"]
        ok, out = ch(port, "SHOW GRANTS", d, dk)
        check(ok and sorted(out.splitlines()) == sorted(["GRANT CREATE VIEW, DROP VIEW ON llm_usage.* TO llm_usage_ddl",
                                                         "GRANT SELECT(LogAttributes, ScopeName, ServiceName, SpanId, TimestampTime, TraceId) ON default.otel_logs TO llm_usage_ddl"]),
              f"[ch] llm_usage_ddl: SHOW GRANTS is exactly CREATE VIEW and DROP VIEW on llm_usage.* and SELECT on six columns of otel_logs ({out.splitlines()})")
        for g, want in (("CREATE VIEW ON llm_usage.*", "1"), ("DROP VIEW ON llm_usage.*", "1"), ("DROP VIEW ON default.*", "0"), ("DROP TABLE ON llm_usage.*", "0"), ("DROP TABLE ON default.*", "0"), ("SELECT(TimestampTime) ON default.otel_logs", "1"),
                        ("SELECT(LogAttributes) ON default.otel_logs", "1"), ("SELECT(ServiceName) ON default.otel_logs", "1"), ("SELECT(ScopeName) ON default.otel_logs", "1"),
                        ("SELECT(Body) ON default.otel_logs", "0"), ("SELECT(TraceId) ON default.otel_logs", "1"), ("SELECT(SpanId) ON default.otel_logs", "1"),
                        ("SELECT(ResourceAttributes) ON default.otel_logs", "0"),
                        ("SELECT ON default.otel_logs", "0"), ("SELECT ON default.otel_traces", "0"), ("CREATE VIEW ON default.*", "0"),
                        ("CREATE TABLE ON llm_usage.*", "0"), ("CREATE DATABASE ON *.*", "0"),
                        ("INSERT ON default.otel_logs", "0"), ("SELECT ON system.query_log", "0"), ("SELECT ON default.krateo_audit", "0")):
            check(ch(port, f"CHECK GRANT {g}", d, dk) == (True, want), f"[ch] llm_usage_ddl: CHECK GRANT {g} = {want}")
        for sql, what in (("SELECT Body FROM default.otel_logs LIMIT 1", "reading Body"), ("CREATE VIEW default.v AS SELECT TimestampTime FROM default.otel_logs", "a view outside llm_usage"),
                          ("CREATE VIEW llm_usage.v2 AS SELECT Body FROM default.otel_logs", "a view reading a column it has no grant on"),
                          ("CREATE DATABASE other", "CREATE DATABASE"), ("DROP DATABASE llm_usage", "DROP DATABASE"),
                          ("CREATE VIEW llm_usage.v3 DEFINER = default SQL SECURITY DEFINER AS SELECT TimestampTime FROM default.otel_logs", "a view defined as `default`")):
            got = ch(port, sql, d, dk)
            check(got[0] is False and got[1] in ("497", "164"), f"[ch] llm_usage_ddl refused ({got[1]}): {what}")
        # The one security property of DROP VIEW on llm_usage.*: it reaches nothing outside llm_usage. The targets are REAL
        # objects (a view the admin creates, and the existing otel_logs table), so a refusal is ACCESS_DENIED (497), never
        # UNKNOWN_TABLE (60), and each still exists, with its rows, afterwards.
        check(ch(port, "CREATE VIEW default.dedup_probe_v AS SELECT TimestampTime FROM default.otel_logs")[0], "[ch] (setup) a real view outside llm_usage, default.dedup_probe_v")
        for sql, what in (("DROP VIEW default.dedup_probe_v", "DROP VIEW on a real view outside llm_usage"),
                          ("DROP TABLE default.dedup_probe_v", "DROP TABLE on that view"),
                          ("DROP TABLE default.otel_logs", "DROP TABLE on a real table outside llm_usage")):
            check(ch(port, sql, d, dk) == (False, "497"), f"[ch] llm_usage_ddl: {what} is refused with 497 ACCESS_DENIED")
        check(ch(port, "EXISTS TABLE default.dedup_probe_v") == (True, "1") and ch(port, "EXISTS TABLE default.otel_logs") == (True, "1")
              and ch(port, "SELECT count() FROM default.otel_logs") == (True, str(len(ROWS))),
              "[ch] and the view and otel_logs still exist, otel_logs with all its rows")
        check(ch(port, "DROP VIEW default.dedup_probe_v")[0], "[ch] (cleanup) the probe view")
        check(ch(port, "EXISTS TABLE llm_usage.v2") == (True, "0") and ch(port, "EXISTS TABLE llm_usage.v3") == (True, "0"), "[ch] and nothing was created by them")
        u, k = "llm_usage_writer", pws["llm_usage_writer"]
        check(ch(port, "SHOW GRANTS", u, k) == (True, "GRANT SELECT ON llm_usage.gateway_cost TO llm_usage_writer"),
              "[ch] llm_usage_writer: SHOW GRANTS is exactly one line, SELECT on llm_usage.gateway_cost")
        priced = [r for r in ROWS if r["ServiceName"] in ("krateo-agent-gateway", "krateo-agent-gateway-platform", "krateo-gateway")
                  and r["ScopeName"] in ("request", "agentgateway.access")
                  and any(r["LogAttributes"].get(k) for k in ("cost_usd", "tokens_in", "gen_ai.usage.input_tokens"))]
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost", u, k) == (True, str(len(priced))),
              f"[ch] llm_usage_writer reads the view: {len(priced)} priced gateway lines of {len(ROWS)} rows")
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost WHERE owner = 'alice'", u, k)[0], "[ch] and filters it")
        # The scope guard, on the view itself. Positive control first (both scope names bill, so a zero below is not a dead view),
        # then the negatives: the stdout-style rows (empty scope, other scope) with forged owner and cost, on both gateway names.
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost WHERE owner = 'alice'", u, k)[1] not in ("0", ""),
              "[ch] CONTROL: the view holds alice's lines (scope request and agentgateway.access), so the guard below is tested against a live view")
        check(ch(port, "SELECT count() FROM default.otel_logs WHERE LogAttributes['owner'] = 'mallory'") == (True, "4"),
              "[ch] the forged rows are in otel_logs (4, as the admin sees them, one of them under the public route's krateo-gateway)")
        check(ch(port, "SELECT count() FROM llm_usage.gateway_cost WHERE owner = 'mallory'", u, k) == (True, "0"),
              "the view holds none of the stdout-style rows (empty scope, another scope; both agent gateways and krateo-gateway) even with owner and cost_usd forged in: they cannot bill")
        # The new columns are map subscripts of LogAttributes, read with optimize_functions_to_subcolumns = 0 like owner: the reader sees
        # them through the view, and the DDL user's column grant covers them.
        check(ch(port, "SELECT owner, tenant, cost_usd, cost_status FROM llm_usage.gateway_cost WHERE owner = 'acme-user' AND cost_usd = '0.002'", u, k) == (True, "acme-user\tacme\t0.002\tpriced"),
              "[ch] CONTROL: the reader reads tenant and cost_status through the view, for a krateo-gateway row (acme-user, acme, 0.002, priced)")
        ch(port, "SYSTEM FLUSH LOGS")  # system.query_log is created on the first flush; without it the refusal below would be UNKNOWN_TABLE (60), not ACCESS_DENIED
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
        check(r0.get("body") == body(EXPECT), "pass 1: the body is exactly the 9 expected records, one array, in this order")
        if r0.get("body") != body(EXPECT):
            g, w = str(r0.get("body")), body(EXPECT)
            i = next((i for i, (a, b) in enumerate(zip(g, w)) if a != b), min(len(g), len(w)))
            print(f"     differs at {i} of {len(g)}/{len(w)}:\n     got:  {g[max(0, i - 50):i + 90]!r}\n     want: {w[max(0, i - 50):i + 90]!r}")
        check(r0.get("path") == "/v1/usage" and r0.get("method") == "POST", "pass 1: POST /v1/usage")
        check(r0.get("authorization") == "Bearer tok-1" and r0.get("content_type") == "application/json",
              "pass 1: Authorization: Bearer <token file>, Content-Type: application/json")
        parsed = json.loads(r0.get("body") or "[]")
        base_fields = {"org", "tenant", "blueprint", "metric", "quantity", "unit", "windowStart", "windowEnd", "source"}
        check(all(set(r) in (base_fields, base_fields | {"resourceId"}) for r in parsed) and not any("recordId" in r or "record_id" in r for r in parsed),
              "pass 1: no record id; fields org, tenant, blueprint, metric, quantity, unit, windowStart, windowEnd, source, and resourceId only on a record that has an instance")
        with_res = [r for r in parsed if "resourceId" in r]
        check(len(with_res) == 3 and all(r["resourceId"] != "" for r in with_res) and not any(r.get("resourceId") == "" for r in parsed)
              and all(("resourceId" in r) == (r["tenant"] in ("acme-user", "multi-user")) for r in parsed),
              "pass 1: the public route's three records carry resourceId (their tenant), every agent-gateway record leaves the field out (never an empty one)")
        ar = {(r["tenant"], r.get("resourceId", "")): r for r in parsed if r["windowStart"] == iso(T + 1500)}
        check(ar.get(("acme-user", "acme"), {}).get("quantity") == 0.002 and ar.get(("acme-user", "acme"), {}).get("tenant") == "acme-user",
              "pass 1: a krateo-gateway row (agentgateway.access, owner acme-user, tenant acme, cost 0.002, priced) bills to tenant=owner with resourceId=tenant")
        check(set(k for k in ar if k[0] == "multi-user") == {("multi-user", "tenant-a"), ("multi-user", "tenant-b")}
              and ar[("multi-user", "tenant-a")]["quantity"] == 0.25 and ar[("multi-user", "tenant-b")]["quantity"] == 0.5,
              "pass 1: one owner on two instances is two records, same owner, different resourceId, each with its own sum")
        check(ar.get(("alice", ""), {}).get("quantity") == 0.35 and ar.get(("bob", ""), {}).get("quantity") == 1.5,
              "pass 1: REGRESSION: the agent-gateway rows (no tenant) bill as before, no resourceId")
        check(not any(r["tenant"] in ("mallory", "evil") or r.get("resourceId") == "evil" for r in parsed)
              and not any(r["tenant"] == "acme-user" and r["windowStart"] == iso(T + 1200) for r in parsed),
              "pass 1: the forged stdout-style rows (krateo-gateway, no scope) and the unpriced/missing rows of 09:55 are in no record")
        by = {(r["tenant"], r["windowStart"]): r["quantity"] for r in parsed}
        check(by.get(("alice", iso(T + 1500))) == 0.35 and by.get(("bob", iso(T + 1500))) == 1.5 and by.get(("alice", iso(T + 1200))) == 0.25,
              "pass 1: sums per owner per window (alice 0.1+0.2+0.05 = 0.35, bob 1.5, alice's 09:55 line 0.25 without the three unusable ones)")
        check(all(r["blueprint"] == "_gateway" and r["source"] == "gateway" and r["metric"] == "llm_cost_usd" and r["unit"] == "USD" for r in parsed),
              "pass 1: source gateway, blueprint _gateway, metric llm_cost_usd, unit USD")
        check(all(r["windowStart"] != "" and r["windowEnd"] > r["windowStart"] for r in parsed)
              and all(int(r["windowStart"][14:16]) % 5 == 0 and r["windowStart"].endswith(":00Z") for r in parsed),
              "pass 1: windows are 5-minute UTC boundaries")
        check(all(not l.get("unparsed") and {"time", "level", "msg"} <= set(l) for l in logs) and not err.strip(),
              f"pass 1: every stdout line is a JSON log line with time, level, msg; stderr empty ({err.strip()[:100]!r})")
        un = [l for l in logs if l.get("msg") == "unattributable"]
        check(len(un) == 1 and un[0].get("window_start") == iso(T + 1500) and un[0].get("lines") == 3 and un[0].get("cost_usd") == 1.4
              and un[0].get("level") == "warn", f"pass 1: the 3 owner-less lines of 10:00 (two with no owner, one JWT call on krateo-gateway) are counted and logged as unattributable ({un})")
        bad = [l for l in logs if l.get("msg") == "unusable cost"]
        check(len(bad) == 1 and bad[0].get("window_start") == iso(T + 1200) and bad[0].get("lines") == 3,
              f"pass 1: the 3 unusable costs of 09:55 are counted and logged ({bad})")
        zero = [l for l in logs if l.get("msg") == "unpriced"]
        check(len(zero) == 1 and zero[0].get("window_start") == iso(T + 1200) and zero[0].get("lines") == 6 and zero[0].get("level") == "warn"
              and zero[0].get("reason") == "cost_usd 0 means the model was not priced"
              and zero[0].get("cost_status_unpriced") == 2 and zero[0].get("cost_status_missing") == 1,
              f"pass 1: the 3 token-bearing 0-or-absent-cost lines of 09:55 and the 3 krateo-gateway lines with cost_status unpriced (2, one of them with a cost) or missing (1) are warned as unpriced with the status counts, not as unusable, and not in a record; the 2 refusals (0, no tokens) are not warned ({zero})")
        dups = [l for l in logs if l.get("msg") == "duplicate lines"]
        check(len(dups) == 1 and dups[0].get("window_start") == iso(T + 300) and dups[0].get("lines") == 1 and dups[0].get("level") == "warn"
              and dups[0].get("reason") == "same TraceId and SpanId",
              f"pass 1: the one repeated (TraceId, SpanId) of 09:40 is posted once and logged as 1 duplicate line; the id-less pair and the SpanId-less pair both count (dave 0.48) ({dups})")
        done = [l for l in logs if l.get("msg") == "posted"]
        # Expected counts, derived from the fixture lines in the 6 windows 09:35-10:05 (30 lines in range; the 2 of
        # 10:05, the older ones, another service and the empty-cost rows are not in the view or the range):
        #   records 9: bob 09:35, dave 09:40, o"wner 09:50, alice 09:55, then 10:00: acme-user/acme, alice, bob, multi-user/tenant-a, multi-user/tenant-b.
        #   unattributable 3: the 10:00 lines with an empty or missing owner and a usable cost (0.7, 0.3) and the krateo-gateway JWT call (0.4).
        #   unpriced 6 (09:55): alice cost "0" + tokens_in 12; owner-less cost "0.0" + gen_ai.usage.input_tokens 5;
        #                       alice with no cost + tokens_in 7; and three krateo-gateway lines with tokens and cost_status
        #                       missing, unpriced, unpriced (the last with a cost of 0.3: the status wins).
        #   not_model_call 2 (09:55): alice cost "0" with no tokens; alice cost "0" with tokens_in "0" (not > 0).
        #   unusable 3 (09:55): "abc", "-1", "nan".
        #   duplicates 1 (09:40): the second line of the pair with TraceId t1 and SpanId s1; the two id-less 0.01 lines
        #                         and the two lines with TraceId t2 and no SpanId are not merged.
        check(len(done) == 1 and done[0].get("unpriced_lines") == 6 and done[0].get("not_model_call_lines") == 2 and done[0].get("unusable_cost_lines") == 3 and done[0].get("duplicate_lines") == 1 and done[0].get("lines") == 30 and done[0].get("records") == 9 and done[0].get("unattributable_lines") == 3 and done[0].get("http_status") == 202,
              f"pass 1: 'posted' says 9 records, 3 unattributable lines, 6 unpriced, 202 ({done})")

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
        # As showback >= 0.4.0 validates (a non-empty blueprint and org), with the chart's defaults: accepted.
        set_scenario(validate=True)
        rc, logs, err = run_writer()
        check(rc == 0 and [r["status"] for r in requests_seen()] == [202], "with the chart's defaults the fake's validation accepts the batch")
        # An empty blueprint is refused by showback; the chart's schema never lets the job send one.
        set_scenario(validate=True)
        rc, logs, err = run_writer(REC_BLUEPRINT="")
        rq = requests_seen()
        check(rc == 3 and [r["status"] for r in rq] == [400], "an empty blueprint is a 400, not retried, exit 3 (the schema refuses it before it can be sent)")
        # The ledger: a window sent again REPLACES its record (the id includes the source), and a late line corrects it.
        def ledger():
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/ledger", timeout=5).read())
        before = ledger()
        check(len(before) == 10 and len({(r["windowStart"], r["tenant"], r.get("resourceId", "")) for r in before.values()}) == 10,
              f"the ledger holds one record per (owner, instance, window) over all passes so far, none twice ({len(before)})")
        check(ch(port, "INSERT INTO default.otel_logs (Timestamp, ServiceName, ScopeName, SeverityText, Body, LogAttributes, TraceId, SpanId) FORMAT JSONEachRow\n"
                 + json.dumps(line(W("10:03", 30), "alice", "1.0")))[0], "[ch] (setup) a late line for alice in 10:00")
        set_scenario(validate=True)
        rc, logs, err = run_writer()
        after = ledger()
        mine = {i: r for i, r in after.items() if r["tenant"] == "alice" and r["windowStart"] == iso(T + 1500)}
        two = {i: r for i, r in after.items() if r["tenant"] == "multi-user" and r["windowStart"] == iso(T + 1500)}
        check(len(two) == 2 and {r.get("resourceId") for r in two.values()} == {"tenant-a", "tenant-b"},
              "the ledger keeps one owner's two instances as two records (the id includes resourceId); re-sent over several passes they were replaced, not added")
        check(rc == 0 and len(after) == len(before) and len(mine) == 1 and next(iter(mine.values()))["quantity"] == 1.35,
              f"a late line corrects its window: same ids, alice 10:00 is now 1.35, nothing added ({len(before)} -> {len(after)})")
        # The id includes the source: the same window under another source is a different record, not a replacement.
        other = {**next(iter(mine.values())), "source": "other"}
        req = urllib.request.Request(f"http://127.0.0.1:{fake_port}/v1/usage", data=json.dumps([other]).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + (tok / "token").read_text().strip(), "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5)
        check(len(ledger()) == len(after) + 1, "the same window under another source is its own record (the id includes the source)")

        # ------------------------------------------------------------ 4. observed totals and heartbeats --
        # The chart rendered with observed.enabled: its script, its env. The late line of section 3 is in (alice 10:00 = 1.35).
        set_token("tok-400")
        check(obs_env.get("NS_SELECTOR") == "krateo.io/tenant=true" and obs_env.get("TENANT_LABEL") == "krateo.io/tenant-user"
              and "NS_SELECTOR" not in base_env and "TENANT_LABEL" not in base_env,
              "[obs] the observed render passes NS_SELECTOR and TENANT_LABEL from values; the default render passes neither")
        NAMESPACES = [
            {"name": "ns-alice", "labels": {"krateo.io/tenant": "true", "krateo.io/tenant-user": "alice"}},
            {"name": "ns-bob", "labels": {"krateo.io/tenant": "true", "krateo.io/tenant-user": "bob"}},
            {"name": "ns-idle", "labels": {"krateo.io/tenant": "true", "krateo.io/tenant-user": "idle-corp"}},
            {"name": "ns-nouser", "labels": {"krateo.io/tenant": "true"}},
            {"name": "ns-notenant", "labels": {"krateo.io/tenant-user": "ghost"}},
        ]
        HB_TENANTS = ["_unknown", "alice", "bob", "idle-corp"]

        def obs_run(now=NOW, **env):
            return run_writer(now, _script=obs_script, _base=obs_env, **{"KUBE_API": f"https://{FAKE_ALIAS}:8443", **env})

        def paths(reqs):
            return [(r["method"], r["path"].split("?")[0]) for r in reqs]

        def hbs(reqs):
            return [json.loads(r["body"]) for r in reqs if r["path"] == "/v1/heartbeat"]

        def observed_ledger():
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/observed", timeout=5).read())

        def heartbeat_ledger():
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/heartbeats", timeout=5).read())

        def orow(tenant, ws, metric, qty, unit=None):
            return {"feed": "llm", "tenant": tenant, "metric": metric, "window_start": iso(ws), "window_end": iso(ws + 300),
                    "quantity": qty, "unit": unit or ("USD" if metric == "llm_cost_usd" else "request")}
        cost, unpr = "llm_cost_usd", "llm_unpriced_requests"
        EXPECT_OBS = [orow("bob", T, cost, 2), orow("dave", T + 300, cost, 0.48), orow('o"wner é', T + 900, cost, 0.5),
                      orow("alice", T + 1200, cost, 0.25),
                      orow("_unknown", T + 1200, unpr, 1), orow("acme-user", T + 1200, unpr, 3), orow("alice", T + 1200, unpr, 2),
                      orow("_unknown", T + 1500, cost, 1.4), orow("acme-user", T + 1500, cost, 0.002), orow("alice", T + 1500, cost, 1.35),
                      orow("bob", T + 1500, cost, 1.5), orow("multi-user", T + 1500, cost, 0.75)]
        key = lambda r: (r["window_start"], r["tenant"], r["metric"])  # noqa: E731
        END = (NOW // 300) * 300

        # The off render does not touch the observed feed or the Kubernetes API, even with the fake serving both.
        set_scenario(namespaces=NAMESPACES)
        rc, logs_off, err = run_writer()
        off_reqs = requests_seen()
        check(rc == 0 and paths(off_reqs) == [("POST", "/v1/usage")],
              f"[obs] observed off: exactly one request, POST /v1/usage, no namespace list, no observed, no heartbeat ({paths(off_reqs)})")
        usage_off = off_reqs[0]["body"] if off_reqs else None

        set_scenario(namespaces=NAMESPACES)
        rc, logs, err = obs_run()
        reqs = requests_seen()
        check(rc == 0 and paths(reqs) == [("POST", "/v1/usage"), ("POST", "/v1/observed"), ("GET", "/api/v1/namespaces")]
              + [("POST", "/v1/heartbeat")] * 4,
              f"[obs] pass: /v1/usage, then /v1/observed, then the namespace list, then 4 heartbeats, in that order, exit 0 ({paths(reqs)}, exit {rc})")
        check(reqs and reqs[0]["body"] == usage_off, "[obs] the /v1/usage body is byte-for-byte the one observed-off sends")
        ob = json.loads(reqs[1]["body"]) if len(reqs) > 1 else {}
        rows = ob.get("rows", [])
        check(list(ob) == ["rows"] and sorted(rows, key=key) == sorted(EXPECT_OBS, key=key),
              "[obs] observed rows: llm_cost_usd per (owner, window) over attributed AND owner-less lines (owner '' = _unknown 1.4 in 10:00), "
              "llm_unpriced_requests per (owner, window) where there are any, nothing for windows or owners without data")
        if sorted(rows, key=key) != sorted(EXPECT_OBS, key=key):
            got, want = {json.dumps(r, sort_keys=True) for r in rows}, {json.dumps(r, sort_keys=True) for r in EXPECT_OBS}
            print(f"     extra: {sorted(got - want)}\n     missing: {sorted(want - got)}")
        check(all(list(r) == ["feed", "tenant", "metric", "window_start", "window_end", "quantity", "unit"] for r in rows)
              and reqs[1]["body"].startswith('{"rows":[{"feed":"llm","tenant":"'),
              "[obs] every row has exactly feed, tenant, metric, window_start, window_end, quantity, unit, in that order")
        check(next((r["quantity"] for r in rows if r["tenant"] == "dave"), None) == 0.48,
              "[obs] the same TraceId+SpanId dedupe as the records: dave's duplicated call counts once (0.48, not 0.88)")
        check(not any(r["tenant"] in ("mallory", "evil") for r in rows) and not any(r["metric"] == cost and r["tenant"] == "acme-user" and r["window_start"] == iso(T + 1200) for r in rows),
              "[obs] the forged stdout-style rows and the unpriced lines are in no cost row")
        check(reqs[1]["authorization"] == "Bearer tok-400" and reqs[1]["content_type"] == "application/json",
              "[obs] /v1/observed carries the showback token")
        ns_req = reqs[2] if len(reqs) > 2 else {}
        check(ns_req.get("authorization") == "Bearer test-token" and ns_req.get("path", "").endswith("labelSelector=krateo.io%2Ftenant%3Dtrue"),
              f"[obs] the namespace list uses the Kubernetes token (not showback's) and the selector from values ({ns_req.get('path')})")
        hb = hbs(reqs)
        check(sorted(h["tenant"] for h in hb) == HB_TENANTS and all(h["status"] == "ok" and "detail" not in h and h["feed"] == "llm" for h in hb),
              f"[obs] one ok heartbeat per tenant: the namespaces' user labels (alice, bob, an idle tenant with no usage), not the one with no user label or no tenant label, and _unknown ({[h['tenant'] for h in hb]})")
        check(all(h["observed_at"] == iso(END) and list(h) == ["feed", "tenant", "observed_at", "status"] for h in hb) and iso(END) == iso(T + 1800),
              f"[obs] observed_at is the end of the newest complete window ({iso(END)}), not the wall clock; exact fields")
        check(all(r["authorization"] == "Bearer tok-400" for r in reqs if r["path"].startswith("/v1/")),
              "[obs] every showback request carries the showback token")
        check(any(l.get("msg") == "observed rows sent" and l.get("rows") == 12 for l in logs)
              and any(l.get("msg") == "heartbeats sent" and l.get("heartbeats") == 4 and l.get("status") == "ok" for l in logs),
              "[obs] structured log lines 'observed rows sent' (12 rows) and 'heartbeats sent' (4, ok)")
        check(all(not l.get("unparsed") and {"time", "level", "msg"} <= set(l) for l in logs) and not err.strip(),
              f"[obs] every stdout line is a JSON log line; stderr empty ({err.strip()[:100]!r})")
        check(all(t not in json.dumps(logs) for t in ("tok-400", "test-token")), "[obs] neither token is in any log line")
        led = observed_ledger()
        check(len(led) == 12, f"[obs] showback holds 12 observed rows after the first pass ({len(led)})")
        rc, logs, err = obs_run()
        reqs2 = requests_seen()
        check(rc == 0 and [r["body"] for r in reqs2 if r["path"] == "/v1/observed"] == [reqs[1]["body"]] * 2,
              "[obs] a second pass re-sends the same rows, same windows and window_end, byte for byte")
        check(len(observed_ledger()) == 12, "[obs] and they replace the rows already held (still 12)")
        hl = heartbeat_ledger()
        check(sorted(h["tenant"] for h in hl) == HB_TENANTS and all(h["observed_at"] == iso(END) for h in hl),
              "[obs] showback keeps the newest heartbeat per tenant")

        # An idle pass: nothing to send to /v1/usage, nothing observed, yet every tenant still reports, ok, at the data time.
        set_scenario(namespaces=NAMESPACES)
        t_idle = ts(2026, 1, 1, 0, 3)
        rc, logs, err = obs_run(t_idle)
        reqs = requests_seen()
        check(rc == 0 and paths(reqs) == [("GET", "/api/v1/namespaces")] + [("POST", "/v1/heartbeat")] * 4
              and sorted(h["tenant"] for h in hbs(reqs)) == HB_TENANTS and all(h["status"] == "ok" and h["observed_at"] == "2026-01-01T00:00:00Z" for h in hbs(reqs)),
              f"[obs] a pass with no data: no usage, no observed rows, 4 ok heartbeats with observed_at = end of the newest window ({paths(reqs)})")
        # A window with only owner-less lines: nothing for /v1/usage, but the totals still go (tenant _unknown).
        set_scenario(namespaces=NAMESPACES)
        rc, logs, err = obs_run(LONELY_NOW)
        reqs = requests_seen()
        lonely = json.loads(reqs[0]["body"]).get("rows") if reqs and reqs[0]["path"] == "/v1/observed" else None
        check(rc == 0 and paths(reqs)[:2] == [("POST", "/v1/observed"), ("GET", "/api/v1/namespaces")] and len(reqs) == 6
              and lonely == [orow("_unknown", LONELY_DAY + 10 * 3600, cost, 1)],
              f"[obs] a window with only owner-less lines: no usage record, one observed row (_unknown, 1.0 USD), then heartbeats ({paths(reqs)[:3]}, {lonely})")

        # ClickHouse unreadable: unreachable heartbeats, no observed rows, nothing on /v1/usage, exit 4.
        set_scenario(namespaces=NAMESPACES)
        rc, logs, err = obs_run(CH_HOST="llm-ch-down")
        reqs = requests_seen()
        hb = hbs(reqs)
        check(rc == 4 and paths(reqs) == [("GET", "/api/v1/namespaces")] + [("POST", "/v1/heartbeat")] * 4
              and sorted(h["tenant"] for h in hb) == HB_TENANTS and all(h["status"] == "unreachable" and h.get("detail") for h in hb)
              and all(h["observed_at"] == iso(END) for h in hb),
              f"[obs] ClickHouse down: exit 4, no usage, no observed rows, an unreachable heartbeat with a detail per tenant ({paths(reqs)}, exit {rc})")
        # The view missing is the same: the reader cannot read it.
        # showback refuses the token on /v1/usage: nothing else is sent, an error line is logged.
        for code in (401, 403):
            set_scenario(namespaces=NAMESPACES, statuses=[code])
            rc, logs, err = obs_run()
            reqs = requests_seen()
            check(rc == 2 and paths(reqs) == [("POST", "/v1/usage")] and any(l.get("level") == "error" and l.get("http_status") == code for l in logs),
                  f"[obs] {code} on /v1/usage: no observed rows, no namespace list, no heartbeat, error logged, exit 2 ({paths(reqs)}, exit {rc})")
        set_scenario(namespaces=NAMESPACES, statuses=[202, 403])
        rc, logs, err = obs_run()
        reqs = requests_seen()
        check(rc == 2 and paths(reqs) == [("POST", "/v1/usage"), ("POST", "/v1/observed")] and any(l.get("level") == "error" and l.get("http_status") == 403 for l in logs),
              f"[obs] 403 on /v1/observed: no heartbeat is sent, error logged, exit 2 ({paths(reqs)}, exit {rc})")
        set_scenario(namespaces=NAMESPACES, statuses=[202, 202, 401])
        rc, logs, err = obs_run()
        reqs = requests_seen()
        check(rc == 2 and len(hbs(reqs)) == 1 and any("no more heartbeats" in l.get("msg", "") for l in logs),
              f"[obs] 401 on the first heartbeat: the rest are not sent (1 heartbeat attempted, exit {rc})")
        # A partial pass is never ok.
        set_scenario(namespaces=NAMESPACES, statuses=[202, 503, 503])
        rc, logs, err = obs_run(RETRY_ATTEMPTS="2")
        reqs = requests_seen()
        hb = hbs(reqs)
        check(rc == 1 and [r["path"] for r in reqs if r["path"].startswith("/v1/")].count("/v1/observed") == 2
              and sorted(h["tenant"] for h in hb) == HB_TENANTS and all(h["status"] == "unreachable" and "POST /v1/observed failed after retries (http 503)" in h.get("detail", "") for h in hb),
              f"[obs] /v1/observed failing (503, 503): retried, then unreachable heartbeats whose detail names POST /v1/observed, never ok, never an invented status, exit 1 (exit {rc})")
        set_scenario(namespaces=NAMESPACES, statuses=[503, 503])
        rc, logs, err = obs_run(RETRY_ATTEMPTS="2")
        reqs = requests_seen()
        hb = hbs(reqs)
        check(rc == 1 and any(r["path"] == "/v1/observed" and r["status"] == 202 for r in reqs)
              and sorted(h["tenant"] for h in hb) == HB_TENANTS and all(h["status"] == "unreachable" and "POST /v1/usage failed after retries (http 503)" in h.get("detail", "") for h in hb),
              f"[obs] /v1/usage failing (503, 503) while /v1/observed answers: unreachable heartbeats naming POST /v1/usage, exit 1 (exit {rc})")
        # A namespace list that fails: only _unknown reports, with a warning.
        set_scenario(namespaces=NAMESPACES, namespaces_status=500)
        rc, logs, err = obs_run()
        reqs = requests_seen()
        check(rc == 0 and [h["tenant"] for h in hbs(reqs)] == ["_unknown"] and any(l.get("level") == "warn" and "namespace list failed" in l.get("msg", "") for l in logs),
              f"[obs] the namespace list fails (500): a warning, and only the _unknown heartbeat (exit {rc})")
        # Positive control for TLS: the right CA is what every pass above used (https://...:8443, certificate from the test CA).
        # Negative control: the same server name with a certificate from ANOTHER CA is refused. The pass still posts /v1/usage and
        # /v1/observed first, warns, reports only _unknown, and neither token appears in anything it printed.
        set_scenario(namespaces=NAMESPACES)
        rc, logs, err = obs_run(KUBE_API=f"https://{FAKE_ALIAS}:8444")
        reqs = requests_seen()
        warn = [l for l in logs if l.get("level") == "warn" and "namespace list failed" in l.get("msg", "")]
        print(f"     negative control, log line: {json.dumps(warn[0]) if warn else None}")
        check(rc == 0 and paths(reqs) == [("POST", "/v1/usage"), ("POST", "/v1/observed"), ("POST", "/v1/heartbeat")]
              and [h["tenant"] for h in hbs(reqs)] == ["_unknown"] and hbs(reqs)[0]["status"] == "ok" and len(warn) == 1
              and not any(r["method"] == "GET" for r in reqs),
              f"[obs] a server certificate from another CA is refused: no namespace request reaches the server, a warning, only the _unknown heartbeat, and /v1/usage and /v1/observed were posted first ({paths(reqs)}, exit {rc})")
        check(all(t not in json.dumps(logs) + err for t in ("test-token", "tok-400")) and "SSL" in json.dumps(warn) + json.dumps(logs),
              "[obs] the refused-certificate pass prints neither token anywhere (logs and stderr), and says why (an SSL error name)")
        # The same, with the CA file missing: also a refusal, never an unverified request.
        set_scenario(namespaces=NAMESPACES)
        rc, logs, err = obs_run(KUBE_CA_FILE="/nonexistent/ca.crt")
        reqs = requests_seen()
        check(rc == 0 and not any(r["method"] == "GET" for r in reqs) and [h["tenant"] for h in hbs(reqs)] == ["_unknown"],
              "[obs] a CA file that does not exist: the list is not read (no unverified fallback), only _unknown is reported")
        # Another selector and label from values reach the script.
        set_scenario(namespaces=[{"name": "n1", "labels": {"team": "x", "owner.id": "acme"}}, {"name": "n2", "labels": {"team": "y", "owner.id": "other"}}])
        rc, logs, err = obs_run(NS_SELECTOR="team=x", TENANT_LABEL="owner.id")
        reqs = requests_seen()
        check(rc == 0 and sorted(h["tenant"] for h in hbs(reqs)) == ["_unknown", "acme"] and next(r for r in reqs if r["method"] == "GET")["path"].endswith("labelSelector=team%3Dx"),
              "[obs] tenants.namespaceSelector and tenants.userLabel (here team=x, owner.id) decide the tenant list")

        # ------------------------------------------------------------------ 5. costSources and interval sources --
        # 5a. The same rows, the same /v1/usage bytes: costSources unset (derived from gateway.serviceNames x the two scopes) and
        # costSources set to the equivalent explicit pairs (here in reverse order: an OR has no order). usage_off is the unset render's body.
        values = yaml.safe_load((ROOT / WRITER / "values.yaml").read_text())
        PAIRS = [{"serviceName": s, "scopeName": sc} for s in values["gateway"]["serviceNames"] for sc in ("request", "agentgateway.access")]

        def render_sources(sources, *extra):
            docs = helm(WRITER, "--set", "enabled=true", "--set-json", "costSources=" + json.dumps(sources), *extra)
            c = next(d for d in docs if d["kind"] == "ConfigMap")
            p = next(d for d in docs if d["kind"] == "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            envd = lambda x: {e["name"]: e["value"] for e in x["env"] if "value" in e}  # noqa: E731
            return c["data"], envd(p["initContainers"][0]), envd(p["containers"][0])

        def stage(name, text):
            f = cfg / name
            f.write_text(text)
            os.chmod(f, 0o755)
            return f

        same_order = render_sources(PAIRS)
        check(same_order[1]["COST_WHERE"] == ddl_env["COST_WHERE"] and same_order[1]["COST_INTERVAL_COND"] == ddl_env["COST_INTERVAL_COND"] == "0",
              "[src] costSources unset derives exactly the pairs of gateway.serviceNames x (request, agentgateway.access): the same COST_WHERE as the explicit list")
        eq_data, eq_ddl_env, eq_base = render_sources(list(reversed(PAIRS)))
        eq_ddl, eq_run = stage("ddl-eq.sh", eq_data["ddl.sh"]), stage("run-eq.sh", eq_data["run.sh"])
        rc, logs, err = run_ddl(eq_ddl_env, eq_ddl)
        check(rc == 0 and [l.get("msg") for l in logs] == ["view ready"], f"[src] INIT with explicit costSources replaces the view, exit 0 ({rc}, {[l.get('error') for l in logs]})")
        set_token("tok-500")
        set_scenario()
        rc, logs, err = run_writer(_script=eq_run, _base=eq_base)
        eq_reqs = requests_seen()
        check(rc == 0 and len(eq_reqs) == 1 and usage_off is not None and eq_reqs[0]["body"] == usage_off,
              f"[src] costSources unset vs the equivalent explicit pairs: byte-identical /v1/usage bodies over the same rows ({len(usage_off or '')} bytes, exit {rc})")
        check(usage_off is not None and '"class"' not in usage_off and "llm_live_session_seconds" not in usage_off,
              "[src] with no interval source no record carries a class and none is a live-seconds record")
        ok, out = ch(port, "SELECT count(), countIf(kind = 'request'), countIf(interval_seconds != '' OR final != '' OR session_id != '') FROM llm_usage.gateway_cost",
                     "llm_usage_writer", pws["llm_usage_writer"])
        check(ok and out.split("\t")[1:] == [out.split("\t")[0], "0"],
              f"[src] with no interval source every view row is kind request and the interval columns are empty ({out})")
        # An absent field in the old render of the same rows: the old record shape is exactly section 2's (asserted there), now unchanged.

        # 5b. An interval source next to the request sources.
        iv_sources = list(PAIRS) + [{"serviceName": RELAY, "scopeName": RELAY_SCOPE, "kind": "interval"}]
        iv_data, iv_ddl_env, iv_base = render_sources(iv_sources)
        ivo_data, _, ivo_base = render_sources(iv_sources, "--set", "observed.enabled=true")
        iv_ddl, iv_run, ivo_run = stage("ddl-iv.sh", iv_data["ddl.sh"]), stage("run-iv.sh", iv_data["run.sh"]), stage("run-ivo.sh", ivo_data["run.sh"])
        check(iv_ddl_env["COST_INTERVAL_COND"] == f"(ServiceName = '{RELAY}' AND ScopeName = '{RELAY_SCOPE}')" and "'live' AS class" in iv_data["run.sh"]
              and "'live' AS class" not in same_order[0]["run.sh"],
              "[iv] the interval source renders its own condition; the live-seconds query exists only in a render that has an interval source")
        payload = "\n".join(json.dumps(r) for r in IV_ROWS)
        check(ch(port, "INSERT INTO default.otel_logs (Timestamp, ServiceName, ScopeName, SeverityText, Body, LogAttributes, TraceId, SpanId) FORMAT JSONEachRow\n"
                 + payload)[0], f"[iv] (setup) {len(IV_ROWS)} rows inserted: 2 sessions with duplicates, an owner-less record, an unlisted scope, 2 request lines")
        rc, logs, err = run_ddl(iv_ddl_env, iv_ddl)
        check(rc == 0 and [l.get("msg") for l in logs] == ["view ready"], f"[iv] INIT with an interval source, exit 0 ({rc}, {[l.get('error') for l in logs]})")
        ok, out = ch(port, f"SELECT count(), countIf(cost_usd = ''), countIf(final = 'true'), uniqExact(session_id), sum(toFloat64(interval_seconds)) FROM llm_usage.gateway_cost "
                           f"WHERE kind = 'interval' AND TimestampTime >= toDateTime({IT})", "llm_usage_writer", pws["llm_usage_writer"])
        check(ok and out.split("\t")[:4] == ["14", "7", "5", "4"] and float(out.split("\t")[4]) == 720.0,
              f"[iv] the view admits the interval rows with no cost and no tokens (14 rows incl. 4 duplicates: 4 sessions, 7 with no cost, 5 final, 720 s) and exposes interval_seconds, final, session_id, seq ({out})")

        def live(owner, ws, qty, res):
            r = rec(owner, ws, qty, res=res)
            r["metric"], r["unit"], r["class"] = "llm_live_session_seconds", "s", "live"
            return r
        EXPECT_IV = [rec("iv-alice", IT + 1200, 0.023, res="inst1"), rec("iv-alice", IT + 1500, 0.1195, res="inst1"),
                     live("iv-alice", IT + 1200, 120, "inst1"), live("iv-bob", IT + 1200, 120, "inst3"),
                     live("iv-alice", IT + 1500, 90, "inst1"), live("iv-bob", IT + 1500, 45, "inst3"), live("iv-carol", IT + 1500, 120, "inst4")]
        set_token("tok-501")
        set_scenario()
        rc, logs, err = run_writer(IV_NOW, _script=iv_run, _base=iv_base)
        reqs = requests_seen()
        iv_body = reqs[0]["body"] if reqs else ""
        check(rc == 0 and len(reqs) == 1 and iv_body == body(EXPECT_IV),
              f"[iv] one batch: the priced intervals sum into llm_cost_usd with the request line (0.023 in 09:55; 0.013+0.0065+0.1 = 0.1195 in 10:00), "
              f"the duplicates count once, the unpriced session posts no cost, and llm_live_session_seconds is 120 s and 90 s (alice) and 120 s and 45 s (bob) per window (exit {rc})")
        if iv_body != body(EXPECT_IV):
            print(f"     got:  {iv_body}\n     want: {body(EXPECT_IV)}")
        sent = json.loads(iv_body) if iv_body else []
        check(sorted(r["metric"] for r in sent if "class" in r) == ["llm_live_session_seconds"] * 5 and all(r.get("class") == "live" for r in sent if r["metric"] != "llm_cost_usd")
              and not any("class" in r for r in sent if r["metric"] == "llm_cost_usd") and all(r["source"] == "gateway" for r in sent),
              "[iv] class live is on the five live-seconds records only; every record has the writer's source")
        check(not any(r["tenant"] in ("", "x") for r in sent), "[iv] the owner-less interval record is posted in no record")
        check(any(l.get("msg") == "posted" and l.get("records") == 7 for l in logs), "[iv] the pass logs 'posted' with 7 records")
        led = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{fake_port}/ledger", timeout=5).read())
        check(sum(1 for r in led.values() if r.get("class") == "live") == 5, "[iv] showback's ledger keeps the five live records apart from the cost records (5 with class live)")
        rc, logs, err = run_writer(IV_NOW, _script=iv_run, _base=iv_base)
        check(rc == 0 and requests_seen()[-1]["body"] == iv_body, "[iv] a second pass re-sends the same bytes")
        # 5c. observed.enabled: the usage body is the same bytes, the cost sum has the priced intervals, an unpriced session counts once.
        set_scenario(namespaces=[])
        rc, logs, err = run_writer(IV_NOW, _script=ivo_run, _base=ivo_base, KUBE_API=f"https://{FAKE_ALIAS}:8443")
        reqs = requests_seen()
        rows = json.loads(reqs[1]["body"]).get("rows", []) if len(reqs) > 1 and reqs[1]["path"] == "/v1/observed" else []
        want = [orow("iv-alice", IT + 1200, cost, 0.023), orow("iv-alice", IT + 1500, cost, 0.1195), orow("_unknown", IT + 1500, cost, 0.003),
                orow("iv-bob", IT + 1200, unpr, 1), orow("iv-bob", IT + 1500, unpr, 1), orow("iv-carol", IT + 1500, unpr, 1)]
        check(rc == 0 and reqs and reqs[0]["body"] == iv_body and sorted(rows, key=key) == sorted(want, key=key),
              "[iv] observed: same /v1/usage bytes; llm_cost_usd holds the priced intervals (alice 0.023 and 0.1195, the owner-less 0.003 as _unknown); "
              "llm_unpriced_requests counts an unpriced SESSION once, on its first record (seq 0) in that record's window: bob 1 in 09:55 (duplicate seq 0 once), bob 1 in 10:00 "
              "(the unpriced request line, unchanged), carol 1 in 10:00 although her session never got a final record")
        if sorted(rows, key=key) != sorted(want, key=key):
            print(f"     got:  {sorted(rows, key=key)}\n     want: {sorted(want, key=key)}")
        check(not any(r["metric"] == "llm_live_session_seconds" for r in rows), "[iv] llm_live_session_seconds is a usage record only, not an observed row")

        # ------------------------------------------------------------ 6. catch-up and the ledger check --
        # Its own day (three days ago, inside the store's 7-day TTL): one owner, one line of 0.1 USD in each 5-minute window from 08:00 to
        # 11:00 (the window that starts at 11:00 is the newest complete one), so the store holds 37 windows and 3.7 USD. The checkpoint is scripted (feeds_last_observed), the way showback would answer.
        CU_DAY = BASE_DAY - 3 * 86400
        CUD = time.strftime("%Y-%m-%d ", time.gmtime(CU_DAY))
        CU_NOW = CU_DAY + 11 * 3600 + 7 * 60 + 30   # END is 11:05
        cu_rows = [line(f"{CUD}{8 + (5 * k) // 60:02d}:{(5 * k) % 60 + 1:02d}:10.000000000", "cu-alice", "0.1") for k in range(37)]
        check(ch(port, "INSERT INTO default.otel_logs (Timestamp, ServiceName, ScopeName, SeverityText, Body, LogAttributes, TraceId, SpanId) FORMAT JSONEachRow\n"
                 + "\n".join(json.dumps(r) for r in cu_rows))[0], "[cu] (setup) 37 windows of one owner, 0.1 USD each")
        cu_iso = lambda hm: f"{CUD.strip()}T{hm}:00Z"  # noqa: E731
        cu_ts = lambda hm: CU_DAY + int(hm[:2]) * 3600 + int(hm[3:]) * 60  # noqa: E731

        def cu_run(env, last=None, now=CU_NOW, script=None, base=None, **sc):
            set_scenario(namespaces=[], **({"feeds_last_observed": cu_iso(last)} if last else {}), **sc)
            return run_writer(now, _script=script or obs_script, _base=base or obs_env, **{"KUBE_API": f"https://{FAKE_ALIAS}:8443", **env})

        def start_line(logs):
            return next((l for l in logs if l.get("msg") == "pass start"), {})

        def usage_windows(reqs):
            body_ = next((json.loads(r["body"]) for r in reqs if r["path"] == "/v1/usage"), [])
            return sorted(r["windowStart"] for r in body_ if r["tenant"] == "cu-alice")

        # a. 25 windows behind: one pass sends all of them, from the checkpoint to the end of the newest complete window.
        rc, logs, err = cu_run({}, last="09:00")
        reqs = requests_seen()
        got = usage_windows(reqs)
        check(rc == 0 and got == [cu_iso(f"{9 + (5 * k) // 60:02d}:{(5 * k) % 60:02d}") for k in range(25)],
              f"[cu] checkpoint 09:00, now 11:07: the pass sends the 25 windows 09:00..11:00, not the last 6 ({len(got)} windows, exit {rc})")
        st = start_line(logs)
        check(st.get("window_start") == cu_iso("09:00") and st.get("window_end") == cu_iso("11:05") and st.get("windows") == 25
              and st.get("catch_up") == "catching up from the last complete window",
              f"[cu] the pass-start line says where it started and that it is catching up ({st})")
        check(all(h["observed_at"] == cu_iso("11:05") and h["status"] == "ok" for h in hbs(reqs)) and hbs(reqs),
              "[cu] the heartbeats carry the end of the newest window sent (11:05)")
        # b. the checkpoint is newer than the look-back: nothing changes.
        rc, logs, err = cu_run({}, last="11:00")
        got = usage_windows(requests_seen())
        check(rc == 0 and len(got) == 6 and start_line(logs).get("window_start") == cu_iso("10:35") and start_line(logs).get("catch_up") == "not needed",
              f"[cu] checkpoint 11:00 (inside the look-back): the usual 6 windows from 10:35, catch_up 'not needed' ({len(got)}, {start_line(logs)})")
        lc_run = lambda last, env=None, **sc: cu_run({"LEDGER_EVERY_MINUTES": "5", **(env or {})}, last=last, script=lc_script, base=lc_env, **sc)  # noqa: E731
        # The ledger check, while the ledger still lacks 08:00..09:00 (only passes a and b have run): a mismatch.
        rc, logs, err = lc_run("11:00")
        chk = [l for l in logs if l.get("msg") == "ledger check"]
        check(rc == 0 and len(chk) == 1, f"[lc] the pass with the ledger check logs one 'ledger check' line, exit 0 ({[l.get('msg') for l in logs]})")
        c = chk[0] if chk else {}
        ledger_cu = sum(r["quantity"] for r in ledger().values() if r.get("tenant") == "cu-alice")
        if c.get("status") == "mismatch":
            check(c.get("owners_checked") == 1 and c.get("owners_differing") == 1 and abs(c.get("store_usd", 0) - 3.7) < 1e-9
                  and abs(c.get("ledger_usd", 0) - ledger_cu) < 1e-9 and abs(c.get("largest_difference_usd", 0) - (3.7 - ledger_cu)) < 1e-9 and c.get("level") == "warn",
                  f"[lc] the ledger lacks windows the store has: status mismatch, 1 owner, store 3.7, ledger {ledger_cu} ({c})")
        else:
            check(False, f"[lc] expected a mismatch with the windows before 09:00 missing from the ledger (ledger holds {ledger_cu}): {c}")
        check("cu-alice" not in json.dumps(logs), "[lc] no log line names the owner")

        def part_windows(r):
            return sorted(x["windowStart"] for x in json.loads(r["body"]) if x["tenant"] == "cu-alice")

        # c. the usual 6 windows are sent FIRST and the gap after them, cut to 10 windows: the heartbeat reports how far the ledger is complete
        # (08:50), not the end of the usual windows that were also sent.
        rc, logs, err = cu_run({"CATCHUP_MAX_WINDOWS": "10"}, last="08:00")
        reqs = requests_seen()
        got = usage_windows(reqs)
        check(rc == 0 and got[:10] == [cu_iso(f"{8 + (5 * k) // 60:02d}:{(5 * k) % 60:02d}") for k in range(10)] and got[10:] == [cu_iso(x) for x in ("10:35", "10:40", "10:45", "10:50", "10:55", "11:00")],
              f"[cu] slices of 10: the usual 6 windows (10:35..11:00) and the gap 08:00..08:45 are sent ({len(got)} windows: {got[:1]}..{got[9:10]} and {got[10:11]}..{got[-1:]})")
        check(hbs(reqs) and all(h["observed_at"] == cu_iso("08:50") and h["status"] == "ok" for h in hbs(reqs)),
              "[cu] the heartbeats report 08:50, how far the ledger is complete, not 11:05 where the usual windows end")
        first = next((r for r in reqs if r["path"] == "/v1/usage"), None)
        check(first and [x["windowStart"] for x in json.loads(first["body"])][:6] == [cu_iso(x) for x in ("10:35", "10:40", "10:45", "10:50", "10:55", "11:00")],
              "[cu] the records of the usual windows are the first ones in the request, the gap's come after")
        check(start_line(logs).get("catch_up", "").endswith("one slice of 10 windows") and start_line(logs).get("gap_windows") == 10, "[cu] the pass-start line says it is one slice")
        rc, logs, err = cu_run({"CATCHUP_MAX_WINDOWS": "10"}, last="08:50")
        reqs = requests_seen()
        check(rc == 0 and all(h["observed_at"] == cu_iso("09:40") for h in hbs(reqs)), "[cu] the next pass continues at 08:50 and reports 09:40")
        # c2. the gap is cut by ROWS too: 3 rows a window, a budget of 12 = 4 windows; and at most 3 records to a request (several requests).
        rc, logs, err = cu_run({"CATCHUP_MAX_ROWS": "12", "MAX_BATCH_ROWS": "3"}, last="09:40")
        reqs = requests_seen()
        usage_reqs = [r for r in reqs if r["path"] == "/v1/usage"]
        obs_reqs = [r for r in reqs if r["path"] == "/v1/observed"]
        check(rc == 0 and start_line(logs).get("gap_windows") == 4 and all(h["observed_at"] == cu_iso("10:00") for h in hbs(reqs)),
              f"[cu] a budget of 12 rows cuts the gap to 4 windows (09:40..09:55) and the heartbeat reports 10:00 ({start_line(logs)})")
        check(len(usage_reqs) == 4 and all(len(json.loads(r["body"])) <= 3 for r in usage_reqs) and len(obs_reqs) == 4
              and all(len(json.loads(r["body"])["rows"]) <= 3 for r in obs_reqs) and min(part_windows(usage_reqs[0])) >= cu_iso("10:35"),
              f"[cu] 10 records in requests of at most 3 ({len(usage_reqs)} to /v1/usage, {len(obs_reqs)} to /v1/observed), the usual windows first")
        # d. the checkpoint is older than the store keeps its rows: one error line, and the gap starts at the oldest window left.
        rc, logs, err = cu_run({"RETENTION_SECONDS": "7200", "RETENTION_MARGIN_SECONDS": "600"}, last="08:00")
        reqs = requests_seen()
        lost = [l for l in logs if str(l.get("msg", "")).startswith("gap beyond the store")]
        check(rc == 0 and len(lost) == 1 and lost[0].get("level") == "error" and lost[0].get("lost_windows") == 16
              and lost[0].get("oldest_window_start") == cu_iso("09:20") and start_line(logs).get("window_start") == cu_iso("09:20"),
              f"[cu] checkpoint 08:00 with a store that keeps 2 h: one error line, 16 windows lost, the gap starts at 09:20 ({[l.get('msg') for l in lost]}, {start_line(logs)})")
        check(hbs(reqs) and all(h["observed_at"] == cu_iso("11:05") and h["status"] == "ok" for h in hbs(reqs)), "[cu] the gap reaches the usual windows, so the heartbeat reports 11:05")
        # e. the checkpoint cannot be read (503, repeated): the usual windows are sent, the pass is NOT reported complete.
        rc, logs, err = cu_run({}, last="08:00", feeds_status=503)
        reqs = requests_seen(True)
        got = usage_windows(reqs)
        check(rc == 0 and len(got) == 6 and sum(1 for r in reqs if r["path"].startswith("/v1/feeds")) == int(obs_env["RETRY_ATTEMPTS"])
              and any(l.get("level") == "error" and "checkpoint unreadable" in l.get("msg", "") and l.get("http_status") == 503 for l in logs),
              f"[cu] the feed read answers 503: read {obs_env['RETRY_ATTEMPTS']} times, the 6 usual windows sent, one error line ({len(got)} windows)")
        check(hbs(reqs) and all(h["status"] == "unreachable" and "could not be read" in h.get("detail", "") for h in hbs(reqs)),
              "[cu] and every heartbeat says unreachable (never ok): the checkpoint does not move")
        # e2. the same for an answer that is not JSON.
        rc, logs, err = cu_run({}, last="08:00", feeds_garbage=True)
        reqs = requests_seen()
        check(rc == 0 and len(usage_windows(reqs)) == 6 and hbs(reqs) and all(h["status"] == "unreachable" for h in hbs(reqs))
              and any(l.get("level") == "error" and "checkpoint unreadable" in l.get("msg", "") for l in logs),
              "[cu] a 200 whose body can not be parsed: the 6 usual windows, unreachable heartbeats, one error line")
        # e3. the newest heartbeat is `unreachable` (e and e2 just sent them) while lastObservedAt is the last good time: the pass must catch up all the same.
        rc, logs, err = cu_run({}, last="08:00")
        reqs = requests_seen()
        got = usage_windows(reqs)
        check(rc == 0 and got[0] == cu_iso("08:00") and len(got) == 37 and hbs(reqs) and all(h["status"] == "ok" and h["observed_at"] == cu_iso("11:05") for h in hbs(reqs)),
              f"[cu] the newest heartbeat is unreachable, the last good time is 08:00: the pass catches up all 37 windows and reports ok ({len(got)} windows, {got[:1]})")
        # f. the observed render off: no feed read at all, whatever the checkpoint is (the render is what it was).
        rc, logs, err = cu_run({}, last="08:00", script=script, base=base_env)
        reqs = requests_seen(True)
        check(rc == 0 and not any(r["path"].startswith("/v1/feeds") for r in reqs) and len(usage_windows(reqs)) == 6,
              "[cu] with observed off the writer reads no feed and sends the 6 windows")
        # f2. a showback with no feed read (404): the old behaviour with a warning, and ok.
        rc, logs, err = cu_run({}, last="08:00", feeds_status=404)
        reqs = requests_seen()
        check(rc == 0 and len(usage_windows(reqs)) == 6 and any(l.get("level") == "warn" and "no feed read" in l.get("msg", "") for l in logs)
              and hbs(reqs) and all(h["status"] == "ok" for h in hbs(reqs)),
              "[cu] showback answers 404 to the feed read: catch-up is off with a warning, the pass reports ok as 0.3.3 did")

        # The ledger check, now that the ledger holds every window: ok. It runs once an hour (the pass whose window is a multiple of it), and only
        # when the pass left the ledger complete.
        rc, logs, err = lc_run("11:00")
        c = next((l for l in logs if l.get("msg") == "ledger check"), {})
        check(rc == 0 and c.get("status") == "ok" and c.get("owners_differing") == 0 and abs(c.get("store_usd", 0) - 3.7) < 1e-9 and abs(c.get("ledger_usd", 0) - 3.7) < 1e-9
              and c.get("level") == "info",
              f"[lc] after the catch-up passes the ledger holds 3.7 like the store: status ok ({c})")
        rc, logs, err = lc_run("11:00", env={"LEDGER_EVERY_MINUTES": "60"})   # 11:05 is not a whole hour
        check(rc == 0 and not any(str(l.get("msg", "")).startswith("ledger check") for l in logs), "[lc] every 60 minutes: a pass at 11:05 does not run the check")
        rc, logs, err = lc_run("11:00", env={"LEDGER_EVERY_MINUTES": "60"}, now=CU_DAY + 12 * 3600 + 120)   # END 12:00
        check(rc == 0 and any(l.get("msg") == "ledger check" for l in logs), "[lc] every 60 minutes: the pass at 12:00 runs it")
        rc, logs, err = lc_run("08:00", env={"CATCHUP_MAX_WINDOWS": "10"})
        check(rc == 0 and not any(str(l.get("msg", "")).startswith("ledger check") for l in logs),
              "[lc] a pass that left a gap open does not compare (the ledger is known to be short): no line")
        # a caller that is not a reader of the metric: 403, the check is not done, the pass still exits 0 and no verdict line is written.
        rc, logs, err = lc_run("11:00", sum_status=403)
        check(rc == 0 and not any(l.get("msg") == "ledger check" for l in logs)
              and any(l.get("msg") == "ledger check not done" and l.get("http_status") == 403 and "auth.readers" in l.get("reason", "") for l in logs),
              "[lc] showback answers 403 to the sum: 'ledger check not done' naming auth.readers, no verdict, exit 0")
        # the default render has no ledger check, whatever the fake would answer.
        rc, logs, err = cu_run({}, last="11:00")
        check(rc == 0 and not any(str(l.get("msg", "")).startswith("ledger check") for l in logs)
              and not any(r["path"].startswith("/v1/usage/sum") for r in requests_seen(True)),
              "[lc] ledgerCheck off (the default): no check, no sum request")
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
