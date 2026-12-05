#!/usr/bin/env python3
"""otel-collector-daemonset's optional forwarding to the host gateway (0.1.46), by `helm template` only.

  1. default values, and the default child fixture: no otlp/gateway exporter, no metrics/gateway pipeline,
     no resource/sandbox-run-id processor, no `krateoGateway` key left in the collector config;
  2. the gateway child fixture (tests/fixtures/collector-child-gateway-values.yaml): exporter otlp/gateway
     with the endpoint, pipeline metrics/gateway fed by otlp and with the run id processor, exactly one
     pipeline exports to it, and it is a METRICS pipeline (no logs or traces pipeline names the exporter,
     and the pipelines the default child has are unchanged);
  3. the run id processor upserts krateo.sandbox.run_id with the value, and is absent when runId is empty;
  4. runId without an endpoint fails the render (a run id nothing would carry);
  5. the daemonset (not child) render takes the same key and wires the same pipeline;
  6. the gateway-off render is byte for byte the render without the key (the ConfigMap, so pods do not roll);
  7. the per-run sandbox collector (tests/fixtures/collector-sandbox-values.yaml, release name sandbox-collector, run
     namespace bp-sbx-r1): the Service is named sandbox-collector (4317 and 4318), the pod carries the labels the gateway's
     NetworkPolicy peer selects (name opentelemetry-collector, instance sandbox-collector), and it forwards to the gateway
     with the run id. Control: the same release without the fixture's fullnameOverride names its Service differently.
  8. forward-only (krateoGateway.forwardOnly, the sandbox fixture): no exporter whose name starts with clickhouse, only
     otlp/gateway exported to, one pipeline `metrics` exporting only to it, no logs or traces pipeline; refused without an
     endpoint and with a log/host/kubelet preset on. Negative control: without the flag the clickhouse exporters and the
     logs pipelines are present, and the vcluster child shape (gateway fixture) still has its clickhouse exporters.
Controls: the checks above are run against a render where the exporter IS present, so a check that cannot
fail is seen (check 1's predicate finds the exporter in the gateway fixture).

Run: python3 tests/collector-gateway-render.py [repo-root]   (needs helm and PyYAML; the chart's subchart is vendored under charts/, nothing is downloaded)
"""
import pathlib
import subprocess
import sys

import yaml
from vendored import require as require_vendored

CHART = "charts/otel-collector-daemonset"
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def render(root, *args):
    require_vendored(str(root / CHART))
    r = subprocess.run(["helm", "template", "otel-collector-daemonset", str(root / CHART), "-n", "krateo-system", *args],
                       capture_output=True, text=True)
    return r


def relay(r):
    for d in yaml.safe_load_all(r.stdout):
        if d and d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}):
            return yaml.safe_load(d["data"]["relay"])
    return None


def gateway_bits(cfg):
    exp = cfg["exporters"].get("otlp/gateway")
    pipes = {n: p for n, p in cfg["service"]["pipelines"].items() if "otlp/gateway" in (p.get("exporters") or [])}
    proc = cfg["processors"].get("resource/sandbox-run-id")
    return exp, pipes, proc


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    child = str(root / "tests/fixtures/collector-child-values.yaml")
    gw = str(root / "tests/fixtures/collector-child-gateway-values.yaml")

    rd = render(root)
    rc = render(root, "-f", child)
    rg = render(root, "-f", gw)
    for name, r in (("default", rd), ("default child", rc), ("gateway child", rg)):
        check(r.returncode == 0, f"{name} renders" + ("" if r.returncode == 0 else f": {r.stderr[-300:]}"))
    if failures:
        return 1
    cd, cc, cg = relay(rd), relay(rc), relay(rg)

    print("== 1. off by default")
    for name, cfg in (("default", cd), ("default child", cc)):
        exp, pipes, proc = gateway_bits(cfg)
        check(exp is None and not pipes and proc is None and "metrics/gateway" not in cfg["service"]["pipelines"],
              f"{name}: no otlp/gateway exporter, no pipeline into it, no run id processor")
        check("krateoGateway" not in cfg, f"{name}: no krateoGateway key in the collector config")
    check("krateoGateway" not in yaml.safe_dump(cd) and "krateoGateway" not in yaml.safe_dump(cc), "the key is not rendered anywhere in the ConfigMap")

    print("== 2. on: exporter, one metrics pipeline")
    exp, pipes, proc = gateway_bits(cg)
    check(exp is not None and exp["endpoint"] == "krateo-otel-gateway.krateo-system.svc:4317" and exp["tls"] == {"insecure": True},
          "otlp/gateway has the endpoint and plaintext TLS (control: this predicate finds the exporter here and not above)")
    check(list(pipes) == ["metrics/gateway"], f"exactly one pipeline exports to the gateway, metrics/gateway ({list(pipes)})")
    p = pipes.get("metrics/gateway", {})
    check(p.get("receivers") == ["otlp"] and p.get("exporters") == ["otlp/gateway"], "metrics/gateway: otlp in, otlp/gateway out")
    check(p.get("processors") == ["memory_limiter", "resource/sandbox-run-id", "batch"], f"metrics/gateway processors ({p.get('processors')})")
    check(not [n for n in pipes if not n.startswith("metrics")], "no logs or traces pipeline exports to the gateway")
    others = {n: v for n, v in cg["service"]["pipelines"].items() if n != "metrics/gateway"}
    check(others == cc["service"]["pipelines"], "every other pipeline is exactly the default child's")
    check(cg["receivers"] == cc["receivers"] and {k: v for k, v in cg["exporters"].items() if k != "otlp/gateway"} == cc["exporters"],
          "receivers and the other exporters are the default child's")

    print("== 3. the run id processor")
    check(proc == {"attributes": [{"key": "krateo.sandbox.run_id", "value": "r1", "action": "upsert"}]},
          f"resource/sandbox-run-id upserts krateo.sandbox.run_id=r1 ({proc})")
    r_noid = render(root, "-f", gw, "--set", "opentelemetry-collector.config.krateoGateway.runId=")
    c_noid = relay(r_noid) if r_noid.returncode == 0 else None
    exp2, pipes2, proc2 = gateway_bits(c_noid) if c_noid else (None, {}, "render failed")
    check(exp2 is not None and proc2 is None and pipes2["metrics/gateway"]["processors"] == ["memory_limiter", "batch"],
          "runId empty: the exporter and pipeline stay, the run id processor is absent")

    print("== 4. a run id with no endpoint is refused")
    r_bad = render(root, "-f", child, "--set", "opentelemetry-collector.config.krateoGateway.runId=r9")
    check(r_bad.returncode != 0 and "krateoGateway.endpoint is empty" in r_bad.stderr, "runId without endpoint fails the render naming the endpoint")

    print("== 5. the daemonset takes the same key")
    r_ds = render(root, "--set", "opentelemetry-collector.config.krateoGateway.endpoint=gw.example:4317")
    c_ds = relay(r_ds) if r_ds.returncode == 0 else None
    check(c_ds is not None and list(gateway_bits(c_ds)[1]) == ["metrics/gateway"] and gateway_bits(c_ds)[2] is None,
          "daemonset render: one metrics/gateway pipeline, no run id processor")

    print("== 6. off = byte for byte")
    r_plain = render(root, "--set", "opentelemetry-collector.config.krateoGateway.endpoint=")
    check(r_plain.stdout == rd.stdout, "an explicit empty endpoint renders exactly the default")

    print("== 7. the per-run sandbox collector: Service name and pod labels")
    sbx = ["-f", str(root / "tests/fixtures/collector-sandbox-values.yaml")]

    def sbx_render(*extra):
        require_vendored(str(root / CHART))
        return subprocess.run(["helm", "template", "sandbox-collector", str(root / CHART), "-n", "bp-sbx-r1", *extra],
                              capture_output=True, text=True)
    r_sbx = sbx_render(*sbx)
    check(r_sbx.returncode == 0, "the sandbox fixture renders" + ("" if r_sbx.returncode == 0 else f": {r_sbx.stderr[-300:]}"))
    if r_sbx.returncode == 0:
        docs = [d for d in yaml.safe_load_all(r_sbx.stdout) if d]
        svc = [d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == "sandbox-collector"]
        check(len(svc) == 1 and svc[0]["metadata"]["namespace"] == "bp-sbx-r1"
              and sorted(p["port"] for p in svc[0]["spec"]["ports"]) == [4317, 4318],
              "Service sandbox-collector in bp-sbx-r1 with ports 4317 and 4318")
        dep = next(d for d in docs if d["kind"] == "Deployment")
        lab = dep["spec"]["template"]["metadata"]["labels"]
        check(lab.get("app.kubernetes.io/name") == "opentelemetry-collector" and lab.get("app.kubernetes.io/instance") == "sandbox-collector",
              f"the pod labels are name opentelemetry-collector and instance sandbox-collector ({lab})")
        c_sbx = relay(r_sbx)
        exp_s, pipes_s, proc_s = gateway_bits(c_sbx)
        check(exp_s is not None and list(pipes_s) == ["metrics"] and proc_s is not None
              and proc_s["attributes"][0]["value"] == "r1", "it forwards to the gateway, one metrics pipeline, run id r1")
    r_nof = sbx_render("-f", gw)
    names_nof = sorted(d["metadata"]["name"] for d in yaml.safe_load_all(r_nof.stdout) if d and d["kind"] == "Service") if r_nof.returncode == 0 else []
    check("sandbox-collector" not in names_nof and "sandbox-collector-opentelemetry-collector" in names_nof,
          f"control: without the fullnameOverride the Service is not sandbox-collector ({names_nof})")

    print("== 8. forward-only: no ClickHouse exporter at all")
    if r_sbx.returncode == 0:
        exps = list(c_sbx["exporters"])
        pl = c_sbx["service"]["pipelines"]
        check(exps == ["otlp/gateway"] and not [e for e in exps if e.startswith("clickhouse")],
              f"no exporter whose name starts with clickhouse ({exps})")
        check(list(pl) == ["metrics"] and pl["metrics"]["exporters"] == ["otlp/gateway"] and pl["metrics"]["receivers"] == ["otlp"],
              f"one pipeline, metrics, otlp in and only otlp/gateway out ({pl})")
        check(not [n for n in pl if n.split("/")[0] in ("logs", "traces")], "no logs or traces pipeline")
        check(not any(e.startswith("clickhouse") for p_ in pl.values() for e in p_["exporters"]), "no pipeline names a clickhouse exporter")
        check("clickhouse" not in yaml.safe_dump(c_sbx).lower().replace("otel-collector", ""), "the word clickhouse is nowhere in the collector config")
    r_off = sbx_render("-f", gw, "--set", "opentelemetry-collector.fullnameOverride=sandbox-collector")
    c_off = relay(r_off) if r_off.returncode == 0 else None
    check(c_off is not None and "clickhouse" in c_off["exporters"] and "clickhouse/audit" in c_off["exporters"]
          and any(n.startswith("logs") for n in c_off["service"]["pipelines"]),
          "control: without forwardOnly the clickhouse exporters and the logs pipelines are present")
    check(c_off is not None and gateway_bits(c_off)[1].keys() == {"metrics/gateway"} and "metrics" in c_off["service"]["pipelines"],
          "control: the child shape keeps its own metrics pipeline next to metrics/gateway")
    r_fo_noep = render(root, "-f", child, "--set", "opentelemetry-collector.config.krateoGateway.forwardOnly=true")
    check(r_fo_noep.returncode != 0 and "forwardOnly is set but krateoGateway.endpoint is empty" in r_fo_noep.stderr,
          "forwardOnly without an endpoint fails the render")
    r_fo_preset = sbx_render(*sbx, "--set", "opentelemetry-collector.presets.logsCollection.enabled=true")
    check(r_fo_preset.returncode != 0 and "forwardOnly" in r_fo_preset.stderr and "logsCollection" in r_fo_preset.stderr,
          "forwardOnly with logsCollection on fails the render naming the preset")

    r_env = sbx_render(*sbx, "--set-json", 'opentelemetry-collector.extraEnvs=[{"name":"CH_USERNAME","valueFrom":{"secretKeyRef":{"name":"otel-clickhouse-credentials","key":"username"}}}]')
    check(r_env.returncode != 0 and "extraEnvs" in r_env.stderr and "CH_USERNAME" in r_env.stderr,
          "forwardOnly with a ClickHouse credential in extraEnvs fails the render")
    if r_sbx.returncode == 0:
        dep_s = next(d for d in yaml.safe_load_all(r_sbx.stdout) if d and d["kind"] == "Deployment")
        envs = [e["name"] for c in dep_s["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])]
        check("CH_USERNAME" not in envs and "CH_PASSWORD" not in envs and "otel-clickhouse-credentials" not in r_sbx.stdout,
              f"the sandbox Deployment reads no ClickHouse Secret ({envs})")

    print("== 9. forward-only renders no cluster-scoped object")
    if r_sbx.returncode == 0:
        objs = [d for d in yaml.safe_load_all(r_sbx.stdout) if d]
        kinds = sorted(d["kind"] for d in objs)
        cluster_kinds = {"ClusterRole", "ClusterRoleBinding", "PriorityClass", "Namespace", "CustomResourceDefinition",
                         "StorageClass", "PersistentVolume", "IngressClass", "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration"}
        check(not [k for k in kinds if k in cluster_kinds], f"the sandbox fixture renders no cluster-scoped kind ({kinds})")
        check(all(d["metadata"].get("namespace") == "bp-sbx-r1" for d in objs),
              "every rendered object is namespaced, in the run namespace bp-sbx-r1: "
              f"{[d['kind'] + '/' + d['metadata']['name'] for d in objs if d['metadata'].get('namespace') != 'bp-sbx-r1']} are not")
    for val, other in (("presets.kubernetesAttributes.enabled", "clusterRole.create"), ("clusterRole.create", "presets.kubernetesAttributes.enabled")):
        r_cl = sbx_render(*sbx, "--set", f"opentelemetry-collector.{val}=true")
        err = r_cl.stderr
        check(r_cl.returncode != 0 and "forwardOnly is set" in err and f"opentelemetry-collector.{val} is true" in err
              and "opentelemetry-collector.presets.kubernetesAttributes.enabled to false" in err
              and "opentelemetry-collector.clusterRole.create to false" in err,
              f"forwardOnly with {val} left on fails the render and names both values to set to false")
    r_cl = sbx_render(*sbx, "--set", "opentelemetry-collector.clusterRole.create=true", "--set", "opentelemetry-collector.presets.kubernetesAttributes.enabled=true")
    check(r_cl.returncode != 0 and "presets.kubernetesAttributes.enabled and opentelemetry-collector.clusterRole.create is true" in r_cl.stderr,
          "both left on: the message names both")
    r_noforward = sbx_render("-f", gw, "--set", "opentelemetry-collector.fullnameOverride=sandbox-collector")
    check(r_noforward.returncode == 0 and "kind: ClusterRole" in r_noforward.stdout,
          "control: without forwardOnly the child shape still renders its ClusterRole (the guard is forward-only's)")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
