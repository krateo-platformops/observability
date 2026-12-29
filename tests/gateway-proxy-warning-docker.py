#!/usr/bin/env python3
"""The gateway proxy's warnings about unreadable answers are stored without the answer's text (otel-collector-daemonset 0.1.71).

The chart is rendered and its own pipelines run as rendered, in the pinned collector image: `logs` with the chart's filelog receiver over log files as the
kubelet writes them (two proxies with different names, text and JSON format, and other programs), and `logs/gateway` for the exported record. The
ClickHouse exporters become file exporters and k8sattributes, which needs a cluster, is left out. Every planted text is made up. The line shapes are those
of the proxy's own formatter (agentgateway v1.8.1, crates/core/src/telemetry.rs): text = time, tab, level, tab, module, tab, message, tab, key=value with
the values unquoted; JSON = level, time, scope, message, then the fields.
  1. the warnings with body or error_body, in both formats and for both proxies: the stored line is exactly the expected one, message and level are in it;
  2. an answer with several lines is one row, and nothing of its further lines is stored, indented or not, also when the field was split by the runtime;
  3. an answer quoted in a message, in the request line's error or in the exported record's error: what stands before it stays;
  4. lines of the proxy without these fields, its stderr, and lines of other programs that do have them are stored byte for byte;
  5. no planted text is anywhere in what the collector wrote;
  6. CONTROL: without the rule every planted text is stored (the test sees what it looks for);
  7. every line of the proxy's container is masked whatever fields it has (0.1.72): a further line of a text with several lines, also one that the
     receiver joins to the line before, one that is complete JSON or begins as the proxy's lines do, and one of 1 MiB. No session id, no query, no severity
     of its own, at most 16384 bytes and the mark. CONTROL: without the two groups of 0.1.72 each of these is seen;
  9. a line read from a log file arrives with an empty scope name and version, for every program (alerts count container lines by the empty scope name). It
     runs in the chart's pinned image, so it also holds for the next version of the image. CONTROL: without the step the file receiver's own name is there;
  8. every pipeline that reads the log files runs the rule before anything is sent, in every shape the chart renders in, the tenant shipper too.
ONLY=bench: the collector's CPU per line with and without the rule. Not part of CI.
Run: python3 tests/gateway-proxy-warning-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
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

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
from vendored import require as require_vendored  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
from collector_shapes import SHAPES, collector_docs, relays  # noqa: E402

CHART = "charts/otel-collector-daemonset"
CONTAINER = 'resource.attributes["k8s.container.name"] == "agentgateway"'
ROW_ERROR = ('replace_pattern(attributes["error"], "([\\\\s,]body=)', 'replace_pattern(attributes["error"], "((?i:fail(?:ed)? to ', 'replace_pattern(attributes["error"], "((?i:invalid ')
W = "(detail withheld)"
P = "PLANTED"
TS = "2026-12-24T23:12:14.023119Z"
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def is_rule(block):
    return any(CONTAINER in c for c in block.get("conditions") or [])


def is_scope_rule(block):
    """The step that empties the scope the file receiver writes (0.1.70)."""
    return block.get("context") == "scope" and 'set(name, "")' in block["statements"]


def without_scope_rule(transform):
    tr = copy.deepcopy(transform)
    tr["log_statements"] = [b for b in tr["log_statements"] if not is_scope_rule(b)]
    return tr


def file_scopes(raw):
    """{(scope name, scope version): number of lines} of the records that were read from a log file, in what the collector wrote."""
    out = {}
    for line in raw.rpartition("\n")[0].splitlines():
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                n = sum(any(a["key"] == "log.file.path" for a in lr.get("attributes") or []) for lr in sl.get("logRecords", []))
                if n:
                    k = (sl.get("scope", {}).get("name", ""), sl.get("scope", {}).get("version", ""))
                    out[k] = out.get(k, 0) + n
    return out


def is_line_rule(block):
    """The two groups of 0.1.72: they go by the container alone."""
    return is_rule(block) and any("mcp\\\\.session" in s or "16384" in s for s in block["statements"])


def without_line_rule(transform):
    tr = copy.deepcopy(transform)
    tr["log_statements"] = [b for b in tr["log_statements"] if not is_line_rule(b)]
    return tr


def without_rule(transform):
    tr = copy.deepcopy(transform)
    tr["log_statements"] = [b for b in tr["log_statements"] if not is_rule(b)]
    for b in tr["log_statements"]:
        b["statements"] = [s for s in b["statements"] if not s.startswith(ROW_ERROR)]
    return tr


# ----------------------------------------------------------------------------------- lines --
def text(level, module, msg, fields=""):
    return f"{TS}\t{level}\t{module}\t{msg}\t{fields}"


def js(level, scope, msg, *fields):
    """The proxy's JSON line: serde writes no spaces and keeps the order of the fields."""
    return json.dumps(dict([("level", level), ("time", TS), ("scope", scope)] + ([("message", msg)] if msg else []) + list(fields)), separators=(",", ":"), ensure_ascii=False)


PARSE = "failed to parse response"
IDS = "connection.id=3 request.id=7 "
SERDE = f'invalid type: string "{P}-ERROR", expected a map at line 1 column 9'
REQ = f"{TS}\terror\trequest gateway=krateo-system/edge listener=https route=krateo-system/llm http.method=POST http.status=503 protocol=llm "
QUOTED = "processing failed: Bedrock guardrail API error: status=400 Bad Request, body="

# an error of another kind stays, and the chart's masks for credentials and sign-in parameters run over it
CRED = f"upstream said no to https://svc:{P}-CRED1@api.example.com/cb?token={P}-CRED2&code={P}-CRED3&state={P}-CRED4&a=1 with eyJ{P}-CRED5-{'A' * 20} at once"
CRED_STORED = "upstream said no to https://<REDACTED>@api.example.com/cb?token=<REDACTED>&code=<REDACTED>&state=<REDACTED>&a=1 with <REDACTED-JWT> at once"


R = "<REDACTED>"
CUT = 16384
MARK = "...TRUNCATED"


def further_lines(tag):
    """[(id, the lines written, the lines stored, the severity texts stored)]: the further lines of a text with several lines (0.1.72). None: not looked at."""
    s, q, r, lv = f"{P}-SESSION-{tag}", f"{P}-QUERY-{tag}", f"{P}-REST-{tag}", f"{P}-LEVEL-{tag}"
    first = REQ + "a2a.method=message/send"
    rest = f'mcp.session.id={s} http.path=/mcp?a={q} url.query=a={q} http.referer=https://web.example/?a={q} duration=3ms'
    kept = f'mcp.session.id={R} http.path=/mcp?{R} url.query={R} http.referer=https://web.example/?{R} duration=3ms'
    obj = lambda sid, path, query: js("info", "made up", "hello", ("mcp.session.id", sid), ("http.path", path), ("url.query", query), ("referer", path))
    sent, stored = obj(s, f"/mcp?a={q}", f"a={q}"), obj(R, f"/mcp?{R}", R)
    long = js("info", "made up", "hello", ("note", "z" * 90000))
    twice = f'{{"level":"info","time":"{TS}","scope":"made up","level":"loud"}}'
    return [
        ("further-plain", [first, f"{r} {rest}"], [f"{first}\n{W}"], [""]),
        # the form of three recorded lines (v1.8.1), the last one with a single space in front; the values are made up
        ("further-recorded", [f"{TS}\tinfo\trequest gateway=default/default listener=listener0 route=default/tools http.method=POST http.version=HTTP/1.1 http.status=200 protocol=mcp "
                              "mcp.method.name=tools/call mcp.target=stub mcp.resource.type=tool gen_ai.tool.name=zqv", '{"made_up":"line"}',
                              f' mcp.session.id={s} duration=0ms user="" team="" tenant="" owner="" tool="zqv\\n{{\\"made_up\\":\\"line\\"}}\\n" path="/mcp"'],
         [f"{TS}\tinfo\trequest gateway=default/default listener=listener0 route=default/tools http.method=POST http.version=HTTP/1.1 http.status=200 protocol=mcp "
          f"mcp.method.name=tools/call mcp.target=stub mcp.resource.type=tool gen_ai.tool.name=zqv\n{W}"], [""]),
        ("further-indented", [first, f"  {r} {rest}"], [f"{first}\n{W}"], [""]),
        ("further-brace", [first, f"}} {r} {rest}"], [f"{first}\n{W}"], [""]),
        ("further-json", [first, sent], [first, stored], ["", "INFO"]),
        ("further-json-more", [first, sent, f"{r} {rest}"], [first, f"{stored}\n{W}"], ["", ""]),
        ("further-json-rest", [first, f"{sent} {rest}"], [first, f"{stored} {kept}"], None),
        ("further-text", [first, f"{TS}\tinfo\tmade up\t{rest}"], [first, f"{TS}\tinfo\tmade up\t{kept}"], ["", ""]),
        ("further-quoted", [first, f'{TS}\tinfo\tmade up\tmcp.session.id="{s}" http.path="/mcp?a={q}" url.query="a={q}" end=yes'],
         [first, f'{TS}\tinfo\tmade up\tmcp.session.id="{R}" http.path="/mcp?{R}" url.query="{R}" end=yes'], ["", ""]),
        ("further-level", [first, f'{{"level":"{lv}"}}', f'{{"level":"error","note":"{r}"}}'], [f"{first}\n{W}"], [""]),
        # the same with nothing before it to join: the rest of a text whose beginning was passed on already
        ("alone-level", [f'{{"level":"{lv}"}}', f'{{"level":"error","note":"{r}"}}'], [W], [""]),
        ("alone-one-level", [f'{{"level":"{lv}"}}'], [W], [""]),
        ("further-level-twice", [first, twice], [first, twice], ["", ""]),
        ("further-json-long", [first, long], [first, long[:CUT] + MARK], ["", "INFO"]),
        # an ordinary line of one request
        ("session-text", [REQ + f"mcp.session.id={s} duration=3ms"], [REQ + f"mcp.session.id={R} duration=3ms"], [""]),
        ("session-json", [js("info", "request", None, ("gateway", "krateo-system/edge"), ("mcp.session.id", s), ("http.status", 200))],
         [js("info", "request", None, ("gateway", "krateo-system/edge"), ("mcp.session.id", R), ("http.status", 200))], ["INFO"]),
    ]


def big_line(tag):
    """A further line of 1 MiB that is one complete JSON object: the receiver cuts it into several entries."""
    return js("info", "made up", "hello", ("note", "z" * (1 << 20)), ("mcp.session.id", f"{P}-BIG-{tag}"))


def proxy_lines(tag):
    """[(id, stream, the lines written, the lines stored)] of one proxy. The tag makes the planted texts of the two proxies different."""
    b, e, serde = f"{P}-BODY-{tag}", f"{P}-EB-{tag}", SERDE.replace("-ERROR", f"-ERROR-{tag}")
    out = [
        ("text-parse", "stdout", [text("warn", "agent_llm", PARSE, f'{IDS}error={serde} body={{"id":"{b}","text":"two words"}}')],
         [text("warn", "agent_llm", PARSE, f"{IDS}error={W}")]),
        ("text-parse-no-ids", "stdout", [text("warn", "agent_llm", PARSE, f"error={serde} body={b}")], [text("warn", "agent_llm", PARSE, f"error={W}")]),
        # the answer imitates the proxy's own fields: nothing of it is taken for a field
        ("text-imitates", "stdout", [text("warn", "agent_llm", PARSE, f"error=expected value at line 1 column 1 body={b} error={b} body={b} request gateway={b}")],
         [text("warn", "agent_llm", PARSE, f"error={W}")]),
        ("text-error-body", "stdout", [text("warn", "llm::policy::bedrock_guardrails", "Bedrock guardrail API returned error", f'status=400 Bad Request error_body={{"m":"{e}"}} error={e} guardrail_id=g-1')],
         [text("warn", "llm::policy::bedrock_guardrails", "Bedrock guardrail API returned error", "status=400 Bad Request")]),
        ("text-message", "stdout", [f"{TS}\twarn\tllm::policy\trequest guard error, failing open: Bedrock guardrail API error: status=400 Bad Request, body={{\"m\":\"{e}\"}}\t{IDS.strip()}"],
         [f"{TS}\twarn\tllm::policy\trequest guard error, failing open: Bedrock guardrail API error: status=400 Bad Request,"]),
        # several lines, not indented: the receiver joins them to the first, and what follows body= goes to the end of the entry
        ("text-lines", "stdout", [text("warn", "agent_llm", PARSE, "error=expected value at line 1 column 1 body=<html>"), f"<h1>{b}</h1>", f"{b} body={b}", f'{{"level":"{b}"}}'],
         [text("warn", "agent_llm", PARSE, f"error={W}")]),
        # several lines, indented: the receiver joins them to the line before
        ("text-indented", "stdout", [text("warn", "agent_llm", PARSE, "error=missing field `choices` at line 3 column 1 body={"), f'  "id": "{b}"', "}"],
         [text("warn", "agent_llm", PARSE, f"error={W}")]),
        ("text-request-error", "stdout", [REQ + f'error="{QUOTED}{{\\"m\\":\\"{e}\\"}}" reason=Internal duration=3ms'], [REQ + f'error="{QUOTED}{W}" reason=Internal duration=3ms']),
        ("json-parse", "stdout", [js("warn", "agent_llm", PARSE, ("error", serde), ("body", f'{{"id":"{b}"}}\n<b>"{b}"</b>\\'))], [js("warn", "agent_llm", PARSE, ("error", W))]),
        ("json-error-body", "stdout", [js("warn", "agentgateway::llm::policy::azure_content_safety", "Azure Content Safety API returned error", ("status", "400 Bad Request"), ("error_body", f'"body":"{e}"'), ("endpoint", "safety.example.com"))],
         [js("warn", "agentgateway::llm::policy::azure_content_safety", "Azure Content Safety API returned error", ("status", "400 Bad Request"), ("endpoint", "safety.example.com"))]),
        ("json-message", "stdout", [js("warn", "agentgateway::llm::policy", f'response guard error, failing open: Azure Content Safety API error: status=500, body={{"m":"{e}"}}')],
         [js("warn", "agentgateway::llm::policy", f"response guard error, failing open: Azure Content Safety API error: status=500, body={W}")]),
        ("json-request-error", "stdout", [js("error", "request", None, ("gateway", "krateo-system/edge"), ("http.status", 503), ("error", QUOTED + f'{{"m":"{e}"}}'), ("reason", "Internal"))],
         [js("error", "request", None, ("gateway", "krateo-system/edge"), ("http.status", 503), ("error", QUOTED + W), ("reason", "Internal"))]),
    ]
    for form, line in (("text", lambda e: text("warn", "proxy", "upstream failed", f"error={e}")), ("text-request", lambda e: REQ + f'error="{e}" reason=Internal'),
                       ("json", lambda e: js("warn", "proxy", "upstream failed", ("error", e))), ("json-request", lambda e: js("error", "request", None, ("gateway", "krateo-system/edge"), ("error", e)))):
        out.append((f"{form}-credentials", "stdout", [line(CRED)], [line(CRED_STORED)]))
        # a text that was withheld before it was written is stored as it is
        for k, e in (("sentence", f"failed to marshal response: {W}"), ("type", f"processing failed: invalid type: {W}"), ("field", f"unknown field {W}")):
            if not (form == "text" and k == "sentence"):
                out.append((f"same-withheld-{form}-{k}", "stdout", [line(e)], [line(e)]))
    out += [
        # a line the proxy wrote in a test with made-up content, word for word
        ("text-recorded", "stdout", [f"2026-12-26T17:26:31.412919Z\twarn\tagent_llm\tfailed to parse response\tconnection.id=9 request.id=37 error=expected ident at line 1 column 2 body=this is not JSON: {b}"],
         [f"2026-12-26T17:26:31.412919Z\twarn\tagent_llm\tfailed to parse response\tconnection.id=9 request.id=37 error={W}"]),
        ("text-request-decode", "stdout", [REQ + f'error="Fail to decode response: {e}" reason=Internal'], [REQ + f'error="Fail to decode response: {W}" reason=Internal']),
        ("json-request-marshal", "stdout", [js("info", "request", None, ("gateway", "krateo-system/edge"), ("error", f"failed to marshal response: {e}"))], [js("info", "request", None, ("gateway", "krateo-system/edge"), ("error", f"failed to marshal response: {W}"))]),
    ]
    three = [f'{{"a": "{b}"', f"{b} second", f"{e} third"]
    out += [
        # three lines, planted texts in the second and the third
        ("text-lines-body", "stdout", [text("warn", "agent_llm", PARSE, f"{IDS}error=expected ident at line 1 column 2 body={three[0]}"), *three[1:]], [text("warn", "agent_llm", PARSE, f"{IDS}error={W}")]),
        ("text-lines-error-body", "stdout", [text("warn", "llm::policy::azure_content_safety", "Azure Content Safety API returned error", f"{IDS}status=500 error_body={three[0]}"), three[1], three[2] + " endpoint=safety.example.com"],
         [text("warn", "llm::policy::azure_content_safety", "Azure Content Safety API returned error", f"{IDS}status=500")]),
        ("json-lines-body", "stdout", [js("warn", "agent_llm", PARSE, ("connection.id", 9), ("error", "expected ident at line 1 column 2"), ("body", "\n".join(three)))], [js("warn", "agent_llm", PARSE, ("connection.id", 9), ("error", W))]),
        ("json-lines-error-body", "stdout", [js("warn", "agentgateway::llm::policy::bedrock_guardrails", "Bedrock guardrail API returned error", ("status", "400"), ("error_body", "\n".join(three)), ("guardrail_id", "g-1"))],
         [js("warn", "agentgateway::llm::policy::bedrock_guardrails", "Bedrock guardrail API returned error", ("status", "400"), ("guardrail_id", "g-1"))]),
        # a further line that begins with a date, a full time, a time and a level, or a JSON object is still a further line: time TAB level TAB is wanted
        ("text-lines-dates", "stdout", [text("warn", "agent_llm", PARSE, "error=x body=first"), f"2026-12-26 {b}", f"{TS} {b}", f"{TS}\t{b}\tx", f"{TS}\tinfo {b}", f"{TS} warn agent_llm {b}", f'{{"level":"info","note":"{b}"}}'],
         [text("warn", "agent_llm", PARSE, f"error={W}")]),
        # a decoder's error without the fields
        ("text-stream", "stdout", [text("error", "agent_llm::conversion::bedrock", "failed to deserialize bedrock stream event", f"{IDS}error={serde}")], [text("error", "agent_llm::conversion::bedrock", "failed to deserialize bedrock stream event", f"{IDS}error={W}")]),
        ("text-sentence", "stdout", [f"{TS}\twarn\tllm::policy\trequest guard error, failing open: Failed to parse Azure Content Safety analyzeText response: {serde}\t{IDS.strip()}"],
         [f"{TS}\twarn\tllm::policy\trequest guard error, failing open: Failed to parse Azure Content Safety analyzeText response: {W}"]),
        ("text-quoting", "stdout", [text("warn", "mcp::guardrails::client", "mcpGuardrails: ignoring unparseable mcp_error payload", f"method=tools/list error=unknown variant `{e}`, expected `a` at line 1 column 3")],
         [text("warn", "mcp::guardrails::client", "mcpGuardrails: ignoring unparseable mcp_error payload", f"method=tools/list error=unknown variant {W}")]),
        ("text-event-body", "stdout", [f"{TS}\tdebug\tagent_llm::conversion::bedrock\tAWS event body: {b}\t"], [f"{TS}\tdebug\tagent_llm::conversion::bedrock\tAWS event body: {W}"]),
        ("json-stream", "stdout", [js("error", "agent_llm::conversion::bedrock", "failed to deserialize bedrock stream event", ("error", serde))], [js("error", "agent_llm::conversion::bedrock", "failed to deserialize bedrock stream event", ("error", W))]),
        ("json-sentence", "stdout", [js("warn", "agentgateway::llm::policy", f"request guard error, failing open: Failed to parse Bedrock guardrail response: {serde}")],
         [js("warn", "agentgateway::llm::policy", f"request guard error, failing open: Failed to parse Bedrock guardrail response: {W}")]),
        ("json-quoting", "stdout", [js("warn", "agentgateway::mcp", "upstream failed", ("error", f"stream: unknown field `{e}`, expected `a`"), ("target", "t1"))], [js("warn", "agentgateway::mcp", "upstream failed", ("error", f"stream: unknown field {W}"), ("target", "t1"))]),
        # the request line (level info too): the kind of failure stays, the detail goes, the fields behind it stay
        ("text-request-parse", "stdout", [REQ.replace("\terror\t", "\tinfo\t") + 'error="failed to parse response: ' + serde.replace('"', '\\"') + '" reason=Internal duration=3ms'],
         [REQ.replace("\terror\t", "\tinfo\t") + f'error="failed to parse response: {W}" reason=Internal duration=3ms']),
        ("text-request-sentence", "stdout", [REQ + f'error="processing failed: Failed to parse Bedrock guardrail response: {e}" reason=Internal'], [REQ + f'error="processing failed: Failed to parse Bedrock guardrail response: {W}" reason=Internal']),
        ("text-request-quoting", "stdout", [REQ + f'error="processing failed: unknown variant `{e}`, expected `a`" reason=Internal'], [REQ + f'error="processing failed: unknown variant {W}" reason=Internal']),
        ("json-request-parse", "stdout", [js("info", "request", None, ("gateway", "krateo-system/edge"), ("error", f"failed to parse response: {serde}"), ("reason", "Internal"))],
         [js("info", "request", None, ("gateway", "krateo-system/edge"), ("error", f"failed to parse response: {W}"), ("reason", "Internal"))]),
        # a request line above 16 KB: the runtime writes it in parts, the receiver joins them BEFORE the rule, so its end is not taken for a further line. The stored line has the
        # length limit it had before (16384 bytes and the mark)
        ("split-request", "stdout", [REQ + 'user_agent="' + "u" * 40000 + '" duration=3ms'], [(REQ + 'user_agent="' + "u" * 40000)[:16384] + "...TRUNCATED"]),
        ("split-same-line", "stdout", [text("info", "proxy", "a long line", "note=" + "n" * 40000 + " end=yes")], [text("info", "proxy", "a long line", "note=" + "n" * 40000 + " end=yes")[:CUT] + MARK]),
        ("split-same-json", "stdout", [js("info", "proxy", "a long line", ("note", "n" * 40000), ("end", "yes"))], [js("info", "proxy", "a long line", ("note", "n" * 40000), ("end", "yes"))[:CUT] + MARK]),
    ]
    out += [(cid, "stdout", sent, stored) for cid, sent, stored, _ in further_lines(tag)]
    # nothing to remove: byte for byte
    for cid, stream, line in [
        ("same-request", "stdout", REQ + 'error="upstream call timeout" reason=Timeout duration=3ms user_agent="made up"'),
        ("same-error", "stdout", text("warn", "proxy", "upstream MCP stream failed", "error=connection refused (os error 111)")),
        ("same-word", "stdout", text("info", "proxy", "the request body was read", "body_bytes=12 anybody=yes")),
        ("same-json", "stdout", js("warn", "downstream connection", "failed to terminate TLS", ("src.addr", "10.0.0.55:40000"), ("error", '"received corrupt message"'))),
        ("same-json-word", "stdout", js("info", "proxy", "the body was read", ("body_bytes", 12), ("nobody", "yes"))),
        ("same-no-fields", "stdout", f"{TS}\tinfo\tstate_manager\tstarting"),
        ("same-stderr", "stderr", "thread 'main' panicked at crates/core/src/lib.rs:1:1: made up"),
        ("same-stderr-note", "stderr", "note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace"),
    ]:
        out.append((cid, stream, [line], [line]))
    return out


OTHER = [text("warn", "agent_llm", PARSE, f"error=a b body=kept {P}KEEP"), js("warn", "agent_llm", PARSE, ("error", "kept"), ("body", f"kept {P}KEEP")), f"a plain line, body=kept {P}KEEP", "<html>", "Traceback (most recent call last):", "ValueError: invalid type: kept", "2026-12-26 failed to parse x: kept"]
# (folder below /var/log/pods, the lines): the two proxies have different names and namespaces; the others are a container beside the proxy, a pod whose name only
# looks like a proxy's, and the proxy's controller
PODS = {"edge": "krateo-system_krateo-gateway-5d9f-abcde_11111111-1111-1111-1111-111111111111/agentgateway",
        "agents": "agents_krateo-agent-gateway-7c6b-fghij_22222222-2222-2222-2222-222222222222/agentgateway"}
OTHERS = {"beside": "krateo-system_krateo-gateway-5d9f-abcde_11111111-1111-1111-1111-111111111111/hop",
          "named-alike": "default_agentgateway-0_33333333-3333-3333-3333-333333333333/app",
          "controller": "krateo-system_agentgateway-6b8-klmno_44444444-4444-4444-4444-444444444444/controller"}


def cri(stream, line, n):
    """The line as containerd writes it: parts of 16 KB marked P, the last one F. n goes into the time and differs per file: the receiver knows a file by its
    first 1000 bytes, so two files with the same text and the same time would be one file to it."""
    parts = [line[i:i + 16384] for i in range(0, len(line), 16384)] or [""]
    return "".join(f"2026-12-24T23:12:14.{n:09d}Z {stream} {'F' if i == len(parts) - 1 else 'P'} {x}\n" for i, x in enumerate(parts))


# ------------------------------------------------------------------------------------- run --
def daemonset(root):
    require_vendored(str(root / CHART))
    docs = collector_docs(root, "otel-collector-daemonset", [])
    relay = next(c for c in relays(docs).values() if "filelog" in c["receivers"])
    return relay, next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]["containers"][0]["image"]


def config(relay, transform):
    svc, procs, pipes = relay["service"]["pipelines"], {}, {}
    for name, recv, exp in (("logs", "filelog", "file/files"), ("logs/gateway", "otlp", "file/rows")):
        use = [p for p in svc[name]["processors"] if p != "k8sattributes" and not p.startswith("transform/identity-")]
        procs.update({p: transform if p == "transform" else relay["processors"][p] for p in use})
        pipes[name] = {"receivers": [recv], "processors": use, "exporters": [exp]}
    flog = copy.deepcopy(relay["receivers"]["filelog"])
    flog.pop("storage", None)
    return {"receivers": {"filelog": flog, "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procs,
            "exporters": {"file/files": {"path": "/out/files.jsonl", "flush_interval": "200ms"}, "file/rows": {"path": "/out/rows.jsonl", "flush_interval": "200ms"}},
            "service": {"pipelines": pipes}}


def post(port, records, resource):
    body = {"resourceLogs": [{"resource": {"attributes": [kv(*x) for x in resource.items()]}, "scopeLogs": [{"scope": {"name": "request"}, "logRecords": records}]}]}
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(body).encode(), headers={"content-type": "application/json"}, method="POST"), timeout=20).read()


def kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def records(path):
    """[(resource attributes, record)] of a file exporter's output."""
    flat = lambda ats: {a["key"]: next(iter(a["value"].values()), None) for a in ats or []}
    out = []
    for line in path.read_text().rpartition("\n")[0].splitlines() if path.exists() else []:  # whole lines only: the collector may be writing the last one
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                out += [(flat(rl["resource"].get("attributes")), {**lr, "attributes": flat(lr.get("attributes"))}) for lr in sl.get("logRecords", [])]
    return out


class Collector:
    def __init__(self, image, cfg, *publish):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="gwwarn-")); os.chmod(self.work, 0o755)
        for d in ("pods", "out"):
            (self.work / d).mkdir(); os.chmod(self.work / d, 0o777)
        (self.work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(self.work / "otel.yaml", 0o644)
        self.name = "gwwarn-" + uuid.uuid4().hex[:8]
        ports = [x for host, inner in publish for x in ("-p", f"127.0.0.1:{host}:{inner}")]
        sh("docker", "run", "-d", "--name", self.name, "--user", "0:0", "--cpus=2", *ports, "-v", f"{self.work / 'pods'}:/var/log/pods:ro", "-v", f"{self.work}:/cfg:ro",
           "-v", f"{self.work / 'out'}:/out", image, "--config=/cfg/otel.yaml")
        for _ in range(120):
            if "Everything is ready" in self.log():
                return
            time.sleep(0.5)
        log = self.log(); self.close()
        raise SystemExit("the collector did not start:\n" + log[-3000:])

    def log(self):
        r = sh("docker", "logs", self.name, check=False)
        return r.stdout + r.stderr

    def close(self):
        sh("docker", "rm", "-f", self.name, check=False)
        shutil.rmtree(self.work, ignore_errors=True)


def run(image, cfg):
    """Everything through one collector. -> ({(pod, case): [(resource, record)]}, {case: attributes} of the exported records, all output as text, the log)"""
    port = free_port()
    c = Collector(image, cfg, (port, 4318))
    try:
        time.sleep(3)  # the receiver looks at the folder before the files appear: a file that appears later is read from its start
        case_of, want = {}, 0
        for tag, folder in {**PODS, **OTHERS}.items():
            d = c.work / "pods" / folder
            d.mkdir(parents=True)
            # one file per case: a case cannot be joined to the next
            for i, (cid, stream, lines, stored) in enumerate(proxy_lines(tag) if tag in PODS else [("other", "stdout", OTHER, OTHER)]):
                (d / f"{i}.log").write_text("".join(cri(stream, x, len(case_of) + 1) for x in lines))
                case_of[f"/var/log/pods/{folder}/{i}.log"] = (tag, cid)
                want += len(stored)
            if tag in PODS:  # the runtime splits a long line; the receiver makes it one again
                (d / "90.log").write_text(cri("stdout", split_line(tag), len(case_of) + 1))
                case_of[f"/var/log/pods/{folder}/90.log"] = (tag, "text-split")
                want += 1
                (d / "91.log").write_text(cri("stdout", REQ + "a2a.method=x", len(case_of) + 1) + cri("stdout", big_line(tag), len(case_of) + 1))
                case_of[f"/var/log/pods/{folder}/91.log"] = (tag, "big")  # how many entries it becomes is the receiver's affair: not in the count
        rows = [(k, sent) for k, sent, _ in ROWS]
        post(port, [{"timeUnixNano": str(time.time_ns()), "severityNumber": 17, "severityText": "ERROR", "body": {"stringValue": "request"},
                     "attributes": [kv("t", x), kv("gateway", "krateo-system/edge"), kv("route", "krateo-system/llm"), kv("http.status", "503"), kv("error", e)]} for x, e in rows], {"service.name": "agentgateway"})
        last, quiet, end = -1, time.monotonic(), time.monotonic() + 180
        while time.monotonic() - quiet < 15 and time.monotonic() < end:  # the receiver holds the last entry of a file for 5 seconds
            got = len(records(c.work / "out" / "files.jsonl"))
            if got != last:
                last, quiet = got, time.monotonic()
            time.sleep(1)
        by_case = {}
        for res, lr in records(c.work / "out" / "files.jsonl"):
            by_case.setdefault(case_of.get(lr["attributes"].get("log.file.path"), ("?", "?")), []).append((res, lr))
        exported = {lr["attributes"].get("t"): lr["attributes"] for _, lr in records(c.work / "out" / "rows.jsonl")}
        raw = "".join(x.read_text().rpartition("\n")[0] + "\n" for x in sorted((c.work / "out").glob("*.jsonl")))
        return by_case, exported, raw, c.log(), want, last - sum(len(v) for (_, cid), v in by_case.items() if cid == "big")
    finally:
        c.close()


# the exported record's error: (case, sent, stored)
ROWS = [("quoted", QUOTED + f'{{"m":"{P}-EB-row"}}', QUOTED + W), ("sentence", f"processing failed: Failed to parse Bedrock guardrail response: {P}-SENTENCE-row", f"processing failed: Failed to parse Bedrock guardrail response: {W}"),
        ("parse", f"failed to parse response: {P}-PARSE-row", f"failed to parse response: {W}"), ("quoting", f"processing failed: invalid value: string {P}-VALUE-row", f"processing failed: invalid value: {W}"),
        ("decode", f"failed to decode response: {P}-DECODE-row", f"failed to decode response: {W}"),
        ("credentials", CRED, CRED_STORED), ("withheld", f"failed to parse response: {W}", f"failed to parse response: {W}"), ("withheld-type", f"x: invalid type: {W}", f"x: invalid type: {W}"),
        ("ordinary", "upstream call timeout", "upstream call timeout")]


def split_line(tag):
    return text("warn", "agent_llm", PARSE, f"error=x body={P}-BODY-{tag} " + "y" * 20000 + f" {P}-BODY-{tag}")


def bodies(recs):
    return [lr["body"].get("stringValue", "") for _, lr in recs or []]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image = daemonset(root)
    tr = relay["processors"]["transform"]
    if os.environ.get("ONLY") == "bench":
        return bench(image, tr)
    plants = [f"{P}-{k}-{tag}" for tag in PODS for k in ("BODY", "EB", "ERROR", "SESSION", "QUERY", "REST", "LEVEL")] + [f"{P}-{k}-row" for k in ("EB", "SENTENCE", "VALUE", "DECODE")]  # -PARSE-row was withheld before this rule
    print(f"--- the chart as rendered ({sum(is_rule(b) for b in tr['log_statements'])} groups of the rule)")
    got, rows, raw, log, want, n = run(image, config(relay, tr))
    bad = [x for x in log.splitlines() if "\terror\t" in x]
    check(not bad, "the collector ran the chart's pipelines without an error" + (f": {bad[0][:300]}" if bad else ""))
    check(n == want, f"every line arrived once ({n} of {want})")
    for tag in PODS:
        for cid, stream, lines, stored in proxy_lines(tag) + [("text-split", "stdout", [split_line(tag)], [text("warn", "agent_llm", PARSE, f"error={W}")])]:
            recs = got.get((tag, cid))
            b = bodies(recs)
            check(b == stored, f"{'4' if cid.startswith('same-') else '2' if cid in ('text-lines', 'text-indented', 'text-split') else '1/3'}. {tag} {cid}: stored as expected" + ("" if b == stored else f" (got {str(b)[:500]})"))
            if cid in ("text-parse", "json-parse"):
                check(b and PARSE in b[0] and "warn" in b[0] and (cid != "json-parse" or recs[0][1].get("severityNumber") == 13), f"1. {tag} {cid}: message and level are still there")
    for tag in OTHERS:
        check(bodies(got.get((tag, "other"))) == OTHER, f"4. {tag}: the lines of another program are stored byte for byte, body fields and all")
    for tag in PODS:
        for cid, _, _, levels in further_lines(tag):
            if levels is None:
                continue
            sev = [lr.get("severityText", "") for _, lr in got.get((tag, cid)) or []]
            nums = [lr.get("severityNumber", 0) for _, lr in got.get((tag, cid)) or []]
            check(sev == levels and nums == [9 if x else 0 for x in levels], f"7. {tag} {cid}: the severity is the proxy's or none ({str(sev)[:200]}, {nums})")
        big = bodies(got.get((tag, "big")))
        check(len(big) > 2 and len(big[1]) == CUT + len(MARK) and big[1].endswith(MARK) and set(big[2:]) == {W},
              f"7. {tag}: a further line of 1 MiB is cut to {CUT} bytes and the mark, what the receiver cut off it is withheld ({len(big)} entries, lengths {[len(x) for x in big][:4]})")
    longest = max(len(b.encode()) for (tag, _), recs in got.items() if tag in PODS for b in bodies(recs))
    check(longest <= CUT + len(MARK), f"7. no line of the proxies is longer than the limit and the mark ({longest} bytes)")
    names = {res.get("k8s.container.name") for (tag, _), recs in got.items() if tag in PODS for res, _ in recs}
    check(names == {"agentgateway"}, f"the container's name comes from the path of the log file ({sorted(map(str, names))})")
    for k, _, stored in ROWS:
        e = rows.get(k, {}).get("error")
        check(e == stored, f"3. the exported record's error, {k}: stored as expected ({e!r})")
    left = [x for x in plants + [f"{P}-PARSE-row", f"{P}-CRED", f"{P}-BIG"] if x in raw or x.upper() in raw]  # a level is stored in capitals
    check(not left and raw.count(f"{P}KEEP") == 3 * len(OTHERS), f"5. no planted text is in anything the collector wrote ({left})")
    scopes = file_scopes(raw)
    check(set(scopes) == {("", "")} and scopes[("", "")] >= want, f"9. every line read from a log file has an empty scope name and version ({scopes})")
    print("--- control: the rule taken out, and the step that empties the scope")
    _, _, raw0, _, _, n0 = run(image, config(relay, without_scope_rule(without_rule(tr))))
    named = file_scopes(raw0)
    check(named and all(name.endswith("/filelogreceiver") for name, _ in named), f"9. CONTROL: without the step the lines have the file receiver's name ({named})")
    seen = [x for x in plants if x in raw0]
    check(n0 == want and seen == plants, f"6. CONTROL: without the rule {len(seen)} of {len(plants)} planted texts are stored (the test sees what it looks for)")
    print("--- control: the two groups of 0.1.72 taken out")
    check(sum(is_line_rule(b) for b in tr["log_statements"]) == 2, "7. the control takes out two groups")
    got1, _, raw1, _, _, _ = run(image, config(relay, without_line_rule(tr)))
    for tag in PODS:
        b = lambda cid: "".join(bodies(got1.get((tag, cid))))
        sev = lambda cid: [lr.get("severityText", "") for _, lr in got1.get((tag, cid)) or []]
        for what, seen in (("the session id of an ordinary line", f"{P}-SESSION-{tag}" in b("session-text")), ("the session id in a further JSON line", f"{P}-SESSION-{tag}" in b("further-json")),
                           ("the query in a further line", f"{P}-QUERY-{tag}" in b("further-text")), ("the text of an indented further line", f"{P}-REST-{tag}" in b("further-indented")),
                           ("the text of a further line that begins with }", f"{P}-REST-{tag}" in b("further-brace")), ("a level that is not the proxy's", f"{P}-LEVEL-{tag}".upper() in sev("alone-one-level")),
                           ("a second level in one line", "LOUD" in sev("further-level-twice")), ("a further line above the limit", len(b("further-json-long")) > 90000),
                           ("a further line of 1 MiB above the limit", max(map(len, bodies(got1.get((tag, "big"))) or [""])) > CUT + len(MARK))):
            check(seen, f"7. CONTROL {tag}: without them {what} is stored")
    print("--- every shape of the chart")
    for chart, shape, args, _ in SHAPES:
        if chart != "otel-collector-daemonset":
            continue
        for name, cfg in relays(collector_docs(root, chart, args)).items():
            for pn, pipe in cfg["service"]["pipelines"].items():
                if "filelog" in pipe["receivers"]:
                    rules = sum(is_rule(b) for b in ((cfg["processors"].get("transform") or {}).get("log_statements") or [])) if "transform" in pipe["processors"] else 0
                    empties = [i for i, b in enumerate(((cfg["processors"].get("transform") or {}).get("log_statements") or [])) if is_scope_rule(b)]
                    check(len(empties) == 1 and "transform" in pipe["processors"], f"9. {shape}, {name}, pipeline {pn}: the scope of a file line is emptied before the exporters")
                    check(rules == 4, f"8. {shape}, {name}, pipeline {pn}: the rule runs before the exporters ({rules} groups)")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    sys.exit(1 if FAILS else 0)


def bench(image, tr, count=200_000, per=1000, repeats=3):
    """CPU per line of the chart's `transform`, with and without the rule, the runs taken in turn: otlp -> transform -> nop."""
    pod = '{"level":"info","ts":"2026-12-21T10:00:00.123Z","logger":"controller.composition","msg":"reconcile finished","namespace":"tenant-a","name":"web-%d","result":"ok"}'
    loads = {"a line of another program": ("app", lambda i: pod % i), "a request line of the proxy": ("agentgateway", lambda i: REQ + f'duration={i}ms user_agent="made up"'),
             "a warning with the field": ("agentgateway", lambda i: text("warn", "agent_llm", PARSE, f"{IDS}error=expected value at line 1 column {i} body=" + "z" * 1024))}

    def cpu(port):
        for x in urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode().splitlines():
            if x.startswith("otelcol_process_cpu_seconds"):
                return float(x.split()[-1])
        raise SystemExit("no otelcol_process_cpu_seconds in the collector's metrics")

    def one(transform, load):
        container, line = loads[load]
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": transform}, "exporters": {"nop": {}},
               "service": {"telemetry": {"metrics": {"level": "normal", "readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                           "pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["nop"]}}}}
        p, m = free_port(), free_port()
        c = Collector(image, cfg, (p, 4318), (m, 8888))
        send = lambda n0: post(p, [{"timeUnixNano": str(time.time_ns()), "severityNumber": 9, "body": {"stringValue": line(n0 + k)}, "attributes": [kv("log.iostream", "stdout")]} for k in range(per)],
                               {"k8s.container.name": container})
        try:
            for k in range(20):
                send(k * per)
            time.sleep(2); c0 = cpu(m)
            for k in range(count // per):
                send(k * per)
            time.sleep(2)
            return (cpu(m) - c0) / count * 1e6
        finally:
            c.close()

    for load in loads:
        res = {"without": [], "with": []}
        for k in range(repeats):
            for tag in (("without", "with") if k % 2 == 0 else ("with", "without")):
                res[tag].append(one(tr if tag == "with" else without_rule(tr), load))
        mid = {k: sorted(v)[repeats // 2] for k, v in res.items()}
        print(f"COST {load}: microseconds of CPU per line, median of {repeats}: without {mid['without']:.2f} {[round(x, 2) for x in res['without']]}, "
              f"with {mid['with']:.2f} {[round(x, 2) for x in res['with']]}, added {mid['with'] - mid['without']:+.2f}", flush=True)


if __name__ == "__main__":
    main()
