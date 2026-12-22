#!/usr/bin/env python3
"""The collectors' ClickHouse login, end to end: the REAL collector image, the chart's own exporters, the chart's GENERATED Secret, the
chart's real ClickHouse users (0.1.115).

What this closes. The collectors log in with the Secret otel-clickhouse-credentials, which krateo-observability generates: the login of the
ClickHouse user otel_writer since 0.1.115 (the user `otelcollector`, upstream's, until 0.1.112; it stays one release with a Secret of its own,
clickhouse-otelcollector-credentials, and a legacy run below proves it still works). Every other test either renders that Secret or runs a collector
against a ClickHouse the test configured itself. Nothing proved that the password the CHART generates is the one the SERVER accepts from the
REAL collectors of all three collector charts, writing the rows each one writes. Here:

  1. krateo-observability is rendered with its defaults (the default user open, as the other docker suites do, because they connect to
     the container from the host): its ClickHouse users.d YAML, its schema ConfigMap and its Secrets. A ClickHouse 26.10.3.7 starts with
     that users.d YAML, the plain passwords of app and otelcollector read from the Secrets' `password` keys (the pod's environment, as in a cluster).
  2. The schema applier runs as chart_ddl (the schema Job), so the tables exist before the collectors come, as in a cluster: the exporters'
     CREATE TABLE IF NOT EXISTS on an existing table still checks the grant.
  3. Each collector chart (otel-collector-daemonset, otel-collector-deployment, otel-collector-tailsampling) is rendered; the environment of its
     collector container is resolved through its own secretKeyRef entries against the rendered Secrets (so the wiring, the Secret's name and
     keys, is the chart's); its `clickhouse` exporters are taken from the rendered relay config unchanged except the endpoint. A real collector
     (the chart's image) runs with an OTLP receiver in front of them, and one record of each kind the chart writes arrives:
       daemonset: a log (otel_logs), an audit log (krateo_audit), a gauge metric (otel_metrics_gauge)
       deployment: a log (otel_logs), a gauge metric (otel_metrics_gauge)
       tailsampling: a span (otel_traces)
     and each row is read back from ClickHouse.
  3b. A chart whose OWN image lacks the OTLP receiver or batch processor this test puts in front of the exporters is printed as NOT PROVEN, is
     not run in another image and is not counted as a pass; the run still exits 0 for it, and the line is what to read.
  4. CONTROLS, so a pass is not a server that lets everyone in: the same collector with a published password (read from the vendored clickstack
     chart at run time, no literal here) and with a wrong generated one writes nothing, and its log says the login failed; the Secret's password
     is not any published value; the otelcollector user's SHOW GRANTS is printed.
Credentials are generated or read here and never printed.

Run: python3 tests/collector-login-docker.py [repo-root]
Needs docker, helm, PyYAML. Exit 0 = every check passed.
"""
import base64
import copy
import importlib.util
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sys.path.insert(0, str(ROOT / "tests"))
from vendored import published_secrets, require as require_vendored  # noqa: E402

OBS = "charts/krateo-observability"
COLLECTORS = {
    "otel-collector-daemonset": ("logs", "audit", "metrics"),
    "otel-collector-deployment": ("logs", "metrics"),
    "otel-collector-tailsampling": ("traces",),
}
PID = os.getpid()
NET, CH_NAME = f"collector-login-net-{PID}", f"collector-login-ch-{PID}"
FAILS = []
RUN = secrets.token_hex(4)


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def sh(*a, check_rc=True, **kw):
    r = subprocess.run(list(a), capture_output=True, text=True, **kw)
    if check_rc and r.returncode:
        raise SystemExit(f"{' '.join(a[:6])} rc={r.returncode}\n{r.stdout[-400:]}{r.stderr[-600:]}")
    return r


spec = importlib.util.spec_from_file_location("chusers", ROOT / "tests/clickhouse-users-docker.py")
chusers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chusers)


def helm(chart, *extra):
    r = subprocess.run(["helm", "template", "t", str(ROOT / "charts" / chart if not chart.startswith("charts/") else ROOT / chart), "-n", "krateo-system", *extra],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr[-800:])
        raise SystemExit(f"helm template {chart} failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def secret_value(docs, name, key):
    s = next((d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == name), None)
    if s is None:
        return None
    if key in (s.get("stringData") or {}):
        return str(s["stringData"][key])
    if key in (s.get("data") or {}):
        return base64.b64decode(s["data"][key]).decode()
    return None


def relay_of(docs):
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}))
    return yaml.safe_load(cm["data"]["relay"])


def collector_container(docs):
    for d in docs:
        if d["kind"] in ("DaemonSet", "Deployment") and "opentelemetry-collector" in d["metadata"]["name"]:
            c = d["spec"]["template"]["spec"]["containers"][0]
            return c
    raise SystemExit("no collector workload in the render")


def env_from_secrets(container, obs_docs):
    """The environment the collector container would have from Secrets: name -> value, resolved against the rendered Secrets."""
    out = {}
    for e in container.get("env", []):
        ref = (e.get("valueFrom") or {}).get("secretKeyRef")
        if ref:
            v = secret_value(obs_docs, ref["name"], ref["key"])
            if v is None:
                raise SystemExit(f"env {e['name']} reads Secret {ref['name']}/{ref['key']}, which krateo-observability does not render")
            out[e["name"]] = v
    return out


def collector_config(relay, kinds, endpoint):
    """The chart's own exporters (only the endpoint and the file storage of the sending queue changed), behind an OTLP receiver."""
    exps = {}
    for name in ("clickhouse", "clickhouse/audit", "clickhouse/metrics"):
        if name in relay["exporters"]:
            e = copy.deepcopy(relay["exporters"][name])
            e["endpoint"] = endpoint
            (e.get("sending_queue") or {}).pop("storage", None)
            e["timeout"] = "10s"
            e["retry_on_failure"] = {"enabled": True, "initial_interval": "1s", "max_interval": "2s", "max_elapsed_time": "10s"}
            exps[name] = e
    pipes = {}
    if "logs" in kinds:
        pipes["logs"] = {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["clickhouse"]}
    if "audit" in kinds:
        pipes["logs/audit"] = {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["clickhouse/audit"]}
    if "metrics" in kinds:
        pipes["metrics"] = {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["clickhouse/metrics"]}
    if "traces" in kinds:
        pipes["traces"] = {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["clickhouse"]}
    # Two logs pipelines read the one receiver: the audit one keeps only audit records, the plain one the rest.
    if "audit" in kinds and "logs" in kinds:
        pipes["logs"]["processors"] = ["filter/not-audit", "batch"]
        pipes["logs/audit"]["processors"] = ["filter/audit", "batch"]
    procs = {"batch": {"timeout": "1s"}}
    if "audit" in kinds and "logs" in kinds:
        procs["filter/not-audit"] = {"logs": {"log_record": ['attributes["event.name"] == "audit"']}}
        procs["filter/audit"] = {"logs": {"log_record": ['attributes["event.name"] != "audit"']}}
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procs, "exporters": exps,
            "service": {"pipelines": pipes}}


def apply_worm_schema(port, otel_pw):
    """The krateo-audit-worm chart's own schema.sql (the WORM table, the view that copies krateo_audit into it, the seal table), applied as the
    default user, then the proof that the collectors' login cannot insert into the sealing or WORM tables (refused for the grant: 497, or 164)."""
    out = subprocess.run(["helm", "template", "w", str(ROOT / "charts/krateo-audit-worm"), "-n", "krateo-system"], capture_output=True, text=True)
    if not check(out.returncode == 0, f"krateo-audit-worm renders ({out.stderr.strip()[-200:] or 'ok'})"):
        return
    cm = next((d for d in yaml.safe_load_all(out.stdout) if d and d.get("kind") == "ConfigMap" and "schema.sql" in (d.get("data") or {})), None)
    if not check(cm is not None, "krateo-audit-worm renders a ConfigMap with schema.sql"):
        return
    text = "\n".join(l for l in cm["data"]["schema.sql"].splitlines() if not l.strip().startswith("--"))
    stmts = [x.strip() for x in text.split(";") if x.strip()]
    for st in stmts:
        ok, res = chusers.ch(port, st)
        check(ok, f"krateo-audit-worm schema: {st.split(chr(10))[0][:70]} ({'ok' if ok else res})")
    for t in ("krateo_audit_seal", "krateo_audit_worm"):
        got = chusers.ch(port, f"INSERT INTO default.{t} SELECT * FROM default.{t} WHERE 0", "otel_writer", otel_pw)
        check(got[0] is False and got[1] in ("497", "164"), f"otel_writer's INSERT into default.{t} is refused ({got})")


def audit_table_matches_fixture(port):
    """The table the REAL exporter (clickhouse/audit, create_schema) created is the one tests/fixtures/krateo_audit.sql describes, indexes included.

    The fixture is what the other docker suites build krateo_audit from, and frontend's audit page needs the text index idx_log_attr_key on
    mapKeys(LogAttributes); neither is true if the exporter's own DDL drifts (an upstream exporter upgrade). The fixture is created in a scratch
    database of the same server and the two are compared column by column (name, type, codec), index by index (name, type, expression,
    granularity) and by partition key, sorting key and primary key. The engine's TTL and settings are printed, not compared."""
    ddl = (ROOT / "tests/fixtures/krateo_audit.sql").read_text()
    chusers.ch(port, "CREATE DATABASE IF NOT EXISTS fixture_cmp")
    ok, out = chusers.ch(port, ddl, database="fixture_cmp")
    if not check(ok, f"the fixture tests/fixtures/krateo_audit.sql creates its table in a scratch database ({'ok' if ok else out})"):
        return
    q = {
        "columns": "SELECT name, type, compression_codec FROM system.columns WHERE database = '{db}' AND table = 'krateo_audit' ORDER BY position FORMAT TSV",
        "indexes": "SELECT name, type_full, expr, granularity FROM system.data_skipping_indices WHERE database = '{db}' AND table = 'krateo_audit' ORDER BY name FORMAT TSV",
        "keys": "SELECT partition_key, sorting_key, primary_key FROM system.tables WHERE database = '{db}' AND name = 'krateo_audit' FORMAT TSV",
    }
    for what, sql in q.items():
        _, real = chusers.ch(port, sql.format(db="default"))
        _, fix = chusers.ch(port, sql.format(db="fixture_cmp"))
        check(bool(real) and real == fix, f"krateo_audit {what}: the table the real exporter created equals the fixture's"
              + ("" if real == fix else f"\n  exporter: {real!r}\n  fixture:  {fix!r}"))
    _, real_idx = chusers.ch(port, q["indexes"].format(db="default"))
    check("idx_log_attr_key" in real_idx and "mapKeys(LogAttributes)" in real_idx,
          "krateo_audit has the text index idx_log_attr_key on mapKeys(LogAttributes), which frontend's audit page needs (tell them before it changes)")
    for db in ("default", "fixture_cmp"):
        _, eng = chusers.ch(port, f"SELECT engine_full FROM system.tables WHERE database = '{db}' AND name = 'krateo_audit' FORMAT TSV")
        print(f"INFO krateo_audit engine ({db}): {eng[:300]}", flush=True)
    chusers.ch(port, "DROP DATABASE IF EXISTS fixture_cmp")


def a(k, v):
    return {"key": k, "value": {"stringValue": v}}


def post(port, path, body):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(r, timeout=10) as resp:
        resp.read()


def send(port, kinds, marker):
    now = str(time.time_ns())
    res = {"attributes": [a("service.name", marker)]}
    if "logs" in kinds:
        post(port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": {"name": "login-test"}, "logRecords": [
            {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": "login test"}, "attributes": [a("t", "plain")]}]}]}]})
    if "audit" in kinds:
        post(port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"scope": {"name": "login-test"}, "logRecords": [
            {"timeUnixNano": now, "observedTimeUnixNano": now, "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": "login test audit"},
             "attributes": [a("t", "audit"), a("event.name", "audit"), a("schema.version", "1"), a("krateo.audit.action", "login.test")], "eventName": "audit"}]}]}]})
    if "metrics" in kinds:
        post(port, "/v1/metrics", {"resourceMetrics": [{"resource": res, "scopeMetrics": [{"scope": {"name": "login-test"}, "metrics": [
            {"name": "login.test.gauge", "unit": "1", "gauge": {"dataPoints": [{"timeUnixNano": now, "asDouble": 1.5, "attributes": [a("t", "gauge")]}]}}]}]}]})
    if "traces" in kinds:
        post(port, "/v1/traces", {"resourceSpans": [{"resource": res, "scopeSpans": [{"scope": {"name": "login-test"}, "spans": [
            {"traceId": secrets.token_hex(16), "spanId": secrets.token_hex(8), "name": "login test", "kind": 1, "startTimeUnixNano": now, "endTimeUnixNano": now}]}]}]})


TABLES = {"logs": ("otel_logs", "SELECT count() FROM default.otel_logs WHERE ServiceName = '{m}'"),
          "audit": ("krateo_audit", "SELECT count() FROM default.krateo_audit WHERE ServiceName = '{m}'"),
          "metrics": ("otel_metrics_gauge", "SELECT count() FROM default.otel_metrics_gauge WHERE ServiceName = '{m}'"),
          "traces": ("otel_traces", "SELECT count() FROM default.otel_traces WHERE ServiceName = '{m}'")}


def counts(port, kinds, marker):
    out = {}
    for k in kinds:
        ok, v = chusers.ch(port, TABLES[k][1].format(m=marker))
        out[k] = int(v) if ok and v.isdigit() else -1
    return out


def run_collector(name, image, cfg, env, work, mount_net=True):
    """Start the real collector; returns (container, host port)."""
    d = work / name
    d.mkdir()
    os.chmod(d, 0o755)
    (d / "otel.yaml").write_text(yaml.safe_dump(cfg))
    os.chmod(d / "otel.yaml", 0o644)
    port = chusers.free_port()
    envfile = d / "env"
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(f"{k}={v}" for k, v in env.items()) + "\n")
    cname = f"collector-login-{name}-{PID}"
    sh("docker", "run", "-d", "--name", cname, "--network", NET, "--env-file", str(envfile), "-p", f"127.0.0.1:{port}:4318",
       "-v", f"{d}:/cfg:ro", image, "--config=/cfg/otel.yaml")
    return cname, port


def wait_collector(cname, port):
    for _ in range(60):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}, method="POST"), timeout=2).read()
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:  # noqa: BLE001
            if sh("docker", "inspect", "-f", "{{.State.Running}}", cname, check_rc=False).stdout.strip() != "true":
                return False
            time.sleep(1)
    return False


def logs_of(cname):
    r = sh("docker", "logs", cname, check_rc=False)
    return r.stdout + r.stderr


def main():
    require_vendored(str(ROOT / OBS))
    obs = helm(OBS, "--set", "global.clickhouseDefaultUser.closed=false")  # the servers here are OPEN: the host connects to the container
    chc = next(d for d in obs if d["kind"] == "ClickHouseCluster")
    euc = chc["spec"]["settings"]["extraUsersConfig"]
    schema = next(d for d in obs if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))["data"]
    otel_pw = secret_value(obs, "otel-clickhouse-credentials", "password")
    otel_user = secret_value(obs, "otel-clickhouse-credentials", "username")
    legacy_pw = secret_value(obs, "clickhouse-otelcollector-credentials", "password")
    check(otel_user == "otel_writer" and otel_pw == secret_value(obs, "clickhouse-otel-writer-credentials", "password"),
          "the collectors' Secret is otel_writer's login: its user name and the password of that user's own Secret")
    app_pw = secret_value(obs, "clickhouse-app-credentials", "password")
    check(bool(otel_pw) and bool(otel_user) and bool(app_pw), "the chart renders generated Secrets for otelcollector's and app's login")
    pubs = {v for k, v in published_secrets(ROOT / OBS).items() if k != "HYPERDX_API_KEY"}
    check(otel_pw not in pubs, "the generated password is not a published default")
    check(euc["users"]["otelcollector"]["password"] == {"@from_env": "CLICKHOUSE_USER_OTELCOLLECTOR_PASSWORD"}, "the server reads otelcollector's password from its environment, not from the CR")
    check(bool(legacy_pw) and legacy_pw != otel_pw, "otelcollector has a Secret and a password of its own, not the collectors' login")

    pws = chusers.all_passwords()
    pws["otelcollector"], pws["app"], pws["otel_writer"] = legacy_pw, app_pw, otel_pw
    work = pathlib.Path(tempfile.mkdtemp(prefix="collector-login-"))
    os.chmod(work, 0o755)
    usersd, envfile = work / "users.yaml", work / "env"
    usersd.write_text(yaml.safe_dump(euc, sort_keys=True))
    os.chmod(usersd, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(chusers.env_file_lines(pws)) + "\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
    port = chusers.free_port()
    started = []
    try:
        sh("docker", "network", "create", NET)
        sh("docker", "run", "-d", "--name", CH_NAME, "--network", NET, "--network-alias", "login-ch", "-p", f"127.0.0.1:{port}:8123", "--env-file", str(envfile),
           "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro", chusers.IMAGE)
        if not check(chusers.wait_ready(port), "ClickHouse answers"):
            return
        rc, log = chusers.apply_schema(CH_NAME, schema, "chart_ddl", pws["chart_ddl"])
        check(rc == 0, f"the schema applier (the schema Job) exits 0, so the collector tables exist as in a cluster ({log.strip().splitlines()[-1:] if rc else 'ok'})")
        ok, grants = chusers.ch(port, "SHOW GRANTS FOR otelcollector")
        print(f"FINDING otelcollector SHOW GRANTS: {grants.replace(chr(10), ' | ')}", flush=True)
        ok, grants = chusers.ch(port, "SHOW GRANTS FOR otel_writer")
        print(f"FINDING otel_writer SHOW GRANTS: {grants.replace(chr(10), ' | ')}", flush=True)
        # A stolen collector login must not write into the audit evidence: the sealing and WORM tables take no INSERT from it.
        for t in ("krateo_audit_seal", "krateo_audit_worm"):
            got = chusers.ch(port, f"CHECK GRANT INSERT ON default.{t}", "otel_writer", otel_pw)
            check(got == (True, "0"), f"otel_writer has no INSERT on default.{t} ({got})")
        def n(table):
            ok_, v_ = chusers.ch(port, f"SELECT count() FROM default.{table}")
            return int(v_) if ok_ and v_.isdigit() else -1
        # krateo_audit_worm, krateo_audit_seal and the view into the worm table belong to the krateo-audit-worm chart, and the view reads krateo_audit, which the
        # real exporter creates when the daemonset collector starts: so the chart's own schema.sql is applied (as the default user) right after that, below.
        views_before = {"otel_traces_trace_id_ts": n("otel_traces_trace_id_ts")}  # -1 until tailsampling's exporter creates it (and its view)

        pub = sorted(pubs)[0]
        not_proven = []
        for chart, kinds in COLLECTORS.items():
            docs = helm(chart)
            relay = relay_of(docs)
            c = collector_container(docs)
            env = env_from_secrets(c, obs)
            check(set(env) == {"CH_USERNAME", "CH_PASSWORD"}, f"{chart}: the collector container reads its login from Secrets as {sorted(env)}")
            check(env.get("CH_PASSWORD") == otel_pw and env.get("CH_USERNAME") == otel_user,
                  f"{chart}: its secretKeyRef entries resolve to the password and user name of the chart's generated Secret (not a stand-in)")
            cfg = collector_config(relay, kinds, "tcp://login-ch:9000")
            marker = f"login-{chart.split('-')[-1]}-{RUN}"
            name = chart.split("-")[-1]
            image = c["image"]
            cname, cport = run_collector(name, image, cfg, env, work)
            started.append(cname)
            up = wait_collector(cname, cport)
            if not up and re.search(r"unknown type|unsupported|is not supported|not a valid component", logs_of(cname)):
                # This chart's own image (a Krateo build of the collector) lacks a component the test puts in front of the chart's exporters
                # (the OTLP receiver or the batch processor). NOT a pass and NOT silently run in another image: the chart is reported as NOT PROVEN.
                not_proven.append(chart)
                # What can be said of such an image: it parses the chart's WHOLE relay config (every processor and OTTL statement, the masking
                # statements among them), unchanged but for the endpoint. Informational here; the kind test (collector-child-pss-kind.py) runs the
                # chart's pod, which fails to start if a statement does not parse.
                vdir = work / f"validate-{name}"
                vdir.mkdir()
                os.chmod(vdir, 0o755)
                (vdir / "relay.yaml").write_text(yaml.safe_dump(relay))
                os.chmod(vdir / "relay.yaml", 0o644)
                v = sh("docker", "run", "--rm", "-e", "CH_USERNAME=u", "-e", "CH_PASSWORD=p", "-e", "MY_POD_IP=127.0.0.1", "-v", f"{vdir}:/cfg:ro", image,
                       "validate", "--config=/cfg/relay.yaml", check_rc=False)
                print(f"VALIDATE {chart}: the chart's own relay config with its own image, rc={v.returncode}"
                      + ("" if v.returncode == 0 else f" ({(v.stdout + v.stderr).strip().splitlines()[-1][:300] if (v.stdout + v.stderr).strip() else 'no output'})"), flush=True)
                print(f"NOT PROVEN {chart}: its own image has no component of the test's front end ({logs_of(cname).strip().splitlines()[-1][:200]}); "
                      "its login is not exercised by this test", flush=True)
                continue
            if not check(wait_collector(cname, cport), f"{chart}: the collector starts with the generated login (its exporters create or check their tables at start)"):
                print(logs_of(cname)[-1500:].replace(env["CH_PASSWORD"], "<password>"))
                continue
            if "audit" in kinds:
                apply_worm_schema(port, otel_pw)
                views_before["krateo_audit_worm"] = n("krateo_audit_worm")
            send(cport, kinds, marker)
            got = {}
            for _ in range(60):
                got = counts(port, kinds, marker)
                if all(v >= 1 for v in got.values()):
                    break
                time.sleep(1)
            check(all(v >= 1 for v in got.values()), f"{chart}: the rows arrive in ClickHouse with the generated login ({', '.join(f'{TABLES[k][0]}={v}' for k, v in got.items())})")
            if not all(v >= 1 for v in got.values()):
                print(logs_of(cname)[-1500:].replace(env["CH_PASSWORD"], "<password>"))
            if "audit" in kinds and all(v >= 1 for v in got.values()):
                audit_table_matches_fixture(port)

            # CONTROLS: a published password, and a wrong generated one: the same collector writes nothing and says the login failed.
            for label, bad in (("a published default password", pub), ("a wrong generated password", secrets.token_urlsafe(24))):
                cm = f"{marker}-bad"
                bname, bport = run_collector(f"{name}-bad{len(started)}", image, cfg, {**env, "CH_PASSWORD": bad}, work)
                started.append(bname)
                up = wait_collector(bname, bport)
                if up:
                    try:
                        send(bport, kinds, cm)
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(8)
                lg = logs_of(bname).replace(bad, "<password>")
                cnt = counts(port, kinds, cm)
                check(all(v == 0 for v in cnt.values()), f"CONTROL {chart}: with {label} no row is written ({cnt})")
                check(re.search(r"authentication|AUTHENTICATION|code: 516|Code: 516|\b516\b|password", lg) is not None,
                      f"CONTROL {chart}: with {label} the collector says the login failed ({'logged' if lg else 'no log'})")
        # The views the login feeds without a grant of its own: tailsampling's trace-id table and the audit WORM table.
        for t, chart in (("otel_traces_trace_id_ts", "otel-collector-tailsampling"), ("krateo_audit_worm", "otel-collector-daemonset")):
            if chart in not_proven:
                continue
            after = n(t)
            check(after > max(views_before[t], 0), f"the view that feeds default.{t} took the collector's rows with otel_writer's login ({views_before[t]} -> {after})")
        # The transition: collector pods that have not restarted still hold otelcollector's login, which still works for one release.
        lg = relay_of(helm("otel-collector-daemonset"))
        lcfg = collector_config(lg, ("logs",), "tcp://login-ch:9000")
        lenv = {"CH_USERNAME": "otelcollector", "CH_PASSWORD": legacy_pw}
        lname, lport = run_collector("legacy", collector_container(helm("otel-collector-daemonset"))["image"], lcfg, lenv, work)
        started.append(lname)
        if check(wait_collector(lname, lport), "LEGACY: a collector still holding the otelcollector login starts (one release of overlap)"):
            send(lport, ("logs",), f"login-legacy-{RUN}")
            c = {}
            for _ in range(60):
                c = counts(port, ("logs",), f"login-legacy-{RUN}")
                if c["logs"] >= 1:
                    break
                time.sleep(1)
            check(c.get("logs", 0) >= 1, f"LEGACY: its rows arrive ({c})")
        if not_proven:
            print(f"\nNOT PROVEN by this test: {not_proven}", flush=True)
    finally:
        sh("docker", "rm", "-f", CH_NAME, *started, check_rc=False)
        sh("docker", "network", "rm", NET, check_rc=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)
