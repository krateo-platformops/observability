#!/usr/bin/env python3
"""config.kyvernoQueue of otel-collector-daemonset (0.1.79) in `helm template`: what it adds, and that it is off by default.

  1. Off. The default render, the one with enabled: false and the one with enabled: false and a namespace are the same bytes, and the word kyverno is in none of them.
  2. On. Two new objects, a Role and a RoleBinding in the namespace, and nothing else new or gone. The Role allows get, list and watch on pods and nothing more; the RoleBinding gives it to the
     account the agent's pods run as. The agent's configuration gains one receiver, one processor and one pipeline, and everything else in it is as before.
  3. The job: that namespace only, the label of the background controller, port 8000, every 60 seconds, one metric; on the node agent the pods of its own node, as a Deployment all of them.
  4. Another namespace moves both objects and the job. Names that are no namespace, and a collector that only forwards, are refused.
  5. The audit collector beside the agent gets nothing of it.
  6. Planted: each of these in the render is a finding: a ClusterRole, a further verb, a further resource, a `*`, another namespace, another account, the metric filter gone.

Run: python3 tests/kyverno-queue-render.py [repo-root]     Needs helm and PyYAML. Exit 0 = passed.
"""
import copy
import pathlib
import subprocess
import sys

import yaml
from vendored import require as require_vendored

CHART, SUB = "charts/otel-collector-daemonset", "opentelemetry-collector."
CHILD = "tests/fixtures/collector-child-values.yaml"
ON = ["--set", SUB + "config.kyvernoQueue.enabled=true"]
NAME, METRIC = "kyverno-queue", "kyverno_updaterequest_total"
FAILS = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        FAILS.append(what)


def helm(root, *args):
    return subprocess.run(["helm", "template", "k", str(root / CHART), "-n", "krateo-system", *args], capture_output=True, text=True)


def render(root, *args):
    r = helm(root, *args)
    if r.returncode:
        raise SystemExit(f"FAIL helm template {' '.join(args)}: {r.stderr.strip()[-400:]}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def key(d):
    return d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"]


def config(docs):
    found = [d["data"]["relay"] for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {})]
    return yaml.safe_load(found[0])


def workload(docs):
    return next(d for d in docs if d["kind"] in ("DaemonSet", "Deployment"))


def findings(before, after, ns="kyverno", node=True):
    """What is not as it should be in `after`, the render with the switch on, compared with `before`, the one without."""
    out = []
    old, new = {key(d): d for d in before}, {key(d): d for d in after}
    gone, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
    if gone:
        out.append(f"objects are gone: {gone}")
    if [(k, n) for k, n, _ in added] != [("Role", ns), ("RoleBinding", ns)]:
        out.append(f"new objects are not one Role and one RoleBinding in {ns}: {added}")
    wl = workload(after)
    account = {"kind": "ServiceAccount", "name": wl["spec"]["template"]["spec"]["serviceAccountName"], "namespace": wl["metadata"]["namespace"]}
    for k in added:
        d = new[k]
        if k[0] in ("Role", "ClusterRole") and d.get("rules") != [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}]:
            out.append(f"the rules of {k} are {d.get('rules')}")
        if k[0] in ("RoleBinding", "ClusterRoleBinding"):
            if d.get("subjects") != [account]:
                out.append(f"{k} is for {d.get('subjects')}, the pods run as {account}")
            if d.get("roleRef") != {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": k[2]} or ("Role", ns, k[2]) not in new:
                out.append(f"{k} refers to {d.get('roleRef')}")
    changed = sorted(k for k in set(old) & set(new) if old[k] != new[k])
    if {k[0] for k in changed} != {"ConfigMap", wl["kind"]} or len(changed) != 2:   # the pods carry the checksum of their configuration
        out.append(f"other objects changed: {changed}")
    a, b = config(before), config(after)
    for part, name in ((lambda c: c["receivers"], f"prometheus/{NAME}"), (lambda c: c["processors"], f"filter/{NAME}"), (lambda c: c["service"]["pipelines"], f"metrics/{NAME}")):
        if set(part(b)) - set(part(a)) != {name}:
            out.append(f"the configuration gained {sorted(set(part(b)) - set(part(a)))}, want {name}")
    bare = copy.deepcopy(b)
    receiver, flt, pipe = bare["receivers"].pop(f"prometheus/{NAME}", {}), bare["processors"].pop(f"filter/{NAME}", {}), bare["service"]["pipelines"].pop(f"metrics/{NAME}", {})
    if bare != a:
        out.append("something else in the configuration changed")
    jobs = (receiver.get("config") or {}).get("scrape_configs") or [{}]
    job, sd = jobs[0], (jobs[0].get("kubernetes_sd_configs") or [{}])[0]
    selector = {"role": "pod", "label": "app.kubernetes.io/component=background-controller", **({"field": "spec.nodeName=${env:K8S_NODE_NAME}"} if node else {})}
    if len(jobs) != 1 or sd != {"role": "pod", "namespaces": {"names": [ns]}, "selectors": [selector]}:
        out.append(f"the job looks for its pods with {sd}")
    if (job.get("scrape_interval"), job.get("metrics_path")) != ("60s", "/metrics") or not any(r.get("target_label") == "__address__" and r.get("replacement", "").endswith(":8000") for r in job.get("relabel_configs", [])):
        out.append("the job does not read port 8000, /metrics, every 60 seconds")
    if job.get("metric_relabel_configs") != [{"source_labels": ["__name__"], "regex": METRIC, "action": "keep"}]:
        out.append("the job keeps more than its metric")
    if ((flt.get("metrics") or {}).get("metric")) != [f'name != "{METRIC}"']:
        out.append("the pipeline's filter is not the one metric")
    if pipe != {"receivers": [f"prometheus/{NAME}"], "processors": ["memory_limiter", f"filter/{NAME}"], "exporters": ["clickhouse/metrics"]}:
        out.append(f"the pipeline is {pipe}")
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    require_vendored(str(root / CHART))
    child = ["-f", str(root / CHILD)]

    plain = helm(root)
    check(plain.returncode == 0 and "kyverno" not in plain.stdout.lower(), "the default render names Kyverno nowhere")
    for label, args in (("enabled: false", ["--set", SUB + "config.kyvernoQueue.enabled=false"]), ("enabled: false and a namespace", ["--set", SUB + "config.kyvernoQueue.enabled=false", "--set", SUB + "config.kyvernoQueue.namespace=policies"])):
        check(helm(root, *args).stdout == plain.stdout, f"{label}: the same bytes")

    before, after = render(root), render(root, *ON)
    got = findings(before, after)
    check(not got, f"the node agent with the switch on: {got or 'as described'}")
    got = findings(render(root, *child), render(root, *child, *ON), node=False)
    check(not got, f"the child's Deployment: {got or 'as described'}")
    got = findings(before, render(root, *ON, "--set", SUB + "config.kyvernoQueue.namespace=policies"), ns="policies")
    check(not got, f"another namespace: {got or 'as described'}")
    audit = ["--set", "auditCollector.enabled=true"]
    extra = {key(d): d for d in render(root, *audit, *ON)}
    touched = sorted(k for k, d in extra.items() if "kyverno" in yaml.safe_dump(d))
    check(len(touched) == 3 and {k[0] for k in touched} == {"ConfigMap", "Role", "RoleBinding"} and not any("audit" in k[2] for k in touched), f"with the audit collector on, only the agent's configuration and the two objects name it ({touched})")

    for value in ("Kyverno", "a/b", "-a", "a" * 64):
        r = helm(root, *ON, "--set-string", SUB + f"config.kyvernoQueue.namespace={value}")
        check(r.returncode != 0 and "kyvernoQueue" in r.stderr, f"the namespace {value[:12]!r} is refused")
    r = helm(root, *ON, "--set", SUB + "config.kyvernoQueue.policies=true")
    check(r.returncode != 0 and "kyvernoQueue" in r.stderr, "an unknown key is refused")
    sandbox = ["-f", str(root / "tests/fixtures/collector-sandbox-values.yaml")]
    check(helm(root, *sandbox).returncode == 0, "control: the collector that only forwards renders")
    r = helm(root, *sandbox, *ON)
    check(r.returncode != 0 and "kyvernoQueue.enabled is true and krateoGateway.forwardOnly is true" in r.stderr, "with the switch on it is refused")

    def planted(label, change, want):
        docs = copy.deepcopy(after)
        change({d["kind"]: d for d in docs if NAME in d["metadata"]["name"]}, docs)
        got = findings(before, docs)
        check(any(want in g for g in got), f"planted: {label} is a finding ({got})")

    def edit_config(change):
        def run(_, docs):
            cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}))
            c = yaml.safe_load(cm["data"]["relay"])
            change(c)
            cm["data"]["relay"] = yaml.safe_dump(c)
        return run

    def job(c):
        return c["receivers"][f"prometheus/{NAME}"]["config"]["scrape_configs"][0]
    planted("a ClusterRole", lambda o, _: (o["Role"].update(kind="ClusterRole"), o["Role"]["metadata"].pop("namespace")), "new objects are not one Role")
    planted("a further verb", lambda o, _: o["Role"]["rules"][0]["verbs"].append("delete"), "the rules of")
    planted("a further resource", lambda o, _: o["Role"]["rules"][0]["resources"].append("secrets"), "the rules of")
    planted("a further rule", lambda o, _: o["Role"]["rules"].append({"apiGroups": ["kyverno.io"], "resources": ["updaterequests"], "verbs": ["list"]}), "the rules of")
    planted("any resource", lambda o, _: o["Role"]["rules"][0].update(resources=["*"]), "the rules of")
    planted("the Role in another namespace", lambda o, _: o["Role"]["metadata"].update(namespace="krateo-system"), "new objects are not one Role")
    planted("another account", lambda o, _: o["RoleBinding"]["subjects"][0].update(name="default"), "the pods run as")
    planted("every namespace in the job", edit_config(lambda c: job(c)["kubernetes_sd_configs"][0].pop("namespaces")), "looks for its pods")
    planted("every metric kept", edit_config(lambda c: job(c).pop("metric_relabel_configs")), "keeps more than its metric")
    planted("no filter in the pipeline", edit_config(lambda c: c["service"]["pipelines"][f"metrics/{NAME}"]["processors"].pop()), "the pipeline is")
    planted("another pipeline changed", edit_config(lambda c: c["service"]["pipelines"]["metrics"]["receivers"].append(f"prometheus/{NAME}")), "something else in the configuration")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
