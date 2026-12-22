#!/usr/bin/env python3
"""Proof of check 03 (tests/install-checks/03-masking-works.yaml) on a throwaway kind cluster, end to end.

  gateway stand-in  a pod behind Service krateo-gateway (krateo-system, port 80) that answers 404 and writes the console line of an
                    agentgateway request log (gateway=... http.method=... http.path=/p?query ... http.status=404) to its stdout
  collector         the REAL otel-collector-daemonset chart (helm), the real collector image, reading the node's /var/log/pods
                    with the real filelog receiver and writing with the real ClickHouse exporter
  ClickHouse        26.10.3.7 with the users and Secrets of the observability chart's render (install-checks-kind.setup);
                    otel_logs is created by the exporter itself; otel_traces and krateo_audit from the repo's fixtures

Cases, the Job applied UNCHANGED unless noted (WAIT_SECONDS 30 in a copy where the answer is UNKNOWN):
  old rules        the chart at OLD_CHART_DIR: code= is expected to FAIL, key=<token> and limit=20 to PASS
  new rules        the chart at NEW_CHART_DIR: all three PASS
  collector off    the DaemonSet matches no node: UNKNOWN for all three (the request never reaches the store)
  gateway down     the Service has no endpoints: UNKNOWN, nothing was sent

Run: OLD_CHART_DIR=... NEW_CHART_DIR=... python3 tests/install-checks-masking-kind.py   (CI only; needs kind, kubectl, helm)
"""
import importlib.util
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ik", ROOT / "tests/install-checks-kind.py")
ik = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ik)
k, sh, say, ch = ik.k, ik.sh, ik.say, ik.ch
CNS = "krateo-collector"
JOB = ROOT / "tests/install-checks/03-masking-works.yaml"
NAME = "check-masking-works"
OLD, NEW = os.environ["OLD_CHART_DIR"], os.environ["NEW_CHART_DIR"]

SERVER = r'''
import http.server, sys, time
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a):
        pass
    def do_GET(self):
        t = time.time()
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%06dZ" % int((t % 1) * 1e6)
        ua = self.headers.get("User-Agent", "")
        # agentgateway v1.8.1's console line for a request that matched no route (captured from a real gateway; tab-separated
        # timestamp, level and message; the key order is not fixed)
        print(f"{ts}\terror\trequest gateway=krateo-system/krateo-agent-gateway listener=http src.addr={self.client_address[0]}:{self.client_address[1]} "
              f"http.method=GET http.host={self.headers.get('Host', '')} http.path={self.path} http.version=HTTP/1.1 http.status=404 "
              f"trace.id=0af7651916cd43dd8448eb211c80319c span.id=b7ad6b7169203331 protocol=http error=\"route not found\" reason=NotFound duration=0ms "
              f"user_agent=\"{ua}\"", flush=True)
        body = b"route not found"
        self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
http.server.ThreadingHTTPServer(("", 8080), H).serve_forever()
'''


def standin():
    import yaml
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "gateway-standin", "namespace": ik.NS}, "data": {"server.py": SERVER}}
    dep = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "krateo-gateway", "namespace": ik.NS},
           "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "gateway-standin"}},
                    "template": {"metadata": {"labels": {"app": "gateway-standin"}}, "spec": {
                        "automountServiceAccountToken": False,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "seccompProfile": {"type": "RuntimeDefault"}},
                        "volumes": [{"name": "src", "configMap": {"name": "gateway-standin"}}],
                        "containers": [{"name": "gateway", "image": "python:3.12-alpine", "command": ["python", "-u", "/src/server.py"],
                                        "ports": [{"containerPort": 8080}],
                                        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
                                        "readinessProbe": {"tcpSocket": {"port": 8080}, "periodSeconds": 2},
                                        "volumeMounts": [{"name": "src", "mountPath": "/src"}]}]}}}}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "krateo-gateway", "namespace": ik.NS},
           "spec": {"selector": {"app": "gateway-standin"}, "ports": [{"port": 80, "targetPort": 8080}]}}
    k("apply", "-f", "-", input=yaml.safe_dump_all([cm, dep, svc]))
    k("rollout", "status", "deploy/krateo-gateway", "--timeout=300s")


def collector(chart_dir, label):
    say(f"\n=== collector: {label} ({chart_dir})")
    sh("helm", "upgrade", "--install", "ds", chart_dir, "-n", CNS, "--wait", "--timeout", "8m")
    ds = sh("kubectl", "-n", CNS, "get", "ds", "-l", "app.kubernetes.io/instance=ds", "-o", "name").stdout.split()[0]
    sh("kubectl", "-n", CNS, "rollout", "status", ds, "--timeout=300s")
    return ds


def stored(label):
    ok, out = ch("SELECT substring(Body, 1, 420) FROM otel_logs WHERE position(Body, '/install-check/') > 0 ORDER BY Timestamp DESC LIMIT 3 FORMAT TSVRaw")
    say(f"--- what the store holds for those requests after {label} (test data, shown by the harness only):")
    for line in (out if ok else "query failed: " + out).splitlines():
        say("    | " + line)


def main():
    ik.setup(tables=False)
    sh("kubectl", "create", "namespace", CNS)
    sh("kubectl", "label", "namespace", CNS, "pod-security.kubernetes.io/enforce=privileged", "--overwrite")
    sec = json.loads(k("get", "secret", "otel-clickhouse-credentials", "-o", "json").stdout)
    sec["metadata"] = {"name": "otel-clickhouse-credentials", "namespace": CNS}
    sh("kubectl", "apply", "-f", "-", input=json.dumps(sec))
    standin()
    ds = collector(OLD, "OLD rules")
    for _ in range(60):  # the exporter creates otel_logs when it starts
        if ch("EXISTS TABLE otel_logs")[1] == "1":
            break
        time.sleep(3)
    ch((ik.ROOT / "tests/fixtures/otel_traces.sql").read_text().replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1), multi=True)
    ch((ik.ROOT / "tests/fixtures/krateo_audit.sql").read_text().replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1), multi=True)
    ok, out = ch("SELECT name, type FROM system.columns WHERE database='default' AND table='otel_logs' AND name IN ('Timestamp','Body','LogAttributes') ORDER BY name FORMAT TSV")
    say("otel_logs as the exporter created it: " + out.replace("\n", " | ").replace("\t", " "))
    text = JOB.read_text()
    no_token = lambda r: "eyJ" not in r["log"]
    time.sleep(45)  # the agent's filelog is up; the check itself waits for rows

    ik.run_case("03-old-rules", "OLD rules (published 0.1.56, no code= masking): the Job unchanged", text, NAME, "FAIL", "Failed", use_last=True,
                extra_check=lambda r: no_token(r) and "PASS key=<signed token>" in r["log"] and "FAIL code=<random value>" in r["log"]
                and "PASS limit=20" in r["log"])
    stored("old rules")
    collector(NEW, "NEW rules")
    time.sleep(45)
    ik.run_case("03-new-rules", "NEW rules (published 0.1.57): the Job unchanged", text, NAME, "PASS", "Complete", use_last=True,
                extra_check=lambda r: no_token(r) and r["log"].count("PASS ") == 3)
    stored("new rules")
    # collector stopped: the DaemonSet matches no node
    sh("kubectl", "-n", CNS, "patch", ds, "-p", '{"spec":{"template":{"spec":{"nodeSelector":{"none":"none"}}}}}')
    for _ in range(60):
        if not sh("kubectl", "-n", CNS, "get", "pods", "-l", "app.kubernetes.io/instance=ds", "-o", "name").stdout.strip():
            break
        time.sleep(3)
    t30, n30 = ik.copy_of(JOB, "off", lambda d: ik.set_env(d, "WAIT_SECONDS", "30"))
    ik.run_case("03-collector-off", "collector stopped, WAIT_SECONDS 30 in a copy", t30, n30, "UNKNOWN", "Failed", use_last=True,
                extra_check=lambda r: r["log"].count("UNKNOWN ") == 3 and no_token(r))
    sh("kubectl", "-n", CNS, "patch", ds, "-p", '{"spec":{"template":{"spec":{"nodeSelector":null}}}}')
    sh("kubectl", "-n", CNS, "rollout", "status", ds, "--timeout=300s")
    # gateway down: the Service selects nothing
    k("patch", "svc", "krateo-gateway", "-p", '{"spec":{"selector":{"app":"nothing-selects-this"}}}')
    for _ in range(40):  # the Job must start after the Service has lost its endpoints everywhere (kube-proxy lags on a busy node)
        if not k("get", "endpoints", "krateo-gateway", "-o", "jsonpath={.subsets}").stdout.strip():
            break
        time.sleep(2)
    time.sleep(15)
    t30, n30 = ik.copy_of(JOB, "nogw", lambda d: ik.set_env(d, "WAIT_SECONDS", "30"))
    ik.run_case("03-gateway-down", "gateway Service without endpoints, WAIT_SECONDS 30 in a copy", t30, n30, "UNKNOWN", "Failed", use_last=True,
                extra_check=lambda r: "the gateway did not answer" in r["log"])
    k("patch", "svc", "krateo-gateway", "-p", '{"spec":{"selector":{"app":"gateway-standin"}}}')

    say("\n==================== SUMMARY ====================")
    bad = 0
    for r in ik.RESULTS:
        v = [l for l in r["log"].splitlines() if l.startswith(("PASS", "FAIL", "UNKNOWN"))]
        say(f"{'ok      ' if r['ok'] else 'MISMATCH'} {r['id']:18} job={r['state']:9} exit={r['exit']!s:3} {v[-1][:140] if v else ''}")
        bad += 0 if r["ok"] else 1
    if bad:
        say(f"{bad} case(s) did not give what was expected")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    finally:
        say("\n--- cluster state at the end")
        say(sh("kubectl", "-n", CNS, "get", "pods", "-o", "wide", check=False).stdout[-1500:])
        say(sh("kubectl", "-n", CNS, "logs", "-l", "app.kubernetes.io/instance=ds", "--tail=25", check=False).stdout[-3000:])
        say(k("logs", "deploy/krateo-gateway", "--tail=6", check=False).stdout[-1200:])
