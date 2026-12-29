#!/usr/bin/env python3
"""The count of who sends the gateway's access log (otel-collector-daemonset 0.1.73).

The chart is rendered as node agent and its pipelines logs/gateway-senders and metrics/gateway-senders run as rendered in the pinned collector image, with the files and the
stand-in for k8sattributes of tests/platform-names-docker.py. With a real one: tests/audit-collector-kind.py and tests/export-identity-kind.py. Every row is made up.
  1. COUNT OF THE SENDERS. The labels, with ordinary rows and the pipeline's filter taken out: ok, other namespace, sender unknown, no list set. A row's own
     attributes `kind` and `result` change nothing, and the count carries the time of arrival.
  2. THE FILTER. As rendered, an ordinary row is not counted, and a row of the gateway's access log from a namespace of the list is `ok`.
  3. VALUES the chart refuses.
Run: python3 tests/intake-counts-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import importlib.util
import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import export_senders_lib as L  # noqa: E402
from agentgateway_access_log_v16 import one_packet  # noqa: E402

spec = importlib.util.spec_from_file_location("names", HERE / "platform-names-docker.py")
pn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pn)  # the pipelines in a container, and the reading of their files
CHART, S, FAILS, check, kv, config, run, errors, total = pn.CHART, pn.S, pn.FAILS, pn.check, pn.kv, pn.config, pn.run, pn.errors, pn.total
CHECKED = "krateo.collector.intake.checked"


def values(namespaces):
    return {"opentelemetry-collector": {"config": {"gatewayLogNamespaces": namespaces}}}


def row(scope, namespace, attributes, t):
    return {"resourceLogs": [{"resource": {"attributes": kv({"service.name": "made-up-app", **({"test.connection": namespace} if namespace else {})})}, "scopeLogs": [
        {"scope": {"name": scope}, "logRecords": [{"timeUnixNano": str(t), "severityNumber": 9, "body": {"stringValue": "made up"}, "attributes": kv(attributes)}]}]}]}


def label(result):
    return (("kind", "gateway"), ("result", result))


def senders(root, relays, image):
    print("--- the count of who sends the gateway's access log")
    pipes, reads = ["logs/gateway-senders", "metrics/gateway-senders"], ["metrics/gateway-senders"]
    counter = lambda n: lambda f: sum(total(f["metrics/gateway-senders"], CHECKED).values()) >= n
    now = time.time_ns()
    # Ordinary rows, so the pipeline's filter is taken out: what is looked at here is the label a sender gets.
    reqs = [row("made-up", "edge-a", {}, now), row("made-up", "edge-b", {"kind": "own", "result": "own"}, now + 3600 * S), row("made-up", "made-up-ns", {}, now),
            row("made-up", "edge-a-2", {}, now), row("made-up", "", {}, now)]
    for case, want in (("list", {label("ok"): 2, label("other namespace"): 2, label("sender unknown"): 1}), ("empty", {label("no list set"): 4, label("sender unknown"): 1})):
        files, log = run(image, config(relays[case], pipes, ("filter/gateway-access-log",)), "logs", reqs, reads, counter(5))
        rows = files["metrics/gateway-senders"]
        check(not errors(log), f"{case}: no statement failed ({errors(log)[:2]})")
        check(total(rows, CHECKED) == want, f"1. {case}: the labels ({total(rows, CHECKED)})")
        check(rows and all(r[0] == {"service.name": CHART} for r in rows), f"1. {case}: nothing of the sender's resource is on the count")
        check(rows and all(abs(r[4] - now) < 300 * S for r in rows), f"1. {case}: the count carries the time of arrival")
    access = {"gateway": "krateo-system/edge", "route": "krateo-system/llm", "http.method": "POST", "http.status": "200"}
    files, _ = run(image, config(relays["list"], pipes), "logs", [row("made-up", "edge-a", {}, now), row("agentgateway.access", "edge-a", access, now)], reads, counter(1))
    got = total(files["metrics/gateway-senders"], CHECKED)
    check(got == {label("ok"): 1}, f"2. as rendered only the row of the gateway's access log is counted ({got})")
    packets = one_packet([row("made-up", "edge-a", {}, now), *(row("agentgateway.access", "edge-a", access, now + i) for i in range(10)), row("agentgateway.access", "edge-a", {}, now)])
    files, _ = run(image, config(relays["list"], pipes), "logs", packets, reads, counter(10))
    got = total(files["metrics/gateway-senders"], CHECKED)
    check(len(packets) == 1 and got == {label("ok"): 10}, f"2. ten rows of the gateway in one request, among others, are counted as ten ({got})")


def refused(root):
    for what, value in (("a text", "krateo-system"), ("a name with a capital letter", ["Edge"]), ("the same name twice", ["edge", "edge"])):
        r = L.sh("helm", "template", "x", str(root / "charts" / CHART), "--set-json", "opentelemetry-collector.config.gatewayLogNamespaces=" + json.dumps(value), check=False)
        check(r.returncode != 0 and "gatewayLogNamespaces" in r.stderr, f"3. {what}: refused ({r.stderr.strip()[-160:]!r})")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    empty, image, _ = L.render_chart(root, CHART)
    listed, _, _ = L.render_chart(root, CHART, values(["edge-a", "edge-b"]))
    senders(root, {"empty": empty, "list": listed}, image)
    refused(root)
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
