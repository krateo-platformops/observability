#!/usr/bin/env python3
"""The node agent runs at its own PriorityClass (otel-collector-daemonset 0.1.44).

Without one, a node whose free cpu is below the agent's request left the DaemonSet pod Pending
("Insufficient cpu ... No preemption victims found") and that node collected nothing. Checked on
`helm template` output (no cluster):
  1. default render: a PriorityClass krateo-node-agent, value 999999999, PreemptLowerPriority,
     globalDefault false, and the DaemonSet's pod spec names it;
  2. the value is 999999999 (one below GKE's gmp-critical) and the schema refuses 1000000000, more, and 0;
  3. priorityClass.create=false: no PriorityClass object, the DaemonSet still names the class;
     a renamed class is named by the PriorityClass and the DaemonSet together (two --set);
  4. child mode (tests/fixtures/collector-child-values.yaml): no PriorityClass, no pod spec with a
     priorityClassName; the same child values with the default class name are refused, naming the value;
  5. the tenant shipper render (hostAgent off) creates no PriorityClass and sets none.
Run: python3 tests/collector-priority-render.py [repo-root]    Needs helm and PyYAML.
"""
import pathlib
import subprocess
import sys

import yaml

CHART = "charts/otel-collector-daemonset"
CHILD = "tests/fixtures/collector-child-values.yaml"
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def render(root, *args):
    r = subprocess.run(["helm", "template", "otel-collector-daemonset", str(root / CHART), "-n", "krateo-system", *args],
                       capture_output=True, text=True)
    return r, [d for d in yaml.safe_load_all(r.stdout) if d] if r.returncode == 0 else []


def pod_classes(docs):
    out = []
    for d in docs:
        if d["kind"] in ("DaemonSet", "Deployment"):
            out.append((d["kind"], d["spec"]["template"]["spec"].get("priorityClassName")))
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    r, docs = render(root)
    check(r.returncode == 0, "default renders")
    pcs = [d for d in docs if d["kind"] == "PriorityClass"]
    check(len(pcs) == 1, f"default: one PriorityClass ({len(pcs)})")
    pc = pcs[0] if pcs else {}
    check(pc.get("metadata", {}).get("name") == "krateo-node-agent", "default: named krateo-node-agent")
    check(pc.get("value") == 999999999 and isinstance(pc.get("value"), int), f"default: value is the integer 999999999 ({pc.get('value')!r})")
    check(pc.get("preemptionPolicy") == "PreemptLowerPriority", "default: preemptionPolicy PreemptLowerPriority")
    check(pc.get("globalDefault") is False, "default: globalDefault false")
    check(pc.get("apiVersion") == "scheduling.k8s.io/v1", "default: apiVersion scheduling.k8s.io/v1")
    ds = pod_classes([d for d in docs if d["kind"] == "DaemonSet"])
    check(ds == [("DaemonSet", "krateo-node-agent")], f"default: the DaemonSet names the class ({ds})")
    check(not [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("-audit")]
          and all(c is None for k, c in pod_classes(docs) if k == "Deployment"), "default: no Deployment carries a class")

    for bad in ("2000000000", "1000000000", "0"):
        r, _ = render(root, "--set", f"priorityClass.value={bad}")
        check(r.returncode != 0 and "/priorityClass/value" in r.stderr, f"priorityClass.value={bad} is refused by the schema")
    r, _ = render(root, "--set", "priorityClass.value=1")
    check(r.returncode == 0, "priorityClass.value=1 is accepted")

    r, docs = render(root, "--set", "priorityClass.create=false")
    check(r.returncode == 0 and not [d for d in docs if d["kind"] == "PriorityClass"], "create=false: no PriorityClass object")
    check(pod_classes([d for d in docs if d["kind"] == "DaemonSet"]) == [("DaemonSet", "krateo-node-agent")],
          "create=false: the DaemonSet still names the class (it must exist)")

    r, docs = render(root, "--set", "priorityClass.name=my-agent", "--set", "opentelemetry-collector.priorityClassName=my-agent")
    names = [d["metadata"]["name"] for d in docs if d["kind"] == "PriorityClass"]
    check(names == ["my-agent"] and pod_classes([d for d in docs if d["kind"] == "DaemonSet"]) == [("DaemonSet", "my-agent")],
          f"renamed: the object and the DaemonSet agree ({names})")

    r, docs = render(root, "-f", str(root / CHILD))
    check(r.returncode == 0, "child renders")
    check(not [d for d in docs if d["kind"] == "PriorityClass"], "child: no PriorityClass")
    cl = pod_classes(docs)
    check(cl and all(not c for _, c in cl), f"child: no pod spec names a class ({cl})")
    r, _ = render(root, "-f", str(root / CHILD), "--set", "opentelemetry-collector.priorityClassName=krateo-node-agent")
    check(r.returncode != 0 and "opentelemetry-collector.priorityClassName" in r.stderr and "child mode" in r.stderr,
          "child with the node agent's class is refused, naming the value")

    r, docs = render(root, "--set", "hostAgent.enabled=false", "--set", "tenantShipper.enabled=true",
                     "--set", "tenantShipper.name=ada", "--set", "tenantShipper.tenantNamespace=tenant-ada",
                     "--set", "tenantShipper.childName=ada", "--set", "tenantShipper.endpoint=ch.tenant-ada.svc:9000",
                     "--set", "tenantShipper.secretName=s", "--set", "global.compositionId=abc")
    check(r.returncode == 0, f"shipper renders ({(r.stderr.strip().splitlines() or ['ok'])[-1][:160]})")
    check(not [d for d in docs if d["kind"] == "PriorityClass"], "shipper: no PriorityClass (each child's release would own the same object)")
    sh = pod_classes([d for d in docs if d["kind"] == "DaemonSet"])
    check(sh and all(not c for _, c in sh), f"shipper: its DaemonSet sets no class ({sh})")

    print(f"\n{len(failures)} check(s) failed" if failures else "\nall checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
