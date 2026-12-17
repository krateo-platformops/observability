#!/usr/bin/env python3
"""Render tests of the export copy (opentelemetry-collector.config.exportCollector) in the three sender charts:
otel-collector-daemonset, otel-collector-deployment, otel-collector-tailsampling. No containers.

  1. OFF BY DEFAULT: with the key unset (or its endpoint empty) every chart renders byte for byte what the branch point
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
import export_senders_lib as L  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
FAILS = []
EP, AUD = "krateo-otel-export.krateo-system.svc:4317", "krateo-otel-export.krateo-system.svc:4319"
DS, DEP, TS = "otel-collector-daemonset", "otel-collector-deployment", "otel-collector-tailsampling"
FIX = ROOT / "tests" / "fixtures"
DS_PIPES = ["logs", "logs/gateway", "logs/otlp-sources", "metrics", "metrics/slo", "metrics/agentgateway", "metrics/clickhouse",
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


def relay(r, name_part=None):
    return L.relay_of(docs_of(r), name_part)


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
    for k in [k for k in cfg.get("exporters", {}) if k.startswith("otlp/export")]:
        del cfg["exporters"][k]
    for p in cfg["service"]["pipelines"].values():
        p["exporters"] = [e for e in p["exporters"] if not e.startswith("otlp/export")]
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


def off_by_default(base):
    print("--- 1. off by default: byte-identical to the branch point")
    ds_values = {
        "default": [],
        "explicit empty key": [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": "", "auditEndpoint": ""}}}}],
        "child (mode: deployment)": [FIX / "collector-child-values.yaml"],
        "child with gateway forwarding": [FIX / "collector-child-gateway-values.yaml"],
        "forward-only sandbox": [FIX / "collector-sandbox-values.yaml"],
        "extra OTLP log sources": [FIX / "collector-otlp-sources-values.yaml"],
        "auditCollector enabled": [{"auditCollector": {"enabled": True}}],
        "tenant shipper": [{"hostAgent": {"enabled": False}, "global": {"compositionId": "c0ffee"},
                            "tenantShipper": {"enabled": True, "name": "child-a", "tenantNamespace": "tenant-a", "childName": "a",
                                              "endpoint": "ch.tenant-a.svc:9000", "secretName": "tenant-a-credentials"}}],
    }
    cases = [(DS, name, v) for name, v in ds_values.items()]
    cases += [(DEP, "default", []), (DEP, "explicit empty key", [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": ""}}}}]),
              (TS, "default", []), (TS, "explicit empty key", [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": ""}}}}])]
    for chart, name, vals in cases:
        # The branch point has no exportCollector key: a values file that sets it empty is compared with ITS default render.
        old_vals = [] if name == "explicit empty key" else vals
        new, old = helm(ROOT / "charts" / chart, vals), helm(base / "charts" / chart, old_vals)
        if new.returncode != 0 or old.returncode != 0:
            check(False, f"{chart} [{name}]: render failed (new rc {new.returncode}, old rc {old.returncode}): {new.stderr[-200:]}{old.stderr[-200:]}")
            continue
        a, b = norm(new.stdout, version(ROOT / "charts" / chart)), norm(old.stdout, version(base / "charts" / chart))
        check(a == b, f"{chart} [{name}]: renders byte for byte what the branch point rendered ({len(a.splitlines())} lines)")
    for chart in (DS, DEP, TS):
        check(version(ROOT / "charts" / chart) != version(base / "charts" / chart),
              f"{chart}: the chart version moved ({version(base / 'charts' / chart)} -> {version(ROOT / 'charts' / chart)})")


def on(base):
    print("--- 2. on: exactly the intended pipelines gained the exporter")
    chart = ROOT / "charts" / DS
    off = relay(helm(chart, [SOURCES]))
    for label, vals, want_audit in (("endpoint", merge(ex(), SOURCES), False), ("endpoint + auditEndpoint", merge(ex(audit=AUD), SOURCES), True)):
        r = helm(chart, [vals])
        check(r.returncode == 0, f"{DS} [{label}] renders" + ("" if r.returncode == 0 else ": " + r.stderr[-300:]))
        if r.returncode:
            continue
        cfg = relay(r)
        g, changed = gained(cfg, off)
        want = {p: ["otlp/export"] for p in DS_PIPES}
        if want_audit:
            want.update({p: ["otlp/export-audit"] for p in DS_AUDIT})
        check(g == want, f"{DS} [{label}] pipelines that gained an exporter: {json.dumps(g, sort_keys=True)}" + ("" if g == want else f"; wanted {json.dumps(want, sort_keys=True)}"))
        check(not changed, f"{DS} [{label}] no pipeline changed in any other way ({changed})")
        check("traces" not in g and "traces/slo" not in g, f"{DS} [{label}] the traces pipelines gained nothing (traces leave through the tail sampler)")
        check(strip_export(cfg) == off, f"{DS} [{label}] with the otlp/export* exporters taken out the config equals the key-unset config")
        e = cfg["exporters"]["otlp/export"]
        check(e == {"endpoint": EP, "tls": {"insecure": True}, "timeout": "2s", "retry_on_failure": {"enabled": False},
                    "sending_queue": {"enabled": True, "queue_size": 100}}, f"{DS} [{label}] exporter otlp/export: {json.dumps(e, sort_keys=True)}")
        check(("otlp/export-audit" in cfg["exporters"]) == want_audit, f"{DS} [{label}] exporter otlp/export-audit is declared only with auditEndpoint")
        ae = cfg["exporters"].get("otlp/export-audit")
        if ae:
            check(ae["endpoint"] == AUD and ae["retry_on_failure"] == {"enabled": False} and ae["tls"] == {"insecure": True},
                  f"{DS} [{label}] otlp/export-audit dials the audit port, plaintext, no retry")
        check("exportCollector" not in yaml.safe_dump(cfg), f"{DS} [{label}] the chart-own key does not reach the collector config")
        declared = set(cfg["exporters"]) | set(cfg.get("connectors", {}))
        check(all(e in declared for p in cfg["service"]["pipelines"].values() for e in p["exporters"]), f"{DS} [{label}] every exporter a pipeline names is declared")
    # without the extra-sources list there is no logs/otlp-sources pipeline to gain it
    cfg = relay(helm(chart, [ex()]))
    check("logs/otlp-sources" not in cfg["service"]["pipelines"], f"{DS}: no logs/otlp-sources pipeline unless extraOtlpLogSources makes it")
    # the replicated audit collector is cut out of the same config
    r = helm(chart, [merge(ex(audit=AUD), {"auditCollector": {"enabled": True}})])
    check(r.returncode == 0, f"{DS} [auditCollector enabled] renders")
    if r.returncode == 0:
        ac = relay(r, "-audit")
        pp = ac["service"]["pipelines"]
        check(pp["logs/gateway"]["exporters"] == ["clickhouse", "otlp/export"], f"audit collector: logs/gateway forwards the gateway access log ({pp['logs/gateway']['exporters']})")
        check(pp["logs/audit"]["exporters"] == ["clickhouse/audit", "otlp/export-audit"] and pp["logs/gateway-audit"]["exporters"] == ["clickhouse/audit", "otlp/export-audit"],
              "audit collector: logs/audit and logs/gateway-audit forward to the audit port")
        check(pp["metrics/gateway-audit-excluded"]["exporters"] == ["clickhouse/metrics", "otlp/export"], "audit collector: the counter pipelines forward too")
        check(all(e in ac["exporters"] or e in ac.get("connectors", {}) for p in pp.values() for e in p["exporters"]), "audit collector: every exporter its pipelines name is declared")
        r2 = helm(chart, [merge(ex(), {"auditCollector": {"enabled": True}})])
        ac2 = relay(r2, "-audit")
        check(ac2["service"]["pipelines"]["logs/audit"]["exporters"] == ["clickhouse/audit"], "audit collector without auditEndpoint: logs/audit forwards nothing")

    print("--- 2b. deployment and tailsampling")
    for chart_name, pipes, extra_vals in ((DEP, ["logs", "logs/definitions", "metrics"], {"opentelemetry-collector": {"image": {"repository": "otel/opentelemetry-collector-contrib", "tag": "0.158.0"}}}),
                                          (TS, ["traces"], {})):
        c = ROOT / "charts" / chart_name
        off = relay(helm(c, [extra_vals] if extra_vals else []))
        r = helm(c, [merge(ex(), extra_vals)])
        check(r.returncode == 0, f"{chart_name} renders with the key set" + ("" if r.returncode == 0 else ": " + r.stderr[-300:]))
        if r.returncode:
            continue
        cfg = relay(r)
        g, changed = gained(cfg, off)
        check(g == {p: ["otlp/export"] for p in pipes}, f"{chart_name} pipelines that gained otlp/export: {json.dumps(g, sort_keys=True)}")
        check(not changed and strip_export(cfg) == off, f"{chart_name} nothing else changed (with otlp/export taken out the config equals the key-unset config)")
        check(cfg["exporters"]["otlp/export"] == {"endpoint": EP, "tls": {"insecure": True}, "timeout": "2s", "retry_on_failure": {"enabled": False},
                                                  "sending_queue": {"enabled": True, "queue_size": 100}}, f"{chart_name} exporter otlp/export as the contract says")
        check("exportCollector" not in yaml.safe_dump(cfg), f"{chart_name} the chart-own key does not reach the collector config")
        for p in pipes:
            check(cfg["service"]["pipelines"][p]["exporters"][-1] == "otlp/export" and len(cfg["service"]["pipelines"][p]["exporters"]) == 2,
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
    fails("audit endpoint on a chart that has no audit path", DEP, [{"opentelemetry-collector": {"config": {"exportCollector": {"endpoint": EP, "auditEndpoint": AUD}}}}], "auditEndpoint")
    fails("the Krateo collector image has no otlp exporter", DEP, [ex()], "no otlp exporter", "ghcr.io/krateo-platformops/otel-collector:")
    nobatch = lambda procs: {"opentelemetry-collector": {"config": {"service": {"pipelines": {"traces": {"processors": procs}}}}}}  # noqa: E731
    fails("a forwarded pipeline that does not end in batch", TS, [ex(), nobatch(["memory_limiter", "tail_sampling"])],
          "pipeline traces does not end its processors in batch", "written twice")
    check(helm(ROOT / "charts" / TS, [nobatch(["memory_limiter", "tail_sampling"])]).returncode == 0,
          "otel-collector-tailsampling: the same pipeline without batch renders while the key is unset (the guard belongs to the export copy)")
    # the guard names the image, not the chart: another image, or a newer Krateo build, passes
    r = helm(ROOT / "charts" / DEP, [ex(), {"opentelemetry-collector": {"image": {"tag": "1.0.11"}}}])
    check(r.returncode == 0, "otel-collector-deployment: a Krateo collector build newer than 1.0.10 is not refused by the image guard" + ("" if r.returncode == 0 else ": " + r.stderr[-200:]))
    # the key unset never trips a guard, whatever the image
    check(helm(ROOT / "charts" / DEP, []).returncode == 0, "otel-collector-deployment: the key unset renders with the shipped image")


def schema():
    print("--- 4. schema")
    for chart in (DS, DEP, TS):
        doc = json.loads((ROOT / "charts" / chart / "values.schema.json").read_text())
        node = doc["properties"]["opentelemetry-collector"]["properties"]["config"]["properties"]["exportCollector"]
        check(node.get("additionalProperties") is False and node["type"] == "object", f"{chart}: exportCollector is a closed object")
        check(not schema_has_default(node), f"{chart}: the schema sets no default under exportCollector ({schema_has_default(node)})")
        want = {"endpoint", "auditEndpoint"} if chart == DS else {"endpoint"}
        check(set(node["properties"]) == want, f"{chart}: exportCollector keys {sorted(node['properties'])}")
        check(all(p["type"] == "string" for p in node["properties"].values()), f"{chart}: both keys are typed strings")
        vals = yaml.safe_load((ROOT / "charts" / chart / "values.yaml").read_text())["opentelemetry-collector"]["config"]["exportCollector"]
        check(vals == {k: "" for k in want}, f"{chart}: values.yaml carries the defaults ({vals})")


def main():
    base = base_dir()
    try:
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
