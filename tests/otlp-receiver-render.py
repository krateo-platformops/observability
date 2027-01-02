#!/usr/bin/env python3
"""charts/krateo-otlp-receiver, by `helm template` only: what it refuses, what it renders off and on, and its schema.

Run: python3 tests/otlp-receiver-render.py [repo-root]     Needs helm and PyYAML. Exit 0 = passed."""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CHART = ROOT / "charts/krateo-otlp-receiver"
NAME, NS = "krateo-otlp-receiver", "receiver"
GOOD = {"tls": {"existingSecret": {"name": "the-certificate"}}, "auth": {"existingSecret": {"name": "the-token"}}}
OPEN = {"tls": {"insecurePlaintext": True}, "auth": {"insecureNoToken": True}}
FAILS = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def merged(a, b):
    return {k: merged(a[k], b[k]) if isinstance(a.get(k), dict) and isinstance(b.get(k), dict) else b.get(k, a.get(k)) for k in {**a, **b}}


def render(values, ns=NS, chart=CHART):
    with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
        json.dump(values, f)
        f.flush()
        r = subprocess.run(["helm", "template", "r", str(chart), "-n", ns, "-f", f.name], capture_output=True, text=True)
    docs = [d for d in yaml.safe_load_all(r.stdout) if d] if r.returncode == 0 else []
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}, r.stderr


def refused(label, values, word, ns=NS):
    docs, err = render(values, ns)
    check(not docs and word in err, f"refused: {label}" + ("" if word in err else f" (wanted {word!r}, got {err.strip()[-200:]!r})"))


def relay(docs):
    return yaml.safe_load(docs["ConfigMap", NAME]["data"]["relay"])


def pod(docs):
    return docs["Deployment", NAME]["spec"]["template"]["spec"]


# ---- refusals
refused("the defaults: no certificate", {}, "tls.existingSecret.name is required")
refused("no token", {"tls": GOOD["tls"]}, "auth.existingSecret.name and key are required")
refused("a token Secret without a key", merged(GOOD, {"auth": {"existingSecret": {"key": ""}}}), "auth.existingSecret.name and key are required")
refused("no TLS, no word about the token", {"tls": OPEN["tls"]}, "auth.existingSecret.name and key are required")
refused("a token over plaintext", {"tls": OPEN["tls"], "auth": GOOD["auth"]}, "a token is not accepted over plaintext")
refused("plaintext and a certificate", merged(GOOD, {"tls": {"insecurePlaintext": True}}), "are both set")
refused("no token and a token", merged(GOOD, {"auth": {"insecureNoToken": True}}), "are both set")
refused("the namespace krateo-system", GOOD, "a namespace of its own", ns="krateo-system")
refused("krateo-system with another sender", merged(GOOD, {"sender": {"namespace": "elsewhere"}}), "a namespace of its own", ns="krateo-system")
refused("the sender's namespace", merged(GOOD, {"sender": {"namespace": NS}}), "a namespace of its own")
refused("no sender namespace", merged(GOOD, {"sender": {"namespace": ""}}), "sender.namespace is empty")
refused("no sender labels", merged(GOOD, {"sender": {"podLabels": {"app.kubernetes.io/name": None}}}), "sender.podLabels is empty")
refused("a volume smaller than the files", merged(GOOD, {"store": {"enabled": True, "size": "1Gi"}}), "is too small")
refused("a size in another unit", merged(GOOD, {"store": {"enabled": True, "size": "2G"}}), "whole number of Mi or Gi")

# ---- the schema: closed, and content with a custom resource that holds only what somebody set
for path in ("nothing", "tls.nothing", "auth.nothing", "auth.existingSecret.value", "sender.nothing", "store.nothing", "networkPolicy.nothing", "metrics.nothing", "image.nothing"):
    bad = "x"
    for k in reversed(path.split(".")):
        bad = {k: bad}
    refused(f"the unknown key {path}", merged(GOOD, bad), "nothing" if "nothing" in path else "value")
refused("files of 50 MB: one request may be larger", merged(GOOD, {"store": {"fileMegabytes": 50}}), "fileMegabytes")
refused("no age limit", merged(GOOD, {"store": {"days": 0}}), "days")
schema = json.loads((CHART / "values.schema.json").read_text())
check("required" not in json.dumps(schema) .replace("Required", ""), "the schema requires nothing: a sparse custom resource is valid")
docs, err = render(merged(GOOD, {"global": {"compositionId": "x", "krateoNamespace": "krateo-system"}}))
check(bool(docs), f"the injected global is accepted {err.strip()[-200:]}")

# ---- the smallest configuration
docs, err = render(GOOD)
check(set(docs) == {("ConfigMap", NAME), ("Deployment", NAME), ("Service", NAME), ("NetworkPolicy", NAME)}, f"renders four objects {sorted(docs)} {err.strip()[-200:]}")
check(all(d["metadata"]["namespace"] == NS for d in docs.values()), "all in the release namespace")
c, p = relay(docs), pod(docs)
for proto, port in (("grpc", 4317), ("http", 4318)):
    s = c["receivers"]["otlp"]["protocols"][proto]
    check(s["endpoint"] == f"0.0.0.0:{port}" and s["tls"]["cert_file"] and s["tls"]["key_file"] and s["auth"] == {"authenticator": "bearertokenauth"}, f"{proto}: TLS and the token")
TOKEN_ENV = "${env:OTLP_RECEIVER_TOKEN}"
check(c["extensions"]["bearertokenauth"] == {"tokens": [TOKEN_ENV]} and "bearertokenauth" in c["service"]["extensions"],
      "the token is an entry of `tokens`, which is compared whole (`token` and `filename` take the first word of each line)")
gate = "redaction/the_token_needs_32_characters"
check(c["processors"].get(gate) == {"hash_function": "hmac-sha256", "hmac_key": TOKEN_ENV} and not [n for n, x in c["service"]["pipelines"].items() if gate in x["processors"]],
      "the same value is the key of a processor that demands 32 bytes, and that is in no pipeline")
check(set(c["exporters"]) == {"nop", "debug/totals"}, "nothing that could store: only nop and the totals")
pipes = c["service"]["pipelines"]
check({n for n, x in pipes.items() if "debug/totals" in x["exporters"]} == {"metrics/totals"} and pipes["metrics/totals"]["receivers"] == ["prometheus/self"],
      "what is received never reaches the exporter that writes to the log")
check(pipes["logs/audit"]["receivers"] == ["forward/audit"] and pipes["logs/audit"]["processors"] == ["filter/audit"] and pipes["logs"]["exporters"] == ["forward/audit"], "audit records are counted in a branch of the logs")
cont = p["containers"][0]
check(len(p["containers"]) == 1 and p["automountServiceAccountToken"] is False and p["securityContext"]["runAsNonRoot"] and cont["securityContext"]["readOnlyRootFilesystem"]
      and cont["securityContext"]["capabilities"] == {"drop": ["ALL"]} and not cont["securityContext"]["allowPrivilegeEscalation"], "one container, not root, read-only, no service account token")
check(all(cont["resources"][a][b] for a in ("limits", "requests") for b in ("cpu", "memory")) and cont["env"][0] == {"name": "GOMEMLIMIT", "value": "307MiB"}, "requests and limits, and the runtime knows its limit")
check(docs["Deployment", NAME]["spec"]["replicas"] == 1 and docs["Deployment", NAME]["spec"]["strategy"] == {"type": "Recreate"}, "one replica, never two at a time")
secrets = {v["name"]: v["secret"]["secretName"] for v in p["volumes"] if "secret" in v}
check(secrets == {"tls": "the-certificate"} and cont["env"][1:] == [{"name": "OTLP_RECEIVER_TOKEN", "valueFrom": {"secretKeyRef": {"name": "the-token", "key": "token"}}}],
      "the certificate is mounted and the token is a variable, each from its Secret, and neither is optional")
none, _ = render(merged(GOOD, {"resources": {"limits": {"memory": None}}}))
check([e["name"] for e in pod(none)["containers"][0]["env"]] == ["OTLP_RECEIVER_TOKEN"], "without a memory limit: the token's variable alone")
export = yaml.safe_load((ROOT / "charts/otel-collector-export/Chart.yaml").read_text())
check(cont["image"].endswith(f"opentelemetry-collector-contrib:{export['appVersion']}"), "the collector image is the one of the export")
check({(x["port"], x["targetPort"]) for x in docs["Service", NAME]["spec"]["ports"]} == {(4317, "otlp-grpc"), (4318, "otlp-http")}, "the Service has 4317 and 4318, and no metrics")

# ---- the policies
np = docs["NetworkPolicy", NAME]["spec"]
label = {"app.kubernetes.io/name": "otel-collector-export"}
peer = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "krateo-system"}}, "podSelector": {"matchLabels": label}}
check(np["policyTypes"] == ["Ingress", "Egress"] and np["egress"] == [], "outgoing: nothing")
check(len(np["ingress"]) == 1 and np["ingress"][0]["from"] == [peer] and [x["port"] for x in np["ingress"][0]["ports"]] == [4317, 4318], "incoming: the export's pods in its namespace, one peer with both selectors")
r = subprocess.run(["helm", "template", "x", str(ROOT / "charts/otel-collector-export"), "-n", "krateo-system", "-f", str(ROOT / "charts/otel-collector-export/ci/default-values.yaml")], capture_output=True, text=True)
have = [d["spec"]["template"]["metadata"]["labels"] for d in yaml.safe_load_all(r.stdout) if d and d["kind"] in ("Deployment", "StatefulSet")]
check(len(have) == 1 and label.items() <= have[0].items(), "the export's own chart gives its pods that label")
reader = {"podSelector": {"matchLabels": {"app": "reader"}}}
docs, _ = render(merged(GOOD, {"metrics": {"allowFrom": [reader]}, "sender": {"egressPolicy": True}}))
np = docs["NetworkPolicy", NAME]["spec"]
check(len(np["ingress"]) == 2 and np["ingress"][1] == {"from": [reader], "ports": [{"protocol": "TCP", "port": 8888}]}, "a named reader gets 8888 only")
s = docs["NetworkPolicy", NAME + "-sender"]
check(s["metadata"]["namespace"] == "krateo-system" and s["spec"]["policyTypes"] == ["Egress"] and s["spec"]["podSelector"] == {"matchLabels": label}
      and s["spec"]["egress"][0]["to"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": NS}}, "podSelector": {"matchLabels": {"app.kubernetes.io/name": NAME, "app.kubernetes.io/instance": "r"}}}],
      "egressPolicy: in the sender's namespace, outgoing to this receiver only")
docs, _ = render(merged(GOOD, {"networkPolicy": {"enabled": False}}))
check(docs and not [k for k in docs if k[0] == "NetworkPolicy"], "networkPolicy.enabled false: none")

# ---- open, and with the files
docs, _ = render(OPEN)
c = relay(docs)
check(all(set(x) == {"endpoint"} for x in c["receivers"]["otlp"]["protocols"].values()) and not re.search("bearertokenauth|OTLP_RECEIVER_TOKEN|redaction", json.dumps([c, pod(docs)])) and not [v for v in pod(docs)["volumes"] if "secret" in v],
      "plaintext and no token, when both are switched on by name")
docs, _ = render(merged(GOOD, {"store": {"enabled": True, "storageClassName": "fast"}}))
c = relay(docs)
check(c["exporters"]["file/store"] == {"path": "/data/telemetry.json", "rotation": {"max_megabytes": 100, "max_backups": 10, "max_days": 7}}, "store: a size, a number of files and an age")
check({n for n, x in c["service"]["pipelines"].items() if "file/store" in x["exporters"]} == {"logs", "metrics", "traces"}, "store: each kind once, audit records with the logs")
pvc = docs["PersistentVolumeClaim", NAME]["spec"]
check(pvc["resources"]["requests"]["storage"] == "2Gi" and pvc["storageClassName"] == "fast" and {"name": "store", "persistentVolumeClaim": {"claimName": NAME}} in pod(docs)["volumes"], "store: the volume")
for n, x in c["service"]["pipelines"].items():
    for part in ("receivers", "processors", "exporters"):
        for i in x.get(part, []):
            check(i in c.get(part, {}) or i in c["connectors"], f"{n}: {i} is defined")

# ---- certManager: nothing made by hand
CERTS = {"certManager": {"enabled": True}}
PLATFORM = "krateo-system"


def by_place(values, chart=CHART):
    """{(kind, namespace, name): object}; render() leaves the namespace out."""
    with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
        json.dump(values, f)
        f.flush()
        r = subprocess.run(["helm", "template", "r", str(chart), "-n", NS, "-f", f.name], capture_output=True, text=True)
    if r.returncode:
        return None
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    got = {(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]): d for d in docs}
    return got if len(got) == len(docs) else None


def wrong(docs):
    """What in a render with certManager breaks a rule of the design; empty = nothing. The planted mistakes below show that each rule is looked at."""
    if docs is None:
        return ["it does not render, or renders an object twice"]
    bad = []
    if [k for k in docs if k[0].startswith("Cluster")]:
        bad.append("something is cluster-wide")
    for ns, who in ((NS, "server"), (PLATFORM, "client")):
        ca, leaf = docs.get(("Certificate", ns, f"{NAME}-{who}-ca")), docs.get(("Certificate", ns, f"{NAME}-{who}"))
        issuer, first = docs.get(("Issuer", ns, f"{NAME}-{who}-ca")), docs.get(("Issuer", ns, f"{NAME}-selfsigned"))
        if not (ca and leaf and issuer and first):
            bad.append(f"{who}: a certificate or an issuer is missing in {ns}")
            continue
        ca, leaf = ca["spec"], leaf["spec"]
        if not (ca["isCA"] and ca["issuerRef"] == {"group": "cert-manager.io", "kind": "Issuer", "name": f"{NAME}-selfsigned"} and first["spec"] == {"selfSigned": {}} and issuer["spec"] == {"ca": {"secretName": ca["secretName"]}}
                and leaf["issuerRef"] == {"group": "cert-manager.io", "kind": "Issuer", "name": f"{NAME}-{who}-ca"}):
            bad.append(f"{who}: not issued by the CA of its own namespace")
        if ca["privateKey"]["rotationPolicy"] != "Never" or leaf["privateKey"]["rotationPolicy"] != "Always":
            bad.append(f"{who}: the CA changes its key at a renewal, or the certificate does not")
        if leaf["usages"] != ["digital signature", f"{who} auth"] or leaf.get("isCA"):
            bad.append(f"{who}: the certificate is good for something else")
    for ns, to, who, kind, resource in ((NS, PLATFORM, "server", "Secret", "secrets"), (PLATFORM, NS, "client", "ConfigMap", "configmaps")):
        target = f"{NAME}-{who}-ca-public"
        empty, role, binding = docs.get((kind, to, target)), docs.get(("Role", to, target)), docs.get(("RoleBinding", to, target))
        if not (empty and role and binding):
            bad.append(f"{who}: the object that crosses, or the right to write it, is missing")
            continue
        if "data" in empty or "stringData" in empty:
            bad.append(f"{who}: the chart writes content into {target}, and an upgrade would take the certificate away")
        if role["rules"] != [{"apiGroups": [""], "resources": [resource], "resourceNames": [target], "verbs": ["patch"]}]:
            bad.append(f"{who}: the right is more than patch on one object")
        if binding["subjects"] != [{"kind": "ServiceAccount", "name": f"{NAME}-publisher", "namespace": ns}]:
            bad.append(f"{who}: the right is somebody else's")
        p = docs["Deployment", ns, f"{NAME}-publisher"]["spec"]["template"]
        sources = [v["secret"] for v in p["spec"]["volumes"] if "secret" in v]
        if [(x["secretName"], x.get("items")) for x in sources] != [(f"{NAME}-{who}", [{"key": "ca.crt", "path": "ca.crt"}])]:
            bad.append(f"{who}: the publisher's pod has more of the Secret than the public certificate")
        c = p["spec"]["containers"][0]
        if {e["name"]: e["value"] for e in c["env"]} != {"TARGET": f"/api/v1/namespaces/{to}/{resource}/{target}", "FIELD": "stringData" if kind == "Secret" else "data"}:
            bad.append(f"{who}: the publisher writes to another place")
        if not (c["securityContext"]["readOnlyRootFilesystem"] and c["securityContext"]["capabilities"] == {"drop": ["ALL"]} and p["spec"]["securityContext"]["runAsNonRoot"] and c["resources"]["limits"]["memory"]):
            bad.append(f"{who}: the publisher's pod is not locked down")
        for selector in (docs["Service", NS, NAME]["spec"]["selector"], docs["NetworkPolicy", NS, NAME]["spec"]["podSelector"]["matchLabels"]):
            if selector.items() <= p["metadata"]["labels"].items():
                bad.append(f"{who}: the receiver's Service or policy selects the publisher")
    c = yaml.safe_load(docs["ConfigMap", NS, NAME]["data"]["relay"])
    for proto in ("grpc", "http"):
        tls = c["receivers"]["otlp"]["protocols"][proto].get("tls", {})
        if not (tls.get("client_ca_file") == "/etc/otlp-receiver/client-ca/ca.crt" and tls.get("client_ca_file_reload") is True and tls.get("reload_interval") == "5m" and tls.get("cert_file")):
            bad.append(f"{proto}: lets in a sender without a certificate, or does not read a renewed one")
    vols = {v["name"]: v for v in docs["Deployment", NS, NAME]["spec"]["template"]["spec"]["volumes"]}
    if vols["tls"]["secret"]["secretName"] != f"{NAME}-server" or vols.get("client-ca", {}).get("configMap") != {"name": f"{NAME}-client-ca-public", "items": [{"key": "ca.crt", "path": "ca.crt"}]}:
        bad.append("the receiver's pod reads another certificate or another CA")
    return bad


docs = by_place(CERTS)
check(wrong(docs) == [], f"certManager.enabled alone renders what the design says {wrong(docs)}")
check(not re.search("bearertokenauth|OTLP_RECEIVER_TOKEN|redaction", json.dumps([docs["ConfigMap", NS, NAME], docs["Deployment", NS, NAME]])), "and no token is asked for")
check({k[1] for k in docs} == {NS, PLATFORM}, "objects in the release namespace and the sender's only")
check(docs["Certificate", NS, NAME + "-server"]["spec"]["dnsNames"][0] == f"{NAME}.{NS}.svc" and docs["Certificate", NS, NAME + "-server"]["spec"]["duration"] == "2160h", "the certificate is for the Service's name, for 90 days")
images = yaml.safe_load((CHART / "Chart.yaml").read_text())["annotations"]["krateo.io/images"].split()
check({c["image"] for d in docs.values() if d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"]} == set(images), "every image is in the chart's annotation")
off = by_place(GOOD)
check(not [k for k in off if k[0] in ("Certificate", "Issuer", "Role", "RoleBinding", "ServiceAccount", "Secret") or k[1] != NS or "publisher" in k[2]], "off: nothing of it")
check(all(x["tls"]["reload_interval"] == "1h" and "client_ca_file" not in x["tls"] for x in yaml.safe_load(off["ConfigMap", NS, NAME]["data"]["relay"])["receivers"]["otlp"]["protocols"].values()), "off: TLS as in 0.1.0")
other = by_place(merged(CERTS, {"sender": {"namespace": "elsewhere"}}))
check(bool(other) and {k[1] for k in other} == {NS, "elsewhere"} and other["Role", "elsewhere", NAME + "-server-ca-public"], "another sender namespace: the client's side is there")
for label, more in (("a certificate Secret", {"tls": GOOD["tls"]}), ("a token Secret", {"auth": GOOD["auth"]}), ("plaintext", {"tls": OPEN["tls"]}), ("no token", {"auth": OPEN["auth"]})):
    refused(f"certManager and {label}", merged(CERTS, more), "certManager.enabled makes the certificates of both sides")
for key, value, word in (("duration", "90d", "certManager.duration"), ("renewBefore", "30m", "certManager.renewBefore"), ("renewBefore", "2160h", "must be shorter"), ("reloadInterval", "soon", "certManager.reloadInterval")):
    refused(f"certManager.{key} {value}", merged(CERTS, {"certManager": {key: value}}), word)
refused("the unknown key certManager.nothing", merged(CERTS, {"certManager": {"nothing": "x"}}), "nothing")
refused("certManager in krateo-system", CERTS, "a namespace of its own", ns=PLATFORM)

# every ci/*-values.yaml together, as the checks of a release render the chart
r = subprocess.run(["helm", "template", "r", str(CHART), "-n", NS, *[x for f in sorted(CHART.glob("ci/*-values.yaml")) for x in ("-f", str(f))]], capture_output=True, text=True)
ran = {c["image"] for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"]} if r.returncode == 0 else set()
check(ran == set(images), f"all ci values together render, with every image of the annotation {r.stderr[-300:]}")

# helm upgrade --reuse-values takes the earlier chart's defaults, which have no certManager
with tempfile.TemporaryDirectory() as tmp:
    copy = pathlib.Path(tmp) / NAME
    shutil.copytree(CHART, copy)
    v = yaml.safe_load((copy / "values.yaml").read_text())
    check(bool(v.pop("certManager", None)), "the defaults have certManager (the control)")
    (copy / "values.yaml").write_text(yaml.safe_dump(v))
    for label, more in (("TLS and a token", GOOD), ("neither", OPEN)):
        check(bool(by_place(more, copy)) and by_place(more, copy) == by_place(more), f"values without certManager, {label}: the same render")
    got, err = render(CERTS, chart=copy)
    check(not got and "--reset-then-reuse-values" in err and "nil pointer" not in err, "values without certManager, and certManager.enabled: refused, and the message names the option to use")

# each rule, broken on purpose in a copy of the chart
PLANTED = (
    ("the whole Secret is mounted in the publisher", "publishers.yaml", "            items:\n              - key: ca.crt\n                path: ca.crt\n", "", "more of the Secret"),
    ("the publisher may read as well", "publishers.yaml", "verbs: [patch]", "verbs: [get, patch]", "more than patch"),
    ("the publisher may write every object of the kind", "publishers.yaml", "    resourceNames: [{{ $target }}]\n", "", "more than patch"),
    ("the chart writes the object's content", "publishers.yaml", "---\napiVersion: rbac.authorization.k8s.io/v1\nkind: Role\n", "data: {}\n---\napiVersion: rbac.authorization.k8s.io/v1\nkind: Role\n", "writes content"),
    ("the right goes to an account of the other side", "publishers.yaml", "    name: {{ $pub }}\n    namespace: {{ $side.from }}\n---", "    name: {{ $pub }}\n    namespace: {{ $side.to }}\n---", "somebody else's"),
    ("a ClusterIssuer signs", "certificates.yaml", "    kind: Issuer\n    name: {{ $ca }}", "    kind: ClusterIssuer\n    name: {{ $ca }}", "its own namespace"),
    ("the CA's key changes at a renewal", "certificates.yaml", "rotationPolicy: Never", "rotationPolicy: Always", "changes its key"),
    ("a certificate for both directions", "certificates.yaml", "{{ $side.who }} auth]", "server auth, client auth]", "good for something else"),
    ("no client certificate is demanded", "configmap.yaml", "  client_ca_file: /etc/otlp-receiver/client-ca/ca.crt\n", "", "without a certificate"),
    ("the client CA is read at the start only", "configmap.yaml", "  client_ca_file_reload: true\n", "", "does not read a renewed one"),
    ("the publisher carries the receiver's name", "_helpers.tpl", "app.kubernetes.io/name: krateo-otlp-receiver-publisher", "app.kubernetes.io/name: krateo-otlp-receiver", "selects the publisher"),
)
for label, file, old, new, word in PLANTED:
    with tempfile.TemporaryDirectory() as tmp:
        copy = pathlib.Path(tmp) / NAME
        shutil.copytree(CHART, copy)
        text = (copy / "templates" / file).read_text()
        (copy / "templates" / file).write_text(text.replace(old, new))
        found = wrong(by_place(CERTS, copy))
        check(text.count(old) == 1 and any(word in x for x in found), f"planted: {label}: found" + ("" if any(word in x for x in found) else f" (place {text.count(old)}, {found})"))

# ---- the publisher's own code, without a cluster
space = {"__name__": "publish"}
exec(compile((CHART / "files/publish.py").read_text(), "publish.py", "exec"), space)
PEM = "-----BEGIN CERTIFICATE-----\nTUFERQ==\n-----END CERTIFICATE-----\n"
check(space["certificates"](PEM) == PEM and space["certificates"](PEM + "\n" + PEM).count("BEGIN") == 2, "publisher: one certificate, and a list of two")
for label, text in (("a private key next to it", PEM + "-----BEGIN PRIVATE KEY-----\nTUFERQ==\n-----END PRIVATE KEY-----\n"), ("an empty file", ""), ("other text", "hello\n" + PEM)):
    try:
        space["certificates"](text)
        said = None
    except ValueError as e:
        said = str(e)
    check(bool(said) and "TUFERQ" not in said, f"publisher: {label}: nothing is published, and the message holds nothing of the file")
print(f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
