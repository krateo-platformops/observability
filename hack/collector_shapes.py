"""The shapes the collector charts render in, for the checks that must see every one of them (check-queue-budget.py, check-ottl-set.py).
Needs helm."""
import subprocess

import yaml

import ottl_text

SHIPPER = ["hostAgent.enabled=false", "global.compositionId=c0ffee", "tenantShipper.enabled=true", "tenantShipper.name=child-a", "tenantShipper.tenantNamespace=tenant-a",
           "tenantShipper.childName=a", "tenantShipper.endpoint=ch.tenant-a.svc:9000", "tenantShipper.secretName=tenant-a-credentials"]
# (chart, shape, helm arguments, how many collector configs with a ClickHouse exporter the render must have)
SHAPES = [
    ("otel-collector-daemonset", "default", [], 1),
    ("otel-collector-daemonset", "audit collector", ["--set", "auditCollector.enabled=true"], 2),
    ("otel-collector-daemonset", "audit collector, queue on disk", ["--set", "auditCollector.enabled=true", "--set", "auditCollector.queue.disk.enabled=true"], 2),
    ("otel-collector-daemonset", "security logs", ["-f", "tests/fixtures/security-logs-values.yaml"], 1),
    ("otel-collector-daemonset", "security logs, queue on disk, audit collector", ["-f", "tests/fixtures/security-logs-values.yaml", "--set", "auditCollector.enabled=true",
                                                                                   "--set", "opentelemetry-collector.config.securityLogs.queue.onDisk=true"], 2),
    ("otel-collector-daemonset", "child mode", ["-f", "tests/fixtures/collector-child-values.yaml"], 1),
    ("otel-collector-daemonset", "tenant shipper", [x for v in SHIPPER for x in ("--set", v)], 1),
    ("otel-collector-deployment", "default", [], 1),
    ("otel-collector-tailsampling", "default", [], 1),
    ("otel-collector-gateway", "default", [], 1),
    ("otel-collector-export", "ci values", ["-f", "charts/otel-collector-export/ci/default-values.yaml"], 0),
    ("otel-collector-export", "ci values, listed fields", ["-f", "charts/otel-collector-export/ci/default-values.yaml", "--set", "fields.logs.body=false", "--set", "fields.audit.body=false",
                                                           "--set", "fields.traces.events=false", "--set", "fields.metrics.names[0]=up"], 0),
]


def collector_docs(root, chart, args):
    """The objects of one shape."""
    args = [str(root / a) if args[i - 1:i] == ["-f"] else a for i, a in enumerate(args)]
    r = subprocess.run(["helm", "template", "t", str(root / "charts" / chart), "-n", "krateo-system", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"helm template {chart} {args} failed: {r.stderr[-600:]}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def relays(docs, as_rendered=False):
    """{ConfigMap name: collector config} of the objects, the transform statements in their short form (hack/ottl_text.py) unless as_rendered."""
    load = yaml.safe_load if as_rendered else ottl_text.load
    return {d["metadata"]["name"]: load(d["data"]["relay"]) for d in docs if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {})}
