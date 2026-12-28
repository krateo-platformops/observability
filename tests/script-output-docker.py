#!/usr/bin/env python3
"""Texts that are not stored with the pod logs (otel-collector-daemonset 0.1.72, otel-collector-deployment 0.3.40).

The chart is rendered and its `logs` pipeline runs as rendered, in the pinned collector image, over log files as the kubelet writes them. The ClickHouse
exporter becomes a file exporter, so everything a row would hold is looked at; k8sattributes, which needs a cluster, is left out (the tenant shipper's is
replaced by the two annotations it would read). Every planted text is made up.
  1. a pod in the namespace of the check scripts: the row is there with its pod, container and stream, the text is "text not stored", and there is no
     severity, no trace id and no other log attribute than the collector's own krateo.not_stored, which no sender can set. stdout, stderr, several lines, a long line, JSON with a level and trace ids, another container;
  2. the same pod run by a virtual cluster, under the name vcluster gives it here (cut at 63 characters), and in the tenant shipper by the annotations;
  3. a pod with the name of a script pod in another namespace: "text not stored, namespace not configured";
  4. pods that are not script pods are stored byte for byte: a namespace, a pod name or a container that only looks alike;
  5. the lines of an assistant's tool call and memory search, in the forms with values and in the form that names keys only: the values are not stored, every
     other field is as written, and a line that only quotes such a message is stored byte for byte;
  6. incident-provider's line about a check without a verdict keeps script, runs, exit code and reason; the Kubernetes event of the same change as well;
  7. nothing planted is anywhere in what the collector wrote. CONTROLS: without the rules all of it is, and one changed part of the rule is seen;
  8. every pipeline that reads the log files runs the rule before anything is sent, in every shape the chart renders in; pods are not read as objects;
  9. a namespace that is missing, empty, badly written or the platform's own is refused.
Run: python3 tests/script-output-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
from collector_shapes import SHAPES, SHIPPER, collector_docs, relays  # noqa: E402
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

spec = importlib.util.spec_from_file_location("gwwarn", HERE / "gateway-proxy-warning-docker.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)  # the same log files, collector and reading of the output

NS = "krateo-incident-checks"
KEY = "opentelemetry-collector.config.scriptOutput"
GONE, UNSET = "text not stored", "text not stored, namespace not configured"
MARK = "krateo.not_stored"
MARKS = {GONE: "script", UNSET: "namespace not configured"}
P = "PLANTED"
KEEP = "KEPT stays as it is"
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def synced(pod, ns, vcluster="child"):
    """The name vcluster gives a pod on the host (SafeConcatName)."""
    full = f"{pod}-x-{ns}-x-{vcluster}"
    return full if len(full) <= 63 else full[:52] + "-" + hashlib.sha256(full.encode()).hexdigest()[:10]


PRE, VER, APPLY = "check-0a1b2c3d4e5f-precondition-1766800000", "check-0a1b2c3d4e5f-verify-1766800000", "apply-" + "0a1b2c3d" * 4
TRACE, SPAN = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"

# ------------------------------------------------------------------------------------------------------------------ pods: rules 1 to 4 --
# (case, namespace, pod, container, stream, lines, the text stored; None: the lines themselves)
PODS = [
    ("stdout", NS, PRE, "check", "stdout", [f"password={P}-stdout"], GONE),
    ("stderr", NS, VER, "check", "stderr", [f"password={P}-stderr"], GONE),
    ("lines", NS, APPLY, "check", "stdout", [f"{P}-line1", f"  {P}-line2", f"}} {P}-line3", f"{P}-line4"], GONE),
    ("long", NS, PRE + "1", "check", "stdout", [f"{P}-long " + "x" * 40000 + f" {P}-longend"], GONE),
    ("json", NS, PRE + "2", "check", "stdout", [json.dumps({"level": f"{P}-level", "msg": f"{P}-msg", "trace_id": TRACE, "span_id": SPAN})], GONE),
    ("json-level", NS, PRE + "3", "check", "stdout", [json.dumps({"level": "error", "msg": f"{P}-msg2", "trace_id": TRACE, "span_id": SPAN})], GONE),
    ("debug-container", NS, PRE + "4", "debugger-x7k", "stdout", [f"{P}-debug"], GONE),
    ("other-pod", NS, "someone", "shell", "stdout", [f"{P}-someone"], GONE),
    ("synced-precondition", "tenant-a", synced(PRE, NS), "check", "stdout", [f"{P}-syncedpre"], GONE),
    ("synced-verify", "tenant-a", synced(VER, NS), "check", "stdout", [f"{P}-syncedver"], GONE),
    ("synced-apply", "tenant-a", synced(APPLY, NS), "check", "stderr", [f"{P}-syncedapply"], GONE),
    ("synced-whole", "tenant-a", "check-0a-verify-1-x-" + NS + "-x-c", "check", "stdout", [f"{P}-syncedwhole"], GONE),
    ("elsewhere-check", "other-checks", PRE, "check", "stdout", [f"{P}-elsecheck"], UNSET),
    ("elsewhere-apply", "someones", APPLY, "check", "stdout", [json.dumps({"level": f"{P}-elselevel", "msg": f"{P}-elseapply"})], UNSET),
    ("elsewhere-synced", "tenant-a", synced(VER, "my-own-checks"), "check", "stdout", [f"{P}-elsesynced"], UNSET),
    ("same-container", "default", "web-0", "check", "stdout", [KEEP], None),
    ("same-namespace-2", NS + "-2", "web-0", "check", "stdout", [KEEP], None),
    ("same-namespace-front", "my-" + NS, "web-0", "check", "stdout", [KEEP], None),
    ("same-name-longer", "default", PRE + "-abcde", "check", "stdout", [KEEP], None),
    ("same-name-script", "default", "check-0a1b2c3d4e5f-cleanup-1766800000", "check", "stdout", [KEEP], None),
    ("same-name-apply", "default", "apply-config-0a1b2c3d", "check", "stdout", [KEEP], None),
    ("same-synced", "tenant-a", "web-0-x-" + NS + "-2-x-child", "check", "stdout", [KEEP], None),
    ("same-json", "default", "web-1", "app", "stdout", [json.dumps({"level": "error", "msg": KEEP, "trace_id": TRACE, "span_id": SPAN})], None),
]


# ------------------------------------------------------------------------------------------------------- one line each: rules 5 and 6 --
def zap(level, caller, msg, *fields):
    """A line of the assistants' runtime (zap's production encoder with an ISO 8601 time under `timestamp`)."""
    return json.dumps(dict([("level", level), ("timestamp", "2026-12-24T23:12:14.023Z"), ("caller", caller), ("msg", msg)] + list(fields)), separators=(",", ":"), ensure_ascii=False)


CALL = [("tool", "k8s_get_resources"), ("functionCallID", "call_0"), ("sessionID", "ctx-1"), ("invocationID", "e-1")]
KEYS = CALL + [("argKeys", ["namespace", "query"]), ("otherArgKeys", 1)]
ARGS = lambda x: ("args", json.dumps({"query": f'say "{P}-{x}" \\ now', "n": 1}))
STACK = ("stacktrace", "github.com/kagent-dev/kagent/go/adk/pkg/agent.func1\n\t/src/agent.go:451")
# (case, the line, the fields whose value is not stored)
LINES = [
    ("started", zap("info", "agent/agent.go:414", "Tool execution started", *CALL, ARGS("args1")), ["args"]),
    ("failed", zap("error", "agent/agent.go:451", "Tool execution failed", *CALL, ARGS("args2"), ("error", f'cannot use "{P}-err2"'), ("errorVerbose", f"{P}-verbose2\nat x"), STACK), ["args", "error", "errorVerbose"]),
    ("completed-error", zap("error", "agent/agent.go:429", "Tool execution completed with error", *CALL, ("error", f"{P}-err3 " + "y" * 60000 + f" {P}-err3end"), STACK), ["error"]),
    ("memories", zap("info", "memory/kagent_service.go:241", "Found memories", ("count", 2), ("query", f'what is "{P}-query1"?')), ["query"]),
    ("searching", zap("debug", "memory/kagent_service.go:168", "Searching memory", ("query", f"{P}-query2"), ("userID", "u-1")), ["query"]),
    ("summary", zap("debug", "memory/kagent_service.go:319", "Failed to parse summary as JSON, using original content", ("error", f"invalid character {P}-err4"), ("output", f"{P}-output1")), ["error", "output"]),
    # the form that names keys and a reason from a fixed list
    ("same-started", zap("info", "agent/agent.go:432", "Tool execution started", *KEYS), []),
    ("same-failed", zap("error", "agent/agent.go:486", "Tool execution failed", *KEYS, ("reason", "http_403"), ("durationMs", 12), STACK), []),
    ("same-completed-error", zap("error", "agent/agent.go:486", "Tool execution completed with error", *KEYS, ("reason", "timeout"), STACK), []),
    ("same-completed", zap("info", "agent/agent.go:472", "Tool execution completed", *CALL, ("resultKeys", ["output"]), ("otherResultKeys", 0), ("durationMs", 3)), []),
    # the message is another one, or is only quoted
    ("same-other-message", zap("info", "x/x.go:1", "Tool execution started again", ("args", KEEP), ("error", KEEP)), []),
    ("same-quoted", zap("info", "x/x.go:1", "seen", ("line", '{"msg":"Tool execution started","args":"KEPT"}'), ("args", KEEP)), []),
    ("same-inner", '{"level":"info","inner":{"msg":"Tool execution started"},"args":"KEPT"}', []),
    ("same-text", f'Tool execution started "args":"{KEEP}"', []),
]
SAID = "precondition gave no verdict in 3 consecutive runs over 5m0s, the last exit 3"
TAIL = "; it no longer runs: spec.applied, spec.closed or spec.reanalysis moves the incident"
SLOG = lambda msg, reason="ChecksUnknown": json.dumps({"time": "2026-12-24T23:12:14.023119Z", "level": "INFO", "msg": msg, "service.name": "incident-provider", "reason": reason, "state": "Open",
                                                      "script": "precondition", "exit": "exit 3", "runs": 3})
# (case, the line, the line stored)
VERDICTS = [
    ("verdict", SLOG(f'{SAID}: pw "{P}-verdict1" is wrong\nnext {P}-verdict1b{TAIL}'), SLOG(f"{SAID}: (text not stored)")),
    ("verdict-no-exit", SLOG(f"{SAID.replace('exit 3', 'no exit code')}: {P}-verdict2{TAIL}"), SLOG(f"{SAID.replace('exit 3', 'no exit code')}: (text not stored)")),
    ("same-verdict-no-output", SLOG(SAID + TAIL), SLOG(SAID + TAIL)),
    ("same-verdict-other-reason", SLOG(f"{SAID}: {KEEP}", "Reproduced"), SLOG(f"{SAID}: {KEEP}", "Reproduced")),
]
PLANTS = sorted({w for _, _, _, _, _, lines, _ in PODS for x in lines for w in x.replace('"', " ").replace("=", " ").split() if w.startswith(P)}
                | {f"{P}-{x}" for x in ("args1", "args2", "err2", "verbose2", "err3", "err3end", "query1", "query2", "err4", "output1", "verdict1", "verdict1b", "verdict2")})


# ------------------------------------------------------------------------------------------------------------------------------- run --
def folder(ns, pod, container, i):
    return f"{ns}_{pod}_{i:08d}-1111-1111-1111-111111111111/{container}"


def files():
    """[(case, folder, stream, lines)]: one file per case."""
    out = [(c, folder(ns, pod, cont, i), stream, lines) for i, (c, ns, pod, cont, stream, lines, _) in enumerate(PODS)]
    return out + [("line-" + c, folder("agents", "helper-" + str(i), "kagent", 100 + i), "stderr", [line]) for i, (c, line, _) in enumerate(LINES)] \
        + [("line-" + c, folder("krateo-system", "incident-provider-" + str(i), "incident-provider", 200 + i), "stderr", [line]) for i, (c, line, _) in enumerate(VERDICTS)]


def run(image, cfg, todo, key):
    """The files through one collector. -> ({case: [(resource, record)]}, everything written as text, the collector's log). key(resource, record) names the file."""
    c = gw.Collector(image, cfg)
    try:
        time.sleep(3)  # a file that appears after the start is read from its beginning
        case_of = {}
        for n, (case, where, stream, lines) in enumerate(todo):
            d = c.work / "pods" / where
            d.mkdir(parents=True)
            (d / "0.log").write_text("".join(gw.cri(stream, x, n + 1) for x in lines))
            case_of[f"/var/log/pods/{where}/0.log"] = case_of[where.split("_")[1]] = case
        last, quiet, end = -1, time.monotonic(), time.monotonic() + 180
        while time.monotonic() - quiet < 15 and time.monotonic() < end:  # the receiver holds the last entry of a file for 5 seconds
            got = len(gw.records(c.work / "out" / "files.jsonl"))
            if got != last:
                last, quiet = got, time.monotonic()
            time.sleep(1)
        by = {}
        for res, lr in gw.records(c.work / "out" / "files.jsonl"):
            by.setdefault(case_of.get(key(res, lr), "?"), []).append((res, lr))
        raw = "".join(x.read_text() for x in sorted((c.work / "out").glob("*.jsonl")))
        return by, raw, c.log()
    finally:
        c.close()


def agent_config(relay, transform):
    cfg = gw.config(relay, transform)
    for part in ("receivers", "exporters"):
        cfg[part] = {k: v for k, v in cfg[part].items() if k in ("filelog", "file/files")}
    cfg["service"]["pipelines"] = {"logs": cfg["service"]["pipelines"]["logs"]}
    return cfg


PATH = lambda res, lr: lr["attributes"].get("log.file.path")


def shipper_config(relay, annotations):
    """The tenant shipper's pipeline; what k8sattributes/tenant reads from the pod is set by the host pod's name."""
    use = ["transform/annotations" if p == "k8sattributes/tenant" else p for p in relay["service"]["pipelines"]["logs"]["processors"]]
    procs = {p: relay["processors"][p] for p in use if p != "transform/annotations"}
    procs["transform/annotations"] = {"error_mode": "propagate", "log_statements": [{"context": "resource", "statements": [
        f'set(attributes["vcluster.{k}"], "{v}") where attributes["k8s.pod.name"] == "{host}"' for host, (name, ns) in annotations.items() for k, v in (("pod.name", name), ("namespace", ns))]}]}
    flog = copy.deepcopy(relay["receivers"]["filelog"])
    flog.pop("storage", None)
    return {"receivers": {"filelog": flog}, "processors": procs, "exporters": {"file/files": {"path": "/out/files.jsonl", "flush_interval": "200ms"}},
            "service": {"pipelines": {"logs": {"receivers": ["filelog"], "processors": use, "exporters": ["file/files"]}}}}


def is_ours(block):
    return any("text not stored" in s or MARK in s for s in block["statements"])


def changed(tr, edit):
    """A copy of the processor, edit applied to its list of groups."""
    tr = copy.deepcopy(tr)
    tr["log_statements"] = edit(tr["log_statements"])
    return tr


def replaced(tr, old, new):
    text = json.dumps(tr)
    old, new = json.dumps(old)[1:-1], json.dumps(new)[1:-1]
    if old not in text:
        raise SystemExit(f"the control cannot be made: {old!r} is not in the rendered config")
    return json.loads(text.replace(old, new))


def bare(res, lr, attributes):
    """No severity, no trace, no other attribute. An event.name without a value holds nothing of the line (transform/event-name copies the record's own event name, and a line in a
    file has none), so it may be there; one with a value may not."""
    keys = {k for k, v in lr["attributes"].items() if (k, v) != ("event.name", "")}
    return not lr.get("severityNumber") and not lr.get("severityText") and not lr.get("traceId") and not lr.get("spanId") and keys == attributes


def errors(log):
    return [x for x in log.splitlines() if "\terror\t" in x or "\twarn\t" in x and any(w in x for w in ("text not stored", "trace_id", "span_id", "keep_keys"))]


def agent(relay, image):
    tr = relay["processors"]["transform"]
    todo = files()
    got, raw, log = run(image, agent_config(relay, tr), todo, PATH)
    check(not errors(log), f"the collector ran the chart's pipeline without an error {errors(log)[:1]}")
    for case, ns, pod, cont, stream, lines, stored in PODS:
        recs = got.get(case) or []
        b = gw.bodies(recs)
        if stored is None:
            check(b == lines and not any(MARK in lr["attributes"] for _, lr in recs), f"4. {case}: stored byte for byte, without the mark" + ("" if b == lines else f" (got {str(b)[:300]})"))
            continue
        n = 2 if case == "lines" else 1  # the file reader joins a line that begins with two spaces or } to the one before
        check(b == [stored] * n, f"{'3' if stored == UNSET else '2' if case.startswith('synced') else '1'}. {case}: {n} row(s) with the text {stored!r}" + ("" if b == [stored] * n else f" (got {str(b)[:300]})"))
        check(recs and all(bare(res, lr, {"log.iostream", "log.file.path", MARK}) and lr["attributes"][MARK] == MARKS[stored] for res, lr in recs), f"1. {case}: no severity, no trace, no other attribute than {MARKS[stored]!r}")
        check(recs and all(res.get("k8s.namespace.name") == ns and res.get("k8s.pod.name") == pod and res.get("k8s.container.name") == cont and lr["attributes"]["log.iostream"] == stream
                           and int(lr.get("timeUnixNano", 0)) > 0 for res, lr in recs), f"1. {case}: time, namespace, pod, container and stream are there")
    same = got.get("same-json") or [({}, {})]
    check(same[0][1].get("traceId") == TRACE and same[0][1].get("severityText") == "ERROR", "4. same-json: another pod's severity and trace are kept")
    for case, line, fields in LINES:
        b = gw.bodies(got.get("line-" + case))
        want = line if not fields else zap_without(line, fields)
        check(b == [want], f"5. {case}: " + (f"{', '.join(fields)} not stored, every other field as written" if fields else "stored byte for byte") + ("" if b == [want] else f" (got {str(b)[:400]})"))
    for case, line, want in VERDICTS:
        b = gw.bodies(got.get("line-" + case))
        check(b == [want], f"6. {case}: stored as expected" + ("" if b == [want] else f" (got {str(b)[:400]})"))
    left = [x for x in PLANTS if x in raw or x.upper() in raw]
    check(not left, f"7. nothing planted is in what the collector wrote ({left})")

    print("--- controls: the rules taken out or changed")
    _, raw0, _ = run(image, agent_config(relay, changed(tr, lambda gs: [g for g in gs if not is_ours(g)])), todo, PATH)
    missing = [x for x in PLANTS if x not in raw0 and x.upper() not in raw0]
    check(not missing, f"7. CONTROL: without the rules all {len(PLANTS)} planted texts are stored ({missing})")
    got1, raw1, _ = run(image, agent_config(relay, changed(tr, lambda gs: [{**g, "statements": g["statements"][:1]} if any("keep_keys" in s for s in g["statements"]) and is_ours(g) else g for g in gs])), todo, PATH)
    check(f"{P}-level".upper() in raw1 and (got1.get("json-level") or [({}, {})])[0][1].get("traceId") == TRACE, "1. CONTROL: without the statements after the text a level and a trace id are stored")
    got2, _, _ = run(image, agent_config(relay, changed(tr, lambda gs: [g for g in gs if UNSET not in str(g["statements"][0])])), todo, PATH)
    check(P in str(gw.bodies(got2.get("elsewhere-check"))) and P in str(gw.bodies(got2.get("elsewhere-synced"))) and gw.bodies(got2.get("stdout")) == [GONE],
          "3. CONTROL: without the second group a script pod in another namespace is stored")
    loose = replaced(replaced(tr, f"(?:(?:{NS})_|", f"(?:(?:{NS})|"), "args|error|errorVerbose", "args|error|errorVerbose|reason")
    got3, _, _ = run(image, agent_config(relay, loose), todo, PATH)
    check(gw.bodies(got3.get("same-namespace-2")) == [GONE], "4. CONTROL: without the end of the namespace another namespace is taken too")
    check(gw.bodies(got3.get("line-same-failed")) != [dict((c, x) for c, x, _ in LINES)["same-failed"]], "5. CONTROL: a list with one field too many changes the form that names keys only")


def zap_without(line, fields):
    d = json.loads(line)
    return json.dumps({k: "(text not stored)" if k in fields else v for k, v in d.items()}, separators=(",", ":"), ensure_ascii=False)


def shipper(root, image):
    print("--- the tenant shipper")
    relay = next(c for c in relays(collector_docs(root, "otel-collector-daemonset", [x for v in SHIPPER for x in ("--set", v)])).values() if "filelog" in c["receivers"])
    pods = [("shipper-check", PRE, NS, GONE), ("shipper-other-pod", "someone", NS, GONE), ("shipper-elsewhere", APPLY, "my-own-checks", UNSET), ("shipper-same", "web-0", "default", None),
            ("shipper-same-namespace-2", "web-0", NS + "-2", None), ("shipper-same-name", PRE + "-abcde", "default", None)]
    notes = {synced(name, ns): (name, ns) for _, name, ns, _ in pods}
    todo = [(c, folder("tenant-a", synced(name, ns), "check", 300 + i), "stdout", [KEEP if want is None else f"{P}-{c}"]) for i, (c, name, ns, want) in enumerate(pods)]
    cfg = shipper_config(relay, notes)
    key = lambda res, lr: res.get("host.pod.name")
    got, raw, log = run(image, cfg, todo, key)
    check(not errors(log), f"the shipper's pipeline ran without an error {errors(log)[:1]}")
    for case, name, ns, want in pods:
        recs = got.get(case) or []
        check(gw.bodies(recs) == [want or KEEP] and recs[0][0].get("k8s.namespace.name") == ns and recs[0][0].get("k8s.pod.name") == name, f"2. {case}: {want or 'stored byte for byte'}, under the child's own names (got {str(gw.bodies(recs))[:200]})")
        check(want is None or recs and bare(*recs[0], {"log.iostream", MARK}) and recs[0][1]["attributes"][MARK] == MARKS[want], f"2. {case}: no severity, no trace, no other attribute")
    check(P not in raw, "7. nothing planted is in what the shipper wrote")
    cfg["processors"]["transform"] = changed(cfg["processors"]["transform"], lambda gs: [g for g in gs if not is_ours(g)])
    _, raw0, _ = run(image, cfg, todo, key)
    check(all(f"{P}-{c}" in raw0 for c, _, _, want in pods if want), "7. CONTROL: without the rules the shipper stores them")


def any_value(v):
    return {"kvlistValue": {"values": [{"key": k, "value": any_value(x)} for k, x in v.items()]}} if isinstance(v, dict) else {"stringValue": v}


def claims(image, tr):
    print("--- a sender that sets the mark itself")

    def go(transform):
        port = free_port()
        c = gw.Collector(image, {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": transform}, "exporters": {"file/files": {"path": "/out/files.jsonl", "flush_interval": "200ms"}},
                                 "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file/files"]}}}}, (port, 4318))
        try:
            gw.post(port, [{"timeUnixNano": str(time.time_ns()), "body": {"stringValue": UNSET}, "attributes": [gw.kv("t", "claim"), gw.kv(MARK, MARKS[UNSET])]}], {"service.name": "someone"})
            for _ in range(60):
                got = gw.records(c.work / "out" / "files.jsonl")
                if got:
                    return got[0][1]["attributes"]
                time.sleep(0.5)
            return {}
        finally:
            c.close()

    got = go(tr)
    check(got.get("t") == "claim" and MARK not in got, f"1. a record that arrives with the mark is stored without it ({got})")
    got = go(changed(tr, lambda gs: gs[1:]))
    check(got.get(MARK) == MARKS[UNSET], "1. CONTROL: without the first group the sender's mark is stored")


def events(root, image):
    print("--- the Kubernetes event (the deployment collector's transform)")
    relay = next(c for c in relays(collector_docs(root, "otel-collector-deployment", [])).values() if "k8sobjects" in c["receivers"])
    event = lambda reason, msg: {"type": "ADDED", "object": {"kind": "Event", "reason": reason, "message": msg, "involvedObject": {"kind": "Incident", "name": "i-1"}}}
    token = "eyJ" + "A" * 30
    sent = [("event", event("ChecksUnknown", f"{SAID}: {P}-event\nnext {P}-event {token}{TAIL}"), f"{SAID}: (text not stored)"), ("event-none", event("ChecksUnknown", SAID + TAIL), SAID + TAIL),
            ("event-other", event("Failed", f"{SAID}: {KEEP}"), f"{SAID}: {KEEP}")]

    def go(transform):
        port = free_port()
        c = gw.Collector(image, {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": transform}, "exporters": {"file/files": {"path": "/out/files.jsonl", "flush_interval": "200ms"}},
                                 "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file/files"]}}}}, (port, 4318))
        try:
            gw.post(port, [{"timeUnixNano": str(time.time_ns()), "body": any_value(e), "attributes": [gw.kv("t", k)]} for k, e, _ in sent], {"service.name": "events"})
            for _ in range(60):
                if len(gw.records(c.work / "out" / "files.jsonl")) >= len(sent):
                    break
                time.sleep(0.5)
            return {lr["attributes"].get("t"): lr["body"] for _, lr in gw.records(c.work / "out" / "files.jsonl")}, c.log()
        finally:
            c.close()

    got, log = go(relay["processors"]["transform"])
    check(not errors(log), f"the event statements ran without an error {errors(log)[:1]}")
    for case, e, msg in sent:
        want = any_value({**e, "object": {**e["object"], "message": msg}})
        flat = lambda v: {x["key"]: flat(x["value"]) for x in v["kvlistValue"].get("values", [])} if "kvlistValue" in v else v.get("stringValue")
        check(case in got and flat(got[case]) == flat(want), f"6. {case}: reason and object as sent, message {msg[:90]!r} (got {str(got.get(case))[:300]})")
    got0, _ = go(changed(relay["processors"]["transform"], lambda gs: [g for g in gs if not is_ours(g)]))
    check(f"{P}-event" in str(got0.get("event")), "6. CONTROL: without the statement the event's text is stored")
    names = {o["name"] for r, c in relay["receivers"].items() if r.split("/")[0] == "k8sobjects" for o in c["objects"]}
    check(names == {"events", "compositiondefinitions"}, f"8. the objects read from the Kubernetes API are events and CompositionDefinitions, never pods ({sorted(names)})")
    check(not [p for p, c in relay["service"]["pipelines"].items() if p.split("/")[0] == "logs" and "k8s_cluster" in c["receivers"]], "8. the cluster's state is read for metrics only")


def shapes(root):
    print("--- every shape of the chart, and what it refuses")
    for chart, shape, args, _ in SHAPES:
        for name, cfg in relays(collector_docs(root, chart, args)).items() if chart == "otel-collector-daemonset" else []:
            for pn, pipe in cfg["service"]["pipelines"].items():
                if "filelog" in pipe["receivers"]:
                    gs = cfg["processors"]["transform"]["log_statements"] if "transform" in pipe["processors"] else []
                    check(len(gs) > 5 and [is_ours(g) for g in gs[:4]] == [True, True, True, False] and sum(map(is_ours, gs)) == 6, f"8. {shape}, {name}, pipeline {pn}: the rule for script pods comes first, six groups in all")

    def helm(*sets, ns="krateo-system"):
        return subprocess.run(["helm", "template", "t", str(root / "charts/otel-collector-daemonset"), "-n", ns, *[x for s in sets for x in ("--set-json", s)]], capture_output=True, text=True)

    for what, sets, ns in [("no namespace", [f"{KEY}.namespaces=[]"], None), ("namespaces null", [f"{KEY}.namespaces=null"], None), ("an empty name", [f'{KEY}.namespaces=[""]'], None), ("a bad name", [f'{KEY}.namespaces=["Bad_Name"]'], None),
                           ("a pattern", [f'{KEY}.namespaces=["a|.*"]'], None), ("the platform's namespace", [f'{KEY}.namespaces=["krateo-system"]'], "monitoring"), ("a system namespace", [f'{KEY}.namespaces=["kube-system"]'], None),
                           ("the release's own namespace", [f'{KEY}.namespaces=["monitoring"]'], "monitoring"), ("enabled null", [f"{KEY}.enabled=null"], None), ("another key", [f"{KEY}.namespace=\"a\""], None)]:
        r = helm(*sets, ns=ns or "krateo-system")
        check(r.returncode != 0 and "scriptOutput" in r.stderr, f"9. {what}: refused ({r.stderr.strip()[-160:]!r})")
    off = helm(f"{KEY}.enabled=false")
    check(off.returncode == 0 and f'set(body, "{GONE}' not in off.stdout and f'delete_key(attributes, "{MARK}")' in off.stdout, "9. enabled false: rendered, without the rule for script pods; a sender still cannot set the mark")
    two = helm(f'{KEY}.namespaces=["{NS}","my-own-checks"]')
    check(two.returncode == 0 and f"(?:{NS}|my-own-checks)_" in two.stdout, "9. two namespaces: both are in the rule")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    relay, image = gw.daemonset(root)
    shapes(root)
    print("--- the node agent")
    agent(relay, image)
    claims(image, relay["processors"]["transform"])
    shipper(root, image)
    events(root, image)
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
