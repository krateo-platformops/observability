#!/usr/bin/env python3
"""config.clickhouseTls of otel-collector-daemonset: every ClickHouse exporter moves together, the CA is mounted, a lone ca_pem is refused.

Usage: collector-clickhouse-tls-render.py <repo> [helm]   (pure render, no cluster). Whether a record arrives over the encrypted port is
shown by tests/clickhouse-tls-changeover-kind.py with a counted record; this only checks what the chart writes.
"""
import subprocess, sys, tempfile, pathlib, yaml

ROOT = pathlib.Path(sys.argv[1]).resolve()
HELM = sys.argv[2] if len(sys.argv) > 2 else "helm"
CHART = ROOT / "charts/otel-collector-daemonset"
EMPTY = tempfile.mkdtemp()
BAD = []


def render(*sets, values=None):
    cmd = [HELM, "template", "t", str(CHART), "-n", "ns", "--set", "auditCollector.enabled=true"]
    for s in sets:
        cmd += ["--set", s]
    if values:
        f = pathlib.Path(EMPTY) / "v.yaml"
        f.write_text(yaml.safe_dump(values))
        cmd += ["-f", str(f)]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=EMPTY)
    return p.returncode, p.stdout, p.stderr


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what)
    if not ok:
        BAD.append(what)


def exporters(out):
    res = {}
    for d in yaml.safe_load_all(out):
        if d and d["kind"] == "ConfigMap":
            for t in d["data"].values():
                c = yaml.safe_load(t)
                if isinstance(c, dict) and "exporters" in c:
                    res[d["metadata"]["name"]] = {n: e for n, e in c["exporters"].items() if n == "clickhouse" or n.startswith("clickhouse/")}
    return res


SW = {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}}}   # the switch and nothing else: the chart's own lists carry the rest
GW_ENV = [{"name": "CH_USERNAME", "valueFrom": {"secretKeyRef": {"name": "gateway-writer", "key": "username"}}},
          {"name": "CH_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "gateway-writer", "key": "password"}}},
          {"name": "CH_ENDPOINT", "value": "tcp://$(CH_USERNAME):$(CH_PASSWORD)@h.ns.svc:9440?secure=true"}]   # a hand-made encrypted entry is kept as it is


def switch_only(chart, **more):
    v = {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True, **more}}}}
    return v


def pod_of(out, kind):
    return next(d["spec"]["template"]["spec"] for d in yaml.safe_load_all(out) if d and d["kind"] == kind)


rc, off, _ = render()
check(rc == 0, "default renders")
check(all(":9000" in e["endpoint"] and "secure" not in e["endpoint"] for ex in exporters(off).values() for e in ex.values()), "off: every endpoint is still the plain one")
rc, on, err = render(values=SW)
check(rc == 0, "on, with only the switch, renders: " + err[:200])
ex = exporters(on)
check(len(ex) == 2 and all(len(v) >= 3 for v in ex.values()), f"on: agent and audit collector each carry all their ClickHouse exporters ({ {k: sorted(v) for k, v in ex.items()} })")
check(all(e["endpoint"].endswith(":9440?secure=true") and e["tls"]["ca_file"] == "/etc/clickhouse-ca/ca.crt" for v in ex.values() for e in v.values()),
      "on: EVERY exporter of both configs moved together (9440, secure=true, ca_file)")
for d in yaml.safe_load_all(on):
    if d and d["kind"] == "Deployment":
        s_ = d["spec"]["template"]["spec"]
        check([v["name"] for v in s_["volumes"]].count("clickhouse-ca") == 1 and [m["name"] for m in s_["containers"][0]["volumeMounts"]].count("clickhouse-ca") == 1,
              "on: the audit collector mounts the CA once")
rc, _, err = render(values={"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraVolumes": [], "extraVolumeMounts": []}})
check(rc != 0 and "does not mount the CA" in err and "REPLACES" in err, "on with the agent's lists emptied: refused with the lines to add, saying that a list you set replaces the chart's")
rc, _, err = render(values={"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": ""}}}}})
check(rc != 0 and "caConfigMap.name is empty" in err, "on without a CA ConfigMap name: refused")
rc, _, err = render(values={"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": "other-ca"}}}}})
check(rc != 0 and "does not mount the CA" in err and "other-ca" in err and "krateo-internal-ca" in err, "on with a ConfigMap name the pod's default volume does not carry: refused, naming both")
rc, _, err = render(values={"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": "other-ca"}}},
                                                        "extraVolumes": [{"name": "clickhouse-ca", "configMap": {"name": "other-ca"}}],
                                                        "extraVolumeMounts": [{"name": "clickhouse-ca", "mountPath": "/etc/clickhouse-ca", "readOnly": True}]}})
check(rc == 0, "on with another ConfigMap name and both lists set to match: renders" + ("" if rc == 0 else f": {err[:200]}"))
mixed = {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}, "exporters": {"clickhouse/audit": {"endpoint": "tcp://h.ns.svc:9440?secure=true"}}}}}
rc, _, err = render(values=mixed)
check(rc != 0 and "clickhouse/audit" in err and "move together" in err, "one exporter already moved by hand while the switch is on: refused")
# THE CONTROL: ca_pem alone is accepted by the exporter and ignored, so nothing arrives; the chart must refuse it, switch or no switch.
rc, _, err = render(values={"opentelemetry-collector": {"config": {"exporters": {"clickhouse": {"tls": {"ca_pem": "x"}}}}}})
check(rc != 0 and "ca_pem" in err, "control: tls.ca_pem alone is refused")
rc, _, _ = render(values={"opentelemetry-collector": {"config": {"exporters": {"clickhouse": {"tls": {"ca_pem": "x", "ca_file": "/c"}}}}}})
check(rc == 0, "ca_pem together with ca_file is accepted")


# ---- the three other collector charts: same value name, same guard, same refusal; their pods come from the upstream subchart
def render_chart(chart, values=None):
    cmd = [HELM, "template", "t", str(ROOT / "charts" / chart), "-n", "ns"]
    if values:
        f = pathlib.Path(EMPTY) / f"{chart}.yaml"
        f.write_text(yaml.safe_dump(values))
        cmd += ["-f", str(f)]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=EMPTY)
    return p.returncode, p.stdout, p.stderr


def exporters_of(chart_out):
    return [e for ex in exporters(chart_out).values() for e in ex.values()]


ALL = ("otel-collector-daemonset", "otel-collector-deployment", "otel-collector-tailsampling", "otel-collector-gateway")
KIND = {"otel-collector-daemonset": "DaemonSet"}
for chart, want in (("otel-collector-deployment", {"clickhouse", "clickhouse/metrics"}), ("otel-collector-tailsampling", {"clickhouse"}),
                    ("otel-collector-gateway", {"clickhouse"})):
    ADDR = chart == "otel-collector-deployment"   # its default image is the Krateo build, whose exporter reads TLS from the address only
    rc, off, err = render_chart(chart)
    check(rc == 0, f"{chart}: default renders")
    got = exporters(off)
    names = {n for ex in got.values() for n in ex}
    check(names == want, f"{chart}: the ClickHouse exporters are {sorted(want)} (found {sorted(names)})")
    check("secure=true" not in off and all("tls" not in e for e in exporters_of(off)), f"{chart}: off, no exporter has a tls key or the encrypted port")
    pod = pod_of(off, "Deployment")
    vol = next((v for v in pod["volumes"] if v["name"] == "clickhouse-ca"), None)
    check(vol is not None and vol["configMap"] == {"name": "krateo-internal-ca", "optional": True}, f"{chart}: off, the pod carries the CA volume as an OPTIONAL ConfigMap (nothing changes while it is missing)")
    rc, on, err = render_chart(chart, switch_only(chart))
    check(rc == 0, f"{chart}: on, with the switch (and for the gateway its endpoint entry) and nothing else, renders: {err[:200]}")
    es = exporters_of(on)
    if ADDR:
        check(es and all("tls" not in e for e in es), f"{chart}: on with the Krateo image (exporter v0.118.0): NO tls key on any exporter (that exporter refuses the key at start)")
    else:
        check(es and all(e["tls"]["ca_file"] == "/etc/clickhouse-ca/ca.crt" for e in es), f"{chart}: on, EVERY exporter has the CA file")
    check(es and all(("secure=true" in e["endpoint"] and ":9440" in e["endpoint"]) or e["endpoint"].startswith("${env:") for e in es), f"{chart}: on, every endpoint is the encrypted one (or an env reference whose entry is checked)")
    pod = pod_of(on, "Deployment")
    c0 = pod["containers"][0]
    envn = [e["name"] for e in c0["env"]]
    check("CH_USERNAME" in envn and "CH_PASSWORD" in envn and any(m["name"] == "clickhouse-ca" and m["mountPath"] == "/etc/clickhouse-ca" for m in c0["volumeMounts"]),
          f"{chart}: on, the pod is COMPLETE with only the switch: the database login entries and the CA mount are there")
    if ADDR:
        check("SSL_CERT_FILE" in envn, f"{chart}: on, the pod has SSL_CERT_FILE from the chart's own list")
    rc, _, err = render_chart(chart, {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraVolumes": [], "extraVolumeMounts": []}})
    check(rc != 0 and "does not mount the CA" in err and "REPLACES" in err, f"{chart}: on with the volume lists emptied: refused with the lines to add, saying a list you set replaces the chart's")
    rc, _, err = render_chart(chart, switch_only(chart, caConfigMap={"name": ""}))
    check(rc != 0, f"{chart}: on without a CA ConfigMap name: refused")
    # THE TRAP: setting extraEnvs replaces the chart's list and takes the database login with it. Refused with the switch off AND on.
    for label, extra in (("off", {}), ("on", {"config": {"clickhouseTls": {"enabled": True}}})):
        rc, _, err = render_chart(chart, {"opentelemetry-collector": {**extra, "extraEnvs": [{"name": "SSL_CERT_FILE", "value": "/etc/clickhouse-ca/ca.crt"}]}})
        check(rc != 0 and "CH_USERNAME" in err and "REPLACES" in err and "keep the entries that are there" in err and "otel-clickhouse-credentials" in err.replace("gateway-writer", "otel-clickhouse-credentials"),
              f"{chart}: switch {label}, extraEnvs without the login entries: refused, saying a list you set replaces the chart's, with the chart's own list" + ("" if rc != 0 else " (it rendered)"))
    # the text's list is the chart's real default list
    hint = err.split("The chart's own list is: [")[1].rsplit("]", 1)[0] if "The chart's own list is: [" in err else ""
    dflt = yaml.safe_load((ROOT / "charts" / chart / "values.yaml").read_text())["opentelemetry-collector"]["extraEnvs"]
    check(hint and yaml.safe_load("[" + hint + "]") == dflt, f"{chart}: the list in the refusal's text is exactly the chart's default extraEnvs")
    rc, _, err = render_chart(chart, {"opentelemetry-collector": {"config": {"exporters": {"clickhouse": {"tls": {"ca_pem": "x"}}}}}})
    check(rc != 0 and "ca_pem" in err, f"{chart}: control, tls.ca_pem alone is refused")
    rc, _, _ = render_chart(chart, {"opentelemetry-collector": {"config": {"exporters": {"clickhouse": {"tls": {"ca_pem": "x", "server_name_override": "h"}}}}}})
    check(rc == 0, f"{chart}: ca_pem together with server_name_override is accepted")
# the daemonset has the same trap
rc, _, err = render(values={"opentelemetry-collector": {"extraEnvs": [{"name": "OTHER", "value": "x"}]}})
check(rc != 0 and "CH_USERNAME" in err and "REPLACES" in err, "otel-collector-daemonset: switch off, extraEnvs without the login entries: refused")
rc, _, err = render(values={"opentelemetry-collector": {"extraEnvs": [{"name": "CH_USERNAME", "valueFrom": {"secretKeyRef": {"name": "x", "key": "username"}}},
                                                                      {"name": "CH_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "x", "key": "password"}}}, {"name": "OTHER", "value": "x"}]}})
check(rc == 0, "otel-collector-daemonset: a list that keeps the login entries and adds one renders")
# MUTANT: with the guard taken out the same values render, so the refusals above are the guard's and nothing else's
import shutil
mut = pathlib.Path(EMPTY) / "mutant"
shutil.copytree(ROOT / "charts/otel-collector-deployment", mut)
t = mut / "templates/_clickhouse-tls.tpl"
src = t.read_text()
needle = '{{- if .oc }}{{ include "krateo-collector.extraEnvsGuard"'
check(needle in src, "mutant: the call of the guard is where the test expects it")
t.write_text("\n".join(l for l in src.splitlines() if needle not in l) + "\n")
p = subprocess.run([HELM, "template", "t", str(mut), "-n", "ns", "--set-json", 'opentelemetry-collector.extraEnvs=[{"name":"SSL_CERT_FILE","value":"/etc/clickhouse-ca/ca.crt"}]'],
                   capture_output=True, text=True, cwd=EMPTY)
check(p.returncode == 0, "mutant: without the guard, the list without the login renders (so the refusals above come from the guard)" + ("" if p.returncode == 0 else f": {p.stderr[:200]}"))
# otel-collector-deployment with the Krateo image: the CA comes through SSL_CERT_FILE, no tls key, no server name
_rc, _out, _err = render_chart("otel-collector-deployment", switch_only("otel-collector-deployment"))
check(_rc == 0 and all(":9440?" in e["endpoint"] for e in exporters_of(_out)) and "SSL_CERT_FILE" in _out, "deployment (Krateo image): endpoints on 9440 with secure=true, SSL_CERT_FILE in the pod")
_base_env = yaml.safe_load((ROOT / "charts/otel-collector-deployment/values.yaml").read_text())["opentelemetry-collector"]["extraEnvs"]
_rc, _out, _err = render_chart("otel-collector-deployment", {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraEnvs": [e for e in _base_env if e["name"] != "SSL_CERT_FILE"]}})
check(_rc != 0 and "SSL_CERT_FILE" in _err and "extraEnvs" in _err and "REPLACES" in _err, "deployment (Krateo image): on with SSL_CERT_FILE taken out of the list: refused with the whole list to use")
_rc, _out, _err = render_chart("otel-collector-deployment", switch_only("otel-collector-deployment", serverName="db.example"))
check(_rc != 0 and "serverName" in _err and "no key for it" in _err, "deployment (Krateo image): serverName is refused (the exporter has no key for it)")
# the same chart with a collector image whose exporter has the tls key (contrib): the CA file in the exporter
_v = switch_only("otel-collector-deployment")
_v["opentelemetry-collector"]["image"] = {"repository": "otel/opentelemetry-collector-contrib", "tag": "0.167.0"}
_rc, _out, _err = render_chart("otel-collector-deployment", _v)
check(_rc == 0 and exporters_of(_out) and all(e["tls"]["ca_file"] == "/etc/clickhouse-ca/ca.crt" for e in exporters_of(_out)), "deployment (contrib image): tls.ca_file on every exporter, as in the other charts")
_rc, _out, _err = render_chart("otel-collector-tailsampling", switch_only("otel-collector-tailsampling", serverName="db.example"))
check(_rc == 0 and all(e["tls"].get("server_name_override") == "db.example" for e in exporters_of(_out)), "tailsampling: clickhouseTls.serverName sets tls.server_name_override on every exporter")
# the gateway's address: with only the switch, the chart writes the address itself (host from the CH_ENDPOINT entry, port 9440) and the login goes in username/password fields
_rc, _out, _err = render_chart("otel-collector-gateway", switch_only("otel-collector-gateway"))
_e = exporters_of(_out)[0] if _rc == 0 else {}
check(_rc == 0 and _e.get("endpoint") == "tcp://krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc:9440?secure=true" and _e.get("username") == "${env:CH_USERNAME}"
      and _e.get("password") == "${env:CH_PASSWORD}" and "@" not in _e.get("endpoint", "@") and _e["tls"]["ca_file"] == "/etc/clickhouse-ca/ca.crt", "gateway: with only the switch the chart writes the encrypted address itself and the login in username/password (no login in the address)")
_env = [dict(x) for x in yaml.safe_load((ROOT / "charts/otel-collector-gateway/values.yaml").read_text())["opentelemetry-collector"]["extraEnvs"]]
for x in _env:
    if x["name"] == "CH_ENDPOINT":
        x["value"] = x["value"].replace("krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc", "other.example.svc")
_rc, _out, _err = render_chart("otel-collector-gateway", {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraEnvs": _env}})
check(_rc == 0 and exporters_of(_out)[0]["endpoint"] == "tcp://other.example.svc:9440?secure=true", "gateway: another host in the CH_ENDPOINT entry is carried over into the written address")
_rc, _out, _err = render_chart("otel-collector-gateway", {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraEnvs": GW_ENV}})
check(_rc == 0 and exporters_of(_out)[0]["endpoint"].startswith("${env:CH_ENDPOINT}"), "gateway: an encrypted entry made by hand is kept (the endpoint stays the env reference)")
_bad = [dict(x) for x in _env]
for x in _bad:
    if x["name"] == "CH_ENDPOINT":
        x["value"] = "tcp://u:p@h.ns.svc:9000"
_rc, _out, _err = render_chart("otel-collector-gateway", {"opentelemetry-collector": {"config": {"clickhouseTls": {"enabled": True}}, "extraEnvs": _bad}})
check(_rc != 0 and "CH_ENDPOINT" in _err and "SAME update" in _err, "gateway: an entry that is neither the chart's plain form nor an encrypted one is refused, naming the entry")
_rc, _out, _err = render_chart("otel-collector-gateway")
check(_rc == 0 and "${env:CH_ENDPOINT}" in _out and "username:" not in "".join(l for l in _out.splitlines() if "clickhouse" in l.lower() and "username" in l), "gateway: switch off, the endpoint is still the env reference")
sys.exit(1 if BAD else 0)
