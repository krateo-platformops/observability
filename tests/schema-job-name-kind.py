#!/usr/bin/env python3
"""krateo-observability on a kind cluster, changed by value under ONE chart version: does Kubernetes take it, forward and back?

Usage (docker, kind, kubectl, helm 3, openssl, python3-yaml): schema-job-name-kind.py [repo] [--old-chart DIR]
A Job's pod template cannot be changed, so a value that reaches the schema Job's pod has to give the Job another name. The chart is installed as it is, with helm, against a real API
server. Nothing of it runs: the kinds of the operators are empty definitions made here from the render, and a taint keeps every pod waiting, so no image of the stack is fetched.
  1. control: a chart whose Job name leaves clickhouseClient.tls out (--old-chart, or a copy of this chart with that one expression changed): Kubernetes refuses the step, in its own words.
  2. this chart: clickhouseClient.tls on, off again, and the same values once more: each is accepted; on has another Job, off has the first name again, the repeat leaves the Job alone.
  3. clickhouseEndpoints with a real lookup: refused while the ConfigMap is missing, or holds no certificate, and the Secrets stay as they were; then https with that CA; a changed
     ConfigMap is in the Secret after the next upgrade and not before; each Secret goes back alone; every password stays.
"""
import base64
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import docker_guard  # noqa: E402,F401

args = sys.argv[1:]
OLD = pathlib.Path(args[args.index("--old-chart") + 1]).resolve() if "--old-chart" in args else None
ROOT = pathlib.Path(args[0] if args and not args[0].startswith("--") else ".").resolve()
CHART = ROOT / "charts" / "krateo-observability"
CLUSTER = "schemajob-" + uuid.uuid4().hex[:6]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="schemajob-"))
KC = str(WORK / "kubeconfig")
NS, REL = "krateo-system", "krateo-observability"
PORTAL, SANDBOX = "clickhouse-portal-endpoint", "clickhouse-sandbox-endpoint"
BUILT_IN = re.compile(r"^(v1|(apps|batch)/v1|([a-z.]+\.)?k8s\.io/v1)$")
FAILS = []


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what, flush=True)
    if not ok:
        FAILS.append(what)


def run(*cmd, input_=None):
    return subprocess.run(list(cmd), capture_output=True, text=True, input=input_, timeout=900)


def must(*cmd, input_=None):
    p = run(*cmd, input_=input_)
    if p.returncode:
        raise SystemExit(f"{' '.join(cmd[:5])} rc={p.returncode}: {(p.stderr or p.stdout)[-900:]}")
    return p.stdout


def k(*a, **kw):
    return must("kubectl", "--kubeconfig", KC, *a, **kw)


def text_in(value):
    """The text behind one layer of base64, or '' when the value is not base64 of a text."""
    try:
        return base64.b64decode(value, validate=True).decode()
    except ValueError:
        return ""


def helm(verb, chart, values):
    """helm install or upgrade: (accepted, what it said). The text can hold an object, so only its end and the lines a check asks for are shown.
    An upgrade without values would take the ones of the release before it, so each says that only its own count."""
    f = WORK / "values.yaml"
    f.write_text(yaml.safe_dump(values))
    p = run("helm", "--kubeconfig", KC, verb, REL, str(chart), "-n", NS, "-f", str(f), "--create-namespace" if verb == "install" else "--reset-values")
    return p.returncode == 0, p.stderr


def reason(err):
    lines = [x for x in err.splitlines() if x.startswith("Error:")]
    return re.sub(r"Invalid value: .*?: field is immutable", "Invalid value: (the pod template): field is immutable", lines[0])[:500] if lines else err[-200:]


def jobs():
    return {j["metadata"]["name"]: j["metadata"]["uid"] for j in json.loads(k("-n", NS, "get", "jobs", "-o", "json"))["items"] if "clickhouse-schema-" in j["metadata"]["name"]
            and not j["metadata"].get("ownerReferences") and not j["metadata"].get("deletionTimestamp")}


def secrets():
    return {s["metadata"]["name"]: {a: base64.b64decode(b).decode() for a, b in (s.get("data") or {}).items()}
            for s in json.loads(k("-n", NS, "get", "secrets", "-o", "json"))["items"] if s["type"] == "Opaque"}


def passwords(all_):
    return {n: hashlib.sha256(s["password"].encode()).hexdigest() for n, s in all_.items() if "password" in s}


def definitions(docs):
    """An empty CustomResourceDefinition for every kind in the render that Kubernetes does not have."""
    out = []
    for av, kind in sorted({(d["apiVersion"], d["kind"]) for d in docs if not BUILT_IN.match(d["apiVersion"])}):
        group, version = av.split("/")
        plural = kind.lower() + "s"
        out.append({"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition", "metadata": {"name": f"{plural}.{group}"},
                    "spec": {"group": group, "scope": "Namespaced", "names": {"kind": kind, "plural": plural, "singular": kind.lower()},
                             "versions": [{"name": version, "served": True, "storage": True, "schema": {"openAPIV3Schema": {"type": "object", "x-kubernetes-preserve-unknown-fields": True}}}]}})
    return out


def make_ca(name):
    must("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(WORK / f"{name}.key"), "-out", str(WORK / f"{name}.crt"), "-days", "2", "-subj", f"/CN=made-up {name}")
    return (WORK / f"{name}.crt").read_text()


def config_map(text):
    k("apply", "-f", "-", input_=yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "krateo-internal-ca", "namespace": NS}, "data": {"ca.crt": text}}))


def old_chart():
    if OLD:
        return OLD
    d = WORK / "old" / "krateo-observability"
    shutil.copytree(CHART, d)
    f = d / "templates" / "clickhouse-schema.yaml"
    a = '(include "krateo-observability.schemaPod" (merge (dict "name" "") $podArgs))'
    t = f.read_text()
    if t.count(a) != 1:
        raise SystemExit("the expression of the Job's name has changed: bring the control of this test in step")
    f.write_text(t.replace(a, "$image"))
    return d


CLIENT = {"clickhouseClient": {"tls": {"enabled": True, "caConfigMap": {"name": "krateo-internal-ca"}}}}
SERVER = {"clickhouseTls": {"serverSecretsExist": True},
          "clickstack": {"clickhouse": {"cluster": {"spec": {"settings": {"tls": {"enabled": True, "serverCertSecret": {"name": "server-cert"}}}}}}}}


def endpoints(portal, sandbox):
    return {**SERVER, "clickhouseEndpoints": {"portal": {"tls": {"enabled": portal}}, "sandbox": {"tls": {"enabled": sandbox}}}}


def main():
    docs = [d for d in yaml.safe_load_all(must("helm", "template", REL, str(CHART), "-n", NS)) if d]
    node = os.environ.get("KIND_NODE_IMAGE")
    must("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", KC, "--wait", "180s", *(["--image", node] if node else []))
    print("Kubernetes " + json.loads(k("version", "-o", "json"))["serverVersion"]["gitVersion"])
    k("taint", "nodes", "--all", "test/nothing-runs=true:NoSchedule")
    crds = definitions(docs)
    k("apply", "-f", "-", input_=yaml.safe_dump_all(crds))
    k("wait", "--for=condition=Established", "--timeout=120s", *[f"crd/{c['metadata']['name']}" for c in crds])

    old = old_chart()
    ok, err = helm("install", old, {})
    check(ok, f"control: the chart with the old name of the Job is installed {'' if ok else reason(err)}")
    before = jobs()
    ok, err = helm("upgrade", old, CLIENT)
    check(not ok and "field is immutable" in err and "clickhouse-schema" in err, f"control: with it clickhouseClient.tls on is refused by Kubernetes: {reason(err)}")
    check(jobs() == before and len(before) == 1, "control: its Job is the one from before")
    must("helm", "--kubeconfig", KC, "uninstall", REL, "-n", NS, "--wait", "--timeout", "5m")

    ok, err = helm("install", CHART, {})
    check(ok, f"this chart is installed {'' if ok else reason(err)}")
    first = jobs()
    check(len(first) == 1, f"one schema Job ({list(first)})")
    ok, err = helm("upgrade", CHART, CLIENT)
    on = jobs()
    check(ok and len(on) == 1 and set(on) != set(first), f"clickhouseClient.tls on, same chart version: accepted, and the Job has another name (off {list(first)}, on {list(on)}) {'' if ok else reason(err)}")
    pod = json.loads(k("-n", NS, "get", "job", *on, "-o", "json"))["spec"]["template"]["spec"]
    check({"name": "CH_PORT", "value": "9440"} in pod["containers"][0]["env"] and any(v["name"] == "clickhouse-ca" for v in pod["volumes"]), "its pod has the encrypted port and the CA")
    ok, err = helm("upgrade", CHART, {})
    back = jobs()
    check(ok and set(back) == set(first) and back != first, f"off again: accepted, and the Job has the first name again (at first {list(first)}, on {list(on)}, now {list(back)}) {'' if ok else reason(err)}")
    ok, err = helm("upgrade", CHART, {})
    check(ok and jobs() == back, f"the same values once more: accepted, and the Job is left alone {'' if ok else reason(err)}")

    pod = json.loads(k("-n", NS, "get", "job", *back, "-o", "json"))["spec"]["template"]["spec"]
    was = secrets()
    check({"name": "CH_PORT", "value": "9440"} not in pod["containers"][0]["env"] and not any(v["name"] == "clickhouse-ca" for v in pod["volumes"])
          and all(was[n]["server-url"].startswith("http://") and "certificate-authority-data" not in was[n] for n in (PORTAL, SANDBOX)), "what follows starts from off: the pod has no CA and both Secrets say http")
    one_line = " ".join(make_ca("on-one-line").splitlines())
    for what, text, words in (("ConfigMap missing", None, "does not exist in namespace"), ("ConfigMap with no certificate", "none", "holds no certificate"), ("ConfigMap with an empty key", "", "holds no certificate"),
                              ("ConfigMap with a certificate on one line", one_line, "holds no certificate")):
        if text is not None:
            config_map(text)
        ok, err = helm("upgrade", CHART, endpoints(True, True))
        check(not ok and words in err, f"clickhouseEndpoints on, {what}: refused ({reason(err)[:220]})")
        check(secrets() == was, f"clickhouseEndpoints on, {what}: every Secret is as it was")
    ca1, ca2 = make_ca("first"), make_ca("second")
    config_map(ca1)
    ok, err = helm("upgrade", CHART, endpoints(True, True))
    now = secrets()
    for n in (PORTAL, SANDBOX):
        check(ok and now[n]["server-url"].startswith("https://") and now[n]["server-url"].endswith(f".{NS}.svc:8443") and text_in(now[n].get("certificate-authority-data", "")) == ca1,
              f"clickhouseEndpoints on with the ConfigMap: {n} says https on 8443 and has its CA {'' if ok else reason(err)}")
    check(passwords(now) == passwords(was) and len(passwords(was)) > 30, f"all {len(passwords(was))} passwords are the ones from before")
    config_map(ca1 + ca2)
    check(secrets() == now, "the ConfigMap has a second CA: the Secrets keep the copy they have")
    ok, err = helm("upgrade", CHART, endpoints(True, True))
    check(ok and text_in(secrets()[PORTAL].get("certificate-authority-data", "")) == ca1 + ca2, "after the next upgrade with the same values they have both")
    for portal, sandbox in ((False, True), (True, False), (False, False)):
        ok, err = helm("upgrade", CHART, endpoints(portal, sandbox))
        s = secrets()
        check(ok and all(s[n]["server-url"].startswith("https://") == w and ("certificate-authority-data" in s[n]) == w for n, w in ((PORTAL, portal), (SANDBOX, sandbox))),
              f"portal {'on' if portal else 'off'}, sandbox {'on' if sandbox else 'off'}: each Secret follows its own switch {'' if ok else reason(err)}")
    s = secrets()
    check({n: s[n] for n in (PORTAL, SANDBOX)} == {n: was[n] for n in (PORTAL, SANDBOX)}, "both off: the two Secrets are what they were at the start")


try:
    main()
finally:
    run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", KC)
    shutil.rmtree(WORK, ignore_errors=True)
print("RESULT: " + ("all checks passed" if not FAILS else f"{len(FAILS)} failed"))
sys.exit(1 if FAILS else 0)
