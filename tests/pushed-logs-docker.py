#!/usr/bin/env python3
"""Time, scope and sender of log rows sent over OTLP (otel-collector-daemonset 0.1.73).

The chart is rendered as node agent (with the extra log sources of the fixture) and in child mode, and its pipelines logs/gateway, logs/otlp-sources and
logs/otlp-pods run as rendered in the pinned collector image; the ClickHouse exporter becomes a file exporter. k8sattributes needs a cluster: a stand-in
fills the names of the sender's pod where they are absent, as k8sattributes does, for a record that says its connection is known. With a real one:
tests/collector-child-pss-kind.py (child mode) and tests/export-identity-kind.py (node agent). Every record is made up.
  1. TIME. A time more than five minutes ahead becomes the time of arrival, in both time fields, also a value beyond the signed 64-bit range; a time up
     to five minutes ahead, a past one and an empty one stay as sent.
  2. SCOPE. In child mode a record with no scope, or with the file receiver's, is stored with the scope otlp; another scope stays. The gateway's stays.
  3. SENDER, with ordinary rows. In child mode the names come from the connection; where it is not known the claimed ones stay and the row carries krateo.identity.unverified.
  4. CONTROLS: with the steps taken out one at a time, the future time, the empty scope and the claimed names are stored.
Run: python3 tests/pushed-logs-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import json
import pathlib
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import yaml  # noqa: E402
import export_senders_lib as L  # noqa: E402
from agentgateway_access_log_v16 import one_packet  # noqa: E402
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

spec = importlib.util.spec_from_file_location("gwwarn", HERE / "gateway-proxy-warning-docker.py")
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)  # the collector in a container

MARK = "krateo.identity.unverified"
FILE_SCOPE = L.FILE_SCOPE
S = 1_000_000_000
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def times(now):
    """case -> (time sent, observed time sent, time stored, observed time stored); None = the time of arrival."""
    return {
        "now": (now, now, now, now),
        "past": (now - 86400 * S, now, now - 86400 * S, now),
        "four-minutes-ahead": (now + 240 * S, now, now + 240 * S, now),
        "ten-minutes-ahead": (now + 600 * S, now, None, now),
        "twenty-years-ahead": (now + 20 * 365 * 86400 * S, now + 20 * 365 * 86400 * S, None, None),
        "beyond-64-bit": (2 ** 63 + 5, now, None, now),
        "empty-observed-ahead": (0, now + 600 * S, 0, None),
        "empty": (0, now, 0, now),
    }


def request(case, scope, resource, attributes, t, seen):
    kv = lambda d: [{"key": k, "value": {"stringValue": v}} for k, v in d.items()]
    return {"resourceLogs": [{"resource": {"attributes": kv(resource)}, "scopeLogs": [{"scope": {"name": scope} if scope else {}, "logRecords": [
        {"timeUnixNano": str(t), "observedTimeUnixNano": str(seen), "severityNumber": 9, "severityText": "INFO", "body": {"stringValue": "made up"},
         "attributes": kv({**attributes, "t": case})}]}]}]}


def config(relay, out):
    """The pipelines as rendered; `out`: the processors taken out (a control)."""
    pipes, procs = {}, {"transform/stand-in": {"error_mode": "propagate", "log_statements": [{"context": "resource", "statements": [
        f'set(attributes["{k}"], "{v}") where attributes["{k}"] == nil and attributes["test.connection"] == "known"'
        for k, v in (("k8s.pod.uid", "true-uid"), ("k8s.namespace.name", "true-ns"), ("k8s.pod.name", "true-pod"))]}]}}
    for name in ("logs/gateway", "logs/otlp-sources", "logs/otlp-pods"):
        p = relay["service"]["pipelines"].get(name)
        if p:
            use = ["transform/stand-in" if x == "k8sattributes" else x for x in p["processors"] if x not in out]
            procs.update({x: copy.deepcopy(relay["processors"][x]) for x in use if x in relay["processors"]})
            pipes[name] = {"receivers": ["otlp"], "processors": use, "exporters": ["file/" + name.split("/")[1]]}
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procs,
            "exporters": {"file/" + n.split("/")[1]: {"path": f"/out/{n.split('/')[1]}.jsonl", "flush_interval": "200ms"} for n in pipes}, "service": {"pipelines": pipes}}


def run(image, cfg, requests, want=0):
    """-> ({(pipeline, case): (resource, scope, record)}, how many rows, the collector's log)"""
    port = free_port()
    c = gw.Collector(image, cfg, (port, 4318))
    try:
        for r in requests:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(r).encode(), headers={"content-type": "application/json"},
                                                          method="POST"), timeout=20).read()
        rows, n = {}, 0
        for _ in range(60):
            rows, n = {}, 0
            for f in sorted((c.work / "out").glob("*.jsonl")):
                for line in f.read_text().rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
                    for rl in json.loads(line).get("resourceLogs", []):
                        for sl in rl.get("scopeLogs", []):
                            for lr in sl.get("logRecords", []):
                                flat = lambda ats: {a["key"]: next(iter(a["value"].values()), None) for a in ats or []}
                                rows[(f.stem, flat(lr.get("attributes")).get("t"))] = (flat(rl["resource"].get("attributes")), (sl.get("scope") or {}).get("name", ""), lr)
                                n += 1
            if n >= max(want, len(requests)):
                break
            time.sleep(0.5)
        time.sleep(1)
        return rows, n, c.log()
    finally:
        c.close()


def errors(log):
    return [x for x in log.splitlines() if "\terror\t" in x or ("failed to execute" in x and any(w in x for w in ("unix_nano", "scope.name", "krateo.tmp")))]


GATEWAY = {"gateway": "krateo-system/edge", "route": "krateo-system/llm", "http.method": "POST", "http.status": "200"}
CLAIM = {"service.name": "made-up-app", "k8s.namespace.name": "claimed-ns", "k8s.pod.name": "claimed-pod", "k8s.pod.ip": "10.0.0.9", MARK: "false"}
TRUE = {"k8s.namespace.name": "true-ns", "k8s.pod.name": "true-pod", "k8s.pod.uid": "true-uid", "k8s.pod.ip": None, MARK: None}


def requests_for(child, now):
    """The time cases through each pipeline of the shape, then the scope and sender cases of child mode."""
    out = []
    for case, (t, seen, _, _) in times(now).items():
        out.append(request(case, "agentgateway.access", {"service.name": "agentgateway"}, GATEWAY, t, seen))
        if child:
            out.append(request(case, "made-up", {"service.name": "made-up-app"}, {}, t, seen))
        else:
            out.append(request(case, "krateo.llm.relay", {"service.name": "krateo-llm-relay"}, {}, t, seen))
    if child:
        for case, scope in (("scope-none", ""), ("scope-file", FILE_SCOPE), ("scope-own", "made-up/scope")):
            out.append(request(case, scope, {"service.name": "made-up-app"}, {}, now, now))
        out.append(request("known", "made-up", {**CLAIM, "test.connection": "known"}, {}, now, now))
        out.append(request("unknown", "made-up", CLAIM, {}, now, now))
    return out


def shape(label, relay, image, child):
    print(f"--- {label}")
    now = time.time_ns()
    reqs, other = requests_for(child, now), "otlp-pods" if child else "otlp-sources"
    began = time.time_ns()
    rows, n, log = run(image, config(relay, ()), reqs)
    ended = time.time_ns()
    check(n == len(reqs) == len(rows), f"{label}: each of the {len(reqs)} records is written once ({n} rows, {len(rows)} different ones)")
    check(not errors(log), f"{label}: no statement failed ({errors(log)[:2]})")
    for pipe in ("gateway", other):
        for case, (_, _, want_t, want_seen) in times(now).items():
            lr = rows.get((pipe, case), ({}, "", {}))[2]
            for field, want in (("timeUnixNano", want_t), ("observedTimeUnixNano", want_seen)):
                got = int(lr.get(field, 0))
                ok = began <= got <= ended if want is None else got == want
                check(lr != {} and ok, f"1. {label}, logs/{pipe}, {case}: {field} is {'the time of arrival' if want is None else 'as sent'} ({(got - now) / S:+.0f} s)")
    check({s for (p, _), (_, s, _) in rows.items() if p == "gateway"} == {"agentgateway.access"}, f"2. {label}: the scope of the gateway's rows is as sent")
    if child:
        scopes = {c: rows.get((other, c), ({}, "?", {}))[1] for c in ("scope-none", "scope-file", "scope-own")}
        check(scopes == {"scope-none": "otlp", "scope-file": "otlp", "scope-own": "made-up/scope"}, f"2. {label}: a record with no scope of its own gets the scope otlp ({scopes})")
        res = rows.get((other, "known"), ({}, "", {}))[0]
        check({k: res.get(k) for k in TRUE} == TRUE, f"3. {label}, logs/{other}: the names are the sending pod's ({ {k: res.get(k) for k in TRUE} })")
        res = rows.get((other, "unknown"), ({}, "", {}))[0]
        check(res.get("k8s.namespace.name") == "claimed-ns" and res.get(MARK) == "true" and not [k for k in res if k.startswith("krateo.tmp")],
              f"3. {label}: a sender that is not known keeps its claim and carries the mark ({res})")
    together, n, log = run(image, config(relay, ()), one_packet(reqs), want=len(reqs))
    sent = {(p, c): r for p in ("gateway", other) for c, r in times(now).items()}
    same = lambda a, k: a[k][:2] + (a[k][2].get("attributes"),) + tuple(a[k][2].get(f) for f, w in zip(("timeUnixNano", "observedTimeUnixNano"), sent.get(k, (0, 0, 0, 0))[2:]) if w is not None)
    differ = sorted(str(k) for k in set(rows) | set(together) if k not in rows or k not in together or same(rows, k) != same(together, k))
    check(n == len(reqs) and not differ and not errors(log), f"2. {label}: with all records in one request the same is stored ({n} rows, different: {differ[:4]})")
    # The controls: one step out at a time.
    rows, _, _ = run(image, config(relay, ("transform/pushed-time",)), reqs)
    for pipe in ("gateway", other):
        got = int(rows.get((pipe, "ten-minutes-ahead"), ({}, "", {}))[2].get("timeUnixNano", 0))
        check(got == now + 600 * S, f"4. CONTROL {label}, logs/{pipe}: without the time step the future time is stored ({(got - now) / S:+.0f} s)")
    if child:
        rows, _, _ = run(image, config(relay, ("transform/pushed-scope", "transform/identity-claim")), reqs)
        check(rows.get((other, "scope-none"), ({}, "?", {}))[1] == "" and rows.get((other, "scope-file"), ({}, "?", {}))[1] == "",
              f"4. CONTROL {label}: without the scope step the scope is empty")
        check(rows.get((other, "known"), ({}, "", {}))[0].get("k8s.namespace.name") == "claimed-ns", f"4. CONTROL {label}: without the claim step the claimed names are stored")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    for label, fixture, child in (("node agent", "collector-otlp-sources-values.yaml", False), ("child mode", "collector-child-values.yaml", True)):
        relay, image, _ = L.render_chart(root, "otel-collector-daemonset", yaml.safe_load((root / "tests/fixtures" / fixture).read_text()))
        shape(label, relay, image, child)
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
