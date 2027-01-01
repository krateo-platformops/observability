#!/usr/bin/env python3
"""Every collector config otel-collector-daemonset renders passes the pinned image's own `validate`: a config the collector refuses never starts, and rendering does not show it.

The shapes of hack/collector_shapes.py (node agent, with the audit collector, with its queue on disk, child mode, tenant shipper), each with platformNamesOnPushedMetrics
`count` and `remove` and with jsonOnlyContainers as by default and empty; every ConfigMap of a render that holds a collector config is looked at, and the number of them is
fixed. The folders of the host are empty ones here. kubeletstats is left out: it reads the certificate of the pod's account while it is made.
CONTROLS, which must be refused: an attribute on a count of metrics in every shape that has that count, and an unknown key of a receiver in every shape.
Run: python3 tests/collector-config-validate-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import importlib.util
import itertools
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hack"))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit)
from collector_shapes import SHAPES, collector_docs, relays  # noqa: E402

spec = importlib.util.spec_from_file_location("childvalidate", HERE / "collector-child-validate-docker.py")
cv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cv)  # validate() with the pod's environment

CHART = "otel-collector-daemonset"
HOST = ("/hostfs", "/var/lib/otelcol", "/var/log/pods", "/var/lib/docker/containers")
KEY = "opentelemetry-collector.config."
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def without_kubelet(relay):
    relay = copy.deepcopy(relay)
    relay["receivers"].pop("kubeletstats", None)
    for p in relay["service"]["pipelines"].values():
        p["receivers"] = [x for x in p["receivers"] if x != "kubeletstats"]
    return relay


def images(docs):
    return {c["image"] for d in docs if d["kind"] in ("DaemonSet", "Deployment", "StatefulSet") for c in d["spec"]["template"]["spec"]["containers"]}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    shapes = [s for s in SHAPES if s[0] == CHART]
    check(len(shapes) == 7, f"seven shapes ({[s[1] for s in shapes]})")
    looked, refused = 0, 0
    for _, shape, args, want in shapes:
        last = {}
        for names, lines in itertools.product(("count", "remove"), ("default", "empty")):
            more = ["--set", f"{KEY}platformNamesOnPushedMetrics={names}"] + (["--set-json", f"{KEY}jsonOnlyContainers=[]"] if lines == "empty" else [])
            docs = collector_docs(root, CHART, [*args, *more])
            configs, image = relays(docs, as_rendered=True), images(docs)
            check(len(configs) == want and len(image) == 1, f"{shape}, names {names}, JSON-only list {lines}: {len(configs)} config(s), one image")
            for name, relay in configs.items():
                rc, text = cv.validate(sorted(image)[0], without_kubelet(relay), HOST)
                looked += 1
                check(rc == 0, f"{shape}, names {names}, JSON-only list {lines}, {name}: the collector accepts it ({text[-300:] or 'no output'})")
            last = {n: (sorted(image)[0], without_kubelet(c)) for n, c in configs.items()}
        for name, (image, relay) in last.items():
            bad = copy.deepcopy(relay)
            count = (bad.get("connectors") or {}).get("count/platform-names")
            if count:
                refused += 1
                for c in count["metrics"].values():
                    c["attributes"] = [{"key": "sender_pod", "default_value": "unknown"}]
                rc, text = cv.validate(image, bad, HOST)
                check(rc != 0 and "attributes not supported" in text, f"CONTROL {shape}, {name}: an attribute on a count of metrics is refused ({text[-160:] or 'no output'})")
            bad = copy.deepcopy(relay)
            first = sorted(bad["receivers"])[0]
            bad["receivers"][first] = {**(bad["receivers"][first] or {}), "made_up_key": 1}
            rc, text = cv.validate(image, bad, HOST)
            check(rc != 0 and "made_up_key" in text, f"CONTROL {shape}, {name}: an unknown key of the receiver {first} is refused ({text[-160:] or 'no output'})")
    check(looked == 40, f"{looked} configs looked at, 40 expected")
    check(refused >= 4, f"CONTROL: the count of metrics is in {refused} shapes, 4 or more expected")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
