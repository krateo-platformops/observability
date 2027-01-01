#!/usr/bin/env python3
"""charts/krateo-otlp-receiver, by `helm template` only: what it refuses, what it renders off and on, and its schema.

Run: python3 tests/otlp-receiver-render.py [repo-root]     Needs helm and PyYAML. Exit 0 = passed."""
import json
import pathlib
import re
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


def render(values, ns=NS):
    with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
        json.dump(values, f)
        f.flush()
        r = subprocess.run(["helm", "template", "r", str(CHART), "-n", ns, "-f", f.name], capture_output=True, text=True)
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
print(f"{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
