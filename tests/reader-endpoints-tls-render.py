#!/usr/bin/env python3
"""The address of the readers that take it from a Secret (clickhouseEndpoints), and the name of the schema Job. Pure render, no cluster.

Usage: reader-endpoints-tls-render.py <repo> [helm]
  1. Secrets clickhouse-portal-endpoint and clickhouse-sandbox-endpoint: http on 8123 and three keys while their switch is off; https on 8443 and the CA while it is on, each alone.
     A switch that is on without ClickHouse's own TLS, or without a CA, is refused. Nothing but the two Secrets differs: no switch restarts anything.
  2. A Job's pod template cannot change under one name. Every value under clickhouseClient and schemaApplier (read from values.yaml, so a new one is covered without a change here), the
     image, the release's namespace and ClickHouse's name are changed one at a time, with clickhouseClient.tls off and on: two renders whose pods differ have different names, and two
     with the same pod have the same one. The same values rendered twice give the same name and the same pod, and so does another schedule of the CronJob.
The lookup of the CA is held by charts/krateo-observability/tests/endpoint_tls_test.yaml, the connection by tests/reader-endpoints-tls-docker.py, Kubernetes' answer by tests/schema-job-name-kind.py.
"""
import base64
import copy
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(sys.argv[1]).resolve()
HELM = sys.argv[2] if len(sys.argv) > 2 else "helm"
CHART = ROOT / "charts" / "krateo-observability"
TMP = pathlib.Path(tempfile.mkdtemp())
BAD = []
PORTAL, SANDBOX = "clickhouse-portal-endpoint", "clickhouse-sandbox-endpoint"
HOST = "krateo-clickstack-clickhouse-clickhouse-headless.ns.svc"
PEM = "-----BEGIN CERTIFICATE-----\nbWFkZSB1cA==\n-----END CERTIFICATE-----\n"
SERVER_TLS = {"clickhouseTls": {"serverSecretsExist": True},
              "clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"tls": {"enabled": True, "serverCertSecret": {"name": "server-cert"}}}}}}}}


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what)
    if not ok:
        BAD.append(what)


def merged(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = merged(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def at(path, value):
    for k in reversed(path):
        value = {k: value}
    return value


def render(values=None, namespace="ns"):
    f = TMP / "values.yaml"
    f.write_text(yaml.safe_dump(values or {}))
    p = subprocess.run([HELM, "template", "t", str(CHART), "-n", namespace, "-f", str(f)], capture_output=True, text=True, cwd=TMP)
    return p.returncode, [d for d in yaml.safe_load_all(p.stdout) if d] if p.returncode == 0 else [], p.stderr


def secret(docs, name):
    found = [d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == name]
    return {k: base64.b64decode(v).decode() for k, v in (found[0].get("data") or {}).items()} if len(found) == 1 else {}


def text_in(value):
    """The text behind one layer of base64, or '' when the value is not base64 of a text."""
    try:
        return base64.b64decode(value, validate=True).decode()
    except ValueError:
        return ""


def switches(portal, sandbox, **more):
    return {"clickhouseEndpoints": {"portal": {"tls": {"enabled": portal}}, "sandbox": {"tls": {"enabled": sandbox}}, **more}}


def is_http(s):
    return set(s) == {"server-url", "username", "password"} and s["server-url"] == f"http://{HOST}:8123"


def is_https(s):
    return (set(s) == {"server-url", "username", "password", "certificate-authority-data"} and s["server-url"] == f"https://{HOST}:8443"
            and text_in(s["certificate-authority-data"]) == PEM)


def others(docs):
    """Every object but Secrets, whose passwords are made anew in each render without a cluster."""
    return json.dumps([d for d in docs if d["kind"] != "Secret"], sort_keys=True)


rc, off, err = render()
check(rc == 0, f"the default values render {err[-300:] if rc else ''}")
check(is_http(secret(off, PORTAL)) and is_http(secret(off, SANDBOX)), "off: both Secrets say http on 8123 and have no other key")
base = {}
for portal, sandbox in ((False, False), (True, False), (False, True), (True, True)):
    rc, docs, err = render(merged(SERVER_TLS, switches(portal, sandbox, caCertificate=PEM)))
    check(rc == 0, f"portal {portal}, sandbox {sandbox}: renders {err[-300:] if rc else ''}")
    for name, on in ((PORTAL, portal), (SANDBOX, sandbox)):
        check((is_https if on else is_http)(secret(docs, name)), f"portal {portal}, sandbox {sandbox}: {name} says {'https on 8443 with the CA' if on else 'http on 8123'}")
    base[(portal, sandbox)] = others(docs)
check(len(set(base.values())) == 1 and len(base[(False, False)]) > 1000, "no switch changes any object that is not a Secret: nothing restarts")
for what, values, words in (
        ("without ClickHouse's own TLS", switches(True, False, caCertificate=PEM), "clickstack.clickhouse.cluster.spec.settings.tls.enabled is not"),
        ("without a CA, in a render with no cluster to ask", merged(SERVER_TLS, switches(False, True)), 'ConfigMap "krateo-internal-ca" does not exist'),
        ("with a text that is no certificate", merged(SERVER_TLS, switches(True, False, caCertificate="none")), "holds no certificate in PEM form"),
        ("with a key that the schema does not know", {"clickhouseEndpoints": {"portal": {"tls": {"enabled": False, "insecure": True}}}}, "insecure")):
    rc, _, err = render(values)
    check(rc != 0 and words in err, f"a switch {what} is refused, and says why")


def job(docs):
    """(name, pod template without the name) of the schema Job."""
    found = [d for d in docs if d["kind"] == "Job"]
    if len(found) != 1:
        return None
    name = found[0]["metadata"]["name"]
    return name, json.dumps(found[0]["spec"]["template"], sort_keys=True).replace(name, "NAME")


def leaves(node, path=()):
    for k, v in node.items():
        yield from leaves(v, path + (k,)) if isinstance(v, dict) else [(path + (k,), v)]


def another(value):
    return (not value) if isinstance(value, bool) else value + 1 if isinstance(value, int) else value + "x"


values = yaml.safe_load((CHART / "values.yaml").read_text())
IMAGE = ("clickstack", "clickhouse", "cluster", "spec", "containerTemplate", "image")
changes = [(p, another(v)) for top in ("clickhouseClient", "schemaApplier") for p, v in leaves(values[top], (top,)) if p != ("schemaApplier", "enabled")]
changes = [(p, "*/20 * * * *" if p[-1] == "schedule" else "/etc/other" if p[-1] == "mountPath" else v) for p, v in changes]
changes += [(IMAGE + ("tag",), "1.2.3"), (IMAGE + ("repository",), "example.test/clickhouse-server"), (("clickstack", "fullnameOverride"), "another-name")]
check(len(changes) >= 12, f"{len(changes)} values are changed, one at a time")
seen = {}
for label, start in (("off", {}), ("on", {"clickhouseClient": {"tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}}})):
    rc, docs, err = render(start)
    first = job(docs)
    check(first is not None, f"TLS {label}: one schema Job {err[-300:] if rc else ''}")
    if first is None:
        continue
    seen.setdefault(first[0], first[1])
    again = job(render(start)[1])
    check(again == first, f"TLS {label}, rendered twice with the same values: the same name and the same pod ({first[0][-8:]}, {again[0][-8:] if again else None})")
    changed = 0
    for path, value in changes + [(None, None)]:
        what = "the release's namespace" if path is None else ".".join(path)
        new = start if path is None else merged(start, at(path, value))
        if path == ("clickhouseClient", "tls", "enabled") and value:
            new = merged(new, {"clickhouseClient": {"tls": {"caConfigMap": {"name": "internal-ca"}}}})
        rc, docs, err = render(new, namespace="elsewhere" if path is None else "ns")
        got = job(docs)
        if got is None:
            check(False, f"TLS {label}, {what} changed: no Job {err[-300:]}")
            continue
        differs = got[1] != first[1]
        if path == ("schemaApplier", "cronjob", "schedule"):
            check(got == first, f"TLS {label}, {what} changed: the Job is the same")
        changed += differs
        check((got[0] != first[0]) == differs, f"TLS {label}, {what} changed: the pod {'differs and so does the name' if differs else 'is the same and so is the name'} ({first[0][-8:]}, {got[0][-8:]})")
        check(seen.setdefault(got[0], got[1]) == got[1], f"TLS {label}, {what} changed: no other pod has had this name")
    check(changed >= (6 if label == "off" else 9), f"TLS {label}: {changed} of the changes reach the pod")
print("RESULT: " + ("all checks passed" if not BAD else f"{len(BAD)} failed"))
sys.exit(1 if BAD else 0)
