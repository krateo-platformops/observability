#!/usr/bin/env python3
"""krateo-otlp-receiver with certManager.enabled and otel-collector-export, on a real cluster with cert-manager: no Secret is made by a person.

Asserted:
  1. without cert-manager in the cluster the install fails, names the missing kind, and leaves no release;
  2. with it: both certificates are issued, both public CA certificates reach the other namespace, and the receiver runs; each object that crosses holds
     ca.crt alone, without a private key; the accounts that write them may do that and nothing else; their pods have no key mounted;
  3. no certificate, one of another CA, and one of a CA that has the same name: on 4317 and on 4318 the SERVER ends the connection with the TLS alert that says so,
     and nothing is counted; without TLS nothing is accepted. Before and after each group, from the same pod to the same address, the sender's own certificate
     is accepted on both ports, and a record over HTTP and one over gRPC are counted once (the control);
  4. through the export: known numbers of logs, audit records, metrics and traces are counted exactly, over HTTP and gRPC;
  5. both certificates renewed: the receiver shows the new one without a restart, and everything sent afterwards is counted;
  6. a client CA with ANOTHER key: the old client certificate is refused on both ports by the server's TLS alert, and after every connection was cut the SAME pod of the export delivers again:
     it read its new certificate without a restart;
  7. both CAs renewed as cert-manager does it by itself, with the same key: the export, which still has the old CA certificate, goes on delivering after
     every connection was cut;
  8. a server CA with another key: nothing arrives until the export is restarted, and then everything does (the one restart docs/otlp-receiver.md names);
  9. the same release applied again, unchanged and then with a changed value: looked at all the time, both objects that cross hold their certificate, and
     what is sent afterwards is counted exactly;
 10. removal and installation under the same name: only the four Secrets that docs/otlp-receiver.md names are left in between, the new installation uses the
     same four certificates, and delivery is exact;
 11. uninstall: again only those four are left, and the page's commands delete them;
 12. from the published versions before (PUBLISHED below) with Secrets made by hand: an upgrade with --reuse-values goes on delivering; then the change to
     certManager in the page's steps, and the rollback to the published versions with their values: each time what the export took meanwhile arrives, exactly.
Printed as MEASURED, not judged: how long the install, each renewal and each change took.

CNI, CILIUM_SETUP_DIR, --keep and what it needs: as tests/otlp-receiver-kind.py, whose helpers it uses. cert-manager comes from its chart repository.
Run: python3 tests/otlp-receiver-certificates-kind.py [repo-root] [--keep]    Exit 0 = passed."""
import base64
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

_spec = importlib.util.spec_from_file_location("receiver_kind", pathlib.Path(__file__).resolve().parent / "otlp-receiver-kind.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)
check, sh, kc, until = R.check, R.sh, R.kc, R.until
NS, PLATFORM, NAME, HOST, WORK, CNI = R.NS, R.PLATFORM, R.NAME, R.HOST, R.WORK, R.CNI
# The version of the platform's cert-manager component; the same as in tests/clickhouse-tls-changeover-kind.py.
CM_VERSION = os.environ.get("CERT_MANAGER_VERSION", "v1.21.1")
CM_IMAGES = [f"quay.io/jetstack/cert-manager-{x}:{CM_VERSION}" for x in ("controller", "webhook", "cainjector", "startupapicheck")]
SIDECAR = "quay.io/kiwigrid/k8s-sidecar:2.10.1"
SERVER_CA, SERVER, CLIENT_CA, CLIENT = (f"{NAME}-{x}" for x in ("server-ca", "server", "client-ca", "client"))
SERVER_PUBLIC, CLIENT_PUBLIC, PUBLISHER = SERVER_CA + "-public", CLIENT_CA + "-public", NAME + "-publisher"
RELOAD = "20s"
# The last versions without certManager and without tls.reloadInterval, from the registry.
OCI = "oci://ghcr.io/krateo-platformops/charts/"
PUBLISHED = {NAME: "0.1.0", "otel-collector-export": "0.1.10"}
EXPORT_POD = ("get", "pods", "-l", "app.kubernetes.io/instance=e", "-o", "json")

# One log record over HTTP. Arguments: the folder with tls.crt and tls.key or "", the body, the scheme.
SEND = """
import http.client, os, ssl, sys, urllib.error, urllib.request
folder, body, scheme = sys.argv[1:4]
tls = ssl.create_default_context(cafile="/server-ca/ca.crt")
if folder:
    tls.load_cert_chain(folder + "/tls.crt", folder + "/tls.key")
try:
    print(urllib.request.urlopen(urllib.request.Request(f"{scheme}://%s:4318/v1/logs", body.encode(), {"Content-Type": "application/json"}), timeout=10, context=tls).status)
except urllib.error.HTTPError as e:
    print(e.code)
except (OSError, http.client.HTTPException) as e:
    print("no answer:", str(e)[:200])
""" % HOST
# What each port does with a certificate: a TLS connection is opened, nothing is sent, and the answer is read. With TLS 1.3 a server looks at the client's
# certificate after the client's side is done, so only this read shows a refusal; and data sent before it could hide the alert behind a reset connection.
# Arguments: the folder with tls.crt and tls.key or "", the host.
HANDSHAKE = """
import json, socket, ssl, sys
folder, host = sys.argv[1:3]
out = {}
for port, proto in ((4317, "h2"), (4318, "")):
    tls = ssl.create_default_context(cafile="/server-ca/ca.crt")
    if proto:  # a gRPC server ends a connection that does not ask for it
        tls.set_alpn_protocols([proto])
    if folder:
        tls.load_cert_chain(folder + "/tls.crt", folder + "/tls.key")
    try:
        with socket.create_connection((host, port), timeout=10) as c, tls.wrap_socket(c, server_hostname=host) as s:
            s.settimeout(5)
            try:
                out[port] = "open" if s.recv(1) else "closed without an alert"
            except TimeoutError:
                out[port] = "open"
    except OSError as e:
        out[port] = type(e).__name__ + ": " + str(e)[:160]
print(json.dumps(out))
"""
# A gRPC client's first bytes without TLS. A server that speaks plaintext answers with a SETTINGS frame.
PLAIN = """
import socket, sys
with socket.create_connection((sys.argv[1], 4317), timeout=10) as c:
    c.sendall(b"PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n" + bytes([0, 0, 0, 4, 0, 0, 0, 0, 0]))
    try:
        got = c.recv(64)
        print("closed" if not got else "a TLS alert" if got[0] == 21 else "an answer")
    except ConnectionError:
        print("closed")
    except TimeoutError:
        print("no end")
"""
# The fingerprint of the certificate a port shows.
SHOWN = """
import hashlib, socket, ssl
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE
for port in (4317, 4318):
    try:
        with socket.create_connection(("%s", port), timeout=10) as c, tls.wrap_socket(c, server_hostname="%s") as s:
            print(hashlib.sha256(s.getpeercert(True)).hexdigest())
    except OSError as e:
        print("none:" + type(e).__name__)
""" % (HOST, HOST)


def held(name, ns, kind="secret"):
    """The content of a Secret or ConfigMap, {} when there is none. Never printed."""
    text = kc("get", kind, name, "-o", "json", "--ignore-not-found", ns=ns)
    data = (json.loads(text).get("data") or {}) if text.strip() else {}
    return {k: base64.b64decode(v).decode() for k, v in data.items()} if kind == "secret" else data


def fingerprint(pem):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem[:pem.index("-----END CERTIFICATE-----")] + "-----END CERTIFICATE-----\n")).hexdigest()


def public_key(pem):
    return sh("openssl", "x509", "-pubkey", "-noout", input=pem)


def ready(name, ns):
    c = json.loads(kc("get", "certificate", name, "-o", "json", ns=ns)).get("status", {}).get("conditions", [])
    return {x["type"]: x["status"] for x in c}.get("Ready") == "True" and not [x for x in c if x["type"] == "Issuing" and x["status"] == "True"]


def renewed(label, name, ns, how):
    """Run how(), wait for another certificate in the Secret `name`, and return it."""
    before = held(name, ns).get("tls.crt", "")
    how()
    got = until(lambda: (lambda x: x if x.get("tls.crt") and x["tls.crt"] != before and ready(name, ns) else None)(held(name, ns)), 180)
    check(bool(got), f"{label}: a new certificate was issued")
    return got or held(name, ns)


def renew(name, ns):
    """What cert-manager does when the time has come, asked for now (the same as `cmctl renew`)."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    kc("patch", "certificate", name, "--subresource=status", "--type=json", "-p", json.dumps([{"op": "add", "path": "/status/conditions/-", "value": {
        "type": "Issuing", "status": "True", "reason": "ManuallyTriggered", "message": "asked for by the test", "lastTransitionTime": now}}]), ns=ns)


def handed_over():
    """Both public objects hold the CA of the certificate that is in use on the other side."""
    return (held(SERVER_PUBLIC, PLATFORM).get("ca.crt", "").split() == held(SERVER, NS).get("ca.crt", "-").split()
            and held(CLIENT_PUBLIC, NS, "configmap").get("ca.crt", "").split() == held(CLIENT, PLATFORM).get("ca.crt", "-").split())


def other_key(ca, leaf, ns):
    """The CA `ca` gets another key, and `leaf` a certificate of it: what happens when somebody deletes both Secrets."""
    key = public_key(held(ca, ns)["tls.crt"])
    new = renewed(f"{ca}, its Secret deleted", ca, ns, lambda: kc("delete", "secret", ca, ns=ns))
    check(public_key(new["tls.crt"]) != key, f"{ca}: with another key")
    for _ in range(3):
        got = renewed(f"{leaf}, its Secret deleted", leaf, ns, lambda: kc("delete", "secret", leaf, ns=ns))
        if got.get("ca.crt", "").split() == new["tls.crt"].split():
            break
    check(got.get("ca.crt", "").split() == new["tls.crt"].split(), f"{leaf}: signed by it")
    t0 = time.time()
    check(bool(until(handed_over, 300)), f"and the other namespace has the new public certificate ({time.time() - t0:.0f} s)")


def probe(code, *a):
    return kc("exec", "labelled", "--", "python3", "-c", code, *a, ns=PLATFORM).strip()


def post(folder, scheme="https"):
    return probe(SEND, folder, R.record("made up"), scheme)


def grpc(address, secret, tls=True):
    """One log record over gRPC from a pod with the export's label, with the client certificate of `secret` ("" = none)."""
    name = "grpc-" + uuid.uuid4().hex[:6]
    args = ["logs", "--otlp-endpoint", f"{HOST}:4317", "--workers", "1", "--logs", "1", *(["--ca-cert", "/server-ca/ca.crt"] if tls else ["--otlp-insecure"])]
    volumes = {"server-ca": SERVER_PUBLIC}
    if secret:
        volumes["client"] = secret
        args += ["--mtls", "--client-cert", "/client/tls.crt", "--client-key", "/client/tls.key"]
    R.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": R.EXPORT_LABEL}, "spec": {
        "restartPolicy": "Never", "hostAliases": [{"ip": address, "hostnames": [HOST]}], "dnsPolicy": "None", "dnsConfig": {"nameservers": ["127.0.0.1"]},
        "volumes": [{"name": v, "secret": {"secretName": s}} for v, s in volumes.items()], "terminationGracePeriodSeconds": 1,
        "containers": [{"name": "g", "image": R.TELEMETRYGEN, "imagePullPolicy": "IfNotPresent", "args": args,
                        "volumeMounts": [{"name": v, "mountPath": "/" + v} for v in volumes]}]}}, PLATFORM)
    until(lambda: kc("get", "pod", name, "-o", "jsonpath={.status.phase}", ns=PLATFORM).strip() in ("Succeeded", "Failed"), 90)
    said = kc("logs", name, ns=PLATFORM, check=False)
    kc("delete", "pod", name, ns=PLATFORM)
    return said


def handshake(folder):
    """{port: what it did} for a connection with the certificate in `folder` ("" = none)."""
    return json.loads(probe(HANDSHAKE, folder, HOST))


def let_in(label):
    """The control: the sender's own certificate is accepted on both ports."""
    got = handshake("/right")
    check(got == {"4317": "open", "4318": "open"}, f"{label}: the sender's own certificate is accepted on both ports (the control) {got}")


# The server's alert, in the words of OpenSSL: without a certificate, and with one it does not accept. A failure on the client's own side has no "alert" in it.
NO_CERTIFICATE, NOT_ACCEPTED = r"alert[ _]certificate[ _]required", r"alert[ _](unknown[ _]ca|bad[ _]certificate)"


def refused(label, folder, alert):
    got = handshake(folder)
    for port, proto in (("4317", "gRPC"), ("4318", "HTTP")):
        check(bool(re.search(alert, got[port], re.I)), f"{proto} ({port}), {label}: refused by the server's TLS alert ({got[port]})")


def own_client(prefix, ca_name):
    """A client certificate of a CA made here, as the Secret <prefix> in the export's namespace."""
    def run(*a):
        sh("openssl", *a, cwd=WORK)
    (WORK / "client.cnf").write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=clientAuth\n")
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={ca_name}", "-keyout", f"{prefix}-ca.key", "-out", f"{prefix}-ca.crt", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={CLIENT}", "-keyout", f"{prefix}.key", "-out", f"{prefix}.csr")
    run("x509", "-req", "-in", f"{prefix}.csr", "-CA", f"{prefix}-ca.crt", "-CAkey", f"{prefix}-ca.key", "-CAcreateserial", "-days", "2", "-extfile", "client.cnf", "-out", f"{prefix}.crt")
    R.secret(prefix, PLATFORM, {"tls.crt": (WORK / f"{prefix}.crt").read_text(), "tls.key": (WORK / f"{prefix}.key").read_text()}, "kubernetes.io/tls")


def one_pod(text):
    """(uid, restarts) of the only pod in a list."""
    pods = [p for p in json.loads(text)["items"] if not p["metadata"].get("deletionTimestamp")]
    return [(p["metadata"]["uid"], sum(c["restartCount"] for c in p["status"].get("containerStatuses", []))) for p in pods]


def export_pod():
    return one_pod(kc(*EXPORT_POD))


def the_receiver():
    return one_pod(kc("get", "pods", "-l", f"app.kubernetes.io/name={NAME}", "-o", "json", ns=NS))


def cut():
    """A new pod of the receiver: every connection to the old one is gone, and the counters begin at zero."""
    old = the_receiver()
    kc("delete", "pod", "-l", f"app.kubernetes.io/name={NAME}", ns=NS)
    until(lambda: the_receiver() and the_receiver() != old, 60)
    kc("rollout", "status", f"deploy/{NAME}", "--timeout=180s", ns=NS)
    time.sleep(15)  # the network plugin takes a policy over after a moment


def gone(pods):
    """Wait until these pods of the receiver are no longer there, not even ending."""
    ids = {uid for uid, _ in pods}
    left = until(lambda: not ids & {p["metadata"]["uid"] for p in json.loads(kc("get", "pods", "-l", f"app.kubernetes.io/name={NAME}", "-o", "json", ns=NS))["items"]}, 120)
    check(bool(left), "the receiver's earlier pod is gone")


def crossing():
    """[(uid, has a certificate)] of the two objects that cross."""
    out = []
    for name, ns, kind in ((SERVER_PUBLIC, PLATFORM, "secret"), (CLIENT_PUBLIC, NS, "configmap")):
        text = kc("get", kind, name, "-o", "json", "--ignore-not-found", ns=ns)
        o = json.loads(text) if text.strip() else {}
        out.append((o.get("metadata", {}).get("uid"), bool((o.get("data") or {}).get("ca.crt"))))
    return out


def applied(label, root, values):
    """Apply the release again and look at the two objects all the time, from before it until 15 s after everything is Ready."""
    before, stop, seen, broken = crossing(), threading.Event(), [], []

    def look():
        try:
            while not stop.is_set():
                seen.append((time.time(), all(full for _, full in crossing())))
                time.sleep(0.3)
        except BaseException as e:  # a failed kubectl ends with SystemExit; it must not pass for "nothing seen"
            broken.append(repr(e)[:300])
    watcher = threading.Thread(target=look)
    watcher.start()
    try:
        R.install_receiver(root, values)
    finally:
        stop.set()
        watcher.join()
    without = sum(b[0] - a[0] for a, b in zip(seen, seen[1:]) if not a[1])
    longest = max((b[0] - a[0] for a, b in zip(seen, seen[1:])), default=0)
    print(f"MEASURED {CNI} | {label}: {without:.1f} s without a certificate in one of the two objects ({len(seen)} looks, at most {longest:.1f} s apart)", flush=True)
    check(not broken and len(seen) >= 10 and all(full for _, full in seen), f"{label}: both objects held their certificate at every look {broken or ''}")
    check(crossing() == before and all(full for _, full in before), f"{label}: they are the same objects")


def helm_list(ns):
    return {x["name"]: x["chart"] for x in json.loads(R.helm(ns, "list", "-o", "json"))}


def export_ready():
    """The export with its queue on disk: its one pod is the new one, and runs."""
    kc("rollout", "status", "statefulset/krateo-otel-export", "--timeout=400s")
    until(lambda: len(json.loads(kc(*EXPORT_POD))["items"]) == 1, 120)
    time.sleep(15)


def issued():
    """The four certificates that cert-manager keeps in Secrets, by fingerprint."""
    return {n: fingerprint(held(n, ns)["tls.crt"]) for n, ns in ((SERVER_CA, NS), (SERVER, NS), (CLIENT_CA, PLATFORM), (CLIENT, PLATFORM))}


def may(account_ns, verb, what, ns):
    return kc("auth", "can-i", verb, what, f"--as=system:serviceaccount:{account_ns}:{PUBLISHER}", ns=ns, check=False).strip() == "yes"


def secrets_in(ns):
    return {x["metadata"]["name"] for x in json.loads(kc("get", "secrets", "-o", "json", ns=ns))["items"] if not x["type"].startswith("helm.sh/")}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    if CNI not in ("kindnet", "cilium"):
        raise SystemExit("CNI is kindnet or cilium")
    images = (R.IMG, R.PY, R.TELEMETRYGEN, SIDECAR, *CM_IMAGES)
    R.fetch(images)
    values = {"certManager": {"enabled": True, "reloadInterval": RELOAD}, "sender": {"egressPolicy": True},
              "metrics": {"allowFrom": [{"podSelector": {"matchLabels": {"app": "reader"}}}]}}
    (WORK / "receiver.yaml").write_text(json.dumps(values))
    try:
        R.create_cluster(images)
        print("--- 1. without cert-manager", flush=True)
        r = subprocess.run(["helm", "--kubeconfig", R.KC, "--kube-context", f"kind-{R.CLUSTER}", "-n", NS, "upgrade", "--install", "r", str(root / "charts" / NAME), "-f", str(WORK / "receiver.yaml")],
                           capture_output=True, text=True)
        check(r.returncode != 0 and 'no matches for kind "Certificate" in version "cert-manager.io/v1"' in r.stderr, "the install fails and names the missing kind")
        check(json.loads(R.helm(NS, "list", "-a", "-o", "json")) == [], "and leaves no release")
        R.helm("cert-manager", "upgrade", "--install", "cert-manager", "cert-manager", "--repo", "https://charts.jetstack.io", "--version", CM_VERSION,
               "--create-namespace", "--set", "crds.enabled=true", "--wait", "--timeout", "10m")

        print("--- 2. nothing made by hand", flush=True)
        check(not secrets_in(NS) and not secrets_in(PLATFORM), "before: no Secret in either namespace")
        t0 = time.time()
        R.install_receiver(root, values)
        for ns in (NS, PLATFORM):
            kc("rollout", "status", f"deploy/{PUBLISHER}", "--timeout=300s", ns=ns)
        print(f"MEASURED {CNI} | all Ready {time.time() - t0:.0f} s after the install began (15 of them a fixed wait)", flush=True)
        check(the_receiver()[0][1] == 0, "the receiver runs, without a restart")
        until(lambda: len(secrets_in(NS)) == 2 and len(secrets_in(PLATFORM)) == 3, 60)  # cert-manager keeps the next key in a Secret of its own while it issues
        check(secrets_in(NS) == {SERVER_CA, SERVER} and secrets_in(PLATFORM) == {CLIENT_CA, CLIENT, SERVER_PUBLIC}, f"the Secrets are the named ones {sorted(secrets_in(NS))} {sorted(secrets_in(PLATFORM))}")
        check(handed_over(), "each side has the other side's CA certificate")
        for label, got in (("the Secret", held(SERVER_PUBLIC, PLATFORM)), ("the ConfigMap", held(CLIENT_PUBLIC, NS, "configmap"))):
            check(set(got) == {"ca.crt"} and "PRIVATE KEY" not in json.dumps(got) and got["ca.crt"].count("BEGIN CERTIFICATE") == 1, f"{label} that crosses holds one certificate and nothing else")
        check(public_key(held(SERVER, NS)["ca.crt"]) != public_key(held(CLIENT, PLATFORM)["ca.crt"]), "the two CAs are different ones")
        for ns, to, kind, target in ((NS, PLATFORM, "secret", SERVER_PUBLIC), (PLATFORM, NS, "configmap", CLIENT_PUBLIC)):
            check(may(ns, "patch", f"{kind}/{target}", to), f"the account in {ns} may patch {target} in {to} (the control)")
            extra = [(v, w, n) for n in (NS, PLATFORM) for v, w in (("get", "secrets"), ("list", "secrets"), ("create", "secrets"), ("patch", "secrets"), ("get", f"{kind}/{target}"), ("delete", f"{kind}/{target}"),
                     ("get", f"secret/{CLIENT}"), ("get", f"secret/{SERVER}"), ("patch", f"secret/{CLIENT}"), ("create", "certificates.cert-manager.io"), ("create", "pods")) if may(ns, v, w, n)]
            check(not extra, f"and nothing else {extra or ''}")
            files = kc("exec", f"deploy/{PUBLISHER}", "--", "python3", "-c", "import os; print(sorted(f for f in os.listdir('/source') if not f.startswith('..')))", ns=ns).strip()
            check(files == "['ca.crt']", f"its pod has the public certificate mounted, and no key ({files})")

        print("--- 3. who is let in", flush=True)
        own_client("other-ca", "another-ca")
        own_client("same-name", CLIENT_CA)
        kept = held(CLIENT, PLATFORM)
        R.secret("first-client", PLATFORM, {k: kept[k] for k in ("tls.crt", "tls.key")}, "kubernetes.io/tls")  # for part 6: the certificate of today
        address = kc("get", "svc", NAME, "-o", "jsonpath={.spec.clusterIP}", ns=NS).strip()
        mounts = {"server-ca": SERVER_PUBLIC, "right": CLIENT, "other-ca": "other-ca", "same-name": "same-name", "first": "first-client"}
        for name, ns, labels, vol in (("labelled", PLATFORM, R.EXPORT_LABEL, mounts), ("reader", NS, {"app": "reader"}, {})):
            R.apply({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": labels}, "spec": {
                "hostAliases": [{"ip": address, "hostnames": [HOST]}], "terminationGracePeriodSeconds": 1, "volumes": [{"name": v, "secret": {"secretName": s}} for v, s in vol.items()],
                "containers": [{"name": "c", "image": R.PY, "imagePullPolicy": "IfNotPresent", "command": ["sleep", "100000"], "volumeMounts": [{"name": v, "mountPath": "/" + v} for v in vol]}]}}, ns)
            kc("wait", "--for=condition=Ready", f"pod/{name}", "--timeout=180s", ns=ns)
        time.sleep(15)  # the network plugin learns of a new pod after a moment
        zero = R.counters()
        got = post("/right")
        check(got == "200" and R.counters() == {**zero, ("log_records", "http"): zero["log_records", "http"] + 1}, f"HTTP, the sender's own certificate: accepted and counted once (the control) ({got})")
        said = grpc(address, CLIENT)
        good = R.counters() == {**zero, ("log_records", "http"): zero["log_records", "http"] + 1, ("log_records", "grpc"): zero["log_records", "grpc"] + 1}
        check(good, "gRPC, the sender's own certificate: accepted and counted once (the control)")
        if not good:
            print(said[-1500:], flush=True)
        zero = R.counters()
        let_in("before the group")
        for label, folder, alert in (("no certificate", "", NO_CERTIFICATE), ("a certificate of another CA", "/other-ca", NOT_ACCEPTED), ("one of a CA with the same name", "/same-name", NOT_ACCEPTED)):
            refused(label, folder, alert)
            got = post(folder)
            check(got.startswith("no answer"), f"HTTP, {label}: a record gets no answer ({got})")
        let_in("after the group")
        got = post("", "http")
        check(got == "400", f"HTTP without TLS: refused ({got})")
        got = probe(PLAIN, HOST)
        check(got in ("closed", "a TLS alert"), f"gRPC without TLS: no answer, and the connection ends ({got})")
        let_in("after the tries without TLS")
        check(R.counters() == zero, "and nothing of all that is counted")
        got = post("/right")
        said = grpc(address, CLIENT)
        good = R.counters() == {**zero, ("log_records", "http"): zero["log_records", "http"] + 1, ("log_records", "grpc"): zero["log_records", "grpc"] + 1}
        check(got == "200" and good, "a record over HTTP and one over gRPC with the sender's own certificate are counted once again (the control)")
        if not good:
            print(said[-1500:], flush=True)

        print("--- 4. through the export", flush=True)
        tls = {"caSecretRef": {"name": SERVER_PUBLIC, "key": "ca.crt"}, "clientCertSecretRef": {"name": CLIENT}, "reloadInterval": RELOAD}
        common = {"signals": ["logs", "metrics", "traces", "audit"], "tls": tls}
        export = json.loads(json.dumps({
            "destinations": [{"name": "over-http", "protocol": "http", "endpoint": f"https://{HOST}:4318", **common}, {"name": "over-grpc", "protocol": "grpc", "endpoint": f"{HOST}:4317", **common}],
            "scope": {"namespaces": ["team-a"]}, "delivery": {"retryMaxElapsedTime": "900s"}, "networkPolicy": {"egress": []}}))
        R.install_export(root, export)
        exporter, receiver = export_pod(), the_receiver()
        check(len(exporter) == 1 and exporter[0][1] == 0, "the export runs, without a restart")
        R.arrives("through the export", R.counters(), R.generate(40), 180)

        print("--- 5. both certificates renewed", flush=True)
        keys = {n: public_key(held(n, ns)["tls.crt"]) for n, ns in ((SERVER, NS), (CLIENT, PLATFORM))}
        new = {n: renewed(n, n, ns, lambda n=n, ns=ns: renew(n, ns)) for n, ns in ((SERVER, NS), (CLIENT, PLATFORM))}
        check(all(public_key(new[n]["tls.crt"]) != keys[n] for n in new), "each with a new key")
        t0 = time.time()
        want = [fingerprint(new[SERVER]["tls.crt"])] * 2
        check(bool(until(lambda: probe(SHOWN).split() == want, 300, 5)), f"the receiver shows the new one on both ports, {time.time() - t0:.0f} s later")
        check(the_receiver() == receiver, "without a restart")
        R.arrives("after the renewal", R.counters(), R.generate(15), 180)
        check(export_pod() == exporter, "the export was not restarted either")

        print("--- 6. a client CA with another key", flush=True)
        other_key(CLIENT_CA, CLIENT, PLATFORM)
        t0 = time.time()
        # "/right" follows the Secret, so for a while it still holds the certificate from before, which the receiver still takes: only together with the end of "/first" does "open" mean the new one.
        check(bool(until(lambda: set(handshake("/first").values()) != {"open"} and set(handshake("/right").values()) == {"open"}, 300, 5)),
              f"the receiver accepts a certificate of the new CA on both ports, and the one from before no more, {time.time() - t0:.0f} s later")
        let_in("before")
        refused("the earlier client certificate", "/first", NOT_ACCEPTED)
        let_in("after")
        check(the_receiver() == receiver, "without a restart of the receiver")
        time.sleep(45)  # the export's mounted files follow those of the test pod, and then its reload interval
        cut()
        R.arrives("every connection cut", R.counters(), R.generate(15), 300)
        check(export_pod() == exporter, "by the same pod of the export, not restarted: it read its new certificate by itself")

        print("--- 7. both CAs renewed, with the same key", flush=True)
        for ca, leaf, ns in ((SERVER_CA, SERVER, NS), (CLIENT_CA, CLIENT, PLATFORM)):
            key = public_key(held(ca, ns)["tls.crt"])
            new_ca = renewed(ca, ca, ns, lambda ca=ca, ns=ns: renew(ca, ns))
            check(public_key(new_ca["tls.crt"]) == key, f"{ca}: the key is the same")
            new_leaf = renewed(leaf, leaf, ns, lambda leaf=leaf, ns=ns: renew(leaf, ns))
            check(new_leaf["ca.crt"].split() == new_ca["tls.crt"].split(), f"{leaf}: signed by the new one")
        check(bool(until(handed_over, 300)), "both new public certificates are on the other side")
        want = [fingerprint(held(SERVER, NS)["tls.crt"])] * 2
        check(bool(until(lambda: probe(SHOWN).split() == want, 300, 5)), "the receiver shows the certificate of the new CA")
        cut()
        R.arrives("every connection cut", R.counters(), R.generate(15), 300)
        check(export_pod() == exporter, "by the same pod of the export, which still has the old CA certificate")

        print("--- 8. a server CA with another key", flush=True)
        other_key(SERVER_CA, SERVER, NS)
        want = [fingerprint(held(SERVER, NS)["tls.crt"])] * 2
        check(bool(until(lambda: probe(SHOWN).split() == want, 300, 5)), "the receiver shows a certificate of it")
        cut()
        zero = R.counters()
        R.plant()
        time.sleep(60)
        check(R.counters() == zero and export_pod() == exporter, "the export does not trust it: nothing arrives")
        kc("rollout", "restart", "deploy/krateo-otel-export")
        kc("rollout", "status", "deploy/krateo-otel-export", "--timeout=300s")
        check(bool(until(lambda: len(json.loads(kc(*EXPORT_POD))["items"]) == 1, 180)), "the export was restarted, the earlier pod is gone")
        time.sleep(15)
        R.arrives("after the restart of the export", R.counters(), R.generate(15), 300)
        problems = sorted(set(re.findall(r'"msg":"([^"]*(?:TLS|handshake)[^"]*)"', R.log())))
        print(f"MEASURED {CNI} | what the receiver's log says about refused connections: {[p[:160] for p in problems[:5]] or 'nothing'}", flush=True)
        for ns in (NS, PLATFORM):
            lines = kc("logs", f"deploy/{PUBLISHER}", "--tail=-1", ns=ns)
            check("published to" in lines and "CERTIFICATE" not in lines, f"the publisher in {ns} says that it wrote, and not what")

        print("--- 9. the same release applied again", flush=True)
        pods = the_receiver()
        applied("unchanged", root, values)
        check(the_receiver() == pods, "unchanged: the receiver was not restarted")
        R.arrives("after the same release was applied again", R.counters(), R.generate(15), 180)
        values["certManager"]["reloadInterval"] = "25s"
        applied("with a changed value", root, values)
        check(the_receiver()[0][0] != pods[0][0], "with a changed value: the receiver is a new pod")
        R.arrives("after a changed value", R.counters(), R.generate(15), 300)

        print("--- 10. removal and installation under the same name", flush=True)
        kinds = "deploy,pods,svc,cm,pvc,networkpolicy,secret,sa,role,rolebinding,certificates.cert-manager.io,issuers.cert-manager.io,certificaterequests.cert-manager.io"
        left = {NS: [f"secret/{SERVER}", f"secret/{SERVER_CA}"], PLATFORM: [f"secret/{CLIENT}", f"secret/{CLIENT_CA}"]}

        def ours(ns):
            return sorted(x for x in kc("get", kinds, "-o", "name", ns=ns).split() if NAME in x)

        def remove():
            check(all(len(ours(ns)) >= 12 for ns in (NS, PLATFORM)), f"before the removal: {len(ours(NS))} and {len(ours(PLATFORM))} objects (the control)")
            R.helm(PLATFORM, "uninstall", "e", "--wait", "--timeout", "180s")
            R.helm(NS, "uninstall", "r", "--wait", "--timeout", "180s")
            until(lambda: all(ours(ns) == left[ns] for ns in left), 180)
            for ns in left:
                check(ours(ns) == left[ns], f"{ns}: only the two issued Secrets are left {ours(ns)}")
        kc("delete", "pod", "labelled")
        certificates = issued()
        remove()
        t0 = time.time()
        R.install_receiver(root, values)
        check(bool(until(handed_over, 300)), "each side has the other side's CA certificate again")
        print(f"MEASURED {CNI} | installed again in {time.time() - t0:.0f} s (15 of them a fixed wait)", flush=True)
        check(issued() == certificates, "with the same four certificates as before")
        R.install_export(root, export)
        R.arrives("after the new installation", R.counters(), R.generate(15), 300)

        print("--- 11. uninstall", flush=True)
        remove()
        page = (root / "docs/otlp-receiver.md").read_text()
        for ns, doc_ns in ((NS, "otlp-receiver"), (PLATFORM, "krateo-system")):
            names = " ".join(x.split("/")[1] for x in left[ns])
            line = f"kubectl -n {doc_ns} delete secret {names}"
            check(line in page, f"the page has the command: {line}")
            kc("delete", "secret", *names.split(), ns=ns)
            check(not ours(ns), f"{ns}: nothing is left")

        print("--- 12. from Secrets made by hand, and back", flush=True)
        R.certificate("inside", f"DNS:{HOST}")
        R.secret("otlp-receiver-tls", NS, {"tls.crt": (WORK / "inside-tls.crt").read_text(), "tls.key": (WORK / "inside-tls.key").read_text()}, "kubernetes.io/tls")
        R.secret("otlp-receiver-token", NS, {"token": R.TOKEN})
        R.secret("otlp-receiver-access", PLATFORM, {"authorization": "Bearer " + R.TOKEN, "ca.crt": (WORK / "inside-ca.crt").read_text()})
        by_hand = {"tls": {"existingSecret": {"name": "otlp-receiver-tls"}}, "auth": {"existingSecret": {"name": "otlp-receiver-token"}}, "sender": values["sender"], "metrics": values["metrics"]}
        access = {"headers": [{"name": "Authorization", "secretKeyRef": {"name": "otlp-receiver-access", "key": "authorization"}}], "tls": {"caSecretRef": {"name": "otlp-receiver-access", "key": "ca.crt"}}}
        export["delivery"]["queueStorage"] = {"enabled": True}
        with_token = {**export, "destinations": [{**d, **access} for d in export["destinations"]]}
        for name, content in (("by-hand", by_hand), ("with-token", with_token), ("with-certificate", export)):
            (WORK / f"{name}.yaml").write_text(json.dumps(content))
        R.helm(NS, "upgrade", "--install", "r", OCI + NAME, "--version", PUBLISHED[NAME], "-f", str(WORK / "by-hand.yaml"))
        kc("rollout", "status", f"deploy/{NAME}", "--timeout=300s", ns=NS)
        R.helm(PLATFORM, "upgrade", "--install", "e", OCI + "otel-collector-export", "--version", PUBLISHED["otel-collector-export"], "-f", str(WORK / "with-token.yaml"))
        export_ready()
        old_charts = {NS: {"r": f"{NAME}-{PUBLISHED[NAME]}"}, PLATFORM: {"e": f"otel-collector-export-{PUBLISHED['otel-collector-export']}"}}
        check({ns: helm_list(ns) for ns in old_charts} == old_charts, f"both run in the published versions {old_charts}")
        R.arrives("the published versions", R.counters(), R.generate(15), 300)

        pods = the_receiver()
        R.helm(NS, "upgrade", "r", str(root / "charts" / NAME), "--reuse-values")
        gone(pods)
        kc("rollout", "status", f"deploy/{NAME}", "--timeout=300s", ns=NS)
        R.helm(PLATFORM, "upgrade", "e", str(root / "charts/otel-collector-export"), "--reuse-values")
        export_ready()
        check(all(helm_list(ns) and helm_list(ns) != old_charts[ns] for ns in old_charts), f"helm upgrade --reuse-values to this checkout {[helm_list(ns) for ns in old_charts]}")
        R.arrives("after helm upgrade --reuse-values", R.counters(), R.generate(15), 300)

        def changed(label, receiver, sender, other_side):
            """receiver(), then records while the two sides do not fit together, then sender(): all of them arrive."""
            pods, t0 = the_receiver(), time.time()
            receiver()
            gone(pods)
            want = R.generate(15)
            kc("rollout", "status", f"deploy/{NAME}", "--timeout=400s", ns=NS)
            other_side()
            print(f"MEASURED {CNI} | {label}: the receiver was Ready again after {time.time() - t0:.0f} s, with the records sent meanwhile", flush=True)
            time.sleep(40)  # longer than the export's longest pause between two tries: it has tried the new receiver
            zero = R.counters()
            check(not any(zero.values()), f"{label}: nothing arrives while the export has its earlier values {[k for k, v in zero.items() if v] or ''}")
            sender()
            export_ready()
            R.arrives(f"{label}: what was sent meanwhile", zero, want, 300)
            print(f"MEASURED {CNI} | {label}: {time.time() - t0:.0f} s in all", flush=True)
            R.arrives(f"{label}: what is sent afterwards", R.counters(), R.generate(15), 300)

        changed("to certManager", lambda: R.helm(NS, "upgrade", "r", str(root / "charts" / NAME), "-f", str(WORK / "receiver.yaml")),
                lambda: R.helm(PLATFORM, "upgrade", "e", str(root / "charts/otel-collector-export"), "-f", str(WORK / "with-certificate.yaml")),
                lambda: check(bool(until(handed_over, 300)), "to certManager: each side has the other side's CA certificate"))
        changed("rollback", lambda: R.helm(NS, "rollback", "r", "1"), lambda: R.helm(PLATFORM, "rollback", "e", "1"),
                lambda: check(helm_list(NS) == old_charts[NS], "rollback: the receiver is the published version again"))
        check({ns: helm_list(ns) for ns in old_charts} == old_charts, "rollback: both are the published versions again")
        rest = [f"{ns}/{x}" for ns in left for x in ours(ns) if "publisher" in x or "-ca-public" in x or x.split("/")[0].endswith(".cert-manager.io")]
        check(not rest and all(set(left[ns]) <= set(ours(ns)) for ns in left), f"rollback: of certManager only the four issued Secrets are left {rest or ''}")
    finally:
        if R.K.FAILS:
            print(kc("get", "pods", "-A", "-o", "wide", check=False)[-3000:], flush=True)
            print(kc("get", "certificates,issuers,certificaterequests", "-A", check=False)[-3000:], flush=True)
            print(kc("get", "events", "-A", "--sort-by=.lastTimestamp", check=False)[-4000:], flush=True)
            for ns, d in ((NS, NAME), (NS, PUBLISHER), (PLATFORM, PUBLISHER), (PLATFORM, "krateo-otel-export")):
                workload = "statefulset" if kc("get", "statefulset", d, "-o", "name", "--ignore-not-found", ns=ns, check=False).strip() else "deploy"
                print(f"== {ns}/{d}\n" + kc("logs", f"{workload}/{d}", "--tail=25", ns=ns, check=False)[-4000:], flush=True)
        if "--keep" not in sys.argv:
            sh("kind", "delete", "cluster", "--name", R.CLUSTER, "--kubeconfig", R.KC, check=False)
            subprocess.run(["rm", "-rf", str(WORK)])
    print(f"{len(R.K.FAILS)} failed")
    return 1 if R.K.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
