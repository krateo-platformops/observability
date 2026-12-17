#!/usr/bin/env python3
"""krateo-audit-worm's signed checkpoints, through the pod's real steps in the real images.

Each step of the seal pod and of the verify pod runs as its own `docker run` of the image the chart names for it, read-only root,
uid 65534, the rendered scripts mounted at /scripts and a shared directory at /work, so what is proven is what the pod runs:

    seal pod    keyinfo (key service image), seal (ClickHouse client), sign (key service image), check (OpenSSL), store (ClickHouse client)
    verify pod  dump (ClickHouse client), [crosscheck (key service image)], sig (OpenSSL), verify (ClickHouse client)

The key service is a real OpenBao dev server with a Transit engine. The pod logs in with the SAME request the Kubernetes auth method takes
(POST auth/<mount>/login with a role and a JWT); here the method mounted at that path is the JWT method, with a test key, because a
Kubernetes login needs a real API server. tests/e2e-kind.sh proves the Kubernetes method itself, on kind.

Proves, each with a control in the same run:
  1. a signature made by the key service verifies OFFLINE with plain `openssl dgst` from the key service's public key (and a tampered message does not);
  2. a consistent rewrite of the chain (rows and seals, every hash still matching) verifies ok with the 0.1.14 logic and is caught by the checkpoints;
  3. a missing, an invalid, a mismatching, a gapped and an unpinned checkpoint each give their own status and fail the Job;
  4. the key service down, or not configured, or refusing, at seal time does not block the seal, the checkpoint is owed, and it is back-filled as late
     (and not back-filled over a chain that does not verify);
  5. the anchor is written once on an existing clean chain and refused on one that does not verify;
  6. the verifier detects a rewrite with the key service stopped.

Run: python3 charts/krateo-audit-worm/tests/checkpoints-docker.py [--keep]     Needs docker, helm, PyYAML.   Exit 0 = all passed.
"""
import base64
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

CHART = pathlib.Path(__file__).resolve().parent.parent
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
CH_IMAGE = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
BAO_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["keyService"])
SSL_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["openssl"])
TZ = os.environ.get("SERVER_TZ", "UTC")
KEY = "audit" + "-checkpoint"
HEADP = "audit-worm/head"
AUD = "audit-test"
fails = 0
ID = uuid.uuid4().hex[:8]
UID = f"{os.getuid()}:{os.getgid()}"
NET, CH, BAO = f"awc-{ID}", f"awc-ch-{ID}", f"awc-bao-{ID}"


def sh(*a, check=True, inp=None, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, input=inp, **k)


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:500]}", flush=True)


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    tmp.chmod(0o755)
    for d in ("scripts", "work", "tok", "keys", "pub"):
        (tmp / d).mkdir()
    (tmp / "work").chmod(0o777)
    SECRET_FILE_TAG = "t" + ID  # nothing secret is written to the repository: every credential here is made at run time
    CHPW = uuid.uuid4().hex

    def render(*args, show=None):
        a = ["helm", "template", "t", str(CHART), "--set", "seal.lagSeconds=0", *args]
        if show:
            a += ["--show-only", show]
        return sh(*a).stdout

    def write_scripts(*args):
        cm = yaml.safe_load(render(*args, show="templates/configmap-scripts.yaml"))
        for n, body in cm["data"].items():
            (tmp / "scripts" / n).write_text(body)
        return cm["data"]

    def write_keys(pems):
        """Render the chart's own checkpoint-keys ConfigMap for these pinned keys, as the pod mounts it."""
        vals = {"checkpoint": {"publicKeys": [{"keyId": k, "pem": p, **({"validUntil": v} if v else {})} for k, p, v in pems]}}
        (tmp / "vals.yaml").write_text(yaml.safe_dump(vals))
        cm = yaml.safe_load(render("-f", str(tmp / "vals.yaml"), show="templates/configmap-checkpoint-keys.yaml"))
        for f in (tmp / "keys").iterdir():
            f.unlink()
        for n, body in cm["data"].items():
            (tmp / "keys" / n).write_text(body)

    # ---- containers -----------------------------------------------------------------------------------------------------------
    def cleanup():
        sh("docker", "rm", "-f", CH, BAO, check=False)
        sh("docker", "network", "rm", NET, check=False)

    def wipe_work():
        sh("docker", "run", "--rm", "-v", f"{tmp}/work:/w", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /w/* /w/.[!.]*", check=False)

    def run_step(image, script, env, mounts=(), network=True, work="work"):
        cmd = ["docker", "run", "--rm", "--read-only", "--user", "65534:65534", "--cap-drop", "ALL", "--entrypoint", "sh",
               "-v", f"{tmp}/scripts:/scripts:ro", "-v", f"{tmp}/{work}:/work"]
        if network:
            cmd += ["--network", NET]
        for m in mounts:
            cmd += ["-v", m]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        r = sh(*cmd, image, f"/scripts/{script}.sh", check=False)
        return r.returncode, r.stdout + r.stderr

    def ch_env(user="e2e", pw=None):
        return {"CH_HOST": CH, "CH_PORT": "9000", "CH_DB": "default", "CH_USER": user, "CH_PASSWORD": pw or CHPW}

    def bao_env(role="seal-role", addr=None, token=True):
        return {"BAO_ADDR": addr if addr is not None else f"http://{BAO}:8200", "BAO_CLIENT_TIMEOUT": "5s", "BAO_MOUNT": "transit",
                "BAO_AUTH_MOUNT": "kubernetes", "BAO_ROLE": role, "JWT_FILE": "/var/run/audit-token/token", "KEY_NAME": KEY,
                "HEAD_MOUNT": "secret", "HEAD_PATH": HEADP}

    def cp_env(enabled="1", grace="3600", batch="100"):
        return {"CP_ENABLED": enabled, "CP_GRACE_SECONDS": grace, "CP_BATCH": batch}

    def q(sql):
        r = sh("docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q", sql, check=False)
        return r.stdout.strip() if r.returncode == 0 else "ERR " + r.stderr.strip()[:200]

    def bao(*args, token="root-" + ID, inp=None):
        r = sh("docker", "exec", "-i", "-e", "BAO_ADDR=http://127.0.0.1:8200", "-e", f"BAO_TOKEN={token}", BAO, "bao", *args, check=False, inp=inp)
        return r.returncode, r.stdout.strip(), r.stderr.strip()

    # ---- the key service ------------------------------------------------------------------------------------------------------
    def openssl(*args, inp=None, files=True):
        return sh("docker", "run", "--rm", "-i", "-v", f"{tmp}/pub:/pub", SSL_IMAGE, *args, inp=inp).stdout

    def make_jwt(aud=AUD, sub="sa-seal", exp_in=3000):
        head = b64u(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        body = b64u(json.dumps({"aud": aud, "sub": sub, "iss": "audit-test", "exp": int(time.time()) + exp_in, "iat": int(time.time())}).encode())
        (tmp / "pub" / "signing_input").write_text(f"{head}.{body}")
        sh("docker", "run", "--rm", "--user", UID, "-v", f"{tmp}/pub:/pub", SSL_IMAGE, "dgst", "-sha256", "-sign", "/pub/jwt.key", "-out", "/pub/jwt.sig", "/pub/signing_input")
        return f"{head}.{body}." + b64u((tmp / "pub" / "jwt.sig").read_bytes())

    def set_token(jwt):
        (tmp / "tok" / "token").write_text(jwt)  # no newline: that is how the projected token file is

    def offline_verify(msg_path, sig_b64_path, pem_path):
        r = sh("docker", "run", "--rm", "-v", f"{tmp}/pub:/pub:ro", SSL_IMAGE, "dgst", "-sha256", "-verify", pem_path, "-signature", sig_b64_path, msg_path, check=False)
        return r.returncode == 0, (r.stdout + r.stderr).strip()

    try:
        sh("docker", "network", "create", NET)
        # ClickHouse
        sh("docker", "run", "-d", "--name", CH, "--network", NET, "-e", f"TZ={TZ}", "-e", "CLICKHOUSE_USER=e2e", "-e", f"CLICKHOUSE_PASSWORD={CHPW}",
           "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
        # the key service, in dev mode (in memory, one root token made for this run)
        sh("docker", "run", "-d", "--name", BAO, "--network", NET, "--cap-add", "IPC_LOCK", "-e", f"BAO_DEV_ROOT_TOKEN_ID=root-{ID}",
           "-e", "BAO_DEV_LISTEN_ADDRESS=0.0.0.0:8200", BAO_IMAGE, "server", "-dev")
        for _ in range(90):
            if q("SELECT 1") == "1" and bao("status")[0] == 0:
                break
            time.sleep(1)
        check(q("SELECT timezone()") == TZ, f"server time zone {TZ}", q("SELECT timezone()"))
        check(bao("status")[0] == 0, "the key service (dev server) is up", bao("status"))

        # Transit: a non-exportable P-256 key, the two policies of the README, and a login method answering at the Kubernetes path
        bao("secrets", "enable", "-path=transit", "transit")
        bao("write", "-f", f"transit/keys/{KEY}", "type=ecdsa-p256", "exportable=false", "allow_plaintext_backup=false")
        bao("policy", "write", "audit-sign", "-", inp=(f'path "transit/sign/{KEY}" {{ capabilities = ["update"] }}\n'
                                                       f'path "transit/sign/{KEY}/*" {{ capabilities = ["update"] }}\n'
                                                       f'path "transit/keys/{KEY}" {{ capabilities = ["read"] }}\n'
                                                       f'path "secret/data/{HEADP}" {{ capabilities = ["read", "create", "update"] }}\n'))
        bao("policy", "write", "audit-read", "-", inp=f'path "transit/keys/{KEY}" {{ capabilities = ["read"] }}\npath "secret/data/{HEADP}" {{ capabilities = ["read"] }}\n')
        bao("policy", "write", "audit-nosign", "-", inp=f'path "transit/keys/{KEY}" {{ capabilities = ["read"] }}\npath "secret/data/{HEADP}" {{ capabilities = ["read", "create", "update"] }}\n')
        sh("docker", "run", "--rm", "-v", f"{tmp}/pub:/pub", "--user", UID, SSL_IMAGE, "genrsa", "-out", "/pub/jwt.key", "2048")
        sh("docker", "run", "--rm", "-v", f"{tmp}/pub:/pub", "--user", UID, SSL_IMAGE, "rsa", "-in", "/pub/jwt.key", "-pubout", "-out", "/pub/jwt.pub")
        bao("auth", "enable", "-path=kubernetes", "jwt")
        bao("write", "auth/kubernetes/config", "jwt_validation_pubkeys=-", inp=(tmp / "pub" / "jwt.pub").read_text())
        for role, sub, pol in (("seal-role", "sa-seal", "audit-sign"), ("verify-role", "sa-verify", "audit-read"), ("nosign-role", "sa-nosign", "audit-nosign")):
            bao("write", f"auth/kubernetes/role/{role}", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", f"bound_subject={sub}",
                f"token_policies={pol}", "token_ttl=5m")

        def key_pem(version):
            rc, out, _ = bao("read", "-format=json", f"transit/export/public-key/{KEY}/{version}")
            return json.loads(out)["data"]["keys"][str(version)]

        PEM1 = key_pem(1)
        (tmp / "pub" / "k1.pem").write_text(PEM1)
        write_scripts()
        set_token(make_jwt())
        # the audit source table, as the collector makes it
        q("CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
        ROWHASH = re.search(r"countIf\(row_hash != (.*?)\) FROM", (tmp / "scripts" / "verify.sh").read_text()).group(1)

        # ---- pod helpers --------------------------------------------------------------------------------------------------------
        TOK = f"{tmp}/tok:/var/run/audit-token:ro"
        KEYS = f"{tmp}/keys:/keys:ro"

        def seal_pod(addr=None, grace="3600", role="seal-role", batch="100", lag="0"):
            """The five steps in order. An init step that fails (exit != 0) ends the pod, as Kubernetes does."""
            wipe_work()
            out = {}
            env = {**cp_env(grace=grace, batch=batch), **bao_env(role=role, addr=addr)}
            steps = [("keyinfo", BAO_IMAGE, env, [TOK]), ("seal", CH_IMAGE, {**cp_env(grace=grace, batch=batch), **ch_env(), "LAG_SECONDS": lag}, []),
                     ("sign", BAO_IMAGE, env, [TOK]), ("check", SSL_IMAGE, cp_env(grace=grace), [KEYS])]
            NONET = ("check",)
            for name, image, e, m in steps:
                rc, o = run_step(image, name, e, m, network=name not in NONET)
                out[name] = (rc, o)
                if rc != 0:
                    out["rc"] = rc
                    return out
            rc, o = run_step(CH_IMAGE, "store", {**cp_env(grace=grace), **ch_env()})
            out["store"] = (rc, o)
            out["rc"] = rc
            return out

        def verify_pod(grace="3600", crosscheck=False, addr=None):
            wipe_work()
            out = {}
            e = cp_env(grace=grace)
            rc, o = run_step(CH_IMAGE, "dump", {**e, **ch_env()})
            out["dump"] = (rc, o)
            if rc != 0:
                out["rc"] = rc
                return out, {}
            if crosscheck:
                set_token(make_jwt(sub="sa-verify"))
                out["crosscheck"] = run_step(BAO_IMAGE, "crosscheck", {**e, **bao_env(role="verify-role", addr=addr)}, [TOK])
                set_token(make_jwt())
            out["sig"] = run_step(SSL_IMAGE, "sig", e, [KEYS], network=False)
            rc, o = run_step(CH_IMAGE, "verify", {**e, **ch_env()})
            out["rc"] = rc
            out["verify"] = (rc, o)
            line = [l for l in o.splitlines() if '"krateo.audit.status"' in l]
            attrs = json.loads(line[-1])["attributes"] if line else {}
            return out, attrs

        def st(attrs):
            return attrs.get("krateo.audit.status", "none")

        def insert(n=3):
            q(f"INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number), ' ', toString(rand())), map('a','1'), map('b','2') FROM numbers({n})")

        def seal_n(n, rows=2, **kw):
            last = None
            for _ in range(n):
                insert(rows)
                time.sleep(1.1)
                last = seal_pod(**kw)
            return last

        def cps(extra=""):
            return q(f"SELECT arrayStringConcat(groupArray(concat(toString(seal_seq), ':', kind)), ' ') FROM (SELECT seal_seq, kind FROM krateo_audit_checkpoint {extra} ORDER BY seal_seq, signed_at)")

        def rewrite(victim, body):
            """What someone with write access to the tables does: replace a row (its content and its row_hash, so the row still hashes), then
            rebuild every seal from the first, hash by hash, so that every seal still recomputes."""
            q("INSERT INTO krateo_audit_worm SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, "
              f"{ROWHASH} FROM (SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, '{body}' AS Body, ResourceAttributes, LogAttributes "
              f"FROM krateo_audit_worm WHERE row_hash = '{victim}')")
            q(f"ALTER TABLE krateo_audit_worm DELETE WHERE row_hash = '{victim}' SETTINGS mutations_sync = 2")
            prev = hashlib.sha256(b"krateo-audit-genesis").hexdigest()
            for seq in range(1, int(q("SELECT max(seal_seq) FROM krateo_audit_seal")) + 1):
                rows = q(f"SELECT arrayStringConcat(arraySort(groupArray(row_hash)), '') FROM krateo_audit_worm WHERE ingested_at > (SELECT window_start FROM krateo_audit_seal WHERE seal_seq = {seq}) "
                         f"AND ingested_at <= (SELECT window_end FROM krateo_audit_seal WHERE seal_seq = {seq})")
                seg = hashlib.sha256(rows.encode()).hexdigest()
                seal = hashlib.sha256((seg + prev).encode()).hexdigest()
                q(f"ALTER TABLE krateo_audit_seal UPDATE segment_hash = '{seg}', prev_seal_hash = '{prev}', seal_hash = '{seal}' WHERE seal_seq = {seq} SETTINGS mutations_sync = 2")
                prev = seal

        pins = [(f"{KEY}.v1", PEM1, "")]
        write_keys(pins)

        # ===== 0. no checkpoint settings at all: the chain behaves as it did =============================================
        print("== checkpoints off: the chain alone, as before ==", flush=True)
        wipe_work()
        rc, o = run_step(CH_IMAGE, "seal", {**cp_env(enabled="0"), **ch_env(), "LAG_SECONDS": "0"})
        check(rc == 0, "seal with checkpoint.enabled=false: ok, no checkpoint step", o[-300:])
        insert(3)
        time.sleep(1.1)
        run_step(CH_IMAGE, "seal", {**cp_env(enabled="0"), **ch_env(), "LAG_SECONDS": "0"})
        run = run_step(CH_IMAGE, "verify", {**cp_env(enabled="0"), **ch_env()})
        line = [l for l in run[1].splitlines() if '"krateo.audit.status"' in l]
        a0 = json.loads(line[-1])["attributes"] if line else {}
        check(run[0] == 0 and st(a0) == "ok" and a0.get("krateo.audit.checkpoint.signed") == "disabled", "verify with checkpoints off: ok, signed=disabled", a0)
        check(q("SELECT count() FROM system.tables WHERE name IN ('krateo_audit_checkpoint', 'krateo_audit_signer_state')") == "0",
              "checkpoints off: the checkpoint tables are not created")

        # ===== 1/5. the upgrade: a chain that already exists, then the first run with checkpoints ===========================
        print("== upgrade: an existing clean chain gets ONE anchor ==", flush=True)
        n_seals = int(q("SELECT count() FROM krateo_audit_seal"))
        check(n_seals == 2, "two seals exist before any checkpoint", n_seals)
        # CONTROL (5): a chain that does not verify is not anchored. Tamper a worm row, run the sealer with checkpoints, put it back.
        q("CREATE TABLE worm_keep AS krateo_audit_worm")
        q("INSERT INTO worm_keep SELECT * FROM krateo_audit_worm")
        q("ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE row_hash = (SELECT min(row_hash) FROM krateo_audit_worm) SETTINGS mutations_sync = 2")
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] != 0 and "anchor_refused" in p["store"][1] + p["seal"][1], "CONTROL a chain that does not verify: anchor_refused and the Job fails", (p["rc"], p.get("store")))
        check(q("SELECT count() FROM krateo_audit_checkpoint") == "0", "CONTROL no anchor was written over the dirty chain")
        check(q("SELECT count() FROM krateo_audit_seal") == "3", "CONTROL the seal still happened (a refused anchor never blocks sealing)")
        q("TRUNCATE TABLE krateo_audit_worm")
        q("INSERT INTO krateo_audit_worm SELECT * FROM worm_keep")
        q("DROP TABLE worm_keep")
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] == 0, "the same chain, clean: the seal pod passes", p.get("store") or p)
        check(cps() == "4:anchor", "exactly one anchor, over the head seal (4)", cps())
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] == 0 and cps() == "4:anchor 5:live", "the next run signs the new seal live and writes no second anchor", cps())
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.signed") == "yes", "verify: ok, signed=yes", (st(a), out.get("verify", ("", ""))[1][-300:]))
        check(a.get("krateo.audit.checkpoint.head_key_id") == f"{KEY}.v1", "the head checkpoint names the key version", a.get("krateo.audit.checkpoint.head_key_id"))

        # ===== 1. offline verification =====================================================================================
        print("== a signature made by the key service verifies offline ==", flush=True)
        for kind, seq in (("anchor", 4), ("live", 5)):
            (tmp / "pub" / f"m{seq}").write_bytes(subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q",
                                                                    f"SELECT message FROM krateo_audit_checkpoint WHERE seal_seq = {seq} FORMAT RawBLOB"], capture_output=True).stdout)
            sig = q(f"SELECT signature FROM krateo_audit_checkpoint WHERE seal_seq = {seq}")
            check(re.fullmatch(r"vault:v1:[A-Za-z0-9+/=]+", sig) is not None, f"the stored signature of seal {seq} is the key service's own string", sig[:40])
            (tmp / "pub" / f"s{seq}.der").write_bytes(base64.b64decode(sig.split(":", 2)[2]))
            ok, o = offline_verify(f"/pub/m{seq}", f"/pub/s{seq}.der", "/pub/k1.pem")
            check(ok, f"seal {seq} ({kind}): openssl dgst -sha256 -verify says Verified OK with the key service's public key", o)
            data = bytearray((tmp / "pub" / f"m{seq}").read_bytes())
            data[40] ^= 1
            (tmp / "pub" / f"m{seq}.bad").write_bytes(bytes(data))
            ok, o = offline_verify(f"/pub/m{seq}.bad", f"/pub/s{seq}.der", "/pub/k1.pem")
            check(not ok, f"CONTROL seal {seq}: one flipped byte of the message does not verify", o)
        msg5 = (tmp / "pub" / "m5").read_text()
        check(msg5.startswith("krateo-audit-checkpoint/v1\nalg=ecdsa-p256-sha256\nkind=live\nkey_id=audit-checkpoint.v1\nkey_fp=") and msg5.endswith("\n")
              and re.search(r"^seq=5\nwindow_start_ns=-?\d+\nwindow_end_ns=-?\d+\nrow_count=\d+\nsegment_hash=[0-9a-f]{64}\nprev_seal_hash=[0-9a-f]{64}\nseal_hash=[0-9a-f]{64}\nsealed_at_ns=\d+\nsigned_at_ns=\d+\nprev_checkpoint_sha256=[0-9a-f]{64}\n$", msg5, re.M),
              "the signed message is the canonical form (lines, order, integer nanoseconds, final newline)", msg5)
        fp = hashlib.sha256(base64.b64decode("".join(PEM1.splitlines()[1:-1]))).hexdigest()[:16]
        check(f"key_fp={fp}" in msg5, "key_fp is the fingerprint of the DER public key (the key service's PEM, hashed here)", fp)

        # ===== 2. the consistent rewrite ===================================================================================
        print("== a consistent rewrite of rows and seals is caught by the checkpoints ==", flush=True)
        q("CREATE TABLE worm_good AS krateo_audit_worm")
        q("INSERT INTO worm_good SELECT * FROM krateo_audit_worm")
        q("CREATE TABLE seal_good AS krateo_audit_seal")
        q("INSERT INTO seal_good SELECT * FROM krateo_audit_seal")
        q("CREATE TABLE cp_good AS krateo_audit_checkpoint")
        q("INSERT INTO cp_good SELECT * FROM krateo_audit_checkpoint")

        def restore(*tables):
            for t, good in (("krateo_audit_worm", "worm_good"), ("krateo_audit_seal", "seal_good"), ("krateo_audit_checkpoint", "cp_good")):
                if t in tables:
                    q(f"TRUNCATE TABLE {t}")
                    q(f"INSERT INTO {t} SELECT * FROM {good}")

        victim = q("SELECT row_hash FROM krateo_audit_worm WHERE ingested_at > (SELECT window_start FROM krateo_audit_seal WHERE seal_seq = 2) "
                   "AND ingested_at <= (SELECT window_end FROM krateo_audit_seal WHERE seal_seq = 2) ORDER BY row_hash LIMIT 1")
        check(len(victim) == 64, "a row inside seal 2's window to rewrite", victim)
        rewrite(victim, "rewritten by someone with database write access")
        run = run_step(CH_IMAGE, "verify", {**cp_env(enabled="0"), **ch_env()})
        line = [l for l in run[1].splitlines() if '"krateo.audit.status"' in l]
        a0 = json.loads(line[-1])["attributes"] if line else {}
        check(run[0] == 0 and st(a0) == "ok", "CONTROL the rewrite is consistent: the chain alone (every hash recomputed) says ok", (run[0], a0.get("krateo.audit.status"), a0.get("krateo.audit.problem_seals")))
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_mismatch", "with checkpoints: checkpoint_mismatch, and the Job fails", (out["rc"], st(a)))
        check(int(a.get("krateo.audit.checkpoint.mismatched", "0")) >= 1, "the status line counts the mismatching checkpoints", a.get("krateo.audit.checkpoint.mismatched"))
        restore("krateo_audit_worm", "krateo_audit_seal")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "restored: ok again", (out["rc"], st(a)))

        # ===== 3. each checkpoint status ===================================================================================
        print("== a missing, an invalid, a mismatching, a gapped and an unpinned checkpoint each have their own status ==", flush=True)
        # missing: the newest checkpoint is gone, and the seal is older than the grace
        q("ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = 5 SETTINGS mutations_sync = 2")
        out, a = verify_pod(grace="3600")
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.pending") == "1", "CONTROL a seal without a checkpoint inside the grace is pending, not a failure", (st(a), a.get("krateo.audit.checkpoint.pending")))
        time.sleep(2)
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "checkpoint_missing" and a.get("krateo.audit.checkpoint.owed") == "1", "missing: checkpoint_missing past the grace, and the Job fails", (out["rc"], st(a)))
        restore("krateo_audit_checkpoint")
        # invalid: the signature is not the one the key service made
        q("ALTER TABLE krateo_audit_checkpoint UPDATE signature = concat(substring(signature, 1, 20), if(substring(signature, 21, 1) = 'A', 'B', 'A'), substring(signature, 22)) WHERE seal_seq = 5 SETTINGS mutations_sync = 2")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_invalid", "invalid: a different signature is checkpoint_invalid, and the Job fails", (out["rc"], st(a)))
        restore("krateo_audit_checkpoint")
        # invalid: a message that is not the one signed (valid signature of nothing)
        q("ALTER TABLE krateo_audit_checkpoint UPDATE message = replace(message, 'row_count=', 'row_count=1') WHERE seal_seq = 5 SETTINGS mutations_sync = 2")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_invalid", "invalid: an edited message no longer verifies", (out["rc"], st(a)))
        restore("krateo_audit_checkpoint")
        # gap: a checkpoint missing below a later one
        q("ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = 4 SETTINGS mutations_sync = 2")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "checkpoint_gap", "gap: the anchor deleted leaves seals below a checkpoint with none of their own", (out["rc"], st(a)))
        restore("krateo_audit_checkpoint")
        # gap: a checkpoint for a seal the chain no longer has (the newest seal was deleted)
        q("ALTER TABLE krateo_audit_seal DELETE WHERE seal_seq = 5 SETTINGS mutations_sync = 2")
        q("ALTER TABLE krateo_audit_worm DELETE WHERE ingested_at > (SELECT window_start FROM seal_good WHERE seal_seq = 5) SETTINGS mutations_sync = 2")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_gap", "gap: the newest seal and its rows deleted (chain alone says ok) is caught by the checkpoint above the head", (out["rc"], st(a)))
        restore("krateo_audit_worm", "krateo_audit_seal")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "restored: ok again", (out["rc"], st(a)))

        # unpinned: the key is rotated in the key service; the next seal is signed with v2, which the release does not pin
        print("== a key version that is not pinned ==", flush=True)
        bao("write", "-f", f"transit/keys/{KEY}/rotate")
        PEM2 = key_pem(2)
        (tmp / "pub" / "k2.pem").write_text(PEM2)
        time.sleep(1.1)
        insert(2)
        p = seal_pod()
        check(p["rc"] == 0 and "6:live" in cps(), "the seal after the rotation is signed (with v2) and stored", (p["rc"], cps()))
        check("not pinned" in p["check"][1], "the check step says the key version is not pinned", p["check"][1][-200:])
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_key_unpinned", "unpinned: checkpoint_key_unpinned, and the Job fails", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, "")])
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and f"{KEY}.v2" in a.get("krateo.audit.checkpoint.key_ids", ""), "CONTROL with v2 pinned: ok, and the line names both key versions", (st(a), a.get("krateo.audit.checkpoint.key_ids")))
        ok, o = offline_verify("/pub/m4", "/pub/s4.der", "/pub/k2.pem")
        check(not ok, "CONTROL the v1 signature does not verify with the v2 public key", o)
        # trim: the old version's public key goes away from the key service; the pinned copy still verifies old checkpoints
        bao("write", f"transit/keys/{KEY}/config", "min_decryption_version=2", "min_encryption_version=2")
        rc, out_, err_ = bao("write", f"transit/keys/{KEY}/trim", "min_available_version=2")
        check(rc == 0 and json.loads(bao("read", "-format=json", f"transit/keys/{KEY}")[1])["data"]["min_available_version"] == 2, "CONTROL the key service trimmed v1 (its public key is gone from the service)", (rc, err_))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "after the service trims v1, the pinned v1 key still verifies the v1 checkpoints", (out["rc"], st(a)))
        # a pinned key that is not the key service's own copy: only the cross-check can say, and only with a verify role
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM1, "")])
        out, a = verify_pod(crosscheck=True)
        check(out["rc"] != 0 and st(a) in ("checkpoint_invalid", "checkpoint_key_changed"), "a wrong pin for v2 fails the Job", (st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, "")])
        out, a = verify_pod(crosscheck=True)
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL correct pins and the cross-check: ok", (out["rc"], st(a)))
        # validUntil: a key past its validity signs nothing valid
        write_keys([(f"{KEY}.v1", PEM1, "2020-01-01T00:00:00Z"), (f"{KEY}.v2", PEM2, "")])
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_invalid", "a checkpoint signed after its key's validUntil is checkpoint_invalid", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, "")])
        check(verify_pod()[1].get("krateo.audit.status") == "ok", "restored: ok again")
        # key_changed: the service has a version nobody signed with yet, and the pin for it is not the service's key
        bao("write", "-f", f"transit/keys/{KEY}/rotate")
        PEM3 = key_pem(3)
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM1, "")])
        out, a = verify_pod(crosscheck=True)
        check(out["rc"] != 0 and st(a) == "checkpoint_key_changed", "a pin that is not the key service's copy of that version: checkpoint_key_changed, and the Job fails", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, "")])
        out, a = verify_pod(crosscheck=True)
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL the right pin for v3: ok", (out["rc"], st(a)))
        # the cross-check with a pinned key the service no longer has simply compares what it can
        check(verify_pod(crosscheck=True)[1].get("krateo.audit.status") == "ok", "the cross-check with a trimmed v1 (nothing to compare) is not a failure")
        # restore a clean base for the failure scenarios
        q("TRUNCATE TABLE krateo_audit_checkpoint")
        q("INSERT INTO krateo_audit_checkpoint SELECT * FROM cp_good")
        q("ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = 6 SETTINGS mutations_sync = 2")
        q("DROP TABLE cp_good")
        q("DROP TABLE worm_good")
        q("DROP TABLE seal_good")

        # ===== 4. the key service down, unconfigured, refusing =============================================================
        print("== the key service cannot sign: the seal is never blocked, the checkpoint is owed, then back-filled as late ==", flush=True)
        # (seal 6's checkpoint was just removed above, so it is owed again; the service has rotated, the pins are v1 and v2)
        def failing(label, expect_reason, **kw):
            n0 = int(q("SELECT count() FROM krateo_audit_seal"))
            time.sleep(1.1)
            insert(2)
            p = seal_pod(**kw)
            check(int(q("SELECT count() FROM krateo_audit_seal")) == n0 + 1, f"{label}: the seal is committed", p)
            check(p["rc"] == 0, f"{label}: the Job does NOT fail (the seal committed; the checkpoint is owed and reported, not an alarm)", p["rc"])
            check(expect_reason in p.get("keyinfo", ("", ""))[1] + p.get("store", ("", ""))[1], f"{label}: the log names {expect_reason}", p.get("keyinfo", ("", ""))[1][-200:])
            reason = q("SELECT reason FROM krateo_audit_signer_state ORDER BY at DESC LIMIT 1")
            check(reason == expect_reason, f"{label}: the signer state records {expect_reason}", reason)
            return p

        owed0 = int(q("SELECT count() FROM krateo_audit_seal WHERE seal_seq > 4 AND seal_seq NOT IN (SELECT seal_seq FROM krateo_audit_checkpoint)"))
        check(owed0 == 1, "seal 6 is owed a checkpoint (removed above)", owed0)
        p = failing("no key service address", "not_configured", addr="")
        time.sleep(2)
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "signer_not_configured", "a key service that is not configured: signer_not_configured (its own status); the verify Job stays green, the Alert and the line say what to configure", (out["rc"], st(a)))
        check(a.get("krateo.audit.signer.reason") == "not_configured", "the line carries the reason", a.get("krateo.audit.signer.reason"))
        check(int(a.get("krateo.audit.checkpoint.owed", "0")) >= 2, "two seals are owed", a.get("krateo.audit.checkpoint.owed"))
        check(q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'local' OR signature = ''") == "0", "CONTROL nothing was signed locally or stored unsigned")

        p = failing("key service unreachable", "unreachable", addr="http://127.0.0.1:9")
        time.sleep(2)
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "signer_unavailable" and a.get("krateo.audit.signer.reason") == "unreachable", "an unreachable key service: signer_unavailable, reason unreachable", (st(a), a.get("krateo.audit.signer.reason")))

        # auth_failed: a token for another audience
        set_token(make_jwt(aud="somewhere-else"))
        p = failing("a token for another audience", "auth_failed")
        set_token(make_jwt())
        # policy_denied: logs in, but the role's policy cannot sign
        set_token(make_jwt(sub="sa-nosign"))
        p = failing("a role without the sign capability", "policy_denied", role="nosign-role")
        check("transit/sign/" in p["keyinfo"][1], "the preflight names the path that lacks the capability", p["keyinfo"][1][-200:])
        set_token(make_jwt())
        # key_wrong_type / key_exportable / key_missing
        bao("write", "-f", "transit/keys/edkey", "type=ed25519")
        bao("write", "-f", "transit/keys/expkey", "type=ecdsa-p256", "exportable=true")
        for key, reason in (("edkey", "key_wrong_type"), ("expkey", "key_exportable"), ("nokey", "key_missing")):
            bao("policy", "write", f"p-{key}", "-", inp=f'path "transit/sign/{key}/*" {{ capabilities = ["update"] }}\npath "transit/keys/{key}" {{ capabilities = ["read"] }}\npath "secret/data/{HEADP}" {{ capabilities = ["read", "create", "update"] }}\n')
            bao("write", "auth/kubernetes/role/seal-role", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", "bound_subject=sa-seal", f"token_policies=p-{key}", "token_ttl=5m")
            wipe_work()
            env = {**cp_env(), **bao_env(), "KEY_NAME": key}
            rc, o = run_step(BAO_IMAGE, "keyinfo", env, [TOK])
            check(rc == 0 and reason in o, f"preflight: {reason} for the key '{key}' (the step does not fail the pod, it records why)", o[-250:])
        bao("write", "auth/kubernetes/role/seal-role", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", "bound_subject=sa-seal", "token_policies=audit-sign", "token_ttl=5m")

        # the service is back: everything owed is signed, in order, and marked late
        print("== back-fill ==", flush=True)
        owed = int(q("SELECT count() FROM krateo_audit_seal WHERE seal_seq > 4 AND seal_seq NOT IN (SELECT seal_seq FROM krateo_audit_checkpoint)"))
        check(owed >= 5, "several seals are owed after the outages", owed)
        # CONTROL: a rewrite of an owed seal's rows made while the service was away is not endorsed
        q("CREATE TABLE worm_keep AS krateo_audit_worm")
        q("INSERT INTO worm_keep SELECT * FROM krateo_audit_worm")
        q("ALTER TABLE krateo_audit_worm UPDATE Body = 'edited while the key service was away' WHERE row_hash = (SELECT max(row_hash) FROM krateo_audit_worm) SETTINGS mutations_sync = 2")
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "backfill_refused" in p["seal"][1] + p["store"][1], "CONTROL a chain that does not verify: the late checkpoints are not signed (backfill_refused)", (p["rc"], p.get("seal", ("", ""))[1][-200:]))
        check(q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'late'") == "0", "CONTROL no late checkpoint was written over a chain that does not verify")
        q("TRUNCATE TABLE krateo_audit_worm")
        q("INSERT INTO krateo_audit_worm SELECT * FROM worm_keep")
        q("DROP TABLE worm_keep")
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] == 0, "the service back, the chain clean: the pod passes", (p["rc"], p.get("store")))
        late = q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'late'")
        check(int(late) >= 5, "the owed seals are signed, and marked kind=late", late)
        check(q("SELECT count() FROM (SELECT seal_seq FROM krateo_audit_seal WHERE seal_seq > 4 AND seal_seq NOT IN (SELECT seal_seq FROM krateo_audit_checkpoint))") == "0", "no seal is owed any more")
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "ok" and int(a.get("krateo.audit.checkpoint.late_seals", "0")) >= 5, "verify: ok, and it counts the late checkpoints", (out["rc"], st(a), a.get("krateo.audit.checkpoint.late_seals")))
        check(a.get("krateo.audit.signer.reason", "") == "", "the signer state is ok again", a.get("krateo.audit.signer.reason"))

        # ===== 6. the verifier does not need the key service =============================================================
        print("== the verifier detects a rewrite with the key service stopped ==", flush=True)
        sh("docker", "pause", BAO)
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL the key service stopped: a clean chain still verifies ok", (out["rc"], st(a)))
        q("CREATE TABLE seal_good AS krateo_audit_seal")
        q("INSERT INTO seal_good SELECT * FROM krateo_audit_seal")
        q("CREATE TABLE worm_good AS krateo_audit_worm")
        q("INSERT INTO worm_good SELECT * FROM krateo_audit_worm")
        victim = q("SELECT row_hash FROM krateo_audit_worm ORDER BY row_hash LIMIT 1")
        rewrite(victim, "rewritten while the key service is down")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "checkpoint_mismatch", "the key service stopped: the rewrite is still caught (checkpoint_mismatch)", (out["rc"], st(a)))
        q("TRUNCATE TABLE krateo_audit_seal")
        q("INSERT INTO krateo_audit_seal SELECT * FROM seal_good")
        q("TRUNCATE TABLE krateo_audit_worm")
        q("INSERT INTO krateo_audit_worm SELECT * FROM worm_good")
        check(verify_pod(grace="1")[1].get("krateo.audit.status") == "ok", "restored: ok again")
        sh("docker", "unpause", BAO)
        # ===== 7. the signed head: the signer signs only what the key service's own record allows =============================
        print("== the signed head: a deleted or rewritten suffix is never signed, nothing is re-anchored ==", flush=True)

        def head():
            rc, o, _ = bao("read", "-format=json", f"secret/data/{HEADP}")
            if rc != 0:
                return None
            d = json.loads(o)["data"]
            return {"seq": int(d["data"]["seq"]), "hash": d["data"]["seal_hash"], "version": d["metadata"]["version"], "digest": d["data"]["cp_digest"],
                    "anchor": int(d["data"]["anchor_seq"]), "data": d["data"]}

        def snap():
            for t in ("krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint", "krateo_audit_signer_state"):
                q(f"DROP TABLE IF EXISTS snap_{t}")
                q(f"CREATE TABLE snap_{t} AS {t}")
                q(f"INSERT INTO snap_{t} SELECT * FROM {t}")

        def restore_all():
            for t in ("krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint", "krateo_audit_signer_state"):
                q(f"TRUNCATE TABLE {t}")
                q(f"INSERT INTO {t} SELECT * FROM snap_{t}")

        def no_new_signature(h0, label):
            h1 = head()
            check(h1 is not None and h1["version"] == h0["version"] and h1["seq"] == h0["seq"], f"{label}: the signed head did not move", (h0["seq"], h1 and h1["seq"]))

        def baseline(label):
            time.sleep(1.1)
            insert(1)
            p = seal_pod(grace="1")
            check(p["rc"] == 0, f"{label}: a baseline seal and checkpoint", (p["rc"], p.get("store", ("", ""))[1][-200:]))
            h = head()
            check(h is not None and h["seq"] == int(q("SELECT max(seal_seq) FROM krateo_audit_seal")), f"{label}: the signed head is the newest seal", h and h["seq"])
            snap()
            return h

        # an untouched chain keeps sealing and signing (the control of everything below), and the head is created by the first anchor
        h = baseline("untouched chain")
        check(h["anchor"] == 4 and q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'anchor'") == "1", "the head's first-checkpoint seq is the one anchor (4)", h["anchor"])
        k = h["seq"] - 2  # the suffix k..head

        # --- deleted suffix: the checkpoints of a suffix are deleted, with NO rewrite: refused, nothing signed, restored from the record where it can be
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq >= {k} SETTINGS mutations_sync = 2")
        h0 = head()
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "checkpoint_removed" in p["seal"][1] + p["store"][1], "deleted suffix a suffix's checkpoints deleted (no rewrite): refused as checkpoint_removed, the Job fails", (p["rc"], p["seal"][1][-200:]))
        no_new_signature(h0, "deleted suffix")
        check(q("SELECT count() FROM krateo_audit_checkpoint WHERE seal_seq >= " + str(k)) == "0", "deleted suffix nothing was signed or restored over the missing checkpoints")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "checkpoint_removed", "deleted suffix the verifier reports checkpoint_removed from the signer state", (out["rc"], st(a)))
        restore_all()
        h = head()

        # --- rewritten suffix: the same suffix deleted AND rewritten consistently (rows and seals): the rewrite is not signed
        victim = q(f"SELECT row_hash FROM krateo_audit_worm WHERE ingested_at > (SELECT window_start FROM krateo_audit_seal WHERE seal_seq = {h['seq']}) AND ingested_at <= (SELECT window_end FROM krateo_audit_seal WHERE seal_seq = {h['seq']}) ORDER BY row_hash LIMIT 1")
        check(len(victim) == 64, "rewritten suffix (setup) a row in the window of the newest signed seal", victim)
        rewrite(victim, "rewritten, with its checkpoints deleted")
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq >= {k} SETTINGS mutations_sync = 2")
        run = run_step(CH_IMAGE, "verify", {**cp_env(enabled="0"), **ch_env()})
        a0 = json.loads([l for l in run[1].splitlines() if '"krateo.audit.status"' in l][-1])["attributes"]
        check(st(a0) == "ok", "rewritten suffix CONTROL the rewrite is consistent: the chain alone says ok", st(a0))
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "head_detached" in p["seal"][1] + p["store"][1], "rewritten suffix a deleted suffix, rewritten consistently: head_detached, the Job fails, nothing is signed", (p["rc"], p["seal"][1][-200:]))
        no_new_signature(h, "rewritten suffix")
        check(q("SELECT count() FROM krateo_audit_checkpoint WHERE seal_seq >= " + str(k)) == "0", "rewritten suffix no checkpoint was written over the rewrite")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "head_detached", "rewritten suffix the verifier reports head_detached (without the key service)", (out["rc"], st(a)))
        check(a.get("krateo.audit.checkpoint.head_checked") == "no", "rewritten suffix and says the head was not checked against the key service", a.get("krateo.audit.checkpoint.head_checked"))
        out, a = verify_pod(grace="1", crosscheck=True)
        check(out["rc"] != 0 and st(a) == "head_regression" and a.get("krateo.audit.checkpoint.head_checked") == "yes", "rewritten suffix with the verify role: head_regression against the key service's head", (out["rc"], st(a)))
        restore_all()

        # --- truncated table: the checkpoint table is truncated after a consistent rewrite: not re-anchored
        rewrite(victim, "rewritten, then the checkpoint table truncated")
        q("TRUNCATE TABLE krateo_audit_checkpoint")
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "head_detached" in p["seal"][1] + p["store"][1], "truncated table truncated checkpoints after a rewrite: head_detached, the Job fails", (p["rc"], p["seal"][1][-200:]))
        check(q("SELECT count() FROM krateo_audit_checkpoint") == "0", "truncated table NO anchor was written over the rewritten chain")
        no_new_signature(h, "truncated table")
        restore_all()
        # control: truncated, no rewrite: still no anchor
        q("TRUNCATE TABLE krateo_audit_checkpoint")
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "checkpoint_removed" in p["seal"][1] + p["store"][1] and q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'anchor'") == "0",
              "truncated table CONTROL truncated without a rewrite: checkpoint_removed, and still no anchor", (p["rc"], p["seal"][1][-200:]))
        restore_all()
        h = head()

        # --- shorter chain: the newest seal and its checkpoint deleted: a clean shorter chain; only the head says it is shorter
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = {h['seq']} SETTINGS mutations_sync = 2")
        q(f"ALTER TABLE krateo_audit_seal DELETE WHERE seal_seq = {h['seq']} SETTINGS mutations_sync = 2")
        q(f"ALTER TABLE krateo_audit_worm DELETE WHERE ingested_at > (SELECT window_end FROM snap_krateo_audit_seal WHERE seal_seq = {h['seq'] - 1}) SETTINGS mutations_sync = 2")
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.head_checked") == "no", "shorter chain without the key service the shorter chain is ok, and the line says the head was NOT checked", (st(a), a.get("krateo.audit.checkpoint.head_checked")))
        out, a = verify_pod(grace="1", crosscheck=True)
        check(out["rc"] != 0 and st(a) == "head_regression" and a.get("krateo.audit.checkpoint.head_seq") == str(h["seq"]), "shorter chain with the verify role: head_regression", (out["rc"], st(a), a.get("krateo.audit.checkpoint.head_seq")))
        restore_all()
        check(verify_pod(grace="1", crosscheck=True)[1].get("krateo.audit.status") == "ok", "shorter chain CONTROL restored, with the cross-check: ok")

        # --- bad key id: a stored key id that is not in the form the sealer writes is never used as a path
        q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq, kind, '../work/svc/audit-checkpoint.v1', key_fp, signed_at, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE seal_seq = 2 OR kind = 'anchor' LIMIT 1")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) in ("checkpoint_invalid", "checkpoint_gap"), "bad key id a key id with a path in it is a tamper-class status", (out["rc"], st(a)))
        q("TRUNCATE TABLE krateo_audit_checkpoint"); q("INSERT INTO krateo_audit_checkpoint SELECT * FROM snap_krateo_audit_checkpoint")
        q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq, kind, concat('a', char(9), 'b'), key_fp, signed_at, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE kind = 'anchor' LIMIT 1")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) in ("checkpoint_invalid", "checkpoint_gap"), "bad key id a key id holding a tab is a tamper-class status, not a shifted field", (out["rc"], st(a)))
        restore_all()
        check(verify_pod(grace="1")[1].get("krateo.audit.status") == "ok", "bad key id CONTROL restored: ok")

        # --- edited sealed_at: sealed_at edited to now on seals the signer has not signed: never `live`
        for _ in range(2):
            time.sleep(1.1)
            insert(1)
            seal_pod(addr="")
        q("ALTER TABLE krateo_audit_seal UPDATE sealed_at = now64(9) WHERE seal_seq > " + str(h["seq"]) + " SETTINGS mutations_sync = 2")
        time.sleep(1.1)
        p = seal_pod(grace="3600")
        check(p["rc"] == 0, "edited sealed_at the unsigned seals are signed, in order", (p["rc"], p.get("store", ("", ""))[1][-200:]))
        kinds = q(f"SELECT arrayStringConcat(groupArray(kind), ',') FROM (SELECT kind FROM krateo_audit_checkpoint WHERE seal_seq > {h['seq']} ORDER BY seal_seq)")
        check(kinds and "live" not in kinds.split(",")[:-1] and kinds.split(",")[0] == "late", "edited sealed_at sealed_at set to now does not make them live: only the head decides", kinds)
        h = head()
        snap()

        # --- race: two seal pods that read the same head: exactly one advances it
        print("== two seal pods race ==", flush=True)
        for d in ("work", "work2"):
            (tmp / d).mkdir(exist_ok=True)
            (tmp / d).chmod(0o777)
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /t/work2/* /t/work2/.[!.]*", check=False)
        wipe_work()
        time.sleep(1.1)
        insert(1)
        env = {**cp_env(grace="1"), **bao_env()}
        rA = run_step(BAO_IMAGE, "keyinfo", env, [TOK], work="work")
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "cp -a /t/work/. /t/work2/", check=False)
        rs = run_step(CH_IMAGE, "seal", {**cp_env(grace="1"), **ch_env(), "LAG_SECONDS": "0"}, work="work")
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "cp -a /t/work/. /t/work2/", check=False)
        sA = run_step(BAO_IMAGE, "sign", env, [TOK], work="work")
        sB = run_step(BAO_IMAGE, "sign", env, [TOK], work="work2")
        check("signed seal" in sA[1] and "head_race" not in sA[1], "race the first pod signs and advances the head", sA[1][-300:])
        check("head_race" in sB[1] and "signed seal" not in sB[1], "race the second pod, with the head it read, loses the check-and-set and signs nothing it can use", sB[1][-300:])
        for w in ("work", "work2"):
            run_step(SSL_IMAGE, "check", cp_env(grace="1"), [KEYS], network=False, work=w)
        rcA = run_step(CH_IMAGE, "store", {**cp_env(grace="1"), **ch_env()}, work="work")
        rcB = run_step(CH_IMAGE, "store", {**cp_env(grace="1"), **ch_env()}, work="work2")
        newest = int(q("SELECT max(seal_seq) FROM krateo_audit_seal"))
        check(q(f"SELECT count() FROM krateo_audit_checkpoint WHERE seal_seq = {newest}") == "1", "race exactly one checkpoint exists for the seal both pods signed", q(f"SELECT count() FROM krateo_audit_checkpoint WHERE seal_seq = {newest}"))
        check(rcA[0] == 0 and rcB[0] != 0, "race the winner's Job passes, the loser's fails (head_race)", (rcA[0], rcB[0], rcB[1][-200:]))
        check(head()["seq"] == newest and head()["version"] == h["version"] + 1, "race the head advanced exactly once", (head()["seq"], head()["version"], h["version"]))
        snap()
        h = head()

        # --- lost head: the head record is gone while checkpoints exist: reported, not silently re-anchored; recovery is a deliberate act
        bao("kv", "metadata", "delete", "-mount=secret", HEADP)
        check(head() is None, "lost head (setup) the head record is deleted from the key service")
        time.sleep(1.1)
        p = seal_pod(grace="1")
        check(p["rc"] != 0 and "head_missing" in p["seal"][1] + p["store"][1], "lost head head missing while checkpoints exist: head_missing, the Job fails", (p["rc"], p["seal"][1][-200:]))
        check(q("SELECT count() FROM krateo_audit_checkpoint WHERE kind = 'anchor'") == "1" and head() is None, "lost head nothing was anchored or signed, and no head was invented")
        out, a = verify_pod(grace="1", crosscheck=True)
        check(out["rc"] != 0 and st(a) == "head_missing", "lost head the verifier reports head_missing", (out["rc"], st(a)))
        # the operator's recovery, as the README writes it: restore the record from a checkpoint they have verified
        s_ = q("SELECT max(seal_seq) FROM krateo_audit_checkpoint")
        sh_ = q(f"SELECT seal_hash FROM krateo_audit_seal WHERE seal_seq = {s_}")
        dg_ = q(f"SELECT lower(hex(SHA256(message))) FROM krateo_audit_checkpoint WHERE seal_seq = {s_} LIMIT 1")
        rc, o, e = bao("kv", "put", "-mount=secret", "-cas=0", HEADP, f"seq={s_}", f"seal_hash={sh_}", f"cp_digest={dg_}", "anchor_seq=4", f"key_id={KEY}.v3", "at=0")
        check(head() is not None and head()["seq"] == int(s_), "lost head the operator restores the head by hand", (rc, o, e))
        time.sleep(1.1)
        insert(1)
        p = seal_pod(grace="1")
        check(p["rc"] == 0 and head()["seq"] == int(q("SELECT max(seal_seq) FROM krateo_audit_seal")), "lost head after the deliberate recovery, signing resumes", (p["rc"], p["store"][1][-200:] if "store" in p else p))
    finally:
        if "--keep" not in sys.argv:
            cleanup()
        # the steps run as uid 65534 and wrote into both work directories: the host user cannot remove those files, a root container can
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /t/work/* /t/work/.[!.]* /t/work2/* /t/work2/.[!.]*", check=False)

print(f"{fails} failed")
sys.exit(1 if fails else 0)
