#!/usr/bin/env python3
"""Two bounds on the agent gateway's access-log row (otel-collector-daemonset 0.1.68): labels of a counter come from fixed lists, and every text of the
row has a length limit.

The chart is rendered and its own pipelines run as rendered (the ClickHouse exporters become file exporters, k8sattributes is left out, the one count
connector of the excluded hops is kept): logs/gateway (the row in otel_logs), logs/gateway-audit (krateo_audit), logs/gateway-audit-excluded and
metrics/gateway-audit-excluded (the counter). Checks:
  1. LABELS. 600 excluded MCP requests with 600 methods that are not in the list and 400 requests with no route and 400 HTTP methods that are not in
     the list give the counter ONE series for each protocol, the label "other"; listed methods (tools/list, GET) keep their name; an empty label
     stays empty; the count adds up to the 1,000 plus the listed ones. The row in otel_logs keeps the text.
  2. LENGTHS. In the row of the gateway: tool, gen_ai.tool.name and gen_ai.prompt.name are cut at 128 bytes, a2a.method, a2a.result.kind and a2a.context.id at 64 characters with the marker (a2a.task.state is a listed state or other), gen_ai.request.model and agw.ai.original_model at 256, error at 1,024,
     mcp.resource.uri at 1,024 after everything from the first "?" is removed, mcp.method.name at 128, each with "...TRUNCATED"; a text exactly at its limit is unchanged;
     the audit record's krateo.audit.gateway.mcp_tool is the cut tool name. A row of another program (no attribute gateway) is not touched.
     A value that was cut by characters (it ends with the mark and has at most 4 x limit + 12 bytes: four-byte characters) is left byte for byte;
     a value that carries the mark but has more bytes than that is cut; a cut inside a multi-byte character is the same as user_agent.original's.
  3. mcp.session.id is "sha256:" and the first 16 hex characters of its SHA-256 (computed here, with hashlib), a value of exactly that form is left, and the
     original is nowhere in the row or the audit record.
  5. ERROR TEXT. The error text is masked, then cut: the detail of a parse error ("failed to parse ..." and "response body failed ...": everything after the
     first ":" that follows) is replaced by "(detail withheld)" in the row and in the audit record; an ordinary text and a text that already ends so are as they
     were; a token across the border at 1,024 bytes is masked before the cut. A control runs the cuts first and must store the start of the token.
  4. CONTROL: without the processor of the labels and the block of the bounds, the same requests give 1,000 or more series, full-length texts and the
     session id as sent (the test sees what it looks for).
ONLY=bench python3 tests/gateway-row-bounds-docker.py: the collector's CPU per gateway row with and without the block of the bounds. Not part of CI.

The limits are held by the block of the shared `transform` in values.yaml and by LIMITS below.
Run: python3 tests/gateway-row-bounds-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402
from agentgateway_access_log_v16 import one_packet  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
FAILS = []
LABEL = ""
LIMITS = {"tool": 128, "mcp.method.name": 128, "gen_ai.tool.name": 128, "gen_ai.prompt.name": 128, "gen_ai.request.model": 256, "agw.ai.original_model": 256, "error": 1024, "mcp.resource.uri": 1024}  # in bytes; the method's 32 characters are in METHODS
LISTED_MCP, LISTED_HTTP = "tools/list", "GET"


def check(cond, msg):
    msg = f"[{LABEL}] {msg}" if LABEL else msg
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def render(root):
    require_vendored(str(root / CHART))
    out = sh("helm", "template", "gate", str(root / CHART), "-n", "krateo-system").stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return ottl_text.load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def bounds_blocks(tr):
    """The blocks of the bounds: the texts of the row and mcp.session.id, and the cut of the stored console line (the bench and the control take out both)."""
    return [b for b in tr.get("log_statements") or [] if any("mcp.session.id" in s or "16384" in s or ("FFFD" in s and "body.string" in s) for s in b.get("statements", []))]


def build_config(relay, drop, cut_first=False):
    """The pipelines as rendered; with drop, the processor of the labels and the block of the bounds are taken out (the control)."""
    svc = relay["service"]["pipelines"]
    names = ("logs/gateway", "logs/gateway-audit", "logs/gateway-audit-excluded", "metrics/gateway-audit-excluded")
    pipes = {}
    for n in names:
        if n not in svc:
            raise SystemExit(f"the rendered config has no pipeline {n}")
        p = copy.deepcopy(svc[n])
        p["processors"] = [x for x in p.get("processors", []) if x != "k8sattributes" and not (drop and x == "transform/gateway-excluded-labels")]
        p["exporters"] = [{"clickhouse": "file/otel", "clickhouse/audit": "file/audit", "clickhouse/metrics": "file/metrics"}.get(e, e) for e in p["exporters"]]
        pipes[n] = p
    # the pipeline logs/gateway drops a row without the attribute gateway (filter/gateway-access-log), so a row of another program is read after the shared transform alone
    pipes["logs/other"] = {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file/other"]}
    used = {x for p in pipes.values() for x in p["processors"]}
    pc = {k: copy.deepcopy(v) for k, v in relay["processors"].items() if k in used}
    if drop:
        tr = pc["transform"]
        tr["log_statements"] = [b for b in tr["log_statements"] if b not in bounds_blocks(tr)]
    if cut_first:  # the control for the order: the cuts run before the masks
        tr = pc["transform"]
        tr["log_statements"] = bounds_blocks(tr) + [b for b in tr["log_statements"] if b not in bounds_blocks(tr)]
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": pc,
            "connectors": {k: v for k, v in relay["connectors"].items() if k == "count/gateway-audit-excluded"},
            "exporters": {f"file/{n}": {"path": f"/out/{n}.jsonl", "flush_interval": "1s"} for n in ("otel", "audit", "metrics", "other")},
            "service": {"pipelines": pipes}}


# ----------------------------------------------------------------------------------- records --
def sv(v):
    return {"stringValue": v}


def request(attrs, ts, gateway=True, scope="request", body=None):
    """One OTLP request with one record in the form of the gateway's access log (scope request; agentgateway.access with a title for the 1.6+ shape)."""
    at = {"gateway": "default/default", "listener": "listener0", "src.addr": "10.244.0.10:50256", "http.method": "POST", "http.version": "HTTP/1.1",
          "http.status": 200, "duration": "5ms", "user": "alice", "team": "devs", "principal": "human", "user_agent": "made-up/1",
          "backend_host": "kagent-controller.krateo-system.svc:8083"}
    if not gateway:
        at.pop("gateway")
    at.update(attrs)
    al = [{"key": k, "value": ({"intValue": str(v)} if isinstance(v, int) else sv(v))} for k, v in at.items() if v is not None]
    lr = {"timeUnixNano": str(ts), "observedTimeUnixNano": str(ts), "severityNumber": 9, "severityText": "INFO", "body": sv(body) if body else {}, "attributes": al}
    return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": sv("agentgateway")}]},
                              "scopeLogs": [{"scope": {"name": scope}, "logRecords": [lr]}]}]}


def attrs_of(lr):
    return {a["key"]: (next(iter(a["value"].values())) if a.get("value") else None) for a in lr.get("attributes", [])}


A2A_ROUTE = "krateo-system/agentgateway-policies-a2a"
MCP_ROUTE = "krateo-system/agentgateway-policies-mcp"
MARK = "...TRUNCATED"
EMOJI = "\U0001F600"
GW_CUT = EMOJI * 128 + MARK
SESSION = "mcp-session-0123456789abcdef-secret"
LONG_URI_TAIL = "u" * 1200
LONG_METHOD = "M" * 300
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "agentgateway-1.8.1-methods.otlp.jsonl"  # recorded from agentgateway 1.8.1 with made-up requests
A2A_METHODS = ["message/send", "message/stream", "tasks/get", "tasks/list", "tasks/cancel", "tasks/resubscribe", "tasks/pushNotificationConfig/get", "tasks/pushNotificationConfig/set",
               "tasks/pushNotificationConfig/list", "tasks/pushNotificationConfig/delete", "agent/getAuthenticatedExtendedCard", "SendMessage", "SendStreamingMessage", "GetTask", "ListTasks",
               "CancelTask", "SubscribeToTask", "GetTaskPushNotificationConfig", "CreateTaskPushNotificationConfig", "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig",
               "GetExtendedAgentCard", "unknown"]
A2A_STATES = ["submitted", "working", "input-required", "completed", "canceled", "failed", "rejected", "auth-required", "unknown"]
A2A_STATES += ["TASK_STATE_" + x for x in ("UNSPECIFIED", "SUBMITTED", "WORKING", "COMPLETED", "FAILED", "CANCELED", "INPUT_REQUIRED", "REJECTED", "AUTH_REQUIRED")] + [""]
FREE = ("a2a.method", "a2a.result.kind", "a2a.context.id")
# id -> (attributes sent, stored). Without a route, so each is counted under its method and none becomes an audit record.
A2A = {f"a2a-name-{i}": ({"a2a.method": m, "a2a.task.state": A2A_STATES[i % len(A2A_STATES)]},) * 2 for i, m in enumerate(A2A_METHODS)}
A2A["a2a-long"] = ({**{k: "Z" * 20000 for k in FREE}, "a2a.task.state": "S" * 20000}, {**{k: "Z" * 52 + MARK for k in FREE}, "a2a.task.state": "other"})
A2A["a2a-64"] = ({k: "Z" * 64 for k in FREE},) * 2
A2A["a2a-65"] = ({k: "Z" * 65 for k in FREE}, {k: "Z" * 52 + MARK for k in FREE})
A2A["a2a-nearly"] = ({"a2a.method": "tasks/getX", "a2a.task.state": "completed "}, {"a2a.method": "tasks/getX", "a2a.task.state": "other"})
A2A["a2a-multibyte"] = ({k: EMOJI * 70 for k in FREE}, {k: EMOJI * 52 + MARK for k in FREE})
# id -> (attributes, title sent, http.method stored, title stored). All without a route, so each is counted and none becomes an audit record.
METHODS = {
    "method-long": ({"http.method": LONG_METHOD, "http.request.method": LONG_METHOD, "http.request.method_original": LONG_METHOD}, LONG_METHOD + " /typed/v1/models 404",
                    "M" * 32 + MARK, "M" * 32 + MARK + " /typed/v1/models 404"),
    "method-at-limit": ({"http.method": "M" * 32}, "M" * 32 + " /x 404", "M" * 32, "M" * 32 + " /x 404"),
    "method-one-over": ({"http.method": "M" * 33}, "M" * 33 + " /x 404", "M" * 32 + MARK, "M" * 32 + MARK + " /x 404"),
    "method-cut-before": ({"http.method": "M" * 32 + MARK}, "M" * 32 + MARK + " /x 404", "M" * 32 + MARK, "M" * 32 + MARK + " /x 404"),
    "method-both-names": ({"http.method": "GET", "http.request.method": "GET"}, 'GET "/a path/with/' + "p" * 60 + '" 404', "GET", 'GET "/a path/with/' + "p" * 60 + '" 404'),
    "method-long-quoted": ({"http.method": LONG_METHOD}, '"' + LONG_METHOD + '" "/x" 404', "M" * 32 + MARK, '"' + "M" * 32 + MARK + '" "/x" 404'),
    "method-quoted": ({"http.method": '"GET"'}, '"GET" "/x" 404', '"GET"', '"GET" "/x" 404'),
    "title-quoted-path": ({"http.method": "GET"}, '"/' + "p" * 80 + '" 404', "GET", '"/' + "p" * 80 + '" 404'),
    "title-no-method": ({"http.method": "GET"}, "/" + "p" * 80 + " 404", "GET", "/" + "p" * 80 + " 404"),
}
COUNTED = 1004 + len(METHODS) + len(A2A) + 1  # and the one recorded request that is counted here; the two refused ones are counted elsewhere
PLANTS = ("PLANTEDPROMPT", "sk-madeup-KEY123456789", "PLANTEDRESP", "PLANTEDSTREAM")
ERR_FORMS = {  # id -> (sent, stored)
    "perr-request": ('failed to parse MCP request: invalid type: string "PLANTEDPROMPT sk-madeup-KEY123456789", expected a map at line 1 column 9',
                     "failed to parse MCP request: (detail withheld)"),
    "perr-response": ("failed to parse response: invalid value: PLANTEDRESP", "failed to parse response: (detail withheld)"),
    "perr-stream": ("response body failed: connection reset: PLANTEDSTREAM", "response body failed: (detail withheld)"),
    "perr-nospace": ("failed to parse request:PLANTEDRESP", "failed to parse request: (detail withheld)"),
    "err-ordinary": ("upstream call timeout", "upstream call timeout"),
    "err-withheld": ("failed to parse request: (detail withheld)", "failed to parse request: (detail withheld)"),
    "err-no-detail": ("failed to parse request", "failed to parse request"),
}
# the token begins 8 bytes before the border: after a cut five of its characters are left, and with the mark (12 characters of the kind a token has) they are fewer than the 20 a mask needs
JWT_BORDER = "x" * 1016 + "eyJ" + "A" * 60 + " tail"


def build_requests():
    """[(id, request)]: 1,000 excluded requests with methods that are not in the list, 3 listed ones, and the requests of the length checks."""
    out, ts = [], time.time_ns()
    for i in range(600):
        out.append((f"inv-mcp-{i}", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": f"notifications/inv{i}", "t": f"inv-mcp-{i}"}, ts + len(out))))
    for i in range(400):
        out.append((f"inv-http-{i}", request({"protocol": "http", "http.method": f"INV{i}", "http.status": 404, "error": "route not found", "reason": "NotFound", "user": "",
                                              "principal": None, "t": f"inv-http-{i}"}, ts + len(out))))
    out.append(("listed-mcp", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": LISTED_MCP, "t": "listed-mcp"}, ts + len(out))))
    out.append(("listed-http", request({"protocol": "http", "http.method": LISTED_HTTP, "http.status": 404, "error": "route not found", "reason": "NotFound", "user": "",
                                        "principal": None, "t": "listed-http"}, ts + len(out))))
    out.append(("empty-mcp", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "", "http.method": "GET", "t": "empty-mcp"}, ts + len(out))))
    # the lengths: one MCP tool call and one A2A call with long texts, a request exactly at the limits, a row of another program
    out.append(("long-mcp", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": "T" * 300, "gen_ai.tool.name": "N" * 200,
                                     "gen_ai.prompt.name": "P" * 200, "gen_ai.request.model": "M" * 400, "agw.ai.original_model": "O" * 400, "error": "E" * 3000,
                                     "mcp.resource.uri": "file:///x/" + LONG_URI_TAIL + "?note=SECRETQUERY",
                                     "mcp.session.id": SESSION, "t": "long-mcp"}, ts + len(out))))
    out.append(("long-a2a", request({"route": A2A_ROUTE, "protocol": "a2a", "a2a.method": "A" * 200, "t": "long-a2a"}, ts + len(out))))
    out.append(("at-limit", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": "t" * 128, "gen_ai.tool.name": "n" * 128,
                                     "gen_ai.prompt.name": "p" * 128, "gen_ai.request.model": "m" * 256, "agw.ai.original_model": "o" * 256, "error": "e" * 1024,
                                     "mcp.resource.uri": "r" * 1024, "t": "at-limit"}, ts + len(out))))
    out.append(("one-over", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": "t" * 129, "gen_ai.request.model": "m" * 257,
                                     "t": "one-over"}, ts + len(out))))
    out.append(("short-uri", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "resources/read", "mcp.resource.uri": "file:///a/b.txt?x=1&y=2", "t": "short-uri"},
                                     ts + len(out))))
    out.append(("a2a-empty", request({"route": A2A_ROUTE, "protocol": "a2a", "a2a.method": "", "t": "a2a-empty"}, ts + len(out))))
    out.append(("long-method", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "x" * 200, "t": "long-method"}, ts + len(out))))
    # already marked values: a value cut by characters (128 four-byte characters + the mark = 524 bytes) stays; a long value that carries the mark is cut
    out.append(("gw-cut", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": GW_CUT, "t": "gw-cut"}, ts + len(out))))
    out.append(("marked-long", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": "T" * 5000 + MARK, "a2a.method": "A" * 525 + MARK,
                                        "gen_ai.tool.name": EMOJI * 128 + "x" + MARK, "t": "marked-long"}, ts + len(out))))
    out.append(("multibyte", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": "\u20ac" * 100, "user_agent": "\u20ac" * 500, "t": "multibyte"},
                                     ts + len(out))))
    out.append(("session-form", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "mcp.session.id": "sha256:0123456789abcdef", "t": "session-form"},
                                        ts + len(out))))
    out.append(("session-nearly", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "mcp.session.id": "sha256:0123456789abcdeg", "t": "session-nearly"},
                                          ts + len(out))))
    for cid, val in (("half1", "a" * 127 + "\u20ac"), ("half2", "a" * 126 + "\u20ac"), ("half3", "a" * 125 + EMOJI)):
        out.append((cid, request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": val, "t": cid}, ts + len(out))))
    for cid, (sent, _) in ERR_FORMS.items():
        out.append((cid, request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "error": sent, "reason": "MCP", "t": cid}, ts + len(out))))
    out.append(("err-jwt-border", request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "error": JWT_BORDER, "reason": "MCP", "t": "err-jwt-border"}, ts + len(out))))
    for cid, (attrs, title, _, _) in METHODS.items():
        out.append((cid, request({"protocol": "http", "http.status": None, "http.response.status_code": 404, "error": "route not found", "reason": "NotFound", "user": "", "principal": None,
                                  **attrs, "t": cid}, ts + len(out), scope="agentgateway.access", body=title)))
    for cid, (attrs, _) in A2A.items():
        out.append((cid, request({"protocol": "a2a", **attrs, "t": cid}, ts + len(out))))
    for line in FIXTURE.read_text().splitlines():  # as the gateway sent them; `t` is added to find the row again
        req = json.loads(line)
        lr = req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
        cid = "recorded-" + attrs_of(lr)["user_agent"]
        lr["attributes"].append({"key": "t", "value": sv(cid)})
        out.append((cid, req))
    out.append(("other-program", request({"http.method": LONG_METHOD, "a2a.method": "A" * 200, "gen_ai.request.model": "M" * 400, "mcp.session.id": SESSION, "t": "other-program"}, ts + len(out), gateway=False)))
    return out


# ------------------------------------------------------------------------------------- run --
def post(port, req):
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(), headers={"content-type": "application/json"},
                                                  method="POST"), timeout=60).read()


def invalid_lines(path):
    """How many lines of an output file are not valid UTF-8 (a text cut inside a multi-byte character). The files are read with errors="replace" everywhere."""
    if not path.exists():
        return 0
    n = 0
    for line in path.read_bytes().split(b"\n"):
        try:
            line.decode("utf-8")
        except UnicodeDecodeError:
            n += 1
    return n


LAST_INVALID = {}
LAST_OTHER = {}
LAST_TITLES = {}


def read_logs(path):
    out = []
    if path.exists():
        for line in path.read_bytes().decode("utf-8", errors="replace").rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
            if line.strip():
                for rl in json.loads(line).get("resourceLogs", []):
                    for sl in rl.get("scopeLogs", []):
                        out.extend((rl.get("resource", {}), lr) for lr in sl.get("logRecords", []))
    return out


def read_series(path):
    """The set of attribute sets of the counter krateo.gateway_audit.excluded, with its count for each: the counts of the exports added up when the temporality is
    delta (the count connector exports the counts of each batch), the highest one seen when it is cumulative."""
    series = {}
    if path.exists():
        for line in path.read_bytes().decode("utf-8", errors="replace").rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
            if not line.strip():
                continue
            for rm in json.loads(line).get("resourceMetrics", []):
                for sm in rm.get("scopeMetrics", []):
                    for m in sm.get("metrics", []):
                        if m.get("name") != "krateo.gateway_audit.excluded":
                            continue
                        s = m.get("sum") or {}
                        delta = str(s.get("aggregationTemporality", "")) in ("1", "AGGREGATION_TEMPORALITY_DELTA")
                        for dp in s.get("dataPoints", []):
                            key = tuple(sorted(attrs_of(dp).items()))
                            n = int(dp.get("asInt", 0))
                            series[key] = series.get(key, 0) + n if delta else max(series.get(key, 0), n)
    return series


def run(image, cfg, reqs, min_series=None, key="t", size=None):
    work = pathlib.Path(tempfile.mkdtemp(prefix="gwbounds-")); os.chmod(work, 0o755)
    (work / "out").mkdir(); os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
    name, port = "gwbounds-" + uuid.uuid4().hex[:8], free_port()
    try:
        sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/otel.yaml")
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read(); break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "60", name, check=False).stderr[-4000:])
        for req in one_packet([req for _, req in reqs], size) if size else [req for _, req in reqs]:
            post(port, req)
        want = sum(1 for _, req in reqs if '"key": "gateway"' in json.dumps(req))  # the pipeline drops a row without the attribute gateway
        for _ in range(90):
            time.sleep(1)
            rows = read_logs(work / "out" / "otel.jsonl")
            if len(rows) >= want and sum(read_series(work / "out" / "metrics.jsonl").values()) >= (COUNTED if min_series is None else min_series):
                break
        time.sleep(3)
        LAST_TITLES.clear()
        LAST_TITLES.update({attrs_of(lr).get(key): (lr.get("body") or {}).get("stringValue") for _, lr in read_logs(work / "out" / "otel.jsonl")})
        LAST_OTHER.clear()
        LAST_OTHER.update({attrs_of(lr).get(key): attrs_of(lr) for _, lr in read_logs(work / "out" / "other.jsonl")})
        LAST_INVALID.update({n: invalid_lines(work / "out" / f"{n}.jsonl") for n in ("otel", "audit")})
        rows = {attrs_of(lr).get(key): attrs_of(lr) for _, lr in read_logs(work / "out" / "otel.jsonl")}
        audit = {lr.get("timeUnixNano"): (res, lr) for res, lr in read_logs(work / "out" / "audit.jsonl")}  # keep_keys drops `t`: found by its time
        return rows, audit, read_series(work / "out" / "metrics.jsonl"), sh("docker", "logs", name, check=False).stderr
    finally:
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def errors(logs):
    out = []
    for line in logs.splitlines():
        parts = line.split("\t")
        level = parts[1].strip().lower() if len(parts) > 1 else ""
        if level in ("error", "fatal", "panic", "dpanic") or line.lstrip().lower().startswith("error:") or "finished with error" in line:
            out.append(line)
    return out


def labels_of(series, key):
    return {dict(k).get(key, "") for k in series}


def cut(text, n):
    return text if len(text.encode()) <= n else text.encode()[:n].decode(errors="ignore") + "...TRUNCATED"


def main():
    global LABEL
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent).resolve()
    relay, image = render(root)
    if os.environ.get("ONLY") == "bench":
        return bench(relay, image)
    reqs = build_requests()
    print(f"chart {root.name}: {len(bounds_blocks(relay['processors']['transform']))} block(s) of the shared transform hold the bounds; "
          f"processor transform/gateway-excluded-labels: {'transform/gateway-excluded-labels' in relay['processors']}; {len(reqs)} requests")
    LABEL = "chart as rendered"
    rows, audit, series, log = run(image, build_config(relay, False), reqs)
    check("Everything is ready" in log and not errors(log), "the collector started the chart's pipelines without error" + ("" if not errors(log) else f": {errors(log)[:2]}"))
    check(len(rows) == len(reqs) - 1 and "other-program" not in rows, f"every request of the gateway reached otel_logs ({len(rows)} of {len(reqs) - 1}); the row of another program does not (the pipeline drops it)")
    LABEL = "ten rows in one request"
    rows10, audit10, series10, log10 = run(image, build_config(relay, False), reqs, size=10)
    check("Everything is ready" in log10 and not errors(log10), "the collector started the chart's pipelines without error")
    part = [{k: (attrs_of(lr), lr.get("body")) for k, (_, lr) in x.items()} for x in (audit, audit10)]
    check(rows10 == rows and len(rows10) > 1000, f"the rows are the same as with one row in each request ({len(rows10)} and {len(rows)}, {sum(rows10.get(k) != v for k, v in rows.items())} differ)")
    check(part[0] == part[1] and len(part[0]) > 0, f"the audit records are the same ({len(part[1])} and {len(part[0])}, {sum(part[1].get(k) != v for k, v in part[0].items())} differ)")
    check(series10 == series and len(series) > 0, f"the counts are the same ({sum(series10.values())} and {sum(series.values())} in {len(series10)} and {len(series)} series)")
    LABEL = "chart as rendered"
    ts_of = {cid: req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["timeUnixNano"] for cid, req in reqs}
    # 1. labels
    mcp_l, http_l, a2a_l = labels_of(series, "mcp.method.name"), labels_of(series, "http.method"), labels_of(series, "a2a.method")
    total = sum(series.values())
    # The exact labels. mcp.method.name: "other" (the 600 unlisted methods), tools/list, and "" (a request that has no such field). http.method: "other" (the 400
    # unlisted ones), GET (the listed request and the one with an empty MCP method), and POST (the MCP requests and the a2a request carry it by default).
    # a2a.method: the 23 listed names, "other", and "" for the requests that are not a2a and the one with an empty method. A name that is not listed here would be red.
    check(len(series) <= 7 + len(A2A_METHODS) + 1 and mcp_l == {"other", LISTED_MCP, ""} and http_l == {"other", LISTED_HTTP, "POST"} and a2a_l == {"", "other", *A2A_METHODS},
          f"1. the counter has {len(series)} series; mcp.method.name {sorted(mcp_l)}, http.method {sorted(http_l)}, a2a.method {sorted(a2a_l)} (at most {7 + len(A2A_METHODS) + 1} series, the labels 'other' or listed)")
    check("other" in mcp_l and "other" in http_l and LISTED_MCP in mcp_l and LISTED_HTTP in http_l, "1. an unlisted method is 'other', a listed one keeps its name")
    check(total == COUNTED, f"1. the counts add up to the 1,000 unlisted, the 3 listed requests, the one with an empty a2a method and the {len(METHODS)} of the method, the {len(A2A)} of the a2a and one of the recorded checks ({total}, expected {COUNTED})")
    check(all(rows.get(f"inv-mcp-{i}", {}).get("mcp.method.name") == f"notifications/inv{i}" for i in range(600))
          and all(rows.get(f"inv-http-{i}", {}).get("http.method") == f"INV{i}" for i in range(400)), "1. the row in otel_logs keeps every method as sent")
    check(rows.get("empty-mcp", {}).get("mcp.method.name") == "", "1. an empty method stays empty in the row")
    check(rows.get("a2a-empty", {}).get("a2a.method") == "" and ts_of["a2a-empty"] not in audit and any(dict(k).get("protocol") == "a2a" and dict(k).get("a2a.method") == "" for k in series),
          "1. an empty a2a.method stays empty: the request is counted with the empty label and has no audit record")
    # 2. lengths
    lm, la, al, sp, so = rows.get("long-mcp", {}), rows.get("long-a2a", {}), rows.get("at-limit", {}), rows.get("one-over", {}), rows.get("short-uri", {})
    for key, who in (("tool", lm), ("gen_ai.tool.name", lm), ("gen_ai.prompt.name", lm), ("gen_ai.request.model", lm), ("agw.ai.original_model", lm), ("error", lm)):
        sent = {"tool": "T" * 300, "gen_ai.tool.name": "N" * 200, "gen_ai.prompt.name": "P" * 200, "gen_ai.request.model": "M" * 400, "agw.ai.original_model": "O" * 400,
                "error": "E" * 3000}[key]
        check(who.get(key) == cut(sent, LIMITS[key]), f"2. {key} is cut at {LIMITS[key]} bytes with the marker ({len(str(who.get(key)))} characters: {str(who.get(key))[-24:]!r})")
    uri = lm.get("mcp.resource.uri", "")
    check(uri == cut(("file:///x/" + LONG_URI_TAIL), 1024) and "?" not in uri and "SECRETQUERY" not in json.dumps(lm), "2. mcp.resource.uri has no query and is cut at 1,024 bytes with the marker")
    check(so.get("mcp.resource.uri") == "file:///a/b.txt", f"2. a short mcp.resource.uri loses its query and nothing else ({so.get('mcp.resource.uri')!r})")
    check(all(al.get(k) == ch * LIMITS[k] for k, ch in (("tool", "t"), ("gen_ai.tool.name", "n"), ("gen_ai.prompt.name", "p"), ("gen_ai.request.model", "m"), ("agw.ai.original_model", "o"), ("error", "e"), ("mcp.resource.uri", "r"))),
          "2. a text exactly at its limit is unchanged")
    check(sp.get("tool") == "t" * 128 + "...TRUNCATED" and sp.get("gen_ai.request.model") == "m" * 256 + "...TRUNCATED", "2. a text one byte over its limit is cut")
    aud = audit.get(ts_of["long-mcp"])
    tool_got = attrs_of(aud[1]).get("krateo.audit.gateway.mcp_tool") if aud else None
    check(tool_got == "T" * 128 + "...TRUNCATED", f"2. the audit record's krateo.audit.gateway.mcp_tool is the cut tool name ({str(tool_got)[:40]!r}, {len(str(tool_got))} characters)")
    op = LAST_OTHER.get("other-program", {})
    check(op.get("http.method") == LONG_METHOD and op.get("a2a.method") == "A" * 200 and op.get("gen_ai.request.model") == "M" * 400 and op.get("mcp.session.id") == SESSION,
          "2. a row of another program (no attribute gateway) is not touched")
    for cid, (sent, _, method, title) in METHODS.items():
        row = rows.get(cid, {})
        check(all(row.get(k) == method for k in sent) and LAST_TITLES.get(cid) == title,
              f"2. {cid}: the method is stored as {str(row.get('http.method'))[:48]!r} under {len(sent)} name(s), the title as {str(LAST_TITLES.get(cid))[:60]!r}")
        check(ts_of[cid] not in audit, f"2. {cid}: a request with no route is counted and has no audit record")
    check(la.get("a2a.method") == "A" * 52 + MARK, f"2. a2a.method is 64 characters with the marker ({str(la.get('a2a.method'))[-24:]!r})")
    for cid, (_, stored) in A2A.items():
        got = {k: rows.get(cid, {}).get(k) for k in stored}
        check(got == stored and ts_of[cid] not in audit, f"2. {cid}: stored as { {k: (str(v)[:20], len(str(v))) for k, v in got.items()} }, no audit record")
    for cid, req in reqs:
        if cid.startswith("recorded-"):
            sent = req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
            keys = ("http.method", "http.request.method")
            check(all(rows.get(cid, {}).get(k) == attrs_of(sent)[k] for k in keys) and LAST_TITLES.get(cid) == sent["body"]["stringValue"],
                  f"2. {cid}: a recorded row whose method is short enough is stored as sent ({LAST_TITLES.get(cid)!r})")
            check(ts_of[cid] not in audit, f"2. {cid}: no audit record")
    lmn = rows.get("long-method", {})
    check(lmn.get("mcp.method.name") == "x" * 128 + MARK, f"2. mcp.method.name is cut at 128 bytes with the marker ({str(lmn.get('mcp.method.name'))[-24:]!r})")
    check(rows.get("gw-cut", {}).get("tool") == GW_CUT, "2. a value cut by characters (128 four-byte characters and the mark, 524 bytes) is left byte for byte")
    cm = rows.get("marked-long", {})
    check(cm.get("tool") == "T" * 128 + MARK and cm.get("a2a.method") == "A" * 52 + MARK and cm.get("gen_ai.tool.name") == cut(EMOJI * 128 + "x", 128) + "",
          f"2. a long value that carries the mark is cut ({len(str(cm.get('tool')))}, {len(str(cm.get('a2a.method')))}, {len(str(cm.get('gen_ai.tool.name')))} characters)")
    mb = rows.get("multibyte", {})
    mbt = mb.get("tool", "")
    print(f"INFO multi-byte value (100 x 3 bytes, limit 128 falls inside the 43rd character): stored as {mbt[-30:]!r}, {len(mbt)} characters")
    check(mbt == "\u20ac" * 42 + MARK, "2. a value cut inside a multi-byte character is delivered with the marker, the whole characters before it kept and no part of the next one")
    mba = audit.get(ts_of["multibyte"])
    ua = attrs_of(mba[1]).get("user_agent.original", "") if mba else ""
    print(f"INFO user_agent.original of the same shape (500 x 3 bytes, limit 1024): {ua[-30:]!r}, {len(ua)} characters")
    check(ua.endswith(MARK) and ua.startswith("\u20ac" * 341), "2. the same cut inside user_agent.original gives the same kind of value (the existing treatment)")
    # 3. the session id
    want = "sha256:" + hashlib.sha256(SESSION.encode()).hexdigest()[:16]
    check(lm.get("mcp.session.id") == want, f"3. mcp.session.id is sha256: and the first 16 hex characters of its SHA-256 ({lm.get('mcp.session.id')!r}, expected {want!r})")
    check(rows.get("session-form", {}).get("mcp.session.id") == "sha256:0123456789abcdef", "3. a value of exactly that form is left as it is (nothing is hashed twice)")
    wn = "sha256:" + hashlib.sha256(b"sha256:0123456789abcdeg").hexdigest()[:16]
    check(rows.get("session-nearly", {}).get("mcp.session.id") == wn, "3. a value that is nearly that form is replaced by it")
    check(SESSION not in json.dumps(lm) and (aud is None or SESSION not in json.dumps(aud)), "3. the session id as sent is in neither the row nor the audit record")
    # 6. no half character: a value cut inside a multi-byte character is delivered with the whole characters before the mark, for 1, 2 and 3 bytes of the next one
    for cid, want_t in (("half1", "a" * 127), ("half2", "a" * 126), ("half3", "a" * 125)):
        got = rows.get(cid, {}).get("tool")
        check(got == want_t + MARK, f"6. {cid}: tool is stored as {str(got)[-12:]!r} ({len(str(got))} characters), expected the whole characters and the marker")
    check(LAST_INVALID.get("otel") == 0, f"6. every line of the stored rows is valid UTF-8 ({LAST_INVALID.get('otel')} are not); the audit file has {LAST_INVALID.get('audit')} (user_agent.original is cut by bytes in transform/gateway-audit)")
    # 5. the error text: the detail of a parse error is not stored, an ordinary text is as sent, a value across the cut was masked before it
    for cid, (sent, stored) in ERR_FORMS.items():
        got = rows.get(cid, {}).get("error")
        check(got == stored, f"5. {cid}: error is stored as {got!r} (expected {stored!r})")
        rec = audit.get(ts_of[cid])
        check(rec is not None, f"5. {cid}: the request has an audit record")
        everything = json.dumps([rows.get(cid), rec])
        check(not any(x in everything for x in PLANTS), f"5. {cid}: no made-up text of the parse error is in the row or the audit record")
    jb = rows.get("err-jwt-border", {}).get("error", "")
    check(jb == "x" * 1016 + "<REDACTE" + MARK, f"5. a token across the border at 1,024 was masked before the cut ({jb[-30:]!r}, {len(jb.encode())} bytes)")
    # 4. control
    LABEL = "control: the processor of the labels and the block of the bounds taken out"
    if "transform/gateway-excluded-labels" in relay["processors"] and bounds_blocks(relay["processors"]["transform"]):
        rows2, audit2, series2, log2 = run(image, build_config(relay, True), reqs)
        check(rows2.get("method-long", {}).get("http.method") == LONG_METHOD and LAST_TITLES.get("method-long") == METHODS["method-long"][1],
              "4. without the block an overlong method keeps its length, in the field and in the title")
        check(all(rows2.get("a2a-long", {}).get(k) == v for k, v in A2A["a2a-long"][0].items()), "4. without the block the a2a fields keep their 20,000 characters")
        check("Everything is ready" in log2, "4. the control collector started")
        check(len(series2) >= 1000, f"4. without the processor the counter has {len(series2)} series (1,000 or more: the test sees what it looks for)")
        l2 = rows2.get("long-mcp", {})
        check(l2.get("tool") == "T" * 300 and l2.get("gen_ai.request.model") == "M" * 400 and "SECRETQUERY" in l2.get("mcp.resource.uri", "") and l2.get("mcp.session.id") == SESSION,
              "4. without the block the texts keep their length, the query and the session id as sent")
        LABEL = "control: the cuts run before the masks"
        rows3, _, _, log3 = run(image, build_config(relay, False, True), reqs)
        j3 = rows3.get("err-jwt-border", {}).get("error", "")
        check("Everything is ready" in log3 and "eyJAAAA" in j3, f"4. when the cut runs first the start of the token is stored ({j3[-30:]!r}): the test sees what it looks for")
    else:
        print("INFO control: this chart has neither the processor nor the block, nothing to take out")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    sys.exit(1 if FAILS else 0)


def bench(relay, image, records=200_000, per_post=1000, repeats=3):
    """Collector CPU seconds per 200,000 gateway rows through otlp -> the chart's `transform` -> nop, with and without the block of the bounds,
    interleaved. Not part of CI."""
    print("--- CPU cost of the block of the bounds")
    print("TSV\trun\trecords\tcpu_s_without\tcpu_s_with\tus_per_record_added")

    def batch(n0):
        recs = []
        for k in range(per_post):
            lr = request({"route": MCP_ROUTE, "protocol": "mcp", "mcp.method.name": "tools/call", "tool": f"list_pods_{n0 + k}", "gen_ai.tool.name": "list_pods",
                          "gen_ai.request.model": "model-x", "mcp.resource.uri": "file:///a/b.txt?x=1", "mcp.session.id": SESSION}, time.time_ns())["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
            recs.append(lr)
        return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": sv("agentgateway")}]}, "scopeLogs": [{"scope": {"name": "request"}, "logRecords": recs}]}]}

    def cpu(port):
        text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        for l in text.splitlines():
            if l.startswith(("otelcol_process_cpu_seconds ", "otelcol_process_cpu_seconds{")):
                return float(l.split()[-1])
        raise SystemExit("no otelcol_process_cpu_seconds in the collector's metrics")

    def one(drop):
        tr = copy.deepcopy(relay["processors"]["transform"])
        if drop:
            tr["log_statements"] = [b for b in tr["log_statements"] if b not in bounds_blocks(tr)]
        ports = [free_port(), free_port()]
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": tr}, "exporters": {"nop": {}},
               "service": {"telemetry": {"metrics": {"level": "normal", "readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                           "pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["nop"]}}}}
        work = pathlib.Path(tempfile.mkdtemp(prefix="gwbbench-")); os.chmod(work, 0o755)
        (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
        name = "gwbbench-" + uuid.uuid4().hex[:6]
        try:
            sh("docker", "run", "-d", "--name", name, "--cpus=2", "-p", f"127.0.0.1:{ports[0]}:4318", "-p", f"127.0.0.1:{ports[1]}:8888", "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
            for _ in range(120):
                try:
                    cpu(ports[1]); break
                except OSError:
                    time.sleep(0.5)
            for n in range(20):
                post(ports[0], batch(n * per_post))
            time.sleep(2)
            c0 = cpu(ports[1])
            for n in range(records // per_post):
                post(ports[0], batch(n * per_post))
            time.sleep(2)
            return cpu(ports[1]) - c0
        finally:
            sh("docker", "rm", "-f", name, check=False)
            shutil.rmtree(work, ignore_errors=True)

    res = {"without": [], "with": []}
    for _ in range(repeats):
        for tag, drop in (("without", True), ("with", False)):
            res[tag].append(one(drop))
    for k, (rb, ra) in enumerate(zip(res["without"], res["with"]), 1):
        print(f"TSV\trun{k}\t{records}\t{rb:.3f}\t{ra:.3f}\t{(ra - rb) / records * 1e6:.2f}")
    b, a = sorted(res["without"])[repeats // 2], sorted(res["with"])[repeats // 2]
    print(f"BENCH gateway rows: {records} records; collector CPU seconds, median of {repeats}: without {b:.2f}, with {a:.2f}; +{(a / b - 1) * 100:.1f}%  (+{(a - b) / records * 1e6:.2f} us per record)")


if __name__ == "__main__":
    main()
