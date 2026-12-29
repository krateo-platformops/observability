#!/usr/bin/env python3
"""sre-gateway-config-rejected and sre-gateway-config-skipped: the rendered Alerts, and their where run in ClickHouse.

The agentgateway controller writes ONE JSON warn line per xDS answer when it leaves part of a configuration out
("ADS: CONFIG WARNING", the policy named in message[].key) and one when a proxy refuses a configuration ("ADS: ACK
ERROR"). The policy keeps its Accepted status, so the line is the only trace of a missing guard.

   The "message" field is either a list of {key, error|warn} or a plain text; both forms must open the alert (the text form cannot name the
   policy, the runbook says what to read instead).
1. Render. Both in the core tier, above 1 over 15m, severity High for the refusal and Medium for the skip, a count of log rows
   on the filelog source behind a look-back gate (the line is written once and HyperDX evaluates an alert once per full
   interval, so a 1d interval was looked at once a day, at midnight UTC): the where is a subquery that counts the exact line of
   the last 86400 seconds, and holds for every row of the window while it is above 0.
2. Run. A throwaway ClickHouse, otel_logs from a production cluster's own DDL, one row per case.
   must count      the controller's line of its own kind
   must NOT count  the other alert's line; the same words as text inside another message (a query echoed into a log);
                   the same line under another telemetry.source; an unrelated warn line of the same component
   The cases run on the gate's INNER predicate (the where the subquery counts). The gate itself: with the line 5 minutes old the
   rendered where counts every row of the window; with the clock moved 23 hours on it still does; moved 2 days on it counts none.

Run: python3 tests/gateway-config-alerts-docker.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import json
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import line_source  # noqa: E402

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
CHART = "charts/krateo-observability"
NS = "krateo-system"
NAMES = {"sre-gateway-config-rejected": ("ADS: ACK ERROR", "High"), "sre-gateway-config-skipped": ("ADS: CONFIG WARNING", "Medium")}
WANT = {"threshold": 1, "thresholdType": "above", "interval": "15m"}
GATE = re.compile(r"^\(SELECT count\(\) FROM otel_logs WHERE (?P<inner>.*) AND Timestamp >= now\(\) - INTERVAL 86400 SECOND\) > 0$")
FAILS = 0
CONN = "agentgateway~10.244.0.9~edge-5d9c7b8f7d-x2k4q.krateo-system~krateo-system"
WARN = {"level": "warn", "msg": "ADS: CONFIG WARNING", "component": "krtxds", "type": "RDS", "connection": CONN,
        "message": [{"key": "policy/backend/krateo-system/jwt-guard:default", "warn": "unsupported claim rule; skipping"}]}
ACK = {"level": "error", "msg": "ADS: ACK ERROR", "component": "krtxds", "type": "RDS", "connection": CONN,
       "message": [{"key": "policy/backend/krateo-system/jwt-guard:default", "error": "invalid configuration"}]}
# the same refusal when the controller gives a plain text instead of a list: the policy cannot be named, the row must still count
ACK_TEXT = {"level": "error", "msg": "ADS: ACK ERROR", "component": "krtxds", "type": "RDS", "connection": CONN, "code": 3,
            "message": "invalid configuration: route has no backend"}
ACK_CODE = {**ACK, "code": 3}
# (case id, ServiceName, Body, telemetry.source, alert that must count it or None)
CASES = [
    ("warn-line", "agentgateway", json.dumps(WARN), "", "sre-gateway-config-skipped"),
    ("ack-line", "agentgateway", json.dumps(ACK), "", "sre-gateway-config-rejected"),
    ("ack-line-with-code", "agentgateway", json.dumps(ACK_CODE), "", "sre-gateway-config-rejected"),
    ("ack-line-text-message", "agentgateway", json.dumps(ACK_TEXT), "", "sre-gateway-config-rejected"),
    # A warning is only ever a structured list at v1.8.1 (controller/pkg/syncer/krtxds/xds.go:570-577): a plain text is not one.
    ("warn-line-text-message", "agentgateway", json.dumps({**WARN, "message": "route skipped; skipping"}), "", None),
    # 0.1.117: only a warning on an object that can carry a protection counts (the key of the xDS resource, ir.go GetAgwResourceName)
    ("warn-listener-certificate", "agentgateway", json.dumps({**WARN, "message": [{"key": "listener/krateo-system/edge/https-made-up:default",
        "warn": "TLS certificate is invalid: no certificate or key found"}]}), "", None),
    ("warn-listener-ciphers", "agentgateway", json.dumps({**WARN, "message": [{"key": "listener/krateo-system/edge/https:default",
        "warn": "unknown/unsupported TLS cipher suite X; skipping"}]}), "", None),
    ("warn-bind", "agentgateway", json.dumps({**WARN, "message": [{"key": "bind/8443", "warn": "x; ignoring"}]}), "", None),
    ("warn-policy-error-only", "agentgateway", json.dumps({**WARN, "message": [{"key": "policy/backend/krateo-system/jwt-guard:default", "error": "x"}]}), "", None),
    ("warn-backend", "agentgateway", json.dumps({**WARN, "message": [{"key": "backend/krateo-system/llm:default", "warn": "failed to parse JWKS for x; skipping"}]}), "", "sre-gateway-config-skipped"),
    ("warn-route", "agentgateway", json.dumps({**WARN, "message": [{"key": "route/krateo-system/portal:default", "warn": "invalid regex pattern; skipping"}]}), "", "sre-gateway-config-skipped"),
    ("warn-route-group", "agentgateway", json.dumps({**WARN, "message": [{"key": "route_group/krateo-system/g:default", "warn": "invalid header name; ignoring"}]}), "", "sre-gateway-config-skipped"),
    ("warn-tcp-route", "agentgateway", json.dumps({**WARN, "message": [{"key": "tcp_route/krateo-system/t:default", "warn": "x; ignoring"}]}), "", "sre-gateway-config-skipped"),
    ("warn-udp-route", "agentgateway", json.dumps({**WARN, "message": [{"key": "udp_route/krateo-system/u:default", "warn": "x; ignoring"}]}), "", "sre-gateway-config-skipped"),
    ("warn-model-route", "agentgateway", json.dumps({**WARN, "message": [{"key": "model_route/krateo-system/m:default", "warn": "x; ignoring"}]}), "", "sre-gateway-config-skipped"),
    ("warn-listener-and-policy", "agentgateway", json.dumps({**WARN, "message": [
        {"key": "listener/krateo-system/edge/https-made-up:default", "warn": "TLS certificate is invalid: no certificate or key found"},
        {"key": "policy/backend/krateo-system/jwt-guard:default", "warn": "unsupported claim rule; skipping"}]}), "", "sre-gateway-config-skipped"),
    ("echoed-in-other-message", "krateo-alert-provider",
     json.dumps({"level": "info", "msg": "query", "sql": "... JSONExtractString(Body, 'msg') = 'ADS: CONFIG WARNING' ..."}), "", None),
    ("same-words-in-text", "payments-api", "the docs say ADS: ACK ERROR is logged when a proxy refuses a config", "", None),
    ("other-source", "agentgateway", json.dumps(WARN), "k8s-events", None),
    ("unrelated-warn", "agentgateway", json.dumps({"level": "warn", "msg": "ADS: connection closed", "component": "krtxds"}), "", None),
]


# The inner predicate of sre-gateway-config-skipped until 0.1.116: any CONFIG WARNING line. A customer's new TLS certificate (a listener
# warning, seconds before the certificate exists) held the alert on for a day.
OLD_SKIPPED = ("ResourceAttributes['telemetry.source'] = '' AND (hasAllTokens(lower(Body), ['ads', 'config', 'warning'])) "
               "AND JSONExtractString(Body, 'msg') = 'ADS: CONFIG WARNING'")


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", NS],
                         check=True, capture_output=True, text=True).stdout
    specs = {}
    for name, (msg, sev) in NAMES.items():
        docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == name]
        check(len(docs) == 1, f"{name} renders once with the default values ({len(docs)}): the core tier")
        if not docs:
            continue
        spec = docs[0]["spec"]
        for k, want in WANT.items():
            check(spec.get(k) == want, f"{name}: spec.{k} = {spec.get(k)!r}" + ("" if spec.get(k) == want else f", want {want!r}"))
        check(spec.get("severity") == sev, f"{name}: severity {spec.get('severity')!r}, want {sev!r}")
        check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "value", "source", "consecutiveWindows")),
              f"{name}: a plain count of log rows")
        where = spec.get("where", "")
        check(GATE.match(where) is not None, f"{name}: the where is a look-back gate over the last 86400 seconds")
        check("ResourceAttributes['telemetry.source'] = ''" in where, f"{name}: the where reads the filelog source")
        check(f"JSONExtractString(Body, 'msg') = '{msg}'" in where, f"{name}: the where is the exact msg {msg!r}")
        m = GATE.match(where)
        rb = spec.get("runbook", "")
        if m:
            check(f"FROM otel_logs WHERE {m.group('inner').replace(' AND ' + line_source.tokens(root)['%COLLECTED_LINE%'], '')} AND Timestamp >= now() - INTERVAL 1 DAY ORDER BY Timestamp DESC" in rb,
                  f"{name}: the runbook query holds the where's own predicate, but for the condition on whose line it is")
        check(spec.get("description", "").startswith("The query in this alert's where only checks"),
              f"{name}: the description starts by saying the evidence is the runbook query")
        specs[name] = spec
    return specs if len(specs) == len(NAMES) else None


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def load_cases(port):
    ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
    rows = []
    for i, (cid, service, body, source, _) in enumerate(CASES):
        rows.append({"Timestamp": (ts + dt.timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service,
                     "Body": body, "SeverityText": "",
                     "ResourceAttributes": {"k8s.namespace.name": NS,
                                            "k8s.deployment.name": service, "service.name": service,
                                            "telemetry.source": source},
                     "LogAttributes": {"case": cid}})
    ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))


def counts(port, where):
    out = ch(port, f"SELECT LogAttributes['case'], count() FROM otel_logs WHERE ({where}) GROUP BY 1 FORMAT TSV")
    return {k: int(n) for k, n in (l.split("\t") for l in out.split("\n") if l)}


def replay(root, specs):
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    port = free_port()
    name = f"gateway-config-alerts-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE], check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if ch(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            check(False, "ClickHouse never answered")
            return
        ch(port, ddl)
        load_cases(port)
        check(counts(port, "1") == {c[0]: 1 for c in CASES}, f"{len(CASES)} synthetic rows loaded, one per case")
        total = len(CASES)
        for alert, spec in specs.items():
            where = spec["where"]
            m = GATE.match(where)
            if not m:
                continue
            for label, shift, want in (("5 minutes old", "now()", total), ("23 hours on", "now() + INTERVAL 23 HOUR", total),
                                       ("2 days on", "now() + INTERVAL 2 DAY", 0)):
                n = int(ch(port, "SELECT count() FROM otel_logs WHERE (" + where.replace("now()", shift) + ")").strip())
                check(n == want, f"{alert}: the gate, line {label}: {n} rows, want {want}")
            got = counts(port, m.group("inner"))
            for cid, _, _, _, owner in CASES:
                n = got.get(cid, 0)
                must = owner == alert
                check((n > 0) == must, f"{alert}: {cid} {'counts' if n else 'does not count'}, "
                                       f"{'must count' if must else 'must NOT count'}")
        # the false alarm, reproduced: the old predicate counts the listener warnings, the new one does not (above)
        old = counts(port, OLD_SKIPPED)
        for cid in ("warn-listener-certificate", "warn-listener-ciphers", "warn-bind", "warn-policy-error-only", "warn-listener-and-policy"):
            check(old.get(cid, 0) > 0, f"before 0.1.117 {cid} counted for sre-gateway-config-skipped (the old rule)")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    specs = render(root)
    if specs:
        replay(root, specs)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
