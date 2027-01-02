#!/usr/bin/env python3
"""Render tests of the export copy (opentelemetry-collector.config.exportCollector) in the three sender charts:
otel-collector-daemonset, otel-collector-deployment, otel-collector-tailsampling. No containers.

  0. PUSHED IDENTITY (0.1.54, not behind a key): the node agent's OTLP-fed pipelines carry the claim / verify / strip transforms
     and `metrics` is split into `metrics` (host scrapers) and `metrics/otlp`. The intended diff against the branch point is
     declared once, as a function (export_senders_lib.undo_pushed_identity): with it undone the node agent renders what the
     branch point rendered, and forward-only (which does not get it) is byte for byte the branch point's.
  1. OFF BY DEFAULT: with the key unset (or its endpoint empty) every chart renders what this revision renders without the key
     (the explicit empty key equals the default render), and, with the declared identity change undone, what the branch point
     rendered, for each mode the chart supports (the only difference allowed is the chart's own version in the
     helm.sh/chart label, which this change bumps). The branch point is `git merge-base HEAD origin/main`; override with
     BASE_SHA. On main itself (HEAD is the merge base) there is nothing to compare with and this step is skipped.
  2. ON: exactly the intended pipelines gained the exporter and nothing else changed: with the otlp/export* exporters
     taken out again the config equals the key-unset config. The daemonset's traces pipeline did not gain it; its audit
     pipelines gain otlp/export-audit only when auditEndpoint is set; the replicated audit collector, which is cut from
     the same config, forwards the same way.
  3. GUARDS: every combination that must not render fails with its message (and a malformed endpoint fails the schema).
  4. The schema types the keys and sets no default (the chart's values.yaml carries them).

Run: python3 tests/export-senders-render.py [repo-root]
Needs helm, git and PyYAML. Exit 0 = all passed.
"""
import types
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

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
import export_senders_lib as L  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
FAILS = []
EP, AUD = "krateo-otel-export.krateo-system.svc:4317", "krateo-otel-export.krateo-system.svc:4319"
DS, DEP, TS = "otel-collector-daemonset", "otel-collector-deployment", "otel-collector-tailsampling"
FIX = ROOT / "tests" / "fixtures"
DS_PIPES = ["logs", "logs/gateway", "logs/otlp-sources", "metrics", "metrics/otlp", "metrics/slo", "metrics/agentgateway", "metrics/clickhouse",
            "metrics/gateway-audit-excluded", "metrics/gateway-refused-hop"]
DS_AUDIT = ["logs/audit", "logs/gateway-audit"]
SOURCES = {"opentelemetry-collector": {"config": {"extraOtlpLogSources": [{"serviceName": "krateo-llm-relay", "scopeName": "krateo.llm.relay"}]}}}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def helm(chart_dir, values=(), sets=(), check_rc=False):
    args = ["helm", "template", "exp", str(chart_dir), "-n", "krateo-system"]
    tmps = []
    for v in values:
        if isinstance(v, dict):
            f = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
            yaml.safe_dump(v, f)
            f.close()
            tmps.append(f.name)
            args += ["-f", f.name]
        else:
            args += ["-f", str(v)]
    for s in sets:
        args += ["--set", s]
    try:
        return subprocess.run(args, capture_output=True, text=True)
    finally:
        for t in tmps:
            os.unlink(t)


def docs_of(r):
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def flatten_shields(cfg):
    """The export copy of a pipeline that has no batch processor travels through a forward connector into a pipeline of its own
    (forward/export-<pipeline>: batch/export, then the export exporter). Folded back into the plain form (the export exporter appended to the
    pipeline) so the comparisons with the branch point and with the key-unset render read the same; the shape itself is checked by shields()."""
    cfg = copy.deepcopy(cfg)
    pipes = cfg["service"]["pipelines"]
    conns = {c for c in (cfg.get("connectors") or {}) if c.startswith("forward/export-")}
    for c in conns:
        q = [n for n, p in pipes.items() if p["receivers"] == [c]]
        assert len(q) == 1, (c, q)
        out = pipes.pop(q[0])["exporters"]
        for p in pipes.values():
            if c in p["exporters"]:
                p["exporters"] = [e for x in p["exporters"] for e in (out if x == c else [x])]
        del cfg["connectors"][c]
    if not cfg.get("connectors"):
        cfg.pop("connectors", None)
    return cfg


def shields(cfg):
    """(problems, count): every forward/export-* connector is fed by exactly one pipeline and read by exactly one pipeline, whose processors
    are [batch/export] and whose exporter is an export exporter; no pipeline that has no batch processor names an export exporter directly."""
    bad, pipes = [], cfg["service"]["pipelines"]
    conns = [c for c in (cfg.get("connectors") or {}) if c.startswith("forward/export-")]
    for c in conns:
        feeders = [n for n, p in pipes.items() if c in p["exporters"]]
        readers = [n for n, p in pipes.items() if p["receivers"] == [c]]
        if len(feeders) != 1 or len(readers) != 1:
            bad.append(f"{c}: fed by {feeders}, read by {readers}")
            continue
        q = pipes[readers[0]]
        if q["processors"] != [L.EXPORT_BATCH] or len(q["exporters"]) != 1 or not q["exporters"][0].startswith(("otlp/export", "otlp_grpc/export")):
            bad.append(f"{readers[0]}: {q['processors']} -> {q['exporters']}")
    for n, p in pipes.items():
        direct = [e for e in p["exporters"] if e.startswith(("otlp/export", "otlp_grpc/export"))]
        if direct and p["processors"][-1:] != ["batch"] and not n.split("/")[-1].startswith("export"):
            bad.append(f"{n} names {direct} without a batch processor and without a shield")
    return bad, len(conns)


def relay(r, name_part=None, raw=False):
    cfg = L.relay_of(docs_of(r), name_part)
    return cfg if raw else flatten_shields(cfg)


def merge(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def ex(endpoint=EP, audit=None):
    return L.export_values(endpoint, audit)


# ------------------------------------------------------------------------------------------ branch point --
def base_dir():
    sha = os.environ.get("BASE_SHA")
    if not sha:
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        mb = subprocess.run(["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"], capture_output=True, text=True)
        sha = mb.stdout.strip() if mb.returncode == 0 else ""
        if not sha or sha == head:
            # On the default branch itself (a push, a release candidate) there is no branch point to compare with: the check
            # is a pull request's. BASE_SHA forces one.
            print("HEAD is the branch point itself: the byte-for-byte comparison with it is skipped (set BASE_SHA to force one)")
            return None
    sha = subprocess.run(["git", "-C", str(ROOT), "rev-parse", sha], capture_output=True, text=True, check=True).stdout.strip()
    d = pathlib.Path(tempfile.mkdtemp(prefix="expbase-"))
    tar = subprocess.run(["git", "-C", str(ROOT), "archive", sha, "charts"], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(d)], input=tar, check=True)
    print(f"branch point {sha[:12]}", flush=True)
    return d


def version(chart_dir):
    return yaml.safe_load((pathlib.Path(chart_dir) / "Chart.yaml").read_text())["version"]


def norm(out, ver):
    return re.sub(r"(helm\.sh/chart: \S+-)" + re.escape(ver), r"\1VERSION", out)


# ---------------------------------------------------------------------------------------------------- main --
def schema_has_default(node, path=""):
    hits = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "default" and not isinstance(v, dict):
                hits.append(path)
            hits += schema_has_default(v, path + "/" + k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            hits += schema_has_default(v, f"{path}[{i}]")
    return hits


def strip_export(cfg):
    """The config with every trace of the export copy taken out."""
    cfg = copy.deepcopy(cfg)
    cfg["processors"].pop(L.EXPORT_BATCH, None)
    for k in [k for k in cfg.get("exporters", {}) if k.startswith(("otlp/export", "otlp_grpc/export"))]:
        del cfg["exporters"][k]
    for p in cfg["service"]["pipelines"].values():
        p["exporters"] = [e for e in p["exporters"] if not e.startswith(("otlp/export", "otlp_grpc/export"))]
    return cfg


def gained(on, off):
    """pipeline -> exporters it gained, and a list of pipelines whose other parts differ."""
    g, changed = {}, []
    for name, p in on["service"]["pipelines"].items():
        q = off["service"]["pipelines"].get(name)
        if q is None:
            changed.append(name)
            continue
        extra = [e for e in p["exporters"] if e not in q["exporters"]]
        if extra:
            g[name] = extra
        if {k: v for k, v in p.items() if k != "exporters"} != {k: v for k, v in q.items() if k != "exporters"}:
            changed.append(name)
    return g, changed


def image_tag(chart_dir):
    """The image tag a chart ships: the one its values.yaml pins under opentelemetry-collector.image, else its appVersion."""
    v = yaml.safe_load((chart_dir / "values.yaml").read_text()) or {}
    return ((v.get("opentelemetry-collector") or {}).get("image") or {}).get("tag") or str(yaml.safe_load((chart_dir / "Chart.yaml").read_text())["appVersion"])


def normalise(r, ver, undo, unmask=False, job=False, addr=False, stats=False):
    """The render as objects: the chart version masked in the helm.sh/chart label, config checksums dropped (they follow the
    config), and, when `undo`, the pushed-identity change undone in every collector config."""
    out = []
    for d in yaml.safe_load_all(norm(r.stdout, ver)):
        if not d:
            continue
        if d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            relay = ottl_text.load(d["data"]["relay"])
            relay = L.undo_stored_names(L.undo_pushed_identity(relay) if undo else relay)
            d["data"]["relay"] = L.undo_url_masking(relay, statements=unmask, controller_job=job) if (unmask or job) else relay
            if addr:
                d["data"]["relay"] = L.undo_address_minimisation(d["data"]["relay"])
            if stats:
                d["data"]["relay"] = L.undo_collector_statistics(d["data"]["relay"])
            d["data"]["relay"] = L.undo_sign_in_parameters_and_live_list(d["data"]["relay"])  # declared, on both sides
            d["data"]["relay"] = L.undo_gateway_error_fields(d["data"]["relay"])  # declared, on both sides
            d["data"]["relay"] = L.undo_resource_names(d["data"]["relay"])  # declared, on both sides
            d["data"]["relay"] = L.undo_script_output(d["data"]["relay"])  # declared, on both sides
            d["data"]["relay"] = L.undo_event_name(L.undo_gateway_scope_name(L.undo_intake_counts(L.undo_console_entries(L.undo_method_limit(L.undo_pushed_logs(d["data"]["relay"]))))))  # declared, on both sides
            d["data"]["relay"] = L.undo_end_reason(d["data"]["relay"])  # declared, on both sides
            d["data"]["relay"] = L.undo_gateway_bounds(L.undo_forwarded_chain(L.undo_definition_waiting_since(L.undo_wait_for_pods(L.undo_signal_attribute(L.undo_audit_release_3_1_203(L.undo_a2a_empty_method(L.undo_start_without_clickhouse(L.undo_agent_content(L.undo_address_form(L.undo_error_full(d["data"]["relay"])))))))))))  # the bounds on the gateway's row and the counter labels (0.1.68), the masking of the forwarded chain in the gateway's console line (0.1.68), the wait for the list of pods on the audit copies (0.1.66), the definition rows keep status.scaleToZero.waitingSince (0.3.38), the signal attribute of the collector's counters (0.1.65), 0.1.61, 0.1.62, 0.1.63 and 0.1.64 (collectors start without ClickHouse), declared; a base that has them drops the same lines
        ann = (((d.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("annotations")
        if ann:
            ann.pop("checksum/config", None)
        out.append(L.undo_audit_memory(L.undo_clickhouse_ca_pod(d)))
    return out


def off_by_default(base):
    print("--- 1. off by default; the declared identity change is the only difference from the branch point")
    ds_values = {
        "default": ([], True),
        "explicit empty key": ([{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": "", "auditEndpoint": ""}}}}], True),
        "child (mode: deployment)": ([FIX / "collector-child-values.yaml"], True),
        "child with gateway forwarding": ([FIX / "collector-child-gateway-values.yaml"], True),
        "forward-only sandbox": ([FIX / "collector-sandbox-values.yaml"], False),
        "extra OTLP log sources": ([FIX / "collector-otlp-sources-values.yaml"], True),
        "auditCollector enabled": ([{"auditCollector": {"enabled": True}}], True),
        "tenant shipper": ([{"hostAgent": {"enabled": False}, "global": {"compositionId": "c0ffee"},
                             "tenantShipper": {"enabled": True, "name": "child-a", "tenantNamespace": "tenant-a", "childName": "a",
                                               "endpoint": "ch.tenant-a.svc:9000", "secretName": "tenant-a-credentials"}}], False),
    }
    cases = [(DS, name, v, ident) for name, (v, ident) in ds_values.items()]
    cases += [(DEP, "default", [], False), (DEP, "explicit empty key", [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": ""}}}}], False),
              (TS, "default", [], False), (TS, "explicit empty key", [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": ""}}}}], False)]
    changed = {}
    for chart, name, vals, ident in cases:
        # The branch point has no exportCollector key: a values file that sets it empty is compared with ITS default render.
        old_vals = [] if name == "explicit empty key" else vals
        new, old = helm(ROOT / "charts" / chart, vals), helm(base / "charts" / chart, old_vals)
        if new.returncode != 0 or old.returncode != 0:
            check(False, f"{chart} [{name}]: render failed (new rc {new.returncode}, old rc {old.returncode}): {new.stderr[-200:]}{old.stderr[-200:]}")
            continue
        nv, ov = version(ROOT / "charts" / chart), version(base / "charts" / chart)
        # A DECLARED change besides the key: a chart whose shipped image tag moved (a collector update). The new tag is read back as the branch point's, in the new render
        # only, so the image tag is the one thing this lets through; both tags are read from the two charts, not written here.
        nt, ot = image_tag(ROOT / "charts" / chart), image_tag(base / "charts" / chart)
        if nt and ot and nt != ot:
            check(nt in new.stdout and ot in old.stdout, f"{chart} [{name}]: the image tag moved {ot} -> {nt} and each render carries its own")
            new = types.SimpleNamespace(stdout=new.stdout.replace(nt, ot), stderr=new.stderr, returncode=new.returncode)
        # A DECLARED change (0.1.55): the kubelet is reached by node IP. Read back as the node name, in the new render only, and
        # only against a branch point that still has the name; once the base has the IP this is dead and compares byte for byte.
        shipped = new
        by_name, by_ip = "endpoint: ${env:K8S_NODE_NAME}:10250", "endpoint: ${env:K8S_NODE_IP}:10250"
        if by_name in old.stdout and by_ip in new.stdout:
            check(new.stdout.count(by_ip) == old.stdout.count(by_name) == 1, f"{chart} [{name}]: the one kubelet endpoint moved from the node name to the node IP")
            new = types.SimpleNamespace(stdout=new.stdout.replace(by_ip, by_name), stderr=new.stderr, returncode=new.returncode)
        # DECLARED change (0.1.57 / 0.3.33 / 0.1.26): the pod templates' annotation checksum/clickhouse-credentials, a fingerprint of the Secret
        # behind the ClickHouse login ("unset" where there is no cluster to ask, as in this render). One line per pod template that reads the
        # login: every Deployment and DaemonSet here. Undone in the new render only, and only against a branch point that lacks it.
        fp = re.compile(r"^ +checksum/clickhouse-credentials: ['\"]unset['\"]\n", re.M)
        if "checksum/clickhouse-credentials" not in old.stdout and "checksum/clickhouse-credentials" in new.stdout:
            workloads = len(re.findall(r"^kind: (?:Deployment|DaemonSet)$", new.stdout, re.M))
            check(len(fp.findall(new.stdout)) == workloads == new.stdout.count("checksum/clickhouse-credentials") and workloads >= 1,
                  f"{chart} [{name}]: every pod template ({workloads}) gained the one annotation checksum/clickhouse-credentials: unset")
            new = types.SimpleNamespace(stdout=fp.sub("", new.stdout), stderr=new.stderr, returncode=new.returncode)
        # DECLARED change (tailsampling 0.1.34): the pod's preStop wait and the longer grace period. Each stands once in the new render; the wait is taken out and the 75 read back as 30 there only,
        # and only against a branch point that has no such wait.
        wait = re.compile(r"^ +lifecycle:\n +preStop:\n +sleep:\n +seconds: 40\n", re.M)
        grace = re.compile(r"^( +terminationGracePeriodSeconds: )75$", re.M)
        if chart == TS and not wait.search(old.stdout) and wait.search(new.stdout):
            check(len(wait.findall(new.stdout)) == len(grace.findall(new.stdout)) == len(re.findall(r"^ +terminationGracePeriodSeconds: 30$", old.stdout, re.M)) == 1,
                  f"{chart} [{name}]: the pod gained the one preStop wait of 40 s and the grace period went from 30 s to 75 s")
            new = types.SimpleNamespace(stdout=grace.sub(r"\g<1>30", wait.sub("", new.stdout)), stderr=new.stderr, returncode=new.returncode)
        # DECLARED change (0.1.78): the node agent's ClusterRole names nodes/pods where the branch point names nodes/proxy. One line; read back in the new render only, and only against
        # a branch point that still has the old one.
        narrow, wide = re.compile(r"^( +- )nodes/pods$", re.M), re.compile(r"^ +- nodes/proxy$", re.M)
        if chart == DS and wide.search(old.stdout) and not wide.search(new.stdout):
            check(len(narrow.findall(new.stdout)) == len(wide.findall(old.stdout)) == 1 and not narrow.search(old.stdout),
                  f"{chart} [{name}]: the ClusterRole's one rule on the kubelet moved from nodes/proxy to nodes/pods")
            new = types.SimpleNamespace(stdout=narrow.sub(r"\g<1>nodes/proxy", new.stdout), stderr=new.stderr, returncode=new.returncode)
        # The pushed-identity change is a declared difference only against a branch point that does not have it yet. Once
        # the base carries the transforms (every pull request after the one that introduced them), nothing is undone and
        # the comparison is byte for byte again, so this section keeps guarding "the key unset changes nothing".
        undo = ident and "transform/identity-claim" not in old.stdout
        # A DECLARED change (0.1.57): credentials in URLs are masked by the `transform` processor's statements. Undone in the new render
        # only, and only against a branch point that has no such statement; once the base has them nothing is undone.
        unmask = "<REDACTED>" in new.stdout and "<REDACTED>" not in old.stdout
        # A DECLARED change (0.1.58): the scrape job of the agentgateway controller (the gateway's server-span statements write <REDACTED>
        # and are undone with the rest above, or are in the base already). Undone only against a branch point without the job.
        squash = lambda t: re.sub(r"\s+", "", t)  # a long statement is folded over lines in the ConfigMap's YAML
        job = any(k in squash(new.stdout) and k not in squash(old.stdout) for k in ("agentgateway-controller", 'kind==SPAN_KIND_SERVERandattributes["http.path"]'))
        # and the tenant shipper's annotation keys (0.1.58: object-name / object-namespace, which the syncer always overwrites), put back to the old keys
        if "vcluster.loft.sh/object-name" in new.stdout and "vcluster.loft.sh/object-name" not in old.stdout:
            new = types.SimpleNamespace(stdout=new.stdout.replace("vcluster.loft.sh/object-namespace", "vcluster.loft.sh/namespace").replace("vcluster.loft.sh/object-name", "vcluster.loft.sh/name"),
                                        stderr=new.stderr, returncode=new.returncode)
        # A DECLARED change (0.1.59): the processors that shorten a visitor's address. Undone in the new render only, and only against a
        # branch point that has none.
        addr = any(k in new.stdout and k not in old.stdout for k in ("transform/address-minimise", "raw_peer_address"))
        # A DECLARED change (0.1.60): the collector's own statistics, the per-claim volume percent, the SLO filter's condition on the stopped
        # request loop and user.roles from `groups`. Undone in the new render only, and only against a branch point that has none.
        stats = any(k in new.stdout and k not in old.stdout for k in ("otlp/self", "metricsgeneration/volume-used", "krateo.widget.read.loop", "groups_mode"))
        got, want = normalise(new, nv, undo, unmask, job, addr, stats), normalise(old, ov, False)
        check(got == want, f"{chart} [{name}]: renders the branch point's objects" + (" with the pushed-identity change undone" if undo else ", byte for byte")
              + (" with the URL-credential masking statements undone" if unmask else "") + (" with the controller scrape job undone" if job else "") + (" with the address shortening undone" if addr else "") + (" with the collector statistics, volume percent and groups statements undone" if stats else ""))
        if name == "default":
            changed[chart] = normalise(shipped, nv, False) != want
        has = "transform/identity-claim" in new.stdout
        check(has == ident, f"{chart} [{name}]: the pushed-identity transforms are {'present' if ident else 'absent'} ({has})")
        if name == "default":
            plain = norm(helm(ROOT / "charts" / chart, vals).stdout, nv) == norm(helm(ROOT / "charts" / chart, [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": ""}}}}]).stdout, nv)
            check(plain, f"{chart}: the default render and the render with the key set empty are byte for byte the same (this revision's own render)")
    # A chart whose default render differs from the branch point's must have moved its version; one that renders the same
    # owes no bump (a later pull request that does not touch the chart compares equal and passes).
    for chart in (DS, DEP, TS):
        nv, ov = version(ROOT / "charts" / chart), version(base / "charts" / chart)
        if changed.get(chart):
            check(nv != ov, f"{chart}: its default render changed against the branch point, and the chart version moved ({ov} -> {nv})")
        else:
            print(f"ok   {chart}: its default render equals the branch point's ({ov} -> {nv}): no version move is owed")


def identity():
    print("--- 0. pushed identity: where the transforms sit")
    r = helm(ROOT / "charts" / DS, [])
    cfg = relay(r)
    raw = cfg["service"]["pipelines"]
    # The image tag's own two processors (0.1.70) stand closest to k8sattributes: asserted first, then set aside for the identity checks.
    tag_claim, tag = L.IMAGE_TAG_PROCESSORS
    for name, p in raw.items():
        pr = p.get("processors", [])
        want = ([tag_claim] if "otlp" in p["receivers"] else []) + ["k8sattributes", tag] if "k8sattributes" in pr else []
        i = pr.index("k8sattributes") if want else 0
        got = [x for x in pr if x in (tag_claim, "k8sattributes", tag)]
        check(got == want and (not want or pr[i + 1] == tag and (tag_claim not in want or pr[i - 1] == tag_claim)), f"{name}: the image tag keeps its stored name right after k8sattributes ({got})")
    md = cfg["processors"]["k8sattributes"]["extract"]["metadata"]
    check("container.image.tag" in md and "container.image.tags" in md, "k8sattributes extracts the image tag under both names")
    pp = {n: {**p, "processors": [x for x in p.get("processors", []) if x not in L.IMAGE_TAG_PROCESSORS]} for n, p in raw.items()}
    claim, verify, strip = "transform/identity-claim", "transform/identity-verify", "transform/identity-strip"

    def around(name):
        pr = pp[name]["processors"]
        i = pr.index("k8sattributes")
        return pr[i - 1] == claim and pr[i + 1] == verify and pr.count(claim) == pr.count(verify) == 1
    for name in ("logs/audit", "logs/gateway", "metrics/otlp", "traces"):
        check(pp[name]["receivers"] == ["otlp"] and around(name), f"{name}: otlp only, and k8sattributes sits between {claim} and {verify}")
    for name in ("logs/gateway-audit", "logs/gateway-audit-excluded", "logs/gateway-refused-hop"):
        check(pp[name]["processors"][1] == strip and "k8sattributes" not in pp[name]["processors"] and claim not in pp[name]["processors"],
              f"{name}: no k8sattributes here, so {strip} (identity keys deleted, nothing set) follows memory_limiter")
    check(pp["metrics"]["receivers"] == ["hostmetrics", "kubeletstats"] and not [x for x in pp["metrics"]["processors"] if "identity" in x],
          "metrics: keeps hostmetrics and kubeletstats and no identity transform (they set pod identity themselves)")
    # The platform's names (0.1.73): by default no pipeline deletes them; with `remove` metrics/otlp does, right after memory_limiter, and nothing else is different there.
    names = "transform/platform-names"
    rem = relay(helm(ROOT / "charts" / DS, [{"opentelemetry-collector": {"config": {"platformNamesOnPushedMetrics": "remove"}}}]))
    check(names not in cfg["processors"] and not [n for n, p in raw.items() if names in p["processors"]], "the default deletes the platform's names nowhere")
    check({n: [i for i, x in enumerate(p["processors"]) if x == names] for n, p in rem["service"]["pipelines"].items() if names in p["processors"]} == {"metrics/otlp": [1]},
          "with `remove` metrics/otlp, and no other pipeline, deletes the platform's names right after memory_limiter")
    pr = rem["service"]["pipelines"]["metrics/otlp"]["processors"]
    pr[:] = [x for x in pr if x != names]
    del rem["processors"][names]
    counted = "transform/platform-names-counted"
    word = json.dumps(cfg["processors"][counted]).replace("would_remove", "removed")
    check(json.dumps(rem["processors"].pop(counted)) == word and word != json.dumps(cfg["processors"][counted])
          and rem == {**cfg, "processors": {k: v for k, v in cfg["processors"].items() if k != counted}}, "`remove` changes that step and the counter's word `would_remove`, nothing else")
    check(pp["metrics/otlp"]["processors"]
          == pp["metrics"]["processors"][:pp["metrics"]["processors"].index("k8sattributes")] + [claim, "k8sattributes", verify]
          and pp["metrics/otlp"]["exporters"] == pp["metrics"]["exporters"], "metrics/otlp: the processors and exporters of metrics, with the transforms around k8sattributes")
    for name in ("logs", "metrics/agentgateway", "metrics/clickhouse", "metrics/slo", "traces/slo", "metrics/gateway-audit-excluded", "metrics/gateway-refused-hop"):
        check(not [x for x in pp[name]["processors"] if "identity" in x], f"{name}: no identity transform (filelog, scrapers, connectors, span metrics are not pushed identity)")
    check(pp["traces"]["processors"].index("transform/browser-resource") == pp["traces"]["processors"].index(verify) + 1,
          "traces: transform/browser-resource still runs right after the verify step, so a browser span is still trimmed to service.name")
    ka = cfg["processors"]["k8sattributes"]
    keys = {"k8s.namespace.name", "k8s.pod.name"} | {src["name"] for a in ka["pod_association"] for src in a["sources"] if src["from"] == "resource_attribute"}
    stmts = cfg["processors"][claim]["log_statements"][0]["statements"]
    check("k8s.pod.uid" in ka["extract"]["metadata"] and keys == {"k8s.namespace.name", "k8s.pod.name", "k8s.pod.ip", "k8s.pod.uid"},
          f"k8sattributes extracts k8s.pod.uid (the resolved signal) and its resource-attribute associations are {sorted(keys)}")
    check(all(any(f'delete_key(attributes, "{k}")' == x for x in stmts) for k in keys) and all(cfg["processors"][claim][f"{sig}_statements"] == cfg["processors"][claim]["log_statements"] for sig in ("metric", "trace")),
          "the claim step deletes every identity key the render's associations read, for logs, metrics and traces")
    check(cfg["processors"][verify]["error_mode"] == "ignore" and cfg["processors"][verify]["log_statements"][0]["statements"][0] == 'set(attributes["krateo.identity.unverified"], "true")',
          "the verify step sets the marker first and unconditionally (fail closed), error_mode ignore")
    # The two counters (0.1.73): fed by the receiver, the sender from the connection, ending in a counter; the counter's own pipeline is not exported.
    for name, first in (("metrics/platform-names", "filter/platform-names"), ("logs/gateway-senders", "filter/gateway-access-log")):
        count = "count/" + name.split("/")[1]
        check(pp[name]["receivers"] == ["otlp"] and around(name) and pp[name]["processors"][1] == first and pp[name]["exporters"] == [count],
              f"{name}: {first} first, the sender from the connection, and nothing but the counter {count} ({pp[name]})")
        readers = {n: p["exporters"] for n, p in pp.items() if count in p["receivers"]}
        check(list(readers.values()) == [["clickhouse/metrics"]], f"{count}: one pipeline writes it, to the metrics exporter ({readers})")
    r2 = helm(ROOT / "charts" / DS, [{"auditCollector": {"enabled": True}}])
    ac = relay(r2, "-audit")
    check(set(L.INTAKE_COUNT_PIPELINES) & set(ac["service"]["pipelines"]) == {"logs/gateway-senders", "metrics/gateway-senders"},
          "the replicated audit collector counts who sends the gateway's access log; it takes no metrics")
    check(all(x in ac["processors"] for x in (claim, verify, strip)) and ac["service"]["pipelines"]["logs/audit"]["processors"] == raw["logs/audit"]["processors"],
          "the replicated audit collector carries the same transforms in the same places")
    c = relay(helm(ROOT / "charts" / DS, [FIX / "collector-sandbox-values.yaml"]))
    check(not [x for x in c["processors"] if "identity" in x or "pushed" in x] and "metrics/otlp" not in c["service"]["pipelines"],
          "forward-only mode: no identity transform, no metrics/otlp")
    # Child mode (0.1.73): the same transforms, written once. Where they sit there is in tests/collector-child-render.py.
    c = relay(helm(ROOT / "charts" / DS, [FIX / "collector-child-values.yaml"]))
    check(all(c["processors"].get(x) == cfg["processors"][x] for x in (claim, verify, strip)) and "metrics/otlp" not in c["service"]["pipelines"],
          "child mode: the node agent's identity transforms, and `metrics` keeps its name")
    c2 = relay(helm(ROOT / "charts" / DS, [FIX / "collector-child-values.yaml", {"opentelemetry-collector": {"config": {"platformNamesOnPushedMetrics": "remove"}}}]))
    check(set(L.INTAKE_COUNT_PIPELINES) <= set(c["service"]["pipelines"]) and names not in c["processors"] and c2 == c, "child mode: both counters, and `remove` changes nothing there")
    # The platform's resource names are set by the collector (0.1.72): which labels and annotations are stored, in every mode, and telemetry.source on pushed telemetry.
    child = relay(helm(ROOT / "charts" / DS, [FIX / "collector-child-values.yaml"]))
    for label, c in (("node agent", cfg), ("audit collector", ac), ("child mode", child)):
        e = c["processors"]["k8sattributes"]["extract"]
        check([x["key_regex"] for x in e["labels"]] == [L.PLATFORM_KEYS] and e["annotations"] == [L.WORKLOAD_ANNOTATIONS] and e["otel_annotations"] is False,
              f"{label}: labels with a slash or without a dot, and the annotations that describe a workload ({json.dumps({k: e.get(k) for k in ('labels', 'annotations', 'otel_annotations')})})")
    key, ann = re.compile("^(?:" + L.PLATFORM_KEYS + ")$"), re.compile("^(?:" + L.WORKLOAD_ANNOTATIONS["key_regex"] + ")$")
    taken = ["app", "pod-template-hash", "app.kubernetes.io/name", "helm.sh/chart", "krateo.io/composition-id", "gateway.networking.k8s.io/gateway-name"]
    left = ["telemetry.source", "krateo.tenant", "krateo.org", "k8s.namespace.name", "k8s.pod.uid", "service.name", "container.image.tag"]
    check(all(key.match(x) for x in taken) and not [x for x in left if key.match(x)], "the label rule takes the keys our charts and Kubernetes write, and none of the platform's names")
    named = ["service.name", "service.version", "service.namespace", "service.instance.id", "deployment.environment", "deployment.environment.name"]
    check(all((m := ann.match("resource.opentelemetry.io/" + x)) and m.group(1) == x for x in named)
          and not [x for x in left if x != "service.name" and ann.match("resource.opentelemetry.io/" + x)], "the annotation rule takes the six names that describe a workload, under their own name, and none of the platform's")
    check(all(L.SOURCE_RULE in cfg["processors"][x][f"{sig}_statements"][0]["statements"] for x in (claim, strip) for sig in ("log", "metric", "trace")),
          f"telemetry.source of a sender is deleted by {claim} and {strip}, for logs, metrics and traces")
    own = {"labels": [{"from": "pod", "key": "team.name", "tag_name": "team.name"}, {"from": "namespace", "key_regex": "(.*)", "tag_name": "ns.$$1"}]}
    e = relay(helm(ROOT / "charts" / DS, [{"opentelemetry-collector": {"config": {"processors": {"k8sattributes": {"extract": own}}}}}]))["processors"]["k8sattributes"]["extract"]
    check(e["labels"] == own["labels"], f"rules of an installation's own stay as they were written ({e['labels']})")
    r3 = helm(ROOT / "charts" / DS, [{"opentelemetry-collector": {"config": {"processors": {"k8sattributes": {"extract": {"metadata": ["k8s.namespace.name"]}}}}}}])
    check(r3.returncode != 0 and "does not extract k8s.pod.uid" in r3.stderr, "k8sattributes without k8s.pod.uid in extract.metadata fails the render" + ("" if r3.returncode else " (it rendered)"))


def on(base):
    print("--- 2. on: exactly the intended pipelines gained the exporter")
    chart = ROOT / "charts" / DS
    X, XA = L.export_id(DS), L.export_id(DS, True)
    off = relay(helm(chart, [SOURCES]))
    for label, vals, want_audit in (("endpoint", merge(ex(), SOURCES), False), ("endpoint + auditEndpoint", merge(ex(audit=AUD), SOURCES), True)):
        r = helm(chart, [vals])
        check(r.returncode == 0, f"{DS} [{label}] renders" + ("" if r.returncode == 0 else ": " + r.stderr[-300:]))
        if r.returncode:
            continue
        raw = relay(r, raw=True)
        bad, n = shields(raw)
        check(not bad and n >= (9 if want_audit else 6), f"{DS} [{label}] {n} export copies go through a forward connector and a batch processor of their own, none around it ({bad})")
        cfg = relay(r)
        g, changed = gained(cfg, off)
        want = {p: [X] for p in DS_PIPES}
        if want_audit:
            want.update({p: [XA] for p in DS_AUDIT})
        check(g == want, f"{DS} [{label}] pipelines that gained an exporter: {json.dumps(g, sort_keys=True)}" + ("" if g == want else f"; wanted {json.dumps(want, sort_keys=True)}"))
        check(not changed, f"{DS} [{label}] no pipeline changed in any other way ({changed})")
        check("traces" not in g and "traces/slo" not in g, f"{DS} [{label}] the traces pipelines gained nothing (traces leave through the tail sampler)")
        check(strip_export(cfg) == off, f"{DS} [{label}] with the otlp*/export* exporters taken out the config equals the key-unset config")
        e = cfg["exporters"][X]
        check(e == L.export_exporter(DS, EP), f"{DS} [{label}] exporter {X}: {json.dumps(e, sort_keys=True)}")
        check((XA in cfg["exporters"]) == want_audit, f"{DS} [{label}] exporter {XA} is declared only with auditEndpoint")
        ae = cfg["exporters"].get(XA)
        if ae:
            check(ae == L.export_exporter(DS, AUD), f"{DS} [{label}] {XA} dials the audit port with the same settings: {json.dumps(ae, sort_keys=True)}")
        check("exportCollector" not in ottl_text.dump(cfg), f"{DS} [{label}] the chart-own key does not reach the collector config")
        declared = set(cfg["exporters"]) | set(cfg.get("connectors", {}))
        check(all(e in declared for p in cfg["service"]["pipelines"].values() for e in p["exporters"]), f"{DS} [{label}] every exporter a pipeline names is declared")
    size = lambda n: {"opentelemetry-collector": {"config": {"exportCollector": {"queueBytes": n}}}}  # noqa: E731
    for c in (DS, TS):
        got = relay(helm(ROOT / "charts" / c, [ex(), size(6291456)]))["exporters"][L.export_id(c)]["sending_queue"]["queue_size"]
        check(got == 6291456, f"{c}: queueBytes sets the queue ({got})")
        a, b = helm(ROOT / "charts" / c, []), helm(ROOT / "charts" / c, [size(6291456)])
        check(a.returncode == b.returncode == 0 and a.stdout == b.stdout and not re.search(r"batch/export|otlp(_grpc)?/export", a.stdout),
              f"{c}: without an endpoint queueBytes changes nothing, byte for byte, and nothing of the copy is rendered")
    # without the extra-sources list there is no logs/otlp-sources pipeline to gain it
    cfg = relay(helm(chart, [ex()]))
    check("logs/otlp-sources" not in cfg["service"]["pipelines"], f"{DS}: no logs/otlp-sources pipeline unless extraOtlpLogSources makes it")
    # the replicated audit collector is cut out of the same config
    r = helm(chart, [merge(ex(audit=AUD), {"auditCollector": {"enabled": True}})])
    check(r.returncode == 0, f"{DS} [auditCollector enabled] renders")
    if r.returncode == 0:
        ac = relay(r, "-audit")
        pp = ac["service"]["pipelines"]
        check(pp["logs/gateway"]["exporters"] == ["clickhouse", X], f"audit collector: logs/gateway forwards the gateway access log ({pp['logs/gateway']['exporters']})")
        check(pp["logs/audit"]["exporters"] == ["clickhouse/audit", XA] and pp["logs/gateway-audit"]["exporters"] == ["clickhouse/audit", XA],
              "audit collector: logs/audit and logs/gateway-audit forward to the audit port")
        check(pp["metrics/gateway-audit-excluded"]["exporters"] == ["clickhouse/metrics", X], "audit collector: the counter pipelines forward too")
        check(all(e in ac["exporters"] or e in ac.get("connectors", {}) for p in pp.values() for e in p["exporters"]), "audit collector: every exporter its pipelines name is declared")
        r2 = helm(chart, [merge(ex(), {"auditCollector": {"enabled": True}})])
        ac2 = relay(r2, "-audit")
        check(ac2["service"]["pipelines"]["logs/audit"]["exporters"] == ["clickhouse/audit"], "audit collector without auditEndpoint: logs/audit forwards nothing")

    print("--- 2b. deployment and tailsampling")
    for chart_name, pipes, extra_vals in ((DEP, ["logs", "logs/definitions", "metrics"], {"opentelemetry-collector": {"image": {"repository": "otel/opentelemetry-collector-contrib", "tag": "0.167.0"}}}),
                                          (TS, ["traces"], {})):
        c = ROOT / "charts" / chart_name
        off = relay(helm(c, [extra_vals] if extra_vals else []))
        r = helm(c, [merge(ex(), extra_vals)])
        check(r.returncode == 0, f"{chart_name} renders with the key set" + ("" if r.returncode == 0 else ": " + r.stderr[-300:]))
        if r.returncode:
            continue
        bad, n = shields(relay(r, raw=True))
        check(not bad, f"{chart_name} export copies: {n} through a shield ({bad})")
        cfg = relay(r)
        g, changed = gained(cfg, off)
        check(g == {p: [L.export_id(chart_name)] for p in pipes}, f"{chart_name} pipelines that gained otlp/export: {json.dumps(g, sort_keys=True)}")
        check(not changed and strip_export(cfg) == off, f"{chart_name} nothing else changed (with otlp/export taken out the config equals the key-unset config)")
        check(cfg["exporters"][L.export_id(chart_name)] == L.export_exporter(chart_name, EP),
              f"{chart_name} exporter {L.export_id(chart_name)}: {json.dumps(cfg['exporters'][L.export_id(chart_name)], sort_keys=True)}")
        check("exportCollector" not in ottl_text.dump(cfg), f"{chart_name} the chart-own key does not reach the collector config")
        for p in pipes:
            check(cfg["service"]["pipelines"][p]["exporters"][-1] == L.export_id(chart_name) and len(cfg["service"]["pipelines"][p]["exporters"]) == 2,
                  f"{chart_name} {p}: exporters {cfg['service']['pipelines'][p]['exporters']} (the ClickHouse exporter first, unchanged)")


def guards():
    print("--- 3. guards")

    def fails(label, chart, vals, *needles, sets=()):
        r = helm(ROOT / "charts" / chart, vals, sets)
        ok = r.returncode != 0 and all(n in r.stderr for n in needles)
        check(ok, f"{chart} [{label}] fails the render with its message" + ("" if ok else f" (rc {r.returncode}): {(r.stderr or r.stdout)[-400:]}"))

    fails("audit endpoint without endpoint", DS, [{"opentelemetry-collector": {"config": {"exportCollector": {"auditEndpoint": AUD}}}}],
          "auditEndpoint is set but exportCollector.endpoint is empty")
    fails("forward-only", DS, [FIX / "collector-sandbox-values.yaml", ex()], "krateoGateway.forwardOnly is true", "writes to no ClickHouse")
    fails("child mode", DS, [FIX / "collector-child-values.yaml", ex()], "child mode (mode: deployment)", "must not leave the platform")
    fails("tenant shipper", DS, [{"hostAgent": {"enabled": False}, "global": {"compositionId": "c0ffee"},
                                  "tenantShipper": {"enabled": True, "name": "child-a", "tenantNamespace": "tenant-a", "childName": "a",
                                                    "endpoint": "ch.tenant-a.svc:9000", "secretName": "tenant-a-credentials"}}, ex()],
          "tenantShipper.enabled is true", "exportCollector.endpoint is set")
    fails("statefulset mode", DS, [ex()], "opentelemetry-collector.mode is \"statefulset\"", sets=("opentelemetry-collector.mode=statefulset",))
    fails("scheme in the endpoint", DS, [ex("http://krateo-otel-export:4317")], "endpoint")
    fails("port missing", TS, [ex("krateo-otel-export")], "endpoint")
    fails("unknown key", TS, [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": EP, "retries": 3}}}}], "exportCollector")
    for n in (4194303, 8388609, "4Mi", None):
        fails(f"queueBytes {n}", TS, [ex(), {"opentelemetry-collector": {"config": {"exportCollector": {"queueBytes": n}}}}], "queueBytes")
    fails("queueBytes on the chart whose image can't count bytes", DEP, [ex(), {"opentelemetry-collector": {"config": {"exportCollector": {"queueBytes": 4194304}}}}], "queueBytes")
    fails("audit endpoint on a chart that has no audit path", DEP, [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": EP, "auditEndpoint": AUD}}}}], "auditEndpoint")
    fails("a Krateo collector image without the otlp exporter (1.0.10)", DEP, [ex(), {"opentelemetry-collector": {"image": {"tag": "1.0.10"}}}], "no otlp exporter", "ghcr.io/krateo-platformops/otel-collector:")
    nobatch = lambda procs: {"opentelemetry-collector": {"config": {"service": {"pipelines": {"traces": {"processors": procs}}}}}}  # noqa: E731
    # A pipeline with no batch processor (the ClickHouse exporter batches itself) is no longer refused: its export copy goes through a
    # forward connector into a pipeline of its own that ends in batch, so a refusal of the export queue still ends there.
    r = helm(ROOT / "charts" / TS, [ex(), nobatch(["memory_limiter", "tail_sampling"])])
    bad, n = shields(relay(r, raw=True)) if r.returncode == 0 else (["did not render"], 0)
    check(r.returncode == 0 and not bad and n == 1, f"{TS}: a forwarded pipeline without batch renders and its export copy has its own batch ({bad}, {n} shield)")
    r = helm(ROOT / "charts" / TS, [ex(), nobatch(["memory_limiter", "tail_sampling", "batch"])])
    bad, n = shields(relay(r, raw=True)) if r.returncode == 0 else (["did not render"], 0)
    check(r.returncode == 0 and not bad and n == 0, f"{TS}: CONTROL a pipeline that ends in batch still gets the exporter directly ({bad}, {n} shield)")
    # the guard names the image, not the chart: another image, or a newer Krateo build, passes
    r = helm(ROOT / "charts" / DEP, [ex()])
    check(r.returncode == 0, "otel-collector-deployment: the shipped image (newer than 1.0.10) is not refused by the image guard" + ("" if r.returncode == 0 else ": " + r.stderr[-200:]))
    # the key unset never trips a guard, whatever the image
    check(helm(ROOT / "charts" / DEP, []).returncode == 0, "otel-collector-deployment: the key unset renders with the shipped image")


def schema():
    print("--- 4. schema")
    for chart in (DS, DEP, TS):
        doc = json.loads((ROOT / "charts" / chart / "values.schema.json").read_text())
        node = doc["properties"]["opentelemetry-collector"]["properties"]["config"]["properties"]["exportCollector"]
        check(node.get("additionalProperties") is False and node["type"] == "object", f"{chart}: exportCollector is a closed object")
        check(not schema_has_default(node), f"{chart}: the schema sets no default under exportCollector ({schema_has_default(node)})")
        want = {DS: {"endpoint": "", "auditEndpoint": "", "queueBytes": 4194304}, DEP: {"endpoint": ""}, TS: {"endpoint": "", "queueBytes": 4194304}}[chart]
        check(set(node["properties"]) == set(want), f"{chart}: exportCollector keys {sorted(node['properties'])}")
        check(all(p["type"] == ("integer" if k == "queueBytes" else "string") for k, p in node["properties"].items()), f"{chart}: the endpoints are strings, queueBytes is a whole number")
        vals = yaml.safe_load((ROOT / "charts" / chart / "values.yaml").read_text())["opentelemetry-collector"]["config"]["exportCollector"]
        check(vals == want, f"{chart}: values.yaml carries the defaults ({vals})")


def a2a_undo_controls():
    """The declared 0.1.64 difference (an empty a2a.method is excluded like none) is undone as that one condition, not as a general exception."""
    print("--- the a2a empty-method undo: exactly that condition")
    new = {"a": ["x" + L.A2A_NEW + " y"], "b": {"c": 'attributes["a2a.method"] == "tasks/get"'}}
    old = {"a": ["x" + L.A2A_OLD + " y"], "b": {"c": 'attributes["a2a.method"] == "tasks/get"'}}
    check(L.undo_a2a_empty_method(new) == old, "the new condition is put back to the old one, wherever it stands")
    check(L.undo_a2a_empty_method(old) == old, "a base that has only the old condition is unchanged")
    other = copy.deepcopy(new)
    other["b"]["c"] = 'attributes["a2a.method"] == "tasks/send"'
    check(L.undo_a2a_empty_method(other) != old, "(control) a second difference elsewhere is still a difference")
    third = copy.deepcopy(new)
    third["a"] = ["x" + L.A2A_NEW.replace('== ""', '== "z"') + " y"]
    check(L.undo_a2a_empty_method(third) != old, "(control) a different change to that same condition is still a difference")


def forwarded_chain_undo_controls():
    """The declared 0.1.68 difference (the block that masks source_xff in the console line) is undone as exactly that block."""
    print("--- the forwarded-chain undo: the block that names source_xff only")
    blk = {"context": "log", "conditions": ['IsMatch(body.string, "source_xff")'], "statements": ['replace_pattern(body.string, "(source_xff=)x", "$$1<REDACTED>")']}
    other = {"context": "log", "statements": ['delete_key(attributes, "a")']}
    new = {"processors": {"transform": {"log_statements": [other, blk]}}}
    old = {"processors": {"transform": {"log_statements": [other]}}}
    check(L.undo_forwarded_chain(new) == old, "the block that names source_xff is undone")
    check(L.undo_forwarded_chain(old) == old, "a base without it is unchanged")
    mixed = {"processors": {"transform": {"log_statements": [other, {"context": "log", "statements": blk["statements"] + other["statements"]}]}}}
    check(L.undo_forwarded_chain(mixed) != old, "(control) a block with a statement of this kind among others is still a difference")
    changed = copy.deepcopy(new)
    changed["processors"]["transform"]["log_statements"][1]["statements"] = ['replace_pattern(body.string, "(source_xff=)y", "$$1<REDACTED>")']
    emptied = copy.deepcopy(new)
    emptied["processors"]["transform"]["log_statements"][1]["statements"] = []
    check(L.undo_forwarded_chain(emptied) == old, "a block that an earlier undo left with its condition only is undone")
    check(L.undo_forwarded_chain(changed) == old, "a block changed in its pattern but still naming source_xff only is undone too (the pattern is held by tests/gateway-forwarded-chain-docker.py)")


def gateway_bounds_undo_controls():
    """The declared 0.1.68 difference (the bounds on the gateway's row and the counter labels) is undone as exactly those parts."""
    print("--- the gateway-bounds undo: the block of the bounds, the processor of the labels and its place in the pipeline")
    blk = {"context": "log", "conditions": ['attributes["gateway"] != nil'],
           "statements": ['set(attributes["a2a.method"], Concat([Substring(String(attributes["a2a.method"]), 0, 128), "...TRUNCATED"], "")) where Len(String(attributes["a2a.method"])) > 128',
                          'set(attributes["mcp.session.id"], Substring(SHA256(String(attributes["mcp.session.id"])), 0, 16)) where attributes["mcp.session.id"] != nil']}
    other = {"context": "log", "statements": ['delete_key(attributes, "a")']}
    new = {"processors": {"transform": {"log_statements": [other, blk]}, "transform/gateway-excluded-labels": {"error_mode": "ignore"}},
           "service": {"pipelines": {"logs/gateway-audit-excluded": {"processors": ["memory_limiter", "transform/gateway-excluded-labels"]}}}}
    old = {"processors": {"transform": {"log_statements": [other]}}, "service": {"pipelines": {"logs/gateway-audit-excluded": {"processors": ["memory_limiter"]}}}}
    check(L.undo_gateway_bounds(new) == old, "the block, the processor and its place in the pipeline are undone")
    check(L.undo_gateway_bounds(old) == old, "a base without them is unchanged")
    mixed = copy.deepcopy(new)
    mixed["processors"]["transform"]["log_statements"][1]["statements"].append('delete_key(attributes, "b")')
    check(L.undo_gateway_bounds(mixed) != old, "(control) a block with a statement of another kind among them is still a difference")


def stored_names_undo_controls():
    print("--- the declared stored-names rules (0.1.70), the undo itself")
    block = {"context": "scope", "conditions": [f'name == "{L.FILE_SCOPE}"'], "statements": ['set(version, "")', 'set(name, "")']}
    new = {"processors": {"k8sattributes": {"extract": {"metadata": ["container.image.tag", "container.image.tags"]}}, "transform": {"log_statements": [block, {"context": "log", "statements": ["x"]}]},
                          "transform/image-tag": {"a": 1}, "transform/image-tag-claim": {"b": 1}},
           "service": {"pipelines": {"logs": {"processors": ["transform/image-tag-claim", "k8sattributes", "transform/image-tag", "transform"]}}}}
    old = {"processors": {"k8sattributes": {"extract": {"metadata": ["container.image.tag"]}}, "transform": {"log_statements": [{"context": "log", "statements": ["x"]}]}},
           "service": {"pipelines": {"logs": {"processors": ["k8sattributes", "transform"]}}}}
    check(L.undo_stored_names(new) == old, "the processors, their places, the extraction and the scope block are undone")
    check(L.undo_stored_names(old) == old, "a base without them is unchanged")
    other = copy.deepcopy(new)
    other["processors"]["transform"]["log_statements"][0]["statements"].append('set(name, "x")')
    check(L.undo_stored_names(other) != old, "(control) another statement in the scope block is still a difference")
    lone = {"processors": {"k8sattributes": {"extract": {"metadata": ["container.image.tags"]}}}}
    check(L.undo_stored_names(lone) == lone, "(control) the list extracted without the tag is still a difference")


def gateway_error_fields_undo_controls():
    relay = lambda *extra: {"processors": {"transform/gateway-audit": {"log_statements": [{"context": "log", "statements": ["set(a, 1)", *extra]}]}}}  # noqa: E731
    old, new = relay(), relay(*L.GATEWAY_ERROR_RULES)
    check(L.undo_gateway_error_fields(new) == old, "the statements on the gateway's error fields are undone")
    check(L.undo_gateway_error_fields(old) == old, "a base without them is unchanged")
    check(L.undo_gateway_error_fields(relay(L.GATEWAY_ERROR_RULES[0] + " or true")) != old, "(control) such a statement in another form is still a difference")
    text = (ROOT / "charts" / DS / "values.yaml").read_text()
    check(all(text.count("'" + x + "'") == 1 for x in L.GATEWAY_ERROR_RULES), "the statements stand in the chart exactly once, as written here")


def gateway_scope_name_undo_controls():
    """The rows of the gateway that share a scope (0.1.73): on the chart's own statements, exactly the declared texts go back to those of before."""
    values = yaml.safe_load((ROOT / "charts" / DS / "values.yaml").read_text())["opentelemetry-collector"]["config"]["processors"]
    new = ottl_text.short({"processors": {k: values[k] for k in ("transform", "transform/gateway-audit-classify", "transform/gateway-audit")}})  # as every rendered config is read here
    old = L.undo_gateway_scope_name(new)
    sort, audit = old["processors"]["transform/gateway-audit-classify"]["log_statements"][0]["statements"], old["processors"]["transform/gateway-audit"]["log_statements"]
    check(sort.count(L.GATEWAY_RENAME) == 1 and not any(L.GATEWAY_BOTH_NAMES in x for x in sort), "the statements that sort the rows are put back")
    check(len(audit) == 1 and audit[0]["statements"][-3:-1] == L.GATEWAY_SCOPE_BEFORE and L.GATEWAY_OWN_KEYS not in audit[0]["statements"]
          and all(audit[0]["statements"].count(b) == 1 and a not in audit[0]["statements"] for a, b in L.GATEWAY_REWRITTEN.items()), "the statements of the audit record are put back, each once")
    events = [next(b["statements"] for b in c["processors"]["transform"]["trace_statements"] if b["context"] == "spanevent") for c in (new, old)]
    check(events[0] != events[1] and sorted(events[0]) == sorted(events[1]) and events[1][4].startswith(L.FAILURE_TEXT_KEYS), "on span events the order alone is put back")
    check(L.undo_gateway_scope_name(old) == old, "a base without them is unchanged")

    def planted(what, change):
        other = copy.deepcopy(new)
        change(other["processors"]["transform/gateway-audit"]["log_statements"])
        check(other != new and L.undo_gateway_scope_name(other) != old, f"(control) {what} is still a difference")
    mark = next(a for a in L.GATEWAY_REWRITTEN if ",source_ips" in a)

    def rewrite(groups, a, b):
        groups[0]["statements"] = [y for x in groups[0]["statements"] for y in ([b] if b else []) * (x == a) + [x] * (x != a)]
    planted("the scope's group missing", lambda g: g.pop())
    planted("another name of the scope", lambda g: g[1]["statements"].__setitem__(0, 'set(scope.name, "another")'))
    planted("the mark under another condition", lambda g: rewrite(g, mark, mark.replace('cache["peer"] == nil or ', "")))
    planted("the mark missing", lambda g: rewrite(g, mark, ""))
    planted("another list of own keys", lambda g: rewrite(g, L.GATEWAY_OWN_KEYS, L.GATEWAY_OWN_KEYS.replace("server", "client")))


def wait_for_pods_undo_controls():
    """The declared 0.1.66 difference (the audit copies wait for the list of pods) is undone on the processor without a node filter only."""
    print("--- the wait-for-pods undo: the audit copies' k8sattributes only")
    audit_new = {"processors": {"k8sattributes": {"passthrough": False, "wait_for_metadata": True, "wait_for_metadata_timeout": "30s"}}}
    audit_old = {"processors": {"k8sattributes": {"passthrough": False}}}
    check(L.undo_wait_for_pods(audit_new) == audit_old, "the two wait keys are undone on a k8sattributes without a node filter")
    check(L.undo_wait_for_pods(audit_old) == audit_old, "a base without them is unchanged")
    agent = {"processors": {"k8sattributes": {"filter": {"node_from_env_var": "K8S_NODE_NAME"}, "wait_for_metadata": True}}}
    check(L.undo_wait_for_pods(agent) == agent, "(control) a wait added to the node agent's k8sattributes (it has a node filter) is still a difference")
    other = copy.deepcopy(audit_new)
    other["processors"]["k8sattributes"]["passthrough"] = True
    check(L.undo_wait_for_pods(other) != audit_old, "(control) another difference in the same processor is still a difference")
    third = copy.deepcopy(audit_new)
    third["processors"]["k8sattributes"]["wait_for_metadata_timeout"] = "30s"
    third["processors"]["other"] = {"wait_for_metadata": True}
    check(L.undo_wait_for_pods(third)["processors"]["other"] == {"wait_for_metadata": True}, "(control) the same key on another processor is left alone")


def signal_undo_controls():
    """The declared 0.1.65 difference (the `signal` attribute of the loss counters) is undone as exactly those statements."""
    print("--- the signal attribute undo: exactly the three statements")
    base = {"processors": {"transform/self-loss": {"metric_statements": [{"context": "datapoint", "statements": ['set(attributes["reason"], "refused")']}, {"context": "metric", "statements": ['set(name, "x")']}]}}}
    new = copy.deepcopy(base)
    new["processors"]["transform/self-loss"]["metric_statements"][0]["statements"] += ['set(attributes["signal"], "logs") where IsMatch(metric.name, "_log_records$")', 'set(attributes["signal"], "traces") where IsMatch(metric.name, "_spans$")']
    check(L.undo_signal_attribute(new) == base, "the signal statements are undone to the base")
    check(L.undo_signal_attribute(base) == base, "a base without them is unchanged")
    other = copy.deepcopy(new)
    other["processors"]["transform/self-loss"]["metric_statements"][0]["statements"].append('set(attributes["other"], "y")')
    check(L.undo_signal_attribute(other) != base, "(control) another statement is still a difference")


def release_3_1_203_undo_controls():
    """The declared 0.1.65 differences (rights keys, the source_ips mark, refused requests) are undone as exactly those, nothing more."""
    print("--- the 0.1.65 undo: exactly the declared differences")
    base = {"processors": {"transform": {"log_statements": [{"context": "log", "statements": ['set(attributes["a"], 1)']}]},
                           "transform/gateway-audit": {"log_statements": [{"context": "log", "statements": ['set(cache["gaps"], "x")']}]}},
            "service": {"pipelines": {"logs": {"processors": ["transform"]}}, "telemetry": {"metrics": {"readers": []}}}}
    new = copy.deepcopy(base)
    new["processors"]["transform"]["log_statements"].append({"context": "log", "conditions": ['attributes["event.name"] != "audit"'], "statements": [L.RIGHTS_DELETE + 'x)$")']})
    new["processors"]["transform/gateway-audit"]["log_statements"][0]["statements"].append('set(cache["gaps"], ",source_ips") where attributes["source_xff_omitted"] != nil')
    new["processors"]["filter/self-refused-names"] = {"metrics": {}}
    new["processors"]["transform/self-refused-name"] = {"metric_statements": []}
    new["service"]["pipelines"]["metrics/self-refused"] = {"receivers": ["otlp/self"]}
    new["service"]["telemetry"]["metrics"].update({"level": "detailed", "views": [{"selector": {}}]})
    check(L.undo_audit_release_3_1_203(new) == base, "the three differences are undone to the base")
    check(L.undo_audit_release_3_1_203(base) == base, "a base that has none of them is unchanged")
    other = copy.deepcopy(new)
    other["processors"]["transform"]["log_statements"][0]["statements"].append('set(attributes["b"], 2)')
    check(L.undo_audit_release_3_1_203(other) != base, "(control) a second difference in the same transform is still a difference")
    other = copy.deepcopy(new)
    other["service"]["telemetry"]["metrics"]["level"] = "basic"
    check(L.undo_audit_release_3_1_203(other) != base, "(control) another telemetry level is still a difference")
    other = copy.deepcopy(new)
    other["service"]["pipelines"]["metrics/self-other"] = {"receivers": ["otlp/self"]}
    check(L.undo_audit_release_3_1_203(other) != base, "(control) another pipeline is still a difference")


def main():
    base = base_dir()
    try:
        a2a_undo_controls()
        release_3_1_203_undo_controls()
        signal_undo_controls()
        wait_for_pods_undo_controls()
        stored_names_undo_controls()
        forwarded_chain_undo_controls()
        gateway_bounds_undo_controls()
        gateway_error_fields_undo_controls()
        gateway_scope_name_undo_controls()
        identity()
        if base is not None:
            off_by_default(base)
        on(base)
        guards()
        schema()
    finally:
        if base is not None:
            shutil.rmtree(base, ignore_errors=True)
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
