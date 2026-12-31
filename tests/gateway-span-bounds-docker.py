#!/usr/bin/env python3
"""The agent gateway's spans have length limits on the HTTP method, the a2a fields and the span's name (otel-collector-daemonset 0.1.73).

The chart is rendered and its shared `transform` runs as rendered in the pinned collector image, over made-up spans in the form agentgateway 1.8.1 writes them
(scope agentgateway; name "<method> <path>", or the name of the service and method of a gRPC call; the fields under both names).
  1. a method of 300 characters is cut at 32 with the marker, in the field and in the name; one of 32 characters, a short one and one cut before stay;
  2. a gRPC call's name stays whole; a name over 256 characters is cut to 256, marker included;
  3. a2a.method, a2a.result.kind and a2a.context.id have at most 64 characters, a2a.task.state is a state of the protocol or "other";
  4. a span of another program is stored as sent. CONTROL: without the block everything is stored as sent.
Run: python3 tests/gateway-span-bounds-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import json
import pathlib
import sys
import time
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import export_senders_lib as L  # noqa: E402
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

spec = importlib.util.spec_from_file_location("gwwarn", HERE / "gateway-proxy-warning-docker.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)  # the collector in a container

CONDITION = ['instrumentation_scope.name == "agentgateway"']
MARK = "...TRUNCATED"
M = "http.request.method"
GRPC = "opentelemetry.proto.collector.trace.v1.TraceService/Export"
FREE = ("a2a.method", "a2a.result.kind", "a2a.context.id")
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


# case -> (scope, name sent, attributes sent, name stored, attributes stored); the case itself travels as the attribute `t`
def same(scope, name, attributes):
    return scope, name, attributes, name, attributes


CASES = {
    "short": same("agentgateway", "POST /a2a/*", {M: "POST", "a2a.method": "message/send", "a2a.task.state": "completed", "a2a.context.id": str(uuid.UUID(int=7))}),
    "long": ("agentgateway", "M" * 300 + " /a2a/*", {M: "M" * 300}, "M" * 32 + MARK + " /a2a/*", {M: "M" * 32 + MARK}),
    "long-old-name": ("agentgateway", "M" * 300 + " host.example", {"http.method": "M" * 300}, "M" * 32 + MARK + " host.example", {"http.method": "M" * 32 + MARK}),
    "long-alone": ("agentgateway", "M" * 300, {"http.method": "M" * 300}, "M" * 32 + MARK, {"http.method": "M" * 32 + MARK}),
    "at-limit": same("agentgateway", "M" * 32 + " /x", {M: "M" * 32}),
    "cut-before": same("agentgateway", "M" * 32 + MARK + " /x", {M: "M" * 32 + MARK}),
    "grpc": same("agentgateway", GRPC, {M: "POST"}),
    "name-256": same("agentgateway", "GET /" + "p" * 251, {M: "GET"}),
    "name-257": ("agentgateway", "GET /" + "p" * 252, {M: "GET"}, "GET /" + "p" * 239 + MARK, {M: "GET"}),
    "name-long": ("agentgateway", "notifications/" + "n" * 5000, {M: "POST"}, "notifications/" + "n" * 230 + MARK, {M: "POST"}),
    "a2a-long": ("agentgateway", "POST /a2a/*", {M: "POST", **{k: "Z" * 20000 for k in FREE}, "a2a.task.state": "S" * 20000},
                 "POST /a2a/*", {M: "POST", **{k: "Z" * 52 + MARK for k in FREE}, "a2a.task.state": "other"}),
    "a2a-64": same("agentgateway", "POST /a2a/*", {M: "POST", **{k: "Z" * 64 for k in FREE}, "a2a.task.state": "TASK_STATE_WORKING"}),
    "other-program": same("made-up", "M" * 300 + " /x", {M: "M" * 300, **{k: "Z" * 200 for k in FREE}, "a2a.task.state": "made up"}),
}


def run(image, transform):
    """-> ({case: (name, attributes)}, the collector's log)"""
    port, kv = free_port(), lambda d: [{"key": k, "value": {"stringValue": v}} for k, v in d.items()]
    c = gw.Collector(image, {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": transform},
                             "exporters": {"file": {"path": "/out/spans.jsonl", "flush_interval": "200ms"}},
                             "service": {"pipelines": {"traces": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file"]}}}}, (port, 4318))
    try:
        now = time.time_ns()
        for case, (scope, name, attributes, _, _) in CASES.items():
            body = {"resourceSpans": [{"resource": {"attributes": kv({"service.name": "made-up"})}, "scopeSpans": [{"scope": {"name": scope}, "spans": [
                {"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": name, "kind": 2, "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000),
                 "attributes": kv({**attributes, "t": case})}]}]}]}
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/traces", data=json.dumps(body).encode(), headers={"content-type": "application/json"},
                                                          method="POST"), timeout=20).read()
        got = {}
        for _ in range(60):
            path = c.work / "out" / "spans.jsonl"
            got = {}
            for line in path.read_text().rpartition("\n")[0].splitlines() if path.exists() else []:  # whole lines only: the collector may be writing the last one
                for rs in json.loads(line).get("resourceSpans", []):
                    for ss in rs.get("scopeSpans", []):
                        for s in ss.get("spans", []):
                            at = {a["key"]: a["value"].get("stringValue") for a in s.get("attributes", [])}
                            got[at.pop("t", None)] = (s["name"], at)
            if len(got) >= len(CASES):
                break
            time.sleep(0.5)
        return got, c.log()
    finally:
        c.close()


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image, _ = L.render_chart(root, "otel-collector-daemonset")
    tr = relay["processors"]["transform"]
    blocks = [b for b in tr["trace_statements"] if b.get("conditions") == CONDITION]
    check(len(blocks) == 1, f"the chart renders one block for the gateway's spans ({len(blocks)})")
    got, log = run(image, copy.deepcopy(tr))
    bad = [x for x in log.splitlines() if "\terror\t" in x]
    check(set(got) == set(CASES) and not bad, f"every span arrived ({len(got)} of {len(CASES)}) and the collector logged no error ({bad[:1]})")
    for case, (_, _, _, name, attributes) in CASES.items():
        n, at = got.get(case, ("", {}))
        check((n, at) == (name, attributes), f"{case}: name {n[:48]!r} ({len(n)} characters), fields { {k: (str(v)[:16], len(str(v))) for k, v in at.items()} }")
    bare = copy.deepcopy(tr)
    bare["trace_statements"] = [b for b in bare["trace_statements"] if b.get("conditions") != CONDITION]
    got, _ = run(image, bare)
    check(all(got.get(case) == (name, attributes) for case, (_, name, attributes, _, _) in CASES.items()), "CONTROL: without the block every span is stored as sent")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
