#!/usr/bin/env python3
"""krateo-audit-worm's signed head, through the pod's real steps in the real images.

Each step of the seal pod and of the verify pod runs as its own `docker run` of the image the chart names for it, read-only root,
uid 65534, the rendered scripts mounted at /scripts and a shared directory at /work, so what is proven is what the pod runs:

    seal pod    keyinfo (key service image), seal (ClickHouse client), sign (key service image), check (OpenSSL), put (key service image), copy (ClickHouse client)
    verify pod  dump (ClickHouse client), crosscheck (key service image), sig (OpenSSL), verify (ClickHouse client)

The key service is a real OpenBao dev server with a Transit engine and the key-value engine (version 2). The pod logs in with the SAME request the
Kubernetes auth method takes (POST auth/<mount>/login with a role and a JWT); here the method mounted at that path is the JWT method, with a test key,
because a Kubernetes login needs a real API server. tests/e2e-kind.sh proves the Kubernetes method itself, on kind.

The design under test: the seals are a hash chain, so a signature over the NEWEST seal attests every seal before it. There is one piece of signer state, the
signed head, one record in the key service written in ONE check-and-set write that already holds a signature checked against the pinned key. The database
holds a copy of every head written, which no decision of the signer trusts and the verifier ignores unless it verifies.

Each property has a control in the same run (a state that must pass next to the one that must not). The properties are also broken on purpose, in copies of the
scripts: tests/mutations.py runs this file against copies of the scripts with one property broken each and requires the named checks to fail.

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
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images  # noqa: E402  (one place that pulls the test images, with a second source for the ones that have it)

CHART = pathlib.Path(__file__).resolve().parent.parent
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
CH_IMAGE = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
BAO_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["keyService"])
SSL_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["openssl"])
TZ = os.environ.get("SERVER_TZ", "UTC")
KEY = "audit" + "-checkpoint"
KEY_IN_USE = [KEY]   # checkpoint.signer.transit.keyName as the pods get it
HEADP = "audit-worm/head"
AUD = "audit-test"
fails = 0
DIAG = [""]
ID = uuid.uuid4().hex[:8]
UID = f"{os.getuid()}:{os.getgid()}"
NET, CH, BAO = f"awc-{ID}", f"awc-ch-{ID}", f"awc-bao-{ID}"


def sh(*a, check=True, inp=None, **k):
    return subprocess.run(list(a), check=check, capture_output=True, text=True, input=inp, **k)


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:500] + '  ' + DIAG[0][:900]}", flush=True)


def readme_query():
    """The query of the README's recovery, as it is printed there ('' if it is not found)."""
    m = re.search(r"    SELECT lower\(hex\(SHA256\(concat\(c\.message.*?LIMIT 20\n", (CHART / "README.md").read_text(), re.S)
    return m.group(0) if m else ""


def readme_line_query(copy_id):
    """The query that compares a copy with its log line, as it is printed in the README ('' if it is not found)."""
    m = re.search(r"    SELECT l\.Timestamp AS line_at,\n.*?ORDER BY line_at DESC\n", (CHART / "README.md").read_text(), re.S)
    return m.group(0).replace("<copy_id>", copy_id).replace("<namespace>", "obs") if m and "<copy_id>" in m.group(0) and "<namespace>" in m.group(0) else ""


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

    def render(*args, show=None, chart=None):
        a = ["helm", "template", "t", str(chart or CHART), "--set", "seal.lagSeconds=0", "--set", "checkpoint.enabled=true", "--set", "checkpoint.signer.transit.address=http://key-service.example:8200",
             "--set", f"checkpoint.signer.transit.keyName={KEY}", "--set", "checkpoint.signer.transit.auth.sealRole=seal-role", "--set", "checkpoint.signer.transit.auth.verifyRole=verify-role", "--set", "checkpoint.signer.transit.auth.audience=" + AUD, *args]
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

    def run_step(image, script, env, mounts=(), network=True, work="work", scripts="scripts"):
        wv = f"{work[4:]}:/work" if work.startswith("vol:") else f"{tmp}/{work}:/work"   # "vol:NAME" is a named volume (a small one, for the tests of a full work volume)
        cmd = ["docker", "run", "--rm", "--read-only", "--user", "65534:65534", "--cap-drop", "ALL", "--entrypoint", "sh",
               "-v", f"{tmp}/{scripts}:/scripts:ro", "-v", wv]
        if network:
            cmd += ["--network", NET]
        for m in mounts:
            cmd += ["-v", m]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        r = sh(*cmd, image, f"/scripts/{script}.sh", check=False)
        return r.returncode, r.stdout + r.stderr

    def ch_env(user="e2e", pw=None):
        return {"CH_HOST": CH, "CH_PORT": "9000", "CH_DB": "default", "CLICKHOUSE_USER": user, "CLICKHOUSE_PASSWORD": pw or CHPW}

    def bao_env(role="seal-role", addr=None, token=True):
        return {"BAO_ADDR": addr if addr is not None else f"http://{BAO}:8200", "BAO_CLIENT_TIMEOUT": "5s", "BAO_MOUNT": "transit",
                "BAO_AUTH_MOUNT": "kubernetes", "BAO_ROLE": role, "JWT_FILE": "/var/run/audit-token/token", "KEY_NAME": KEY_IN_USE[0],
                "HEAD_MOUNT": "secret", "HEAD_PATH": HEADP}

    def cp_env(enabled="1", grace="3600"):
        return {"CP_ENABLED": enabled, "CP_GRACE_SECONDS": grace}

    def q(sql):
        r = sh("docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q", sql, check=False)
        return r.stdout.strip() if r.returncode == 0 else "ERR " + r.stderr.strip()[:200]

    def bao(*args, token="root-" + ID, inp=None):
        r = sh("docker", "exec", *(["-i"] if inp is not None else []), "-e", "BAO_ADDR=http://127.0.0.1:8200", "-e", f"BAO_TOKEN={token}", BAO, "bao", *args, check=False, inp=inp)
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
        images.pull_images([CH_IMAGE, SSL_IMAGE, BAO_IMAGE])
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

        # ---- pod helpers --------------------------------------------------------------------------------------------------------
        TOK = f"{tmp}/tok:/var/run/audit-token:ro"
        KEYS = f"{tmp}/keys:/keys:ro"
        (tmp / "fakech").mkdir()
        (tmp / "fakech" / "clickhouse-client").write_text('#!/bin/sh\nn=$(cat /work/.chn 2>/dev/null || echo 0); n=$((n+1)); echo $n > /work/.chn\n'
                                                           'if [ "$n" -gt "${FAIL_AFTER:-1000}" ]; then echo "Code: 210. DB::NetException: Connection refused (a store that went away)" >&2; exit 210; fi\n'
                                                           'exec /usr/bin/clickhouse-client "$@"\n')
        (tmp / "fakech" / "clickhouse-client").chmod(0o755)
        FAKECH = f"{tmp}/fakech/clickhouse-client:/usr/local/bin/clickhouse-client:ro"
        STEPS = ("keyinfo", "seal", "sign", "check", "put", "copy")

        def seal_pod(addr=None, grace="3600", role="seal-role", lag="0", crash=None, work="work", fail_ch_after=None, acks="", put_addr=None):
            """The pod's steps in order: keyinfo, seal, sign, check, put, copy, then finish. An init step that fails (exit != 0) ends the pod, as Kubernetes does.
            crash=<step> stops the pod after that step, as a kill or the Job's deadline would. fail_ch_after=N: the database answers N queries of the seal step, then
            is gone (a store that goes away in the middle of a run). acks = checkpoint.acknowledgedForks as the chart passes it; put_addr: the key service's address for the put step only."""
            if work == "work":
                wipe_work()
            out = {"signs": "", "puts": ""}
            cpe = cp_env(grace=grace)
            env = {**cpe, **bao_env(role=role, addr=addr)}
            chenv = {**cpe, **ch_env(), "LAG_SECONDS": lag, "SEAL_ACK_FORKS": acks}
            putenv = env if put_addr is None else {**env, "BAO_ADDR": put_addr}
            if fail_ch_after is not None:
                chenv["FAIL_AFTER"] = str(fail_ch_after)
            for name, image, e, m in (("keyinfo", BAO_IMAGE, env, [TOK]), ("seal", CH_IMAGE, chenv, [FAKECH] if fail_ch_after is not None else []),
                                      ("sign", BAO_IMAGE, env, [TOK]), ("check", SSL_IMAGE, cpe, [KEYS]), ("put", BAO_IMAGE, putenv, [TOK]),
                                      ("copy", CH_IMAGE, {**cpe, **ch_env()}, [])):
                rc, o = run_step(image, name, e, m, network=(name != "check"), work=work)
                out[name] = (rc, o)
                if name in ("sign", "put"):
                    out[name + "s"] += o
                if rc != 0:
                    out["rc"] = rc
                    return out
                if crash == name:
                    out["rc"] = 137
                    return out
            rc, o = run_step(CH_IMAGE, "finish", {**cpe, **ch_env()}, work=work)
            out["finish"] = (rc, o)
            out["rc"] = rc
            return out

        def verify_pod(grace="3600", addr=None, fail_ch_after=None, mode=None, window=0, acks="", limit=None, keep=None, scripts="scripts", batches=None, vol=None):
            """mode="fast" runs the dump and the verifier as the hourly run does (window = fastWindowHours, 0 = an empty window); acks = checkpoint.acknowledgedForks as the chart passes it."""
            if batches is None:   # the whole suite can be run with the pod's own step count (VERIFY_TEST_BATCHES)
                batches = int(os.environ.get("VERIFY_TEST_BATCHES", "1")) if scripts == "scripts" and not mode else 1
            wk = vol if vol else "work"
            if not vol:
                wipe_work()
            out = {}
            e = cp_env(grace=grace)
            x = {}
            if mode:
                x = {"VERIFY_MODE": mode, "VERIFY_FAST_WINDOW_HOURS": str(window)}
                if limit:
                    x["VERIFY_COPIES_LIMIT"] = str(limit)
                if keep:
                    x["VERIFY_COPIES_KEEP"] = str(keep)
            bt = lambda i: {"BATCH_INDEX": str(i), "BATCH_COUNT": str(batches)}
            rc, o = run_step(CH_IMAGE, "dump", {**e, **ch_env(), **x, **bt(0)}, scripts=scripts, work=wk)
            out["dump"] = (rc, o)
            if rc != 0:
                out["rc"] = rc
                return out, {}
            set_token(make_jwt(sub="sa-verify"))
            out["crosscheck"] = run_step(BAO_IMAGE, "crosscheck", {**e, **bao_env(role="verify-role", addr=addr)}, [TOK], scripts=scripts, work=wk)
            set_token(make_jwt())
            out["sig"] = run_step(SSL_IMAGE, "sig", {**e, **bt(0)}, [KEYS], network=False, scripts=scripts, work=wk)
            for i in range(1, batches):
                r1 = run_step(CH_IMAGE, "dump", {**e, **ch_env(), **x, **bt(i)}, scripts=scripts, work=wk)
                r2 = run_step(SSL_IMAGE, "sig", {**e, **bt(i)}, [KEYS], network=False, scripts=scripts, work=wk)
                out[f"batch{i}"] = (r1[0] or r2[0], r1[1] + r2[1])
            venv = {**e, **ch_env(), "LAG_SECONDS": "0", **x}
            if acks:
                venv["VERIFY_ACK_FORKS"] = acks
            if fail_ch_after is not None:
                venv["FAIL_AFTER"] = str(fail_ch_after)
            rc, o = run_step(CH_IMAGE, "verify", venv, [FAKECH] if fail_ch_after is not None else [], scripts=scripts, work=wk)
            out["rc"] = rc
            out["verify"] = (rc, o)
            line = [l for l in o.splitlines() if '"krateo.audit.status"' in l]
            attrs = json.loads(line[-1])["attributes"] if line else {}
            # what a failing check needs to be diagnosed: the steps that never fail the pod by themselves must have run
            sigtsv = (tmp / (vol or "work") / "sig.tsv")
            DIAG[0] = (f"[steps rc: crosscheck {out['crosscheck'][0]} sig {out['sig'][0]}; crosscheck: {out['crosscheck'][1][-200:]!r}; sig: {out['sig'][1][-200:]!r}; "
                       f"sig.tsv: {sigtsv.read_text()[-400:] if sigtsv.exists() else None!r}]")
            check(out["crosscheck"][0] == 0 and out["sig"][0] == 0, "(harness) the crosscheck and sig steps ran", DIAG[0])
            return out, attrs

        def st(attrs):
            return attrs.get("krateo.audit.status", "none")

        def txt(p):
            """Everything a pod printed, to look for a named reason in."""
            return "\n".join(v[1] if isinstance(v, tuple) else str(v) for v in p.values() if isinstance(v, (tuple, str)))

        def insert(n=3):
            q(f"INSERT INTO krateo_audit SELECT now64(9), lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number), ' ', toString(rand())), map('a','1'), map('b','2') FROM numbers({n})")

        def cps():
            return q("SELECT arrayStringConcat(groupArray(concat(toString(seal_seq), ':', kind)), ' ') FROM (SELECT seal_seq, kind FROM krateo_audit_checkpoint ORDER BY seal_seq, signed_at)")

        def ncopies(seq=None):
            return int(q("SELECT count() FROM krateo_audit_checkpoint" + (f" WHERE seal_seq = {seq}" if seq is not None else "")))

        def top():
            return int(q("SELECT max(seal_seq) FROM krateo_audit_seal"))

        def head():
            rc, o, _ = bao("read", "-format=json", f"secret/data/{HEADP}")
            if rc != 0:
                return None
            d = json.loads(o)["data"]
            if d["data"] is None:
                return {"deleted": True, "version": d["metadata"]["version"], "seq": None}
            dd = d["data"]
            return {"deleted": False, "seq": int(dd["seq"]), "version": d["metadata"]["version"], "hash": dd["seal_hash"], "data": dd}

        def snap():
            for tb in ("krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint"):
                q(f"DROP TABLE IF EXISTS snap_{tb}")
                q(f"CREATE TABLE snap_{tb} AS {tb}")
                q(f"INSERT INTO snap_{tb} SELECT * FROM {tb}")

        def restore_all():
            for tb in ("krateo_audit_worm", "krateo_audit_seal", "krateo_audit_checkpoint"):
                q(f"TRUNCATE TABLE {tb}")
                q(f"INSERT INTO {tb} SELECT * FROM snap_{tb}")

        def seal_only(n=1, **kw):
            """n seals the signer is not asked to sign (the seal pod cannot reach the key service): the head falls behind."""
            for _ in range(n):
                time.sleep(1.1)
                insert(1)
                p = seal_pod(addr="", **kw)
                assert p["rc"] == 0, txt(p)

        def sign_one(label):
            """A new seal, signed: the head becomes the newest seal."""
            time.sleep(1.1)
            insert(1)
            p = seal_pod()
            check(p["rc"] == 0 and head()["seq"] == top(), f"{label}: a new seal, and the head is the newest seal", (p["rc"], txt(p)[-300:]))
            return p

        def sign_on(label):
            """A new seal, signed over the record AS IT IS, built here without the chart's scripts: the state in which a head follows a rolled-back record. The seal pod refuses to
            make it (section 10c), and the verifier must still find it, whoever made it."""
            seal_only(1)
            cur = head()
            m0 = base64.b64decode(cur["data"]["message_b64"])
            kid, kfp = (re.search(rf"(?m)^{k}=(.*)$", m0.decode()).group(1) for k in ("key_id", "key_fp"))
            n = top()
            ws, we, rows, seg, prev, seal, sat, now = q("SELECT toUnixTimestamp64Nano(window_start), toUnixTimestamp64Nano(window_end), row_count, segment_hash, prev_seal_hash, seal_hash, "
                                                        f"toUnixTimestamp64Nano(sealed_at), toUnixTimestamp64Nano(now64(9)) FROM krateo_audit_seal WHERE seal_seq = {n}").split("\t")
            m = (f"krateo-audit-head/v1\nalg=ecdsa-p256-sha256\nkind=head\nkey_id={kid}\nkey_fp={kfp}\nseq={n}\nwindow_start_ns={ws}\nwindow_end_ns={we}\nrow_count={rows}\n"
                 f"segment_hash={seg}\nprev_seal_hash={prev}\nseal_hash={seal}\nsealed_at_ns={sat}\nsigned_at_ns={now}\nprev_head_seq={cur['seq']}\nprev_head_sha256={hashlib.sha256(m0).hexdigest()}\n").encode()
            mb = base64.b64encode(m).decode()
            rc1, sig, e1 = bao("write", "-field=signature", f"transit/sign/{KEY}/sha2-256", f"input={mb}", "marshaling_algorithm=asn1", f"key_version={kid.rsplit('.v', 1)[1]}")
            rc2, _, e2 = bao("kv", "put", "-mount=secret", f"-cas={cur['version']}", HEADP, f"seq={n}", f"seal_hash={seal}", f"key_id={kid}", f"at={now}", f"message_b64={mb}", f"signature={sig}")
            r = q("INSERT INTO krateo_audit_checkpoint (seal_seq, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, message, signature) "
                  f"SELECT {n}, 'head', '{kid}', '{kfp}', fromUnixTimestamp64Nano(toInt64({now})), {cur['seq']}, '{hashlib.sha256(m0).hexdigest()}', unhex('{m.hex()}'), '{sig}'")
            check(rc1 == 0 and rc2 == 0 and head()["seq"] == n and ncopies(n) == 1, f"(setup) {label}: a head over the newest seal that names the record as it is", (rc1, e1, rc2, e2, r))

        def rewrite(victim, body):
            """What someone with write access to the tables does: replace a row (its content and its row_hash, so the row still hashes), then
            rebuild every seal from the first, hash by hash, so that every seal still recomputes."""
            q("INSERT INTO krateo_audit_worm SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, "
              f"{ROWHASH} FROM (SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, '{body}' AS Body, ResourceAttributes, LogAttributes "
              f"FROM krateo_audit_worm WHERE row_hash = '{victim}')")
            q(f"ALTER TABLE krateo_audit_worm DELETE WHERE row_hash = '{victim}' SETTINGS mutations_sync = 2")
            # CONTROL: the rewrite took effect and can be read (the old row is gone, the new one is there and hashes), before any verdict is asked
            check(q(f"SELECT count() FROM krateo_audit_worm WHERE row_hash = '{victim}'") == "0" and q(f"SELECT count() FROM krateo_audit_worm WHERE Body = '{body}'") == "1"
                  and q(f"SELECT countIf(row_hash != {ROWHASH}) FROM krateo_audit_worm") == "0", f"CONTROL the rewrite ({body}) took effect: the old row is gone, the new one is there and still hashes")
            prev = hashlib.sha256(b"krateo-audit-genesis").hexdigest()
            for seq in range(1, top() + 1):
                rows = q(f"SELECT arrayStringConcat(arraySort(groupArray(row_hash)), '') FROM krateo_audit_worm WHERE ingested_at > (SELECT window_start FROM krateo_audit_seal WHERE seal_seq = {seq}) "
                         f"AND ingested_at <= (SELECT window_end FROM krateo_audit_seal WHERE seal_seq = {seq})")
                seg = hashlib.sha256(rows.encode()).hexdigest()
                seal = hashlib.sha256((seg + prev).encode()).hexdigest()
                q(f"ALTER TABLE krateo_audit_seal UPDATE segment_hash = '{seg}', prev_seal_hash = '{prev}', seal_hash = '{seal}' WHERE seal_seq = {seq} SETTINGS mutations_sync = 2")
                prev = seal

        def victim_in(seq):
            """A row of seal `seq`'s window. The first seal of this lab is written on an EMPTY table, so seal 1 holds no row: asking for a row of an empty window is an error here, never an empty answer
            (an edit of the row '' changes nothing, and the verifier then, rightly, finds nothing)."""
            r = _victim_in(seq)
            assert r, f"seal {seq} holds no row in its window"
            return r

        def _victim_in(seq):
            return q(f"SELECT row_hash FROM krateo_audit_worm WHERE ingested_at > (SELECT window_start FROM krateo_audit_seal WHERE seal_seq = {seq}) AND ingested_at <= (SELECT window_end FROM krateo_audit_seal WHERE seal_seq = {seq}) ORDER BY row_hash LIMIT 1")

        def chain_alone():
            run = run_step(CH_IMAGE, "verify", {**cp_env(enabled="0"), **ch_env()})
            return json.loads([l for l in run[1].splitlines() if '"krateo.audit.status"' in l][-1])["attributes"]

        pins = [(f"{KEY}.v1", PEM1, "")]
        write_keys(pins)

        # ===== 0. checkpoints off: the chain behaves as it always did ======================================================
        print("== checkpoints off: the chain alone, as before ==", flush=True)
        wipe_work()
        rc, o = run_step(CH_IMAGE, "seal", {**cp_env(enabled="0"), **ch_env(), "LAG_SECONDS": "0"})
        check(rc == 0, "seal with checkpoint.enabled=false: ok, no checkpoint step", o[-300:])
        insert(3)
        time.sleep(1.1)
        run_step(CH_IMAGE, "seal", {**cp_env(enabled="0"), **ch_env(), "LAG_SECONDS": "0"})
        run = run_step(CH_IMAGE, "verify", {**cp_env(enabled="0"), **ch_env()})
        a0 = json.loads([l for l in run[1].splitlines() if '"krateo.audit.status"' in l][-1])["attributes"]
        check(run[0] == 0 and st(a0) == "ok" and a0.get("krateo.audit.checkpoints") == "off" and a0.get("krateo.audit.checkpoint.signed") == "disabled",
              "verify with checkpoints off: ok, and the line says checkpoints=off, signed=disabled", a0)
        check(q("SELECT count() FROM system.tables WHERE name = 'krateo_audit_checkpoint'") == "0", "checkpoints off: the checkpoint table is not created")
        check(head() is None, "checkpoints off: the key service is not touched")

        # ===== 1. the first anchor ==========================================================================================
        print("== the first anchor: an existing clean chain gets ONE signed head; one that does not verify gets none ==", flush=True)
        # no record yet, the chain exists: the verifier says anchor_pending (green) while the seals are young, and anchor_overdue (a failing Job) once they are not
        out, a = verify_pod(grace="3600")
        check(out["rc"] == 0 and st(a) == "anchor_pending", "configured, never anchored, seals young: anchor_pending, a green Job", (out["rc"], st(a)))
        time.sleep(2)
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "anchor_overdue", "CONTROL configured, never anchored, seals older than the lag and the grace: anchor_overdue (High), the Job fails", (out["rc"], st(a)))
        q("CREATE TABLE worm_keep AS krateo_audit_worm")
        q("INSERT INTO worm_keep SELECT * FROM krateo_audit_worm")
        q("ALTER TABLE krateo_audit_worm UPDATE Body = 'edited' WHERE row_hash = (SELECT min(row_hash) FROM krateo_audit_worm) SETTINGS mutations_sync = 2")
        check(q("SELECT count() FROM krateo_audit_worm WHERE Body = 'edited'") == "1" and q(f"SELECT countIf(row_hash != {ROWHASH}) FROM krateo_audit_worm") == "1", "CONTROL one row was edited and no longer hashes, before the seal is asked to sign")
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] != 0 and "sign_refused" in txt(p), "CONTROL a chain that does not verify is not endorsed: sign_refused, and the Job fails", (p["rc"], txt(p)[-300:]))
        check(head() is None and ncopies() == 0, "CONTROL nothing was signed, written or copied over the dirty chain")
        check(top() == 3, "CONTROL the seal still happened (a refused signature never blocks sealing)", top())
        q("TRUNCATE TABLE krateo_audit_worm")
        q("INSERT INTO krateo_audit_worm SELECT * FROM worm_keep")
        q("DROP TABLE worm_keep")
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] == 0, "the same chain, clean: the seal pod passes", txt(p)[-400:])
        h = head()
        check(h is not None and h["seq"] == top() and ncopies() == 1 and cps() == f"{top()}:anchor", "exactly one head, the anchor over the newest seal, and one copy of it", (h and h["seq"], cps()))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.signed") == "yes", "verify: ok, signed=yes", (st(a), DIAG[0]))
        anchor_seq = h["seq"]
        sign_one("second head")
        h = head()
        check(cps() == f"{anchor_seq}:anchor {h['seq']}:head" and h["data"]["seq"] == str(h["seq"]), "the next head is one more copy, kind=head, and no second anchor", cps())
        check(q(f"SELECT prev_seq FROM krateo_audit_checkpoint WHERE seal_seq = {h['seq']}") == str(anchor_seq), "the head names the head before it (signed heads form their own chain)")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.head_key_id") == f"{KEY}.v1", "verify: ok, and the line names the key version", (st(a), a.get("krateo.audit.checkpoint.head_key_id")))
        # only seal 5 was signed; the seals below it are attested through the chain, and nothing is owed for them
        check(a.get("krateo.audit.checkpoint.behind") == "0", "no seal is owed below the head")

        # ===== 2. offline verification ======================================================================================
        print("== a signature made by the key service verifies offline ==", flush=True)
        hh = head()
        for tag, seq in (("anchor", anchor_seq), ("head", hh["seq"])):
            (tmp / "pub" / f"m{seq}").write_bytes(subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q",
                                                                  f"SELECT message FROM krateo_audit_checkpoint WHERE seal_seq = {seq} FORMAT RawBLOB"], capture_output=True).stdout)
            sig = q(f"SELECT signature FROM krateo_audit_checkpoint WHERE seal_seq = {seq}")
            check(re.fullmatch(r"vault:v1:[A-Za-z0-9+/=]+", sig) is not None, f"the stored signature of the {tag} is the key service's own string", sig[:40])
            (tmp / "pub" / f"s{seq}.der").write_bytes(base64.b64decode(sig.split(":", 2)[2]))
            ok, o = offline_verify(f"/pub/m{seq}", f"/pub/s{seq}.der", "/pub/k1.pem")
            check(ok, f"the {tag} (seal {seq}): openssl dgst -sha256 -verify says Verified OK with the key service's public key", o)
            data = bytearray((tmp / "pub" / f"m{seq}").read_bytes())
            data[40] ^= 1
            (tmp / "pub" / f"m{seq}.bad").write_bytes(bytes(data))
            ok, o = offline_verify(f"/pub/m{seq}.bad", f"/pub/s{seq}.der", "/pub/k1.pem")
            check(not ok, f"CONTROL the {tag}: one flipped byte of the message does not verify", o)
        msg = (tmp / "pub" / f"m{hh['seq']}").read_text()
        check(msg.startswith("krateo-audit-head/v1\nalg=ecdsa-p256-sha256\nkind=head\nkey_id=audit-checkpoint.v1\nkey_fp=") and msg.endswith("\n")
              and re.search(rf"^seq={hh['seq']}\nwindow_start_ns=-?\d+\nwindow_end_ns=-?\d+\nrow_count=\d+\nsegment_hash=[0-9a-f]{{64}}\nprev_seal_hash=[0-9a-f]{{64}}\nseal_hash=[0-9a-f]{{64}}\nsealed_at_ns=\d+\nsigned_at_ns=\d+\nprev_head_seq={anchor_seq}\nprev_head_sha256=[0-9a-f]{{64}}\n$", msg, re.M),
              "the signed message is the canonical form (lines, order, integer nanoseconds, final newline)", msg)
        check(base64.b64decode(hh["data"]["message_b64"]).decode() == msg, "the key service's record holds that same message")
        fp = hashlib.sha256(base64.b64decode("".join(PEM1.splitlines()[1:-1]))).hexdigest()[:16]
        check(f"key_fp={fp}" in msg, "key_fp is the fingerprint of the DER public key (the key service's PEM, hashed here)", fp)
        snap()

        # ===== 3. a rewrite at or below the head ============================================================================
        print("== a consistent rewrite of rows and seals, at or below the head ==", flush=True)
        h0 = head()
        victim = victim_in(2)
        check(len(victim) == 64, "a row inside seal 2's window to rewrite", victim)
        rewrite(victim, "rewritten by someone with database write access")
        a0 = chain_alone()
        check(st(a0) == "ok", "CONTROL the rewrite is consistent: the chain alone (every hash recomputed) says ok", st(a0))
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_mismatch", "with the signed copies: checkpoint_mismatch, and the Job fails", (out["rc"], st(a)))
        q("TRUNCATE TABLE krateo_audit_checkpoint")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "head_detached", "the copies deleted too: the key service's head still says it: head_detached", (out["rc"], st(a)))
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] != 0 and "head_detached" in txt(p), "the seal pod says head_detached, the Job fails", (p["rc"], txt(p)[-300:]))
        check(head()["version"] == h0["version"] and ncopies() == 1 and ncopies(h0["seq"]) == 1, "nothing was signed: the head did not move, and the only copy is the repair of the head's own", (head()["version"], h0["version"], cps()))
        # the same with sealed_at bumped to now (the first review's attack): the verdict does not read sealed_at
        q("ALTER TABLE krateo_audit_seal UPDATE sealed_at = now64(9) WHERE 1 SETTINGS mutations_sync = 2")
        recent = q("SELECT countIf(sealed_at > now64(9) - INTERVAL 30 SECOND), count() FROM krateo_audit_seal")
        check(recent.split("\t")[0] == recent.split("\t")[-1] and recent.split("\t")[0] != "0", "CONTROL every seal's sealed_at is now", recent)
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) in ("head_detached", "checkpoint_mismatch"), "sealed_at bumped to now on every seal: still a tamper-class status, never ok", (out["rc"], st(a)))
        restore_all()
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL restored: ok", (out["rc"], st(a), DIAG[0]))

        # ===== 4. the copies in the database are optional =====================================================================
        print("== copies: deleted, junk and forged ==", flush=True)
        q("TRUNCATE TABLE krateo_audit_checkpoint")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.copies") == "0", "all copies deleted: the key service's head is enough: ok", (out["rc"], st(a)))
        p = seal_pod(lag="3600")
        check(p["rc"] == 0 and "not sealing" in txt(p) and ncopies() == 1 and head()["seq"] == int(q("SELECT seal_seq FROM krateo_audit_checkpoint")), "the next run repairs the copy of the head from the key service's record", (p["rc"], cps()))
        restore_all()
        junk = [
            "SELECT 2, 'head', '../work/svc/audit-checkpoint.v1', key_fp, signed_at, prev_seq, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT 2, 'head', concat('a', char(9), 'b'), key_fp, signed_at, prev_seq, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT 2, 'head', key_id, key_fp, signed_at, prev_seq, prev_digest, message, 'vault:v1:AAAA' FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT seal_seq, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, message, 'vault:v1:AAAA' FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT 77, 'head', 'zz.v1', key_fp, now64(9) + INTERVAL 3650 DAY, 0, prev_digest, 'garbage', signature FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT 77, 'head', key_id, key_fp, now64(9) + INTERVAL 3650 DAY, 0, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
            "SELECT seal_seq + 1, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, message, signature FROM krateo_audit_checkpoint WHERE seal_seq = {a}",
        ]
        base = ncopies()
        for j in junk:
            q("INSERT INTO krateo_audit_checkpoint " + j.format(a=anchor_seq))
        planted = ncopies() - base
        check(planted >= len(junk), "(setup) junk and forged rows are in the copy table: a path, a tab, a bad signature, a made-up key, a genuine message at another seal", (planted, len(junk)))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and int(a.get("krateo.audit.checkpoint.copies_ignored", "0")) >= planted,
              "junk and forged copies change no status: ok, and they are counted as ignored", (out["rc"], st(a), a.get("krateo.audit.checkpoint.copies_ignored"), DIAG[0]))
        p = seal_pod(lag="3600")
        check(p["rc"] == 0, "the signer does not read the copies to decide anything: it is not wedged by them", txt(p)[-300:])
        restore_all()
        snap()

        # ===== 5. a head that was rolled back, deleted, destroyed ============================================================
        print("== the key service's record: rolled back, soft-deleted, destroyed, deleted for good ==", flush=True)
        sign_one("before the rollback")
        snap()
        h_new = head()
        old = base64.b64decode(h_new["data"]["message_b64"])
        # the previous head's message, from its copy (the record's earlier value)
        rc, o, _ = bao("read", "-format=json", f"secret/data/{HEADP}", f"version={h_new['version'] - 1}")
        older = json.loads(o)["data"]["data"]
        rc, o, e = bao("kv", "put", "-mount=secret", f"-cas={h_new['version']}", HEADP, *(f"{k}={v}" for k, v in older.items()))
        check(rc == 0 and head()["seq"] == int(older["seq"]) < h_new["seq"], "(setup) the record is rolled back one head (an older, valid record, written as the newest version)", (rc, e))
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "head_regression", "rolled back: the verifier says head_regression (a copy that verifies is above the record)", (out["rc"], st(a)))
        # The signer does not extend a rolled-back record: the copy above it verifies, so the record is older than one it held. (Section 10c has every case of it.) The verifier
        # must find the extended record all the same, so that state is built directly.
        hv_, n_ = head()["version"], top()
        p = seal_pod()
        check(p["rc"] != 0 and "head_regression" in txt(p) and head()["version"] == hv_ and top() == n_ + 1, "the signer refuses to extend the rolled-back record (head_regression, the Job fails), and the seal is committed", (p["rc"], head()["version"], hv_, top(), n_, txt(p)[-300:]))
        sign_on("rolled back and then extended")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "head_regression", "rolled back and then extended: still head_regression (a verified copy lies between the head and its predecessor)", (out["rc"], st(a)))
        restore_all()
        h_ok = head()
        # restore the record to the true newest (as the operator does: from the copy)
        newest = q("SELECT max(seal_seq) FROM krateo_audit_checkpoint")
        mb64 = base64.b64encode(subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q", f"SELECT message FROM krateo_audit_checkpoint WHERE seal_seq = {newest} FORMAT RawBLOB"], capture_output=True).stdout).decode()
        sig_ = q(f"SELECT signature FROM krateo_audit_checkpoint WHERE seal_seq = {newest}")
        sh_ = q(f"SELECT seal_hash FROM krateo_audit_seal WHERE seal_seq = {newest}")
        rc, o, e = bao("kv", "put", "-mount=secret", f"-cas={h_ok['version']}", HEADP, f"seq={newest}", f"seal_hash={sh_}", f"key_id={KEY}.v1", "at=0", f"message_b64={mb64}", f"signature={sig_}")
        out, a = verify_pod()
        check(rc == 0 and out["rc"] == 0 and st(a) == "ok", "CONTROL the record restored from the newest copy: ok", (rc, e, out["rc"], st(a)))
        snap()

        def head_gone(label, how, undo=None):
            hv0 = head()
            how()
            check(head() is None or head()["deleted"], f"(setup) {label}", head())
            out, a = verify_pod(grace="1")
            check(out["rc"] != 0 and st(a) == "head_missing", f"{label}: the verifier says head_missing, never `no head yet`", (out["rc"], st(a)))
            time.sleep(1.1)
            insert(1)
            copies0 = ncopies()
            p = seal_pod(grace="1")
            check(p["rc"] != 0 and "head_missing" in txt(p), f"{label}: the seal pod says head_missing, the Job fails", (p["rc"], txt(p)[-300:]))
            h1 = head()
            check((h1 is None or h1["deleted"]) and ncopies() == copies0 and ncopies() > 0, f"{label}: nothing was signed, anchored or copied")
            return hv0

        hv = head_gone("a soft-deleted head (bao kv delete)", lambda: bao("kv", "delete", "-mount=secret", HEADP))
        rc, o, e = bao("kv", "undelete", "-mount=secret", f"-versions={hv['version']}", HEADP)
        p = seal_pod()
        check(rc == 0 and p["rc"] == 0 and head()["seq"] == top(), "CONTROL the version undeleted: signing resumes, one head", (rc, e, p["rc"], txt(p)[-200:]))
        hv = head()
        head_gone("a destroyed head (bao kv destroy)", lambda: bao("kv", "destroy", "-mount=secret", f"-versions={hv['version']}", HEADP))
        head_gone("a head deleted for good (bao kv metadata delete)", lambda: bao("kv", "metadata", "delete", "-mount=secret", HEADP))
        # recovery from the newest copy that verifies: deliberate, from the README
        newest = q("SELECT max(seal_seq) FROM krateo_audit_checkpoint")
        mb64 = base64.b64encode(subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q", f"SELECT message FROM krateo_audit_checkpoint WHERE seal_seq = {newest} ORDER BY signed_at DESC LIMIT 1 FORMAT RawBLOB"], capture_output=True).stdout).decode()
        sig_ = q(f"SELECT signature FROM krateo_audit_checkpoint WHERE seal_seq = {newest} ORDER BY signed_at DESC LIMIT 1")
        sh_ = q(f"SELECT seal_hash FROM krateo_audit_seal WHERE seal_seq = {newest}")
        rc, o, e = bao("kv", "put", "-mount=secret", "-cas=0", HEADP, f"seq={newest}", f"seal_hash={sh_}", f"key_id={KEY}.v1", "at=0", f"message_b64={mb64}", f"signature={sig_}")
        p = seal_pod()
        out, a = verify_pod()
        check(rc == 0 and p["rc"] == 0 and out["rc"] == 0 and st(a) == "ok" and head()["seq"] == top(), "the operator's recovery from the newest copy: the head is back, signing resumes, ok", (rc, e, p["rc"], st(a)))
        # the first anchor must never come back after the record was deleted for good: copies exist, so there is no anchor without them either
        snap()

        # ===== 6. what is owed comes from the key service and window_end, never sealed_at =====================================
        print("== the head falls behind: stale_head from window_end, never from sealed_at ==", flush=True)
        seal_only(2)
        out, a = verify_pod(grace="3600")
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.pending") == "2", "CONTROL two seals above the head inside the grace are pending, not a failure", (out["rc"], st(a), a.get("krateo.audit.checkpoint.pending")))
        time.sleep(62)
        q("ALTER TABLE krateo_audit_seal UPDATE sealed_at = now64(9) WHERE seal_seq > " + str(head()["seq"]) + " SETTINGS mutations_sync = 2")
        check(q("SELECT count() FROM krateo_audit_seal WHERE sealed_at > now64(9) - INTERVAL 30 SECOND") == str(top() - head()["seq"]), "CONTROL the seals above the head have sealed_at now, the others do not")
        out, a = verify_pod(grace="60")
        check(out["rc"] != 0 and st(a) == "stale_head" and a.get("krateo.audit.checkpoint.behind") == "2", "past their window, the lag and the grace, with sealed_at just set to now: stale_head (High), the Job fails", (out["rc"], st(a), a.get("krateo.audit.checkpoint.behind")))
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "the next signing run signs the NEWEST seal only: the two seals below it are attested by the chain", (p["rc"], txt(p)[-200:]))
        check(ncopies(top()) == 1 and ncopies(top() - 1) == 0, "one new head, no per-seal series")
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "ok", "ok again, with nothing owed", (out["rc"], st(a)))
        snap()

        # ===== 7. the key service cannot sign: the seal is never blocked ======================================================
        print("== the key service cannot sign: the seal is never blocked, the verifier reads the service itself ==", flush=True)

        def failing(label, expect_reason, **kw):
            n0 = top()
            time.sleep(1.1)
            insert(2)
            p = seal_pod(**kw)
            check(top() == n0 + 1, f"{label}: the seal is committed", txt(p)[-200:])
            check(p["rc"] == 0, f"{label}: the Job does NOT fail (the seal committed; the verifier says what it sees)", p["rc"])
            check(expect_reason in txt(p), f"{label}: the log names {expect_reason}", txt(p)[-300:])
            return p

        hk = head()
        failing("no key service address", "not_configured", addr="")
        failing("key service unreachable", "unreachable", addr="http://127.0.0.1:9")
        set_token(make_jwt(aud="somewhere-else"))
        failing("a token for another audience", "auth_failed")
        set_token(make_jwt(sub="sa-nosign"))
        p = failing("a role without the sign capability", "policy_denied", role="nosign-role")
        check("transit/sign/" in txt(p), "the preflight names the path that lacks the capability", txt(p)[-300:])
        set_token(make_jwt())
        check(head()["version"] == hk["version"], "none of them wrote the head")
        out, a = verify_pod(grace="1", addr="http://127.0.0.1:9")
        check(out["rc"] == 0 and st(a) == "signer_unavailable" and a.get("krateo.audit.signer.reason") == "unreachable", "the verifier cannot read the key service: signer_unavailable, reason unreachable, Job green", (out["rc"], st(a), a.get("krateo.audit.signer.reason")))
        bao("write", "-f", "transit/keys/edkey", "type=ed25519")
        bao("write", "-f", "transit/keys/expkey", "type=ecdsa-p256", "exportable=true")
        for key, reason in (("edkey", "key_wrong_type"), ("expkey", "key_exportable"), ("nokey", "key_missing")):
            bao("policy", "write", f"p-{key}", "-", inp=f'path "transit/sign/{key}/*" {{ capabilities = ["update"] }}\npath "transit/keys/{key}" {{ capabilities = ["read"] }}\npath "secret/data/{HEADP}" {{ capabilities = ["read", "create", "update"] }}\n')
            bao("write", "auth/kubernetes/role/seal-role", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", "bound_subject=sa-seal", f"token_policies=p-{key}", "token_ttl=5m")
            wipe_work()
            rc, o = run_step(BAO_IMAGE, "keyinfo", {**cp_env(), **bao_env(), "KEY_NAME": key}, [TOK])
            check(rc == 0 and reason in o, f"preflight: {reason} for the key '{key}' (the step does not fail the pod, it records why)", o[-250:])
        bao("write", "auth/kubernetes/role/seal-role", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", "bound_subject=sa-seal", "token_policies=audit-sign", "token_ttl=5m")
        # the verifier with the service paused: a rewrite is still caught from the copies that verify
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "(setup) the head caught up after the outages: one signature over the newest seal, the seals below it attested", (p["rc"], txt(p)[-200:]))
        snap()
        sh_pause = sh("docker", "pause", BAO)
        out, a = verify_pod(grace="1")
        check(out["rc"] == 0 and st(a) == "signer_unavailable", "CONTROL the key service paused: a clean chain is signer_unavailable, a green Job, never ok it cannot know", (out["rc"], st(a)))
        rewrite(victim_in(2), "rewritten while the key service is down")
        out, a = verify_pod(grace="1")
        check(out["rc"] != 0 and st(a) == "checkpoint_mismatch", "the key service paused: the rewrite is still caught from the copies (checkpoint_mismatch)", (out["rc"], st(a)))
        sh("docker", "unpause", BAO)
        restore_all()
        check(verify_pod(grace="1")[1].get("krateo.audit.status") == "ok", "restored, the service back: ok again")

        # ===== 8. crashes: before the write there is no trace, after it the head is complete ===================================
        print("== a stop at any step: no state in between ==", flush=True)
        for stop in ("keyinfo", "seal", "sign", "check"):
            time.sleep(1.1)
            insert(1)
            hv = head()
            c0 = ncopies()
            p = seal_pod(crash=stop)
            check(p["rc"] == 137 and head()["version"] == hv["version"] and ncopies() == c0, f"killed after {stop}: the head and the copies are exactly as they were (no trace)", (p["rc"], head()["version"], hv["version"]))
            p = seal_pod()
            check(p["rc"] == 0 and head()["seq"] == top() and head()["version"] == hv["version"] + 1, f"after a kill after {stop}: the next run signs the newest seal, one head advance, no operator step", (p["rc"], head()["version"], hv["version"], txt(p)[-200:]))
            check(ncopies(top()) == 1, f"after a kill after {stop}: one copy of it")
        time.sleep(1.1)
        insert(1)
        hv = head()
        p = seal_pod(crash="put")
        check(p["rc"] == 137 and head()["version"] == hv["version"] + 1 and head()["seq"] == top() and ncopies(top()) == 0, "killed after the write, before the copy: the head is complete, the copy is not made", (p["rc"],))
        p = seal_pod(lag="3600")
        check(p["rc"] == 0 and ncopies(top()) == 1 and head()["version"] == hv["version"] + 1, "the next run repairs the copy and writes nothing to the key service", (p["rc"], ncopies(top())))
        check(verify_pod()[1].get("krateo.audit.status") == "ok", "verify: ok")
        snap()

        # ===== 9. a wrong pin, many runs, then fixed ==========================================================================
        print("== a wrong pin, N runs, then the pin fixed: it recovers by itself ==", flush=True)
        bao("write", "-f", f"transit/keys/{KEY}/rotate")
        PEM2 = key_pem(2)
        (tmp / "pub" / "k2.pem").write_text(PEM2)
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM1, "")])    # v2 pinned to v1's key: the wrong pin
        time.sleep(1.1)
        insert(1)
        hw = head()
        for n in (1, 2, 3):
            p = seal_pod()
            check(p["rc"] != 0 and "signature_invalid" in txt(p), f"a wrong pin, run {n}: refused (signature_invalid), the Job fails", (p["rc"], txt(p)[-300:]))
            check(not (tmp / "work" / "out" / "sig").exists() and not (tmp / "work" / "sig.der").exists() and "vault:v" not in txt(p), f"a wrong pin, run {n}: the signature that was not written is nowhere", txt(p)[-200:])
        check(head()["version"] == hw["version"] and ncopies(top()) == 0, "nothing was written in any of them: the head did not move, no copy")
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, "")])
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top() and head()["version"] == hw["version"] + 1, "the pin fixed: the next run signs, no operator step", (p["rc"], txt(p)[-300:]))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and a.get("krateo.audit.checkpoint.head_key_id") == f"{KEY}.v2", "verify: ok, the head names v2", (st(a), a.get("krateo.audit.checkpoint.head_key_id")))
        # the same on a first anchor: a wrong pin leaves no half-written anchor; once fixed there is exactly one head
        snap()

        # ===== 10. a key that is not pinned ===================================================================================
        print("== a key version that is not pinned ==", flush=True)
        bao("write", "-f", f"transit/keys/{KEY}/rotate")
        PEM3 = key_pem(3)
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, "")])
        time.sleep(1.1)
        insert(1)
        p = seal_pod()
        check(p["rc"] == 0 and "not pinned" in txt(p), "the head after the rotation is signed with v3 and written, with a note that it is not pinned", (p["rc"], txt(p)[-300:]))
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_key_unpinned", "unpinned: checkpoint_key_unpinned (High), and the Job fails", (out["rc"], st(a)))
        # a MADE-UP key id is not "unpinned": it is invalid (it verifies against nothing the key service holds)
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, "")])
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL with v3 pinned: ok", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM1, "")])
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) in ("checkpoint_key_changed", "checkpoint_invalid"), "a pin that is not the key service's copy of that version fails the Job", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, "2020-01-01T00:00:00Z")])
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_invalid", "a head signed after its key's validUntil is checkpoint_invalid", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, "")])
        bao("write", f"transit/keys/{KEY}/config", "min_decryption_version=3", "min_encryption_version=3")
        bao("write", f"transit/keys/{KEY}/trim", "min_available_version=3")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "after the key service trims v1 and v2, the pinned copies still verify what they signed (the copies of old heads)", (out["rc"], st(a)))
        check(a.get("krateo.audit.checkpoint.head_forks") == "0", "walk: the chain across the key rotations (v1, v2, v3) has no fork", {k: v for k, v in a.items() if "checkpoint." in k})
        snap()

        # ===== 10b. the head walk: every signed head names the one before it =================================================
        print("== the head walk: a head that was left aside is found on every run ==", flush=True)
        NEWF = {"copies_checked", "head_forks", "forks_acknowledged", "forks_ack_unmatched", "head_copies_missing", "left_aside_seq", "left_aside_sha256", "fork_parent_seq"}

        def w(a, k):
            return a.get("krateo.audit.checkpoint." + k)

        def rec(vn):
            rc, o, _ = bao("read", "-format=json", f"secret/data/{HEADP}", f"version={vn}")
            return json.loads(o)["data"]["data"]

        def put_record(data):
            rc, o, e = bao("kv", "put", "-mount=secret", f"-cas={head()['version']}", HEADP, *(f"{k}={v}" for k, v in data.items()))
            return rc == 0

        def dig(data):
            return hashlib.sha256(base64.b64decode(data["message_b64"])).hexdigest()

        def baseline(label):
            """Three heads in a row, A then B then C, each naming the one before; the key service holds C. Returns their records."""
            for x in "ABC":
                sign_one(f"walk {label}: head {x}")
            v = head()["version"]
            return rec(v - 2), rec(v - 1), rec(v)

        def reset(v0data):
            restore_all()
            put_record(v0data)

        # --- a chain with no rollback: ok, nothing found
        dA, dB, dC = baseline("rollback")
        base_rec = rec(head()["version"])
        snap()
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "head_forks") == "0" and w(a, "forks_acknowledged") == "0" and w(a, "left_aside_seq") == "" and w(a, "forks_ack_unmatched") == "0",
              "CONTROL a chain with no rollback: ok, no fork, nothing left aside", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
        # --- the record is rolled back one head: the copy of C is above it
        check(put_record(dB) and head()["seq"] == int(dB["seq"]), "(setup) the record is rolled back to head B", head())
        out, a = verify_pod()
        shaC = dig(dC)
        check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "left_aside_seq") == str(dC["seq"]) and w(a, "left_aside_sha256") == shaC and w(a, "head_forks") == "1",
              "walk: rolled back, no new head yet: head_regression, and the line names the head that was left aside (its seq and digest)", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
        ack = f"{dC['seq']}:{shaC}"
        out, a = verify_pod(acks=ack)
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "forks_acknowledged") == "1" and w(a, "head_forks") == "0",
              "walk: acknowledged while no new head has been signed yet (the copy is above the record): ok, and the line counts the acknowledgement", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
        bad = ("0" if shaC[0] != "0" else "1") + shaC[1:]
        out, a = verify_pod(acks=f"{dC['seq']}:{bad}")
        check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "forks_ack_unmatched") == "1" and "WARN" in out["verify"][1],
              "walk: an acknowledgement with the wrong digest changes nothing: still head_regression, one unmatched, one WARN line", (out["rc"], st(a), w(a, "forks_ack_unmatched")))
        out, a = verify_pod(acks=f"{int(dC['seq']) + 1000}:{shaC}")
        check(out["rc"] != 0 and st(a) == "head_regression", "walk: an acknowledgement with the wrong seq changes nothing", (out["rc"], st(a)))
        # --- then new heads on the rolled-back record: red each time
        for n in (1, 2, 3, 4):
            sign_on(f"walk: new head {n} after the rollback")   # built directly: the seal pod refuses this state
            out, a = verify_pod()
            check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "left_aside_seq") == str(dC["seq"]) and w(a, "left_aside_sha256") == shaC,
                  f"walk: rolled back, then {n} new head{'s' if n > 1 else ''}: head_regression" + (" (still)" if n > 1 else ""), (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
            if n == 4:
                out, a = verify_pod(acks=ack)
                check(out["rc"] == 0 and st(a) == "ok" and w(a, "forks_acknowledged") == "1" and w(a, "head_forks") == "0",
                      "walk: acknowledged after 4 new heads: ok", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
                # fast run, an empty window: the fork is far older than the window, and the run finds it all the same
                n_all = ncopies()
                out, a = verify_pod(mode="fast", window=0, keep=1)
                check(out["rc"] != 0 and st(a) == "head_regression" and int(w(a, "copies_checked")) < n_all,
                      "walk: the FAST run finds a fork older than its window, checking fewer signatures than there are copies", (out["rc"], st(a), w(a, "copies_checked"), n_all))
                out, a = verify_pod(batches=3)
                check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "left_aside_seq") == str(dC["seq"]) and w(a, "left_aside_sha256") == shaC, "walk: the full run in 3 batches finds the same head, with its full digest", (out["rc"], st(a), w(a, "left_aside_sha256")))
                out, a = verify_pod(mode="fast", window=0, keep=1, acks=ack)
                check(out["rc"] == 0 and st(a) == "ok", "walk: the fast run takes the acknowledgement too", (out["rc"], st(a)))
        # --- the key service is away: a fork among verified copies is still head_regression
        out, a = verify_pod(addr="http://127.0.0.1:9")
        check(out["rc"] != 0 and st(a) == "head_regression", "walk: the key service is away and verified copies fork: head_regression, not signer_unavailable", (out["rc"], st(a)))
        reset(base_rec)
        out, a = verify_pod(addr="http://127.0.0.1:9")
        check(out["rc"] == 0 and st(a) == "signer_unavailable", "CONTROL the key service is away and the copies form one chain: signer_unavailable, as before", (out["rc"], st(a)))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL the record and the tables restored: ok", (out["rc"], st(a)))

        # --- the same, with the copy of the middle head missing: heads A, B, C; B's copy is gone; rollback to A; a new head D names A
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = {dB['seq']} SETTINGS mutations_sync = 2")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "head_copies_missing") == "1",
              "walk: a copy missing in the middle of the chain is not red by itself, and the line says one is missing", (out["rc"], st(a), w(a, "head_copies_missing")))
        check(put_record(dA) and head()["seq"] == int(dA["seq"]), "(setup) the record is rolled back to head A, past the head whose copy is gone", head())
        for n, more in ((1, 1), (2, 1), (4, 2)):
            for _ in range(more):
                sign_on("walk: new head after the rollback past the missing copy")   # built directly: the seal pod refuses this state
            out, a = verify_pod()
            check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "left_aside_seq") == str(dC["seq"]) and w(a, "left_aside_sha256") == shaC,
                  f"walk: copy of B missing, rolled back to A, then {n} new head{'s' if n > 1 else ''} naming A: head_regression (C lies between A and the new head)", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
        out, a = verify_pod(acks=ack)
        check(out["rc"] == 0 and st(a) == "ok", "walk: acknowledging the newest left-aside head (C) covers it though the head it names has no copy", (out["rc"], st(a)))
        reset(base_rec)

        # --- two different signed messages for one seal: the newest head's message again, with its signing time one nanosecond later, signed by the key service and stored as a copy
        check(put_record(dC), "(setup) the key service holds the newest head (C) again")
        msgC = base64.b64decode(dC["message_b64"]).decode()
        msgC2 = re.sub(r"(?m)^signed_at_ns=(\d+)$", lambda m_: f"signed_at_ns={int(m_.group(1)) + 1}", msgC)
        verC = int(re.search(r"(?m)^key_id=.*\.v(\d+)$", msgC).group(1))
        rc_, sig2, e_ = bao("write", "-field=signature", f"transit/sign/{KEY}/sha2-256", "input=" + base64.b64encode(msgC2.encode()).decode(), "marshaling_algorithm=asn1", f"key_version={verC}")
        sig2 = sig2.strip()
        before = ncopies()
        if rc_ == 0:
            q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, unhex('" + msgC2.encode().hex() + "'), '" + sig2 + "' "
              f"FROM krateo_audit_checkpoint WHERE seal_seq = {dC['seq']} LIMIT 1")
        check(rc_ == 0 and ncopies() == before + 1, "(setup) a second message for the newest seal is signed by the key service and stored as a copy", (rc_, e_, before, ncopies()))
        out, a = verify_pod()
        shaC2 = hashlib.sha256(msgC2.encode()).hexdigest()
        check(out["rc"] != 0 and st(a) == "head_regression" and w(a, "left_aside_seq") == str(dC["seq"]) and w(a, "left_aside_sha256") == shaC2,
              "walk: the same newest seal signed again (a second message for one seal): head_regression, naming the message that is not the record's", (out["rc"], st(a), {k: w(a, k) for k in NEWF}))
        reset(base_rec)

        # --- forged copies: they take part in nothing, are counted, and a fast run does not check more than its limit silently
        for_row = q("SELECT max(seal_seq) FROM krateo_audit_checkpoint")
        n0 = ncopies()
        r_ = q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq, kind, key_id, key_fp, signed_at + toIntervalSecond(n), prev_seq, prev_digest, concat(message, toString(n)), signature "
               f"FROM krateo_audit_checkpoint ARRAY JOIN range(1, 101) AS n WHERE seal_seq = {for_row}")
        check(ncopies() == n0 + 100, "(setup) 100 forged copies of the newest head, each naming the same predecessor, are in the copy table", (r_, n0, ncopies()))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and int(w(a, "head_forks")) == 0 and int(a.get("krateo.audit.checkpoint.copies_ignored", "0")) >= 100,
              "walk: 100 forged copies naming the same predecessor are ignored and counted (full run): ok", (out["rc"], st(a), a.get("krateo.audit.checkpoint.copies_ignored")))
        out, a = verify_pod(mode="fast", window=0, keep=1)
        check(out["rc"] == 0 and st(a) == "ok" and int(a.get("krateo.audit.checkpoint.copies_ignored", "0")) >= 100 and int(w(a, "copies_checked")) >= 100,
              "walk: the same in the fast run: the forged candidates are checked, ignored and counted: ok", (out["rc"], st(a), a.get("krateo.audit.checkpoint.copies_ignored"), w(a, "copies_checked")))
        out, a = verify_pod(mode="fast", window=0, keep=1, limit=50)
        check(out["rc"] != 0 and st(a) == "checkpoint_copies_over_limit", "walk: more candidates than the limit is a status, never a silent cut: checkpoint_copies_over_limit", (out["rc"], st(a)))
        reset(base_rec)
        out, a = verify_pod(mode="fast", window=0, keep=1)
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "copies_checked") == "1", "CONTROL a chain with no fork, fast, empty window: only the newest copy is checked", (out["rc"], st(a), w(a, "copies_checked")))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and int(w(a, "copies_checked")) == ncopies(), "CONTROL a full run checks every copy", (out["rc"], st(a), w(a, "copies_checked"), ncopies()))
        # --- batches: the same verdict and the same counts in 5 batches as in one, and the messages of a batch are gone when the next begins
        out5, a5 = verify_pod(batches=5)
        keep = ("krateo.audit.status", "krateo.audit.checkpoint.copies", "krateo.audit.checkpoint.copies_ignored", "krateo.audit.checkpoint.copies_checked", "krateo.audit.checkpoint.head_forks")
        check(out5["rc"] == 0 and all(a5.get(k) == a.get(k) for k in keep) and not (tmp / "work" / "chk.tsv").exists(),
              "walk: a full run in 5 batches says what one batch says, and no message is left on the volume", ({k: (a5.get(k), a.get(k)) for k in keep}, (tmp / "work" / "chk.tsv").exists()))
        meta_b = (tmp / "work" / "meta.tsv").stat().st_size + (tmp / "work" / "sig.tsv").stat().st_size
        check(meta_b <= 200 * ncopies() + 2000, "walk: what stays on the volume per copy is short (meta and sig lines, under 200 bytes a copy)", (meta_b, ncopies()))
        # --- a volume that is too small for the run: a status that says so, never "no space left" in a step
        def small_work(size):
            """A work directory on its own small file system (a tmpfs mounted on the host, shared by the steps as the pod's volume is); None where the host cannot mount one."""
            d = tmp / f"small{size}"
            d.mkdir(exist_ok=True)
            r = sh("sudo", "-n", "mount", "-t", "tmpfs", "-o", f"size={size},mode=1777", "tmpfs", str(d), check=False)
            return d.name if r.returncode == 0 else None

        for size, want_full, label in ((12288, True, "a work volume too small for the copies (12 KiB): checkpoint_work_volume_full, said before anything is read, no step runs out of space"),
                                       (4194304, False, "CONTROL a small volume that is big enough (4 MiB, 4 batches): ok")):
            sw = small_work(size)
            if sw is None:
                print(f"SKIP  {label}: the host cannot mount a small file system (sudo mount)", flush=True)
                continue
            try:
                out, a = verify_pod(vol=sw, batches=4)
                alltxt = txt(out).lower()
                if want_full:
                    check(out["rc"] != 0 and st(a) == "checkpoint_work_volume_full" and "no space left" not in alltxt and "write error" not in alltxt and "can't open" not in alltxt, "walk: " + label, (out["rc"], st(a), alltxt[-300:]))
                else:
                    check(out["rc"] == 0 and st(a) == "ok" and int(w(a, "copies_checked")) == ncopies(), "walk: " + label, (out["rc"], st(a), w(a, "copies_checked"), alltxt[-200:]))
            finally:
                sh("sudo", "-n", "umount", str(tmp / sw), check=False)
        snap()

        # ===== 10c. the seal pod and a record that is older than a copy that verifies =========================================
        print("== the seal pod signs nothing while a verified copy is above the record ==", flush=True)
        dA, dB, dC = baseline("signer")
        snap()
        shaB, shaC = dig(dB), dig(dC)

        def no_signature_left(p):
            """The signature that was not written: not on the volume, not in the log (the copy step prints a signature only with a new copy)."""
            left = [f for f in ("out/sig", "sig.der", "s.der", "head.json", "above.tsv") if (tmp / "work" / f).exists()]
            return not left and "vault:v" not in txt(p), left

        def refused(label, **kw):
            time.sleep(1.1)
            insert(1)
            v0, n0, c0 = head()["version"], top(), ncopies()
            p = seal_pod(**kw)
            clean, left = no_signature_left(p)
            check(p["rc"] != 0 and '"krateo.audit.status":"head_regression"' in p["finish"][1] and head()["version"] == v0 and ncopies() == c0,
                  f"signer: {label}: head_regression, the Job fails, no head and no copy is written", (p["rc"], head()["version"], v0, ncopies(), c0, txt(p)[-400:]))
            check(top() == n0 + 1, f"signer: {label}: the seal is committed all the same", (top(), n0))
            check(clean, f"signer: {label}: the signature that was not written is nowhere", left)
            return p

        def signs(label, warn=None, **kw):
            time.sleep(1.1)
            insert(1)
            v0 = head()["version"]
            p = seal_pod(**kw)
            line = [json.loads(x)["attributes"] for x in p["seal"][1].splitlines() if '"head_copies_over_limit"' in x]
            got = (line[0].get("krateo.audit.checkpoint.copies_above"), line[0].get("krateo.audit.checkpoint.copies_above_checked")) if line else None
            check(p["rc"] == 0 and head()["seq"] == top() and head()["version"] == v0 + 1 and ncopies(top()) == 1, f"signer: {label}: the newest seal is signed", (p["rc"], head(), top(), txt(p)[-400:]))
            check(got == warn, f"signer: {label}: " + (f"one warning line with the counts {warn}" if warn else "no warning about copies above the head"), got)
            return p

        def false_rows(n, above):
            """n rows above every seal, in the form the sealer writes, whose signature is a real one of another message."""
            c0 = ncopies()
            r = q("INSERT INTO krateo_audit_checkpoint SELECT s, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, "
                  "replaceOne(message, concat(char(10), 'seq=', toString(seal_seq), char(10)), concat(char(10), 'seq=', toString(s), char(10))), signature "
                  f"FROM (SELECT *, {above} + n AS s FROM krateo_audit_checkpoint ARRAY JOIN range(1, {n + 1}) AS n WHERE seal_seq = {dC['seq']} LIMIT {n})")
            check(ncopies() == c0 + n, f"(setup) {n} false copies above the head", (r, c0, ncopies()))

        # rolled back by one head, by several, with seal runs in between that signed nothing
        put_record(dB)
        refused("the record is one head back")
        refused("the same, the next run")
        base = dC
        reset(base)
        put_record(dA)
        refused("the record is two heads back")
        reset(base)
        put_record(dA)
        seal_only(2)
        refused("two heads back, with two unsigned seals since")
        # the operator compares the newest copy with the seal, with the query of the README as it is printed there, and writes the copy back
        rq = readme_query()
        check(bool(rq), "the README holds the query")
        got = [l.split("\t") for l in q(rq).splitlines()] if rq else []
        check(bool(got) and got[0][1] == str(dC["seq"]) and got[0][5] == dC["seal_hash"] and got[0][6] == "1",
              "the README's query puts the newest copy first, with its seal_hash (not the prev_seal_hash), and compares it with the seal", (got[:2], dC["seq"], dC["seal_hash"]))
        put_record(dC)
        signs("CONTROL the newest copy written back")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "signer: written back and signed on: the verifier says ok", (out["rc"], st(a)))
        # the copy of the head in between is gone: the newest one is enough
        reset(base)
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = {dC['seq']} SETTINGS mutations_sync = 2")
        put_record(dA)
        refused("two heads back, only the copy of the middle one is left")

        # acknowledged: the entry covers its head and the heads it names, nothing else
        reset(base)
        put_record(dA)
        refused("the middle head acknowledged, the newest one not", acks=f"{dB['seq']}:{shaB}")
        bad = ("0" if shaC[0] != "0" else "1") + shaC[1:]
        refused("an acknowledgement with a wrong digest", acks=f"{dC['seq']}:{bad}")
        refused("an acknowledgement with a wrong number", acks=f"{int(dC['seq']) + 1000}:{shaC}")
        signs("the newest head acknowledged (it covers the head it names)", acks=f"{dC['seq']}:{shaC}")
        out, a = verify_pod(acks=f"{dC['seq']}:{shaC}")
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "forks_acknowledged") == "1", "signer: acknowledged and signed on: the verifier says ok", (out["rc"], st(a)))

        # false rows: they block nothing, below and above the limit, and below it they hide nothing
        reset(base)
        false_rows(100, 100000)
        signs("100 false copies above the head")
        reset(base)
        false_rows(300, 100000)
        signs("300 false copies above the head", warn=("300", "200"))
        reset(base)
        false_rows(100, 100000)
        put_record(dB)
        refused("the record one head back, with 100 false copies above the real one")
        reset(base)
        # the genuine message once more under a false signature: the genuine row is still the one that counts
        q(f"INSERT INTO krateo_audit_checkpoint SELECT seal_seq, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, message, concat(signature, 'AAAA') FROM krateo_audit_checkpoint WHERE seal_seq = {dC['seq']}")
        put_record(dB)
        refused("the record one head back, the newest message stored a second time under a false signature")
        reset(base)
        q(f"INSERT INTO krateo_audit_checkpoint SELECT seal_seq + 100000, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, concat(message, repeat('x', 5000)), signature FROM krateo_audit_checkpoint WHERE seal_seq = {dC['seq']}")
        signs("a row longer than any message")

        # the races
        reset(base)
        q(f"ALTER TABLE krateo_audit_checkpoint DELETE WHERE seal_seq = {dC['seq']} SETTINGS mutations_sync = 2")
        signs("the head is written, its copy is not there yet")
        reset(base)
        (tmp / "work2").mkdir(exist_ok=True)
        (tmp / "work2").chmod(0o777)
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /t/work2/* /t/work2/.[!.]*", check=False)
        cpe, env = cp_env(), {**cp_env(), **bao_env()}
        run_step(BAO_IMAGE, "keyinfo", env, [TOK], work="work2")       # the second pod has read the head
        signs("the first of two pods")                                 # the first pod writes a newer head and its copy
        time.sleep(1.1)
        insert(1)
        v0, c0, race = head()["version"], ncopies(), []
        for name, image, e, m in (("seal", CH_IMAGE, {**cpe, **ch_env(), "LAG_SECONDS": "0"}, []), ("sign", BAO_IMAGE, env, [TOK]), ("check", SSL_IMAGE, cpe, [KEYS]),
                                  ("put", BAO_IMAGE, env, [TOK]), ("copy", CH_IMAGE, {**cpe, **ch_env()}, []), ("finish", CH_IMAGE, {**cpe, **ch_env()}, [])):
            race.append((name, *run_step(image, name, e, m, network=(name != "check"), work="work2")))
        alltxt = "\n".join(x[2] for x in race)
        check("is above the signed head and verifies" in race[2][2], "(setup) the second pod, with the head it read before, sees the first pod's copy above it", race[2])
        check(race[-1][1] == 0 and "head_race" in alltxt and "head_regression" not in alltxt and head()["version"] == v0 and ncopies() == c0,
              "signer: a copy above the head that was read, and the head has caught up since: head_race, a warning, nothing written", (race[-1], head()["version"], v0, alltxt[-400:]))
        signs("the run after the race")

        # the write of the head fails: nothing is left that could stop the next run
        reset(base)
        time.sleep(1.1)
        insert(1)
        v0, c0 = head()["version"], ncopies()
        p = seal_pod(put_addr="http://127.0.0.1:9")
        clean, left = no_signature_left(p)
        check(p["rc"] == 0 and "unreachable" in txt(p) and head()["version"] == v0 and ncopies() == c0 and clean, "signer: the write of the head fails: a warning, no head, no copy, no signature left", (p["rc"], left, txt(p)[-300:]))
        signs("the run after a failed write")
        # a verified copy above the head, and the key service gone before the second read: nothing is concluded, nothing written
        reset(base)
        put_record(dB)
        time.sleep(1.1)
        insert(1)
        v0 = head()["version"]
        p = seal_pod(put_addr="http://127.0.0.1:9")
        check(p["rc"] == 0 and "unreachable" in txt(p) and "head_regression" not in txt(p) and head()["version"] == v0, "signer: the head cannot be read a second time: unreachable (a warning), nothing written", (p["rc"], txt(p)[-300:]))
        reset(base)
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL the record and the tables restored: ok", (out["rc"], st(a)))
        snap()

        # ===== 11. two pods racing ==============================================================================================
        print("== two seal pods race ==", flush=True)
        for d in ("work", "work2"):
            (tmp / d).mkdir(exist_ok=True)
            (tmp / d).chmod(0o777)
        wipe_work()
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /t/work2/* /t/work2/.[!.]*", check=False)
        time.sleep(1.1)
        insert(1)
        cpe, env = cp_env(grace="1"), {**cp_env(grace="1"), **bao_env()}
        run_step(BAO_IMAGE, "keyinfo", env, [TOK], work="work")
        run_step(CH_IMAGE, "seal", {**cpe, **ch_env(), "LAG_SECONDS": "0"}, work="work")
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "cp -a /t/work/. /t/work2/", check=False)   # the second pod read the same head
        newest, hr = top(), head()
        for wdir in ("work", "work2"):
            run_step(BAO_IMAGE, "sign", env, [TOK], work=wdir)
            run_step(SSL_IMAGE, "check", cpe, [KEYS], network=False, work=wdir)
        pA = run_step(BAO_IMAGE, "put", env, [TOK], work="work")
        pB = run_step(BAO_IMAGE, "put", env, [TOK], work="work2")
        check("is now seal" in pA[1] and "head_race" not in pA[1], "the first pod writes the head", pA[1][-300:])
        check("head_race" in pB[1] and "is now seal" not in pB[1], "the second pod, with the version it read, loses the check-and-set and writes nothing", pB[1][-300:])
        for wdir in ("work", "work2"):
            run_step(CH_IMAGE, "copy", {**cpe, **ch_env()}, work=wdir)
        fA = run_step(CH_IMAGE, "finish", {**cpe, **ch_env()}, work="work")
        fB = run_step(CH_IMAGE, "finish", {**cpe, **ch_env()}, work="work2")
        check(ncopies(newest) == 1 and head()["seq"] == newest and head()["version"] == hr["version"] + 1, "exactly one head advance and one copy for the seal both pods tried to sign", (ncopies(newest), head()["version"], hr["version"]))
        check(fA[0] == 0 and fB[0] == 0 and "head_race" in fB[1], "the winner's Job and the loser's both pass: a lost race is not tampering (a warning line)", (fA[0], fB[0], fB[1][-200:]))
        check(verify_pod()[1].get("krateo.audit.status") == "ok", "verify: ok")
        snap()

        # ===== 12. the store goes away ==========================================================================================
        print("== the store unreachable, at the first query and in the middle of a run ==", flush=True)
        for n_ok, label in ((0, "from the first query"), (2, "after two queries")):
            time.sleep(1.1)
            insert(1)
            p = seal_pod(fail_ch_after=n_ok)
            o = txt(p)
            check(p["rc"] != 0 and '"krateo.audit.status":"store_unreachable"' in o and '"service.name":"krateo-audit-sealer"' in o, f"the seal step, the database gone {label}: its own status store_unreachable, a failing Job", (p["rc"], o[-300:]))
            check("tampered" not in o and "head_detached" not in o and "signer_unavailable" not in o, f"the seal step, the database gone {label}: not a tamper-class status and not the key service")
            out, a = verify_pod(fail_ch_after=n_ok)
            o = out["verify"][1]
            check(out["rc"] != 0 and '"krateo.audit.status":"store_unreachable"' in o and '"service.name":"krateo-audit-verifier"' in o, f"the verifier, the database gone {label}: store_unreachable", (out["rc"], o[-300:]))
            wipe_work()
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "CONTROL the store back: the same seal is signed, nothing was lost", (p["rc"], txt(p)[-200:]))
        # the copy step: the key service's head is written, the database goes away before the copy: the next run repairs it
        time.sleep(1.1)
        insert(1)
        wipe_work()
        cpe = cp_env()
        env = {**cpe, **bao_env()}
        for name, image, e, m, net in (("keyinfo", BAO_IMAGE, env, [TOK], True), ("seal", CH_IMAGE, {**cpe, **ch_env(), "LAG_SECONDS": "0"}, [], True), ("sign", BAO_IMAGE, env, [TOK], True),
                                       ("check", SSL_IMAGE, cpe, [KEYS], False), ("put", BAO_IMAGE, env, [TOK], True)):
            run_step(image, name, e, m, network=net)
        rc, o = run_step(CH_IMAGE, "copy", {**cpe, **ch_env(), "FAIL_AFTER": "0"}, [FAKECH])
        check(rc != 0 and '"krateo.audit.status":"store_unreachable"' in o and ncopies(top()) == 0 and head()["seq"] == top(), "the copy step, the database gone: store_unreachable; the head is written, the copy is not", (rc, o[-300:]))
        p = seal_pod(lag="3600")
        check(p["rc"] == 0 and ncopies(top()) == 1, "the next run repairs the copy", (p["rc"], ncopies(top())))
        snap()

        # ===== 13. the first anchor, interrupted and retried ==================================================================
        print("== the first anchor, interrupted and retried: exactly one head ==", flush=True)
        bao("kv", "metadata", "delete", "-mount=secret", HEADP)
        q("TRUNCATE TABLE krateo_audit_checkpoint")        # a fresh path with no copies: the install/upgrade case again
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM1, "")])    # a wrong pin for v3, the current key
        for n in (1, 2):
            time.sleep(1.1)
            p = seal_pod()
            check(p["rc"] != 0 and "signature_invalid" in txt(p) and head() is None and ncopies() == 0, f"first anchor, wrong pin, run {n}: nothing written anywhere (no half-written anchor)", (p["rc"], txt(p)[-200:]))
        out, a = verify_pod(grace="3600")
        check(out["rc"] != 0 and st(a) == "checkpoint_key_changed", "the verifier sees the wrong pin at once (it differs from the key service's copy): checkpoint_key_changed", (out["rc"], st(a)))
        write_keys([(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, "")])
        out, a = verify_pod(grace="3600")
        check(out["rc"] == 0 and st(a) == "anchor_pending", "the pin fixed: anchor_pending, a green Job, while the anchor has not been written", (out["rc"], st(a)))
        p = seal_pod(crash="sign")
        check(p["rc"] == 137 and head() is None and ncopies() == 0, "killed after signing the anchor: no trace", p["rc"])
        p = seal_pod()
        check(p["rc"] == 0 and cps() == f"{top()}:anchor" and head()["version"] == 1, "the pin fixed, the retry: exactly one head, one anchor, version 1", (p["rc"], cps(), head()))
        p = seal_pod(lag="3600")
        check(p["rc"] == 0 and head()["version"] == 1 and cps() == f"{top()}:anchor", "another run writes no second anchor", (p["rc"], cps()))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "verify: ok", (out["rc"], st(a)))
        snap()

        # ===== 13b. a copy signed with a key version made after the record's ==================================================
        print("== a copy signed with a newer key version than the record ==", flush=True)
        sign_one("key versions: a head with the version in use")
        rec_old = head()["data"]
        bao("write", "-f", f"transit/keys/{KEY}/rotate")
        PEM4 = key_pem(4)
        pins = [(f"{KEY}.v1", PEM1, ""), (f"{KEY}.v2", PEM2, ""), (f"{KEY}.v3", PEM3, ""), (f"{KEY}.v4", PEM4, "")]
        write_keys(pins)
        sign_one("key versions: a head with the new version")
        rec_new = head()["data"]
        snap()
        check(rec_old["key_id"] == f"{KEY}.v3" and rec_new["key_id"] == f"{KEY}.v4", "(setup) the head before was signed with v3, the newest with v4", (rec_old["key_id"], rec_new["key_id"]))
        put_record(rec_old)
        time.sleep(1.1)
        insert(1)
        v0 = head()["version"]
        p = seal_pod()
        check(p["rc"] != 0 and "head_regression" in txt(p) and head()["version"] == v0, "signer: the copy above the record is signed with a newer pinned key: head_regression", (p["rc"], txt(p)[-300:]))
        write_keys(pins[:3] + [(f"{KEY}.v4", PEM4, "2020-01-01T00:00:00Z")])
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] == 0 and head()["version"] == v0 + 1, "signer: a copy signed after its key's validUntil does not verify, so it blocks nothing", (p["rc"], txt(p)[-300:]))
        write_keys(pins)
        reset(rec_new)
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "CONTROL the record, the tables and the pins restored: ok", (out["rc"], st(a)))
        snap()

        # ===== 13c. a key with a new NAME in the middle of the chain ==========================================================
        print("== the key's name changes: older heads name the old key, newer ones the new key ==", flush=True)
        KEYB = KEY + "-b"
        bao("write", "-f", f"transit/keys/{KEYB}", "type=ecdsa-p256", "exportable=false", "allow_plaintext_backup=false")
        for pol, sign_ in (("audit-sign", True), ("audit-read", False)):
            body = "".join(f'path "transit/keys/{k}" {{ capabilities = ["read"] }}\n' for k in (KEY, KEYB))
            body += f'path "secret/data/{HEADP}" {{ capabilities = {json.dumps(["read", "create", "update"] if sign_ else ["read"])} }}\n'
            if sign_:
                body += "".join(f'path "transit/sign/{k}/*" {{ capabilities = ["update"] }}\n' for k in (KEY, KEYB))
            rc, o, e = bao("policy", "write", pol, "-", inp=body)
            check(rc == 0, f"(setup) the policy {pol} covers both keys", e)
        PEMB = json.loads(bao("read", "-format=json", f"transit/export/public-key/{KEYB}/1")[1])["data"]["keys"]["1"]
        both = pins + [(f"{KEYB}.v1", PEMB, "")]
        old_top = head()["seq"]
        KEY_IN_USE[0] = KEYB
        write_keys(both)
        sign_one("key names: the first head with the new key")
        recB = head()["data"]
        check(recB["key_id"] == f"{KEYB}.v1" and rec_new["key_id"] == f"{KEY}.v4", "(setup) the head before names the old key (v4), this one the new key (v1)", (rec_new["key_id"], recB["key_id"]))
        for md in (None, "fast"):
            out, a = verify_pod(mode=md)
            check(out["rc"] == 0 and st(a) == "ok" and w(a, "head_key_id") == f"{KEYB}.v1" and w(a, "head_forks") == "0" and w(a, "head_copies_missing") == "0",
                  f"both keys pinned: ok, the walk passes from the new key's head to the old key's ({md or 'full'})", (out["rc"], st(a), {k: v for k, v in a.items() if "checkpoint." in k}))
        sign_one("key names: a second head with the new key")
        recB2 = head()["data"]
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok" and w(a, "head_forks") == "0", "a head after it: ok", (out["rc"], st(a)))
        snap()
        write_keys(pins)
        for md in (None, "fast"):
            out, a = verify_pod(mode=md)
            check(out["rc"] != 0 and st(a) == "checkpoint_key_unpinned", f"the new key not pinned: checkpoint_key_unpinned, the Job fails ({md or 'full'})", (out["rc"], st(a)))
        KEY_IN_USE[0] = KEY
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "checkpoint_invalid", "the new key neither pinned nor the one in use: checkpoint_invalid, the Job fails", (out["rc"], st(a)))
        KEY_IN_USE[0] = KEYB
        write_keys(pins + [(f"{KEYB}.v1", PEM4, "")])
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) in ("checkpoint_key_changed", "checkpoint_invalid"), "the new key pinned with the old key's PEM: the Job fails", (out["rc"], st(a)))
        write_keys(both)
        check(put_record(rec_new) and head()["seq"] == old_top, "(setup) the record is put back to the last head of the old key", head())
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) == "head_regression", "verify: the new key's heads above the record are found: head_regression", (out["rc"], st(a)))
        time.sleep(1.1)
        insert(1)
        v0 = head()["version"]
        p = seal_pod()
        check(p["rc"] != 0 and "head_regression" in txt(p) and head()["version"] == v0, "signer: nothing is signed over it: head_regression", (p["rc"], txt(p)[-300:]))

        # --- the README's own way back, with its own query, on this state: the record deleted softly, and rows that do not verify above the newest real copy
        print("== the recovery as the README describes it ==", flush=True)
        q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq + 7, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, replaceOne(message, concat(char(10), 'seq=', toString(seal_seq)), concat(char(10), 'seq=', toString(seal_seq + 7))), signature FROM krateo_audit_checkpoint WHERE seal_seq = " + recB2["seq"])
        q("INSERT INTO krateo_audit_checkpoint SELECT seal_seq + 5, kind, key_id, key_fp, signed_at, prev_seq, prev_digest, message, 'vault:v1:AAAA' FROM krateo_audit_checkpoint WHERE seal_seq = " + recB2["seq"])
        bao("kv", "delete", "-mount=secret", HEADP)
        check(head()["deleted"], "(setup) the record is deleted softly", head())
        sql = readme_query()
        check(bool(sql), "the README holds the query")
        found = None
        pem_by_id = {k: p_ for k, p_, _ in both}
        rows_ = [l.split("\t") for l in q(sql).splitlines()] if sql else []
        check(len(rows_) >= 4 and all(len(x) == 7 for x in rows_), "the README's query answers", (rows_ or ["nothing"])[:2])
        for copy_id, seq_, kid_, kfp_, at_, sh_c, same_ in rows_:
            for col, name_ in (("message", "message.txt"), ("signature", "signature.txt")):
                raw = subprocess.run(["docker", "exec", CH, "clickhouse-client", "--user", "e2e", "--password", CHPW, "-q",
                                      f"SELECT {col} FROM krateo_audit_checkpoint WHERE lower(hex(SHA256(concat(message, signature)))) = '{copy_id}' LIMIT 1 FORMAT RawBLOB"], capture_output=True, stdin=subprocess.DEVNULL).stdout
                (tmp / "pub" / name_).write_bytes(raw)
            (tmp / "pub" / "sig.der").write_bytes(base64.b64decode((tmp / "pub" / "signature.txt").read_text().split(":", 2)[2]))
            if kid_ not in pem_by_id:
                continue
            (tmp / "pub" / "pub.pem").write_text(pem_by_id[kid_])
            good, _ = offline_verify("/pub/message.txt", "/pub/sig.der", "/pub/pub.pem")
            if good and same_ == "1":
                found = (copy_id, seq_, kid_, kfp_, at_, sh_c)
                break
        check(found is not None and found[1] == recB2["seq"] and rows_[0][1] != recB2["seq"], "the newest copy that verifies and is the seal is the last real head, not the highest number", (found, rows_[:3]))
        meta = json.loads(bao("kv", "metadata", "get", "-format=json", "-mount=secret", HEADP)[1])["data"]
        rc, o, e = bao("kv", "put", "-mount=secret", f"-cas={meta['current_version']}", HEADP, f"seq={found[1]}", f"seal_hash={found[5]}", f"key_id={found[2]}", f"at={found[4]}",
                       "message_b64=" + base64.b64encode((tmp / "pub" / "message.txt").read_bytes()).decode(), "signature=" + (tmp / "pub" / "signature.txt").read_text())
        check(rc == 0 and head()["data"] == recB2, "written back with the version from the metadata: the record is what it was", (rc, e))
        out, a = verify_pod()
        check(st(a) in ("ok", "stale_head"), "verify after it: ok or stale_head", (out["rc"], st(a)))
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "the next run signs the newest seal", (p["rc"], txt(p)[-300:]))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "verify: ok", (out["rc"], st(a)))
        # --- the README's comparison of a copy with its log line, on a real line whose signature holds a "/" (written "\\/" in the line)
        print("== the copy and its log line, compared as the README describes it ==", flush=True)
        for _ in range(20):   # about three signatures in four hold one
            p = sign_one("a head for the log line")
            rec_line = head()["data"]
            if "/" in rec_line["signature"]:
                break
        # BEGIN line comparison
        lines = [x for x in p["copy"][1].splitlines() if '"krateo.audit.checkpoint.signature"' in x]
        check("/" in rec_line["signature"] and len(lines) == 1, "(setup) one log line, its signature holds a slash", (rec_line["signature"], lines))
        line = lines[0] if lines else "{}"
        check(rec_line["signature"] not in line and rec_line["signature"].replace("/", "\\/") in line and json.loads(line)["attributes"]["krateo.audit.checkpoint.signature"] == rec_line["signature"],
              "CONTROL the raw line does not hold the signature as it is, the decoded one does", line[-300:])
        cid = q(f"SELECT lower(hex(SHA256(concat(message, signature)))) FROM krateo_audit_checkpoint WHERE seal_seq = {rec_line['seq']} AND signature = '{rec_line['signature']}'")
        lq = readme_line_query(cid)
        check(bool(lq) and len(cid) == 64, "the README holds the query for the log line", cid)
        q("DROP TABLE IF EXISTS otel_logs")
        q("CREATE TABLE otel_logs (Timestamp DateTime64(9), ServiceName LowCardinality(String), Body String, ScopeName String, ResourceAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")

        def compared(*bodies, ns="obs", scope="", more="", ahead=0):
            """The README's query over these lines: its rows, as (line_seq, line_signature, line_is_the_copy). ns, scope, more, ahead: the columns the conditions read."""
            q("TRUNCATE TABLE otel_logs")
            for b in bodies:
                esc = b.replace("\\", "\\\\").replace("'", "\\'")
                q(f"INSERT INTO otel_logs VALUES (now64(9) + toIntervalSecond({ahead}), 'krateo-audit-worm', '{esc}', '{scope}', map('k8s.namespace.name', '{ns}'{more}))")
            check(q("SELECT count() FROM otel_logs") == str(len(bodies)), f"(setup) {len(bodies)} lines are stored", q("SELECT Body FROM otel_logs"))
            return [(r[1], r[4], r[5]) if len(r) == 6 else tuple(r) for r in (l.split("\t") for l in q(lq).splitlines())]

        def changed(field):
            """The line with one character of this value changed."""
            old = json.loads(line)["attributes"][field].replace("/", "\\/")
            i = max(n for n in range(1, len(old)) if old[n].isalnum() and old[n - 1] != "\\")
            new = old[:i] + ("A" if old[i] != "A" else "B") + old[i + 1:]
            check(line.count(old) == 1 and len(new) == len(old), f"(setup) one character of {field} is changed", (old, new))
            return line.replace(old, new)

        good = (str(rec_line["seq"]), rec_line["signature"], "1")
        check(compared(line) == [good], "the real line: one row, the signature decoded, line_is_the_copy = 1", compared(line))
        for field in ("krateo.audit.checkpoint.signature", "krateo.audit.checkpoint.key_fp", "krateo.audit.checkpoint.key_id"):
            r_ = compared(changed(field))
            check(len(r_) == 1 and r_[0][2] == "0", f"CONTROL one character of {field} changed: line_is_the_copy = 0", r_)
        r_ = compared(line, changed("krateo.audit.checkpoint.signature"))
        check(sorted(x[2] for x in r_) == ["0", "1"], "two different lines for one seal: both are shown, one 1 and one 0", r_)
        check(compared() == [], "no line: no row", compared())
        for what, how in (("namespace", {"ns": "other"}), ("scope", {"scope": "request"}),
                          ("mark", {"more": ", 'krateo.identity.unverified', 'true'"}), ("time", {"ahead": 3600})):
            r_ = compared(line, **how)
            check(r_ == [], f"the condition on the {what} is needed: no row", r_)
        q("DROP TABLE otel_logs")
        # END line comparison
        snap()   # the suite goes on with the new key

        # ===== 14. the chain, rewritten ABOVE the head: signed as it stands (the stated residual), and never below ==================
        print("== a rewrite above the head is signed as it stands; nothing at or below it ==", flush=True)
        seal_only(1)
        s_hi = top()
        rewrite(victim_in(s_hi), "rewritten above the head, before it was signed")
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "the stated residual: a rewrite above the head is signed as it stands", (p["rc"], txt(p)[-200:]))
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "and is then the chain the head attests: ok", (out["rc"], st(a)))
        # ===== the incremental check: a head after a head endorses what was added since the previous head =====================
        print("== a head after a head: the seals and rows since the previous head are checked, older rows are the verifier's ==", flush=True)
        sign_one("incremental: a clean head after a head")
        old_row = victim_in(2)   # seal 1 is the seal of the empty table (see victim_in); seal 2 holds the first rows
        old_body = q(f"SELECT Body FROM krateo_audit_worm WHERE row_hash = '{old_row}'")
        q(f"ALTER TABLE krateo_audit_worm UPDATE Body = 'edited-old' WHERE row_hash = '{old_row}' SETTINGS mutations_sync = 2")
        # CONTROL: the edit can be READ, and exactly one row no longer hashes, before anyone is asked about it
        check(q("SELECT count() FROM krateo_audit_worm WHERE Body = 'edited-old'") == "1" and old_body not in ("", "edited-old"), "CONTROL the old row's edit took effect and can be read", (old_row, old_body))
        check(q(f"SELECT countIf(row_hash != {ROWHASH}) FROM krateo_audit_worm") == "1", "CONTROL exactly one row of the table no longer hashes to its row_hash")
        sign_one("incremental: an old row edited (below the previous head) does not stop the signature, which names only what is new")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) != "ok", "and the verifier's full pass still sees the old row", (out["rc"], st(a)))
        q(f"ALTER TABLE krateo_audit_worm UPDATE Body = '{old_body}' WHERE row_hash = '{old_row}' SETTINGS mutations_sync = 2")
        out, a = verify_pod()
        check(out["rc"] == 0 and st(a) == "ok", "restored: ok again", (out["rc"], st(a)))
        h_before = head()["seq"]
        time.sleep(1.1)
        insert(1)
        new_row = q("SELECT row_hash FROM krateo_audit_worm ORDER BY ingested_at DESC LIMIT 1")
        new_body = q(f"SELECT Body FROM krateo_audit_worm WHERE row_hash = '{new_row}'")
        q(f"ALTER TABLE krateo_audit_worm UPDATE Body = 'edited-new' WHERE row_hash = '{new_row}' SETTINGS mutations_sync = 2")
        check(q("SELECT count() FROM krateo_audit_worm WHERE Body = 'edited-new'") == "1" and q(f"SELECT countIf(row_hash != {ROWHASH}) FROM krateo_audit_worm") == "1", "CONTROL the new row's edit took effect and exactly one row no longer hashes")
        p = seal_pod()
        check(p["rc"] != 0 and "sign_refused" in txt(p) and head()["seq"] == h_before, "a row of the NEW window that does not hash is not endorsed: sign_refused, the head stays", (p["rc"], txt(p)[-300:]))
        q(f"ALTER TABLE krateo_audit_worm UPDATE Body = '{new_body}' WHERE row_hash = '{new_row}' SETTINGS mutations_sync = 2")
        time.sleep(1.1)
        p = seal_pod()
        check(p["rc"] == 0 and head()["seq"] == top(), "restored: the next seal is signed again", (p["rc"], txt(p)[-300:]))
        rewrite(victim_in(2), "rewritten below the head, after it was signed")
        out, a = verify_pod()
        check(out["rc"] != 0 and st(a) in ("head_detached", "checkpoint_mismatch"), "CONTROL the same rewrite BELOW the head is detected", (out["rc"], st(a)))

        check(q("SELECT count() FROM system.tables WHERE name = 'krateo_audit_signer_state'") == "0", "no signer-state table exists: nothing the database writer writes decides a status")
    finally:
        if "--keep" not in sys.argv:
            cleanup()
        # the steps run as uid 65534 and wrote into both work directories: the host user cannot remove those files, a root container can
        sh("docker", "run", "--rm", "-v", f"{tmp}:/t", "--entrypoint", "sh", SSL_IMAGE, "-c", "rm -rf /t/work/* /t/work/.[!.]* /t/work2/* /t/work2/.[!.]*", check=False)

print(f"{fails} failed")
sys.exit(1 if fails else 0)
