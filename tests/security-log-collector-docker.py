#!/usr/bin/env python3
"""The security logs of otel-collector-daemonset (config.securityLogs, docs/security-log-table.md), end to end: the chart's rendered config in the pinned collector
image, the schema and the logins of krateo-observability on the pinned ClickHouse, and the log of a real Keycloak. Only made-up data.

The collector runs the rendered pipelines logs, logs/gateway, logs/audit and logs/security-*, less the steps that ask the Kubernetes API server.

  class      an administrator, a person, an agent for each, an API key, [], a broken list, a group with a comma, a refusal and more. CONTROL: one clause taken out.
  fields     a marker in every field that is left out, for each source: none reaches the table or the queue file. The permitted ones arrive, addresses as networks.
             CONTROL: the markers are in otel_logs, so the test sees them.
  keycloak   sign-ins on a real Keycloak with a quote, a backslash and U+0085 in the name; a made-up line of the level TRACE. CONTROL: a reader that ignores the backslash.
  masks      texts of ordinary lines with a quote, an apostrophe, "=", ":" or a bracket before a value: none of the values is stored. A refused sign-in whose typed name
             holds a text of excludeText is stored. CONTROL: with pairs of quotes masked and without the exception the values are stored and the sign-in is not.
  outage     ClickHouse away for SECURITY_LOG_OUTAGE seconds (120): every row is there afterwards, doubles are counted. Then the same with the collector killed in between,
             the queue on disk: what is missing came in the seconds before the kill. CONTROL: in memory rows of both ways are missing.
  restart    ClickHouse restarts while lines come in, with the collector's own counters stored: every line arrives and sre-collector-losing-data stays off.
             CONTROL: an exporter that gives every failed attempt back to the reader sets it off.
  damaged    damaged files in the queue folders: the audit collector with its queue on disk starts and stores rows, because the security queue is not among its files.
             CONTROL: with the security queue there it does not start. The node agent with queue.onDisk does not start on a file without a valid header, and does when the
             file is removed; other damages are printed.
  stop       only the security table refuses, 150 lines wait, an audit record was just accepted: the collector stops by itself within its time and the record is stored.
             With the queue on disk the lines arrive after the next start. CONTROL: with the step that joins lines the stop ends in a kill.
  refused    the security table refuses every insert and the queue is full: otel_logs and krateo_audit get every row once, no sender is refused. The files' rows
             arrive when the table is back. CONTROL: without the forwarding step the sender is refused.
             The table missing at the start: the same, and the rows arrive when it is made.
  rights     a wrong password of the security login, and none at all: the same. The writer cannot read.
  size       bytes per row on disk over SECURITY_LOG_ROWS generated gateway rows (1000000), printed.

Run: python3 tests/security-log-collector-docker.py [repo-root]     ONLY=class,fields,... runs some. Needs docker, helm, PyYAML.
Exit 0 = every check passed, 1 = at least one did not."""
import copy
import hashlib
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
import urllib.parse
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import ottl_text  # noqa: E402
from collector_shapes import collector_docs, relays  # noqa: E402
from free_ports import free_port  # noqa: E402

FIXTURE = "tests/fixtures/security-logs-values.yaml"
TABLE = "krateo_security.krateo_security_logs"
KEYCLOAK = os.environ.get("KEYCLOAK_IMAGE", "quay.io/keycloak/keycloak:26.8.3")
OUTAGE = int(os.environ.get("SECURITY_LOG_OUTAGE", "120"))
ROWS = int(os.environ.get("SECURITY_LOG_ROWS", "1000000"))
SOURCES = [{"name": "gateway", "maxSilenceMinutes": 60, "otelLogs": {"scopeNames": ["request", "agentgateway.access"]}},
           {"name": "sign-in", "maxSilenceMinutes": 60, "otelLogs": {"namespace": "ns-login", "container": "login"}},
           {"name": "identity", "maxSilenceMinutes": 60, "otelLogs": {"namespace": "ns-identity", "container": "identity", "excludeText": ["full-scope-allowed"]}}]
MARK = "MARKER"
EXACT = re.compile(r"(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?!/)(?![0-9.])")
PARTS = ("class", "fields", "masks", "keycloak", "outage", "restart", "damaged", "stop", "refused", "rights", "size")
GATEWAY_KEYS = {"krateo.security.source", "krateo.security.class", "user", "principal", "subject_principal", "act", "tenant", "tenant_uid", "owner", "team", "groups", "src.addr", "client.address",
                "raw_peer_address", "source_xff", "http.status", "http.response.status_code", "http.method", "http.request.method", "http.path", "url.path", "path", "http.host", "server.address",
                "backend_host", "route", "agent", "tool", "mcp.method.name", "mcp.session.id", "mcp.resource.uri", "external_denied", "guardrail", "escalation", "reason", "mcp.error.code", "error",
                "user_agent"}
FAILS = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return ok


def sh(*cmd, ok=True, env=None):
    """env: variables for this call only. `docker run -e NAME` takes the value from there, so a made-up password is in no file and no argument."""
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**os.environ, **env} if env else None)
    if ok and r.returncode:
        raise SystemExit(f"{' '.join(cmd[:4])} failed: {r.stderr[-800:]}")
    return r


def until(fn, limit, step=1.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(step)
    return bool(fn())


# ------------------------------------------------------------------------------------------- the collector and the store --
def config(root, *sets, audit=(), counters=False):
    """(image, the rendered config with the pipelines of the logs, its statements in the short form). audit: values for the audit collector, whose config it is then.
    counters: the collector's own count of records that were not delivered is stored too, every 5 s."""
    docs = collector_docs(root, "otel-collector-daemonset", ["-f", FIXTURE, *[x for s in sets for x in ("--set", f"opentelemetry-collector.config.securityLogs.{s}")],
                                                             *[x for s in audit for x in ("--set", f"auditCollector.{s}")]])
    cfg = next(c for n, c in relays(docs).items() if n.endswith("-audit" if audit else "-agent"))
    pl = {n: p for n, p in cfg["service"]["pipelines"].items() if n in ("logs", "logs/gateway", "logs/audit", *(("metrics/self-loss", "metrics/self-queue") if counters else ()))
          or n.startswith("logs/security-")}
    for p in pl.values():
        p["processors"] = [x for x in p["processors"] if x != "k8sattributes" and not x.startswith("transform/identity-")]
    used = {x for p in pl.values() for k in ("receivers", "processors", "exporters") for x in p[k]}
    for part in ("receivers", "processors", "exporters", "connectors"):
        cfg[part] = {n: v for n, v in (cfg.get(part) or {}).items() if n in used}
    cfg["service"] = {"extensions": cfg["service"]["extensions"], "pipelines": pl, "telemetry": cfg["service"]["telemetry"] if counters else {"metrics": {"level": "none"}}}
    for x in cfg["service"]["telemetry"]["metrics"].get("readers") or []:
        if "periodic" in x:
            x["periodic"]["interval"] = 5000
    image = next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]["containers"][0]["image"]
    return image, cfg


class Rig:
    def __init__(self, root):
        import importlib.util
        mods = {}
        for n in ("billing-views-docker", "security-log-table-docker"):
            spec = importlib.util.spec_from_file_location(n.replace("-", "_"), str(root / "tests" / f"{n}.py"))
            mods[n] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mods[n])
        self.B = B = mods["billing-views-docker"]
        docs = mods["security-log-table-docker"].render(B, root, sources=SOURCES)
        self.net, self.work, self.col, self.n = "seclog-" + uuid.uuid4().hex[:8], pathlib.Path(tempfile.mkdtemp(prefix="seclog-")), None, 0
        os.chmod(self.work, 0o755)
        self.image, _ = config(root)
        for d in ("pods", "state"):
            (self.work / d).mkdir()
            os.chmod(self.work / d, 0o777)
        sh("docker", "network", "create", self.net)
        self.srv, self.files = B.start(next(d for d in docs if d["kind"] == "ClickHouseCluster"))
        host = re.search(r"//([^:]+):", config(root)[1]["exporters"]["clickhouse"]["endpoint"]).group(1)
        sh("docker", "network", "connect", "--alias", host, self.net, self.srv.name)   # the rendered endpoint is used as it is
        if not self.srv.ready():
            raise SystemExit("ClickHouse did not start")
        self.srv.load_schema(B.schema_cm(docs))
        rc, log = self.srv.apply()
        if rc or self.srv.s(f"EXISTS TABLE {TABLE}") != "1":
            raise SystemExit(f"the schema was not applied (rc {rc}): {log[-1500:]}")

    def start(self, cfg, wait=60, password=None):
        """Starts a collector on the state folder there is. password: another one for the security login, False = the variable is not set. -> did it come up"""
        self.stop()
        self.n += 1
        self.col, self.port = f"{self.net}-c{self.n}", free_port()
        (self.work / "otel.yaml").write_text(ottl_text.dump(cfg))
        os.chmod(self.work / "otel.yaml", 0o644)
        env = {"MY_POD_IP": "0.0.0.0", "K8S_NODE_NAME": "node-1", "OTEL_K8S_NODE_NAME": "node-1", "CH_USERNAME": "otel_writer", "CH_PASSWORD": self.srv.pws["otel_writer"],
               "CH_SECURITY_PASSWORD": password or self.srv.pws["security_writer"], "GOMEMLIMIT": "409MiB",
               "OTEL_K8S_NAMESPACE": "krateo-system", "OTEL_K8S_POD_NAME": "agent-1", "OTEL_K8S_NODE_IP": "192.0.2.1", "OTEL_K8S_POD_IP": "192.0.2.2"}
        if password is False:
            del env["CH_SECURITY_PASSWORD"]
        names = [x for k in env for x in ("-e", k)]
        sh("docker", "run", "-d", "--name", self.col, "--network", self.net, "--user", "0:0", "--read-only", "--memory", "512m", "-p", f"127.0.0.1:{self.port}:4318", *names,
           "-v", f"{self.work / 'otel.yaml'}:/cfg/otel.yaml:ro", "-v", f"{self.work / 'pods'}:/var/log/pods:ro", "-v", f"{self.work / 'state'}:/var/lib/otelcol", self.image, "--config=/cfg/otel.yaml", env=env)

        def up():
            return "Everything is ready" in self.log() or sh("docker", "inspect", "-f", "{{.State.Running}}", self.col).stdout.strip() != "true"
        until(up, wait)
        time.sleep(2)   # the reader's first look at the folder is over: a file that appears later is read from its start
        return "Everything is ready" in self.log()

    def log(self):
        r = sh("docker", "logs", self.col, ok=False)
        return r.stdout + r.stderr

    def stop(self, kill=False):
        if self.col:
            sh("docker", *(("kill",) if kill else ("stop", "-t", "30")), self.col, ok=False)
            sh("docker", "rm", "-f", self.col, ok=False)
            self.col = None

    def shell(self, script):
        """Runs a script as root over the state folder (/s): the files there belong to the collector's user."""
        return sh("docker", "run", "--rm", "--user", "0:0", "--entrypoint", "sh", "-v", f"{self.work / 'state'}:/s", self.B.IMAGE, "-c", script, ok=False)

    def post(self, records, scope="request", resource=None):
        """-> the HTTP status of one OTLP request"""
        val = lambda v: {"intValue": str(v)} if isinstance(v, int) else {"arrayValue": {"values": [val(x) for x in v]}} if isinstance(v, list) else {"stringValue": v}
        ats = lambda d: [{"key": k, "value": val(v)} for k, v in d.items()]
        now = time.time_ns()
        body = {"resourceLogs": [{"resource": {"attributes": ats(resource or {"service.name": "agentgateway"})}, "scopeLogs": [{"scope": {"name": scope}, "logRecords": [
            {"timeUnixNano": str(now), "observedTimeUnixNano": str(now), "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": text}, "attributes": ats(a)} for text, a in records]}]}]}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/logs", data=json.dumps(body).encode(), headers={"content-type": "application/json"}, method="POST")
        try:
            return urllib.request.urlopen(req, timeout=30).status
        except urllib.error.HTTPError as e:
            return e.code
        except (urllib.error.URLError, OSError) as e:
            return f"none ({type(e).__name__})"

    def write(self, source, pod, lines):
        """The lines of a container as containerd writes them, in the log file of a pod."""
        ns, c = {"sign-in": ("ns-login", "login"), "identity": ("ns-identity", "identity")}[source]
        d = self.work / "pods" / f"{ns}_{pod}_11111111-1111-1111-1111-111111111111" / c
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "0.log", "a", encoding="utf-8", newline="\n") as f:
            for x in lines:
                self.n += 1
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.{self.n:09d}Z stdout F {x}\n")

    def write_raw(self, source, pod, text):
        """A line that is not in the format of a container's log."""
        self.write(source, pod, [])
        ns, c = {"sign-in": ("ns-login", "login"), "identity": ("ns-identity", "identity")}[source]
        with open(self.work / "pods" / f"{ns}_{pod}_11111111-1111-1111-1111-111111111111" / c / "0.log", "a", encoding="utf-8") as f:
            f.write(text + "\n")

    def rows(self, where, table=TABLE):
        computed = ", Source, Class" if table == TABLE else ""   # MATERIALIZED columns: `*` leaves them out
        out = self.srv.s(f"SELECT *{computed} FROM {table} WHERE {where} ORDER BY Timestamp FORMAT JSONEachRow")
        return [json.loads(x) for x in out.split("\n") if x.startswith("{")]

    def count(self, where, table=TABLE, what="count()"):
        n = self.srv.s(f"SELECT {what} FROM {table} WHERE {where}")
        return int(n) if n.isdigit() else -1

    def close(self):
        self.stop()
        sh("docker", "rm", "-f", self.srv.name, ok=False)
        sh("docker", "network", "rm", self.net, ok=False)
        self.shell("rm -rf /s/* /s/.[!.]*")
        shutil.rmtree(self.work, ignore_errors=True)
        for p in self.files[1:]:
            pathlib.Path(p).unlink(missing_ok=True)


def gateway_row(i, **more):
    return "", {"gateway": "krateo-system/edge", "route": "krateo-system/llm", "protocol": "http", "http.method": "GET", "http.status": 200, "tool": i, "user": "ann", "principal": "human",
                "groups": '["dev"]', "src.addr": "203.0.113.7:4444", **more}


TOOL = "LogAttributes['tool']"


# ------------------------------------------------------------------------------------------------------------ the parts --
PEOPLE = {  # case: (what differs from a person's successful call, the class)
    "person": ({}, "B"), "no-groups-at-all": ({"groups": "[]"}, "B"), "group-with-comma": ({"groups": '["dev,platform-admins"]'}, "B"), "groups-as-list": ({"groups": ["dev", "ops"]}, "B"),
    "agent-for-person": ({"principal": "agent", "act": "agent-x", "subject_principal": "human"}, "B"), "reason-upstream": ({"reason": "Upstream"}, "B"), "guardrail-null": ({"guardrail": "null"}, "B"),
    "redirect": ({"http.status": 302}, "B"), "admin": ({"groups": '["dev", "platform-admins"]'}, "A"), "admin-capitals": ({"groups": '["Platform-ADMINS"]'}, "A"),
    "admin-slash": ({"groups": '["/operators"]'}, "A"), "admin-escaped": ({"groups": '["platform\\u002dadmins"]'}, "A"), "admin-as-list": ({"groups": ["platform-admins"]}, "A"),
    "admin-escaped-capital": ({"groups": '["\\u0050latform-admins"]'}, "A"),
    "agent-for-admin": ({"principal": "agent", "act": "agent-x", "subject_principal": "human", "groups": '["platform-admins"]'}, "A"), "broken-list": ({"groups": '["dev"'}, "A"),
    "groups-as-text": ({"groups": "dev"}, "A"), "groups-missing": ({"groups": None}, "A"), "numbers": ({"groups": "[1]"}, "A"), "api-key": ({"user": "", "principal": "api-key", "groups": None}, "A"),
    "service": ({"principal": "service"}, "A"), "agent-for-service": ({"principal": "agent", "act": "agent-x", "subject_principal": "service"}, "A"), "refused": ({"http.status": 403}, "A"),
    "not-signed-in": ({"http.status": 401, "user": "", "reason": "JwtAuth"}, "A"), "not-found": ({"http.status": 404}, "A"), "no-status": ({"http.status": None}, "A"), "guardrail": ({"guardrail": "pii"}, "A"),
    "external": ({"external_denied": "true"}, "A"), "escalation": ({"escalation": "owner"}, "A"), "error": ({"error": "x"}, "A"), "reason": ({"reason": "NotFound"}, "A"), "mcp-error": ({"mcp.error.code": "-32600"}, "A"),
    "claims-class-b": ({"http.status": 403, "krateo.security.class": "B"}, "A")}


def classes(rig, tag):
    """Sends every case. -> {case: class}"""
    recs = [gateway_row(f"{tag}-{k}", **more) for k, (more, _) in PEOPLE.items()]
    st = rig.post([(t, {k: v for k, v in a.items() if v is not None}) for t, a in recs])
    new = {k: v for k, v in gateway_row(f"{tag}-new-names")[1].items() if k not in ("http.method", "http.status", "src.addr")}
    st2 = rig.post([("", {**new, "http.request.method": "GET", "http.response.status_code": 200, "client.address": "203.0.113.7"})], scope="agentgateway.access")
    want = len(PEOPLE) + 1
    until(lambda: rig.count(f"startsWith({TOOL}, '{tag}-')") >= want, 60)
    got = {r["LogAttributes"]["tool"][len(tag) + 1:]: r["Class"] for r in rig.rows(f"startsWith({TOOL}, '{tag}-')")}
    return got if (st, st2) == (200, 200) else {"status": f"{st} {st2}"}


def part_class(rig, root):
    image, cfg = config(root)
    check(rig.start(cfg), "the collector starts with the rendered config")
    got, want = classes(rig, "class"), {**{k: c for k, (_, c) in PEOPLE.items()}, "new-names": "B"}
    wrong = {k: (got.get(k), want[k]) for k in want if got.get(k) != want[k]}
    check(not wrong and len(got) == len(want), f"class: {len(want)} cases have their class (got, wanted: {wrong})")
    bad = copy.deepcopy(cfg)
    st = bad["processors"]["transform/security-gateway"]["log_statements"][0]["statements"]
    i = next(i for i, s in enumerate(st) if '"B") where' in s)
    st[i] = st[i].replace(' and not ContainsValue(cache["groups"], "platform-admins")', "")
    check(st != cfg["processors"]["transform/security-gateway"]["log_statements"][0]["statements"] and rig.start(bad), "class: (control) the collector starts without one clause of the rule")
    got = classes(rig, "class-control")
    wrong = sorted(k for k in want if got.get(k) != want[k])
    check(wrong == ["admin", "admin-as-list", "admin-capitals", "agent-for-admin"], f"class: CONTROL: without it the administrators' calls are ordinary ({wrong})")
    bad = copy.deepcopy(cfg)
    st = bad["processors"]["transform/security-gateway"]["log_statements"][0]["statements"]
    i = next(i for i, s in enumerate(st) if "ParseJSON" in s)
    st[i] = st[i].replace("[\\\\x22\\\\x5c/bfnrt]", "[\\\\x22\\\\x5c/bfnrtu]")
    check(st[i] != cfg["processors"]["transform/security-gateway"]["log_statements"][0]["statements"][i] and rig.start(bad), "class: (control) the collector starts with a rule that reads a list with \\u escapes")
    got = classes(rig, "class-escape")
    wrong = sorted(k for k in want if got.get(k) != want[k])
    check(wrong == ["admin-escaped-capital"], f"class: CONTROL: with it an administrator whose group is written with an escaped capital is ordinary ({wrong})")


def part_fields(rig, root):
    _, cfg = config(root, "queue.onDisk=true")
    check(rig.start(cfg), "the collector starts with the queue on disk")
    m = lambda x: f"{MARK}-{x}"
    dropped = {k: m(k) for k in ("guardrail_detail", "jwt.sub", "baggage_session", "duration", "gen_ai.request.model", "gen_ai.prompt", "gen_ai.completion", "toolCalls", "authorization", "made_up", "url.query")}
    ok_row = gateway_row("fields-ok", **dropped, **{"http.path": f"/a/b?token={m('query')}", "user_agent": "u" * 3000 + m("agent"), "groups": f'["{m("group")}"]', "mcp.resource.uri": m("resource"),
                                                    "team": "t1", "tenant": "acme", "backend_host": "b.svc:80", "http.host": "gw.example", "mcp.session.id": "s-1", "agent": "ns/helper",
                                                    "source_xff": "198.51.100.9, 2001:db8:1:2::5,10.1.2.3", "raw_peer_address": "[2001:db8:77:1::1]:443"})
    no_row = gateway_row("fields-refused", **{"http.status": 403, "reason": "Authorization", "error": m("error") + "x" * 40, "mcp.resource.uri": f"file:///x?k={m('resource-query')}"})
    status = rig.post([(m("gateway-body"), ok_row[1]), (m("gateway-body"), no_row[1])], resource={"service.name": "agentgateway", "made.up": m("resource-attribute")})
    rig.write("sign-in", "fields", [
        json.dumps({"level": "warn", "message": "refused", "strategy": "oidc", "refusal": "no_group", "code": 403, "name": "my-config", "session.id": m("sign-in-session"), "error": m("error"), "err": m("err"), "reason": m("reason"), "user": m("user"), "token": m("token"), "deep": {"a": m("deep")}}),
        json.dumps({"level": "error", "message": "bad name", "name": f"{m('name')} x"}), json.dumps({"level": "error", "message": {"a": m("object")}, "code": {"a": m("object")}}), f"not json {m('line')}", '{"level":"info","message":"' + m("cut")])
    head = "2026-12-27 10:11:12,345 "
    rig.write("identity", "fields", [
        head + f'WARN  [org.keycloak.events] (executor-thread-1) type="LOGIN_ERROR", realmId="{m("realm-id")}", realmName="r", clientId="c", userId="u-1", sessionId="{m("session")}", ipAddress="203.0.113.9", error="invalid_user_credentials", '
               f'auth_method="openid-connect", redirect_uri="https://app.example/cb?code={m("code")}", code_id="{m("code-id")}", username="ann"',
        head + f'WARN  [org.keycloak.events] (executor-thread-1) type="LOGIN_ERROR", realmName="r", clientId="c", userId="null", ipAddress="2001:db8:5:6::1", error="user_not_found", username="{m("typed-password")}"',
        head + f'TRACE [org.keycloak.events] (executor-thread-1) type="LOGIN_ERROR", realmName="r", clientId="c", userId="u-1", ipAddress="203.0.113.9", error="trace_line", username="ann", requestUri="https://kc/x?q={m("uri")}", cookies=[KEYCLOAK_SESSION={m("cookie")}]',
        head + f'ERROR [org.keycloak.services] (executor-thread-1) Uncaught error for "{m("quoted")}" from 203.0.113.8 at https://x.example/p?t={m("other-query")}', f"\tat org.example.{m('stack')}(X.java:1)", f"  Caused by: {m('caused')}",
        head + f"INFO  [org.keycloak.services] (main) started {m('info')}", head + f"WARN  [org.keycloak.x] (main) full-scope-allowed {m('left-out')}", f"no header {m('no-header')}"])
    rig.write_raw("identity", "fields", f"not the format of a container's log {m('raw-line')}")
    ok = until(lambda: rig.count("ResourceAttributes['k8s.pod.name'] = 'fields'") >= 13 and rig.count(f"startsWith({TOOL}, 'fields-')") >= 2, 60)
    rows = rig.rows(f"ResourceAttributes['k8s.pod.name'] = 'fields' OR startsWith({TOOL}, 'fields-')")
    check(ok and status == 200, f"fields: {len(rows)} rows of the three sources are stored")
    until(lambda: rig.count("Source = ''") >= 1, 30)
    raw = rig.rows("Source = ''")
    check(raw and all(r["Body"] == "text dropped" and set(r["LogAttributes"]) <= {"krateo.security.class"} for r in raw), f"fields: a line that cannot be read has no text and no path ({[(r['Body'], r['LogAttributes']) for r in raw][:2]})")
    everything = rig.srv.s(f"SELECT * FROM {TABLE} FORMAT JSONEachRow")
    check(MARK not in everything and MARK.lower() not in everything.lower(), "fields: no marker is in the table " + str(sorted(set(re.findall(MARK + r"-[a-z-]+", everything, re.I)))[:20]))
    exact = [x for x in EXACT.findall(everything) if not x.endswith(".0")]
    check(not exact and "2001:db8:1:2" not in everything and "2001:db8:5:6" not in everything, f"fields: no exact address is in the table ({exact[:5]})")
    plain = rig.srv.s("SELECT * FROM default.otel_logs FORMAT JSONEachRow")
    seen = set(re.findall(MARK + r"-[a-z-]+", plain))
    check(len(seen) > 15, f"fields: CONTROL: {len(seen)} markers are in otel_logs, where they belong to the ordinary log")

    g = {r["LogAttributes"]["tool"]: r for r in rows if r["Source"] == "gateway"}
    a, b = (g.get(k, {"LogAttributes": {}, "Body": "?"}) for k in ("fields-ok", "fields-refused"))
    la = a["LogAttributes"]
    check(set(la) <= GATEWAY_KEYS and la.get("http.path") == "/a/b" and la.get("user") == "ann" and la.get("team") == "t1" and len(la.get("user_agent", "")) in range(1, 201) and a["Body"] == "" and "groups" not in la and "mcp.resource.uri" not in la,
          f"fields: the gateway's row holds permitted fields only ({json.dumps(la)[:900]})")
    check(la.get("source_xff", "").replace(" ", "") == "198.51.100.0/24,2001:db8:1::/48,10.1.2.0/24" and la.get("raw_peer_address") == "2001:db8:77::/48" and la.get("src.addr") == "203.0.113.0/24",
          f"fields: addresses are networks ({la.get('source_xff')}, {la.get('raw_peer_address')}, {la.get('src.addr')})")
    check(re.fullmatch(r"sha256:[0-9a-f]{16}", la.get("mcp.session.id", "")), f"fields: the session is a fingerprint ({la.get('mcp.session.id')})")
    lb = b["LogAttributes"]
    check(re.fullmatch(r"text dropped \(\d+ characters\)", lb.get("error", "")) and lb.get("groups") == '["dev"]' and lb.get("mcp.resource.uri") == "file:///x", f"fields: the refused row: a length for the error, the groups, no query ({json.dumps(lb)[:600]})")
    s = [r for r in rows if r["Source"] == "sign-in"]
    r0 = next((r for r in s if r["Body"] == "refused"), {"LogAttributes": {}})
    check(r0["LogAttributes"].get("strategy") == "oidc" and r0["LogAttributes"].get("code") == "403" and r0["LogAttributes"].get("name") == "my-config" and r0.get("SeverityText") == "WARN"
          and all(str(r0["LogAttributes"].get(k)).startswith("text dropped (") for k in ("error", "err", "reason")), f"fields: authn's line ({json.dumps(r0)[:700]})")
    want = "sha256:" + hashlib.sha256(m("sign-in-session").encode()).hexdigest()[:16]
    check(r0["LogAttributes"].get("session.id") == want and m("sign-in-session") in plain, f"fields: authn's session id is a fingerprint, and otel_logs has it whole ({r0['LogAttributes'].get('session.id')})")
    check(all("session.id" not in r["LogAttributes"] for r in s if r is not r0), "fields: a line of authn without a session id has no fingerprint either")
    check(len(s) == 5 and all(r["Class"] == "A" for r in s) and sum(r["Body"].startswith("text dropped (") for r in s) == 3, f"fields: authn: five lines, three without a readable text ({[r['Body'] for r in s]})")
    k = [r for r in rows if r["Source"] == "identity"]
    by = {r["LogAttributes"].get("error"): r["LogAttributes"] for r in k}
    e = by.get("invalid_user_credentials", {})
    check(e.get("username") == "ann" and e.get("redirect_uri") == "app.example" and e.get("ipAddress") == "203.0.113.0/24" and e.get("type") == "LOGIN_ERROR", f"fields: an event of Keycloak ({e})")
    check(by.get("user_not_found", {}).get("username") == "(unknown account)" and by.get("user_not_found", {}).get("ipAddress") == "2001:db8:5::/48", f"fields: the name that nobody has is not stored ({by.get('user_not_found')})")
    check("trace_line" in by and set(by["trace_line"]) <= {"krateo.security.source", "krateo.security.class", "logger", "type", "error", "realmName", "clientId", "userId", "username", "ipAddress"}, f"fields: the line of the level TRACE ({by.get('trace_line')})")
    txt = [r["Body"] for r in k]
    check(any(t == "Uncaught error for (value)" for t in txt) and not any("full-scope" in t for t in txt), f"fields: an ordinary error keeps its first line up to the value, the listed text is left out ({txt})")
    # the queue file: with ClickHouse away the rows are in it
    sh("docker", "stop", rig.srv.name)
    st = rig.post([(m("queue-body"), {**gateway_row("queue-ok", **dropped)[1], "user": "queue-user"})])
    time.sleep(12)
    found = lambda text: rig.shell(f"grep -rla {text} /s/security-queue | wc -l").stdout.strip()
    there, marker = found("queue-user"), found(MARK)
    check(st == 200 and there not in ("", "0") and marker == "0", f"fields: the queue file holds the row ({there} file) and no marker ({marker})")
    sh("docker", "start", rig.srv.name)
    check(rig.srv.ready() and until(lambda: rig.count(f"{TOOL} = 'queue-ok'") == 1, 90), "fields: the row arrives when ClickHouse is back")
    # the session id, when the step that makes the fingerprint is not there
    bare = copy.deepcopy(cfg)
    n = 0
    for g in bare["processors"]["transform"]["log_statements"]:
        n += sum('"sha256:"' in s for s in g["statements"])
        g["statements"] = [s for s in g["statements"] if '"sha256:"' not in s]
    bare["processors"]["transform"]["log_statements"] = [g for g in bare["processors"]["transform"]["log_statements"] if g["statements"]]
    check(n >= 1 and rig.start(bare) and rig.post([gateway_row("fields-session", **{"mcp.session.id": m("session-id")})]) == 200, f"fields: a collector without the step that makes the fingerprint ({n} taken out)")
    until(lambda: rig.count(f"{TOOL} = 'fields-session'") == 1 and rig.count(f"{TOOL} = 'fields-session'", "default.otel_logs") == 1, 60)
    got, plain = (rig.rows(f"{TOOL} = 'fields-session'", x) for x in (TABLE, "default.otel_logs"))
    check(len(got) == 1 and "mcp.session.id" not in got[0]["LogAttributes"], f"fields: a session id that is no fingerprint is not stored ({[r['LogAttributes'] for r in got]})")
    check(len(plain) == 1 and MARK in plain[0]["LogAttributes"].get("mcp.session.id", ""), "fields: CONTROL: it arrived, otel_logs has it")


MASKS = {  # the text of an ordinary line: (what must not be stored, how the stored text begins)
    "Couldn't find user 'bob.smith' in realm": ("bob", "Couldn(value)"), "Can't authenticate 'S3cretTyped'": ("S3cretTyped", "Can(value)"), 'Value "x"typedsecret" refused': ("typedsecret", "Value (value)"),
    "No such user 'bob' of O'Brien": ("Brien", "No such user (value)"), "LDAP bind failed for uid=bob,ou=people": ("bob", "LDAP bind failed for uid(value)"), "Unknown user: bob": ("bob", "Unknown user(value)"),
    "No account [bob]": ("bob", "No account (value)"), "No account \u201cbob\u201d": ("bob", "No account (value)"), "No account (bob)": ("bob", "No account (value)"), "No account `bob`": ("bob", "No account (value)"),
    "Plain words stay from 203.0.113.8": ("203.0.113.8", "Plain words stay from (address)")}
PAIRS = [r'replace_pattern(cache["text"], "\\x22(?:[^\\x22\\x5c]|\\x5c.)*(?:\\x22|$)", "(value)") where cache["text"] != nil',
         r'replace_pattern(cache["text"], "\\x27[^\\x27]*(?:\\x27|$)", "(value)") where cache["text"] != nil']


def part_masks(rig, root):
    _, cfg = config(root)
    head = "2026-12-27 10:11:12,345 WARN  "
    lines = [f"{head}[org.keycloak.x] (main) {x}" for x in MASKS] + [
        f'{head}[org.keycloak.events] (executor-thread-1) type="LOGIN_ERROR", realmName="r", clientId="c", userId="null", ipAddress="203.0.113.9", error="typed_text", username="x full-scope-allowed"',
        f"{head}[org.keycloak.x] (main) full-scope-allowed again and again"]

    def stored(pod, want):
        rig.write("identity", pod, lines)
        until(lambda: rig.count(f"ResourceAttributes['k8s.pod.name'] = '{pod}'") >= want, 60)
        time.sleep(3)
        rows = rig.rows(f"ResourceAttributes['k8s.pod.name'] = '{pod}'")
        return [r["Body"] for r in rows if r["LogAttributes"].get("logger") != "org.keycloak.events"], [r["LogAttributes"] for r in rows if r["LogAttributes"].get("logger") == "org.keycloak.events"]
    check(rig.start(cfg), "masks: the collector starts")
    txt, events = stored("masks", len(MASKS) + 1)
    left = [b for b in txt for secret, _ in MASKS.values() if secret in b]
    check(len(txt) == len(MASKS) and not left and sorted(txt) == sorted(b for _, b in MASKS.values()), f"masks: {len(MASKS)} lines are stored without their values ({left or txt})")
    check(len(events) == 1 and events[0].get("error") == "typed_text" and events[0].get("username") == "(unknown account)", f"masks: the refused sign-in with the listed text as its name is stored, without the name ({events})")
    bad = copy.deepcopy(cfg)
    n = 0
    for g in bad["processors"]["transform/security-files"]["log_statements"]:
        for i, s in enumerate(g["statements"]):
            if "x{2018}" in s:
                g["statements"][i:i + 1] = PAIRS
                n += 1
                break
    for o in bad["receivers"]["filelog/security"]["operators"]:
        if o["type"] == "filter":
            o["expr"] = o["expr"].replace(' and not (body contains "[org.keycloak.events]")', "")
    check(n == 1 and bad["receivers"] != cfg["receivers"] and rig.start(bad), "masks: (control) the collector starts with quotes masked in pairs and without the exception for events")
    txt, events = stored("masks-pairs", len(MASKS))
    left = [secret for secret, _ in MASKS.values() if any(secret in b for b in txt)]
    check({"bob", "S3cretTyped", "typedsecret"} <= set(left) and not events, f"masks: CONTROL: then values are stored ({left}) and the sign-in is not ({len(events)})")


NAMES = {"quote": 'x" error="y', "comma": 'x", error="y', "backslash": "x\\", "both": 'x\\" error="y', "next-line": "x\u0085 error=\"y"}


def part_keycloak(rig, root):
    name, port, pw = rig.net + "-kc", free_port(), secrets.token_urlsafe(18)
    sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8080", "-e", "KC_BOOTSTRAP_ADMIN_USERNAME", "-e", "KC_BOOTSTRAP_ADMIN_PASSWORD", KEYCLOAK, "start-dev",
       env={"KC_BOOTSTRAP_ADMIN_USERNAME": "admin", "KC_BOOTSTRAP_ADMIN_PASSWORD": pw})
    try:
        url = f"http://127.0.0.1:{port}/realms/master"

        def answers():
            try:
                return urllib.request.urlopen(url, timeout=5).status == 200
            except OSError:
                return False
        if not check(until(answers, 240, 3), f"keycloak: {KEYCLOAK} answers"):
            return
        for user in [*NAMES.values(), "admin"]:
            data = urllib.parse.urlencode({"client_id": "admin-cli", "grant_type": "password", "username": user, "password": "wrong"}).encode()
            try:
                urllib.request.urlopen(f"{url}/protocol/openid-connect/token", data=data, timeout=20)
            except urllib.error.HTTPError:
                pass
        time.sleep(3)
        r = subprocess.run(["docker", "logs", name], capture_output=True, stdin=subprocess.DEVNULL)
        lines = [x for x in (r.stdout + r.stderr).decode("utf-8").split("\n") if x]   # not splitlines: it also ends a line at U+0085
    finally:
        sh("docker", "rm", "-f", name, ok=False)
    events = [x for x in lines if "[org.keycloak.events]" in x]
    for x in events[:6]:
        print("     as written: " + ascii(x)[:420])
    check(len(events) == len(NAMES) + 1, f"keycloak: it wrote {len(events)} refused sign-ins")
    _, cfg = config(root)

    def stored(pod):
        rig.write("identity", pod, lines)
        until(lambda: rig.count(f"ResourceAttributes['k8s.pod.name'] = '{pod}' AND LogAttributes['logger'] = 'org.keycloak.events'") >= len(events), 60)
        return rig.rows(f"ResourceAttributes['k8s.pod.name'] = '{pod}' AND LogAttributes['logger'] = 'org.keycloak.events'")
    check(rig.start(cfg), "keycloak: the collector starts")
    rows = stored("kc-real")
    good = lambda r, e: (lambda a: a.get("type") == "LOGIN_ERROR" and a.get("error") == e and a.get("realmName") == "master" and a.get("clientId") == "admin-cli" and a.get("ipAddress", "").endswith(("/24", "/48")))(r["LogAttributes"])
    unknown = [r for r in rows if r["LogAttributes"].get("username") != "admin"]
    check(len(unknown) == len(NAMES) and all(good(r, "user_not_found") and r["LogAttributes"].get("username") == "(unknown account)" for r in unknown),
          f"keycloak: every odd name: the true error and fields, nothing of the name ({[r['LogAttributes'] for r in unknown if not good(r, 'user_not_found')][:3]})")
    known = [r for r in rows if r["LogAttributes"].get("username") == "admin"]
    check(len(known) == 1 and good(known[0], "invalid_user_credentials") and known[0]["LogAttributes"].get("userId"), f"keycloak: a known account keeps its name ({[r['LogAttributes'] for r in known]})")
    bad = copy.deepcopy(cfg)
    careful, careless = r'(?:[^\\x22\\x5c]|\\x5c(?s:.))*', r'[^\\x22]*'
    n = 0
    for g in bad["processors"]["transform/security-files"]["log_statements"]:
        n += sum(careful in s for s in g["statements"])
        g["statements"] = [s.replace(careful, careless) for s in g["statements"]]
    check(n > 5 and rig.start(bad), f"keycloak: (control) the collector starts with a reader that ignores the backslash ({n} statements)")
    rows = stored("kc-careless")
    wrong = [r for r in rows if r["LogAttributes"].get("username") != "admin" and not good(r, "user_not_found")]
    check(rows and wrong, f"keycloak: CONTROL: with it {len(wrong)} of {len(rows)} rows are wrong")


def feed(rig, tag, seconds):
    """One gateway row and one authn line a second. -> ({id: when sent}, {id}) of the accepted ones"""
    sent, lines, t0 = {}, set(), time.monotonic()
    for i in range(seconds):
        if rig.post([gateway_row(f"{tag}-{i}")]) == 200:
            sent[f"{tag}-{i}"] = time.monotonic()
        rig.write("sign-in", tag, [json.dumps({"level": "info", "message": f"{tag}-{i}"})])
        lines.add(f"{tag}-{i}")
        time.sleep(max(0, t0 + i + 1 - time.monotonic()))
    return sent, lines


def arrived(rig, tag, sent, lines, limit=180):
    """-> (the gateway's ids that are missing, the lines that are missing, doubles)"""
    read = lambda col: [x for x in rig.srv.s(f"SELECT {col} FROM {TABLE} WHERE startsWith({col}, '{tag}-')").split("\n") if x]
    until(lambda: set(read(TOOL)) >= set(sent) and set(read("Body")) >= lines, limit, 3)
    g, f = read(TOOL), read("Body")
    return sorted(set(sent) - set(g)), sorted(lines - set(f)), len(g) - len(set(g)) + len(f) - len(set(f))


def part_outage(rig, root):
    _, cfg = config(root)
    check(rig.start(cfg), "outage: the collector starts")
    sh("docker", "stop", rig.srv.name)
    sent, lines = feed(rig, "away", OUTAGE)
    sh("docker", "start", rig.srv.name)
    rig.srv.ready()
    g, f, double = arrived(rig, "away", sent, lines)
    check(len(sent) == OUTAGE and not g and not f, f"outage: ClickHouse away for {OUTAGE} s: {len(sent)} gateway rows and {len(lines)} lines, missing {len(g)} and {len(f)}, doubles {double}")
    for label, sets in (("queue on disk", ["queue.onDisk=true"]), ("queue in memory", [])):
        _, cfg = config(root, *sets)
        tag = "kill-" + label.split()[-1]
        check(rig.start(cfg), f"outage: {label}: the collector starts")
        sh("docker", "stop", rig.srv.name)
        sent, lines = feed(rig, tag, 40)
        killed = time.monotonic()
        rig.stop(kill=True)
        check(rig.start(cfg), f"outage: {label}: it starts again after the kill, ClickHouse still away")
        sh("docker", "start", rig.srv.name)
        rig.srv.ready()
        g, f, double = arrived(rig, tag, sent, lines, 180 if sets else 90)
        if sets:
            old = [x for x in g if killed - sent[x] > 8]
            late = {f"{tag}-{i}" for i in range(32, 40)}
            check(not set(f) - late and not old, f"outage: killed in the outage, {label}: {len(f)} of {len(lines)} lines and {len(g)} of {len(sent)} rows of the gateway are missing, {len(set(f) - late) + len(old)} of them older than 8 s at the kill; doubles {double}")
        else:
            check(len(f) > 20 and len(g) > 20, f"outage: CONTROL: {label}: {len(f)} of {len(lines)} lines and {len(g)} of {len(sent)} rows of the gateway are missing")


def losing_data(root):
    """The `where` of sre-collector-losing-data, as krateo-observability ships it."""
    import yaml
    todo = [yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            if x.get("name") == "sre-collector-losing-data" and x.get("where"):
                return x["where"]
            todo += x.values()
        elif isinstance(x, list):
            todo += x
    raise SystemExit("no alert sre-collector-losing-data in the chart")


def part_restart(rig, root):
    where = losing_data(root)
    _, cfg = config(root, counters=True)
    gives_back = copy.deepcopy(cfg)
    gives_back["exporters"]["clickhouse/security-files"]["retry_on_failure"] = {"enabled": False}
    for tag, c in (("again", cfg), ("back", gives_back)):
        rig.stop()
        rig.srv.s("TRUNCATE TABLE default.otel_metrics_sum")
        rig.srv.s("TRUNCATE TABLE default.otel_metrics_gauge")
        check(rig.start(c), f"restart: {tag}: the collector starts with its own counters")
        sh("docker", "stop", rig.srv.name)
        sent, lines = feed(rig, tag, 45)
        sh("docker", "start", rig.srv.name)
        check(rig.srv.ready(), f"restart: {tag}: ClickHouse is back")
        g, f, double = arrived(rig, tag, sent, lines)
        since = rig.srv.s("SELECT toUnixTimestamp(now())")
        told = until(lambda: rig.count(f"MetricName = 'otelcol_exporter_queue_size' AND toUnixTimestamp(TimeUnix) > {since} + 10", "default.otel_metrics_gauge") > 0, 90)
        arrival = f"{len(g)} and {len(f)} missing, {double} doubles"
        if c is cfg:
            check(told and not f and not g, f"restart: {tag}: every row and line arrived ({arrival}), and the counters of the time after it are stored ({told})")
        else:
            # A setting the chart doesn't render. Whether a line is missing with it varies from run to run, so it is measured, not judged.
            print(f"     measured: attempts given back to the reader: {arrival}")
            check(told and not g, f"restart: {tag}: every gateway row arrived, and the counters of the time after it are stored ({told})")
        undelivered = rig.srv.s("SELECT toString(groupUniqArray((Attributes['exporter'], Attributes['reason'], Value))) FROM default.otel_metrics_sum WHERE MetricName = 'krateo_collector_records_lost' AND Value > 0")
        red = rig.srv.s(f"SELECT toUInt8({where})")
        if c is cfg:
            check(undelivered == "[]" and red == "0", f"restart: nothing counts as not delivered and sre-collector-losing-data stays off ({undelivered}, {red})")
        else:
            check("clickhouse/security-files" in undelivered and red == "1", f"restart: CONTROL: with attempts given back to the reader the alert is on ({undelivered}, {red})")


DAMAGE = {"header": "dd if=/dev/urandom of=$f bs=4096 count=2 conv=notrunc", "pages": "dd if=/dev/urandom of=$f bs=4096 seek=2 count=6 conv=notrunc", "all": "head -c 65536 /dev/urandom > $f", "empty": ": > $f"}


def damage(rig, kind, folder, name="*"):
    """Damages the files of a folder below the state folder. -> how many"""
    out = rig.shell(f'n=0; for f in /s/{folder}/{name}; do [ -f "$f" ] && {{ {DAMAGE[kind]}; n=$((n+1)); }}; done 2>/dev/null; echo $n').stdout.strip()
    return int(out) if out.isdigit() else -1


def stores(rig, tag, limit=60):
    """Does a new row arrive in both tables?"""
    return rig.post([gateway_row(tag)]) == 200 and until(lambda: rig.count(f"{TOOL} = '{tag}'") == 1 and rig.count(f"{TOOL} = '{tag}'", "default.otel_logs") == 1, limit)


def part_damaged(rig, root):
    rig.stop()
    rig.shell("rm -rf /s/queue /s/security-queue")
    _, cfg = config(root, "queue.onDisk=true", audit=("enabled=true", "queue.disk.enabled=true"))
    check(rig.start(cfg) and stores(rig, "audit-disk-before"), "damaged: the audit collector with its queue on disk takes the gateway's rows")
    on_file = copy.deepcopy(cfg)
    on_file["exporters"]["clickhouse/security"]["sending_queue"]["storage"] = "file_storage"
    check(rig.start(on_file) and stores(rig, "audit-file-before"), "damaged: (control) the same with the security queue among its files")
    rig.stop()
    n = damage(rig, "all", "queue", "*security*")
    check(n == 1 and not rig.start(on_file, 40), f"damaged: CONTROL: then a damaged file of the security queue keeps the audit collector from starting ({n} damaged)")
    check(rig.start(cfg) and stores(rig, "audit-disk-after"), "damaged: as rendered it starts with that file in the folder, and stores rows")

    _, cfg = config(root, "queue.onDisk=true")
    check(rig.start(cfg) and stores(rig, "damaged-before"), "damaged: node agent, queue.onDisk: a row goes through the queue on disk")
    for kind in DAMAGE:
        rig.stop()
        n = damage(rig, kind, "security-queue")
        up = rig.start(cfg, 40)
        kept = rig.shell("ls /s/security-queue | grep -c backup").stdout.strip()
        print(f"     measured: node agent, {n} queue files damaged ({kind}): {'starts' if up else 'does not start'}, {kept} moved aside")
        if kind in ("header", "all"):
            check(n >= 1 and not up, f"damaged: node agent, queue.onDisk: it does not start on a file without a valid header, as the docs say ({kind})")
        if not up:
            rig.stop()
            rig.shell("rm -rf /s/security-queue")
            up = rig.start(cfg)
        check(up and stores(rig, f"damaged-{kind}"), f"damaged: node agent ({kind}): rows are stored again, the folder removed if it had to be")


def part_stop(rig, root):
    def stopped(cfg, tag):
        """150 pods with one line each while the security table is away, one audit record, then a stop. -> (seconds, exit code, the record is stored)"""
        check(rig.start(cfg), f"stop: {tag}: the collector starts")
        rig.srv.s(f"RENAME TABLE {TABLE} TO krateo_security.aside")
        try:
            for i in range(150):
                rig.write("sign-in", f"{tag}-{i}", [json.dumps({"level": "info", "message": f"{tag}-{i}"})])
            time.sleep(20)   # the step that joins lines hands a single line on after 5 s
            st = rig.post([("audit", {"event.name": "audit", "t": f"{tag}-record"})], scope="audit", resource={"service.name": "made-up"})
            t0 = time.monotonic()
            sh("docker", "stop", "-t", "30", rig.col, ok=False)
            took, code = time.monotonic() - t0, sh("docker", "inspect", "-f", "{{.State.ExitCode}}", rig.col).stdout.strip()
            return took, code, st == 200 and until(lambda: rig.count(f"LogAttributes['t'] = '{tag}-record'", "default.krateo_audit") == 1, 20)
        finally:
            rig.stop()
            rig.srv.s(f"RENAME TABLE krateo_security.aside TO {TABLE}")
    have = lambda tag: rig.count(f"startsWith(Body, '{tag}-')", what="uniqExact(Body)")
    _, cfg = config(root)
    took, code, there = stopped(cfg, "stop-memory")
    check(took < 25 and code != "137" and there, f"stop: only the security table refuses: the collector stops by itself in {took:.1f} s (exit code {code}), the audit record is stored ({there})")
    rig.start(cfg)
    until(lambda: have("stop-memory") == 150, 30)
    print(f"     measured: queue in memory, stopped while the table refused: {have('stop-memory')} of 150 lines arrive after the next start")
    _, disk = config(root, "queue.onDisk=true")
    took, code, there = stopped(disk, "stop-disk")
    check(took < 25 and code != "137" and there, f"stop: the same with the queue on disk: {took:.1f} s, exit code {code}, record {there}")
    check(rig.start(disk) and until(lambda: have("stop-disk") == 150, 90), f"stop: with the queue on disk every line arrives after the next start ({have('stop-disk')} of 150)")
    joins = copy.deepcopy(cfg)
    step = next(o for o in cfg["receivers"]["filelog"]["operators"] if o.get("id") == "recombine-multiline")
    joins["receivers"]["filelog/security"]["operators"].insert(1, step)
    took, code, _ = stopped(joins, "stop-joins")
    check(took > 28 and code == "137", f"stop: CONTROL: with the step that joins lines it does not stop by itself ({took:.1f} s, exit code {code})")


def flood(rig, tag, requests=120, size=200):
    """Large requests, one audit record and one line with each. -> [every status that is not 200]"""
    bad = []
    for i in range(requests):
        st = rig.post([gateway_row(f"{tag}-{i}-{k}", **{"http.path": "/" + secrets.token_hex(300)}) for k in range(size)])
        st2 = rig.post([("audit", {"event.name": "audit", "t": f"{tag}-{i}"})], scope="audit", resource={"service.name": "made-up"})
        bad += [x for x in (st, st2) if x != 200]
        rig.write("sign-in", tag, [json.dumps({"level": "info", "message": f"{tag}-{i}"})])
    return bad


def untouched(rig, tag, label, bad, requests=120, size=200):
    gw = lambda what: rig.count(f"startsWith({TOOL}, '{tag}-')", "default.otel_logs", what)
    au = lambda what: rig.count(f"startsWith(LogAttributes['t'], '{tag}-')", "default.krateo_audit", what)
    fl = lambda: rig.count(f"ResourceAttributes['k8s.pod.name'] = '{tag}'", "default.otel_logs")
    until(lambda: gw("count()") >= requests * size and au("count()") >= requests and fl() >= requests, 120, 2)
    got = (gw("count()"), gw(f"uniqExact({TOOL})"), au("count()"), fl())
    check(not bad and got == (requests * size, requests * size, requests, requests), f"{label}: no sender is refused ({bad[:3]}), otel_logs and krateo_audit have every row once {got}")


def part_refused(rig, root):
    _, cfg = config(root)
    check(rig.start(cfg), "refused: the collector starts")
    rig.srv.s(f"RENAME TABLE {TABLE} TO krateo_security.aside")
    try:
        bad = flood(rig, "refused")
        untouched(rig, "refused", "refused: the security table is not there and its queue is full", bad)
        check("sending queue is full" in rig.log(), "refused: the queue of the security rows was full in that time")
        check(rig.srv.s(f"SELECT count() FROM krateo_security.aside WHERE startsWith({TOOL}, 'refused-')") == "0", "refused: no row reached the security table")
    finally:
        rig.srv.s(f"RENAME TABLE krateo_security.aside TO {TABLE}")
    lines = lambda: rig.count("startsWith(Body, 'refused-')", what="uniqExact(Body)")
    check(until(lambda: lines() == 120, 180, 3), f"refused: every line of the files arrives when the table is back ({lines()} of 120)")
    rig.stop()
    rig.srv.s(f"RENAME TABLE {TABLE} TO krateo_security.aside")
    try:
        check(rig.start(cfg), "refused: the collector starts while the security table is missing")
        untouched(rig, "absent", "refused: missing since the start", flood(rig, "absent", 10, 20), 10, 20)
    finally:
        rig.srv.s(f"RENAME TABLE krateo_security.aside TO {TABLE}")
    check(until(lambda: rig.count("startsWith(Body, 'absent-')", what="uniqExact(Body)") == 10 and rig.count(f"startsWith({TOOL}, 'absent-')", what=f"uniqExact({TOOL})") == 200, 120, 3),
          "refused: the rows and lines of that time arrive when the table is there")
    direct = copy.deepcopy(cfg)
    pl = direct["service"]["pipelines"]
    pl["logs/security-gateway"]["processors"].remove("batch/security")
    check(rig.start(direct), "refused: (control) the collector starts without the step that shields the sender")
    rig.srv.s(f"RENAME TABLE {TABLE} TO krateo_security.aside")
    try:
        bad = flood(rig, "direct")
        check(bool(bad), f"refused: CONTROL: without it {len(bad)} requests are refused ({bad[:2]})")
    finally:
        rig.stop()
        rig.srv.s(f"RENAME TABLE krateo_security.aside TO {TABLE}")


def part_rights(rig, root):
    _, cfg = config(root)
    check(rig.start(cfg, password="wrong"), "rights: the collector starts with a wrong password of the security login")
    untouched(rig, "wrong", "rights: with it", flood(rig, "wrong", 10, 50), 10, 50)
    check(rig.count(f"startsWith({TOOL}, 'wrong-')") == 0, "rights: no row reached the security table")
    check(rig.start(cfg, password=False), "rights: the collector starts without the variable of the password")
    untouched(rig, "unset", "rights: without it", flood(rig, "unset", 10, 50), 10, 50)
    check(rig.count(f"startsWith({TOOL}, 'unset-')") == 0, "rights: no row reached the security table then")
    check(rig.start(cfg) and rig.post([gateway_row("rights-ok")]) == 200 and until(lambda: rig.count(f"{TOOL} = 'rights-ok'") == 1, 60), "rights: (control) with the right one it does")
    for sql in (f"SELECT count() FROM {TABLE}", "SELECT count() FROM default.otel_logs", "INSERT INTO default.otel_logs (Timestamp) VALUES (now())", f"ALTER TABLE {TABLE} DELETE WHERE 1"):
        r = rig.srv.cli(sql, "security_writer")
        check(r == (False, "497"), f"rights: security_writer is refused: {sql[:70]} ({r[1]})")
    rig.srv.s("SYSTEM FLUSH LOGS")
    who = rig.srv.s("SELECT arrayStringConcat(arraySort(groupUniqArray(user)), ',') FROM system.query_log WHERE query_kind IN ('Insert', 'AsyncInsertFlush') AND has(tables, 'krateo_security.krateo_security_logs') AND user != 'default'")
    check(who == "security_writer", f"rights: only security_writer wrote into the table ({who})")


def part_size(rig, root):
    _, cfg = config(root)
    check(rig.start(cfg), "size: the collector starts")
    rig.post([gateway_row("size-sample", **{"http.path": "/api/a2a/team/helper", "user_agent": "Mozilla/5.0 (Linux; x86_64) AppleWebKit/537.36", "tenant": "acme", "tenant_uid": str(uuid.uuid4()), "team": "t1", "backend_host": "b.svc:80",
                                            "http.host": "gw.example", "agent": "ns/helper", "mcp.method.name": "tools/call", "mcp.session.id": str(uuid.uuid4())})])
    if not check(until(lambda: rig.count(f"{TOOL} = 'size-sample'") == 1, 60), "size: the sample row is stored"):
        return
    rig.stop()
    rig.srv.s(f"CREATE TABLE krateo_security.measured AS {TABLE}")
    cols = rig.srv.s("SELECT arrayStringConcat(groupArray(name), ',') FROM system.columns WHERE database = 'krateo_security' AND table = 'krateo_security_logs' AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')").split(",")
    new = {"Timestamp": "toStartOfDay(now()) + toIntervalMillisecond(number * 86)", "LogAttributes": "mapUpdate(s.LogAttributes, map('user', concat('user-', toString(sipHash64(number, 1) % 400)), 'tool', concat('tool-', toString(sipHash64(number, 2) % 60)), "
           "'http.path', concat('/api/', toString(sipHash64(number, 3) % 300)), 'src.addr', concat('203.0.', toString(sipHash64(number, 4) % 200), '.0/24'), 'mcp.session.id', toString(generateUUIDv4(number))))"}
    ok, out = rig.srv.cli(f"INSERT INTO krateo_security.measured ({', '.join(cols)}) SELECT {', '.join(new.get(c, 's.' + c) for c in cols)} FROM numbers({ROWS}) AS n CROSS JOIN (SELECT * FROM {TABLE} WHERE {TOOL} = 'size-sample' LIMIT 1) AS s")
    rig.srv.s("OPTIMIZE TABLE krateo_security.measured FINAL")
    r = rig.srv.s("SELECT sum(rows), sum(bytes_on_disk), sum(data_uncompressed_bytes) FROM system.parts WHERE database = 'krateo_security' AND table = 'measured' AND active FORMAT TSV").split("\t")
    if check(ok and r[0] == str(ROWS), f"size: {ROWS} generated rows are stored {out if not ok else ''} ({r[0]})"):
        print(f"     measured: {int(r[1]) / ROWS:.1f} bytes a row on disk, {int(r[2]) / ROWS:.0f} uncompressed; the session id, different in every row, is part of it")
        check(int(r[1]) / ROWS < 400, "size: less than 400 bytes a row on disk")
    rig.srv.s("DROP TABLE krateo_security.measured SYNC")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    only = [x for x in os.environ.get("ONLY", "").split(",") if x] or PARTS
    if set(only) - set(PARTS):
        raise SystemExit(f"ONLY takes {PARTS}")
    rig = Rig(root)
    try:
        for p in PARTS:
            if p in only:
                print(f"--- {p}", flush=True)
                n = len(FAILS)
                globals()[f"part_{p}"](rig, root)
                if len(FAILS) > n and rig.col:
                    print("\n".join(x[:400] for x in rig.log().splitlines()[-25:]))
    finally:
        rig.close()
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
