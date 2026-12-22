#!/usr/bin/env python3
"""Proof of the two post-install check Jobs (tests/install-checks/*.yaml) on a throwaway kind cluster.

The cluster: namespace krateo-system labelled pod-security.kubernetes.io/enforce=restricted; ClickHouse 26.10.3.7 in one pod
behind a headless Service with the real name, configured as the chart renders it (users.d from `helm template`, the generated
Secrets, the env of the ClickHouseCluster's container template, the CLOSED or OPEN switch of `default`); otel tables from the
repo's fixtures. The Jobs are applied unchanged unless a case says otherwise; the result is read from `kubectl logs job/<name>`,
the Job's status and the pod's exit code. Every case prints its literal log lines. All cases run; the exit code is 1 if any one
did not give what was expected.

Needs kind's cluster as the current kubectl context, helm, PyYAML. Run: python3 tests/install-checks-kind.py
"""
import base64
import copy
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
NS = "krateo-system"
SVC = "krateo-clickstack-clickhouse-clickhouse-headless"
IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
CHECKS = ROOT / "tests/install-checks"
J1, J2 = "check-default-user-refused", "check-telemetry-arrives"
RESULTS = []
LEAK_SECRETS = {}


def sh(*a, input=None, check=True):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(a[:4])} failed ({r.returncode}): {(r.stderr or r.stdout)[-800:]}")
    return r


def k(*a, **kw):
    return sh("kubectl", "-n", NS, *a, **kw)


def say(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------------------------------------------------- the cluster
def render(*extra):
    r = sh("helm", "template", "krateo-observability", str(ROOT / "charts/krateo-observability"), "-n", NS, *extra)
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def chc_of(docs):
    return next(d for d in docs if d["kind"] == "ClickHouseCluster")


def logs_ddl():
    import re
    logs = (ROOT / "tests/fixtures/otel_logs.sql").read_text()  # a production cluster's own DDL
    return re.sub(r"^TTL .*\n", "", logs, flags=re.M).rstrip().rstrip(";") + ";\n"


def gauge_ddl(variant):
    """The gauge table as the exporter creates it. "chart": the DDL the chart's render yields (TimeUnix DateTime64(9));
    "datetime": derived from the slo-rollup fixture, the table as an older exporter created it (TimeUnix DateTime)."""
    import re
    if variant == "chart":
        text = (ROOT / "tests/fixtures/sandbox-verdict-clickhouse/ddl.sql").read_text()
        text = "\n".join(l for l in text.splitlines() if not l.startswith("#"))
        return [p for p in text.split(";") if "CREATE TABLE default.otel_metrics_gauge" in p][0].replace("default.", "", 1) + ";\n"
    metrics = (ROOT / "charts/krateo-slo-rollup/tests/otel-metrics-tables.sql").read_text()
    metrics = re.sub(r"^TTL .*\n", "", metrics, flags=re.M)
    sumt = [p for p in metrics.split(";") if "CREATE TABLE IF NOT EXISTS otel_metrics_sum" in p][0]
    gauge = sumt.replace("otel_metrics_sum", "otel_metrics_gauge")
    return "\n".join(l for l in gauge.splitlines() if "AggregationTemporality" not in l and "IsMonotonic" not in l) + ";\n"


def ddl():
    return logs_ddl() + gauge_ddl("chart")


def setup(tables=True):
    closed, opened = render(), render("--set", "global.clickhouseDefaultUser.closed=false")
    cc, oc = chc_of(closed), chc_of(opened)
    ns = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS, "labels": {
        "pod-security.kubernetes.io/enforce": "restricted", "pod-security.kubernetes.io/enforce-version": "latest"}}}
    sh("kubectl", "apply", "-f", "-", input=yaml.safe_dump(ns))
    secrets = [d for d in closed if d["kind"] == "Secret"]
    for s in secrets:
        s["metadata"]["namespace"] = NS
    k("apply", "-f", "-", input=yaml.safe_dump_all(secrets))
    for name in ("clickhouse-analyst-credentials", "clickhouse-default-password"):
        sec = json.loads(k("get", "secret", name, "-o", "json").stdout)
        LEAK_SECRETS[name] = base64.b64decode(sec["data"]["password"]).decode()
    operator = {"users": {"default": {"no_password": True, "networks": {"ip": "::/0"}, "profile": "default", "quota": "default"}}}
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "ch-users", "namespace": NS},
          "data": {"00-operator.yaml": yaml.safe_dump(operator),
                   "99-extra-users-config.yaml": yaml.safe_dump(cc["spec"]["settings"]["extraUsersConfig"], sort_keys=True)}}
    open_users = yaml.safe_dump(oc["spec"]["settings"]["extraUsersConfig"], sort_keys=True)
    env = copy.deepcopy(cc["spec"]["containerTemplate"]["env"]) + [{"name": "CLICKHOUSE_SKIP_USER_SETUP", "value": "1"}]
    dep = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "clickhouse", "namespace": NS},
           "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "clickhouse-test"}},
                    "template": {"metadata": {"labels": {"app": "clickhouse-test"}}, "spec": {
                        "automountServiceAccountToken": False,
                        "securityContext": {"runAsNonRoot": True, "runAsUser": 101, "runAsGroup": 101, "fsGroup": 101,
                                            "seccompProfile": {"type": "RuntimeDefault"}},
                        "volumes": [{"name": "users", "configMap": {"name": "ch-users"}}, {"name": "data", "emptyDir": {}},
                                    {"name": "log", "emptyDir": {}}],
                        "containers": [{"name": "clickhouse", "image": IMAGE, "env": env,
                                        "ports": [{"containerPort": 9000}, {"containerPort": 8123}],
                                        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                                        "readinessProbe": {"tcpSocket": {"port": 9000}, "periodSeconds": 3},
                                        "volumeMounts": [{"name": "users", "mountPath": "/etc/clickhouse-server/users.d"},
                                                         {"name": "data", "mountPath": "/var/lib/clickhouse"},
                                                         {"name": "log", "mountPath": "/var/log/clickhouse-server"}]}]}}}}
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": SVC, "namespace": NS},
           "spec": {"clusterIP": "None", "selector": {"app": "clickhouse-test"}, "ports": [{"name": "tcp", "port": 9000}, {"name": "http", "port": 8123}]}}
    k("apply", "-f", "-", input=yaml.safe_dump_all([cm, dep, svc]))
    k("rollout", "status", "deploy/clickhouse", "--timeout=420s")
    for _ in range(60):
        if ch("SELECT 1")[0]:
            break
        time.sleep(2)
    ok, out = ch("SELECT currentUser(), (SELECT count() FROM system.users WHERE name = 'analyst')")
    say(f"server up as default over localhost: {ok} {out}")
    if tables:
        ch(ddl(), multi=True)
    ok, out = ch("SELECT name FROM system.tables WHERE database = 'default' AND name LIKE 'otel%' ORDER BY name FORMAT TSV")
    say("tables:", out.replace("\n", " "))
    for t, cols in (("otel_logs", "'Timestamp'"), ("otel_metrics_gauge", "'TimeUnix','MetricName','ResourceAttributes'")):
        okc, outc = ch(f"SELECT name, type FROM system.columns WHERE database='default' AND table='{t}' AND name IN ({cols}) ORDER BY name FORMAT TSV")
        say(f"columns of {t}: " + outc.replace("\n", " | ").replace("\t", " "))
    return open_users


def ch(sql, multi=False):
    """Run SQL in the server pod as `default` over localhost (the CLOSED state allows exactly that)."""
    pw = LEAK_SECRETS.get("clickhouse-default-password", "")
    cmd = ["exec", "-i", "deploy/clickhouse", "--", "clickhouse-client", "--host", "127.0.0.1", "--user", "default", "--password", pw]
    cmd += ["--multiquery"] if multi else []
    cmd += [] if multi else ["-q", sql]
    r = k(*cmd, input=sql if multi else None, check=False)
    return r.returncode == 0, (r.stdout.strip() if r.returncode == 0 else r.stderr.strip()[-300:])


class Writer(threading.Thread):
    """Rows arriving: one log row every 3 seconds, as the collectors do."""
    def __init__(self):
        super().__init__(daemon=True)
        self.on = threading.Event()
        self.stop = False

    def run(self):
        while not self.stop:
            if self.on.is_set():
                ch("INSERT INTO otel_logs (Timestamp, ServiceName, Body) VALUES (now64(9), 'proof', 'row')")
            time.sleep(3)


# ------------------------------------------------------------------------------------------------------------------ a case
def job_text(path, mutate=None):
    if mutate is None:
        return pathlib.Path(path).read_text()
    d = yaml.safe_load(pathlib.Path(path).read_text())
    mutate(d)
    return yaml.safe_dump(d, sort_keys=False)


def run_case(cid, desc, text, name, want_prefix, want_state, extra_check=None, probe_leaks=True, use_last=False):
    say(f"\n### CASE {cid}: {desc}")
    rec = {"id": cid, "desc": desc, "ok": False, "log": "", "state": "", "exit": ""}
    RESULTS.append(rec)
    try:
        r = k("apply", "-f", "-", input=text, check=False)
        say(f"apply: rc={r.returncode} {(r.stdout or r.stderr).strip()[:300]}")
        if r.returncode != 0:
            rec["state"] = "REJECTED"
            return rec
        state, deadline, seen_pod = "", time.time() + 780, time.time()
        while time.time() < deadline:
            j = json.loads(k("get", "job", name, "-o", "json").stdout)
            conds = [c["type"] for c in j.get("status", {}).get("conditions", []) if c.get("status") == "True"]
            if "Complete" in conds:
                state = "Complete"; break
            if "Failed" in conds:
                state = "Failed"; break
            pods = json.loads(k("get", "pods", "-l", f"job-name={name}", "-o", "json").stdout)["items"]
            if not pods and time.time() - seen_pod > 90:
                state = "NO-POD"; break
            time.sleep(3)
        rec["state"] = state or "TIMEOUT"
        logs = k("logs", f"job/{name}", check=False).stdout
        pods = json.loads(k("get", "pods", "-l", f"job-name={name}", "-o", "json").stdout)["items"]
        code = ""
        if pods:
            cs = pods[0].get("status", {}).get("containerStatuses") or [{}]
            code = (cs[0].get("state", {}).get("terminated") or {}).get("exitCode", "")
        rec["exit"], rec["log"] = code, logs
        say(f"job state: {rec['state']}   pod exit code: {code}")
        say("log:")
        for line in logs.splitlines():
            say("    | " + line)
        if state == "NO-POD":
            say(k("get", "events", "--sort-by=.lastTimestamp", check=False).stdout[-1500:])
        job_yaml = k("get", "job", name, "-o", "yaml").stdout
        pod_yaml = k("get", "pods", "-l", f"job-name={name}", "-o", "yaml").stdout
        leaks = []
        if probe_leaks:
            for sname, pw in LEAK_SECRETS.items():
                for where, blob in (("logs", logs), ("job yaml", job_yaml), ("pod yaml", pod_yaml)):
                    if pw and pw in blob:
                        leaks.append(f"{sname} password in {where}")
            say("password leak check (analyst and default passwords in logs, job yaml, pod yaml): " + ("LEAK: " + "; ".join(leaks) if leaks else "none found"))
        verdicts = [l for l in logs.splitlines() if l.startswith(("PASS", "FAIL", "UNKNOWN"))]
        first = (verdicts[-1] if use_last else verdicts[0]) if verdicts else ""
        ok = first.startswith(want_prefix) and rec["state"] == want_state and not leaks
        if extra_check:
            ok = extra_check(rec) and ok
        rec["ok"] = ok
        say(f"expected: {want_prefix!r} and Job {want_state}  ->  {'ok' if ok else 'MISMATCH'}")
    except Exception as e:  # a case that breaks is a result, not the end of the run
        say(f"CASE ERROR: {e}")
        rec["state"] = "ERROR"
    finally:
        k("delete", "job", name, "--ignore-not-found", "--wait=false", check=False)
    return rec


def copy_of(path, suffix, mutate=None):
    name = None

    def m(d):
        nonlocal name
        d["metadata"]["name"] = d["metadata"]["name"] + "-" + suffix
        name = d["metadata"]["name"]
        if mutate:
            mutate(d)
    text = job_text(path, m)
    return text, name


def set_env(d, key, value):
    for e in d["spec"]["template"]["spec"]["containers"][0]["env"]:
        if e["name"] == key:
            e["value"] = value


def main():
    open_users = setup()
    f1, f2 = CHECKS / "01-default-user-refused.yaml", CHECKS / "02-telemetry-arrives.yaml"
    wait20 = lambda d: set_env(d, "WAIT_SECONDS", "20")

    # ---- 01, default CLOSED
    run_case("01-closed", "default CLOSED, the Job applied unchanged", job_text(f1), J1, "PASS", "Complete",
             extra_check=lambda r: "client exit 4" in r["log"])
    k("patch", "svc", SVC, "-p", '{"spec":{"selector":{"app":"nothing-selects-this"}}}')
    run_case("01-no-endpoints", "Service without endpoints, the Job unchanged", job_text(f1), J1, "UNKNOWN", "Failed")
    k("patch", "svc", SVC, "-p", '{"spec":{"selector":{"app":"clickhouse-test"}}}')
    text, name = copy_of(f1, "wrongport", lambda d: d["spec"]["template"]["spec"]["containers"][0].update(
        args=[a.replace("--port 9000", "--port 9999") for a in d["spec"]["template"]["spec"]["containers"][0]["args"]]))
    run_case("01-wrong-port", "wrong port 9999 through a patched copy", text, name, "UNKNOWN", "Failed")

    # ---- 02, rows arriving: the unchanged Job (180 s wait) and a 20 s copy side by side
    ok, _ = ch("INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, TimeUnix, StartTimeUnix, Value) "
               "SELECT map('k8s.node.name', concat('node-', toString(number))), 'proof', 'k8s.node.cpu.usage', now(), now(), 1 FROM numbers(3)")
    say(f"\nnode metrics inserted from 3 nodes: {ok}")
    w = Writer(); w.on.set(); w.start()
    t_unchanged, n_unchanged = job_text(f2), J2
    t20, n20 = copy_of(f2, "w20", wait20)
    results = {}

    def go(key, *args, **kw):
        results[key] = run_case(*args, **kw)
    # the two Jobs run at the same time (different names); their output is printed one after the other
    th = [threading.Thread(target=go, args=("u", "02-unchanged", "rows arriving during the wait, the Job unchanged (WAIT_SECONDS 180)", t_unchanged, n_unchanged, "PASS", "Complete"),
                           kwargs={"extra_check": lambda r: "nodes that sent metrics in 10 minutes: 3" in r["log"]}),
          threading.Thread(target=go, args=("w", "02-rows-arriving", "rows arriving during the wait, WAIT_SECONDS 20 in a copy; node metrics from 3 nodes", t20, n20, "PASS", "Complete"),
                           kwargs={"extra_check": lambda r: "nodes that sent metrics in 10 minutes: 3" in r["log"]})]
    for t in th:
        t.start()
    for t in th:
        t.join()
    w.on.clear()
    time.sleep(4)
    text, name = copy_of(f2, "stale", wait20)
    run_case("02-nothing-new", "rows exist but nothing new arrives (writer stopped), WAIT_SECONDS 20", text, name, "FAIL", "Failed")
    # wrong password in the Secret
    sec = json.loads(k("get", "secret", "clickhouse-analyst-credentials", "-o", "json").stdout)
    good = sec["data"]["password"]
    k("patch", "secret", "clickhouse-analyst-credentials", "-p", json.dumps({"data": {"password": base64.b64encode(b"not-the-password").decode()}}))
    text, name = copy_of(f2, "badpw", wait20)
    run_case("02-wrong-password", "wrong password in the Secret, WAIT_SECONDS 20", text, name, "UNKNOWN", "Failed")
    k("patch", "secret", "clickhouse-analyst-credentials", "-p", json.dumps({"data": {"password": good}}))
    # empty tables
    ch("TRUNCATE TABLE otel_logs; TRUNCATE TABLE otel_metrics_gauge", multi=True)
    text, name = copy_of(f2, "empty", wait20)
    run_case("02-empty-tables", "empty tables, WAIT_SECONDS 20", text, name, "FAIL", "Failed",
             extra_check=lambda r: "0 rows in the last 10 minutes" in r["log"] and "command not found" not in r["log"] and "syntax error" not in r["log"])
    w.stop = True

    # ---- the tables as an older exporter created them (TimeUnix DateTime), then tables that do not exist yet
    gauge_data = ("INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, MetricName, TimeUnix, StartTimeUnix, Value) "
                  "SELECT map('k8s.node.name', concat('node-', toString(number))), 'proof', 'k8s.node.cpu.usage', now(), now(), 1 FROM numbers(3)")
    ch("DROP TABLE otel_metrics_gauge")
    ch(gauge_ddl("datetime"), multi=True)
    ok, out = ch("SELECT type FROM system.columns WHERE database='default' AND table='otel_metrics_gauge' AND name='TimeUnix'")
    say(f"\ngauge recreated with the older definition, TimeUnix is {out}")
    ch(gauge_data)
    w2 = Writer(); w2.on.set(); w2.start()
    text, name = copy_of(f2, "dt", wait20)
    run_case("02-gauge-datetime", "rows arriving, gauge with TimeUnix DateTime (older exporter), WAIT_SECONDS 20", text, name, "PASS", "Complete",
             extra_check=lambda r: "nodes that sent metrics in 10 minutes: 3" in r["log"])
    w2.on.clear(); w2.stop = True
    ch("DROP TABLE otel_logs")
    text, name = copy_of(f2, "nologs", wait20)
    run_case("02-missing-logs", "otel_logs does not exist, WAIT_SECONDS 20", text, name, "UNKNOWN", "Failed",
             extra_check=lambda r: "UNKNOWN_TABLE" in r["log"] or "doesn't exist" in r["log"] or "Code: 60" in r["log"])
    ch(logs_ddl(), multi=True)
    ch("DROP TABLE otel_metrics_gauge")
    text, name = copy_of(f2, "nogauge", wait20)
    run_case("02-missing-gauge", "otel_metrics_gauge does not exist, otel_logs does, WAIT_SECONDS 20", text, name, "UNKNOWN", "Failed",
             extra_check=lambda r: "UNKNOWN_TABLE" in r["log"] or "doesn't exist" in r["log"] or "Code: 60" in r["log"])
    ch(gauge_ddl("chart"), multi=True)

    # ---- the image and the pod spec
    def probe(d):
        c = d["spec"]["template"]["spec"]["containers"][0]
        c["args"] = [r'''echo "uid=$(id -u) gid=$(id -g)"
if touch /probe-root 2>/dev/null; then echo ROOT-FS-WRITABLE; else echo root-fs-read-only; fi
touch /tmp/p && echo tmp-writable
echo "password variable set in the container: $([ -n "$CLICKHOUSE_PASSWORD" ] && echo yes || echo no)"
echo "PASS: probe"
''']
    text, name = copy_of(f2, "probe", probe)
    run_case("img-probe", "the image's user and file system, through a copy of 02 that only prints them", text, name, "PASS", "Complete",
                   extra_check=lambda r: "uid=65534" in r["log"] and "root-fs-read-only" in r["log"] and "tmp-writable" in r["log"])
    spec = yaml.safe_load(f2.read_text())["spec"]["template"]["spec"]
    c = spec["containers"][0]
    say("\npod spec of 02 as written: runAsUser", spec["securityContext"]["runAsUser"], "runAsNonRoot", spec["securityContext"]["runAsNonRoot"],
        "readOnlyRootFilesystem", c["securityContext"]["readOnlyRootFilesystem"], "capabilities.drop", c["securityContext"]["capabilities"]["drop"])

    # ---- 01, default OPEN: the switch flipped, server restarted
    k("patch", "configmap", "ch-users", "--type=merge", "-p", json.dumps({"data": {"99-extra-users-config.yaml": open_users}}))
    k("rollout", "restart", "deploy/clickhouse")
    k("rollout", "status", "deploy/clickhouse", "--timeout=300s")
    time.sleep(5)
    run_case("01-open", "default OPEN (global.clickhouseDefaultUser.closed=false), the Job unchanged", job_text(f1), J1, "FAIL", "Failed")

    # ---- summary
    say("\n==================== SUMMARY ====================")
    bad = 0
    for r in RESULTS:
        first = next((l for l in r["log"].splitlines() if l.startswith(("PASS", "FAIL", "UNKNOWN"))), "")
        say(f"{'ok      ' if r['ok'] else 'MISMATCH'} {r['id']:18} job={r['state']:9} exit={r['exit']!s:3} {first[:150]}")
        bad += 0 if r["ok"] else 1
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write("### install checks on kind\n\n```\n")
            for r in RESULTS:
                f.write(f"{'ok' if r['ok'] else 'MISMATCH'} {r['id']} job={r['state']} exit={r['exit']}\n")
                for line in r["log"].splitlines():
                    f.write(f"    {line}\n")
            f.write("```\n")
    if bad:
        say(f"{bad} case(s) did not give what was expected")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    finally:
        r = k("get", "pods,events", "-o", "wide", check=False)
        say("\n--- cluster state at the end\n" + r.stdout[-2500:])
        say(k("logs", "deploy/clickhouse", "--tail=15", check=False).stdout[-1500:])
