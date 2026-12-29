#!/usr/bin/env python3
"""Functional test of where otel-collector-daemonset sends each OTLP log record (0.1.30).

The daemonset's otlp receiver feeds two log pipelines that write tables:
  * logs/audit    -> krateo_audit (732 days): only records with attribute event.name == "audit";
  * logs/gateway  -> otel_logs (7 days): only the agent gateway's access log (scope `request`
                     with a `gateway` field).
Anything else on the OTLP log stream must land in NEITHER. That matters once
core-provider.otel.logs is on: core-provider 2.13.95 then exports the whole slog stream of
core-provider and of every composition controller over OTLP (the otelslog bridge tees every
record), and those pod logs already reach otel_logs through filelog.

The chart is rendered and the two pipelines run exactly as rendered, with two changes for Docker:
the clickhouse exporters become file exporters, and k8sattributes (which needs the API server) is
left out. Records are sent over OTLP/HTTP, each tagged with a test id (attribute `t`), and the
checks run on what the collector writes:
  * a REAL gateway access-log record (tests/fixtures/gateway-access-log.otlp.jsonl) -> otel_logs;
  * audit records shaped as krateo-platformops/audit v0.13.0 emits them (LogRecord eventName AND
    attribute event.name, audit.go:372 and :457) from core-provider and from a composition
    controller, and snowplow's (attribute only, no eventName) -> krateo_audit;
  * plain slog records from core-provider and from a composition controller, and a `request`-scope
    record without a `gateway` field -> neither table.

Child mode (opentelemetry-collector.mode: deployment, tests/fixtures/collector-child-values.yaml) is
run too. It has no filelog, so a log an app sends over OTLP is in no other table: pipeline
logs/otlp-pods takes what logs/audit and logs/gateway do not, and the plain slog records, which the
daemonset sends nowhere, must each land in otel_logs exactly once, while the audit and gateway
records land only where they did.

Extra sources (otel-collector-daemonset 0.1.51, tests/fixtures/collector-otlp-sources-values.yaml) are run
too: with opentelemetry-collector.config.extraOtlpLogSources listing a session relay's pair (krateo-llm-relay,
krateo.llm.relay) and, as a trap, ("x", agentgateway.access), pipeline logs/otlp-sources keeps the listed
pairs and writes each to otel_logs exactly once. An unlisted scope, a listed service under another scope and
a plain slog record land nowhere; a real gateway access log, even from the trap pair, and an audit record from
a listed pair land only where logs/gateway and logs/audit put them, never a second time.

Run: python3 tests/otlp-log-routing-docker.py [repo-root]
Needs docker and helm. Exit 0 = all passed.
"""
import copy
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from agentgateway_access_log_v16 import SCOPE_V16, convert_request, one_packet  # noqa: E402
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
PIPES = ["logs/audit", "logs/gateway"]
CHILD_VALUES = "tests/fixtures/collector-child-values.yaml"
SOURCES_VALUES = "tests/fixtures/collector-otlp-sources-values.yaml"
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)
    return cond


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def render(root, child, values_file=None):
    require_vendored(str(root / CHART))
    values = ["-f", str(root / CHILD_VALUES)] if child else []
    if values_file:
        values = ["-f", str(root / values_file)]
    out = sh("helm", "template", "route", str(root / CHART), "-n", "krateo-system", *values).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == ("Deployment" if child else "DaemonSet"))
    return ottl_text.load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def test_config(relay, pipe_names):
    svc = relay["service"]["pipelines"]
    for p in pipe_names:
        if p not in svc:
            raise SystemExit(f"rendered config has no pipeline {p}")
    pipes = {p: copy.deepcopy(svc[p]) for p in pipe_names}
    for p in pipes.values():
        if p["receivers"] != ["otlp"]:
            raise SystemExit(f"expected an otlp-only logs pipeline, got receivers {p['receivers']}")
        p["processors"] = [x for x in p.get("processors", []) if x != "k8sattributes"]
        p["exporters"] = [{"clickhouse/audit": "file/audit", "clickhouse": "file/logs"}[e] for e in p["exporters"]]
    used = {x for p in pipes.values() for x in p["processors"]}
    return {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {k: v for k, v in relay["processors"].items() if k in used},
        "exporters": {"file/audit": {"path": "/out/audit.jsonl", "flush_interval": "1s"},
                      "file/logs": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
        "service": {"pipelines": pipes},
    }


# ------------------------------------------------------------------------------------- records --
def s(v):
    return {"stringValue": v}


def kv(k, v):
    return {"key": k, "value": s(v)}


def wrap(service, scope, lr):
    return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", service)]},
                              "scopeLogs": [{"scope": {"name": scope}, "logRecords": [lr]}]}]}


def now_ns():
    return str(time.time_ns())


def audit_record(tid, with_event_name):
    lr = {"timeUnixNano": now_ns(), "observedTimeUnixNano": now_ns(), "severityNumber": 9, "severityText": "INFO",
          "body": s("helm.upgrade composition"),
          "attributes": [kv("t", tid), kv("event.name", "audit"), kv("schema.version", "1"),
                         kv("krateo.audit.action", "helm.upgrade"), kv("krateo.audit.outcome", "success")]}
    if with_event_name:
        lr["eventName"] = "audit"
    return lr


def slog_record(tid, msg):
    return {"timeUnixNano": now_ns(), "observedTimeUnixNano": now_ns(), "severityNumber": 9, "severityText": "INFO",
            "body": s(msg), "attributes": [kv("t", tid), kv("logger", "controller")]}


def gateway_record(root, tid):
    for line in (root / "tests/fixtures/gateway-access-log.otlp.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        req = json.loads(line)
        rl = req["resourceLogs"][0]
        sl = rl["scopeLogs"][0]
        lr = copy.deepcopy(sl["logRecords"][0])
        lr["attributes"] = [a for a in lr["attributes"] if a["key"] != "t"] + [kv("t", tid)]
        if sl["scope"].get("name") != "request" or not any(a["key"] == "gateway" for a in lr["attributes"]):
            raise SystemExit("fixture's first record is not a gateway access-log record")
        return {"resourceLogs": [{"resource": rl["resource"], "scopeLogs": [{"scope": sl["scope"], "logRecords": [lr]}]}]}
    raise SystemExit("empty fixture")


def build_cases(root):
    cp, cdc = "github.com/krateo-platformops/core-provider", "github.com/krateo-platformops/composition-dynamic-controller"
    no_gw = slog_record("request-scope-no-gateway", "GET /healthz 200")
    return [
        ("gateway-access-log", gateway_record(root, "gateway-access-log"), "logs"),
        ("core-provider-audit", wrap("core-provider", cp + "/audit", audit_record("core-provider-audit", True)), "audit"),
        ("cdc-audit", wrap("composition-dynamic-controller", cdc + "/audit", audit_record("cdc-audit", True)), "audit"),
        ("snowplow-audit-attr-only", wrap("snowplow", "github.com/krateo-platformops/snowplow/audit",
                                         audit_record("snowplow-audit-attr-only", False)), "audit"),
        ("core-provider-slog", wrap("core-provider", cp, slog_record("core-provider-slog", "reconciling CompositionDefinition")), None),
        ("cdc-slog", wrap("composition-dynamic-controller", cdc, slog_record("cdc-slog", "helm upgrade done")), None),
        ("request-scope-no-gateway", wrap("some-service", "request", no_gw), None),
        # agentgateway >= 1.6: scope agentgateway.access, semconv HTTP keys. Lands in otel_logs AS
        # SENT (checked below); the same scope without a `gateway` field lands nowhere.
        ("gateway-access-log-1.6", convert_request(gateway_record(root, "gateway-access-log-1.6")), "logs"),
        ("access-scope-no-gateway", wrap("some-service", SCOPE_V16, slog_record("access-scope-no-gateway", "GET /healthz 200")), None),
    ]


def read_out(path):
    recs = []
    if not path.exists():
        return recs
    for line in path.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
        if not line.strip():
            continue
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    a = {x["key"]: next(iter(x["value"].values()), None) for x in lr.get("attributes", [])}
                    recs.append(a.get("t"))
    return recs


def read_full(path, tid):
    """The scope name and attribute keys of the record tagged tid, as the collector wrote it."""
    if not path.exists():
        return None
    for line in path.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
        if not line.strip():
            continue
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    keys = {x["key"]: next(iter(x["value"].values()), None) for x in lr.get("attributes", [])}
                    if keys.get("t") == tid:
                        return sl.get("scope", {}).get("name"), keys
    return None


def source_cases(root):
    """Cases for the extra-sources run: (tid, request, want)."""
    cp = "github.com/krateo-platformops/core-provider"
    relay_ok = wrap("krateo-llm-relay", "krateo.llm.relay", slog_record("relay-listed", "session interval"))
    # A listed pair that is also an audit record: logs/audit has it; the extra pipeline must not.
    audit_rec = audit_record("relay-listed-audit", True)
    return [
        ("relay-listed", relay_ok, "logs"),
        ("relay-other-scope", wrap("krateo-llm-relay", "some.other.scope", slog_record("relay-other-scope", "x")), None),
        ("other-service-listed-scope", wrap("some-service", "krateo.llm.relay", slog_record("other-service-listed-scope", "x")), None),
        ("plain-slog", wrap("core-provider", cp, slog_record("plain-slog", "reconciling")), None),
        ("relay-listed-audit", wrap("krateo-llm-relay", "krateo.llm.relay", audit_rec), "audit"),
        ("gateway-access-log", gateway_record(root, "gateway-access-log"), "logs"),
        ("gateway-access-log-1.6", convert_request(gateway_record(root, "gateway-access-log-1.6")), "logs"),
        # The trap pair ("x", agentgateway.access) is listed. A gateway record sent under service x and
        # that scope matches logs/gateway AND the listed pair: it must still be written once.
        ("trap-gateway-record", wrap("x", SCOPE_V16, {**slog_record("trap-gateway-record", "GET /v1"),
                                     "attributes": [kv("t", "trap-gateway-record"), kv("gateway", "gw")]}), "logs"),
        # Same pair without the `gateway` field is not an access log: it is a listed source and is kept once.
        ("trap-pair-no-gateway", wrap("x", SCOPE_V16, slog_record("trap-pair-no-gateway", "other")), "logs"),
    ]


def run(root, child, sources=False, packed=False):
    print("--- " + ("all records in one request, " if packed else "") + ("extra sources (daemonset)" if sources else "child (deployment)" if child else "parent (daemonset)"))
    relay, image = render(root, child, SOURCES_VALUES if sources else None)
    cfg = test_config(relay, PIPES + (["logs/otlp-pods"] if child else []) + (["logs/otlp-sources"] if sources else []))
    # In a child the records the daemonset sends nowhere (pods' own logs come by filelog there) land
    # in otel_logs, once. Audit and gateway records are unchanged.
    cases = [(t, r, want or ("logs" if child else None)) for t, r, want in build_cases(root)]
    if sources:
        cases = source_cases(root)
    work = pathlib.Path(tempfile.mkdtemp(prefix="otlproute-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir(); os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
    name = "otlproute-" + uuid.uuid4().hex[:8]
    port = free_port()
    try:
        sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318",
           "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/otel.yaml")
        up = False
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}",
                                       headers={"content-type": "application/json"}), timeout=2).read()
                up = True; break
            except urllib.error.HTTPError:
                up = True; break
            except OSError:
                time.sleep(0.5)
        if not up:
            raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "60", name, check=False).stderr[-4000:])
        for req in one_packet([req for _, req, _ in cases]) if packed else [req for _, req, _ in cases]:
            r = urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(),
                                       headers={"content-type": "application/json"}, method="POST")
            urllib.request.urlopen(r, timeout=10).read()
        time.sleep(8)
        audit = read_out(work / "out" / "audit.jsonl")
        logs = read_out(work / "out" / "logs.jsonl")
        for tid, _, want in cases:
            got = [d for d, out in (("audit", audit), ("logs", logs)) if tid in out]
            check(got == ([want] if want else []), f"{tid}: lands in {got or 'neither table'}, want {want or 'neither table'}")
            check(audit.count(tid) + logs.count(tid) == (1 if want else 0), f"{tid}: written {audit.count(tid) + logs.count(tid)} time(s) in all")
        check(len(audit) == sum(1 for c in cases if c[2] == "audit"), f"krateo_audit got exactly the audit records ({len(audit)})")
        check(len(logs) == sum(1 for c in cases if c[2] == "logs"),
              f"otel_logs got exactly the records meant for it ({len(logs)}: " + ("gateway and app logs, each once" if child else "gateway") + ")")
        if sources:
            return
        new = read_full(work / "out" / "logs.jsonl", "gateway-access-log-1.6")
        check(new is not None and new[0] == SCOPE_V16 and "client.address" in new[1] and "http.request.method" in new[1]
              and "src.addr" not in new[1] and "http.method" not in new[1],
              f"the 1.6+ access-log record reaches otel_logs AS SENT: its scope and semconv keys, not renamed back "
              f"({new[0] if new else None})")
    finally:
        if os.environ.get("SHOW_LOGS") == "1":
            print(sh("docker", "logs", "--tail", "80", name, check=False).stderr[-6000:])
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"


def created_ttl_days(chname, table, pw):
    """The retention in days the SERVER holds for a table, read from its own DDL (system.tables), not from any config."""
    import re
    q = f"SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = '{table}' FORMAT TSVRaw"
    ddl = sh("docker", "exec", chname, "clickhouse-client", "--user", "ttl", f"--password={pw}", "-q", q, check=False).stdout
    m = re.search(r"\bTTL\b[^\n]*toIntervalDay\((\d+)\)", ddl)
    return int(m.group(1)) if m else None


def test_created_ttl(root):
    """The chart's schema Job makes the tables (krateo-observability, global.otelRetention); the chart's own clickhouse and clickhouse/audit
    exporters, unchanged but for the endpoint and the credentials, create nothing (create_schema false) and run against them.
    krateo_audit is created with a 732-day TTL, otel_logs with 7, each read back from the server."""
    print("--- tables created by the chart's schema Job: the TTL the server holds")
    relay, image = render(root, False)
    net = "ttlnet-" + uuid.uuid4().hex[:6]
    ch = "ttlch-" + uuid.uuid4().hex[:6]
    col = "ttlcol-" + uuid.uuid4().hex[:6]
    work = pathlib.Path(tempfile.mkdtemp(prefix="ttl-"))
    os.chmod(work, 0o755)
    pw = uuid.uuid4().hex  # the server refuses a passwordless network login, so the user is made with one
    sh("docker", "network", "create", net)
    try:
        sh("docker", "run", "-d", "--name", ch, "--network", net, "-e", "CLICKHOUSE_USER=ttl", "-e", f"CLICKHOUSE_PASSWORD={pw}", CH_IMAGE)
        for _ in range(90):
            if sh("docker", "exec", ch, "clickhouse-client", "--user", "ttl", f"--password={pw}", "-q", "SELECT 1", check=False).stdout.strip() == "1":
                break
            time.sleep(1)
        else:
            return check(False, "ClickHouse answered")
        import chart_schema
        rc, log = chart_schema.make_tables(ch, root, "ttl", pw)
        if not check(rc == 0, f"the chart's schema Job made the collector tables ({log.strip().splitlines()[-1:] if rc else 'ok'})"):
            return
        exporters = {}
        for name in ("clickhouse", "clickhouse/audit"):
            e = copy.deepcopy(relay["exporters"][name])
            e["endpoint"] = f"tcp://{ch}:9000"
            e["username"], e["password"] = "ttl", pw
            (e.get("sending_queue") or {}).pop("storage", None)
            exporters[name] = e
        check(exporters["clickhouse/audit"].get("logs_table_name") == "krateo_audit"
              and exporters["clickhouse/audit"].get("create_schema") is False and "ttl" not in exporters["clickhouse/audit"],
              "the audit exporter is the chart's, writes krateo_audit, creates no table and carries no ttl")
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "exporters": exporters,
               "service": {"pipelines": {"logs": {"receivers": ["otlp"], "exporters": ["clickhouse", "clickhouse/audit"]}}}}
        (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
        sh("docker", "run", "-d", "--name", col, "--network", net, "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
        got = {}
        for _ in range(60):
            got = {t: created_ttl_days(ch, t, pw) for t in ("krateo_audit", "otel_logs")}
            if all(got.values()):
                break
            time.sleep(1)
        else:
            print(sh("docker", "logs", "--tail", "40", col, check=False).stderr[-3000:])
        check(got.get("krateo_audit") == 732, f"krateo_audit was created by the Job with a 732-day TTL, as the server reports it ({got.get('krateo_audit')})")
        check(got.get("otel_logs") == 7, f"otel_logs was created by the Job with a 7-day TTL, as the server reports it ({got.get('otel_logs')})")
    finally:
        sh("docker", "rm", "-f", col, ch, check=False)
        sh("docker", "network", "rm", net, check=False)
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------ credentials in URLs (0.1.57) --
import secrets  # noqa: E402

CRED_NAMES = ["access_token", "refresh_token", "id_token", "token", "api_key", "apikey", "api-key", "client_secret", "secret",
              "password", "passwd", "sig", "signature", "X-Amz-Signature", "X-Amz-Credential", "X-Amz-Security-Token", "X-Goog-Signature",
              # sign-in codes (0.1.57): the browser's OIDC or SAML return lands in an access log as /cb?code=...&state=...
              "code_verifier", "SAMLResponse", "assertion", "client_assertion", "session_state", "session_code", "id_token_hint", "code"]   # `state` has statements of its own: only beside code= or session_state=
WORDS = ["code"]   # an ordinary word: masked after a separator only, and at the start of url.query


def sign_in_line(state, session, code, screen, amp="&", quote='"'):
    """A web server's access line ("combined" form) for the return of a sign-in, with the four values given."""
    return (f'203.0.113.7 - - [26/Dec/2026:17:55:25 +0000] {quote}GET /sso/providers/main/redirect_uri?state={state}{amp}session_state={session}{amp}'
            f'iss=https%3A%2F%2Flogin.example.test%2Frealms%2Fmain{amp}code={code} HTTP/1.1{quote} 302 644 '
            f'{quote}https://login.example.test/realms/main/login-actions/authenticate?session_code={screen}{amp}execution=x{amp}client_id=y{amp}tab_id=z{quote} {quote}Mozilla/5.0{quote}')
SHA = "sha256:" + "ab12" * 16


def mask_cases(S):
    """(id, body, attrs, kind, expected_body): kind 'mask' = S must not be stored and the body must be exactly expected_body; 'clean' = the
    stored row must equal what a collector without the masking stores, byte for byte. S is a secret generated at run time."""
    R = "<REDACTED>"
    c = []

    def add(i, body, kind, want=None, attrs=None):
        c.append((i, body, attrs or {}, kind, want))
    add("ui-https", f'Get "https://svc:{S}@api.example.com/v1/x?a=1": dial tcp 10.0.0.1:443: i/o timeout', "mask",
        f'Get "https://{R}@api.example.com/v1/x?a=1": dial tcp 10.0.0.1:443: i/o timeout')
    add("ui-postgres", f"connect postgres://app:{S}@db.internal:5432/app?sslmode=disable failed", "mask",
        f"connect postgres://{R}@db.internal:5432/app?sslmode=disable failed")
    add("ui-mongodb", f"mongodb://root:{S}@mongo-0.mongo:27017,mongo-1.mongo:27017/?replicaSet=rs0", "mask",
        f"mongodb://{R}@mongo-0.mongo:27017,mongo-1.mongo:27017/?replicaSet=rs0")
    add("ui-clickhouse", f"dsn=clickhouse://default:{S}@ch:9000/default, retrying", "mask", f"dsn=clickhouse://{R}@ch:9000/default, retrying")
    add("ui-token-only", f"git fetch https://{S}@github.com/org/repo.git", "mask", f"git fetch https://{R}@github.com/org/repo.git")
    add("ui-at-in-password", f"redis://u:p@{S}@cache:6379/0", "mask", f"redis://{R}@cache:6379/0")
    add("ui-end-punct", f"(see https://u:{S}@host.example.com.)", "mask", f"(see https://{R}@host.example.com.)")
    add("ui-json-body", f'{{"level":"error","msg":"dial","url":"https://u:{S}@h.example.com","email":"a@b.example"}}', "mask",
        f'{{"level":"error","msg":"dial","url":"https://{R}@h.example.com","email":"a@b.example"}}')
    for n in CRED_NAMES:
        add(f"q-{n}", f"GET https://h.example.com/p?a=1&{n}={S}&b=2 returned 401", "mask", f"GET https://h.example.com/p?a=1&{n}={R}&b=2 returned 401")
        add(f"q-{n}-case", f"GET /p?{n.upper()}={S}", "mask", f"GET /p?{n.upper()}={R}")
    add("q-first", f"https://h/p?token={S}", "mask", f"https://h/p?token={R}")
    add("q-percent", f"https://h/p?client_secret=a%2Fb%3D{S}%26z&x=1", "mask", f"https://h/p?client_secret={R}&x=1")
    add("q-fragment", f"https://h/cb?sig={S}#frag", "mask", f"https://h/cb?sig={R}#frag")
    add("q-quoted", f'url="https://h/p?password={S}" next', "mask", f'url="https://h/p?password={R}" next')
    add("q-trailing", f"(failed: https://h/p?x=1&api_key={S}). Retrying.", "mask", f"(failed: https://h/p?x=1&api_key={R}). Retrying.")
    add("q-semicolon", f"https://h/p?a=1;secret={S};b=2", "mask", f"https://h/p?a=1;secret={R};b=2")
    add("q-json-escaped-amp", f'{{"url":"https://h/p?a=1\\u0026access_token={S}\\u0026b=2"}}', "mask",
        f'{{"url":"https://h/p?a=1\\u0026access_token={R}\\u0026b=2"}}')
    add("q-html-amp", f"https://h/p?a=1&amp;access_token={S}&amp;b=2", "mask", f"https://h/p?a=1&amp;access_token={R}&amp;b=2")
    add("q-html-amp-only", f"a=1&amp;token={S}", "mask", f"a=1&amp;token={R}")
    add("q-multi", f"https://h/p?token={S}&password={S}&sig={S}", "mask", f"https://h/p?token={R}&password={R}&sig={R}")
    add("both", f"https://u:{S}@h/p?token={S}", "mask", f"https://{R}@h/p?token={R}")
    # SIGN-IN CODES. The agent gateway writes one console line per request with the whole path, so the browser's OIDC return lands in otel_logs. The
    # line is modelled on the keys of the real access-log fixture (tests/fixtures/gateway-access-log.otlp.jsonl: gateway, listener, src.addr, http.*,
    # duration), written as key=value text: no captured console line exists in the repository.
    # THE AGENT GATEWAY'S OWN ROWS lose the whole query (a list of names keeps missing one), the path stays. The console line's keys are those of the real
    # access-log fixture (tests/fixtures/gateway-access-log.otlp.jsonl: gateway, listener, src.addr, http.*, duration), written as key=value text: no captured
    # console line exists in the repository. A line is the gateway's by its keys (http.path= with http.status=, or url.query= with http.response.status_code=).
    pre = "2026-12-01T10:00:00.000000Z info request gateway=default/default listener=listener0 src.addr=10.0.0.1:50122 http.method=GET http.host=app.example.com"
    add("gwl-code", f"{pre} http.path=/cb?code={S}&state=y http.version=HTTP/1.1 http.status=302 duration=2ms", "mask",
        f"{pre} http.path=/cb?{R} http.version=HTTP/1.1 http.status=302 duration=2ms")
    add("gwl-code-last", f"http.path=/cb?state=x&code={S} http.status=302", "mask", f"http.path=/cb?{R} http.status=302")
    add("gwl-id-token-hint", f"{pre} http.path=/logout?id_token_hint={S}&post_logout_redirect_uri=https%3A%2F%2Fa.example http.status=302", "mask",
        f"{pre} http.path=/logout?{R} http.status=302")
    add("gwl-unnamed", f"{pre} http.path=/x?z{S}=1&other=2 http.status=200", "mask", f"{pre} http.path=/x?{R} http.status=200")
    add("gwl-quoted", f'{pre} http.path="/cb?code={S}&state=y" http.status=302', "mask", f'{pre} http.path="/cb?{R}" http.status=302')
    add("gwl-referer", f"{pre} http.path=/p?x=1 http.status=200 referer=https://app.example.com/login?code={S}&state=y duration=1ms", "mask",
        f"{pre} http.path=/p?{R} http.status=200 referer=https://app.example.com/login?{R} duration=1ms")
    add("gwl-v16", f"{pre} url.path=/cb url.query=code={S}&state=y http.response.status_code=302 duration=2ms", "mask",
        f"{pre} url.path=/cb url.query={R} http.response.status_code=302 duration=2ms")
    add("gwl-v16-quoted", f'{pre} url.path=/cb url.query="code={S}&state=y" http.response.status_code=302', "mask",
        f'{pre} url.path=/cb url.query="{R}" http.response.status_code=302')
    # the console may write its fields as one JSON object
    add("gwl-json", '{"gateway":"default/default","http.path":"/cb?code=' + S + '&state=y","http.status":302,"referer":"https://a.example/l?code=' + S + '","duration":"2ms"}', "mask",
        '{"gateway":"default/default","http.path":"/cb?' + R + '","http.status":302,"referer":"https://a.example/l?' + R + '","duration":"2ms"}')
    add("gwl-json-v16", '{"url.path":"/cb","url.query":"code=' + S + '&state=y","http.response.status_code":302,"http.request.header.referer":"https://a.example/l?x=' + S + '"}', "mask",
        '{"url.path":"/cb","url.query":"' + R + '","http.response.status_code":302,"http.request.header.referer":"https://a.example/l?' + R + '"}')
    add("gwl-json-no-query", '{"gateway":"default/default","http.path":"/ready-probe","http.status":404}', "clean")
    add("gwl-json-other-program", '{"msg":"list","path":"/items?limit=20","status":200}', "clean")
    # REAL LINES (agentgateway v1.8.1, console: time, level, message separated by TAB). The first two were written by the proxy; the planted codes are generated
    # here. The others are the same line with no http.status (the visitor disconnected before the answer: the status is missing, the path is not) and with an
    # unknown parameter name, and a raw quote inside an unquoted value, which ends at whitespace and not at the quote.
    rl = "2026-12-22T03:46:34.553906Z\tinfo\trequest gateway=krateo-system/edge listener=https route=krateo-system/portal endpoint=10.244.0.6:8080 src.addr=127.0.0.1:46018 http.method=GET http.host=portal.example.com"
    tl = 'protocol=http duration=0ms user="" team="" tenant="" owner="" path="/portal/ok" user_agent="Python-urllib/3.1"'
    add("real-edge", f"{rl} http.path=/portal/ok?code={S}&state=s http.version=HTTP/1.1 http.status=200 {tl}", "mask",
        f"{rl} http.path=/portal/ok?{R} http.version=HTTP/1.1 http.status=200 {tl}")
    add("real-agent-404", f'2026-12-22T03:46:34.565529Z\terror\trequest gateway=krateo-system/krateo-agent-gateway listener=http src.addr=127.0.0.1:48208 http.method=GET http.host=127.0.0.1 http.path=/nothing?code={S} http.version=HTTP/1.1 http.status=404 protocol=http error="route not found" reason=NotFound duration=0ms', "mask",
        f'2026-12-22T03:46:34.565529Z\terror\trequest gateway=krateo-system/krateo-agent-gateway listener=http src.addr=127.0.0.1:48208 http.method=GET http.host=127.0.0.1 http.path=/nothing?{R} http.version=HTTP/1.1 http.status=404 protocol=http error="route not found" reason=NotFound duration=0ms')
    add("real-no-status", f"{rl} http.path=/portal/ok?code={S}&state=s http.version=HTTP/1.1 protocol=http duration=0ms", "mask",
        f"{rl} http.path=/portal/ok?{R} http.version=HTTP/1.1 protocol=http duration=0ms")
    add("real-unknown-name", f"{rl} http.path=/portal/ok?zz_{S}=1&state=s http.version=HTTP/1.1 http.status=200 {tl}", "mask",
        f"{rl} http.path=/portal/ok?{R} http.version=HTTP/1.1 http.status=200 {tl}")
    add("real-raw-quote", f'{rl} http.path=/x?a="b&c={S}&d=e http.version=HTTP/1.1 http.status=200 {tl}', "mask",
        f"{rl} http.path=/x?{R} http.version=HTTP/1.1 http.status=200 {tl}")
    add("real-quoted-no-status", f'{rl} http.path="/x?a=1&code={S}" http.version=HTTP/1.1 protocol=http', "mask", f'{rl} http.path="/x?{R}" http.version=HTTP/1.1 protocol=http')
    add("real-referer-no-status", f"{rl} http.path=/p?x=1 referer=https://app.example.com/l?code={S}&state=y duration=1ms", "mask",
        f"{rl} http.path=/p?{R} referer=https://app.example.com/l?{R} duration=1ms")
    add("real-other-no-query", f"{rl} http.path=/portal/ok http.version=HTTP/1.1 http.status=200 {tl}", "clean")
    add("gwl-json-no-status", '{"scope":"request","gateway":"default/default","http.path":"/cb?code=' + S + '&state=y","duration":"2ms"}', "mask",
        '{"scope":"request","gateway":"default/default","http.path":"/cb?' + R + '","duration":"2ms"}')
    add("gwl-no-query", f"{pre} http.path=/ready-probe http.status=404 duration=22ms", "clean")
    add("gwl-other-program", "GET /items?limit=20 HTTP/1.1 200 5ms and service=api path=/items?limit=20 status=200 page=2", "clean")
    # a signed token (key=eyJ...) is caught by the JWT rule alone, on a line that is NOT the gateway's (and the gateway's whole-query rule takes it on its own)
    add("jwt-key-not-gateway", f"GET /events?key=eyJ{S} HTTP/1.1 200", "jwt", f"GET /events?key=<REDACTED-JWT> HTTP/1.1 200")
    add("gwl-jwt-key", f"{pre} http.path=/events?key=eyJ{S} http.status=200", "jwt", f"{pre} http.path=/events?{R} http.status=200")
    # the OTLP access-log record (scope request, or agentgateway.access from 1.6, with a `gateway` attribute)
    gw = {"gateway": "default/default", "listener": "listener0"}
    add("gwr-v15", "access", "mask", "access", {"__scope__": "request", **gw, "src.addr": "10.0.0.1:50122", "http.status": "302",
                                                 "http.path": f"/cb?code={S}&state=y", "http.referer": f"https://app.example.com/login?next=/a&token={S}"})
    add("gwr-v16", "access", "mask", "access", {"__scope__": "agentgateway.access", **gw, "client.address": "10.0.0.1", "http.response.status_code": "302",
                                                 "url.path": "/cb", "url.query": f"code={S}&state=y", "http.request.header.referer": f"https://a.example/x?y={S}"})
    add("gwr-id-token-hint", "access", "mask", "access", {"__scope__": "request", **gw, "http.path": f"/logout?id_token_hint={S}&post_logout_redirect_uri=x"})
    add("gwr-jwt-key", "access", "jwt", "access", {"__scope__": "request", **gw, "http.path": f"/events?key=eyJ{S}"})
    add("gwr-no-query", "access", "clean", None, {"__scope__": "request", **gw, "http.path": "/ready-probe", "http.status": "404"})
    add("gwr-v16-no-query", "access", "clean", None, {"__scope__": "agentgateway.access", **gw, "url.path": "/ready-probe", "url.query": ""})
    add("gwr-other-scope", "access", "clean", None, {"__scope__": "masktest", **gw, "http.path": "/items?limit=20", "url.query": "limit=20"})
    add("gwr-no-gateway-key", "access", "clean", None, {"__scope__": "request", "http.path": "/items?limit=20", "url.query": "limit=20"})
    add("saml-post", f"POST /acs?RelayState=r&SAMLResponse={S} HTTP/1.1", "mask", f"POST /acs?RelayState=r&SAMLResponse={R} HTTP/1.1")
    add("pkce", f"POST /token?grant_type=authorization_code&code_verifier={S}&redirect_uri=x", "mask",
        f"POST /token?grant_type=authorization_code&code_verifier={R}&redirect_uri=x")
    # A WEB SERVER'S ACCESS LINE of a sign-in: as the whole body, inside a JSON body (& as it is, and as \\u0026), and in attributes of a row that is not the
    # gateway's. Path, status, size and time stay word for word.
    four = [f"{S}{k}" for k in "abcd"]
    add("signin-line", sign_in_line(*four), "mask", sign_in_line(R, R, R, R))
    for i, amp in (("signin-json", "&"), ("signin-json-amp", "\\u0026")):
        wrapped = lambda v: '{"stream":"stdout","log":"' + sign_in_line(*v, amp=amp, quote='\\"') + '\\n"}'
        add(i, wrapped(four), "mask", wrapped([R] * 4))
    add("signin-logout", f"GET /logout?id_token_hint={S}&post_logout_redirect_uri=https%3A%2F%2Fa.example HTTP/1.1 302", "mask",
        f"GET /logout?id_token_hint={R}&post_logout_redirect_uri=https%3A%2F%2Fa.example HTTP/1.1 302")
    add("attr-signin", "ok", "mask", "ok",
        {"http.path": f"/sso/redirect_uri?state={S}&session_state={S}&code={S}", "url.query": f"state={S}&session_state={S}&page=2", "first": f"session_state={S}",
         "hint": f"id_token_hint={S}", "phase": "state=ok", "note": "job state=ok"})
    add("n-state", "state=ok, job state=ok; state=done and GET /items?limit=20&page=2 and /x?mystate=1&estate=2&state_name=y&states=3", "clean", None,
        {"phase": "state=ok", "http.path": "/items?limit=20&page=2", "url.query": "limit=20&page=2", "q": "mystate=1&estate=2&states=3"})
    # `state` alone is an ordinary filter and stays; beside code= or session_state= in the same text it goes, on either side and more than once
    add("n-state-open", "GET /items?state=open&page=2 HTTP/1.1 200, exit code=1, zipcode=20100&code_name=x", "clean", None,
        {"http.path": "/items?state=open&page=2", "url.query": "state=open&page=2", "url.full": "https://h/items?page=2&state=open", "note": "exit code=1"})
    add("state-code", f"GET /cb?state={S}&code={S} HTTP/1.1", "mask", f"GET /cb?state={R}&code={R} HTTP/1.1")
    add("code-state", f"GET /cb?CODE={S}&x=1;STATE={S} HTTP/1.1 then /cb?state={S}", "mask", f"GET /cb?CODE={R}&x=1;STATE={R} HTTP/1.1 then /cb?state={R}")
    add("state-session", f"GET /cb?a=1&state={S}&session_state={S}", "mask", f"GET /cb?a=1&state={R}&session_state={R}")
    add("attr-state", "ok", "mask", "ok",
        {"http.path": f"/cb?state={S}&code={S}&page=2", "http.target": f"/cb?session_state={S}&page=2&state={S}", "url.query": f"state={S}&code={S}", "both": f"/a?state={S}&code={S}&state={S}",
         "other": "/items?state=open&page=2"})
    add("attr-code", "ok", "mask", "ok",
        {"http.path": f"/cb?code={S}&state=x", "url.query": f"code={S}&state=x", "saml": f"SAMLResponse={S}&RelayState=r",
         "exit": "code=1", "note": "status code=200", "q2": "zipcode=20100&code_name=x"})
    add("attr-url", "request failed", "mask", "request failed",
        {"url.full": f"https://u:{S}@h.example.com/x?access_token={S}", "http.url": f"https://h/p?refresh_token={S}", "note": "plain",
         "url.query": f"page=1&sig={S}", "first": f"password={S}", "t2": "token_type=bearer&key=v"})
    # NOT COVERED, on purpose and documented (docs/configuration.md): a separator that is itself percent-encoded, and a URL nested inside another
    # URL's parameter. Stored as received, the same as 0.1.56 stores them; if a later release covers them this pins the change.
    add("gap-pct-amp", f"https://h/p?a=1%26token={S}", "gap")
    add("gap-pct-question", f"https://h/r%3Ftoken={S}", "gap")
    add("gap-nested", f"https://h/r?next=https%3A%2F%2Fa.example%2Fp%3Ftoken%3D{S}", "gap")
    # NEGATIVES: nothing here is a credential, and each stored row must equal the unmasked collector's.
    add("n-email", "contact alice@example.com or bob.smith+tag@mail.example.org", "clean")
    add("n-digest", f"pulled registry.example.com/team/app@{SHA} and oci://ghcr.io/org/img@{SHA}", "clean")
    add("n-names", "https://h/p?key=v&codec=1&code_name=x&zipcode=20100&id=9&tokens=ab&mytoken=ab&x_sig=1&token_type=bearer&secrets=1&passwordless=1&design=2", "clean")
    add("n-code-text", "exit code=1, status code=200, GET /items?zipcode=20100 and /x?code_name=x and /y?codec=7 and error code=ENOENT", "clean")
    add("n-plain-url", "https://example.com:8443/a/b?x=1&y=2#top and http://10.0.0.1/", "clean")
    add("n-at-in-path", "https://example.com/users/@me/profile?next=/a@b", "clean")
    add("n-empty-value", "https://h/p?token=&x=1", "clean")
    add("n-no-url", "password=hunter2 token: abc secret@host", "clean")
    add("n-attrs", "ok", "clean", None, {"http.url": "https://h/p?key=v", "mail": "alice@example.com", "image": f"app@{SHA}"})
    # THE REAL LINES: what an agentgateway v1.8.1 proxy printed for a request with a planted credential in the query, taken out of a chart copy that did not remove it
    # (sections CTL, console format, and CTLJSON, JSON format; FIX is the same requests after the removal and needs no case here). Planted values are replaced by this
    # run's own secret. A line with a query must come out with `?<REDACTED>` after the path and nothing else changed; a line without one is stored as it came.
    sect = None
    for ln in (pathlib.Path(__file__).parent / "fixtures" / "gateway-console-lines-v1.8.1.txt").read_text().split("\n"):
        if ln.startswith("### "):
            sect = ln[4:].split(" ::")[0] + "-" + ln.split(" :: ", 1)[1].split(",")[0].split(" (")[0].replace(" ", "-")
            continue
        if not ln or ln.startswith("#") or ln.startswith("(no ") or not sect or not sect.startswith("CTL"):
            continue
        body = re.sub(r"PLANTED[A-Za-z0-9]*", S, ln)
        if "PLANTED" in ln:
            want = re.sub(r'(http\.path=[^\s?]*|"http\.path":"[^"?]*)\?[^\s"]*', lambda m: m.group(1) + "?<REDACTED>", body)
            add("fx-" + sect, body, "mask", want)
        else:
            add("fx-" + sect, body, "clean")
    return c


def ottl_unquote(lit):
    """An OTTL string literal's content as the regular expression it is: a backslash escapes the next character."""
    return re.sub(r"\\(.)", r"\1", lit)


def url_statements(relay):
    """(context, target, pattern, guards) of every statement of the chart's transform processor that masks a query-string credential. guards
    is the list of the where-clause's IsMatch patterns (an `or` of them), [] when the statement has no where clause."""
    out = []
    tr = relay["processors"]["transform"]
    for key in ("log_statements", "trace_statements"):
        for block in tr.get(key) or []:
            for st in block["statements"]:
                if "(?i:state)" in st:   # state_statements
                    continue
                m = re.match(r'replace(?:_all)?_patterns?\(([^,]+), (?:"value", )?"((?:[^"\\]|\\.)*)", "\$\$1\$\$2=<REDACTED>"\)(?: where (.*))?$', st)
                if not m:
                    continue
                guards = [ottl_unquote(g) for g in re.findall(r'IsMatch\([^,]+, "((?:[^"\\]|\\.)*)"\)', m.group(3) or "")]
                if m.group(3) == 'attributes["url.query"] != nil':
                    assert m.group(1) == 'attributes["url.query"]', m.group(1)
                elif m.group(3) and not check(bool(re.fullmatch(r'IsMatch\([^,]+, "(?:[^"\\]|\\.)*"\)(?: or IsMatch\([^,]+, "(?:[^"\\]|\\.)*"\))*', m.group(3))), f"the where clause of a masking statement on {m.group(1)} is a plain guard: {m.group(3)}"):
                    continue
                out.append((block["context"], m.group(1), re.compile(ottl_unquote(m.group(2))), [re.compile(g) for g in guards]))
    return out


SEP_RE = r"(\?|&|;|\\u0026)"
SIGN_RE = SEP_RE + r"(?i:code|session_state)="


def test_state_statements(relay):
    """`state` is masked only beside code= or session_state= in the same text. Read from the rendered config, with Python's re: which statements there are, that
    every one of them carries the condition, and what the pair for attribute values does on each side of a sign-in parameter."""
    print("--- `state` only beside a sign-in parameter")
    S, R = secrets.token_hex(12), "<REDACTED>"
    want = {"log": ["body.string", "attributes", "attributes", 'attributes["url.query"]'], "span": ["attributes", "attributes", 'attributes["url.query"]', "status.message"],
            "spanevent": ["attributes", "attributes", 'attributes["url.query"]']}
    tr = relay["processors"]["transform"]
    for ctx, targets in want.items():
        got = [st for key in ("log_statements", "trace_statements") for b in tr.get(key) or [] if b["context"] == ctx for st in b["statements"] if "(?i:state)" in st]
        parsed = [re.match(r'replace(?:_all)?_patterns?\(([^,]+), (?:"value", )?"((?:[^"\\]|\\.)*)", "([^"]*)"\)(?: where (.*))?$', st) for st in got]
        if not check(all(parsed) and sorted(m.group(1) for m in parsed) == sorted(targets), f"{ctx}: the statements for `state` are the {len(targets)} expected ones ({[m and m.group(1) for m in parsed]})"):
            continue
        pair = []
        for m in parsed:
            target, pat, repl, where = m.group(1), re.compile(ottl_unquote(m.group(2))), re.sub(r"\$\$(\d)", r"\\\1", m.group(3)), m.group(4) or ""
            if target == "attributes":
                pair.append((pat, repl))
                continue
            conds = [ottl_unquote(g) for g in re.findall(r'IsMatch\([^,]+, "((?:[^"\\]|\\.)*)"\)', where)]
            last = SIGN_RE if "url.query" not in target else SIGN_RE.replace("(", "(^|", 1)
            check(bool(conds) and conds[-1] == last and f" and IsMatch({target}, " in where and " or " not in where.rsplit(" and ", 1)[1], f"{ctx} {target}: the condition on the same text stands in the statement")
        def sweep(text):
            for pat, repl in pair:
                text = pat.sub(repl, text)
            return text
        table = {f"/cb?state={S}&code={S}": f"/cb?state={R}&code={S}", f"/cb?code={S}&state={S}&b=2": f"/cb?code={S}&state={R}&b=2", f"/cb?session_state={S}&state={S}": f"/cb?session_state={S}&state={R}",
                 f"/cb?state={S}&session_state={S}&code={S}": f"/cb?state={R}&session_state={S}&code={S}", f"/a?state={S}&code={S}&state={S}": f"/a?state={R}&code={S}&state={R}",
                 f'{{"u":"/cb?a=1\\u0026state={S}\\u0026code={S}"}}': f'{{"u":"/cb?a=1\\u0026state={R}\\u0026code={S}"}}',
                 "/items?state=open&page=2": "/items?state=open&page=2", "state=ok; code=0": "state=ok; code=0", "/x?state=open&zipcode=1&code_name=2": "/x?state=open&zipcode=1&code_name=2",
                 f"/a?state={S}&state={S}&code={S}": f"/a?state={R}&state={S}&code={S}",
                 f"/a?code={S}&state={S}&state={S}": f"/a?code={S}&state={R}&state={S}"}   # the last two are the documented limit
        wrong = [(k, sweep(k)) for k, v in table.items() if sweep(k) != v]
        check(not wrong, f"{ctx} attribute values: {len(table)} texts, `state` goes on either side of a sign-in parameter and stays without one" + (f" (WRONG: {wrong[:2]})" if wrong else ""))


def test_guard_coverage(relay):
    """The `where IsMatch(...)` guard in front of each query-string statement is only a speed-up (it skips the regular expression on a body that cannot
    hold a separator): it must never skip a body the pattern would mask. Checked three ways, with Python's re on the very patterns in the rendered
    config (the same expressions in RE2): every separator form covered passes BOTH the guard and the pattern, for every credential name and its upper
    case; no body the pattern matches fails the guard (all the masking cases' bodies, and every form crossed with prefixes and suffixes); and the forms
    the patterns do NOT cover are the ones documented."""
    test_state_statements(relay)
    print("--- the where guard never skips a body the pattern masks")
    S = secrets.token_hex(12)
    stmts = url_statements(relay)
    guarded = [x for x in stmts if x[3]]
    # 5 statements for the old names (log body, log attribute sweep, span attribute sweep, span status message, span-event sweep) and, for `code`, two more per
    # attribute sweep (a separator-only sweep over every value, and `^code=` over url.query alone): 5 + 3 * 2
    check(len(stmts) == 11 and len(guarded) == 2, f"{len(stmts)} query-string statements found, {len(guarded)} guarded (log body, span status message)")
    forms = {"?": "https://h/p?{n}={S}", "&": "https://h/p?a=1&{n}={S}", ";": "https://h/p?a=1;{n}={S}", "&amp;": "https://h/p?a=1&amp;{n}={S}&amp;b=2",
             "\\u0026 (JSON)": 'https://h/p?a=1\\u0026{n}={S}\\u0026b=2',
             # the same separators with no `?` anywhere in the text: only the separator itself can let the guard through
             "bare &": "x=1&{n}={S}", "bare ;": "x=1;{n}={S}", "bare &amp;": "x=1&amp;{n}={S}", "bare \\u0026": 'x=1\\u0026{n}={S}'}
    def carried(pat):
        """The credential names a statement's alternation `(?i:a|b|c)` lists."""
        return re.search(r"\(\?i:([^)]*)\)", pat.pattern).group(1).split("|")
    for ctx, tgt, pat, guards in stmts:
        if pat.pattern.startswith("(^)"):  # `^code=` over url.query alone: its own test below
            check(tgt == 'attributes["url.query"]' and carried(pat) == WORDS, f"{ctx} {tgt}: the start-of-value form is for `code` and url.query only")
            continue
        for fname, tmpl in forms.items():
            for n in carried(pat):
                for name in (n, n.upper()):
                    body = tmpl.format(n=name, S=S)
                    if not pat.search(body):
                        check(False, f"{ctx} {tgt}: pattern does not mask {fname} / {name}")
                    elif guards and not any(g.search(body) for g in guards):
                        check(False, f"{ctx} {tgt}: the guard SKIPS {fname} / {name}")
        if guards:
            check(True, f"{ctx} {tgt}: every covered form x {len(carried(pat)) * 2} names passes the guard and is masked by the pattern")
    # Every name the tests list is carried by every body statement (log body, status message) and by the attribute sweeps (`code` by its own pair)
    for ctx, tgt, pat, guards in stmts:
        if guards:
            check(sorted(carried(pat)) == sorted(CRED_NAMES), f"{ctx} {tgt}: carries exactly the {len(CRED_NAMES)} names the tests list")
    sweeps = [(c, t, p) for c, t, p, g in stmts if not g and t == "attributes" and not p.pattern.startswith("(^)")]
    for ctx, tgt, pat in sweeps:
        names = carried(pat)
        check(names == WORDS or sorted(names + WORDS) == sorted(CRED_NAMES),
              f"{ctx} attribute sweep: {len(names)} name(s), `code` only in the separator-only sweep ({names[:3]}...)")
        check((names == WORDS) == (not pat.pattern.startswith("(^|")), f"{ctx} attribute sweep: `code` is in the sweep that has no start-of-value form, and only there")
        if names == WORDS:
            check(not any(pat.search(x) for x in ("code=1", "exit code=1", "/x?zipcode=1&codec=2")), f"{ctx} attribute sweep: `code=1` as a value or in a text is not matched")
    # `^code=` over url.query only: matches a value that IS a query starting with code, and nothing a sweep over every attribute would have to
    for ctx, tgt, pat, guards in stmts:
        if pat.pattern.startswith("(^)"):
            check(bool(pat.search(f"code={S}&a=x")) and not pat.search("exit code=1") and not pat.search("a=x&code=1") and not pat.search("codec=1")
                  and not pat.search("code_name=x") , f"{ctx} {tgt}: starts at the value's start, whole name `code`")
    # Property: wherever the pattern matches, the guard matches. Over the masking cases' own bodies and a cross product of forms with context.
    bodies = [body for i, body, attrs, kind, want in mask_cases(S) if kind in ("mask", "gap", "clean", "jwt")]
    ctxs = ["", "Get \"", "(see ", "{\"url\":\"", "x\ny ", "[", "<a href=\""]
    ends = ["", "\"", ")", ".", "&b=2", "#f", " next", "}"]
    for fname, tmpl in forms.items():
        for n in CRED_NAMES[:6]:
            for c in ctxs:
                for e in ends:
                    bodies.append(c + tmpl.format(n=n, S=S) + e)
    for ctx, tgt, pat, guards in guarded:
        skipped = [b for b in bodies if pat.search(b) and not any(g.search(b) for g in guards)]
        check(not skipped, f"{ctx} {tgt}: {len(bodies)} bodies, none the pattern masks that the guard skips" + ("" if not skipped else f" (SKIPPED: {skipped[:2]})"))
    # What is NOT covered, as documented: a percent-encoded separator, and a URL nested in a parameter.
    gaps = {"%26 before the name": f"https://h/p?a=1%26token={S}", "%3F before the name": f"https://h/r%3Ftoken={S}",
            "nested, %3D after the name": f"https://h/r?next=https%3A%2F%2Fa.example%2Fp%3Ftoken%3D{S}"}
    for label, body in gaps.items():
        hit = [ctx for ctx, tgt, pat, guards in stmts if pat.search(body)]
        check(not hit, f"documented gap, not masked: {label}")


def mask_record(i, body, attrs, audit=False):
    scope = attrs.get("__scope__")  # the scope of an access-log row (request, agentgateway.access); the others use their own
    at = [kv("t", i)] + [kv(k, v) for k, v in attrs.items() if k != "__scope__"]
    lr = {"timeUnixNano": now_ns(), "observedTimeUnixNano": now_ns(), "severityNumber": 9, "severityText": "INFO", "body": s(body), "attributes": at}
    if audit:
        lr["attributes"] += [kv("event.name", "audit"), kv("schema.version", "1"), kv("krateo.audit.action", "helm.upgrade")]
        lr["eventName"] = "audit"
    return wrap("masktest", scope or ("github.com/krateo-platformops/core-provider" if audit else "masktest"), lr)


def masked_config(relay, ch, suffix, drop_masking):
    """The chart's own `transform` processor and its own clickhouse / clickhouse/audit exporters, over a logs pipeline each, writing
    tables named with `suffix`. drop_masking removes the statements that mask URLs: what 0.1.56 ran (the diff of 0.1.57 is those)."""
    tr = copy.deepcopy(relay["processors"]["transform"])
    if drop_masking:
        for key in ("log_statements", "trace_statements"):
            for block in tr.get(key) or []:
                block["statements"] = [x for x in block["statements"] if "<REDACTED>" not in x]
    exps = {}
    for name, table in (("clickhouse", "otel_logs"), ("clickhouse/audit", "krateo_audit")):
        e = copy.deepcopy(relay["exporters"][name])
        e["endpoint"] = f"tcp://{ch['host']}:9000"
        e["username"], e["password"] = "ttl", ch["pw"]
        (e.get("sending_queue") or {}).pop("storage", None)
        e["logs_table_name"] = table + suffix
        if "traces_table_name" in e:
            e["traces_table_name"] = e["traces_table_name"] + suffix
        exps[name] = e
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": tr},
            "exporters": exps,
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["clickhouse"]},
                                      "logs/audit": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["clickhouse/audit"]},
                                      "traces": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["clickhouse"]}}}}


def ch_query(ch, q):
    return sh("docker", "exec", ch["name"], "clickhouse-client", "--user", "ttl", f"--password={ch['pw']}", "-q", q, check=False).stdout


def start_ch(net):
    ch = {"name": "maskch-" + uuid.uuid4().hex[:6], "pw": uuid.uuid4().hex}
    ch["host"] = ch["name"]
    sh("docker", "run", "-d", "--name", ch["name"], "--network", net, "-e", "CLICKHOUSE_USER=ttl", "-e", f"CLICKHOUSE_PASSWORD={ch['pw']}", CH_IMAGE)
    for _ in range(90):
        if ch_query(ch, "SELECT 1").strip() == "1":
            return ch
        time.sleep(1)
    raise SystemExit("ClickHouse never answered")


def start_collector(net, image, cfg, work, name):
    work.mkdir(exist_ok=True); os.chmod(work, 0o755)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
    port = free_port()
    sh("docker", "run", "-d", "--name", name, "--network", net, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
    ip = f"127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://{ip}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
            return ip
        except urllib.error.HTTPError:
            return ip
        except OSError:
            time.sleep(0.5)
    raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "40", name, check=False).stderr[-3000:])


def post(ip, req):
    urllib.request.urlopen(urllib.request.Request(f"http://{ip}/v1/logs", data=json.dumps(req).encode(),
                           headers={"content-type": "application/json"}, method="POST"), timeout=20).read()


def test_url_masking(root):
    """Credentials inside URLs are masked before storage, through the real collector into a real ClickHouse (the chart's own transform
    processor and exporters). A second collector runs the same config without the masking statements, which is 0.1.56's, and writes beside
    it: the same records leak there, and the rows of everything that holds no credential are byte for byte the same in both."""
    print("--- credentials in URLs: through the collector into ClickHouse, before (0.1.56's statements) and after")
    relay, image = render(root, False)
    S = secrets.token_hex(12)  # generated here, never written to the repository
    cases = mask_cases(S)
    net = "masknet-" + uuid.uuid4().hex[:6]
    work = pathlib.Path(tempfile.mkdtemp(prefix="mask-"))
    os.chmod(work, 0o755)
    names = []
    sh("docker", "network", "create", net)
    try:
        ch = start_ch(net)
        names.append(ch["name"])
        # The collectors create no table (0.1.64): the chart's own schema Job makes them; the "before" collector writes beside them, to copies
        # (same engine, TTL and settings) named with the suffix. The table names are read from the rendered exporters.
        import chart_schema
        rc_, log_ = chart_schema.make_tables(ch["name"], root, "ttl", ch["pw"])
        check(rc_ == 0, f"the schema Job's script made the collector tables ({log_.strip()[-200:] if rc_ else 'ok'})")
        if rc_ != 0:
            return
        exp_ = relay["exporters"]
        tables = sorted({exp_["clickhouse"]["logs_table_name"], exp_["clickhouse"]["traces_table_name"], exp_["clickhouse/audit"]["logs_table_name"]})
        for t_ in tables:
            ok_ = "" == ch_query(ch, f"CREATE TABLE default.{t_}_before AS default.{t_}") and ch_query(ch, f"EXISTS TABLE default.{t_}_before").strip() == "1"
            check(ok_, f"(setup) default.{t_}_before, a copy of the chart's table, for the collector without the masking statements")
        ips = {}
        for tag, suffix, drop in (("after", "", False), ("before", "_before", True)):
            nm = f"mask{tag}-" + uuid.uuid4().hex[:6]
            names.append(nm)
            ips[tag] = start_collector(net, image, masked_config(relay, ch, suffix, drop), work / tag, nm)
        for tag, ip in ips.items():
            for i, body, attrs, kind, want in cases:
                post(ip, mask_record(i, body, attrs))
            # the audit record: governed attributes, event.name and scope, with no credential in it
            post(ip, mask_record("audit-clean", "helm.upgrade composition", {}, audit=True))
            post(ip, mask_record("audit-leak", f"helm upgrade failed: https://u:{S}@repo.example.com/charts?access_token={S}", {}, audit=True))
        for tag, ip in ips.items():  # spans: url.full / http.url / url.query attributes, the status message, and a span event
            tid = uuid.uuid4().hex
            span = {"traceId": tid, "spanId": uuid.uuid4().hex[:16], "name": "GET upstream", "kind": 3, "startTimeUnixNano": now_ns(), "endTimeUnixNano": now_ns(),
                    "attributes": [kv("url.full", f"https://u:{S}@api.example.com/v1/x?access_token={S}&a=1"), kv("url.query", f"code={S}&sig={S}&b=2"),
                                   kv("http.url", "https://api.example.com/p?key=v&codec=1"), kv("peer", "alice@example.com"),
                                   kv("http.target", f"/cb?code={S}&state=x"), kv("saml", f"SAMLResponse={S}&RelayState=r"),
                                   kv("exit", "code=1"), kv("zip", "zipcode=20100&code_name=x")],
                    "status": {"code": 2, "message": f'Get "https://svc:{S}@h.example.com/y?password={S}": dial tcp: timeout'},
                    "events": [{"timeUnixNano": now_ns(), "name": "exception", "attributes": [kv("exception.message", f"postgres://app:{S}@db:5432/x"), kv("exception.type", "error")]}]}
            req = {"resourceSpans": [{"resource": {"attributes": [kv("service.name", "masktest")]}, "scopeSpans": [{"scope": {"name": "masktest"}, "spans": [span]}]}]}
            urllib.request.urlopen(urllib.request.Request(f"http://{ip}/v1/traces", data=json.dumps(req).encode(),
                                   headers={"content-type": "application/json"}, method="POST"), timeout=20).read()
            # a client's span for the return of a sign-in: url.full, a url.query that begins with `state`, the status message and an event
            full = f"https://app.example.test/sso/redirect_uri?state={S}&session_state={S}&page=2"
            sreq = {"resourceSpans": [{"resource": {"attributes": [kv("service.name", "masktest")]}, "scopeSpans": [{"scope": {"name": "masktest"}, "spans": [
                {"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": "GET signin", "kind": 3, "startTimeUnixNano": now_ns(), "endTimeUnixNano": now_ns(),
                 "attributes": [kv("url.full", full), kv("url.query", f"state={S}&session_state={S}&page=2"), kv("phase", "state=ok"), kv("http.url", "https://h.example/items?state=open&page=2")],
                 "status": {"code": 2, "message": f'Get "{full}": EOF'},
                 "events": [{"timeUnixNano": now_ns(), "name": "exception", "attributes": [kv("exception.message", f"POST /authenticate?session_code={S}&tab_id=z")]}]}]}]}]}
            urllib.request.urlopen(urllib.request.Request(f"http://{ip}/v1/traces", data=json.dumps(sreq).encode(),
                                   headers={"content-type": "application/json"}, method="POST"), timeout=20).read()
            # the agent gateway's SERVER spans: the whole query goes (kind 2 = server, 3 = client)
            gws = [("gws-v15", 2, {"http.path": f"/cb?code={S}&state=x", "gateway": "default/default", "http.referer": f"https://a.example/x?y={S}", "http.status": "302"}),
                   ("gws-v16", 2, {"url.path": "/cb", "url.query": f"code={S}&state=x&id_token_hint=opaque{S}", "gateway": "default/default",
                                   "http.request.header.referer": f"https://a.example/x?y={S}", "url.full": f"https://app.example.com/cb?code={S}", "http.response.status_code": "302"}),
                   ("gws-v15-no-gateway-key", 2, {"http.path": f"/items?key={S}"}),
                   ("gws-other-server", 2, {"url.path": "/items", "url.query": "limit=20"}),
                   ("gws-other-client", 3, {"url.path": "/items", "url.query": "limit=20", "gateway": "default/default", "http.path": "/items"}),
                   ("gws-v16-empty-query", 2, {"url.path": "/ready", "url.query": "", "gateway": "default/default"})]
            greq = {"resourceSpans": [{"resource": {"attributes": [kv("service.name", "krateo-agent-gateway")]}, "scopeSpans": [{"scope": {"name": "agentgateway"}, "spans": [
                {"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": n, "kind": k, "startTimeUnixNano": now_ns(), "endTimeUnixNano": now_ns(),
                 "attributes": [kv(a, v) for a, v in at.items()]} for n, k, at in gws]}]}]}
            urllib.request.urlopen(urllib.request.Request(f"http://{ip}/v1/traces", data=json.dumps(greq).encode(),
                                   headers={"content-type": "application/json"}, method="POST"), timeout=20).read()
        want_rows = len(cases) + 2
        rows = {}
        for _ in range(60):
            rows = {}
            for tag, suffix in (("after", ""), ("before", "_before")):
                for table in ("otel_logs", "krateo_audit"):
                    # a real console line holds TABs, which are the column separator here: the body is read with each TAB as <TAB>
                    out = ch_query(ch, f"SELECT LogAttributes['t'], replaceAll(Body, char(9), '<TAB>'), toJSONString(LogAttributes), ScopeName, SeverityText, "
                                       f"toJSONString(ResourceAttributes) FROM default.{table}{suffix} ORDER BY LogAttributes['t'] FORMAT TSVRaw")
                    rows[(tag, table)] = {l.split("\t")[0]: l.split("\t") for l in out.splitlines() if l}
            if all(len(r) >= want_rows for r in rows.values()):
                break
            time.sleep(1)
        for key, r in rows.items():
            check(len(r) >= want_rows, f"{key[0]} {key[1]}: every record arrived ({len(r)}/{want_rows})")
        if any(len(r) < want_rows for r in rows.values()):
            print("     stopping here: rows are missing, so the comparisons below would only repeat it")
            return
        for table in ("otel_logs", "krateo_audit"):
            a, b = rows[("after", table)], rows[("before", table)]
            for i, body, attrs, kind, want in cases + [("audit-clean", "", {}, "clean", None), ("audit-leak", "", {}, "mask", None)]:
                ra, rb = a.get(i), b.get(i)
                if ra is None or rb is None:
                    check(False, f"{table} {i}: row missing"); continue
                if kind == "mask":
                    check(S not in "\t".join(ra[1:]), f"{table} {i}: the secret is not stored once masking is on")
                    check(S in "\t".join(rb[1:]), f"{table} {i}: the same record leaks the secret on 0.1.56's statements (the control)")
                    if want is not None:
                        check(ra[1] == want.replace("\t", "<TAB>"), f"{table} {i}: the body is exactly the masked one ({ra[1][:110]!r})")
                elif kind == "jwt":
                    # a signed token is caught by the JWT rule, which 0.1.56 already had: neither collector stores it, and the gateway rule adds the rest of the query
                    check(S not in "\t".join(ra[1:]) and S not in "\t".join(rb[1:]),
                          f"{table} {i}: a signed token (eyJ...) is stored by neither collector: the JWT rule alone catches it")
                    if want is not None:
                        check(ra[1] == want.replace("\t", "<TAB>"), f"{table} {i}: the body is exactly the expected one ({ra[1][:110]!r})")
                elif kind == "gap":
                    check(ra == rb and S in "\t".join(ra[1:]), f"{table} {i}: NOT covered (documented): stored as received, the same as without masking")
                else:
                    check(ra == rb, f"{table} {i}: stored byte for byte as without masking (body, attributes, scope, severity, resource)")
        spans = {}
        for tag, suffix in (("after", ""), ("before", "_before")):
            for _ in range(60):
                out = ch_query(ch, f"SELECT toJSONString(SpanAttributes), StatusMessage, toJSONString(Events.Attributes) FROM default.otel_traces{suffix} WHERE SpanName = 'GET upstream' FORMAT TSVRaw")
                if out.strip():
                    break
                time.sleep(1)
            spans[tag] = out.strip().split("\t")
        check(len(spans["after"]) == 3 and len(spans["before"]) == 3, "spans arrived on both collectors")
        if len(spans["after"]) == 3 and len(spans["before"]) == 3:
            check(S not in "".join(spans["after"]), "spans: the secret is stored nowhere (attributes, status message, event attributes) once masking is on")
            check(all(S in x for x in spans["before"]), f"spans: all three places leak on 0.1.56's statements (the control): {[(S in x, x[:90]) for x in spans['before']]}")
            sa = json.loads(spans["after"][0])
            check(sa.get("url.full") == "https://<REDACTED>@api.example.com/v1/x?access_token=<REDACTED>&a=1" and sa.get("url.query") == "code=<REDACTED>&sig=<REDACTED>&b=2"
                  and sa.get("http.url") == "https://api.example.com/p?key=v&codec=1" and sa.get("peer") == "alice@example.com", f"spans: masked values exact, others kept ({sa})")
            check(sa.get("http.target") == "/cb?code=<REDACTED>&state=<REDACTED>" and sa.get("saml") == "SAMLResponse=<REDACTED>&RelayState=r"
                  and sa.get("exit") == "code=1" and sa.get("zip") == "zipcode=20100&code_name=x",
                  f"spans: the sign-in code in a path and in url.query, the `state` beside it and a SAMLResponse are masked; `code=1` as a whole value and zipcode/code_name are untouched ({sa})")
        sign = {}
        for tag, suffix in (("after", ""), ("before", "_before")):
            for _ in range(60):
                out = ch_query(ch, f"SELECT toJSONString(SpanAttributes), StatusMessage, toJSONString(Events.Attributes) FROM default.otel_traces{suffix} WHERE SpanName = 'GET signin' FORMAT TSVRaw")
                if out.strip():
                    break
                time.sleep(1)
            sign[tag] = out.strip().split("\t")
        if check(all(len(v) == 3 for v in sign.values()), "the span of a sign-in arrived on both collectors"):
            R = "<REDACTED>"
            at, msg, ev = json.loads(sign["after"][0]), sign["after"][1], sign["after"][2]
            want = f"https://app.example.test/sso/redirect_uri?state={R}&session_state={R}&page=2"
            check(at == {"url.full": want, "url.query": f"state={R}&session_state={R}&page=2", "phase": "state=ok", "http.url": "https://h.example/items?state=open&page=2"}
                  and msg == f'Get "{want}": EOF' and f"/authenticate?session_code={R}&tab_id=z" in ev and S not in "".join(sign["after"]),
                  f"span of a sign-in: its parameters are masked in the attributes, the status message and the event, the rest stays ({sign['after']})")
            check(all(S in x for x in sign["before"]), "span of a sign-in: all three places hold the values without the statements (the control)")
        # the gateway's server spans
        gsp = {}
        for tag, suffix in (("after", ""), ("before", "_before")):
            for _ in range(60):
                out = ch_query(ch, f"SELECT SpanName, toJSONString(SpanAttributes) FROM default.otel_traces{suffix} WHERE SpanName LIKE 'gws-%' ORDER BY SpanName FORMAT TSVRaw")
                if len(out.strip().splitlines()) >= 6:
                    break
                time.sleep(1)
            gsp[tag] = {l.split("\t")[0]: json.loads(l.split("\t")[1]) for l in out.splitlines() if l}
        check(all(len(v) == 6 for v in gsp.values()), f"gateway spans arrived on both collectors ({[len(v) for v in gsp.values()]})")
        ga = gsp["after"]
        if len(ga) == 6:
            check(ga["gws-v15"].get("http.path") == "/cb?<REDACTED>" and ga["gws-v15"].get("http.referer") == "https://a.example/x?<REDACTED>"
                  and ga["gws-v15"].get("http.status") == "302" and ga["gws-v15"].get("gateway") == "default/default" and S not in json.dumps(ga["gws-v15"]),
                  f"gateway server span (http.path): the whole query of the path and of the referer is gone, the path and the rest stay ({ga['gws-v15']})")
            check(ga["gws-v16"].get("url.query") == "<REDACTED>" and ga["gws-v16"].get("url.path") == "/cb" and ga["gws-v16"].get("url.full") == "https://app.example.com/cb?<REDACTED>"
                  and ga["gws-v16"].get("http.request.header.referer") == "https://a.example/x?<REDACTED>" and S not in json.dumps(ga["gws-v16"]),
                  f"gateway server span (1.6 keys): url.query replaced whole (an id_token_hint with it), url.full and the referer lose their query, url.path stays ({ga['gws-v16']})")
            check(ga["gws-v15-no-gateway-key"].get("http.path") == "/items?<REDACTED>",
                  f"a server span with an http.path and no gateway attribute loses its query too (the http.path form is recognised by itself) ({ga['gws-v15-no-gateway-key']})")
            check(ga["gws-other-server"] == {"url.path": "/items", "url.query": "limit=20"},
                  f"another service's server span with a url.query and no gateway attribute is left alone ({ga['gws-other-server']})")
            check(ga["gws-other-client"].get("url.query") == "limit=20" and ga["gws-other-client"].get("http.path") == "/items",
                  f"a CLIENT span is never touched, gateway attribute or not ({ga['gws-other-client']})")
            check(ga["gws-v16-empty-query"].get("url.query") == "", f"an empty url.query stays empty ({ga['gws-v16-empty-query']})")
        gb = gsp["before"]
        check(len(gb) == 6 and S in json.dumps(gb.get("gws-v15")) and S in json.dumps(gb.get("gws-v16")),
              "gateway spans leak the secret on 0.1.56's statements (the control)")
        # the attribute case: only the credential-bearing values change, the other attribute stays
        ra = rows[("after", "otel_logs")]["attr-url"]
        la = json.loads(ra[2])
        check(la.get("url.full") == "https://<REDACTED>@h.example.com/x?access_token=<REDACTED>" and la.get("http.url") == "https://h/p?refresh_token=<REDACTED>"
              and la.get("note") == "plain" and la.get("url.query") == "page=1&sig=<REDACTED>" and la.get("first") == "password=<REDACTED>"
              and la.get("t2") == "token_type=bearer&key=v", f"attribute values masked (a query string without its `?` too), the others kept ({la})")
        gwrow = lambda i: json.loads(rows[("after", "otel_logs")][i][2])
        g15, g16, gh, gj = gwrow("gwr-v15"), gwrow("gwr-v16"), gwrow("gwr-id-token-hint"), gwrow("gwr-jwt-key")
        check(g15.get("http.path") == "/cb?<REDACTED>" and g15.get("http.referer") == "https://app.example.com/login?<REDACTED>"
              and g15.get("http.status") == "302" and g15.get("src.addr") == "10.0.0.1:50122" and g15.get("gateway") == "default/default",
              f"gateway row (scope request): the whole query of http.path and of the referer is gone, the path, the host and every other attribute stay ({g15})")
        check(g16.get("url.query") == "<REDACTED>" and g16.get("url.path") == "/cb" and g16.get("http.request.header.referer") == "https://a.example/x?<REDACTED>"
              and g16.get("http.response.status_code") == "302" and g16.get("client.address") == "10.0.0.1",
              f"gateway row (scope agentgateway.access, 1.6 keys): url.query is replaced whole, url.path and the rest stay ({g16})")
        check(gh.get("http.path") == "/logout?<REDACTED>" and gj.get("http.path") == "/events?<REDACTED>",
              f"gateway row: id_token_hint and a signed key= go with the rest of the query ({gh.get('http.path')}, {gj.get('http.path')})")
        lc = json.loads(rows[("after", "otel_logs")]["attr-code"][2])
        check(lc.get("http.path") == "/cb?code=<REDACTED>&state=<REDACTED>" and lc.get("url.query") == "code=<REDACTED>&state=<REDACTED>"
              and lc.get("saml") == "SAMLResponse=<REDACTED>&RelayState=r" and lc.get("exit") == "code=1" and lc.get("note") == "status code=200"
              and lc.get("q2") == "zipcode=20100&code_name=x",
              f"log attributes: a code in http.path (v1.5 key) and in url.query (v1.6 key) is masked with the `state` beside it, `code=1` and `status code=200` as whole values and zipcode/code_name are untouched ({lc})")
        ls = json.loads(rows[("after", "otel_logs")]["attr-signin"][2])
        check(ls == {**ls, "http.path": "/sso/redirect_uri?state=<REDACTED>&session_state=<REDACTED>&code=<REDACTED>", "url.query": "state=<REDACTED>&session_state=<REDACTED>&page=2",
                     "first": "session_state=<REDACTED>", "hint": "id_token_hint=<REDACTED>", "phase": "state=ok", "note": "job state=ok"},
              f"log attributes: the parameters of a sign-in are masked on a row that is not the gateway's, the path stays, `state=ok` stays ({ls})")
        lt = json.loads(rows[("after", "otel_logs")]["attr-state"][2])
        check(lt == {**lt, "http.path": "/cb?state=<REDACTED>&code=<REDACTED>&page=2", "http.target": "/cb?session_state=<REDACTED>&page=2&state=<REDACTED>", "url.query": "state=<REDACTED>&code=<REDACTED>",
                     "both": "/a?state=<REDACTED>&code=<REDACTED>&state=<REDACTED>", "other": "/items?state=open&page=2"},
              f"log attributes: `state` goes beside code= or session_state= in the same value, and stays in the value that has neither ({lt})")
        ra = rows[("after", "krateo_audit")]["audit-clean"]
        check(ra[3] == "github.com/krateo-platformops/core-provider" and json.loads(ra[2]).get("event.name") == "audit"
              and json.loads(ra[2]).get("krateo.audit.action") == "helm.upgrade", "audit record: scope, event.name and governed attributes unchanged")
    finally:
        sh("docker", "rm", "-f", *names, check=False)
        sh("docker", "network", "rm", net, check=False)
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------------- CPU cost of the masking --
def bench_masking(root, records=200_000, per_post=1000, repeats=3):
    """CPU seconds the collector spends (its own otelcol_process_cpu_seconds) on `records` log records through otlp -> the chart's
    `transform` -> nop, with and without the URL-masking statements, interleaved so machine noise lands on both. Two loads: pod-log
    lines of a few hundred bytes of which 3% quote a URL (query string, no credential), and the worst case, every line quoting one
    with credentials. Run: ONLY=bench python3 tests/otlp-log-routing-docker.py. Not part of CI."""
    print("--- CPU cost of the URL-credential statements")
    print("TSV\tload\trun\trecords\tcpu_s_without\tcpu_s_with\tus_per_record_added")
    relay, image = render(root, False)
    line = ('{"level":"info","ts":"2026-12-21T10:00:00.123Z","logger":"controller.composition","msg":"reconcile finished",'
            '"namespace":"tenant-a","name":"web-%d","generation":7,"durationMs":%d,"requeueAfter":"30s","result":"ok"}')
    url = ('{"level":"error","ts":"2026-12-21T10:00:00.123Z","logger":"client","msg":"Get \\"https://svc:%s@api.example.com/v1/items?page=%d&access_token=%s&sort=asc\\": '
           'dial tcp 10.0.0.%d:443: i/o timeout","attempt":%d}')
    secret = secrets.token_hex(12)

    def batch(mix, n0):
        recs = []
        for k in range(per_post):
            i = n0 + k
            body = (url % (secret, i, secret, i % 250, i % 7)) if (mix == "all" or (mix == "3pct" and i % 33 == 0)) else (line % (i, i % 900))
            recs.append({"timeUnixNano": now_ns(), "severityNumber": 9, "body": s(body), "attributes": [kv("logger", "controller")]})
        return {"resourceLogs": [{"resource": {"attributes": [kv("service.name", "bench")]}, "scopeLogs": [{"scope": {"name": "b"}, "logRecords": recs}]}]}

    def cpu(port):
        text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        for l in text.splitlines():
            if l.startswith(("otelcol_process_cpu_seconds ", "otelcol_process_cpu_seconds{")):
                return float(l.split()[-1])
        raise SystemExit("no otelcol_process_cpu_seconds in the collector's metrics")

    def one(drop, mix):
        tr = copy.deepcopy(relay["processors"]["transform"])
        if drop:
            # the URL-masking statements are in whichever blocks hold them (the block order changes with the chart); the statements of other
            # masks that also write <REDACTED> (the forwarded chain) stay, so that "without" differs from "with" by the URL masking only
            for blk in tr["log_statements"]:
                blk["statements"] = [x for x in blk.get("statements", []) if "REDACTED>" not in x or "source_xff" in x]
            tr["log_statements"] = [blk for blk in tr["log_statements"] if blk["statements"]]
        ports = []
        for _ in range(2):
            ports.append(free_port())
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": tr}, "exporters": {"nop": {}},
               "service": {"telemetry": {"metrics": {"level": "normal", "readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                           "pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["nop"]}}}}
        work = pathlib.Path(tempfile.mkdtemp(prefix="bench-")); os.chmod(work, 0o755)
        (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
        name = "maskbench-" + uuid.uuid4().hex[:6]
        try:
            sh("docker", "run", "-d", "--name", name, "--cpus=2", "-p", f"127.0.0.1:{ports[0]}:4318", "-p", f"127.0.0.1:{ports[1]}:8888",
               "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
            for _ in range(120):
                try:
                    cpu(ports[1]); break
                except OSError:
                    time.sleep(0.5)
            ip = f"127.0.0.1:{ports[0]}"
            for n in range(20):  # warm-up: JIT-free, but the regexps compile and the heap settles
                post(ip, batch(mix, n * per_post))
            time.sleep(2)
            c0 = cpu(ports[1])
            for n in range(records // per_post):
                post(ip, batch(mix, n * per_post))
            time.sleep(2)
            return cpu(ports[1]) - c0
        finally:
            sh("docker", "rm", "-f", name, check=False)
            shutil.rmtree(work, ignore_errors=True)

    for mix in ("3pct", "all"):
        res = {"before": [], "after": []}
        for _ in range(repeats):
            for tag, drop in (("before", True), ("after", False)):
                res[tag].append(one(drop, mix))
        b, a = sorted(res["before"])[len(res["before"]) // 2], sorted(res["after"])[len(res["after"]) // 2]
        for k, (rb, ra) in enumerate(zip(res["before"], res["after"]), 1):  # one TSV row per paired run, for hack/measure-url-masking-cost.sh
            print(f"TSV\t{mix}\trun{k}\t{records}\t{rb:.3f}\t{ra:.3f}\t{(ra - rb) / records * 1e6:.2f}")
        print(f"TSV\t{mix}\tmedian\t{records}\t{b:.3f}\t{a:.3f}\t{(a - b) / records * 1e6:.2f}")
        print(f"BENCH {mix}: {records} records; collector CPU seconds, median of {repeats}: before {b:.2f} (runs {[round(x, 2) for x in res['before']]}), "
              f"after {a:.2f} (runs {[round(x, 2) for x in res['after']]}); +{(a / b - 1) * 100:.1f}%  (+{(a - b) / records * 1e6:.2f} us per record)")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    if os.environ.get("ONLY") == "bench":
        bench_masking(root)
        sys.exit(0)
    if os.environ.get("ONLY") == "guard":  # no docker: the guard-coverage property alone
        test_guard_coverage(render(root, False)[0])
        print(f"\n{len(FAILS)} failed")
        sys.exit(1 if FAILS else 0)
    if os.environ.get("ONLY") == "masking":  # the URL-credential suite alone (used for mutation checks)
        test_guard_coverage(render(root, False)[0])
        test_url_masking(root)
        print(f"\n{len(FAILS)} failed")
        sys.exit(1 if FAILS else 0)
    for child in (False, True):
        run(root, child)
    run(root, False, sources=True)
    for sources in (False, True):
        run(root, False, sources=sources, packed=True)
    test_created_ttl(root)
    test_guard_coverage(render(root, False)[0])
    test_url_masking(root)
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
