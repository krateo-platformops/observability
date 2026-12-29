#!/usr/bin/env python3
"""The `where` of the three CA alerts of krateo-observability, run in a real ClickHouse over probe lines of known ages.

sre-certificate-authority-expires-soon (60 days), sre-certificate-authority-expires-very-soon (21 days) and sre-certificate-authority-not-readable read
the lines `krateo.certificate.probe.authority` that krateo-certificate-probe writes about the CA files of its `authorities` list, and the run line
`krateo.certificate.probe.run`. Each where is read from charts/krateo-observability/values.yaml, the two placeholders are replaced as the template does
(namespace, max age 13 hours), and it is run as HyperDX does:  SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND (<where>).

Cases: the limit itself (60 and 21 days are red, 61 and 22 are off, an expired CA is red in both); the LATEST line of a certificate decides (a CA put
right is off at the next run); a certificate with used false is left over and never raises an expiry alert, used left out counts as used; a line of
another namespace, of another event, of telemetry.source collector, a failed line, a line older than the max age: not counted; two certificates in one
file are told apart by their fingerprint; the not-readable alert reads the failed lines of the latest run only. Each half of a where is cut in the same
run to show that the case needs it (the control must be red, the cut where must be off).

Run: python3 tests/certificate-authority-alerts-docker.py [repo-root]   (needs docker and PyYAML)
"""
import json
import pathlib
import subprocess
import sys
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import line_source  # noqa: E402
import ch_ready  # noqa: E402  (ready = the final server, not the one the image's entrypoint starts for the setup)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
NS = "krateo-system"
fails = 0


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def q(ch, sql):
    for _ in range(60):
        r = sh("docker", "exec", ch, "clickhouse-client", "-q", sql, check=False)
        if not r.returncode or not any(t in r.stderr for t in ("Connection refused", "QUERY_WAS_CANCELLED", "NETWORK_ERROR", "Code: 394", "Code: 210")):
            break
        time.sleep(1)
    if r.returncode:
        raise SystemExit(f"query failed: {r.stderr[-1500:]}\n{sql[:600]}")
    return r.stdout.strip()


def alerts():
    vals = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    out = {}
    for n in ("sre-certificate-authority-expires-soon", "sre-certificate-authority-expires-very-soon", "sre-certificate-authority-not-readable"):
        a = [x for x in vals["defaultAlerts"]["alerts"] if x["name"] == n]
        assert len(a) == 1, f"{n} is in values.yaml once"
        a = a[0]
        assert a["gate"] == "gates.certificateAuthorities" and a["signal"] == "containerLogs" and a["maintenancePolicy"] == "Ignore", f"{n}: gated, a container-log alert, Ignore"
        out[n] = a
    assert vals["defaultAlerts"]["gates"]["certificateAuthorities"] is False, "the gate is off by default"
    return out


def fill(w):
    return line_source.fill(ROOT, w).replace("%CERT_PROBE_NAMESPACE%", NS).replace("%CERT_PROBE_MAX_AGE_HOURS%", "13")


def main():
    al = alerts()
    check(al["sre-certificate-authority-expires-soon"]["severity"] == "Medium" and al["sre-certificate-authority-expires-very-soon"]["severity"] == "High"
          and al["sre-certificate-authority-not-readable"]["severity"] == "Medium", "Medium, High, Medium")
    soon = fill(al["sre-certificate-authority-expires-soon"]["where"])
    very = fill(al["sre-certificate-authority-expires-very-soon"]["where"])
    notread = fill(al["sre-certificate-authority-not-readable"]["where"])
    name = "stcaal-" + uuid.uuid4().hex[:6]
    sh("docker", "run", "-d", "--name", name, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(name, lambda: sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        q(name, "CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String, ServiceName LowCardinality(String), ResourceAttributes Map(LowCardinality(String), String), ScopeName String) ENGINE = MergeTree ORDER BY Timestamp")

        def row(body, age_min, ns=NS, source=None):
            ra = f"map('k8s.namespace.name','{ns}','k8s.container.name','probe'" + (f",'telemetry.source','{source}'" if source else "") + ")"
            b = json.dumps(body).replace("'", "\\'")
            q(name, f"INSERT INTO otel_logs (Timestamp, Body, ServiceName, ResourceAttributes) VALUES (now64(9) - toIntervalSecond({int(age_min * 60)}), '{b}', 'krateo-certificate-probe', {ra})")

        def auth(days, age_min=5, cm="krateo-internal-ca", fp="aaaaaaaaaaaa", used=None, result="ok", reason=None, **kw):
            b = {"event": "krateo.certificate.probe.authority", "configmap": cm, "key": "ca.crt"}
            if result == "ok":
                b.update({"fingerprint": fp, "subject": "CN=Example CA", "days_left": days, "not_after": "2030-01-01T00:00:00Z", "result": "ok"})
                if used is not None:
                    b["used"] = used
            else:
                b.update({"result": "failed", "reason": reason or "missing"})
            row(b, age_min, **kw)

        def run(age_min=5, **kw):
            row({"event": "krateo.certificate.probe.run", "result": "success", "checked": 1, "failed": 0}, age_min, **kw)

        def clear():
            q(name, "TRUNCATE TABLE otel_logs")
            q(name, "INSERT INTO otel_logs (Timestamp, Body, ServiceName, ResourceAttributes) SELECT now64(9) - toIntervalSecond(number * 60), 'x', 'svc', map() FROM numbers(3)")

        def R(w):
            return int(q(name, f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({w})")) >= 1

        clear()
        check(not R(soon) and not R(very) and not R(notread), "no probe line at all: all three off")
        # the limits
        for days, s, v in ((400, False, False), (61, False, False), (60, True, False), (59, True, False), (22, True, False), (21, True, True), (5, True, True), (0, True, True), (-3, True, True)):
            clear(); auth(days)
            check(R(soon) == s and R(very) == v, f"days_left {days}: expires-soon {'red' if s else 'off'}, very-soon {'red' if v else 'off'}")
        # used
        clear(); auth(10, used=False)
        check(not R(soon) and not R(very), "10 days left but used false (left over): both off")
        clear(); auth(10, used=True)
        check(R(soon) and R(very), "10 days left and used true: both red")
        clear(); auth(10)
        check(R(soon) and R(very), "10 days left, no used field (no server was read): counts as used, both red")
        clear(); auth(-3, used=False)
        check(not R(soon) and not R(very), "an expired CA that is only left over: both off")
        # two certificates in one file, told apart
        clear(); auth(10, fp="old000000000", used=False); auth(400, fp="new000000000", used=True)
        check(not R(soon) and not R(very), "a CA change: the old one (10 days, used false) and the new one (400 days): off")
        clear(); auth(400, fp="old000000000", used=False); auth(10, fp="new000000000", used=True)
        check(R(soon) and R(very), "the new one has 10 days and is used: red, whatever the other certificate in the file says")
        clear(); auth(10, fp="old000000000", used=True, age_min=300); auth(400, fp="old000000000", used=True, age_min=5)
        check(not R(soon), "the latest line of a certificate decides: 10 days five hours ago, 400 days now (the same fingerprint): off")
        clear(); auth(400, fp="old000000000", used=True, age_min=300); auth(10, fp="old000000000", used=True, age_min=5)
        check(R(soon), "the latest line decides the other way: 400 days five hours ago, 10 days now: red")
        # lines that do not count
        clear(); auth(10, age_min=14 * 60)
        check(not R(soon) and not R(very), "a line older than 13 hours (the probe stopped): off")
        clear(); auth(10, ns="somebody-elses")
        check(not R(soon) and not R(very), "a line of another namespace (a copied customer pod): off")
        clear(); auth(10, source="collector")
        check(not R(soon) and not R(very), "a row of telemetry.source collector: off")
        clear(); row({"event": "krateo.certificate.probe", "result": "ok", "address": "a.example.test", "days_left": 5}, 5)
        check(not R(soon) and not R(very), "a gateway line with 5 days left is the other alerts', not these: off")
        clear(); auth(0, result="failed")
        check(not R(soon) and not R(very), "a failed line has no days_left: off")
        # not readable
        for reason in ("missing", "empty", "unreadable"):
            clear(); auth(0, result="failed", reason=reason); run()
            check(R(notread), f"a failed line, reason {reason}, in the latest run: red")
        clear(); auth(400); run()
        check(not R(notread), "a good line in the latest run: off")
        clear(); auth(0, result="failed", age_min=6 * 60); run(age_min=5)
        check(not R(notread), "a failed line six hours before the latest run (it was put right): off")
        clear(); auth(0, result="failed", age_min=14 * 60); run(age_min=14 * 60)
        check(not R(notread), "a failed line older than 13 hours: off")
        clear(); auth(0, result="failed", cm="a"); auth(400, cm="b"); run()
        check(R(notread), "one file failed, another is good, same run: red")
        clear(); auth(0, result="failed", ns="somebody-elses"); run()
        check(not R(notread), "a failed line of another namespace: off")
        clear(); auth(0, result="failed", age_min=20); run(age_min=5)
        check(R(notread), "a failed line 15 minutes before the run line (the lines of one run): red")
        # controls: cut a half, the case must go off
        check("NOT leftover" in soon and "NOT leftover" in very, "the where has the left-over test to cut")
        no_left = soon.replace("AND NOT leftover", "")
        clear(); auth(10, used=False)
        check(not R(soon) and R(no_left), "control: without the left-over test, a left-over CA is red (so the case needs it)")
        check("argMax(JSONExtractInt(Body, 'days_left'), Timestamp)" in soon, "the where reads the latest line by argMax")
        no_latest = soon.replace("argMax(JSONExtractInt(Body, 'days_left'), Timestamp)", "min(JSONExtractInt(Body, 'days_left'))")
        clear(); auth(10, fp="old000000000", used=True, age_min=300); auth(400, fp="old000000000", used=True, age_min=5)
        check(not R(soon) and R(no_latest), "control: judging by the smallest line instead of the latest, a CA put right stays red")
        no_ns = soon.replace(f"ResourceAttributes['k8s.namespace.name'] = '{NS}' AND ", "")
        clear(); auth(10, ns="somebody-elses")
        check(not R(soon) and R(no_ns), "control: without the namespace, a copied pod's line is red")
        no_run = notread.replace("AND Timestamp >= (SELECT", "AND 1 = 1 AND Timestamp >= (SELECT").replace("- INTERVAL 35 MINUTE", "- INTERVAL 35 MINUTE - INTERVAL 30 DAY")
        clear(); auth(0, result="failed", age_min=6 * 60); run(age_min=5)
        check(not R(notread) and R(no_run), "control: without the latest-run bound, an old failed line stays red")
    finally:
        sh("docker", "rm", "-f", name, check=False)
    print(f"\n{fails} failure(s)")
    return 1 if fails else 0


sys.exit(main())
