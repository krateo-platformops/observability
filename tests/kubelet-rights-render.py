#!/usr/bin/env python3
"""The node agent reads the kubelet with nodes/stats and nodes/pods, and no chart asks for a wider right on nodes (otel-collector-daemonset 0.1.78).

kubeletstats asks the kubelet for two things: /stats/summary (nodes/stats, a rule of the upstream subchart) and /pods (nodes/pods, a rule of this chart's values). `helm template`
is the only instrument here; that the figures arrive with these two rights is held by tests/kubelet-rights-kind.py.

  1. Every rule of every Role and ClusterRole of every chart (default values and ci/*-values.yaml; the node agent also with the audit collector on, and as a child
     collector): no nodes/proxy, nothing with a wildcard that holds it, and no `*` at all, except the rules of KNOWN, each with its reason. An entry of KNOWN that no chart
     renders any more fails too.
  2. No line of a template or a values file names nodes/proxy, comments left out: a rule behind a switch is not in the renders of 1.
  3. The node agent's ClusterRole has get on nodes/stats, nodes/pods and pods.
  4. A list set in values takes the place of the chart's whole list, in both directions: the earlier rule set by value is rendered as it stands, and check 1 is RED for it.

Run: python3 tests/kubelet-rights-render.py [repo-root]     Needs helm and PyYAML. Exit 0 = passed.
"""
import json
import pathlib
import subprocess
import sys

import yaml
from vendored import require as require_vendored

AGENT = "otel-collector-daemonset"
CHILD = "tests/fixtures/collector-child-values.yaml"
RULES = "opentelemetry-collector.clusterRole.rules"
EARLIER = [{"apiGroups": [""], "resources": ["nodes/proxy", "pods"], "verbs": ["get", "list", "watch"]}]
# What holds nodes/proxy, by name or by wildcard. Never allowed, whatever KNOWN says.
NEVER = {"nodes/proxy", "nodes/*", "*/proxy", "*/*"}
PARTS = ("apiGroups", "resources", "verbs", "nonResourceURLs")
# (chart, API group, which part holds the *): why. None of them is the core group, where nodes are.
KNOWN = {
    **{("otel-collector-deployment", g, "resources"): "the cluster collector reads any kind of Krateo's own groups, whose kinds are made at run time; get only" for g in (
        "composition.krateo.io", "templates.krateo.io", "widgets.templates.krateo.io", "deployment.krateo.io", "core.krateo.io")},
    **{("mongodb-operator", g, "verbs"): "the vendored MongoDB operator's own kinds" for g in ("mongodbcommunity.mongodb.com", "mongodb.com", "ai.mongodb.com")},
}
FAILS = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        FAILS.append(what)


def rules_of(text):
    return [(f"{d['kind']}/{d['metadata']['name']}", r) for d in yaml.safe_load_all(text) if d and d.get("kind") in ("Role", "ClusterRole") for r in d.get("rules") or []]


def problems(chart, rules, used=None):
    """What is wrong with these rules, one line each. `used` collects the entries of KNOWN that were met."""
    out = []
    for where, r in rules:
        groups = r.get("apiGroups") or [""]
        for res in r.get("resources") or []:
            if res in NEVER or (res == "*" and {"", "*"} & set(groups)):
                out.append(f"{chart} {where}: resource {res} in API group {groups}")
        for part in PARTS:
            if "*" not in (r.get(part) or []):
                continue
            for g in groups:
                if (chart, g, part) in KNOWN:
                    if used is not None:
                        used.add((chart, g, part))
                else:
                    out.append(f"{chart} {where}: * in {part}, API group {g!r}")
    return out


def render(root, chart, *args):
    path = root / "charts" / chart
    # the receiver stands for a system outside the platform and refuses the platform's namespace
    cmd = ["helm", "template", "verify", str(path), "-n", "receiver" if chart == "krateo-otlp-receiver" else "krateo-system", "--kube-version", "1.36.0", "--api-versions", "policy/v1"]
    for f in sorted(path.glob("ci/*-values.yaml")):
        cmd += ["-f", str(f)]
    r = subprocess.run([*cmd, *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"FAIL  {chart} does not render: {r.stderr.strip()[-300:]}")
    return r.stdout


def allowed(rules, resource, verb="get"):
    return any("" in (r.get("apiGroups") or []) and resource in (r.get("resources") or []) and verb in (r.get("verbs") or []) for _, r in rules)


def controls():
    core = {"apiGroups": [""], "verbs": ["get"]}
    for name, chart, rule, want in (
            ("nodes/stats and nodes/pods", "x", {**core, "resources": ["nodes/stats", "nodes/pods"]}, False),
            ("nodes/proxy", "x", {**core, "resources": ["pods", "nodes/proxy"]}, True),
            ("nodes/*", "x", {**core, "resources": ["nodes/*"]}, True),
            ("*/proxy", "x", {**core, "resources": ["*/proxy"]}, True),
            ("* in the core group", "x", {**core, "resources": ["*"]}, True),
            ("* as the verb", "x", {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["*"]}, True),
            ("* as the API group", "x", {"apiGroups": ["*"], "resources": ["deployments"], "verbs": ["get"]}, True),
            ("a known rule", "otel-collector-deployment", {"apiGroups": ["core.krateo.io"], "resources": ["*"], "verbs": ["get"]}, False),
            ("the same rule in another chart", "x", {"apiGroups": ["core.krateo.io"], "resources": ["*"], "verbs": ["get"]}, True),
            ("a known rule that gains the core group", "otel-collector-deployment", {"apiGroups": ["core.krateo.io", ""], "resources": ["*"], "verbs": ["get"]}, True)):
        check(bool(problems(chart, [("ClusterRole/planted", rule)])) == want, f"control: {name} is {'refused' if want else 'accepted'}")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    controls()
    charts = sorted(p.parent.name for p in (root / "charts").glob("*/Chart.yaml"))
    used, seen = set(), 0
    for chart in charts:
        require_vendored(str(root / "charts" / chart))
        variants = [()]
        if chart == AGENT:
            variants += [("--set", "auditCollector.enabled=true"), ("-f", str(root / CHILD))]
        for args in variants:
            rules = rules_of(render(root, chart, *args))
            seen += len(rules)
            bad = problems(chart, rules, used)
            check(not bad, f"{chart}{' ' + pathlib.Path(args[-1]).name if args else ''}: {len(rules)} rules, no nodes/proxy and no * that is not listed {bad or ''}")
    check(seen >= 40, f"rules read: {seen}")
    check(used == set(KNOWN), f"every entry of KNOWN is still rendered (gone: {sorted(set(KNOWN) - used)})")

    files = [f for c in charts for f in [root / "charts" / c / "values.yaml", *sorted((root / "charts" / c / "templates").rglob("*"))] if f.is_file()]
    named = [f"{f.relative_to(root)}:{n}" for f in files for n, line in enumerate(f.read_text().splitlines(), 1) if "nodes/proxy" in line and not line.lstrip().startswith("#")]
    check(len(files) > 40 and not named, f"no line of {len(files)} templates and values files names nodes/proxy {named or ''}")

    agent = rules_of(render(root, AGENT))
    for resource in ("nodes/stats", "nodes/pods", "pods"):
        check(allowed(agent, resource), f"{AGENT}: get on {resource}")

    earlier = rules_of(render(root, AGENT, "--set-json", f"{RULES}={json.dumps(EARLIER)}"))
    check(allowed(earlier, "nodes/proxy") and not allowed(earlier, "nodes/pods"), "a list set in values takes the place of the chart's list: the earlier rule is rendered, nodes/pods is not")
    bad = problems(AGENT, earlier)
    check(any("nodes/proxy" in b for b in bad), f"planted: with the earlier rule check 1 is red {bad}")
    print(f"\n{len(FAILS)} check(s) failed" if FAILS else "\nall checks passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
