#!/usr/bin/env python3
"""Functional test of otel-collector-daemonset's failure-text rule (0.1.63), run in the pinned collector image.

A span with a GenAI key (operation, tool, provider, model, MCP method, the ADK's invocation id) keeps its status code and error.type,
and its status message becomes one word of a closed list, chosen by the FIRST pattern that fits (the order is part of the test):
forbidden, not_found, context_length, rate_limited, timeout, invalid_request, else "error (text withheld)". The exception text of such a
span and its events is deleted. Other spans keep their message. Foreign OTLP logs lose the agent-content keys; the agent gateway's access
log record and an audit record keep theirs. A made-up name sits in each failure text: it must be nowhere in the output.

Run: python3 tests/agent-failure-text-docker.py [repo-root]     Exit 0 = every check passed.
"""
import json, os, pathlib, socket, subprocess, sys, tempfile, time, urllib.request
import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/otel-collector-daemonset"
PROC = "transform"
NAME = "MADEUPNAME-ZZ"
GENAI = {"gen_ai.operation.name": "execute_tool"}

# (case, span attributes, status message, expected status message, event attributes)
CASES = [
    ("forbidden", GENAI, f'User "{NAME}" cannot get resource "secrets" in the namespace of {NAME}: forbidden', "forbidden"),
    ("403 by number", {"gen_ai.tool.name": "k8s"}, f"HTTP 403 for {NAME}", "forbidden"),
    ("not_found", GENAI, f"secrets \"{NAME}\" not found", "not_found"),
    ("context_length", {"gen_ai.request.model": "m"}, f"maximum context length exceeded for {NAME}", "context_length"),
    ("rate_limited", {"gen_ai.provider.name": "p"}, f"429 Too Many Requests, {NAME}", "rate_limited"),
    ("timeout", {"mcp.method.name": "tools/call"}, f"context deadline exceeded calling {NAME}", "timeout"),
    ("invalid_request", {"gcp.vertex.agent.invocation_id": "i"}, f"invalid argument {NAME}", "invalid_request"),
    ("else", GENAI, f"something broke near {NAME}", "error (text withheld)"),
    # a text that fits two gets the first of the list
    ("order: forbidden before not_found", GENAI, f"forbidden: {NAME} not found", "forbidden"),
    ("order: not_found before context_length", GENAI, f"{NAME} not found, context length", "not_found"),
    ("order: context_length before rate_limited", GENAI, f"context window and rate limit for {NAME}", "context_length"),
    ("order: rate_limited before timeout", GENAI, f"rate limit hit, timeout for {NAME}", "rate_limited"),
    ("order: timeout before invalid_request", GENAI, f"timeout, invalid {NAME}", "timeout"),
    # other spans are not touched
    ("not a model or tool span", {"http.route": "/call"}, f"kept as it is: {NAME}K", f"kept as it is: {NAME}K"),
]
# a span without any of those keys whose EVENT carries the messages of a model call: only the exception's type stays on the event
EVENTS = [("event with input messages", "gen_ai.input.messages"), ("event with output messages", "gen_ai.output.messages")]
MUST_SURVIVE = {"error.type": "timeout", "gen_ai.usage.input_tokens": "5", "gen_ai.response.model": "m", "user.id": "u"}


def render(root):
    require_vendored(str(root / CHART))
    out = subprocess.run(["helm", "template", "gate", str(root / CHART), "-n", "krateo-system"], check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return yaml.safe_load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def kv(attrs):
    return [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]


def payloads():
    now = str(time.time_ns())
    spans = []
    for i, (case, attrs, msg, _) in enumerate(CASES):
        spans.append({"traceId": "%032x" % (i + 1), "spanId": "%016x" % (i + 1), "name": case, "kind": 1, "startTimeUnixNano": now, "endTimeUnixNano": now,
                      "status": {"code": 2, "message": msg}, "attributes": kv({**attrs, **MUST_SURVIVE}),
                      "events": [{"timeUnixNano": now, "name": "exception", "attributes": kv({"exception.type": "ToolError", "exception.message": msg, "exception.stacktrace": "at " + msg})}]})
    for i, (case, key) in enumerate(EVENTS):
        spans.append({"traceId": "%032x" % (i + 101), "spanId": "%016x" % (i + 101), "name": case, "kind": 1, "startTimeUnixNano": now, "endTimeUnixNano": now,
                      "status": {"code": 2, "message": "plain"}, "attributes": kv({"http.route": "/call"}),
                      "events": [{"timeUnixNano": now, "name": "exception", "attributes": kv({key: NAME, "exception.type": "ToolError", "exception.message": f"no {NAME}", "exception.stacktrace": f"at {NAME}", "error.message": f"no {NAME}"})}]})
    traces = {"resourceSpans": [{"resource": {"attributes": kv({"service.name": "agent"})}, "scopeSpans": [{"scope": {"name": "t"}, "spans": spans}]}]}
    base = {"gen_ai.tool.call.arguments": NAME, "gen_ai.input.messages": NAME, "mcp.request.argument.ns": NAME, "gen_ai.usage.input_tokens": "5", "user.id": "u"}
    recs = [
        ("foreign", {**base}),
        ("gateway", {**base, "gateway": "gw"}),
        ("audit", {**base, "event.name": "audit"}),
    ]
    logs = {"resourceLogs": [{"resource": {"attributes": kv({"service.name": "x"})}, "scopeLogs": [{"scope": {"name": "s"}, "logRecords": [
        {"timeUnixNano": now, "body": {"stringValue": n}, "attributes": kv(a)} for n, a in recs]}]}]}
    return traces, logs


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = render(root)
    cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {PROC: relay["processors"][PROC]},
           "exporters": {"file/traces": {"path": "/out/traces.json"}, "file/logs": {"path": "/out/logs.json"}},
           "service": {"pipelines": {"traces": {"receivers": ["otlp"], "processors": [PROC], "exporters": ["file/traces"]},
                                     "logs": {"receivers": ["otlp"], "processors": [PROC], "exporters": ["file/logs"]}}}}
    work = pathlib.Path(tempfile.mkdtemp(prefix="agentfail-"))
    os.chmod(work, 0o755); (work / "out").mkdir(); os.chmod(work / "out", 0o777)
    (work / "relay.yaml").write_text(yaml.safe_dump(cfg)); os.chmod(work / "relay.yaml", 0o644)
    port = free_port()
    name = f"agentfail-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-e", "MY_POD_IP=0.0.0.0", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/relay.yaml"], check=True, capture_output=True)
    traces, logs = payloads()
    raw_t = raw_l = ""
    try:
        for path, body in (("/v1/traces", traces), ("/v1/logs", logs)):
            for _ in range(60):
                try:
                    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}), timeout=5)
                    break
                except Exception:
                    time.sleep(1)
        for _ in range(20):
            time.sleep(1)
            t, l = work / "out" / "traces.json", work / "out" / "logs.json"
            if t.exists() and l.exists() and "\n" in t.read_text() and "\n" in l.read_text():  # whole lines only: the collector may be writing the last one
                raw_t, raw_l = (x.read_text().rpartition("\n")[0] for x in (t, l)); break
        if not raw_t:
            print(subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr[-2000:])
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)

    failed = False
    def check(ok, msg):
        nonlocal failed
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {msg}")

    check(bool(raw_t) and bool(raw_l), "the collector answered")
    check(NAME not in raw_t.replace(f"kept as it is: {NAME}K", ""), "the made-up name is nowhere in the redacted traces (the untouched span's own message excepted)")
    spans = {}
    for line in raw_t.splitlines():
        for rs in json.loads(line)["resourceSpans"]:
            for ss in rs["scopeSpans"]:
                for sp in ss["spans"]:
                    spans[sp["name"]] = sp
    for case, attrs, msg, want in CASES:
        sp = spans.get(case)
        if sp is None:
            check(False, f"{case}: the span arrived"); continue
        got = sp.get("status", {}).get("message", "")
        check(got == want, f"{case}: status message is {want!r} (got {got!r})")
        keys = {a["key"] for a in sp.get("attributes", [])}
        check(set(MUST_SURVIVE) <= keys, f"{case}: error.type, usage, model and user id stay")
        check(sp.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR"), f"{case}: the status code stays")
        ev = {a["key"]: a["value"].get("stringValue") for a in sp["events"][0].get("attributes", [])}
        genai = case != "not a model or tool span"
        if genai:
            check("exception.message" not in ev and "exception.stacktrace" not in ev and ev.get("exception.type") == "ToolError", f"{case}: the event keeps exception.type and loses message and stacktrace")
        else:
            check("exception.message" in ev, f"{case}: the event of another span keeps its message")
    for case, key in EVENTS:
        ev = {a["key"]: a["value"].get("stringValue") for sp in [spans.get(case) or {}] for e in sp.get("events", []) for a in e.get("attributes", [])}
        check(ev == {"exception.type": "ToolError"}, f"{case}: only exception.type is left ({sorted(ev)})")
    recs = {}
    for line in raw_l.splitlines():
        for rl in json.loads(line)["resourceLogs"]:
            for sl in rl["scopeLogs"]:
                for r in sl["logRecords"]:
                    recs[r["body"]["stringValue"]] = {a["key"] for a in r.get("attributes", [])}
    content = {"gen_ai.tool.call.arguments", "gen_ai.input.messages", "mcp.request.argument.ns"}
    check(recs.get("foreign") is not None and not (recs["foreign"] & content) and {"gen_ai.usage.input_tokens", "user.id"} <= recs["foreign"], f"foreign log: content keys gone, usage and user id stay {sorted(recs.get('foreign', []))}")
    check(content <= recs.get("gateway", set()), "the agent gateway's access log record is left as it is")
    check(content <= recs.get("audit", set()), "an audit record is left as it is")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
