#!/usr/bin/env python3
"""sre-alert-refused: the rendered Alert, and its where run in ClickHouse over the line alert-provider writes.

alert-provider refuses an Alert whose spec cannot work and writes ONE log line, "[reconciler] Alert NAME refused: WHY",
without repeating it while the refusal stands. The alert holds a look-back gate over the last 86400 seconds.

The line is NOT typed here: its format string is read from alert-provider's own source, at a pinned commit, so a change of
the sentence in that repository makes this test fail instead of the alert going blind. (The pin is the commit that
carries the line; move it with a deliberate read of the new source.)

1. Render: core tier, signal containerLogs, Medium, above 1 over 15m, a gate, a runbook HyperDX accepts.
2. Source: the format string is found in alert.go at the pinned commit.
3. Run, in a throwaway ClickHouse over otel_logs from a production cluster's own DDL:
   must count      the line as the source's format string makes it, from krateo-alert-provider on the filelog source, and from a service under a hashed release name
   (alert-provider-1a2b3c): the where names no service, ServiceName is the instance label
   must NOT count  an alert-provider line that is not a refusal; alert-provider's own
                   "spec push failed" line; a HyperDX echo of the query; the same line under telemetry.source k8s-events
   gate            the line 5 minutes old and 23 hours old: every row counts; 2 days old: none
   text index      the where carries the hasAllTokens condition on lower(Body) in front of the JSON one

Run: python3 tests/alert-refused-docker.py [repo-root]
Needs docker, helm and network (the source is read from GitHub). Exit 0 = every expectation held, 1 = at least one did not.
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

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
DDL = "tests/fixtures/otel_logs.sql"
CHART = "charts/krateo-observability"
NAME = "sre-alert-refused"
NS = "krateo-system"
SOURCE_URL = "https://raw.githubusercontent.com/krateo-platformops/alert-provider/{sha}/internal/controllers/alert/alert.go"
SOURCE_SHA = "efcaf7bf4ff939d57cc60f5a34efb42f7242cf57"
FORMAT_RE = re.compile(r'fmt\.Sprintf\("(\[reconciler\] Alert %s refused: %s)"')
WANT = {"threshold": 1, "thresholdType": "above", "interval": "15m", "severity": "Medium"}
GATE = re.compile(r"^\(SELECT count\(\) FROM otel_logs WHERE (?P<inner>.*) AND Timestamp >= now\(\) - INTERVAL 86400 SECOND\) > 0$")
FAILS = 0


def check(ok, msg):
    global FAILS
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")
    FAILS += not ok


def render(root):
    chart = root / CHART
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", NS],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == NAME]
    check(len(docs) == 1, f"{NAME} renders once with the default values ({len(docs)}): the core tier")
    if not docs:
        return None
    spec = docs[0]["spec"]
    for k, want in WANT.items():
        check(spec.get(k) == want, f"{NAME}: spec.{k} = {spec.get(k)!r}" + ("" if spec.get(k) == want else f", want {want!r}"))
    check(not any(k in spec for k in ("groupBy", "metricRef", "aggregation", "value", "source", "consecutiveWindows")),
          f"{NAME}: a plain count of log rows")
    check(GATE.match(spec.get("where", "")) is not None, f"{NAME}: the where is a look-back gate over the last 86400 seconds")
    rb = spec.get("runbook", "")
    check(spec.get("description", "").startswith("The query in this alert's where only checks"),
          f"{NAME}: the description starts by saying the evidence is the runbook query")
    m = GATE.match(spec.get("where", ""))
    if m:
        # The runbook carries a ready-to-paste query over the same predicate as the where, so the two cannot drift apart.
        check(f"FROM otel_logs WHERE {m.group('inner')} AND Timestamp >= now() - INTERVAL 1 DAY ORDER BY Timestamp DESC" in rb,
              f"{NAME}: the runbook query holds the where's own predicate")
    check(bool(rb) and "{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb)
          and len(spec.get("description", "")) + 2 + len(rb) <= 4096, f"{NAME}: runbook is set and HyperDX-safe ({len(rb)} characters)")
    return spec


def source_format():
    url = SOURCE_URL.format(sha=SOURCE_SHA)
    with urllib.request.urlopen(url, timeout=60) as r:
        text = r.read().decode()
    m = FORMAT_RE.search(text)
    check(m is not None, f"alert-provider's alert.go at {SOURCE_SHA[:7]} carries the refusal's format string")
    return m.group(1) if m else None


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def ch(port, sql, data=None):
    url = f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode({"query": sql, "session_timezone": "UTC"})
    req = urllib.request.Request(url, data=data.encode() if data is not None else None, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode()


def row(ts, msg, service, source="", case=""):
    """A container log line as the daemonset's filelog writes it: the JSON line in Body, the Deployment as ServiceName."""
    body = {"timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "level": "INFO", "msg": msg, "service.name": service}
    res = {"k8s.deployment.name": service, "k8s.namespace.name": NS, "service.name": service, "telemetry.source": source}
    return {"Timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.%f"), "ServiceName": service, "Body": json.dumps(body),
            "ResourceAttributes": res, "SeverityText": "", "LogAttributes": {"case": case}}


def cases(fmt):
    refusal = fmt % ("krateo-system/example-alert", "threshold 0 above is true for every window")
    return [
        ("refusal", "krateo-alert-provider", refusal, "", True),
        ("hashed-release-name", "alert-provider-1a2b3c", refusal, "", True),
        ("not-a-refusal", "krateo-alert-provider", "[reconciler] synced Alert krateo-system/x -> hyperdx 1 (OK)", "", False),
        ("push-failed", "krateo-alert-provider",
         "[reconciler] Alert krateo-system/x: spec push failed, phase=SpecDrift (hyperdx refused: 400)", "", False),
        ("echoed-query", "krateo-clickstack-app",
         "executing alert query: SELECT count() FROM otel_logs WHERE position(msg, ' refused: ') > 0", "", False),
        ("other-source", "krateo-alert-provider", refusal, "k8s-events", False),
    ]


def replay(root, spec, fmt):
    ddl = re.sub(r"\nTTL [^\n]*", "", (root / DDL).read_text())
    port = free_port()
    name = f"alert-refused-test-{port}"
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
        ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
        cs = cases(fmt)
        rows = [row(ts + dt.timedelta(seconds=i), msg, svc, src, cid) for i, (cid, svc, msg, src, _) in enumerate(cs)]
        ch(port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in rows))
        where = spec["where"]
        m = GATE.match(where)
        if not m:
            return
        inner = m.group("inner")
        got = {k: int(n) for k, n in (l.split("\t") for l in ch(
            port, f"SELECT LogAttributes['case'], count() FROM otel_logs WHERE ({inner}) GROUP BY 1 FORMAT TSV").split("\n") if l)}
        for cid, _, _, _, must in cs:
            check((got.get(cid, 0) > 0) == must, f"{cid}: {'counts' if got.get(cid) else 'does not count'}, "
                                                  f"{'must count' if must else 'must NOT count'}")
        for label, shift, want in (("5 minutes old", "now()", len(cs)), ("23 hours on", "now() + INTERVAL 23 HOUR", len(cs)),
                                   ("2 days on", "now() + INTERVAL 2 DAY", 0)):
            n = int(ch(port, "SELECT count() FROM otel_logs WHERE (" + where.replace("now()", shift) + ")").strip())
            check(n == want, f"the gate, line {label}: {n} rows, want {want}")
        check("ServiceName" not in inner, "the where names no service (ServiceName is the instance label: under another release name the alert would be blind)")
        check("hasAllTokens(lower(Body), ['reconciler', 'alert', 'refused'])" in inner,
              "the where starts with the text-index condition on lower(Body)")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    spec = render(root)
    fmt = source_format()
    if spec and fmt:
        replay(root, spec, fmt)
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
