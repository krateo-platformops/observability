#!/usr/bin/env python3
"""The credential split of krateo-audit-worm's pods, read from the render.

The design rule: the key-service steps hold the pod's service-account token and no database credential; the ClickHouse steps hold database
credentials and no token and no key-service setting; the OpenSSL steps hold nothing. Every step runs read-only as uid 65534 with no
capability. This renders the chart (checkpoints on, with a verify role, and off) and fails when any container breaks the rule, then plants each
violation in a copy of the render to show the check sees it.

Run: python3 charts/krateo-audit-worm/tests/render-isolation.py [chart-dir]     Needs helm and PyYAML. Exit 0 = all passed.
"""
import copy
import pathlib
import re
import subprocess
import sys

import yaml

CHART = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent).resolve()
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
KEY_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["keyService"])
SSL_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["openssl"])
CH_IMAGE = "{repository}:{tag}".format(**VALUES["image"])
fails = 0


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:400]}", flush=True)


ON = ["--set", "checkpoint.enabled=true", "--set", "checkpoint.signer.transit.address=https://key-service.example:8200", "--set", "checkpoint.signer.transit.keyName=audit-checkpoint",
      "--set", "checkpoint.signer.transit.auth.sealRole=seal", "--set", "checkpoint.signer.transit.auth.verifyRole=verify", "--set", "checkpoint.signer.transit.auth.audience=audit-worm"]


def render(*args, on=True):
    out = subprocess.run(["helm", "template", "t", str(CHART), *(ON if on else []), *args], capture_output=True, text=True, check=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def pod_of(docs, job):
    cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-" + job))
    return cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def env_names(c):
    return {e["name"] for e in c.get("env", [])}


def mounts(c):
    return {m["name"] for m in c.get("volumeMounts", [])}


def secrets(c):
    return {e["valueFrom"]["secretKeyRef"]["name"] for e in c.get("env", []) if "secretKeyRef" in (e.get("valueFrom") or {})}


def violations(pod, expect):
    """expect: container name -> (image, role) where role is 'token', 'db' or 'none'. Returns the broken rules."""
    bad = []
    containers = {c["name"]: c for c in pod.get("initContainers", []) + pod["containers"]}
    secret_volumes = [v["name"] for v in pod.get("volumes", []) if "secret" in v or any("secret" in src for src in (v.get("projected") or {}).get("sources", []))]
    if secret_volumes:
        bad.append(f"Secret volumes {secret_volumes}: a credential mounted as a file is not in the env check")
    if set(containers) != set(expect):
        bad.append(f"containers are {sorted(containers)}, want {sorted(expect)}")
    for name, (image, role) in expect.items():
        c = containers.get(name)
        if c is None:
            continue
        if c["image"] != image:
            bad.append(f"{name}: image {c['image']}, want {image}")
        if c.get("envFrom"):
            bad.append(f"{name}: envFrom ({c['envFrom']}) can carry a credential the env check does not see")
        db = {"CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD"} & env_names(c)
        bao = {n for n in env_names(c) if n.startswith("BAO_") or n in ("JWT_FILE", "KEY_NAME")}
        has_token = "token" in mounts(c)
        if role == "token" and (db or secrets(c) or not has_token):
            bad.append(f"{name}: a token step must hold the token and no database credential (db {db}, secrets {secrets(c)}, token {has_token})")
        if role == "db" and (has_token or bao or not db):
            bad.append(f"{name}: a database step must hold database credentials and no token or key-service setting (token {has_token}, bao {bao}, db {db})")
        if role == "none" and (db or bao or has_token or secrets(c)):
            bad.append(f"{name}: a step that holds nothing holds something (db {db}, bao {bao}, token {has_token}, secrets {secrets(c)})")
        sc = c.get("securityContext") or {}
        if not (sc.get("readOnlyRootFilesystem") and sc.get("runAsUser") == 65534 and sc.get("runAsNonRoot")
                and sc.get("allowPrivilegeEscalation") is False and (sc.get("capabilities") or {}).get("drop") == ["ALL"]):
            bad.append(f"{name}: not read-only / uid 65534 / no capability ({sc})")
    # a batch step is its base step again: the same environment names and the same mounts, so every rule of dump holds for dump-bN and every rule of sig for sig-bN
    for name, c in containers.items():
        base = name.split("-b")[0] if re.fullmatch(r"(dump|sig)-b\d+", name) else None
        if base and base in containers:
            if env_names(c) != env_names(containers[base]):
                bad.append(f"{name}: environment {sorted(env_names(c))} is not {base}'s {sorted(env_names(containers[base]))}")
            if mounts(c) != mounts(containers[base]):
                bad.append(f"{name}: mounts {sorted(mounts(c))} are not {base}'s {sorted(mounts(containers[base]))}")
            if secrets(c) != secrets(containers[base]):
                bad.append(f"{name}: Secrets {sorted(secrets(c))} are not {base}'s {sorted(secrets(containers[base]))}")
    return bad


def optional_refs(pod):
    """(container, variable) of every Secret reference that may be missing."""
    return sorted((c["name"], e["name"]) for c in pod.get("initContainers", []) + pod["containers"] for e in c.get("env", [])
                  if (e.get("valueFrom") or {}).get("secretKeyRef", {}).get("optional"))


SEAL = {"keyinfo": (KEY_IMAGE, "token"), "seal": (CH_IMAGE, "db"), "sign": (KEY_IMAGE, "token"), "check": (SSL_IMAGE, "none"), "put": (KEY_IMAGE, "token"),
        "copy": (CH_IMAGE, "db"), "finish": (CH_IMAGE, "db")}
VERIFY = {"dump": (CH_IMAGE, "db"), "crosscheck": (KEY_IMAGE, "token"), "sig": (SSL_IMAGE, "none"), "verify": (CH_IMAGE, "db")}
COMPARE = {"compare": (CH_IMAGE, "db")}
BATCHES = int(VALUES["verify"]["copyBatches"])


def with_batches(n):
    """The full run reads the copies in n batches: a dump step and a sig step each, the first being dump and sig, the others dump-b1.. and sig-b1.. (n - 1 of each)."""
    e = dict(VERIFY)
    for i in range(1, n):
        e[f"dump-b{i}"] = (CH_IMAGE, "db")
        e[f"sig-b{i}"] = (SSL_IMAGE, "none")
    return e


VERIFY_FULL = with_batches(BATCHES)

print("== checkpoints on ==")
docs = render()
seal, verify = pod_of(docs, "seal"), pod_of(docs, "verify")
want_init = ["keyinfo", "seal", "sign", "check", "put", "copy"]
check([c["name"] for c in seal["initContainers"]] == want_init and [c["name"] for c in seal["containers"]] == ["finish"],
      "seal pod: keyinfo, seal, sign, check, put, copy, then finish, in that order")
check(not violations(seal, SEAL), "seal pod: every step holds only what it needs", violations(seal, SEAL))
check(not violations(verify, VERIFY), "verify pod: dump, crosscheck (the token only), sig, verify", violations(verify, VERIFY))
vfull = pod_of(docs, "verify-full")
check(not violations(vfull, VERIFY_FULL), f"verify-full pod (the daily full pass, {BATCHES} batches): the four steps, and for every further batch a dump and a sig step that hold what dump and sig hold", violations(vfull, VERIFY_FULL))
check(BATCHES > 1 and sorted(c["name"] for c in vfull["initContainers"] + vfull["containers"]) == sorted(VERIFY_FULL), "verify-full pod: exactly the containers of that many batches, none other", sorted(c["name"] for c in vfull["initContainers"] + vfull["containers"]))
# a network policy in front of the key service admits a client by its pod label, and it is the same client in both passes
app_of = lambda kind: next(d for d in docs if d.get("kind") == "CronJob" and d["metadata"]["name"].endswith("-" + kind))["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]["app"]
check(app_of("verify") == app_of("verify-full") and app_of("verify").endswith("-verify") and app_of("verify") != app_of("seal"), "the hourly and the full verifier carry one pod label, the seal pod another", [app_of("verify"), app_of("verify-full"), app_of("seal")])
docs_b3 = render("--set", "verify.copyBatches=3")
vfull3 = pod_of(docs_b3, "verify-full")
check(not violations(vfull3, with_batches(3)) and sorted(c["name"] for c in vfull3["initContainers"] + vfull3["containers"]) == sorted(with_batches(3)), "verify-full pod with 3 batches: dump-b1, dump-b2, sig-b1, sig-b2 and the four steps", violations(vfull3, with_batches(3)))
check(not violations(pod_of(render("--set", "verify.copyBatches=1"), "verify-full"), VERIFY), "verify-full pod with 1 batch: the four steps and no batch step")
# a Secret reference that may be missing is for the compare's login only: the seal and verify pods must not start without theirs
check(not optional_refs(seal) and not optional_refs(verify) and not optional_refs(vfull), "seal, verify and verify-full pods: no Secret reference may be missing", [optional_refs(seal), optional_refs(verify), optional_refs(vfull)])
for cj in ("compare", "compare-night", "compare-full"):
    cpod = pod_of(docs, cj)
    check(not violations(cpod, COMPARE), f"{cj} pod: one container with its own login only, no token, no key-service setting, no Secret volume, read-only root", violations(cpod, COMPARE))
    check(cpod.get("automountServiceAccountToken") is False and cpod["serviceAccountName"] == "krateo-audit-worm-compare", f"{cj} pod: its own ServiceAccount, nothing auto-mounted")
    check(optional_refs(cpod) == [("compare", "CLICKHOUSE_PASSWORD"), ("compare", "CLICKHOUSE_USER")], f"{cj} pod: its login (user and password) may be missing, nothing else may", optional_refs(cpod))
check([c["name"] for c in verify["initContainers"]] == ["dump", "crosscheck", "sig"], "verify pod: dump, crosscheck, sig, then verify: the verifier always reads the key service itself")
for pod, who in ((seal, "seal"), (verify, "verify")):
    check(pod.get("automountServiceAccountToken") is False and pod["serviceAccountName"].endswith("-" + who), f"{who} pod: its own ServiceAccount, nothing auto-mounted")
    check({m for c in pod.get("initContainers", []) + pod["containers"] for m in mounts(c)} <= {"scripts", "work", "keys", "token", "ca"}, f"{who} pod: only the expected volumes are mounted")
secrets_seal = {s for c in seal["initContainers"] + seal["containers"] for s in secrets(c)}
check(secrets_seal == {VALUES["seal"]["credentialsSecret"]}, "seal pod: the only Secret it reads is the sealer's", secrets_seal)
tok = next(v for v in seal["volumes"] if v["name"] == "token")["projected"]["sources"][0]["serviceAccountToken"]
check(tok["expirationSeconds"] == 600 and tok["path"] == "token", "the token is projected, short-lived, at /token", tok)
work = next(v for v in seal["volumes"] if v["name"] == "work")
check(work["emptyDir"]["medium"] == "Memory" and work["emptyDir"].get("sizeLimit"), "the shared volume is in memory and bounded", work)
sas = [d for d in docs if d["kind"] == "ServiceAccount"]
check(sorted(d["metadata"]["name"] for d in sas) == ["krateo-audit-worm-compare", "krateo-audit-worm-seal", "krateo-audit-worm-verify"] and all(d["automountServiceAccountToken"] is False for d in sas),
      "three ServiceAccounts (the sealer's, the verifier's, the comparer's), none auto-mounting")
check(not [d for d in docs if d["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")], "no RBAC at all")

print("== with an audience and a CA ==")
docs2 = render("--set", "checkpoint.signer.transit.auth.audience=aud-x",
               "--set", "checkpoint.signer.transit.tls.caConfigMapName=my-ca")
verify2, seal2 = pod_of(docs2, "verify"), pod_of(docs2, "seal")
check(next(v for v in seal2["volumes"] if v["name"] == "token")["projected"]["sources"][0]["serviceAccountToken"].get("audience") == "aud-x", "the audience reaches the projected token")
ca_env = {e["name"]: e["value"] for c in seal2["initContainers"] if c["name"] == "keyinfo" for e in c["env"] if "value" in e}
check(ca_env.get("BAO_CACERT") == "/var/run/audit-ca/ca.crt", "the CA bundle path reaches the key service step", ca_env.get("BAO_CACERT"))

print("== checkpoints off (the default) ==")
docs3 = render(on=False)
seal3 = pod_of(docs3, "seal")
check(not seal3.get("initContainers") and [c["name"] for c in seal3["containers"]] == ["seal"], "off: the seal pod is the single seal container")
sas3 = [d for d in docs3 if d["kind"] == "ServiceAccount"]
check(sorted(d["metadata"]["name"] for d in sas3) == ["krateo-audit-worm-compare", "krateo-audit-worm-seal", "krateo-audit-worm-verify"] and all(d["automountServiceAccountToken"] is False for d in sas3)
      and seal3.get("serviceAccountName") == "krateo-audit-worm-seal" and not any(v["name"] == "token" for v in seal3.get("volumes", [])),
      "off: all three ServiceAccounts are still rendered and the seal pod still names its own, with no token volume (switching the signature off must not remove what a live CronJob points to)")
for who in ("seal", "verify", "compare"):
    check(pod_of(docs3, who).get("serviceAccountName") == f"krateo-audit-worm-{who}", f"off: the {who} CronJob names krateo-audit-worm-{who}")
for what, ds in (("on", docs), ("off", docs3)):
    pods = {d["metadata"]["name"]: d["spec"]["jobTemplate"]["spec"]["template"]["spec"] for d in ds if d["kind"] == "CronJob"}
    check(len(pods) == 6 and all(p.get("serviceAccountName") and p.get("serviceAccount") == p["serviceAccountName"] for p in pods.values()),
          f"{what}: every CronJob names its ServiceAccount in both fields, serviceAccountName and its alias serviceAccount", {n: (p.get("serviceAccountName"), p.get("serviceAccount")) for n, p in pods.items()})
check(not any(i for d in docs3 for i in [d] if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("checkpoint-keys")), "off: no checkpoint-keys ConfigMap")

def render_fails(*args, on=True):
    r = subprocess.run(["helm", "template", "t", str(CHART), *(ON if on else []), *args], capture_output=True, text=True)
    return r.returncode != 0, r.stderr


check(not any(d["kind"] == "Alert" and ("checkpoint" in d["metadata"]["name"] or "signer" in d["metadata"]["name"]) for d in docs3), "off: no checkpoint or signer Alert")
off_pods = yaml.safe_dump([d for d in docs3 if d["kind"] in ("CronJob", "ServiceAccount")])
check("openbao" not in off_pods and "BAO_" not in off_pods and "audit-token" not in off_pods and "alpine/openssl" not in off_pods, "off: no pod, image, setting or token refers to a key service (the scripts ConfigMap is the chart's logic and stays)")
check(any(d["kind"] == "Alert" and d["metadata"]["name"].endswith("store-unreachable") for d in docs3), "off: the store-unreachable Alert still exists (the seal and verify Jobs need the database either way)")

print("== the render guards (not schema required: a sparse resource validates) ==")
for key, args in (("checkpoint.signer.transit.address", ["--set", "checkpoint.signer.transit.address="]), ("checkpoint.signer.transit.keyName", ["--set", "checkpoint.signer.transit.keyName="]),
                  ("checkpoint.signer.transit.auth.sealRole", ["--set", "checkpoint.signer.transit.auth.sealRole="]),
                  ("checkpoint.signer.transit.auth.verifyRole", ["--set", "checkpoint.signer.transit.auth.verifyRole="]),
                  ("checkpoint.signer.transit.auth.audience", ["--set", "checkpoint.signer.transit.auth.audience="])):
    failed, err = render_fails(*args)
    check(failed and key in err, f"enabled with {key} empty: the render fails and names it", err[-200:])
failed, err = render_fails("--set", "checkpoint.signer.transit.address=https://k.example")
check(not failed, "CONTROL enabled with everything set renders", err[-200:])
failed, err = render_fails(on=False)
check(not failed, "CONTROL off renders with nothing set")

print("== controls: each violation, planted, is seen ==")
def plant(label, fn, want_in, pod=None, expect=None):
    p = copy.deepcopy(pod if pod is not None else seal)
    fn(p)
    v = violations(p, expect if expect is not None else SEAL)
    check(any(want_in in x for x in v), f"CONTROL {label}", v)


def add_env(cname, env):
    def f(p):
        c = next(c for c in p.get("initContainers", []) + p["containers"] if c["name"] == cname)
        c.setdefault("env", []).append(env)
    return f


def add_mount(cname):
    def f(p):
        c = next(c for c in p.get("initContainers", []) + p["containers"] if c["name"] == cname)
        c["volumeMounts"].append({"name": "token", "mountPath": "/t"})
    return f


plant("a database credential in the signing step", add_env("sign", {"name": "CLICKHOUSE_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}), "sign: a token step")
plant("the token in the sealing step", add_mount("seal"), "seal: a database step")
plant("the token in the copying step", add_mount("copy"), "copy: a database step")
plant("a key-service setting in the copying step", add_env("copy", {"name": "BAO_ADDR", "value": "x"}), "copy: a database step")
plant("a credential in the OpenSSL step", add_env("check", {"name": "CLICKHOUSE_USER", "value": "x"}), "check: a step that holds nothing")
plant("the token in the OpenSSL step", add_mount("check"), "check: a step that holds nothing")
plant("an envFrom Secret in the OpenSSL step", lambda p: p["initContainers"][3].update({"envFrom": [{"secretRef": {"name": "x"}}]}), "check: envFrom")
plant("a Secret volume in the pod", lambda p: p["volumes"].append({"name": "s", "secret": {"secretName": "x"}}), "Secret volumes")
plant("a writable root in a step", lambda p: p["initContainers"][0]["securityContext"].update({"readOnlyRootFilesystem": False}), "keyinfo: not read-only")
plant("a step in the wrong image", lambda p: p["initContainers"][3].update({"image": CH_IMAGE}), "check: image")

# the compare pod (all three CronJobs): each rule, planted, is seen
cmp_pod = pod_of(docs, "compare")
plant("the token in the compare container", add_mount("compare"), "compare: a database step", cmp_pod, COMPARE)
plant("a key-service setting in the compare container", add_env("compare", {"name": "BAO_ADDR", "value": "x"}), "compare: a database step", cmp_pod, COMPARE)
plant("no database credential at all in the compare container", lambda p: p["containers"][0].update({"env": [e for e in p["containers"][0]["env"] if e["name"] not in ("CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD")]}), "compare: a database step", cmp_pod, COMPARE)
plant("an envFrom Secret in the compare container", lambda p: p["containers"][0].update({"envFrom": [{"secretRef": {"name": "x"}}]}), "compare: envFrom", cmp_pod, COMPARE)
plant("a Secret volume in the compare pod", lambda p: p["volumes"].append({"name": "s", "secret": {"secretName": "x"}}), "Secret volumes", cmp_pod, COMPARE)
plant("a writable root in the compare container", lambda p: p["containers"][0]["securityContext"].update({"readOnlyRootFilesystem": False}), "compare: not read-only", cmp_pod, COMPARE)
plant("the compare container in the wrong image", lambda p: p["containers"][0].update({"image": KEY_IMAGE}), "compare: image", cmp_pod, COMPARE)
plant("an init step in the compare pod", lambda p: p.setdefault("initContainers", []).append({**copy.deepcopy(p["containers"][0]), "name": "extra"}), "extra", cmp_pod, COMPARE)

# the batch steps of the full run: each rule of dump and of sig, planted in ONE batch step (the first and the last), is seen
LAST = BATCHES - 1
for tag in (1, LAST):
    plant(f"the token in dump-b{tag}", add_mount(f"dump-b{tag}"), f"dump-b{tag}: a database step", vfull, VERIFY_FULL)
    plant(f"a key-service setting in dump-b{tag}", add_env(f"dump-b{tag}", {"name": "BAO_ADDR", "value": "x"}), f"dump-b{tag}: a database step", vfull, VERIFY_FULL)
    plant(f"a database credential in sig-b{tag}", add_env(f"sig-b{tag}", {"name": "CLICKHOUSE_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}), f"sig-b{tag}: a step that holds nothing", vfull, VERIFY_FULL)
    plant(f"the token in sig-b{tag}", add_mount(f"sig-b{tag}"), f"sig-b{tag}: a step that holds nothing", vfull, VERIFY_FULL)
    plant(f"a Secret in the environment of sig-b{tag}", add_env(f"sig-b{tag}", {"name": "X", "valueFrom": {"secretKeyRef": {"name": "x", "key": "y"}}}), f"sig-b{tag}: a step that holds nothing", vfull, VERIFY_FULL)
    plant(f"an envFrom Secret in sig-b{tag}", lambda p, tag=tag: next(c for c in p["initContainers"] if c["name"] == f"sig-b{tag}").update({"envFrom": [{"secretRef": {"name": "x"}}]}), f"sig-b{tag}: envFrom", vfull, VERIFY_FULL)
    plant(f"a writable root in dump-b{tag}", lambda p, tag=tag: next(c for c in p["initContainers"] if c["name"] == f"dump-b{tag}")["securityContext"].update({"readOnlyRootFilesystem": False}), f"dump-b{tag}: not read-only", vfull, VERIFY_FULL)
    plant(f"dump-b{tag} in the wrong image", lambda p, tag=tag: next(c for c in p["initContainers"] if c["name"] == f"dump-b{tag}").update({"image": SSL_IMAGE}), f"dump-b{tag}: image", vfull, VERIFY_FULL)
    plant(f"dump-b{tag} with another environment than dump", add_env(f"dump-b{tag}", {"name": "EXTRA", "value": "x"}), f"dump-b{tag}: environment", vfull, VERIFY_FULL)
plant("a batch step that is not in the list of this many batches", lambda p: p["initContainers"].append({**copy.deepcopy(next(c for c in p["initContainers"] if c["name"] == "dump-b1")), "name": f"dump-b{BATCHES}"}), f"dump-b{BATCHES}", vfull, VERIFY_FULL)
plant("a batch step with an unknown name", lambda p: next(c for c in p["initContainers"] if c["name"] == "sig-b1").update({"name": "sidecar"}), "sidecar", vfull, VERIFY_FULL)
plant("a batch step missing", lambda p: p["initContainers"].remove(next(c for c in p["initContainers"] if c["name"] == f"sig-b{LAST}")), f"sig-b{LAST}", vfull, VERIFY_FULL)

def plant_optional(label, pod, cname, var):
    p = copy.deepcopy(pod)
    c = next(c for c in p.get("initContainers", []) + p["containers"] if c["name"] == cname)
    next(e for e in c["env"] if e["name"] == var)["valueFrom"]["secretKeyRef"]["optional"] = True
    check(optional_refs(p) == [(cname, var)], f"CONTROL {label}", optional_refs(p))


plant_optional("an optional Secret reference on the sealer's password is seen", seal, "seal", "CLICKHOUSE_PASSWORD")
plant_optional("an optional Secret reference on the verifier's user is seen", verify, "dump", "CLICKHOUSE_USER")

print(f"{fails} failed")
sys.exit(1 if fails else 0)
