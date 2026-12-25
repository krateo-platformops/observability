#!/usr/bin/env python3
"""clickhouse.tls of every chart that runs clickhouse-client (hack/templates/_clickhouse-client-tls.tpl): what the render writes. Pure render, no cluster.

Usage: clickhouse-client-tls-render.py <repo> [helm]
Whether the job really connects over 9440 and does its work is shown by tests/clickhouse-client-tls-docker.py (a counted result against a server that only has
the encrypted ports). This checks: off, nothing about TLS is rendered (one named exception: CA_ALWAYS); on, EVERY container that has CH_HOST gets CH_PORT 9440, the CA mount and the client config
mount, the client config is strict, and an enabled switch without a CA name is refused.
"""
import pathlib, subprocess, sys, tempfile
import yaml

ROOT = pathlib.Path(sys.argv[1]).resolve()
HELM = sys.argv[2] if len(sys.argv) > 2 else "helm"
EMPTY = tempfile.mkdtemp()
BAD = []
# chart -> (values key path to the tls block, extra values the chart needs to render its jobs)
CHARTS = {
    "krateo-slo-rollup": ("clickhouse", {}),
    "krateo-portal-rollup": ("clickhouse", {}),
    "krateo-llm-usage-writer": ("clickhouse", {}),
    "krateo-store-backup": ("clickhouse", {}),
    "krateo-observability": ("clickhouseClient", {}),
    "krateo-audit-worm": ("clickhouse", {}),
}


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what)
    if not ok:
        BAD.append(what)


def render(chart, values=None):
    cmd = [HELM, "template", "t", str(ROOT / "charts" / chart), "-n", "ns"]
    ci = ROOT / "charts" / chart / "ci"
    for f in sorted(ci.glob("*.yaml")) if ci.is_dir() else []:
        cmd += ["-f", str(f)]
    if values:
        f = pathlib.Path(EMPTY) / f"{chart}.yaml"
        f.write_text(yaml.safe_dump(values))
        cmd += ["-f", str(f)]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=EMPTY)
    return p.returncode, p.stdout, p.stderr


def pods(docs):
    for d in docs:
        spec = d.get("spec") or {}
        if d["kind"] == "CronJob":
            spec = spec["jobTemplate"]["spec"]
        if d["kind"] in ("CronJob", "Job", "Deployment"):
            yield d, (spec.get("template") or {}).get("spec") or {}


# A chart with ONE pod that carries the CA whatever its switch says (tests/hyperdx-tls-render.py checks that pod itself).
CA_ALWAYS = {"krateo-observability": "HyperDX"}


def has_node_ca(d):
    spec = d["spec"]["template"]["spec"]
    return any(e["name"] == "NODE_EXTRA_CA_CERTS" for c in spec.get("containers") or [] for e in c.get("env") or [])


def optional_ca(d):
    vols = [v for v in d["spec"]["template"]["spec"].get("volumes") or [] if v["name"] == "clickhouse-ca"]
    return len(vols) == 1 and (vols[0].get("configMap") or {}).get("optional") is True


for chart, (key, extra) in CHARTS.items():
    if not (ROOT / "charts" / chart / "templates/_clickhouse-client-tls.tpl").is_file():
        print(f"SKIP {chart}: no copy of the template yet")
        continue
    rc, off, err = render(chart, extra or None)
    check(rc == 0, f"{chart}: default renders {err[:120] if rc else ''}")
    off_docs = [d for d in yaml.safe_load_all(off) if d] if rc == 0 else []
    always = [d for d in off_docs if chart in CA_ALWAYS and d["kind"] == "Deployment" and has_node_ca(d)]
    if chart in CA_ALWAYS:
        check(len(always) == 1 and optional_ca(always[0]), f"{chart}: off, exactly one Deployment ({CA_ALWAYS[chart]}) carries the CA, as an optional volume")
    rest = yaml.safe_dump_all([d for d in off_docs if not any(d is x for x in always)])
    check(bool(off_docs) and "clickhouse-ca" not in rest and "/etc/clickhouse-client" not in off,
          f"{chart}: off, nothing about TLS is rendered" + (f" outside {CA_ALWAYS[chart]}" if chart in CA_ALWAYS else ""))
    on_values = dict(extra)
    on_values[key] = {**(extra.get(key, {})), "tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}}
    rc, on, err = render(chart, on_values)
    check(rc == 0, f"{chart}: on renders {err[:200] if rc else ''}")
    if rc:
        continue
    docs = [d for d in yaml.safe_load_all(on) if d]
    cms = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap"}
    n_with = 0
    for d, pod in pods(docs):
        vols = {v["name"]: v for v in pod.get("volumes", [])}
        for c in (pod.get("initContainers") or []) + (pod.get("containers") or []):
            env = {e["name"]: e for e in c.get("env", [])}
            uses = "CH_HOST" in env
            mounts = {m["name"]: m for m in c.get("volumeMounts", [])}
            if not uses:
                continue
            n_with += 1
            who = f"{chart} {d['kind']} {d['metadata']['name']} container {c['name']}"
            check(env.get("CH_PORT", {}).get("value") == "9440", f"{who}: CH_PORT is 9440")
            check(mounts.get("clickhouse-ca", {}).get("mountPath") == "/etc/clickhouse-ca" and mounts.get("clickhouse-client", {}).get("mountPath") == "/etc/clickhouse-client",
                  f"{who}: the CA and the client config are mounted")
            check(vols.get("clickhouse-ca", {}).get("configMap", {}).get("name") == "internal-ca", f"{who}: the CA volume is the named ConfigMap")
            cmn = vols.get("clickhouse-client", {}).get("configMap", {}).get("name")
            xml = (cms.get(cmn) or {}).get("data", {}).get("config.xml", "")
            check("<secure>true</secure>" in xml and "/etc/clickhouse-ca/ca.crt" in xml and "<verificationMode>strict</verificationMode>" in xml and "<loadDefaultCAFile>false</loadDefaultCAFile>" in xml,
                  f"{who}: the client config is secure, strict, and trusts only the given CA")
    check(n_with > 0, f"{chart}: {n_with} container(s) with a ClickHouse connection were checked")
    bad = dict(extra)
    bad[key] = {**(extra.get(key, {})), "tls": {"enabled": True}}
    rc, _, err = render(chart, bad)
    check(rc != 0 and "caConfigMap.name is empty" in err, f"{chart}: on without a CA name is refused")


# krateo-audit-worm beyond the generic loop above: the seal pod WITHOUT signing (the loop renders the ci values, which sign), and the export's network policy,
# which names the server's port and so must follow the switch.
def audit_worm_extras():
    chart = "krateo-audit-worm"
    if not (ROOT / "charts" / chart / "templates/_clickhouse-client-tls.tpl").is_file():
        return

    def run(values, with_ci):
        cmd = [HELM, "template", "t", str(ROOT / "charts" / chart), "-n", "ns"]
        if with_ci:
            cmd += ["-f", str(ROOT / "charts" / chart / "ci" / "enabled-values.yaml")]
        f = pathlib.Path(EMPTY) / f"aw-{len(values)}-{with_ci}.yaml"
        f.write_text(yaml.safe_dump(values))
        p = subprocess.run(cmd + ["-f", str(f)], capture_output=True, text=True, cwd=EMPTY)
        return p.returncode, [d for d in yaml.safe_load_all(p.stdout) if d], p.stderr

    on = {"clickhouse": {"tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}}}
    for label, vals, ci in (("without signing", on, False), ("export enabled", on, True)):
        rc, docs, err = run(vals, ci)
        check(rc == 0, f"{chart} {label}: on renders {err[:160] if rc else ''}")
        for d, pod in pods(docs):
            vols = {v["name"] for v in pod.get("volumes", [])}
            for c in (pod.get("initContainers") or []) + (pod.get("containers") or []):
                if any(e["name"] == "CH_HOST" for e in c.get("env", [])):
                    mounts = {m["name"] for m in c.get("volumeMounts", [])}
                    check({"clickhouse-ca", "clickhouse-client"} <= mounts and {"clickhouse-ca", "clickhouse-client"} <= vols,
                          f"{chart} {label}: {d['metadata']['name']} container {c['name']} has the CA and the client config in the pod")
    rc, docs, err = run(on, True)
    ports = [pt["port"] for d in docs if d["kind"] == "NetworkPolicy" for r in d["spec"].get("egress", []) for pt in r.get("ports", []) if pt.get("port") not in (53,)]
    check(9440 in ports and 9000 not in ports, f"{chart}: the export's network policy allows the encrypted port and not the plain one with the switch on ({ports})")
    rc, docs, err = run({}, True)
    ports = [pt["port"] for d in docs if d["kind"] == "NetworkPolicy" for r in d["spec"].get("egress", []) for pt in r.get("ports", []) if pt.get("port") not in (53,)]
    check(9000 in ports and 9440 not in ports, f"{chart}: the export's network policy allows the plain port with the switch off ({ports})")


audit_worm_extras()
sys.exit(1 if BAD else 0)
