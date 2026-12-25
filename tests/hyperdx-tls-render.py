#!/usr/bin/env python3
"""hyperdxClickhouse.tls (HyperDX over the encrypted ClickHouse port): what the render writes. Pure render, no cluster.

Usage: hyperdx-tls-render.py <repo> [helm]
Checks: the pod carries the CA volume, its mount and NODE_EXTRA_CA_CERTS (app and the init container) with the switch OFF as well, so that switching changes the Secret and not the pod;
the Secret hyperdx-clickhouse-connections says http :8123 off and https :8443 on (the secret value of `password` is never printed); the init container proves the new address
BEFORE it writes the stored connection; every list the guard reads, emptied or replaced, is refused beside a valid control; the check-alerts CronJob stays refused (the alert checks run in the pod).
Whether HyperDX really queries over https is tests/hyperdx-tls-docker.py (counted).
"""
import base64, json, pathlib, re, subprocess, sys, tempfile
import yaml

ROOT = pathlib.Path(sys.argv[1]).resolve()
HELM = sys.argv[2] if len(sys.argv) > 2 else "helm"
TMP = pathlib.Path(tempfile.mkdtemp())
BAD = []
CHART = ROOT / "charts" / "krateo-observability"


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what)
    if not ok:
        BAD.append(what)


def render(values=None, sets=()):
    cmd = [HELM, "template", "t", str(CHART), "-n", "ns"]
    for f in sorted((CHART / "ci").glob("*.yaml")) if (CHART / "ci").is_dir() else []:
        cmd += ["-f", str(f)]
    if values:
        f = TMP / f"v{len(list(TMP.iterdir()))}.yaml"
        f.write_text(yaml.safe_dump(values))
        cmd += ["-f", str(f)]
    for s in sets:
        cmd += ["--set", s]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=TMP)
    return p.returncode, p.stdout, p.stderr


def docs(out):
    return [d for d in yaml.safe_load_all(out) if d]


def hyperdx(ds):
    for d in ds:
        if d["kind"] == "Deployment" and any(c["name"] == "wait-for-clickhouse-connection" for c in d["spec"]["template"]["spec"].get("initContainers", [])):
            return d["spec"]["template"]["spec"]
    return None


def conn(ds):
    for d in ds:
        if d["kind"] == "Secret" and d["metadata"]["name"] == "hyperdx-clickhouse-connections":
            c = json.loads(base64.b64decode(d["data"]["connections.json"]))[0]
            c.pop("password", None)
            return c
    return None


rc, off_out, err = render()
check(rc == 0, f"default renders {err[:200] if rc else ''}")
off = docs(off_out)
pod = hyperdx(off)
check(pod is not None, "the HyperDX pod is rendered")
app = [c for c in pod["containers"] if c["name"] == "app"][0]
init = [c for c in pod["initContainers"] if c["name"] == "wait-for-clickhouse-connection"][0]
ca = "/etc/clickhouse-ca/ca.crt"


def has_ca(c, vols=None):
    envs = {e["name"]: e.get("value") for e in c.get("env", [])}
    mounts = [m for m in c.get("volumeMounts", []) if m["name"] == "clickhouse-ca" and m["mountPath"] == "/etc/clickhouse-ca"]
    return envs.get("NODE_EXTRA_CA_CERTS") == ca and bool(mounts)


check(has_ca(app) and has_ca(init), "switch OFF: the app and the init container carry NODE_EXTRA_CA_CERTS and the CA mount")
vol = [v for v in pod.get("volumes", []) if v["name"] == "clickhouse-ca"]
check(len(vol) == 1 and vol[0]["configMap"]["name"] == "krateo-internal-ca" and vol[0]["configMap"].get("optional") is True, "switch OFF: the CA volume is an optional ConfigMap (the pod starts without it)")
check(conn(off) == {"name": "Local ClickHouse", "host": "http://krateo-clickstack-clickhouse-clickhouse-headless:8123", "port": 8123, "username": "app"}, f"switch OFF: the connection is http :8123 ({conn(off)})")

KEY = "krateo.io/clickhouse-tls"


def on_values(port=8443, entry="8443"):
    ann = {KEY: entry} if entry is not None else {}
    return {"hyperdxClickhouse": {"tls": {"enabled": True, "port": port}}, "clickstack": {"hyperdx": {"deployment": {"podAnnotations": ann}}}}


rc, on_out, err = render(on_values())
check(rc == 0, f"switch ON renders {err[:200] if rc else ''}")
on = docs(on_out)
check(conn(on) == {"name": "Local ClickHouse", "host": "https://krateo-clickstack-clickhouse-clickhouse-headless:8443", "port": 8443, "username": "app"}, f"switch ON: the connection is https :8443 ({conn(on)})")


def strip(ds):
    out = []
    for d in ds:
        if d["kind"] == "Secret":
            continue
        if d["kind"] == "Deployment":
            d = json.loads(json.dumps(d))
            (d["spec"]["template"]["metadata"].get("annotations") or {}).pop(KEY, None)
        out.append(d)
    return json.dumps(out, sort_keys=True)


def template(ds):
    for d in ds:
        if d["kind"] == "Deployment" and any(c["name"] == "wait-for-clickhouse-connection" for c in d["spec"]["template"]["spec"].get("initContainers", [])):
            return json.dumps(d["spec"]["template"], sort_keys=True)


check(strip(off) == strip(on), "switching changes the Secret and the one pod annotation and nothing else (no other object, nothing else in the pod)")
check(template(off) != template(on) and KEY not in template(off) and f'"{KEY}": "8443"' in template(on), "the pod template DIFFERS between off and on (the annotation), so the upgrade restarts HyperDX in both directions")
check(KEY not in "".join(template(off)), "default: no krateo.io/clickhouse-tls entry in the pod")
rc, o9, err = render(on_values(port=9443, entry="9443"))
check(rc == 0 and template(docs(o9)) != template(on), f"control: another port with its entry renders, and the pod template differs from port 8443's (a port change restarts the pod) {err[:120]}")

# the order in the init container: ClickHouse must have answered on the new address before the stored connection is written
script = init["command"][2]
i_wait = script.find("while (!(await accepts()))")
i_write = script.find("updateMany")
check(0 < i_wait < i_write, "the init container proves the address (a query that answers 200) before it writes the stored connection")
check("$set: { password: conn.password, host: conn.host }" in script, "the init container writes the host and the password")
check("conn.password" not in re.findall(r"console\.log\(([^;]*)\);", script).__str__(), "no log line prints the password")

# refusals, each beside a valid control
HX = ["clickstack", "hyperdx", "deployment"]


def nest(path, v):
    d = v
    for k in reversed(path):
        d = {k: d}
    return d


vols = [{"name": "clickhouse-ca", "configMap": {"name": "krateo-internal-ca", "optional": True}}]
mnts = [{"name": "clickhouse-ca", "mountPath": "/etc/clickhouse-ca", "readOnly": True}]
good_env = yaml.safe_load((CHART / "values.yaml").read_text())["clickstack"]["hyperdx"]["deployment"]["env"]   # the chart's own list (the pod's holds entries the subchart adds)
assert any(e["name"] == "NODE_EXTRA_CA_CERTS" for e in good_env)
init_good = json.loads(json.dumps(init))


def must_refuse(what, values, word):
    rc, out, err = render(values)
    check(rc != 0 and word in err, f"refused: {what}" + ("" if rc != 0 and word in err else f" (rc {rc}: {err[:160]})"))


def must_render(what, values):
    rc, out, err = render(values)
    check(rc == 0, f"renders: {what} {err[:160] if rc else ''}")


must_render("control: the chart's own volume, mount and env repeated", nest(HX, {"volumes": vols, "volumeMounts": mnts}))
must_refuse("volumes emptied", nest(HX, {"volumes": []}), "volumes must contain")
must_refuse("another ConfigMap name in the volume", nest(HX, {"volumes": [{"name": "clickhouse-ca", "configMap": {"name": "other", "optional": True}}]}), "volumes must contain")
must_refuse("mounts emptied", nest(HX, {"volumeMounts": []}), "volumeMounts must contain")
no_env = [e for e in good_env if e["name"] != "NODE_EXTRA_CA_CERTS"]
must_render("control: env list repeated whole", nest(HX, {"env": good_env}))
must_refuse("env list replaced without NODE_EXTRA_CA_CERTS", nest(HX, {"env": no_env}), "NODE_EXTRA_CA_CERTS")
ini_no_env = [json.loads(json.dumps(c)) for c in pod["initContainers"] if c["name"] != "wait-for-clickhouse-connection"]
bad = json.loads(json.dumps(init)); bad["env"] = [e for e in bad["env"] if e["name"] != "NODE_EXTRA_CA_CERTS"]
must_refuse("init container without NODE_EXTRA_CA_CERTS", nest(HX, {"initContainers": ini_no_env + [bad]}), "wait-for-clickhouse-connection must carry")
bad = json.loads(json.dumps(init)); bad.pop("volumeMounts")
must_refuse("init container without the CA mount", nest(HX, {"initContainers": ini_no_env + [bad]}), "wait-for-clickhouse-connection must carry")
must_render("control: init container repeated whole", nest(HX, {"initContainers": ini_no_env + [json.loads(json.dumps(init))]}))
must_refuse("the switch ON without the pod annotation entry", on_values(entry=None), KEY)
must_refuse("the switch ON with an entry that is not the port", on_values(entry="1"), KEY)
must_refuse("the switch ON, port 9443, with the entry of port 8443", on_values(port=9443, entry="8443"), KEY)
must_refuse("the switch OFF with the entry", {"clickstack": {"hyperdx": {"deployment": {"podAnnotations": {KEY: "8443"}}}}}, KEY)
rc, out, err = render({"hyperdxClickhouse": {"tls": {"enabled": True, "caConfigMap": {"name": ""}}}})
check(rc != 0 and "caConfigMap.name is not set" in err, "refused: the switch on with no CA ConfigMap name")
must_refuse("the check-alerts CronJob (the alert checks run inside the HyperDX pod, which has the CA)", {"clickstack": {"hyperdx": {"tasks": {"enabled": True}}}}, "tasks.enabled must stay false")
must_refuse("a port outside 1..65535", {"hyperdxClickhouse": {"tls": {"port": 70000}}}, "hyperdxClickhouse")

print(f"{len(BAD)} failed")
sys.exit(1 if BAD else 0)
