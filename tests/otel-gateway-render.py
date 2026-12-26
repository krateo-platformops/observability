#!/usr/bin/env python3
"""otel-collector-gateway's rendered shape: the trust boundary in order, metrics only, the contracts, by `helm template` only.

  1. one pipeline for the tenants' metrics, metrics (plus the collector's own three metrics/self-*, fed by a loopback receiver); receivers otlp for senders (4317 gRPC, 4318 HTTP); exporter clickhouse with
     create_schema false and the gateway-writer Secret as its login; no jaeger, zipkin, prometheus receiver, no logs or
     traces pipeline;
  2. processor ORDER: memory_limiter, transform/untrust, k8sattributes, transform/tenant, filter/drop-unattributed,
     transform/allowlist, batch. The untrust step before k8sattributes is the point: k8sattributes does not overwrite;
  3. the untrust step deletes krateo.tenant, krateo.org, krateo.blueprint, k8s.* and krateo.gw.*, and keeps krateo.sandbox.run_id;
  4. k8sattributes: pod association by connection only; extracts the namespace, the annotations krateo.io/tenant-username
     and krateo.io/blueprint and the labels krateo.io/tenant-user and krateo.io/sandbox-run-id, all from the namespace; not krateo.io/tenant;
  5. the tenant is set from the label, then from the annotation (so the annotation wins); krateo.blueprint is set from the
     annotation only where the namespace carries the run-id label (the statement's guard is held, so a production namespace stamps nothing);
  6. the drop conditions: unresolved namespace, no tenant, a run id that differs from the namespace's, a sandbox namespace
     (run-id label) with no or an empty blueprint annotation, unsupported types;
  7. the allow-lists are the documented ones and delete the helper keys;
  8. Service krateo-otel-gateway with ports 4317 and 4318 in the release namespace; the ClusterRole is pods and namespaces,
     get/list/watch, nothing else; the NetworkPolicy admits 4317 and 4318 from exactly the three default peers: the two
     vcluster child collector peers and the same-cluster sandbox collector (name opentelemetry-collector, instance
     sandbox-collector, in a namespace with the run-id label);
  9. a changed label key in values reaches the config (the keys are values), and networkPolicy.enabled=false renders no policy.
Controls: the order check fails on a pipeline with the two steps swapped (a mutation of the parsed config), and the
cluster-role check fails on a rule that adds secrets.

Run: python3 tests/otel-gateway-render.py [repo-root]   (needs helm and PyYAML; the chart's subchart is vendored under charts/, nothing is downloaded)
"""
import copy
import pathlib
import re
import subprocess
import sys

import yaml
from vendored import require as require_vendored

CHART = "charts/otel-collector-gateway"
ORDER = ["memory_limiter", "transform/untrust", "k8sattributes", "transform/tenant", "filter/drop-unattributed",
         "transform/allowlist", "batch"]
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)
    return ok


def render(root, *args):
    require_vendored(str(root / CHART))
    r = subprocess.run(["helm", "template", "gw", str(root / CHART), "-n", "krateo-system", *args], capture_output=True, text=True)
    if r.returncode:
        print(r.stderr[-400:])
        return None
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def relay(docs):
    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    return yaml.safe_load(cm["data"]["relay"])


def order_ok(cfg):
    return cfg["service"]["pipelines"]["metrics"]["processors"] == ORDER


def credential_in(cm):
    """True when the rendered ConfigMap carries a credential: a password/username key anywhere in the collector
    config, or userinfo (user:secret@) in any URL-shaped value."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower() in ("password", "username", "passwd", "token", "secret"):
                    found.append(k)
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str) and re.search(r"://[^/\s:@]+:[^/\s@]+@", o):
            found.append(o)

    for v in (cm.get("data") or {}).values():
        try:
            walk(yaml.safe_load(v))
        except yaml.YAMLError:
            found.append("unparseable")
    return bool(found)


def rules_ok(role):
    return role["rules"] == [{"apiGroups": [""], "resources": ["pods", "namespaces"], "verbs": ["get", "list", "watch"]}]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    docs = render(root)
    if not check(docs is not None, "the chart renders"):
        return 1
    cfg = relay(docs)
    pipes = cfg["service"]["pipelines"]
    own = {"metrics/self-audit", "metrics/self-loss", "metrics/self-queue"}
    check(set(pipes) == {"metrics"} | own, f"one pipeline for the tenants' metrics, plus the collector's own three metrics/self-* ({list(pipes)})")
    check(set(cfg["receivers"]) == {"otlp", "otlp/self"} and set(cfg["receivers"]["otlp"]["protocols"]) == {"grpc", "http"},
          "receivers: otlp (grpc and http) for the senders, and otlp/self for the collector's own statistics")
    check(cfg["receivers"]["otlp/self"]["protocols"] == {"grpc": {"endpoint": "127.0.0.1:4327"}},
          "otlp/self listens on loopback only, so no sender can reach it")
    check(all(pipes[p]["receivers"] == ["otlp/self"] and pipes[p]["exporters"] == ["clickhouse"] for p in own),
          "the self pipelines take only otlp/self and write only to clickhouse")
    check("otlp/self" not in pipes["metrics"]["receivers"], "the tenants' pipeline does not take the collector's own receiver")
    check(pipes["metrics"]["receivers"] == ["otlp"] and pipes["metrics"]["exporters"] == ["clickhouse"], "metrics: otlp in, clickhouse out")
    ex = cfg["exporters"]["clickhouse"]
    check(ex["create_schema"] is False and ex["database"] == "default", "clickhouse exporter: create_schema false, database default")
    check(ex["sending_queue"].get("batch") == {"enabled": False} and "batch" in pipes["metrics"]["processors"],
          "clickhouse exporter: it forms no batches of its own, and says so; the batch processor in front does")
    dep = next(d for d in docs if d["kind"] == "Deployment")
    env = {e["name"]: e for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    check(all(env[n]["valueFrom"]["secretKeyRef"]["name"] == "gateway-writer" for n in ("CH_USERNAME", "CH_PASSWORD")),
          "the exporter's login comes from Secret gateway-writer")
    # No credential in the ConfigMap, literal or by reference: the login is assembled in the pod from the Secret.
    names = list(env)
    check(ex["endpoint"] == "${env:CH_ENDPOINT}" and "username" not in ex and "password" not in ex,
          "clickhouse exporter: endpoint is the CH_ENDPOINT reference, no username or password key")
    check(env["CH_ENDPOINT"]["value"].startswith("tcp://$(CH_USERNAME):$(CH_PASSWORD)@")
          and names.index("CH_ENDPOINT") > max(names.index("CH_USERNAME"), names.index("CH_PASSWORD")),
          "CH_ENDPOINT is built from the two Secret values and listed after them (Kubernetes expands only earlier entries)")
    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    check(not credential_in(cm), "the ConfigMap holds no password or username key and no literal credential")
    leaky = copy.deepcopy(cm)
    leaky["data"]["relay"] += "\n  password: hunter2\n"
    check(credential_in(leaky), "CONTROL: the ConfigMap check fails on a rendered password key")
    leaky = copy.deepcopy(cm)
    leaky["data"]["relay"] = leaky["data"]["relay"].replace("${env:CH_ENDPOINT}", "tcp://gw:s3cret@ch:9000")
    check(credential_in(leaky), "CONTROL: the ConfigMap check fails on a credential inside the endpoint")
    check(dep["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"], "the Deployment has its own memory limit")

    print("== order and content of the trust boundary")
    check(order_ok(cfg), f"processors in order {ORDER}")
    mutated = copy.deepcopy(cfg)
    p = mutated["service"]["pipelines"]["metrics"]["processors"]
    p[1], p[2] = p[2], p[1]
    check(not order_ok(mutated), "CONTROL: the order check fails when k8sattributes runs before the untrust step")
    untrust = "\n".join(cfg["processors"]["transform/untrust"]["metric_statements"][0]["statements"])
    check(all(k in untrust for k in ('"krateo.tenant"', '"krateo.org"', '"krateo.blueprint"', '^k8s\\\\.', '^krateo\\\\.gw\\\\.')) and "run_id" not in untrust,
          "untrust deletes krateo.tenant, krateo.org, krateo.blueprint, k8s.* and krateo.gw.*, and leaves krateo.sandbox.run_id")
    k8s = cfg["processors"]["k8sattributes"]
    check(k8s["pod_association"] == [{"sources": [{"from": "connection"}]}], "pod association is by connection only")
    ann = {(a["key"], a["from"]) for a in k8s["extract"]["annotations"]}
    lab = {(a["key"], a["from"]) for a in k8s["extract"]["labels"]}
    check(ann == {("krateo.io/tenant-username", "namespace"), ("krateo.io/blueprint", "namespace")}, f"annotation extracted from the namespace: {sorted(ann)}")
    check(lab == {("krateo.io/tenant-user", "namespace"), ("krateo.io/sandbox-run-id", "namespace")}, f"labels extracted from the namespace: {sorted(lab)}")
    check(k8s["extract"]["metadata"] == ["k8s.namespace.name"] and "krateo.io/tenant" not in {a["key"] for a in k8s["extract"]["labels"]},
          "extracts the namespace name, and never the boolean marker krateo.io/tenant")
    st = cfg["processors"]["transform/tenant"]["metric_statements"][0]["statements"]
    check(len(st) == 3 and "tenant_user" in st[0] and "tenant_username" in st[1], "tenant: label first, annotation second (annotation wins)")
    check("krateo.blueprint" in st[2] and "ns_blueprint" in st[2] and 'attributes["krateo.gw.ns_run_id"] != nil' in st[2]
          and 'attributes["krateo.gw.ns_blueprint"] != ""' in st[2],
          "blueprint: set from the annotation only where the namespace has the run-id label, and not from an empty annotation")
    check("krateo.blueprint" in st[2] and not any("krateo.blueprint" in x for x in st[:2]), "the blueprint statement is its own, after the two tenant ones")
    k8s_ann = {a["key"]: a["tag_name"] for a in k8s["extract"]["annotations"]}
    check(k8s_ann.get("krateo.io/blueprint") == "krateo.gw.ns_blueprint", "the blueprint annotation lands in the helper attribute the statement reads")
    drops = cfg["processors"]["filter/drop-unattributed"]["metrics"]["metric"]
    check(any('k8s.namespace.name"] == nil' in c for c in drops) and any('krateo.tenant"] == nil' in c for c in drops)
          and any("ns_run_id" in c and "run_id" in c for c in drops) and any("EXPONENTIAL_HISTOGRAM" in c for c in drops),
          "drops: unresolved namespace, no tenant, a run id that differs from the namespace's, exponential histogram and summary")
    bp_drop = [c for c in drops if "ns_blueprint" in c]
    check(len(bp_drop) == 1 and 'ns_run_id"] != nil' in bp_drop[0] and 'ns_blueprint"] == nil' in bp_drop[0] and 'ns_blueprint"] == ""' in bp_drop[0],
          "drops: a sandbox namespace (run-id label) with no or an empty blueprint annotation")
    check(cfg["processors"]["filter/drop-unattributed"]["error_mode"] == "propagate", "the filter fails closed (error_mode propagate)")
    al = cfg["processors"]["transform/allowlist"]["metric_statements"]
    res = "\n".join(al[0]["statements"]).replace("\\", "")  # the regexes escape their dots
    dp = "\n".join(al[1]["statements"]).replace("\\", "")
    check(al[0]["context"] == "resource" and al[1]["context"] == "datapoint" and "krateo.gw" in res and "keep_matching_keys" in res and "keep_matching_keys" in dp,
          "the allow-lists keep resource and datapoint keys and delete the helpers")
    check(all(k in dp for k in ("krateo.usage.kind", "krateo.resource.id", "krateo.usage.dim", "krateo.health")), "datapoint list is design 1.1's")
    check(all(k in res for k in ("service", "krateo.sandbox.run_id", "krateo.usage.interval", "krateo.tenant", "krateo.blueprint")), "resource list holds the documented keys")

    print("== objects")
    svc = next(d for d in docs if d["kind"] == "Service")
    check(svc["metadata"]["name"] == "krateo-otel-gateway" and svc["metadata"]["namespace"] == "krateo-system"
          and sorted(p["port"] for p in svc["spec"]["ports"]) == [4317, 4318], "Service krateo-otel-gateway, krateo-system, 4317 and 4318")
    pod_labels = dep["spec"]["template"]["metadata"]["labels"]
    check(pod_labels.get("app.kubernetes.io/component") == "krateo-otel-gateway",
          f"the pod template carries the fixed label app.kubernetes.io/component=krateo-otel-gateway ({pod_labels.get('app.kubernetes.io/component')!r})")
    sel = svc["spec"]["selector"]
    check(sel == {"app.kubernetes.io/name": "opentelemetry-collector", "app.kubernetes.io/instance": "gw", "component": "standalone-collector"},
          f"the Service selector is unchanged: name, instance and component=standalone-collector, not the new label ({sel})")
    check(dep["spec"]["selector"]["matchLabels"] == sel, "the Deployment selector equals the Service selector (the label is not in it)")
    role = next(d for d in docs if d["kind"] == "ClusterRole")
    check(rules_ok(role), "the ClusterRole is get/list/watch on pods and namespaces only")
    bad = copy.deepcopy(role)
    bad["rules"].append({"apiGroups": [""], "resources": ["secrets"], "verbs": ["get"]})
    check(not rules_ok(bad), "CONTROL: the role check fails when a rule for secrets is added")
    np = next(d for d in docs if d["kind"] == "NetworkPolicy")
    peers = np["spec"]["ingress"][0]["from"]
    check(np["spec"]["policyTypes"] == ["Ingress"] and [p["port"] for p in np["spec"]["ingress"][0]["ports"]] == [4317, 4318] and len(peers) == 3,
          "NetworkPolicy: ingress only, 4317 and 4318, three peers")
    vc, sbx = peers[:2], peers[2]
    pod = {p["podSelector"]["matchLabels"]["app.kubernetes.io/instance"] for p in vc}
    exists = all(p["podSelector"]["matchExpressions"] == [{"key": "vcluster.loft.sh/managed-by", "operator": "Exists"}] for p in vc)
    check(pod == {"otel-collector-daemonset"} and exists, "the vcluster peers select pods by instance otel-collector-daemonset AND vcluster.loft.sh/managed-by Exists")
    check(all(p["podSelector"]["matchLabels"].get("vcluster.loft.sh/namespace") == "krateo-system" for p in vc),
          "both vcluster peers also require vcluster.loft.sh/namespace=krateo-system (written by the syncer after the tenant's labels)")

    def admits(peer, labels):
        sel = peer["podSelector"]
        return all(labels.get(k) == v for k, v in sel["matchLabels"].items()) and all(
            (e["key"] in labels) == (e["operator"] == "Exists") for e in sel.get("matchExpressions", []))
    legit = {"app.kubernetes.io/instance": "otel-collector-daemonset", "vcluster.loft.sh/managed-by": "tenant-a", "vcluster.loft.sh/namespace": "krateo-system"}
    forged = {**legit, "vcluster.loft.sh/namespace": "workloads"}  # a tenant pod in another child namespace that copied the instance label
    unlabelled = {k: v for k, v in legit.items() if k != "vcluster.loft.sh/namespace"}
    check(any(admits(p, legit) for p in vc), "a child collector pod (instance label, managed-by, namespace krateo-system) is admitted")
    check(not any(admits(p, forged) for p in vc), "a pod that copied the instance label in another child namespace is refused")
    check(not any(admits(p, unlabelled) for p in vc), "a pod with the instance label and managed-by but no vcluster.loft.sh/namespace is refused")
    check(sbx == {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "opentelemetry-collector", "app.kubernetes.io/instance": "sandbox-collector"}},
                  "namespaceSelector": {"matchExpressions": [{"key": "krateo.io/sandbox-run-id", "operator": "Exists"}]}},
          "the third peer: pods name opentelemetry-collector AND instance sandbox-collector, in a namespace with krateo.io/sandbox-run-id present")
    ns = [p["namespaceSelector"] for p in vc]
    check({"matchLabels": {"krateo.io/tenant": "true"}} in ns and {"matchExpressions": [{"key": "krateo.io/sandbox-run-id", "operator": "Exists"}]} in ns,
          "namespaces: krateo.io/tenant=true OR krateo.io/sandbox-run-id present")

    print("== values reach the config")
    docs2 = render(root, "--set", "opentelemetry-collector.config.processors.k8sattributes.extract.annotations[0].key=example.org/tenant",
                "--set", "networkPolicy.enabled=false")
    check(docs2 is not None and relay(docs2)["processors"]["k8sattributes"]["extract"]["annotations"][0]["key"] == "example.org/tenant",
          "a changed annotation key in values is in the config")
    check(docs2 is not None and not [d for d in docs2 if d["kind"] == "NetworkPolicy"], "networkPolicy.enabled=false renders no NetworkPolicy")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
