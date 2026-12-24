#!/usr/bin/env python3
"""otel-collector-daemonset's tenantShipper preset renders what it promises, and refuses what it must.

The platform's per-child log shipper (0.1.41, named from tenantShipper.name since 0.1.43): three objects in the release namespace, two hostPaths,
one glob, one INSERT-only ClickHouse user. `helm template` is the only instrument here (no cluster,
no image); tests/tenant-shipper-docker.py runs the rendered config in the pinned collector image.

Checked:
  1. The default render, the render with auditCollector on and the child-mode render are byte for
     byte the render of the base revision (BASE_REF, default origin/main): nothing the preset adds
     reaches an existing install. The one exception is a change this revision declares (INTENDED_ADDED:
     the exact lines it may add and remove). Skipped, loudly, when the base IS this revision (a push to main).
  2. namespaceOverride reaches EVERY namespaced object, found by walking the render and not by a list
     of names, so a template added later cannot be forgotten: with the shipper on (exactly the three
     objects, nothing cluster-scoped), and with the node agent on, auditCollector on and both
     overrides set (the subchart's objects, <release>-local, the four audit objects, and the
     ClusterRoleBinding's subject). A control: with no override the same walk sees the release
     namespace, so the walk can tell the two apart.
  3. The schema declares every value the platform sets, and none is inert: an umbrella chart takes
     this chart as a file:// dependency, sets the five values and the two constants nested under the
     dependency's name exactly as selfservice does, and each of the five, changed alone, changes the
     render. A typo in any of them is refused.
  4. The collector config: one filelog glob built from tenantNamespace, exactly two annotations
     extracted, no labels, no key_regex, no host receivers, one logs pipeline, the clickhouse exporter
     as chlog-writer with create_schema false, a persistent bounded sending queue, and the agent's own
     operators, transform statements, batch and memory_limiter reused unchanged (compared with the
     node agent's rendered config, not with a copy of it here).
  5. The pod: exactly two hostPath volumes, no hostPort, hostNetwork, hostPID or hostIPC, no volume at
     /, /var/lib/docker/containers or /var/lib/otelcol, the agent's container securityContext, no
     ClusterRole, Role, Service or Secret. Two children and two compositionIds of one child give
     different checkpoint paths.
  6. Refusal fixtures: each must fail the render, naming what to fix.
  7. With --helm4 BINARY: the shipper render is the same object for object under Helm 4.

Run: [HELM=<helm 3 binary>] [BASE_REF=origin/main] python3 tests/tenant-shipper-render.py [repo-root] [--helm4 BINARY]
Needs helm, git and PyYAML; the chart's subchart is vendored under charts/. Exit 0 = every check passed.
"""
import copy
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

import vendored

CHART = "charts/otel-collector-daemonset"
CHILD = "tests/fixtures/collector-child-values.yaml"
BASE_REF = os.environ.get("BASE_REF", "origin/main")
HELM = os.environ.get("HELM", "helm")  # the Helm 3 binary
NS = "krateo-system"
LOGS_NS = "krateo-tenant-logs"
# The shipper's name is an input (tenantShipper.name), the composition's name; the platform passes at most 39
# characters and the render accepts 48. The Helm release is named by core-provider <composition>-<8 random characters>
# and nothing in the render may depend on it.
NAME = "tenant-ada-3f9a1c2b4d"
SHIP = f"{NAME}-log-shipper"
RELEASE = "tenant-ada-3f9a1c2b4d-q7x2k9ma"
NAME48 = "x" * 34 + "-ca-" + "0123456789"
assert len(NAME48) == 48 and RELEASE not in SHIP and NAME != RELEASE
CLUSTER_SCOPED = {"ClusterRole", "ClusterRoleBinding", "Namespace", "PersistentVolume", "StorageClass",
                  "CustomResourceDefinition", "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration",
                  "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "PriorityClass"}
POD_SPEC = {"Pod": ("spec",), "Deployment": ("spec", "template", "spec"), "DaemonSet": ("spec", "template", "spec"),
            "StatefulSet": ("spec", "template", "spec"), "Job": ("spec", "template", "spec")}
SHIPPER = {
    "hostAgent": {"enabled": False},
    "global": {"compositionId": "0a1b2c3d-1111-2222-3333-444455556666"},
    "tenantShipper": {"enabled": True, "name": NAME, "tenantNamespace": "tenant-ada", "childName": "ada",
                      "endpoint": "ada-clickhouse.tenant-ada.svc:9000", "secretName": "ada-chlog-writer"},
}
# The allowlist of resource keys that leave the node, and the annotations read; the render must say so.
ANNOTATIONS = {"vcluster.loft.sh/object-name", "vcluster.loft.sh/object-namespace"}  # always overwritten by the syncer; name/namespace are filled only when empty, so a tenant can set them

failures = []
counts = {"objects walked": 0, "refusals": 0, "mutations": 0}


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)
    return ok


def merge(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def drop(values, dotted):
    v = copy.deepcopy(values)
    node = v
    *path, last = dotted.split(".")
    for p in path:
        node = node[p]
    del node[last]
    return v


class Chart:
    def __init__(self, path, release="ds"):
        self.path, self.release = path, release

    def render(self, values=None, sets=(), helm=None, files=(), release=None, namespace=None):
        """A values dict with a tenantShipper key is the platform's install: the release is in krateo-tenant-logs."""
        tmp = None
        shipper = "tenantShipper" in (values or {})
        args = [helm or HELM, "template", release or (RELEASE if shipper else self.release), str(self.path), "-n",
                namespace or (LOGS_NS if shipper else NS)]
        if values is not None:
            tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
            yaml.safe_dump(values, tmp)
            tmp.close()
            args += ["-f", tmp.name]
        for f in files:
            args += ["-f", str(f)]
        for s in sets:
            args += ["--set", s]
        try:
            return subprocess.run(args, capture_output=True, text=True)
        finally:
            if tmp:
                os.unlink(tmp.name)


def docs_of(r):
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def kinds(docs):
    return sorted((d["kind"], d["metadata"]["name"]) for d in docs)


def pod_specs(docs):
    out = []
    for d in docs:
        node = d
        for key in POD_SPEC.get(d["kind"], ()):
            node = (node or {}).get(key)
        if POD_SPEC.get(d["kind"]) and node:
            out.append((f"{d['kind']}/{d['metadata']['name']}", node))
    return out


def relay_of(docs, name):
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == name)
    return yaml.safe_load(cm["data"]["relay"]), cm["data"]["relay"]


# --- 1: nothing existing moves --------------------------------------------------------------------

def base_chart(root, tmp):
    """The chart as BASE_REF has it, with this checkout's vendored subchart copied in when it pins the same version (else the check fails, nothing is downloaded)."""
    sha = subprocess.run(["git", "-C", str(root), "rev-parse", BASE_REF], capture_output=True, text=True)
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    if sha.returncode:
        check(False, f"base revision {BASE_REF} is not available ({sha.stderr.strip()[:120]}); fetch it, or set BASE_REF")
        return None
    if sha.stdout == head.stdout:
        print(f"SKIP  the base revision {BASE_REF} is this revision ({sha.stdout.strip()[:10]}): the identity check would compare a render with itself")
        return None
    dest = pathlib.Path(tmp) / "base"
    dest.mkdir()
    arch = subprocess.run(["git", "-C", str(root), "archive", sha.stdout.strip(), CHART], capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=arch.stdout, check=True)
    vendored.seed_old(dest / CHART, root / CHART)
    print(f"      base = {BASE_REF} {sha.stdout.strip()[:10]}, this = {head.stdout.strip()[:10]}")
    return Chart(dest / CHART)


def without_metrics_exporter(text):
    """The render as objects, minus the ONE intended difference of 0.1.47 against a base that predates it: the metrics
    pipelines' own exporter instance clickhouse/metrics (the pipelines go back to `clickhouse`, the instance is dropped) and
    the config checksum that changes with it. Nothing else is touched, so any other difference still shows."""
    out = []
    for d in yaml.safe_load_all(text):
        if not d:
            continue
        if d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            relay = yaml.safe_load(d["data"]["relay"])
            relay["exporters"].pop("clickhouse/metrics", None)
            for p in relay["service"]["pipelines"].values():
                p["exporters"] = ["clickhouse" if e == "clickhouse/metrics" else e for e in p["exporters"]]
            d["data"]["relay"] = relay
        ann = (((d.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations")
        if ann:
            ann.pop("checksum/config", None)
        out.append(d)
    return out


def without_pushed_identity(text, undo=True):
    """The render as objects, minus the intended difference of 0.1.53's pushed-identity change (the three identity transforms,
    the metrics / metrics/otlp split) and the config checksums that follow from it. Nothing else is touched."""
    from export_senders_lib import undo_pushed_identity
    out = []
    for d in yaml.safe_load_all(text):
        if not d:
            continue
        if d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            relay = yaml.safe_load(d["data"]["relay"])
            d["data"]["relay"] = undo_pushed_identity(relay) if undo else relay
        ann = (((d.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations")
        if ann:
            ann.pop("checksum/config", None)
        out.append(d)
    return out


# The render changes this revision INTENDS against its base, declared here and nowhere else. INTENDED_ADDED / INTENDED_REMOVED are the exact
# multisets of lines the diff may ADD / REMOVE for a render; nothing else may differ. An entry is the declaration of one change, not a switch:
# once the base has the change the diff is empty and the entry is dead text to delete (the 0.1.55 and 0.1.56 entries are gone for that
# reason). Declared now (0.1.57): the pod templates' annotation checksum/clickhouse-credentials, the fingerprint of the Secret behind the ClickHouse login
# ("unset" in a render with no cluster to ask): one line per pod template that reads the login (the node agent or the child's Deployment, and the audit
# collector when it is on; the tenant shipper reads its own Secret and carries none). The other 0.1.57 change (credentials in URLs masked by the `transform`
# statements) is undone in the new render by without_url_masking below, and the config checksums that follow from it are dropped with it.
# (the render is compared as sorted YAML, so a template's empty `annotations: {}` becomes `annotations:` plus the one line)
FP_ADD = []  # 0.1.57's checksum/clickhouse-credentials annotation is in the base now
FP_DEL = []
# 0.1.64 (collectors start without ClickHouse): per ClickHouse exporter create_schema false, no ttl, retry 6 h, a blocking byte queue; the memory limiter's
# check_interval 1s; and the processor transform/event-name with its place in the pipelines that write otel_logs. Read from the diff, dead text once the base has it.
_NS = {'auditCollector on': {'added': ['        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 41943040',
                                 '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 16777216',
                                 '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 25165824',
                                 '          sizer: bytes', '        check_interval: 1s', '      transform/event-name:', '        error_mode: ignore',
                                 '        log_statements:', '        - conditions:', '          - event_name != ""',
                                 '          - attributes["event.name"] == nil', '          context: log', '          statements:',
                                 '          - set(attributes["event.name"], event_name)', '          - transform/event-name',
                                 '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 41943040',
                                 '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 16777216',
                                 '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                                 '          block_on_overflow: true', '          enabled: true', '          queue_size: 25165824',
                                 '          sizer: bytes', '        check_interval: 1s', '      transform/event-name:', '        error_mode: ignore',
                                 '        log_statements:', '        - conditions:', '          - event_name != ""',
                                 '          - attributes["event.name"] == nil', '          context: log', '          statements:',
                                 '          - set(attributes["event.name"], event_name)', '          max_elapsed_time: 0',
                                 '          - transform/event-name', '          - transform/event-name'],
                       'removed': ['        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 168h',
                                   '        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 17568h',
                                   '        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 168h',
                                   '        check_interval: 5s', '        create_schema: true', '          max_elapsed_time: 300s',
                                   '        ttl: 168h', '        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 17568h',
                                   '        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 168h',
                                   '        check_interval: 5s']},
 'child mode': {'added': ['        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                          '          block_on_overflow: true', '          enabled: true', '          queue_size: 41943040', '          sizer: bytes',
                          '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                          '          block_on_overflow: true', '          enabled: true', '          queue_size: 16777216', '          sizer: bytes',
                          '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                          '          block_on_overflow: true', '          enabled: true', '          queue_size: 25165824', '          sizer: bytes',
                          '        check_interval: 1s', '      transform/event-name:', '        error_mode: ignore', '        log_statements:',
                          '        - conditions:', '          - event_name != ""', '          - attributes["event.name"] == nil',
                          '          context: log', '          statements:', '          - set(attributes["event.name"], event_name)',
                          '          - transform/event-name', '          - transform/event-name'],
                'removed': ['        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 168h', '        create_schema: true',
                            '          max_elapsed_time: 300s', '        ttl: 17568h', '        create_schema: true',
                            '          max_elapsed_time: 300s', '        ttl: 168h', '        check_interval: 5s']},
 'default values': {'added': ['        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                              '          block_on_overflow: true', '          enabled: true', '          queue_size: 41943040',
                              '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                              '          block_on_overflow: true', '          enabled: true', '          queue_size: 16777216',
                              '          sizer: bytes', '        create_schema: false', '          max_elapsed_time: 6h', '        sending_queue:',
                              '          block_on_overflow: true', '          enabled: true', '          queue_size: 25165824',
                              '          sizer: bytes', '        check_interval: 1s', '      transform/event-name:', '        error_mode: ignore',
                              '        log_statements:', '        - conditions:', '          - event_name != ""',
                              '          - attributes["event.name"] == nil', '          context: log', '          statements:',
                              '          - set(attributes["event.name"], event_name)', '          max_elapsed_time: 0',
                              '          - transform/event-name', '          - transform/event-name'],
                    'removed': ['        create_schema: true', '          max_elapsed_time: 300s', '        ttl: 168h', '        create_schema: true',
                                '          max_elapsed_time: 300s', '        ttl: 17568h', '        create_schema: true',
                                '          max_elapsed_time: 300s', '        ttl: 168h', '        check_interval: 5s']}}
# 0.1.64 (the gateway audit projection): an a2a request with an EMPTY a2a.method is excluded like one with none. The condition's YAML-folded lines, once per
# collector config in the render (the node agent or the child's Deployment, and the audit collector when it is on). Dead text once the base has it.
A2A_ADD = ['            == "projected" and attributes["protocol"] == "a2a" and (attributes["a2a.method"]', '            == nil or attributes["a2a.method"] == "")']
A2A_DEL = ['            == "projected" and attributes["protocol"] == "a2a" and attributes["a2a.method"]', '            == nil']
INTENDED_ADDED = {"default values": FP_ADD + A2A_ADD + _NS["default values"]["added"], "auditCollector on": FP_ADD * 2 + A2A_ADD * 2 + _NS["auditCollector on"]["added"], "child mode": FP_ADD + A2A_ADD + _NS["child mode"]["added"]}
INTENDED_REMOVED = {"default values": FP_DEL + A2A_DEL + _NS["default values"]["removed"], "auditCollector on": FP_DEL * 2 + A2A_DEL * 2 + _NS["auditCollector on"]["removed"], "child mode": FP_DEL + A2A_DEL + _NS["child mode"]["removed"]}


def without_url_masking(text):
    """The render as objects, minus the statements of 0.1.57 that mask credentials in URLs (they write <REDACTED>; the gateway's server-span statements of 0.1.58 too), the controller's scrape job (0.1.58) and the config
    checksums that follow from them. Nothing else is touched, so any other difference still shows."""
    from export_senders_lib import undo_url_masking, undo_collector_statistics, undo_error_full, undo_address_form, undo_agent_content
    out = []
    for d in yaml.safe_load_all(text):
        if not d:
            continue
        if d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            d["data"]["relay"] = undo_agent_content(undo_address_form(undo_error_full(undo_collector_statistics(undo_url_masking(yaml.safe_load(d["data"]["relay"]))))))
        ann = (((d.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations")
        if ann:
            ann.pop("checksum/config", None)
        out.append(d)
    return out


def without_exporter_batching(text):
    from export_senders_lib import undo_exporter_batching
    out = []
    for d in yaml.safe_load_all(text):
        if not d:
            continue
        if d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            d["data"]["relay"] = undo_exporter_batching(yaml.safe_load(d["data"]["relay"]))
        ann = (((d.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations")
        if ann:
            ann.pop("checksum/config", None)
        out.append(d)
    return out


def test_identity(root, new, tmp):
    import difflib
    base = base_chart(root, tmp)
    if base is None:
        return
    for label, values, files in (("default values", None, ()),
                                 ("auditCollector on", {"auditCollector": {"enabled": True}}, ()),
                                 ("child mode", None, (root / CHILD,))):
        a, b = base.render(values, files=files), new.render(values, files=files)
        lines = len(a.stdout.splitlines())
        rendered = a.returncode == 0 and b.returncode == 0
        al, bl = a.stdout.replace(str(base.path), "X").splitlines(), b.stdout.replace(str(new.path), "X").splitlines()
        if rendered and "clickhouse/metrics" not in a.stdout and "clickhouse/metrics" in b.stdout:
            # The base predates the metrics exporter instance (0.1.47, this revision's own intended change): both
            # renders are compared with exactly that undone, so any other difference still shows.
            al = yaml.safe_dump_all(without_metrics_exporter(a.stdout.replace(str(base.path), "X")), sort_keys=True).splitlines()
            bl = yaml.safe_dump_all(without_metrics_exporter(b.stdout.replace(str(new.path), "X")), sort_keys=True).splitlines()
        if rendered and "transform/identity-claim" not in a.stdout and "transform/identity-claim" in b.stdout:
            # This revision's intended change (0.1.53, identity of pushed telemetry is the connection's), undone on the new side
            # only: the base lacks it. Any other difference still shows.
            al = yaml.safe_dump_all(without_pushed_identity(a.stdout.replace(str(base.path), "X"), undo=False), sort_keys=True).splitlines()
            bl = yaml.safe_dump_all(without_pushed_identity(b.stdout.replace(str(new.path), "X")), sort_keys=True).splitlines()
        if rendered and ("<REDACTED>" not in a.stdout and "<REDACTED>" in b.stdout or "agentgateway-controller" not in a.stdout and "agentgateway-controller" in b.stdout
                         or "raw_peer_address" not in a.stdout and "raw_peer_address" in b.stdout
                         or "transform/address-minimise" not in a.stdout and "transform/address-minimise" in b.stdout
                         or "otlp/self" not in a.stdout and "otlp/self" in b.stdout
                         or "error_full" not in a.stdout and "error_full" in b.stdout
                         or "transform/address-minimise" in a.stdout and "transform/address-minimise" in b.stdout and a.stdout != b.stdout):
            # This revision's intended change (0.1.57), undone on the new side only: the base lacks it. Any other difference still shows.
            al = yaml.safe_dump_all(without_url_masking(a.stdout.replace(str(base.path), "X")), sort_keys=True).splitlines()
            bl = yaml.safe_dump_all(without_url_masking(b.stdout.replace(str(new.path), "X")), sort_keys=True).splitlines()
        if rendered and "min_size: 1048576" not in a.stdout and "min_size: 1048576" in b.stdout:
            # This revision's intended change (0.1.64, the ClickHouse exporters batch and no batch processor stands in front of them), undone on both
            # sides through the one definition export_senders_lib.undo_exporter_batching; any other difference still shows.
            al = yaml.safe_dump_all(without_exporter_batching(a.stdout.replace(str(base.path), "X")), sort_keys=True).splitlines()
            bl = yaml.safe_dump_all(without_exporter_batching(b.stdout.replace(str(new.path), "X")), sort_keys=True).splitlines()
        diff = [l for l in difflib.unified_diff(al, bl, lineterm="", n=0) if not l.startswith(("---", "+++", "@@"))] if rendered else []
        # diff lines are "+text" / "-text"; the file headers were dropped above, so a real added "---" is "+---".
        added, removed = [l[1:] for l in diff if l[0] == "+"], [l[1:] for l in diff if l[0] == "-"]
        expected = INTENDED_ADDED.get(label, [])
        identical = rendered and not diff
        expected_removed = INTENDED_REMOVED.get(label, [])
        declared = rendered and sorted(removed) == sorted(expected_removed) and sorted(added) == sorted(expected) and bool(expected)
        if identical:
            check(lines > 100, f"{label}: the render is byte for byte the base revision's ({lines} lines; base rc={a.returncode}, new rc={b.returncode})")
        else:
            check(declared and lines > 100, f"{label}: the render is the base revision's with exactly the {len(expected)} declared added and {len(expected_removed)} declared removed lines "
                  f"({lines} base lines; added {len(added)}, removed {len(removed)}; base rc={a.returncode}, new rc={b.returncode})")
        if not (identical or declared) and rendered:
            for l in diff[:30]:
                print("      " + l)
            print(f"      unexpected added: {[l for l in added if l not in expected][:5]}; declared but missing: {[l for l in expected if l not in added][:5]}; removed not declared: {[l for l in removed if l not in expected_removed][:5]}; declared removed but missing: {[l for l in expected_removed if l not in removed][:5]}")
        if not rendered:
            print(f"      base: {a.stderr.strip()[:200]} / new: {b.stderr.strip()[:200]}")


# --- 2: namespaceOverride -------------------------------------------------------------------------

def namespaces(docs, want):
    """(object, namespace) of every namespaced object; the ClusterRoleBinding subjects are returned too."""
    wrong, seen = [], 0
    for d in docs:
        if d["kind"] in CLUSTER_SCOPED:
            for s in d.get("subjects") or []:
                if s.get("kind") == "ServiceAccount":
                    seen += 1
                    if s.get("namespace") != want:
                        wrong.append(f"{d['kind']}/{d['metadata']['name']} subject in {s.get('namespace')}")
            continue
        seen += 1
        ns = d["metadata"].get("namespace")
        if ns != want:
            wrong.append(f"{d['kind']}/{d['metadata']['name']} in {ns}")
    return seen, wrong


def test_namespaces(new):
    r = new.render(SHIPPER)
    docs = docs_of(r)
    check(r.returncode == 0, f"shipper: renders ({r.stderr.strip()[-160:] or 'ok'})")
    seen, wrong = namespaces(docs, LOGS_NS)
    counts["objects walked"] += seen
    check(kinds(docs) == [("ConfigMap", SHIP), ("DaemonSet", SHIP), ("ServiceAccount", SHIP)],
          f"shipper: exactly a ConfigMap, a DaemonSet and a ServiceAccount, all <name>-log-shipper ({kinds(docs)})")
    check(not wrong and seen == 3, f"shipper: all {seen} objects are in the release namespace {LOGS_NS}, with no namespaceOverride set ({wrong or 'none elsewhere'})")
    r = new.render(merge(SHIPPER, {"namespaceOverride": "elsewhere"}))
    seen2, wrong2 = namespaces(docs_of(r), "elsewhere")
    counts["objects walked"] += seen2
    check(r.returncode == 0 and seen2 == 3 and not wrong2, f"shipper: an optional namespaceOverride is honoured ({wrong2 or 'all 3 in elsewhere'})")
    check(not any(d["kind"] in CLUSTER_SCOPED for d in docs), "shipper: nothing cluster-scoped is rendered")

    every = {"auditCollector": {"enabled": True}, "namespaceOverride": "elsewhere",
             "opentelemetry-collector": {"namespaceOverride": "elsewhere"}}
    r = new.render(every)
    docs = docs_of(r)
    check(r.returncode == 0, f"node agent, auditCollector on, both overrides: renders ({r.stderr.strip()[-160:] or 'ok'})")
    seen, wrong = namespaces(docs, "elsewhere")
    counts["objects walked"] += seen
    names = {d["metadata"]["name"] for d in docs}
    check({"ds-local", "ds-audit"} <= names and any(d["kind"] == "DaemonSet" for d in docs) and any(d["kind"] == "ClusterRoleBinding" for d in docs),
          "node agent: the walk covers the DaemonSet, <release>-local, the audit objects and the ClusterRoleBinding")
    check(not wrong and seen >= 10, f"node agent: all {seen} namespaced objects and subjects are in the override ({wrong or 'none elsewhere'})")
    audit = [d for d in docs if d["metadata"]["name"] == "ds-audit"]
    check(sorted(d["kind"] for d in audit) == ["ConfigMap", "Deployment", "PodDisruptionBudget", "Service"],
          f"node agent: the four audit objects are in the walk ({sorted(d['kind'] for d in audit)})")
    # The control: without an override the walk finds the release namespace, so it can tell them apart.
    docs = docs_of(new.render({"auditCollector": {"enabled": True}}))
    seen, wrong = namespaces(docs, "elsewhere")
    check(seen >= 10 and len(wrong) == seen, f"CONTROL no override: the same walk finds {len(wrong)} of {seen} objects NOT in 'elsewhere'")
    check(all(d["metadata"].get("namespace") == NS for d in docs if d["kind"] not in CLUSTER_SCOPED),
          f"CONTROL no override: every namespaced object is in the release namespace {NS}")


# --- 3: the schema declares what the platform sets ------------------------------------------------

def test_umbrella(root, tmp):
    """selfservice's shape: this chart as a dependency, values nested under its name."""
    um = pathlib.Path(tmp) / "umbrella"
    (um / "templates").mkdir(parents=True)
    (um / "Chart.yaml").write_text(yaml.safe_dump({
        "apiVersion": "v2", "name": "umbrella", "version": "0.0.1",
        "dependencies": [{"name": "otel-collector-daemonset", "version": yaml.safe_load((root / CHART / "Chart.yaml").read_text())["version"],
                          "repository": f"file://{root / CHART}"}]}))
    r = subprocess.run([HELM, "dependency", "update", "--skip-refresh", str(um)], capture_output=True, text=True)
    if not check(r.returncode == 0, f"umbrella: the dependency resolves ({(r.stderr.strip() or r.stdout.strip())[-160:]})"):
        return
    chart = Chart(um, "umb")
    own = {k: v for k, v in SHIPPER.items() if k != "global"}
    values = {"global": SHIPPER["global"], "otel-collector-daemonset": own}
    base = chart.render(values)
    check(base.returncode == 0 and "-log-shipper" in base.stdout,
          f"umbrella: the platform's five values and two constants render the shipper ({base.stderr.strip()[-200:] or 'ok'})")
    if base.returncode:
        return
    def mutate(label, edits):
        v = copy.deepcopy(values)
        for dotted, new in edits.items():
            node = v["otel-collector-daemonset"]
            *path, last = dotted.split(".")
            for p in path:
                node = node[p]
            node[last] = new
        r = chart.render(v)
        counts["mutations"] += 1
        check(r.returncode == 0 and r.stdout != base.stdout, f"umbrella: changing {label} alone changes the render, so it is not inert"
              + ("" if r.returncode == 0 else f" (render failed: {r.stderr.strip()[-120:]})"))
    mutate("namespaceOverride", {"namespaceOverride": "krateo-tenant-logs-2"})
    mutate("tenantShipper.tenantNamespace (with the endpoint that names it)",
           {"tenantShipper.tenantNamespace": "tenant-bob", "tenantShipper.endpoint": "ada-clickhouse.tenant-bob.svc:9000"})
    mutate("tenantShipper.name", {"tenantShipper.name": "bob-4a5b6c7d8e"})
    mutate("tenantShipper.childName", {"tenantShipper.childName": "bob"})
    mutate("tenantShipper.endpoint", {"tenantShipper.endpoint": "ada-clickhouse.tenant-ada.svc:9001"})
    mutate("tenantShipper.secretName", {"tenantShipper.secretName": "other-secret"})
    r = chart.render({**values, "global": {"compositionId": "ffffffff-1111-2222-3333-444455556666"}})
    counts["mutations"] += 1
    check(r.returncode == 0 and r.stdout != base.stdout, "umbrella: changing global.compositionId alone changes the render")
    for label, edit in (("tenantShipper.endpont", ("tenantShipper", "endpont", "x:1")),
                        ("tenantShipper.enable", ("tenantShipper", "enable", True)),
                        ("hostAgent.enable", ("hostAgent", "enable", False)),
                        ("tenantShippr", (None, "tenantShippr", {"enabled": True}))):
        v = copy.deepcopy(values)
        node = v["otel-collector-daemonset"]
        if edit[0]:
            node = node[edit[0]]
        node[edit[1]] = edit[2]
        r = chart.render(v)
        check(r.returncode != 0 and edit[1] in r.stderr, f"umbrella: a typo ({label}) fails schema validation, naming it")


# --- 4 and 5: the config and the pod --------------------------------------------------------------

def test_config_and_pod(new, root):
    docs = docs_of(new.render(SHIPPER))
    cfg, raw = relay_of(docs, SHIP)
    flog = cfg["receivers"]["filelog"]
    check(list(cfg["receivers"]) == ["filelog"], f"config: filelog is the only receiver ({list(cfg['receivers'])})")
    check(flog["include"] == ["/var/log/pods/tenant-ada_*/*/*.log"], f"config: the one glob is built from tenantNamespace ({flog['include']})")
    check(flog.get("start_at") == "beginning" and flog.get("storage") == "file_storage" and flog.get("include_file_path") is True,
          "config: start_at beginning, checkpoints in file_storage, file path kept for the container parser")
    check("exclude" not in flog, "config: no exclude (the glob is the filter)")
    k8s = cfg["processors"]["k8sattributes/tenant"]
    ann = k8s["extract"]["annotations"]
    check({a["key"] for a in ann} == ANNOTATIONS and len(ann) == 2 and all(a.get("from") == "pod" for a in ann),
          f"config: exactly two annotations are extracted, by explicit key ({sorted(a['key'] for a in ann)})")
    check(not (set(k8s["extract"]) - {"metadata", "annotations"}) and k8s["extract"]["metadata"] == ["k8s.pod.name"],
          f"config: no labels, otel_annotations or other metadata are extracted ({sorted(k8s['extract'])})")
    check("key_regex" not in json.dumps(k8s) and k8s["filter"] == {"namespace": "tenant-ada"} and "node" not in k8s["filter"],
          "config: no key_regex; k8sattributes watches the one namespace")
    pipes = cfg["service"]["pipelines"]
    check(list(pipes) == ["logs"] and pipes["logs"]["receivers"] == ["filelog"] and pipes["logs"]["exporters"] == ["clickhouse"],
          f"config: one pipeline, logs, filelog to clickhouse ({list(pipes)})")
    check(pipes["logs"]["processors"] == ["memory_limiter", "k8sattributes/tenant", "filter/unmapped", "transform", "transform/address-minimise", "transform/tenant-names", "batch"],
          f"config: processors in order ({pipes['logs']['processors']})")
    check(not ({"hostmetrics", "kubeletstats", "otlp", "prometheus"} & set(cfg["receivers"])) and "connectors" not in cfg
          and set(cfg["service"]["extensions"]) == {"health_check", "file_storage"},
          "config: no hostmetrics, kubeletstats, otlp or prometheus receiver, no connector, two extensions")
    ch = cfg["exporters"]["clickhouse"]
    check(ch["create_schema"] is False and ch["username"] == "chlog-writer" and ch["logs_table_name"] == "otel_logs"
          and ch["database"] == "default" and ch["endpoint"] == "tcp://ada-clickhouse.tenant-ada.svc:9000"
          and ch["password"] == "${env:CH_PASSWORD}", "config: clickhouse as chlog-writer, create_schema false, otel_logs, tcp endpoint, password from the environment")
    q = ch["sending_queue"]
    check(q["enabled"] is True and q["storage"] == "file_storage" and q["queue_size"] == 100 and q["block_on_overflow"] is True,
          f"config: a persistent, bounded sending queue on file_storage that blocks the reader when full ({q})")
    check("tables" not in raw and not [k for k in ch if k.endswith("_table_name") and k != "logs_table_name"],
          "config: no traces or metrics table is named")
    check(cfg["extensions"]["file_storage"] == {"directory": "/var/lib/otelcol"}, "config: file_storage at /var/lib/otelcol")
    # Single source: the agent's own config, rendered, is the reference.
    agent = docs_of(Chart(new.path).render())
    acfg, _ = relay_of(agent, "ds-opentelemetry-collector-agent")
    check(flog["operators"] == acfg["receivers"]["filelog"]["operators"] and len(flog["operators"]) >= 8,
          f"config: the filelog operators are the node agent's own ({len(flog['operators'])} operators)")
    check(cfg["processors"]["transform"]["log_statements"] == acfg["processors"]["transform"]["log_statements"]
          and any("REDACTED-JWT" in s for g in cfg["processors"]["transform"]["log_statements"] for s in g["statements"]),
          "config: the transform log statements are the node agent's own, JWT redaction included")
    check(all(cfg["processors"][p] == acfg["processors"][p] for p in ("batch", "memory_limiter")),
          "config: batch and memory_limiter are the node agent's own")
    # The pod.
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    spec = ds["spec"]["template"]["spec"]
    hp = [(v["name"], v["hostPath"]["path"]) for v in spec["volumes"] if "hostPath" in v]
    check(sorted(p for _, p in hp) == sorted(["/var/log/pods", "/var/lib/otelcol-tenant/0a1b2c3d-1111-2222-3333-444455556666"]) and len(hp) == 2,
          f"pod: exactly two hostPath volumes ({[p for _, p in hp]})")
    for forbidden in ("/", "/var/lib/docker/containers", "/var/lib/otelcol"):
        check(forbidden not in [p for _, p in hp], f"pod: no hostPath volume at {forbidden}")
    ctr = spec["containers"][0]
    check(len(spec["containers"]) == 1 and not spec.get("initContainers"), "pod: one container, no init container")
    check(not any(p.get("hostPort") for p in ctr.get("ports") or []) and [p["containerPort"] for p in ctr["ports"]] == [13133],
          f"pod: no hostPort; the only port is 13133 ({ctr.get('ports')})")
    check(not any(spec.get(k) for k in ("hostNetwork", "hostPID", "hostIPC")), "pod: no hostNetwork, hostPID or hostIPC")
    sc = ctr["securityContext"]
    check(sc["readOnlyRootFilesystem"] is True and sc["capabilities"] == {"drop": ["ALL"]} and sc["allowPrivilegeEscalation"] is False
          and sc["runAsUser"] == 0 and not sc.get("privileged"), f"pod: the node agent's container securityContext ({sc})")
    mounts = {m["mountPath"]: m.get("readOnly", False) for m in ctr["volumeMounts"]}
    check(mounts == {"/conf": True, "/var/log/pods": True, "/var/lib/otelcol": False},
          f"pod: /var/log/pods is read only, the checkpoint directory is the one writable mount ({mounts})")
    env = {e["name"]: e for e in ctr["env"]}
    check(env["CH_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "ada-chlog-writer", "key": "password"} and "CH_USERNAME" not in env,
          "pod: the password is read from the named Secret's `password`; the user is not a variable")
    check(ctr["image"] == "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.158.0" and ctr["command"] == ["/otelcol-contrib"],
          f"pod: the stock contrib image at appVersion ({ctr['image']})")
    check(ds["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
          and spec["serviceAccountName"] == SHIP, "pod: checksum/config and its own ServiceAccount")
    labels = ds["spec"]["template"]["metadata"]["labels"]
    check(labels["app.kubernetes.io/name"] == "otel-collector-tenant-shipper" and labels["app.kubernetes.io/instance"] == NAME
          and labels["observability.krateo.io/tenant-namespace"] == "tenant-ada" and labels["observability.krateo.io/child-name"] == "ada", f"pod: the labels a NetworkPolicy relies on ({labels})")
    # Two children, and one child recreated.
    def ckpt(values, release=None):
        d = next(x for x in docs_of(new.render(values, release=release)) if x["kind"] == "DaemonSet")
        return [v["hostPath"]["path"] for v in d["spec"]["template"]["spec"]["volumes"] if v["name"] == "checkpoint"][0]
    other = merge(SHIPPER, {"global": {"compositionId": "bbbbbbbb-1111-2222-3333-444455556666"},
                            "tenantShipper": {"tenantNamespace": "tenant-bob", "childName": "bob", "endpoint": "bob-clickhouse.tenant-bob.svc:9000"}})
    again = merge(SHIPPER, {"global": {"compositionId": "ffffffff-1111-2222-3333-444455556666"}})
    paths = {ckpt(SHIPPER), ckpt(other, "tenant-bob-4a5b6c7d8e"), ckpt(again)}
    check(len(paths) == 3, f"pod: two children and one child with two compositionIds give three checkpoint paths, one per id ({sorted(paths)})")
    # Resources: the default, and an override within the schema.
    check(ctr["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "250m", "memory": "256Mi"}}
          and env["GOMEMLIMIT"]["value"] == "204MiB", "pod: default resources 50m/128Mi to 250m/256Mi and GOMEMLIMIT 204MiB")
    big = merge(SHIPPER, {"tenantShipper": {"resources": {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"cpu": "500m", "memory": "1Gi"}}}})
    d = next(x for x in docs_of(new.render(big)) if x["kind"] == "DaemonSet")
    c = d["spec"]["template"]["spec"]["containers"][0]
    check(c["resources"]["limits"]["memory"] == "1Gi" and {e["name"]: e for e in c["env"]}["GOMEMLIMIT"]["value"] == "819MiB",
          "pod: tenantShipper.resources overrides, and GOMEMLIMIT follows (819MiB of 1Gi)")
    # Nothing else, anywhere in the render.
    kinds_all = {d["kind"] for d in docs}
    check(not ({"ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding", "Service", "Secret", "NetworkPolicy", "ExternalSecret"} & kinds_all),
          f"render: no ClusterRole, Role, Service, Secret or NetworkPolicy ({sorted(kinds_all)})")
    text = new.render(SHIPPER).stdout
    check("hostPort" not in text, "render: the word hostPort appears nowhere")
    schema = json.load(open(new.path / "values.schema.json"))
    check('"default"' not in json.dumps(schema), "schema: no `default` keyword anywhere, so nothing is stamped into an existing instance")
    check(schema["properties"]["tenantShipper"]["additionalProperties"] is False and schema["properties"]["hostAgent"]["additionalProperties"] is False
          and schema["additionalProperties"] is False, "schema: top level, tenantShipper and hostAgent are closed")


# --- names: the longest release the platform makes, and two children with one name ----------------

DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
LABEL_VALUE = re.compile(r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$")


def label_values(d):
    out = [("metadata.labels", v) for v in (d["metadata"].get("labels") or {}).values()]
    spec = d.get("spec") or {}
    out += [("selector.matchLabels", v) for v in ((spec.get("selector") or {}).get("matchLabels") or {}).values()]
    out += [("template labels", v) for v in (((spec.get("template") or {}).get("metadata") or {}).get("labels") or {}).values()]
    return out


def test_names(new):
    """The shipper's name is tenantShipper.name, at most 48 characters; the release name, whatever core-provider makes it, names nothing."""
    values = merge(SHIPPER, {"tenantShipper": {"name": NAME48}})
    r = new.render(values)
    docs = docs_of(r)
    if not check(r.returncode == 0 and len(docs) == 3, f"names: a {len(NAME48)}-character name renders three objects ({r.stderr.strip()[-120:] or 'ok'})"):
        return
    want = f"{NAME48}-log-shipper"
    check(all(d["metadata"]["name"] == want for d in docs) and len(want) == 60, f"names: every object is <name>-log-shipper, {len(want)} characters")
    bad = [(d["kind"], d["metadata"]["name"]) for d in docs if len(d["metadata"]["name"]) > 63 or not DNS_LABEL.match(d["metadata"]["name"])]
    check(not bad, f"names: every object name is a DNS label of at most 63 characters ({bad or 'all fit'})")
    lv = [(d["kind"], where, v) for d in docs for where, v in label_values(d)]
    badv = [(k, w, v) for k, w, v in lv if len(v) > 63 or not LABEL_VALUE.match(v)]
    check(len(lv) >= 15 and not badv, f"names: {len(lv)} label values (object, selector and pod labels) are all valid and at most 63 characters ({badv or 'all fit'})")
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    check(ds["spec"]["selector"]["matchLabels"]["app.kubernetes.io/instance"] == NAME48
          and ds["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/instance"] == NAME48, "names: the instance label, in the selector and on the pods, is the whole tenantShipper.name")
    spec = ds["spec"]["template"]["spec"]
    vols = [v["name"] for v in spec["volumes"]] + [m["name"] for m in spec["containers"][0]["volumeMounts"]] + [spec["serviceAccountName"]]
    check(all(len(v) <= 63 for v in vols), f"names: volume, mount and ServiceAccount references fit ({max(map(len, vols))} at most)")
    path = next(v["hostPath"]["path"] for v in spec["volumes"] if v["name"] == "checkpoint")
    leaf = path.rsplit("/", 1)[1]
    check(len(leaf) <= 63 and DNS_LABEL.match(leaf) and path.startswith("/var/lib/otelcol-tenant/"), f"names: the checkpoint directory name is a DNS label of {len(leaf)} characters")
    check(len(want) + 6 <= 253 and len(want) + 11 <= 253, f"names: derived pod name ({len(want) + 6}) and ControllerRevision name ({len(want) + 11}) fit 253")
    print(f"      note: a pod name of {len(want) + 6} characters is longer than 63; the kubelet cuts its hostname at 63.")
    # The release name: core-provider's <composition>-<8 random characters>, or anything. It names nothing and appears nowhere.
    for rel in (RELEASE, "p" * 53, "zq7k2m9x1p", "composition-xyz-1a2b3c4d"):
        rr = new.render(SHIPPER, release=rel)
        check(rr.returncode == 0 and rel not in rr.stdout and len(docs_of(rr)) == 3,
              f"names: release {rel[:24]!r} ({len(rel)} characters) renders, and appears in no object name, label, annotation or config")
    outputs = {rel: new.render(SHIPPER, release=rel).stdout for rel in (RELEASE, "composition-xyz-1a2b3c4d")}
    a_, b_ = list(outputs.values())
    check(a_ == b_, "names: two releases of the same values render the same objects, so a name chosen before the render is the name in it")
    # Two shippers: two names, two selectors, two checkpoint directories.
    one, two = "tenant-ada-1111111111", "tenant-bob-2222222222"
    ra = new.render(merge(SHIPPER, {"tenantShipper": {"name": one}}))
    rb = new.render(merge(SHIPPER, {"tenantShipper": {"name": two}, "global": {"compositionId": "ffffffff-1111-2222-3333-444455556666"}}))
    da, db = docs_of(ra), docs_of(rb)
    names_a, names_b = {d["metadata"]["name"] for d in da}, {d["metadata"]["name"] for d in db}
    check(ra.returncode == 0 and rb.returncode == 0 and not (names_a & names_b), f"names: two shippers share no object name ({sorted(names_a)} / {sorted(names_b)})")
    sel = lambda ds_: ds_["spec"]["selector"]["matchLabels"]
    dsa, dsb = (next(d for d in x if d["kind"] == "DaemonSet") for x in (da, db))
    check(sel(dsa) != sel(dsb) and sel(dsa)["app.kubernetes.io/instance"] == one and sel(dsb)["app.kubernetes.io/instance"] == two,
          "names: and their selectors differ, so neither DaemonSet adopts the other's pods")
    pa = lambda ds_: next(v["hostPath"]["path"] for v in ds_["spec"]["template"]["spec"]["volumes"] if v["name"] == "checkpoint")
    check(pa(dsa) != pa(dsb), "names: and their checkpoint directories differ")
    # The directory is keyed by the compositionId alone: one DNS-label segment under /var/lib/otelcol-tenant (the namespace's
    # hostPath policy allows exactly that), unique per composition incarnation, so a recreated child starts fresh.
    path_a = pa(dsa)
    check(path_a == "/var/lib/otelcol-tenant/0a1b2c3d-1111-2222-3333-444455556666" and len(path_a.rsplit("/", 1)[1]) <= 63 and path_a.count("/") == 4,
          f"names: the checkpoint directory is /var/lib/otelcol-tenant/<compositionId>, one segment of at most 63 characters ({path_a})")
    new_id = next(d for d in docs_of(new.render(merge(SHIPPER, {"tenantShipper": {"name": one}, "global": {"compositionId": "cccccccc-1111-2222-3333-444455556666"}}))) if d["kind"] == "DaemonSet")
    check(pa(new_id) != path_a, "names: the same name with a different compositionId (a recreated child) gets a different directory")


# --- 6: refusals ----------------------------------------------------------------------------------

def refuse(new, label, values, needle, sets=()):
    r = new.render(values, sets=sets)
    counts["refusals"] += 1
    check(r.returncode != 0 and needle in r.stderr, f"refused: {label} (names '{needle}')"
          + ("" if r.returncode and needle in r.stderr else f" [rc={r.returncode}: {r.stderr.strip()[-200:] or 'rendered'}]"))


def test_refusals(new):
    ok = new.render(SHIPPER)
    check(ok.returncode == 0, "CONTROL: the fixture they all start from renders")
    refuse(new, "hostAgent and tenantShipper both on", merge(SHIPPER, {"hostAgent": {"enabled": True}}), "both true")
    refuse(new, "neither on", merge(SHIPPER, {"tenantShipper": {"enabled": False}}), "nothing would render")
    refuse(new, "auditCollector with the shipper", merge(SHIPPER, {"auditCollector": {"enabled": True}}), "auditCollector.enabled")
    for key in ("tenantShipper.name", "tenantShipper.tenantNamespace", "tenantShipper.childName", "tenantShipper.endpoint",
                "tenantShipper.secretName", "global.compositionId"):
        refuse(new, f"{key} missing", drop(SHIPPER, key), key.split(".")[-1])
    for bad in ("Bad_Name", "-ada", "ada-", "a" * 41, "ada.x", "ada/../x"):
        refuse(new, f"childName {bad[:12]!r}", merge(SHIPPER, {"tenantShipper": {"childName": bad}}), "childName")
    for bad in ("tenant-*", "tenant-a?", "tenant-[a]", "tenant/ada", "tenant-ada*", "Tenant-ada", ""):
        v = merge(SHIPPER, {"tenantShipper": {"tenantNamespace": bad, "endpoint": f"ada-clickhouse.{bad}.svc:9000"}})
        refuse(new, f"tenantNamespace {bad!r}", v, "tenantNamespace")
    for plat in ("krateo-system", "kube-system", "default", LOGS_NS):
        v = merge(SHIPPER, {"tenantShipper": {"tenantNamespace": plat, "endpoint": f"ada-clickhouse.{plat}.svc:9000"}})
        refuse(new, f"tenantNamespace {plat}", v, "platform namespace")
    for bad in ("tcp://ada-clickhouse.tenant-ada.svc:9000", "http://ada-clickhouse.tenant-ada.svc:9000", "user:pw@ada-clickhouse.tenant-ada.svc:9000",
                "ada-clickhouse.tenant-ada.svc", "ada-clickhouse.tenant-ada.svc:9000/x"):
        refuse(new, f"endpoint {bad}", merge(SHIPPER, {"tenantShipper": {"endpoint": bad}}), "endpoint")
    refuse(new, "endpoint in another namespace", merge(SHIPPER, {"tenantShipper": {"endpoint": "ada-clickhouse.tenant-bob.svc:9000"}}),
           "does not name a Service in")
    refuse(new, "endpoint with no namespace label", merge(SHIPPER, {"tenantShipper": {"endpoint": "clickhouse:9000"}}), "does not name a Service in")
    r = new.render(SHIPPER, namespace="tenant-ada")
    counts["refusals"] += 1
    check(r.returncode != 0 and "tenant's own namespace" in r.stderr, "refused: the release installed in tenantNamespace (names 'tenant's own namespace')")
    r = new.render(merge(SHIPPER, {"namespaceOverride": "tenant-ada"}))
    counts["refusals"] += 1
    check(r.returncode != 0 and "tenant's own namespace" in r.stderr, "refused: namespaceOverride equal to tenantNamespace")
    refuse(new, "a name of 49 characters, one over the limit", merge(SHIPPER, {"tenantShipper": {"name": NAME48 + "x"}}), "name")
    r = new.render(merge(SHIPPER, {"tenantShipper": {"name": "x" * 49}}))
    counts["refusals"] += 1
    check(r.returncode != 0 and "name" in r.stderr, "refused: a 49-character name names the key")
    for bad in ("Bad_Name", "-ada", "ada-", "ada.x", "ada/x", "ada*"):
        refuse(new, f"name {bad!r}", merge(SHIPPER, {"tenantShipper": {"name": bad}}), "name")
    refuse(new, "secretName not a name", merge(SHIPPER, {"tenantShipper": {"secretName": "Bad_Secret"}}), "secretName")
    for bad in ("Bad_ID", "a/b", "..", "a" * 64, ""):
        refuse(new, f"compositionId {bad[:12]!r}", merge(SHIPPER, {"global": {"compositionId": bad}}), "compositionId")
    refuse(new, "a typo: tenantShipper.endpont", merge(SHIPPER, {"tenantShipper": {"endpont": "x:1"}}), "endpont")
    refuse(new, "a typo: tenantShipper.enable", merge(SHIPPER, {"tenantShipper": {"enable": True}}), "enable")
    refuse(new, "a typo: top-level tenantShippr", merge(SHIPPER, {"tenantShippr": {}}), "tenantShippr")
    refuse(new, "an unknown resources key", merge(SHIPPER, {"tenantShipper": {"resources": {"requestz": {}}}}), "requestz")
    # The node agent's namespace and the wrapper's must agree.
    agent = {"namespaceOverride": "elsewhere"}
    refuse(new, "wrapper override with the node agent left in the release namespace", agent, "renders in")
    refuse(new, "wrapper and subchart overrides that differ", {**agent, "opentelemetry-collector": {"namespaceOverride": "other"}}, "renders in")
    r = new.render({**agent, "opentelemetry-collector": {"namespaceOverride": "elsewhere"}})
    check(r.returncode == 0, "CONTROL: the same override on both renders")


# --- 7: Helm 4 -----------------------------------------------------------------------------------

def test_helm4(new, helm4):
    a, b = new.render(SHIPPER), new.render(SHIPPER, helm=helm4)
    if not check(a.returncode == 0 and b.returncode == 0, f"helm4: the shipper renders under both (rc {a.returncode}, {b.returncode}: {b.stderr.strip()[-160:]})"):
        return
    da, db = docs_of(a), docs_of(b)
    ra, _ = relay_of(da, SHIP)
    rb, _ = relay_of(db, SHIP)
    strip = lambda ds: [{**d, "data": {}} if d["kind"] == "ConfigMap" else d for d in ds]
    check(strip(da) == strip(db) and ra == rb and len(da) == 3, f"helm4: {len(da)} objects and the collector config are the same under Helm 3 and Helm 4")


def main():
    args = sys.argv[1:]
    helm4 = args[args.index("--helm4") + 1] if "--helm4" in args else None
    pos = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--helm4")]
    root = pathlib.Path(pos[0] if pos else ".").resolve()
    new = Chart(root / CHART)
    vendored.require(root / CHART)
    with tempfile.TemporaryDirectory() as tmp:
        test_identity(root, new, tmp)
        test_namespaces(new)
        test_config_and_pod(new, root)
        test_names(new)
        test_refusals(new)
        test_umbrella(root, tmp)
        if helm4:
            test_helm4(new, helm4)
    check(counts["objects walked"] >= 13 and counts["refusals"] >= 45 and counts["mutations"] >= 6,
          f"denominators: {counts['objects walked']} objects walked, {counts['refusals']} refusals, {counts['mutations']} mutations")
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
