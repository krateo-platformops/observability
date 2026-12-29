#!/usr/bin/env python3
"""Functional test of otel-collector-daemonset's gateway audit projection (observability#138).

The input is what the REAL proxy writes: tests/fixtures/gateway-access-log.otlp.jsonl was produced by
agentgateway v1.5.0 running agentgateway-policies' rendered access-log CEL
(krateo-agentiko/agentgateway-policies hack/accesslog-facts-docker.py --keep), with JWTs minted at
run time: plain, delegated two deep, an actor with no class, legacy (no `principal`), a 0xFF
x-forwarded-for, a JWT in baggage. Its mcp.session.id values were replaced by a placeholder (the
proxy's are base64 session JSON, which the security scan's JWT rule would flag); the projection
never writes that key. Synthetic variants are DERIVED from those records here (a denied hop, a
backend failure, an unknown MCP method, a deep chain, a long user agent, an _OTHER method).

The chart is rendered and the gateway-audit pipelines run exactly as rendered, with two changes for
Docker: the clickhouse exporters become file exporters, and k8sattributes (which needs the API
server) is left out of the pipelines that have it. The records are sent to the collector over
OTLP/HTTP, and the checks run on what it writes:
  * every projected record passes `auditschema check -writer gateway` (krateo-platformops/audit
    v0.13.0, the library's own checker, which also refuses a status code on a denied record);
  * which records are projected: the acting hops, and an MCP method on neither list; and which
    are excluded and COUNTED (krateo.gateway_audit.excluded, per protocol and method);
  * each mapping: actor, class, delegation chain ending with the subject's class, outcome, target,
    source_ips, user agent cut, incomplete markers in the library's order;
  * the closed set: no access-log key survives, and no bearer token appears anywhere;
  * a falsifier: removing each input a required key is built from makes auditschema report it.

Run: python3 tests/gateway-audit-docker.py [repo-root]
Needs docker, helm, go (to build auditschema, or AUDITSCHEMA=/path/to/binary). Exit 0 = all passed.
"""
# TODO(audit v0.34.0-rc is out): raise the pinned checker (v0.13.0) to it and remove the two skips of the xff-omitted rows (they exist only because the old checker rejects the source_ips marker for the gateway writer).
import copy
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from agentgateway_access_log_v16 import convert_request, one_packet  # noqa: E402

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
AUDIT_LIB = "github.com/krateo-platformops/audit/cmd/auditschema@v0.13.0"
SCOPE = "github.com/krateo-platformops/observability/gateway-audit"
PIPES = ["logs/gateway-audit", "logs/gateway-audit-excluded", "metrics/gateway-audit-excluded"]
FAILS = []
LABEL = ""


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


def test_config(relay):
    svc = relay["service"]["pipelines"]
    for p in PIPES:
        if p not in svc:
            raise SystemExit(f"rendered config has no pipeline {p}")
    pipes = {p: copy.deepcopy(svc[p]) for p in PIPES}
    used_proc = {x for p in pipes.values() for x in p.get("processors", [])} - {"k8sattributes"}
    for p in pipes.values():
        p["processors"] = [x for x in p.get("processors", []) if x != "k8sattributes"]
        p["receivers"] = ["otlp" if r == "otlp" else r for r in p["receivers"]]
        p["exporters"] = [{"clickhouse/audit": "file/audit", "clickhouse": "file/metrics", "clickhouse/metrics": "file/metrics"}.get(e, e) for e in p["exporters"]]
    return {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {k: v for k, v in relay["processors"].items() if k in used_proc},
        "connectors": {k: v for k, v in relay["connectors"].items() if k == "count/gateway-audit-excluded"},
        "exporters": {"file/audit": {"path": "/out/audit.jsonl", "flush_interval": "1s"},
                      "file/metrics": {"path": "/out/metrics.jsonl", "flush_interval": "1s"}},
        "service": {"pipelines": pipes},
    }


# ------------------------------------------------------------------------------------- records --
def attrs_of(lr):
    return {a["key"]: (next(iter(a["value"].values())) if a["value"] else None) for a in lr.get("attributes", [])}


def set_attr(lr, key, value):
    lr["attributes"] = [a for a in lr["attributes"] if a["key"] != key]
    if isinstance(value, list):  # a real OTLP array; its items are strings, or numbers to plant a non-string element
        lr["attributes"].append({"key": key, "value": {"arrayValue": {"values": [
            {"stringValue": v} if isinstance(v, str) else {"intValue": str(v)} for v in value]}}})
    elif isinstance(value, bool):
        lr["attributes"].append({"key": key, "value": {"boolValue": value}})
    elif value is not None:
        lr["attributes"].append({"key": key, "value": {"stringValue": value} if isinstance(value, str) else {"intValue": str(value)}})


def fixtures(root):
    reqs = [json.loads(l) for l in (root / "tests/fixtures/gateway-access-log.otlp.jsonl").read_text().splitlines() if l.strip()]
    # One request per record, each tagged with a test id (attribute `t`, dropped by keep_keys) so
    # the checks can find each record's projection, whatever order the collector writes them in.
    out = []
    for req in reqs:
        for rl in req["resourceLogs"]:
            for sl in rl["scopeLogs"]:
                for lr in sl["logRecords"]:
                    out.append((rl["resource"], sl["scope"], lr))
    return out


def wrap(resource, scope, lr):
    return {"resourceLogs": [{"resource": resource, "scopeLogs": [{"scope": scope, "logRecords": [lr]}]}]}


# Documentation addresses (RFC 5737), unlike any peer the other cases use: searched for in the WHOLE audit row.
VISITOR_SRC = "198.51.100.77:5555"
VISITOR_VERIFIED = "203.0.113.99"
CALLER_HOST = "caller-host.example"


GROUPS_SAMPLES = pathlib.Path(__file__).resolve().parent / "fixtures" / "agentgateway-0.8.30-groups-samples.txt"
GROUPS_OTLP = pathlib.Path(__file__).resolve().parent / "fixtures" / "agentgateway-0.8.30-groups-otlp-samples.txt"


def groups_samples():
    """The real lines a gateway 0.8.30 wrote, text and JSON format, as {case-id: (team, groups)} where `groups` is the value of the field itself:
    the JSON list as a string, with the log format's own quoting undone (text: key="..." with \\" and \\\\; JSON: the string's own escapes).
    That is what the gateway's OTLP log record carries as the attribute. A line without the field gives groups None."""
    import re
    out = {}
    for line in GROUPS_SAMPLES.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        m = re.match(r"REVIEW-SAMPLE groups, (text|json) log format, case (\w+) ", line)
        fmt, case = m.group(1), m.group(2)
        if fmt == "json":
            rec = json.loads(line[line.index(': {"level"') + 2:])
            out[f"gjson-{case}"] = (rec.get("team"), rec.get("groups"))
        else:
            fields = {k: v for k, v in re.findall(r'(\w[\w.]*)=("(?:[^"\\]|\\.)*"|\S*)', line.split("\t", 2)[2])}
            def unq(v):
                return re.sub(r"\\(.)", r"\1", v[1:-1]) if v.startswith('"') else v
            out[f"gtext-{case}"] = (unq(fields["team"]), unq(fields["groups"]) if "groups" in fields else None)
    # The same cases as the gateway's OTLP records themselves (attribute = [type, value]): `groups` is a stringValue holding the JSON text and
    # absent when the token has no groups claim; `team` a stringValue next to it.
    for line in GROUPS_OTLP.read_text(encoding="utf-8").splitlines():
        m = re.match(r"REVIEW-SAMPLE groups, OTLP record, case (\w+) .*? groups=(null|\[.*?\]) team=(\[.*\])$", line)
        if not m:
            continue
        grp, team = json.loads(m.group(2)), json.loads(m.group(3))
        assert team[0] == "stringValue" and (grp is None or grp[0] == "stringValue"), line
        out[f"gotlp-{m.group(1)}"] = (team[1], grp[1] if grp else None)
    return out


# (id, team, groups, expected user.roles; None = the key is absent): what a `groups` value of each shape must give.
GROUPS_SYNTHETIC = [
    ("g-missing-team", "x,y", None, ["x", "y"]),                       # gateway before 0.8.30: the team split, as before
    ("g-missing-noteam", None, None, None),
    ("g-empty-team", "x,y", "[]", None),                              # "[]" is NOT missing: no fallback to team
    ("g-empty-spaced", "x,y", " [ ] ", None),
    ("g-spaced", "x", '[ "a" , "b" ]', ["a", "b"]),
    ("g-unicode-escape", "x", '["\\u00e9\\n"]', ["\u00e9\n"]),
    ("g-comma-kept", "p,q", '["p,q"]', ["p,q"]),                       # one group whose name has a comma stays one entry
    ("g-empty-string-group", "x", '["", "a"]', ["", "a"]),
    ("g-escaped-quote-last", "x", '["a\\""]', ['a"']),                  # an escaped quote right before the closing bracket
    ("g-backslash-last", "x", '["a\\\\"]', ["a\\"]),                  # an escaped backslash right before it
    ("g-u-escapes", "x", '["\\u0041\\u00e9", "\\u0022"]', ["A\u00e9", '"']),   # JSON allows them, the gateway doesn't write them
    ("g-slash-escape", "x", '["a\\/b"]', ["a/b"]),
    # the attribute as a real OTLP array (nobody has shown the gateway sending one): same rule, no parsing
    ("g-array", "x,y", ["a,b", "c"], ["a,b", "c"]),
    ("g-array-empty", "x,y", [], None),                               # an empty array is "[]": no roles, no fallback
    ("g-array-number", "x,y", ["a", 1], ["x", "y"]),                  # a non-string element: not a list of strings, the team split
]
GROUPS_BAD = ["not json", '["a",', "[1, 2]", '{"a": 1}', '"str"', '["a",]', '["a"] x', "", "null", '["a", null]', '["a", ["b"]]', '["a\\x"]',
              "['a']", '["a" "b"]', '["a\tb"]']  # the last holds a raw TAB: not JSON


# (id, protocol, the attributes set on a good line, expected outcome): the gateway's own error fields. The text of an error is made up and searched for in the whole output.
ERROR_WORD = "madeuperrortext"
FINISH = "gen_ai.response.finish_reasons"


def model_call_rows():
    """(id, OTLP request, expected outcome) from the two rows a real gateway v1.8.1 sent for a model call (made-up values): one that ended with "stop" and
    one with "error". Each is sent as it is, and once more in the form the gateway's chart gives it: the path is cut and stands in quotes in the
    body. That second form is made here, after a row of the same gateway. Only `user_agent`, the test's mark, is added."""
    lines = (pathlib.Path(__file__).resolve().parent / "fixtures" / "agentgateway-1.8.1-model-calls.otlp.jsonl").read_text().splitlines()
    out = []
    for word, want, line in zip(("good", "error"), ("success", "failure"), lines, strict=True):
        for form in ("plain", "quoted"):
            req = json.loads(line)
            lr = req["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
            reasons = [v["stringValue"] for v in attrs_of(lr)[FINISH]["values"]]
            assert reasons == ["stop" if word == "good" else "error"] and lr["body"] == {"stringValue": "POST /typed/v1/responses 200"}, lr
            if form == "quoted":
                lr["body"] = {"stringValue": 'POST "/typed...TRUNCATED" 200'}
                set_attr(lr, "url.path", "/typed...TRUNCATED")
            tid = f"row-{word}-{form}"
            set_attr(lr, "user_agent", f"facts-test/outcome-{tid}")
            out.append((tid, req, want))
    return out


OUTCOMES = [
    ("good-a2a", "a2a", {}, "success"),
    ("good-llm", "llm", {}, "success"),
    ("good-mcp", "mcp", {}, "success"),
    ("retried", "llm", {"retry.attempt": 1}, "success"),
    ("error-a2a", "a2a", {"error": f"response body failed: {ERROR_WORD}"}, "failure"),
    ("error-llm", "llm", {"error": f"{ERROR_WORD} from connection"}, "failure"),
    ("error-empty", "llm", {"error": ""}, "success"),
    ("error-no-status", "llm", {"error": f"client disconnected {ERROR_WORD}", "reason": "DownstreamDisconnect", "http.status": None}, "failure"),
    ("mcp-code-number", "mcp", {"mcp.error.code": -32603, "mcp.error.message": ERROR_WORD}, "failure"),
    ("mcp-code-text", "mcp", {"mcp.error.code": "-32602", "mcp.error.message": ERROR_WORD}, "failure"),
    ("refused-with-error", "a2a", {"error": f"refused {ERROR_WORD}", "reason": "Authorization", "http.status": 403}, "denied"),
    ("refused-with-code", "mcp", {"mcp.error.code": -32603, "reason": "Authorization", "http.status": 403}, "denied"),
    ("upstream-503", "llm", {"reason": "Upstream", "http.status": 503}, "failure"),
    # every finish reason must be exactly "error"
    ("finish-error", "llm", {FINISH: '["error"]'}, "failure"),
    ("finish-error-spaces", "llm", {FINISH: ' [ "error" ] '}, "failure"),
    ("finish-error-list", "llm", {FINISH: ["error"]}, "failure"),
    ("finish-error-twice", "llm", {FINISH: '["error","error"]'}, "failure"),
    ("finish-refused", "llm", {FINISH: '["error"]', "reason": "Guardrail", "http.status": 403}, "denied"),
    ("finish-stop", "llm", {FINISH: '["stop"]'}, "success"),
    ("finish-stop-list", "llm", {FINISH: ["stop"]}, "success"),
    ("finish-mixed-first", "llm", {FINISH: '["error","stop"]'}, "success"),
    ("finish-mixed-last", "llm", {FINISH: '["stop","error"]'}, "success"),
    ("finish-other-word", "llm", {FINISH: '["error_free"]'}, "success"),
    ("finish-word-inside", "llm", {FINISH: '["an error"]'}, "success"),
    ("finish-capital", "llm", {FINISH: '["Error"]'}, "success"),
    ("finish-no-list", "llm", {FINISH: "error"}, "success"),
    ("finish-empty-list", "llm", {FINISH: "[]"}, "success"),
    ("finish-broken", "llm", {FINISH: '["error"'}, "success"),
]


def outcomes_of(out):
    """{case id: outcome} of the OUTCOMES cases among the records read back."""
    got = {}
    for _, _, lr in out:
        a = attrs_of(lr)
        ua = a.get("user_agent.original") or ""
        if ua.startswith("facts-test/outcome-"):
            got[ua[len("facts-test/outcome-"):]] = a.get("krateo.audit.outcome")
    return got


def build_cases(base):
    cases = []

    def add(tid, rec, expect):
        res, sc, lr = rec
        lr = copy.deepcopy(lr)
        set_attr(lr, "t", tid)
        cases.append((tid, wrap(res, sc, lr), expect))
        return lr

    def find(pred):
        for r in base:
            a = attrs_of(r[2])
            if pred(a):
                return r
        raise SystemExit("fixture lacks a record the test needs")

    excluded_mcp = ("initialize", "ping", "tools/list", "resources/list", "resources/templates/list", "prompts/list",
                    "completion/complete", "logging/setLevel")
    for i, r in enumerate(base):
        a = attrs_of(r[2])
        proto, mm, hm = a.get("protocol"), a.get("mcp.method.name"), a.get("http.method")
        if not a.get("route"):
            want = "excluded"  # matched no route, whatever its protocol (the real record is `http`)
        elif proto == "mcp":
            plumbing = (mm and (mm in excluded_mcp or mm.startswith("notifications/"))) or (not mm and hm in ("GET", "DELETE"))
            want = "excluded" if plumbing else "projected"  # incl. a POST with no parsable method
        elif proto == "a2a":
            want = "projected" if a.get("a2a.method") else "excluded"
        elif proto == "llm":
            want = "excluded" if hm == "GET" else "projected"
        else:
            want = "excluded"  # any other protocol: counted, never dropped without a trace
        add(f"real-{i}", r, want)

    tc = find(lambda a: a.get("mcp.method.name") == "tools/call" and a.get("principal") == "human" and "act" not in a)
    lr = add("unknown-mcp-method", tc, "projected"); set_attr(lr, "mcp.method.name", "tools/frobnicate")
    for method in ("GET", "DELETE"):  # a session's stream and its end: transport, not a call
        lr = add(f"mcp-{method.lower()}", tc, "excluded"); set_attr(lr, "mcp.method.name", None); set_attr(lr, "http.method", method)
    a2a = find(lambda a: a.get("protocol") == "a2a" and a.get("principal") == "human" and "act" not in a and a.get("baggage_session"))
    lr = add("denied-authz", a2a, "projected"); set_attr(lr, "reason", "Authorization"); set_attr(lr, "http.status", 403)
    llm = find(lambda a: a.get("protocol") == "llm" and a.get("principal") == "human" and "act" not in a)
    lr = add("llm-models", llm, "excluded"); set_attr(lr, "http.method", "GET")  # the list of models
    lr = add("denied-ratelimit", llm, "projected"); set_attr(lr, "reason", "RateLimit"); set_attr(lr, "http.status", 429)
    lr = add("backend-500", a2a, "projected"); set_attr(lr, "http.status", 500)
    lr = add("gateway-failure", a2a, "projected"); set_attr(lr, "reason", "UpstreamFailure"); set_attr(lr, "http.status", 503)
    lr = add("long-ua", a2a, "projected"); set_attr(lr, "user_agent", "x" * 1500)
    lr = add("method-other", a2a, "projected"); set_attr(lr, "http.method", "PROPFIND")
    lr = add("a2a-method-empty", a2a, "excluded"); set_attr(lr, "a2a.method", "")  # an empty method is no method (agent-card fetch), as MCP's empty method is
    lr = add("a2a-method-absent", a2a, "excluded"); lr["attributes"] = [x for x in lr["attributes"] if x["key"] != "a2a.method"]
    dele = find(lambda a: a.get("protocol") == "a2a" and a.get("principal") == "agent" and a.get("subject_principal"))
    lr = add("deep-chain", dele, "projected")
    set_attr(lr, "act", json.dumps({"sub": "sa:one", "principal": "agent", "act": {"sub": "sa:two", "principal": "service",
                                    "act": {"sub": "sa:three", "act": {"sub": "sa:four", "principal": "superuser"}}}}))
    # Falsifier: remove the input each required G key is built from.
    for tid, keys in (("drop-method", ["http.method"]), ("drop-target", ["endpoint", "backend_host"]),
                      ("drop-user", ["user"]), ("drop-src", ["src.addr"])):
        lr = add(tid, a2a, "projected")
        for key in keys:
            set_attr(lr, key, None)
        if tid == "drop-src":
            set_attr(lr, "source_xff", None); set_attr(lr, "user_agent", "facts-test/no-peer")
    # A peer that is empty, and a forwarded chain without a peer: the last entry would not be the peer, so both are marked.
    lr = add("peer-blank", a2a, "projected"); set_attr(lr, "src.addr", ""); set_attr(lr, "source_xff", None); set_attr(lr, "user_agent", "facts-test/no-peer-blank")
    lr = add("chain-no-peer", a2a, "projected"); set_attr(lr, "src.addr", None); set_attr(lr, "source_xff", "203.0.113.9"); set_attr(lr, "user_agent", "facts-test/no-peer-chain")
    # No target in the row, but the name of the host the caller asked for: that is not the target.
    lr = add("host-only", a2a, "projected"); set_attr(lr, "endpoint", None); set_attr(lr, "backend_host", None); set_attr(lr, "http.host", CALLER_HOST); set_attr(lr, "user_agent", "facts-test/host-only")
    # A dialed hop whose endpoint DIFFERS from the configured target (on a production cluster the proxy reports the
    # resolved pod IP, e.g. 10.40.4.22:8083): server.address must be the configured target. Every
    # real fixture record has endpoint == backend_host, so without this a swapped precedence passes.
    lr = add("endpoint-differs", a2a, "projected"); set_attr(lr, "endpoint", "10.40.4.22:8083")
    set_attr(lr, "user_agent", "facts-test/endpoint-differs")
    # The kagent dashboard's REST write, through ui-token-hop to kagent-controller: protocol http on
    # the catch-all A2A route, a POST. Counted with its route, never projected (audited at kagent).
    lr = add("dashboard-rest-write", a2a, "excluded"); set_attr(lr, "protocol", "http"); set_attr(lr, "a2a.method", None)
    set_attr(lr, "route", "krateo-system/agentgateway-policies-a2a"); set_attr(lr, "http.method", "POST")
    set_attr(lr, "user_agent", "facts-test/dashboard-rest")
    # An IPv6 TCP peer. < 1.6 writes src.addr "[v6]:port", >= 1.6 writes client.address "v6" with no
    # port: source_ips must end with the bare address either way (stripping ":[0-9]+$" from the
    # bare form would cut it to "fd00:").
    lr = add("ipv6-peer", a2a, "projected"); set_attr(lr, "src.addr", "[fd00::5]:41234")
    set_attr(lr, "source_xff", None); set_attr(lr, "user_agent", "facts-test/ipv6-peer")
    # The real TCP peer in its own field, raw_peer_address (one bare address). The visitor's address is planted in src.addr, in
    # client.address (the key the 1.6 shape overwrites; the converter turns src.addr into it, and for the < 1.6 shape a stray one is
    # planted too) and in verified_client_address: in the audit row only the internal peer may appear.
    for tid, peer in (("peer-v4", "10.0.0.7"), ("peer-v6", "fd00::7")):
        lr = add(tid, a2a, "projected"); set_attr(lr, "src.addr", VISITOR_SRC); set_attr(lr, "client.address", VISITOR_SRC.split(":")[0])
        set_attr(lr, "raw_peer_address", peer)
        set_attr(lr, "verified_client_address", VISITOR_VERIFIED); set_attr(lr, "source_xff", None)
        set_attr(lr, "user_agent", f"facts-test/{tid}")
    # raw_peer_address present but empty: src.addr, as for a line without the field.
    lr = add("peer-empty", a2a, "projected"); set_attr(lr, "src.addr", "10.0.0.9:41001"); set_attr(lr, "raw_peer_address", "")
    set_attr(lr, "source_xff", None); set_attr(lr, "user_agent", "facts-test/peer-empty")
    # verified_client_address on a line WITHOUT raw_peer_address: the address still reaches nothing.
    lr = add("verified-only", a2a, "projected"); set_attr(lr, "verified_client_address", VISITOR_VERIFIED)
    set_attr(lr, "source_xff", None); set_attr(lr, "user_agent", "facts-test/verified-only")
    # A refused-before-dial hop: no endpoint, so server.address is the route's configured target.
    lr = add("refused-before-dial", a2a, "projected"); set_attr(lr, "endpoint", None)
    set_attr(lr, "reason", "JwtAuth"); set_attr(lr, "http.status", 401)
    # A forwarded chain the gateway left out of the row (longer than 1000 bytes): source_xff_omitted true, as a bool or as text. The record is marked
    # `source_ips` (the chain is not known) and source_ips holds the last hop only; a row with a short chain and no flag carries no such mark.
    lr = add("xff-omitted-bool", a2a, "projected"); set_attr(lr, "src.addr", "10.0.0.5:40001"); set_attr(lr, "source_xff", None); set_attr(lr, "source_xff_omitted", True); set_attr(lr, "user_agent", "facts-test/xff-omitted-bool")
    lr = add("xff-omitted-text", a2a, "projected"); set_attr(lr, "src.addr", "10.0.0.5:40002"); set_attr(lr, "source_xff", None); set_attr(lr, "source_xff_omitted", "true"); set_attr(lr, "user_agent", "facts-test/xff-omitted-text")
    lr = add("xff-short", a2a, "projected"); set_attr(lr, "src.addr", "10.0.0.5:40003"); set_attr(lr, "source_xff", "203.0.113.9, 198.51.100.4"); set_attr(lr, "user_agent", "facts-test/xff-short")
    # session.id comes from client-set baggage: only a value of format session_id (audit v0.11.0,
    # ^[A-Za-z0-9._-]{1,128}$) is written; any other shape is refused (no session.id, no marker).
    for i, (val, ok) in enumerate((("a:b", False), ("a+b=c", False), ("a%20b", False), ("x/y@z", False),
                                   ("s" * 129, False), ("", False), ("s" * 128, True), ("Ab9._-z", True))):
        lr = add(f"session-{i}", a2a, "projected"); set_attr(lr, "baggage_session", val)
        set_attr(lr, "user_agent", f"facts-test/session-{i}-{'ok' if ok else 'bad'}")

    # user.roles from `groups`: the real samples of a gateway 0.8.30, then the shapes around them.
    for tid, (team, grp) in groups_samples().items():
        lr = add(tid, a2a, "projected"); set_attr(lr, "team", team); set_attr(lr, "groups", grp)
        set_attr(lr, "user_agent", f"facts-test/{tid}")
    for tid, team, grp, _ in GROUPS_SYNTHETIC:
        lr = add(tid, a2a, "projected"); set_attr(lr, "team", team); set_attr(lr, "groups", grp)
        set_attr(lr, "user_agent", f"facts-test/{tid}")
    for i, grp in enumerate(GROUPS_BAD):
        lr = add(f"g-bad-{i}", a2a, "projected"); set_attr(lr, "team", "p,q"); set_attr(lr, "groups", grp)
        set_attr(lr, "user_agent", f"facts-test/g-bad-{i}")
        if grp == "":
            lr["attributes"] = [x for x in lr["attributes"] if x["key"] != "groups"] + [{"key": "groups", "value": {"stringValue": ""}}]

    for tid, proto, attrs, _ in OUTCOMES:
        lr = add(f"outcome-{tid}", {"a2a": a2a, "llm": llm, "mcp": tc}[proto], "projected")
        for key, value in attrs.items():
            lr["attributes"] = [x for x in lr["attributes"] if x["key"] != key]
            if isinstance(value, list):
                set_attr(lr, key, value)
            elif value is not None:
                lr["attributes"].append({"key": key, "value": {"stringValue": value} if isinstance(value, str) else {"intValue": str(value)}})
        set_attr(lr, "user_agent", f"facts-test/outcome-{tid}")
    return cases


# ----------------------------------------------------------------------------------- auditschema --
def auditschema():
    if os.environ.get("AUDITSCHEMA"):
        return os.environ["AUDITSCHEMA"]
    d = pathlib.Path(tempfile.mkdtemp(prefix="auditschema-"))
    sh("go", "install", AUDIT_LIB, env={**os.environ, "GOBIN": str(d)})
    return str(d / "auditschema")


def run_check(binary, record, work, name):
    f = work / f"{name}.json"
    f.write_text(json.dumps(record))
    r = sh(binary, "check", "-writer", "gateway", str(f), check=False)
    return r.returncode, r.stdout + r.stderr


def run(image, cfg, cases, binary, verifier=None, packets=None):
    """One collector, these cases sent to it (packets: the same records, packed otherwise), the checks on what it writes. Returns verify()'s reads."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="gwaudit-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir(); os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
    name = "gwaudit-" + uuid.uuid4().hex[:8]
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
        for req in packets or [req for _, req, _ in cases]:
            r = urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(),
                                       headers={"content-type": "application/json"}, method="POST")
            urllib.request.urlopen(r, timeout=10).read()
        time.sleep(8)
        logs = sh("docker", "logs", name, check=False).stderr
        check("error" not in logs.lower() or "Everything is ready" in logs, "collector started the gateway-audit pipelines")
        return (verifier or verify)(work, cases, binary, logs)
    finally:
        if os.environ.get("SHOW_LOGS") == "1":
            print(sh("docker", "logs", "--tail", "80", name, check=False).stderr[-6000:])
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def main():
    global LABEL
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = render(root)
    cfg = test_config(relay)
    binary = auditschema()
    cases = build_cases(fixtures(root))
    # The same cases in the shape agentgateway >= 1.6 writes (scope agentgateway.access, semconv
    # HTTP keys; tests/agentgateway_access_log_v16.py). Every check runs on each shape, and the two
    # must then project the SAME audit records and count the SAME excluded hops.
    shapes = (("agentgateway < 1.6", cases),
              ("agentgateway >= 1.6", [(tid, convert_request(req), want) for tid, req, want in cases]))
    check(all(sl["scope"]["name"] == "agentgateway.access" for _, req, _ in shapes[1][1]
              for rl in req["resourceLogs"] for sl in rl["scopeLogs"]), "the 1.6+ cases carry scope agentgateway.access")
    check(not any(a["key"] in ("http.method", "http.status", "src.addr", "http.host", "http.path")
                  for _, req, _ in shapes[1][1] for rl in req["resourceLogs"] for sl in rl["scopeLogs"]
                  for lr in sl["logRecords"] for a in lr["attributes"]), "the 1.6+ cases carry no < 1.6 HTTP key")
    reads = {}
    for label, shaped in shapes:
        LABEL = label
        print(f"\n== {label}: {len(shaped)} records")
        reads[label] = run(image, cfg, shaped, binary)
    LABEL = "both shapes"
    (old_out, old_counts), (new_out, new_counts) = reads[shapes[0][0]], reads[shapes[1][0]]
    a, b = projection_signature(old_out), projection_signature(new_out)
    check(a == b and len(a) > 20, f"the 1.6+ shape projects exactly the records the < 1.6 shape does ({len(a)} vs {len(b)}, "
          f"{len(set(a) ^ set(b))} differ)")
    if a != b:
        for x in sorted(set(a) - set(b))[:2]:
            print("  only < 1.6:", x[:400])
        for x in sorted(set(b) - set(a))[:2]:
            print("  only 1.6+ :", x[:400])
    check(old_counts == new_counts and sum(old_counts.values()) > 0,
          f"the 1.6+ shape counts exactly the excluded hops the < 1.6 shape does, per protocol, route and method "
          f"({sum(old_counts.values())} vs {sum(new_counts.values())})")
    # SEVERAL ROWS IN ONE REQUEST, in both orders: every check above again, and the same records and counts as with one row in each request.
    for label, shaped in shapes:
        for order, some in (("in order", shaped), ("reversed", shaped[::-1])):
            LABEL = f"{label}, all rows in one request, {order}"
            packets = one_packet([req for _, req, _ in some])
            most = max(len(sl["logRecords"]) for p in packets for rl in p["resourceLogs"] for sl in rl["scopeLogs"])
            check(len(packets) == 1 and most > 20, f"{len(some)} rows in {len(packets)} request, up to {most} in one scope")
            got_out, got_counts = run(image, cfg, some, binary, packets=packets)
            sig = projection_signature(got_out)
            check(sig == a and got_counts == old_counts, f"the same records and counts as with one row in each request ({len(sig)} and {len(a)} records, {len(set(sig) ^ set(a))} differ; "
                  f"{sum(got_counts.values())} and {sum(old_counts.values())} counted)")
    # CONTROL for the mark of a missing peer: with a condition that asks for the left-out chain alone, the rows without a peer carry no mark.
    LABEL = "control: the mark asks for the chain alone"
    mut = copy.deepcopy(cfg)
    stmts = mut["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"]
    at = [i for i, x in enumerate(stmts) if ',source_ips"]' in x and x.count('cache["peer"] == nil or cache["peer"] == "" or ') == 1]
    check(len(at) == 1, f"the statement is found ({len(at)})")
    stmts[at[0]] = stmts[at[0]].replace('cache["peer"] == nil or cache["peer"] == "" or ', "")

    def marked(work, *_):
        rows = [attrs_of(lr) for _, _, lr in read_out(work / "out" / "audit.jsonl")]
        rows = [a for a in rows if "/no-peer" in a.get("user_agent.original", "")]
        return len(rows), sum("source_ips" in a.get("krateo.audit.incomplete", "").split(",") for a in rows)
    some = [c for c in shapes[1][1] if c[2] == "projected"]
    good, bad = run(image, cfg, some, binary, verifier=marked), run(image, mut, some, binary, verifier=marked)
    check(good == (3, 3) and bad == (3, 0), f"rows without a peer and how many are marked: {good} as rendered, {bad} without that part")
    # A row whose own server.address reaches the projection: it is not the target. CONTROL: the statement that deletes it taken out.
    LABEL = "a server.address of the row's own"
    some = [c for c in shapes[1][1] if c[2] == "projected"]
    named = lambda work, *_: sum(CALLER_HOST in x for x in projection_signature(read_out(work / "out" / "audit.jsonl")))  # noqa: E731
    mut = copy.deepcopy(cfg)
    stmts = mut["processors"]["transform/gateway-audit-classify"]["log_statements"][0]["statements"]
    drop = [x for x in stmts if x.startswith("delete_matching_keys(attributes, ")]
    stmts[:] = [x for x in stmts if x not in drop]
    own = mut["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"]
    first = [x for x in own if x.startswith('delete_matching_keys(attributes, "^(server')]
    check(len(drop) == 1 and len(first) == 1 and own[0] == first[0], "both places are found, and the projection begins with its own")
    n = run(image, mut, some, binary, verifier=named)
    check(n == 0, f"it is in no record ({n})")
    own[:] = own[1:]
    n = run(image, mut, some, binary, verifier=named)
    check(n > 0, f"control: the statement taken out turns the check red ({n})")
    # CONTROL: a row that writes the shared scope turns the test red.
    mut = copy.deepcopy(cfg)
    stmts = mut["processors"]["transform/gateway-audit-classify"]["log_statements"][0]["statements"]
    at = [i for i, x in enumerate(stmts) if x.startswith("delete_matching_keys(attributes, ")]
    LABEL = "control: a row writes the scope"
    check(len(at) == 1, f"the place is found ({len(at)})")
    stmts.insert(at[0] + 1, 'set(instrumentation_scope.name, "request") where instrumentation_scope.name == "agentgateway.access" and attributes["gateway"] != nil')
    some = [c for c in shapes[1][1] if c[2] == "projected"]
    one = run(image, mut, some, binary, verifier=lambda work, *_: projection_signature(read_out(work / "out" / "audit.jsonl")))
    many = run(image, mut, some, binary, verifier=lambda work, *_: projection_signature(read_out(work / "out" / "audit.jsonl")), packets=one_packet([req for _, req, _ in some]))
    check(one == a, f"with one row in each request the check stays green ({len(set(one) ^ set(a))} differ)")
    check(len(set(many) - set(a)) > 20, f"with all rows in one request the check turns red ({len(set(many) - set(a))} of {len(many)})")
    LABEL = ""
    # MUTATION: the statement that prefers raw_peer_address removed from the rendered config. The peer cases must then go red (the last
    # entry is the visitor's src.addr), so the checks above can fail at all.
    mut = copy.deepcopy(cfg)
    stmts = mut["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"]
    kept = [x for x in stmts if 'attributes["raw_peer_address"]' not in x]
    check(len(kept) == len(stmts) - 1, f"the mutation removes exactly the raw_peer_address preference ({len(stmts) - len(kept)} statement)")
    peer_cases = [c for c in cases if c[0] in ("peer-v4", "peer-v6")]
    mut["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"] = kept

    def mutant_verify(work, cases_, binary_, logs_):
        got = []
        for _, _, lr in read_out(work / "out" / "audit.jsonl"):
            a = attrs_of(lr)
            if (a.get("user_agent.original") or "").startswith("facts-test/peer-v"):
                got.append(["%s" % v["stringValue"] for v in a["krateo.request.source_ips"]["values"]])
        return got
    LABEL = "mutation: raw_peer_address preference removed"
    got = run(image, mut, peer_cases, binary, verifier=mutant_verify)
    check(len(got) == 2 and all(g == ["198.51.100.0/24"] for g in got),
          f"mutation: without the preference the last entry is the visitor's src.addr, so the peer checks above would be red: the visitor's network, not the peer ({got})")
    # MUTATIONS of the outcome: each rule on the gateway's error fields removed or widened. Exactly the named cases must then differ from OUTCOMES.
    # The rows of a real gateway v1.8.1 run with them.
    rows = model_call_rows()
    want = {tid: o for tid, _, _, o in OUTCOMES} | {tid: o for tid, _, o in rows}
    outcome_cases = [c for c in cases if c[0].startswith("outcome-")] + [(tid, req, "projected") for tid, req, _ in rows]

    def outcomes_verify(work, *_):
        return outcomes_of(read_out(work / "out" / "audit.jsonl"))
    LABEL = "rows of a gateway v1.8.1"
    got = run(image, cfg, [c for c in outcome_cases if c[0] in {tid for tid, _, _ in rows}], binary, verifier=outcomes_verify)
    for tid, _, o in rows:
        check(got.get(tid) == o, f"outcome of {tid}: {got.get(tid)}, want {o}")
    ERR, CODE, ONLY = 'attributes["error"] != nil and attributes["error"] != ""', 'attributes["mcp.error.code"] != nil', 'attributes["krateo.audit.outcome"] == "success" and '
    EVERY = r'''"^\\s*\\[\\s*\\x22error\\x22(?:\\s*,\\s*\\x22error\\x22)*\\s*\\]\\s*$"'''
    for label, a, b, times, differ in (
            ("`error` is not read", ERR, "false", 1, {"error-a2a", "error-llm"}),
            ("an empty `error` counts", ERR, 'attributes["error"] != nil', 1, {"error-empty"}),
            ("`mcp.error.code` is not read", CODE, "false", 1, {"mcp-code-number", "mcp-code-text"}),
            ("the finish reasons are not read", 'cache["finish"] != nil', "false", 1, {t for t in want if t.startswith(("finish-error", "row-error"))}),
            ("a real list is not read", 'cache["finish"], String(attributes["gen_ai.response.finish_reasons"])', 'cache["finish"], "[]"', 1,
             {"finish-error-list", "row-error-plain", "row-error-quoted"}),
            ("one entry is enough", EVERY, '"\\\\x22error\\\\x22"', 1, {"finish-mixed-first", "finish-mixed-last", "finish-broken"}),
            ("the word anywhere is enough", EVERY, '"error"', 1,
             {"finish-mixed-first", "finish-mixed-last", "finish-broken", "finish-other-word", "finish-word-inside", "finish-no-list"}),
            ("a refusal can become a failure", ONLY, "", 3, {"refused-with-error", "refused-with-code", "finish-refused"})):
        mut = copy.deepcopy(cfg)
        stmts = mut["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"]
        hit = [i for i, x in enumerate(stmts) if a in x]
        LABEL = f"mutation: {label}"
        check(len(hit) == times, f"the text stands in {len(hit)} statement(s), want {times}")
        for i in hit:
            stmts[i] = stmts[i].replace(a, b)
        got = run(image, mut, outcome_cases, binary, verifier=outcomes_verify)
        off = {t for t in want if got.get(t) != want[t]}
        check(len(got) == len(want) and off == differ, f"exactly {sorted(differ)} change ({ {t: got.get(t) for t in sorted(off)} })")
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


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
                    recs.append((rl.get("resource", {}), sl.get("scope", {}), lr))
    return recs


def verify(work, cases, binary, logs):
    out = read_out(work / "out" / "audit.jsonl")
    # The test id `t` is removed by keep_keys, so projected records are matched to their case by
    # the order-free fact that each case is sent as its own request: map by observed timestamp.
    by_ts = {}
    for res, sc, lr in out:
        by_ts.setdefault(lr.get("timeUnixNano"), []).append((res, sc, lr))
    expected = [c for c in cases if c[2] == "projected"]
    check(len(out) == len(expected), f"exactly the projected hops reach krateo_audit ({len(out)} written, {len(expected)} expected)")
    # 1. the library's checker on every projected record
    # Every record passes, incomplete ones included (a marked gap is conformant); the ONLY record
    # allowed to break is the falsifier whose route was removed, checked separately below.
    bad = []
    for i, (res, sc, lr) in enumerate(out):
        a = attrs_of(lr)
        if "server.address" not in a:
            continue  # the target falsifier: checked below
        if any(x in (a.get("user_agent.original") or "") for x in ("xff-omitted", "/no-peer")):
            continue  # the pinned checker (v0.13.0) predates the source_ips marker for the gateway writer (allowed from v0.34.0): asserted by its own case
        code, msg = run_check(binary, wrap(res, sc, lr), work, f"rec{i}")
        # The checker REPORTS a marked gap (`<key>: incomplete`, exit 1): that is the schema's own
        # verdict for an honest gap, and those records are the legacy-token and falsifier cases.
        # Any other reason (missing, unexpected, bad_format, outside the closed set...) is a defect.
        reasons = [l for l in msg.splitlines() if ": record " in l and not l.rstrip().endswith(": incomplete")]
        if code == 2 or reasons:
            bad.append(reasons[0] if reasons else msg.strip()[:200])
        if code == 1 and not a.get("krateo.audit.incomplete"):
            bad.append(f"rec{i}: exit 1 without a marked gap")
    check(not bad and len(out) > 20, f"auditschema check -writer gateway: no reason but a marked gap on any projected record except the falsifier ({len(bad)} of {len(out)}): {bad[:3]}")
    clean = sum(1 for _, _, lr in out if not attrs_of(lr).get("krateo.audit.incomplete"))
    check(clean >= 15, f"most projected records are complete and pass with exit 0 ({clean})")
    allkeys = set()
    for _, sc, lr in out:
        allkeys |= set(attrs_of(lr))
    check(all(sc.get("name") == SCOPE for _, sc, _ in out), "every projected record carries the gateway-audit scope name")
    check(all(lr.get("eventName") == "audit" for _, _, lr in out), "every projected record has EventName=audit")
    leaked = allkeys & {"user", "team", "principal", "act", "subject_principal", "endpoint", "backend_host", "baggage_session",
                        "source_xff", "user_agent", "route", "tool", "agent", "tokens_in", "mcp.session.id", "jwt.sub", "t",
                        "krateo.gateway_audit.class", "guardrail_detail", "http.method", "http.status", "protocol", "reason",
                        "src.addr", "http.host", "http.path", "http.version", "client.address", "server.port", "url.path",
                        "url.query", "url.scheme", "network.protocol.version", "raw_peer_address", "verified_client_address", "source_xff_omitted",
                        "error", "mcp.error.code", "mcp.error.message", "retry.attempt", FINISH}
    check(not leaked, f"closed set: no access-log key survives the projection ({sorted(leaked)})")
    blob = json.dumps([lr for _, _, lr in out])
    check("eyJ" not in blob, "no JWT-shaped value in any projected record")
    check(ERROR_WORD not in blob, "no text of an error in any projected record")
    got = outcomes_of(out)
    for tid, _, attrs, want in OUTCOMES:
        check(got.get(tid) == want, f"outcome of {tid}: {got.get(tid)}, want {want}")

    # 2. per-case mappings, by content
    def recs(pred):
        return [attrs_of(lr) for _, _, lr in out if pred(attrs_of(lr))]
    dele = recs(lambda a: a.get("krateo.audit.delegation") and len(a["krateo.audit.delegation"]["values"]) == 3)
    check(bool(dele) and all(a["user.name"].endswith(":k8s-agent") and a.get("krateo.audit.actor_class") == "agent"
                             and a.get("krateo.audit.on_behalf_of.user.name") == "alice" for a in dele),
          "delegated: user.name = outermost actor, class agent, on_behalf_of = the subject")
    if dele:
        chain = [v["stringValue"] for v in dele[0]["krateo.audit.delegation"]["values"]]
        check(chain[0].startswith("agent:") and chain[-1] == "human:alice", f"delegation outermost first, ends with the subject's class ({chain})")
    deep = recs(lambda a: a.get("krateo.audit.delegation") and len(a["krateo.audit.delegation"]["values"]) == 5)
    if deep:
        chain = [v["stringValue"] for v in deep[0]["krateo.audit.delegation"]["values"]]
        check(chain == ["agent:sa:one", "service:sa:two", ":sa:three", ":sa:four", "human:alice"],
              f"deep chain: no class and an UNKNOWN class (superuser) both as :<sub> ({chain})")
    else:
        check(False, "deep chain record projected")
    nocls = recs(lambda a: a.get("krateo.audit.delegation") and "krateo.audit.actor_class" not in a)
    check(bool(nocls) and all("actor_class" in a.get("krateo.audit.incomplete", "") for a in nocls),
          "actor with no class: actor_class absent and marked incomplete, never the subject's")
    plain = recs(lambda a: a.get("user.name") == "alice" and "krateo.audit.delegation" not in a
                 and not str(a.get("user_agent.original", "")).startswith(("facts-test/g-", "facts-test/gtext-", "facts-test/gjson-", "facts-test/gotlp-")))  # not the groups cases
    check(bool(plain) and all(a.get("krateo.audit.actor_class") == "human" and a.get("user.roles") for a in plain),
          "plain token: user.name = subject, class human, roles from team")
    den = recs(lambda a: a.get("krateo.audit.outcome") == "denied" and not (a.get("user_agent.original") or "").startswith("facts-test/outcome-"))
    check(len(den) == 3 and all("http.response.status_code" not in a for a in den),
          "gateway refusals (Authorization, RateLimit, JwtAuth) -> outcome denied, no backend status code")
    fail = recs(lambda a: a.get("krateo.audit.outcome") == "failure")
    check(any(a.get("http.response.status_code") == "500" for a in fail) and any("http.response.status_code" not in a for a in fail),
          "backend 500 -> failure with its status; gateway UpstreamFailure -> failure without one")
    tgt = recs(lambda a: a.get("krateo.action") == "gateway.mcp")
    check(bool(tgt) and all(a.get("server.address") == "kagent-tools.krateo-system.svc:8084" for a in tgt if a.get("krateo.audit.gateway.mcp_tool")),
          "MCP tools/call: server.address = the configured target host, mcp_tool set")
    check(len(tgt) == sum(1 for c in cases if c[2] == "projected" and c[0] in ("unknown-mcp-method",) or
                          (c[2] == "projected" and attrs_of(c[1]["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]).get("protocol") == "mcp")),
          f"an MCP method on neither list (tools/frobnicate) is PROJECTED, not dropped ({len(tgt)} MCP records)")
    ips = recs(lambda a: a.get("krateo.request.source_ips"))
    first = lambda a: [v["stringValue"] for v in a["krateo.request.source_ips"]["values"]][0]
    check(bool(ips) and all(len(a["krateo.request.source_ips"]["values"]) >= 1 for a in ips)
          and any(first(a) == "203.0.113.7" and a.get("krateo.audit.outcome") == "denied" for a in ips)
          and any(first(a) == "203.0.113.0/24" and a.get("krateo.audit.outcome") != "denied" for a in ips)
          and not any(first(a) == "203.0.113.7" and a.get("krateo.audit.outcome") != "denied" for a in ips)
          and not any(first(a) == "203.0.113.0/24" and a.get("krateo.audit.outcome") == "denied" for a in ips),
          "source_ips = forwarded entries, then the TCP peer; the exact address only on a denied record, a network on every other")
    check(not any("krateo.request.client_address" in a for a in recs(lambda a: True)), "krateo.request.client_address is written by no gateway record")
    ua = recs(lambda a: (a.get("user_agent.original") or "").endswith("...TRUNCATED"))
    check(len(ua) == 1 and len(ua[0]["user_agent.original"]) == 1024 + len("...TRUNCATED"), "user agent cut at 1024 bytes + ...TRUNCATED")
    oth = recs(lambda a: a.get("http.request.method") == "_OTHER")
    check(len(oth) == 1 and oth[0].get("http.request.method_original") == "PROPFIND" and "verb" in oth[0].get("krateo.audit.incomplete", ""),
          "non-semconv method -> _OTHER + method_original, verb marked")
    sess = recs(lambda a: a.get("session.id") == "sess-42")
    check(bool(sess), "session.id from baggage")
    sc = recs(lambda a: (a.get("user_agent.original") or "").startswith("facts-test/session-"))
    check(len(sc) == 8, f"all 8 session.id format cases projected ({len(sc)})")
    for a in sc:
        ok = a["user_agent.original"].endswith("-ok")
        has = "session.id" in a
        check(has == ok, f"{a['user_agent.original']}: session.id {'written' if has else 'refused'}")
        check("session" not in a.get("krateo.audit.incomplete", ""), f"{a['user_agent.original']}: no marker for session.id")

    # 3. falsifier + marker order: each case's projection must be flagged by the checker
    check(not recs(lambda a: "krateo.audit.gateway.route" not in a), "a request that matched no route is never projected")
    ed = recs(lambda a: a.get("user_agent.original") == "facts-test/endpoint-differs")
    check(len(ed) == 1 and ed[0].get("server.address") == "k8s-agent.krateo-system.svc:8080",
          f"endpoint != backend_host: server.address is the CONFIGURED target, not the dialed address ({[a.get('server.address') for a in ed]})")
    rbd = recs(lambda a: a.get("krateo.audit.outcome") == "denied" and a.get("server.address") == "k8s-agent.krateo-system.svc:8080"
               and "http.response.status_code" not in a)
    check(len(rbd) >= 1, "refused before dialing (JwtAuth, no endpoint): denied, server.address = the route's configured target")
    v6 = recs(lambda a: a.get("user_agent.original") == "facts-test/ipv6-peer")
    v6ips = [[v["stringValue"] for v in a["krateo.request.source_ips"]["values"]] for a in v6 if a.get("krateo.request.source_ips")]
    check(v6ips == [["fd00::5"]], f"IPv6 TCP peer: source_ips is the bare address, port and brackets removed ({v6ips})")
    def ips_of(ua):
        return [[v["stringValue"] for v in a["krateo.request.source_ips"]["values"]] for a in recs(lambda a: a.get("user_agent.original") == ua)
                if a.get("krateo.request.source_ips")]
    check(ips_of("facts-test/peer-v4") == [["10.0.0.7"]], f"raw_peer_address: the last (only) source_ips entry is the real peer ({ips_of('facts-test/peer-v4')})")
    check(ips_of("facts-test/peer-v6") == [["fd00::7"]], f"raw_peer_address, IPv6: the whole address, not cut at its last colon ({ips_of('facts-test/peer-v6')})")
    check(ips_of("facts-test/peer-empty") == [["10.0.0.9"]], f"an empty raw_peer_address falls back to src.addr ({ips_of('facts-test/peer-empty')})")
    for ua in ("facts-test/xff-omitted-bool", "facts-test/xff-omitted-text"):
        got = recs(lambda a, ua=ua: a.get("user_agent.original") == ua)
        check(len(got) == 1 and got[0].get("krateo.audit.incomplete") == "source_ips" and ips_of(ua) == [["10.0.0.5"]],
              f"{ua}: marked source_ips (the chain was left out of the row), source_ips is the last hop only ({[g.get('krateo.audit.incomplete') for g in got]}, {ips_of(ua)})")
    got = recs(lambda a: a.get("user_agent.original") == "facts-test/xff-short")
    check(len(got) == 1 and not got[0].get("krateo.audit.incomplete") and ips_of("facts-test/xff-short") == [["203.0.113.0/24", "198.51.100.0/24", "10.0.0.5"]],
          f"a short chain with no flag: no mark, every entry kept (the public ones as networks, as for every action outside exactAddress.actions) ({ips_of('facts-test/xff-short')})")

    # user.roles: exactly the `groups` list, or the team split when there is no usable one; "[]" writes none.
    def roles_of(ua):
        r = recs(lambda a: a.get("user_agent.original") == ua)
        if len(r) != 1:
            return "missing-record"
        v = r[0].get("user.roles")
        return None if v is None else [x["stringValue"] for x in v["values"]]
    for tid, (team, grp) in groups_samples().items():
        want = json.loads(grp) if grp and json.loads(grp) else (None if not team or grp is not None else team.split(","))
        check(roles_of(f"facts-test/{tid}") == want, f"groups sample {tid}: user.roles == {str(want)[:90]} (got {str(roles_of(f'facts-test/{tid}'))[:90]})")
    check(roles_of("facts-test/gtext-many200") == [f"team-{i:03d}" for i in range(200)] == roles_of("facts-test/gjson-many200"),
          "200 groups: user.roles holds all 200 complete, in order, from the text and the JSON format")
    check(roles_of("facts-test/gtext-comma") == ["a,b", "plain", "krateo:principal:human", "krateo:loa:2"],
          "a group name with a comma stays one entry (the case the team split cut in two)")
    for tid, team, grp, want in GROUPS_SYNTHETIC:
        check(roles_of(f"facts-test/{tid}") == want, f"groups {grp!r}, team {team!r}: user.roles == {want} (got {roles_of(f'facts-test/{tid}')})")
    for i, grp in enumerate(GROUPS_BAD):
        check(roles_of(f"facts-test/g-bad-{i}") == ["p", "q"], f"groups {grp!r} is not a list of strings: the team split, the record kept (got {roles_of(f'facts-test/g-bad-{i}')})")
    check("groups" not in {k for lr in out for k in attrs_of(lr[2])}, "the raw `groups` field is not in any audit record")
    # The whole row (resource, scope, every field of the record, attributes and body), as text, for the addresses that must not be in it.
    rows = {}
    for res, sc, lr in out:
        rows.setdefault(attrs_of(lr).get("user_agent.original"), []).append(json.dumps([res, sc, lr]))
    for ua in ("facts-test/peer-v4", "facts-test/peer-v6"):
        blob = "".join(rows.get(ua, []))
        check(bool(blob) and "198.51.100.77" not in blob, f"{ua}: src.addr (the visitor's address) is nowhere in the audit row")
    for ua in ("facts-test/peer-v4", "facts-test/peer-v6", "facts-test/verified-only"):
        blob = "".join(rows.get(ua, []))
        check(bool(blob) and "203.0.113.99" not in blob, f"{ua}: verified_client_address is nowhere in the audit row, in any form")
    check(not any("krateo.request.client_address" in json.dumps(lr) for _, _, lr in out), "krateo.request.client_address is written by no record")
    # Falsifier on the checker itself: strip krateo.audit.gateway.route from a projected record.
    res0, sc0, lr0 = next((r for r in out if attrs_of(r[2]).get("krateo.audit.gateway.route")))
    lr0 = copy.deepcopy(lr0); lr0["attributes"] = [x for x in lr0["attributes"] if x["key"] != "krateo.audit.gateway.route"]
    code, msg = run_check(binary, wrap(res0, sc0, lr0), work, "noroute")
    check(code == 1 and "krateo.audit.gateway.route" in msg, "falsifier: auditschema reports a missing gateway.route")
    for i, (res, sc, lr) in enumerate(out):
        a = attrs_of(lr)
        if "server.address" not in a:
            code, msg = run_check(binary, wrap(res, sc, lr), work, f"notarget{i}")
            check(code == 1 and "server.address" in msg and "target" in a.get("krateo.audit.incomplete", ""),
                  "falsifier: no endpoint -> target marked, and auditschema reports server.address")
    for ua, ips in (("facts-test/no-peer", [None]), ("facts-test/no-peer-blank", [None]), ("facts-test/no-peer-chain", [["203.0.113.0/24"]])):
        got = recs(lambda a, ua=ua: a.get("user_agent.original") == ua)
        check(len(got) == 1 and "source_ips" in got[0].get("krateo.audit.incomplete", "").split(",") and [g.get("krateo.request.source_ips") and ips_of(ua)[0] for g in got] == ips,
              f"{ua}: a row that names no peer is marked source_ips ({[g.get('krateo.audit.incomplete') for g in got]})")
    got = recs(lambda a: a.get("user_agent.original") == "facts-test/host-only")
    check(len(got) == 1 and "server.address" not in got[0] and "target" in got[0].get("krateo.audit.incomplete", "").split(","), "a row without a target: no server.address, marked target")
    check(not any(CALLER_HOST in json.dumps(x) for x in out), "the host the caller asked for is in no record")
    marks = [a.get("krateo.audit.incomplete") for a in recs(lambda a: a.get("krateo.audit.incomplete"))]
    check("verb,method" in marks or any(m and m.endswith("verb,method") for m in marks), f"dropping http.method marks verb,method in the library's order ({marks})")
    check(any(m and "target" in m for m in marks), "dropping endpoint AND backend_host marks target")
    check(any(m and m.startswith("actor") and not m.startswith("actor_class") for m in marks), "dropping user marks actor")
    order = ["actor", "actor_class", "action", "verb", "method", "preview", "source_ips", "target"]
    check(all([order.index(x) for x in m.split(",")] == sorted(order.index(x) for x in m.split(",")) for m in marks if m),
          "every krateo.audit.incomplete lists markers in the library's order")
    for i, (res, sc, lr) in enumerate(out):
        a = attrs_of(lr)
        # the pinned checker (v0.13.0) does not know the gateway writer may carry the source_ips marker (the library allows it from v0.34.0): the xff-omitted rows are left out here
        if a.get("krateo.audit.incomplete") and not any(x in a.get("user_agent.original", "") for x in ("xff-omitted", "/no-peer")):
            code, msg = run_check(binary, wrap(res, sc, lr), work, f"inc{i}")
            check("bad_format" not in msg and "order" not in msg.lower(), f"auditschema accepts the marker list {a['krateo.audit.incomplete']!r}")

    # 4. excluded hops are counted, per protocol and method
    met = (work / "out" / "metrics.jsonl")
    counts = {}
    if met.exists():
        for line in met.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
            for rm in json.loads(line).get("resourceMetrics", []):
                for sm in rm.get("scopeMetrics", []):
                    for m in sm.get("metrics", []):
                        if m["name"] != "krateo.gateway_audit.excluded":
                            continue
                        for dp in m.get("sum", {}).get("dataPoints", []):
                            k = tuple(sorted((x["key"], next(iter(x["value"].values()), "")) for x in dp.get("attributes", [])))
                            counts[k] = counts.get(k, 0) + int(dp.get("asInt", 0))
    excluded = [c for c in cases if c[2] == "excluded"]
    check(sum(counts.values()) == len(excluded), f"every excluded hop is counted ({sum(counts.values())} counted, {len(excluded)} excluded)")
    check(sum(v for k, v in counts.items() if dict(k).get("protocol") == "http" and not dict(k).get("route")) == 2,
          "the real no-route records (protocol http, the gateway's 404) are excluded AND counted")
    check(not recs(lambda a: a.get("user_agent.original") == "facts-test/dashboard-rest"),
          "the dashboard's REST write (protocol http) is NOT projected")
    dash = sum(v for k, v in counts.items() if dict(k).get("protocol") == "http"
               and dict(k).get("route") == "krateo-system/agentgateway-policies-a2a" and dict(k).get("http.method") == "POST")
    check(dash == 1, f"the dashboard's REST write is COUNTED with its protocol, route and method ({dash})")
    nm = recs(lambda a: a.get("krateo.action") == "gateway.mcp" and "krateo.audit.gateway.mcp_tool" not in a
              and a.get("http.request.method") == "POST")
    check(len(nm) >= 1, "the real MCP POST with no parsable method is PROJECTED")
    check(any(dict(k).get("mcp.method.name") == "initialize" for k in counts), "the count is per method (initialize seen)")
    return out, counts


def projection_signature(out):
    """Each projected record as its sorted attributes, eventName and scope: everything but time."""
    sig = []
    for _, sc, lr in out:
        sig.append(json.dumps({"scope": sc.get("name"), "eventName": lr.get("eventName"),
                               "attributes": sorted(lr.get("attributes", []), key=lambda a: a["key"])}, sort_keys=True))
    return sorted(sig)


if __name__ == "__main__":
    main()
