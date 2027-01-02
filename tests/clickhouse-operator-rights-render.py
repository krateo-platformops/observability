#!/usr/bin/env python3
"""The ClickHouse operator has its rights in the namespaces it watches, and values that separate the two do not render (clickhouse-operator 0.1.8).

`helm template` is the only instrument here; that the operator works with these rights is held by tests/clickhouse-operator-rights-kind.py.

  1. Default values: no ClusterRole and no ClusterRoleBinding, one namespace in WATCH_NAMESPACE, the manager's Role and RoleBinding in it, no metrics page.
  2. A list of several namespaces: the same Role and RoleBinding in each, once, with upstream's own rules and the operator's ServiceAccount as the subject.
  3. All namespaces: a ClusterRole with the same rules, and no WATCH_NAMESPACE.
  4. The metrics page switched on adds its Service and the two ClusterRoles upstream gives it, and nothing else with a right outside the namespaces.
  5. Refused, each with a text that names the value to set: the release namespace not in the list, an empty list, a list with rights in all namespaces, WATCH_NAMESPACE set
     past the list. CONTROL: with the chart's own template taken out, each of these values renders, so it is that template that refuses them.
  6. Refused by the values schema: an item of the list that is no name of a namespace. CONTROL: without the schema it renders.

Run: python3 tests/clickhouse-operator-rights-render.py [repo-root]     Needs helm (HELM = another binary) and PyYAML. Exit 0 = passed.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import yaml
from vendored import require as require_vendored

HELM = os.environ.get("HELM", "helm")
NS, REL = "krateo-system", "clickhouse-operator"
WATCH, NAMESPACED = "operator.controller.watchNamespaces", "operator.rbac.namespaced"
FAILS = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILS.append(what)


def helm(chart, *sets, ns=NS):
    args = [HELM, "template", REL, str(chart), "-n", ns]
    for s in sets:
        args += ["--set-json", s]
    return subprocess.run(args, capture_output=True, text=True)


def render(chart, *sets, ns=NS):
    r = helm(chart, *sets, ns=ns)
    if r.returncode:
        raise SystemExit(f"FAIL helm template {sets} {ns}: {r.stderr[-800:]}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def of(docs, kind):
    return [d for d in docs if d["kind"] == kind]


def names(docs, kind):
    return sorted(d["metadata"]["name"] for d in of(docs, kind))


def manager(docs):
    d, = of(docs, "Deployment")
    c, = d["spec"]["template"]["spec"]["containers"]
    return d["spec"]["template"]["spec"]["serviceAccountName"], c["args"], {e["name"]: e.get("value") for e in c["env"]}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    chart = root / "charts/clickhouse-operator"
    require_vendored(str(chart))
    role, binding = f"{REL}-manager-role", f"{REL}-manager-rolebinding"

    docs = render(chart)
    account, args, env = manager(docs)
    rules = [d for d in of(docs, "Role") if d["metadata"]["name"] == role]
    check(not of(docs, "ClusterRole") and not of(docs, "ClusterRoleBinding"), "default: no ClusterRole and no ClusterRoleBinding")
    check(env.get("WATCH_NAMESPACE") == NS, f"default: the operator watches {env.get('WATCH_NAMESPACE')}")
    check([d["metadata"]["namespace"] for d in rules] == [NS] and len(rules[0]["rules"]) >= 8, f"default: one Role of the manager, in {NS}")
    check({d["metadata"].get("namespace") for d in docs if d["kind"] != "CustomResourceDefinition"} == {NS}, "default: every object but the two CRDs is in the release namespace")
    check("--metrics-bind-address=0" in args and not of(docs, "Service"), "default: no metrics page and no Service")
    want = rules[0]["rules"]

    docs = render(chart, f'{WATCH}=["second","{NS}","third","second"]')
    got = {d["metadata"]["namespace"]: d for d in of(docs, "Role") if d["metadata"]["name"] == role}
    bound = {d["metadata"]["namespace"]: d for d in of(docs, "RoleBinding") if d["metadata"]["name"] == binding}
    check(len([d for d in of(docs, "Role") if d["metadata"]["name"] == role]) == 3 and set(got) == {NS, "second", "third"} and all(d["rules"] == want for d in got.values()),
          f"several namespaces: the same Role once in each ({sorted(got)})")
    check(set(bound) == set(got) and all(d["subjects"] == [{"kind": "ServiceAccount", "name": account, "namespace": NS}] and d["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role}
                                         for d in bound.values()), f"several namespaces: bound to {account} of {NS} in each")
    check(set(manager(docs)[2]["WATCH_NAMESPACE"].split(",")) == set(got) and not of(docs, "ClusterRole"), "several namespaces: these are the ones it watches, and there is no ClusterRole")
    elsewhere = render(chart, f'{WATCH}=["databases"]', ns="databases")
    check({d["metadata"].get("namespace") for d in elsewhere if d["kind"] != "CustomResourceDefinition"} == {"databases"} and manager(elsewhere)[2]["WATCH_NAMESPACE"] == "databases",
          "a release in another namespace, with that one in the list")

    docs = render(chart, f"{NAMESPACED}=false", f"{WATCH}=[]")
    check([d["rules"] for d in of(docs, "ClusterRole")] == [want] and names(docs, "ClusterRoleBinding") == [binding] and "WATCH_NAMESPACE" not in manager(docs)[2],
          "all namespaces: one ClusterRole with the same rules, and no WATCH_NAMESPACE")

    docs = render(chart, "operator.metrics.enabled=true")
    review = {(g, r) for d in of(docs, "ClusterRole") for x in d["rules"] for g in x.get("apiGroups", []) for r in x.get("resources", [])}
    check(names(docs, "ClusterRole") == [f"{REL}-metrics-auth-role", f"{REL}-metrics-reader"] and names(docs, "ClusterRoleBinding") == [f"{REL}-metrics-auth-rolebinding"]
          and review == {("authentication.k8s.io", "tokenreviews"), ("authorization.k8s.io", "subjectaccessreviews")} and names(docs, "Service") == [f"{REL}-metrics-service"],
          f"the metrics page on: its Service and its two ClusterRoles ({sorted(review)})")

    refused = {
        "the release namespace is not in the list": ([], "another", ["watchNamespaces to [another]"]),
        "an empty list": ([f"{WATCH}=[]"], NS, [f"watchNamespaces to [{NS}]"]),
        "a list with rights in all namespaces": ([f"{NAMESPACED}=false"], NS, ["rbac.namespaced to true", "watchNamespaces to []"]),
        "WATCH_NAMESPACE past the list": (['operator.manager.envOverrides={"WATCH_NAMESPACE":"x"}'], NS, ["operator.controller.watchNamespaces"]),
    }
    with tempfile.TemporaryDirectory() as tmp:
        bare = pathlib.Path(tmp) / "clickhouse-operator"
        shutil.copytree(chart, bare)
        (bare / "templates/operator-rights.yaml").unlink()
        for what, (sets, ns, texts) in refused.items():
            r = helm(chart, *sets, ns=ns)
            check(r.returncode != 0 and all(t in r.stderr for t in texts), f"refused: {what} {'' if r.returncode else 'RENDERED'} {json.dumps(r.stderr[-300:]) if r.returncode and not all(t in r.stderr for t in texts) else ''}")
            check(helm(bare, *sets, ns=ns).returncode == 0, f"CONTROL without the chart's template it renders: {what}")
        (bare / "values.schema.json").unlink()
        for item in ("", " databases", "a,b", "Databases", "x" * 64):
            sets = [f"{WATCH}={json.dumps([NS, item])}"]
            r = helm(chart, *sets)
            check(r.returncode != 0 and "watchNamespaces" in r.stderr, f"refused: {item!r} in the list")
            check(helm(bare, *sets).returncode == 0, f"CONTROL without the schema it renders: {item!r}")
    print("PASSED" if not FAILS else f"FAILED: {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
