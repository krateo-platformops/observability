#!/usr/bin/env python3
"""networkPolicy of otel-collector-daemonset (0.1.73): what renders, and what is refused.

  1. by default there is no NetworkPolicy, and switching the rule on adds the policies and changes nothing else;
  2. each policy selects its collector's pods (every label it asks for is a label of the pod template) and only that collector: the node agent, the
     Deployment of child mode, the audit collector when it is on;
  3. it admits TCP 4317 and 4318 from the collectors' own namespace and the listed ones, for incoming connections only;
  4. refused: a name that is no namespace, the subchart's own policy beside it, the tenant shipper.

Run: python3 tests/otlp-network-policy-render.py [repo-root]    Needs helm and PyYAML. Exit 0 = passed."""
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent).resolve()
CHART = ROOT / "charts/otel-collector-daemonset"
CHILD = ROOT / "tests/fixtures/collector-child-values.yaml"
ON = {"networkPolicy": {"enabled": True, "namespaces": ["made-up-apps", "collectors"]}}
AUDIT = {"auditCollector": {"enabled": True}}
FAILS = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        FAILS.append(what)


def render(*values):
    """-> (documents or None, stderr)"""
    args = ["helm", "template", "made-up", str(CHART), "-n", "collectors"]
    with tempfile.TemporaryDirectory() as d:
        for i, v in enumerate(values):
            if isinstance(v, dict):
                f = pathlib.Path(d, f"{i}.yaml")
                f.write_text(yaml.safe_dump(v))
                v = f
            args += ["-f", str(v)]
        r = subprocess.run(args, capture_output=True, text=True, timeout=120)
    return ([x for x in yaml.safe_load_all(r.stdout) if x] if r.returncode == 0 else None), r.stderr


def key(d):
    return json.dumps(d, sort_keys=True)


def main():
    require_vendored(str(CHART))
    for label, base, want in (("node agent", [], ["agent-collector"]), ("node agent and audit collector", [AUDIT], ["agent-collector", "audit-collector"]),
                              ("child mode", [CHILD], ["standalone-collector"]), ("child mode and audit collector", [CHILD, AUDIT], ["standalone-collector", "audit-collector"])):
        off, err = render(*base)
        on, err2 = render(*base, ON)
        check(off is not None and on is not None, f"{label}: renders with and without the rule {(err + err2)[-300:]}")
        if off is None or on is None:
            continue
        pols = [d for d in on if d["kind"] == "NetworkPolicy"]
        check(not [d for d in off if d["kind"] == "NetworkPolicy"], f"{label}: no NetworkPolicy by default")
        check(sorted(map(key, off)) == sorted(key(d) for d in on if d["kind"] != "NetworkPolicy"), f"{label}: the rule adds its policies and changes nothing else")
        pods = {d["kind"] + "/" + d["metadata"]["name"]: d["spec"]["template"]["metadata"]["labels"] for d in on if d["kind"] in ("DaemonSet", "Deployment", "StatefulSet")}
        hit = {}
        for p in pols:
            sel = p["spec"]["podSelector"]["matchLabels"]
            hit[p["metadata"]["name"]] = [labels["component"] for labels in pods.values() if sel and all(labels.get(k) == v for k, v in sel.items())]
        check(sorted(hit.values()) == sorted([c] for c in want) and len(pods) == len(want), f"{label}: one policy for each collector, and each selects that one only ({hit})")
        for p in pols:
            s = p["spec"]
            peers = [x for i in s["ingress"] for x in i["from"]]
            check(p["metadata"]["namespace"] == "collectors" and s["policyTypes"] == ["Ingress"] and "egress" not in s and len(s["ingress"]) == 1
                  and peers == [{"namespaceSelector": {"matchExpressions": [{"key": "kubernetes.io/metadata.name", "operator": "In", "values": ["collectors", "made-up-apps"]}]}}]
                  and s["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 4317}, {"protocol": "TCP", "port": 4318}],
                  f"{label}: {p['metadata']['name']} admits the two ports from the own and the listed namespace, once each ({s['ingress']})")
    empty, err = render({"networkPolicy": {"enabled": True}})
    vals = [e["values"] for d in empty or [] if d["kind"] == "NetworkPolicy" for i in d["spec"]["ingress"] for f in i["from"] for e in f["namespaceSelector"]["matchExpressions"]]
    check(vals == [["collectors"]], f"without a list only the collectors' own namespace is admitted ({vals} {err[-200:]})")
    for what, values, word in (("a name that is no namespace", [{"networkPolicy": {"enabled": True, "namespaces": ["Not A Name"]}}], "namespaces"),
                               ("the subchart's own policy beside it", [ON, {"opentelemetry-collector": {"networkPolicy": {"enabled": True}}}], "opentelemetry-collector.networkPolicy.enabled"),
                               ("the tenant shipper", [ON, {"hostAgent": {"enabled": False}, "global": {"compositionId": "made-up"}, "tenantShipper": {
                                   "enabled": True, "name": "made-up", "tenantNamespace": "tenant-made-up", "childName": "made-up", "endpoint": "made-up.tenant-made-up.svc:9000", "secretName": "made-up"}}], "networkPolicy.enabled is true")):
        docs, err = render(*values)
        check(docs is None and word in err, f"refused: {what} ({err.strip()[-200:]!r})")
    print(f"{len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
