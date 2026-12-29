"""A lab for the export's docker tests: a real ClickHouse server with the users krateo-observability defines, a real S3 server (MinIO),
and the chart's own export CronJob run the way the cluster runs it (two containers, one shared /work, the CronJob's own environment,
the CronJob's own security context). Nothing here is a test by itself: export-flow.py uses it.

Everything is throwaway: keys are generated at run time and never printed, buckets live in a tmpfs, and any retention a test sets is ONE
day. Needs docker, helm, PyYAML (and bash 4, jq and gzip for the auditors' script).
"""
import base64
import copy
import datetime
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import images as images_lib  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[3]
CHART = pathlib.Path(os.environ.get("AUDIT_CHART", ROOT / "charts/krateo-audit-worm"))
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
USERS = OBS["settings"]["extraUsersConfig"]["users"]
SERVER = "clickhouse/clickhouse-server:" + OBS["containerTemplate"]["image"]["tag"]
CLIENT = f"{VALUES['image']['repository']}:{VALUES['image']['tag']}"
S3CLI = f"{VALUES['export']['image']['repository']}:{VALUES['export']['image']['tag']}"
BAO_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["keyService"])
SSL_IMAGE = "{repository}:{tag}".format(**VALUES["images"]["openssl"])
AUD = "audit-test"
MKEY, HKEY = "audit-manifest", "audit-checkpoint"
# MinIO upstream no longer publishes images to Docker Hub or quay.io; this is the same server, built by Chainguard (the digest krateo-store-backup's tests use).
MINIO = "cgr.dev/chainguard/minio@sha256:c20251e189233dc49ed79646784d8ffa01ce5571f9a77754d2a53af0447ab904"
MC = "cgr.dev/chainguard/minio-client@sha256:42e12600bb3c827e81f6d65edd19d1f627f781963c614061b8b00d4453b02a86"
# The manifest digest of each tag the chart has used for the AWS CLI image, the same on public.ecr.aws and on Docker Hub (taken from krateo-store-backup's tests, which check it
# against the registry). A new tag in values.yaml needs its line here, or a run that has to use the mirror stops.
S3CLI_DIGESTS = {"2.44.2": "sha256:8e55a5c3781f1955396e0192a05385a2f654796a17f77dee5180ea34a7dac315"}


def pull_images(images, attempts=6):
    """Every image of a scenario, pulled ONCE, before anything else, with a limited retry. A refusal stops the run here, naming the image and the registry's own words,
    not in the middle of a test. An image already present is not pulled. The AWS CLI image is the one with a second source: ONLY for a data-limit refusal the same image is
    pulled from its Docker Hub mirror and tagged with the chart's name, after both manifests are shown to have the same digest. The images of Docker Hub that mirror.gcr.io holds
    too (the ClickHouse server and client image, the OpenSSL image) are pulled by tests/images.py, which takes them from the mirror BY a pinned digest when Docker Hub refuses
    this runner. quay.io (the key service image) and cgr.dev (MinIO, mc: pinned by digest): no second source known."""
    for img in images:
        if subprocess.run(["docker", "image", "inspect", img], capture_output=True).returncode == 0:
            continue
        if img != S3CLI:
            images_lib.pull_image(img, attempts=attempts)   # the one place that knows a second source (tests/images.py): the ClickHouse images and the OpenSSL image have one
            continue
        err = ""
        for attempt in range(attempts):
            r = subprocess.run(["docker", "pull", "-q", img], capture_output=True, text=True)
            if r.returncode == 0:
                break
            err = (r.stderr or "") + (r.stdout or "")
            if "data limit exceeded" in err.lower() and img == S3CLI:
                break
            time.sleep(10 * (attempt + 1))
        else:
            raise RuntimeError(f"could not pull {img} in {attempts} tries: {err[-400:]}")
        if r.returncode == 0:
            continue
        if img != S3CLI:
            raise RuntimeError(f"pulling {img} failed: {err[-400:]}")
        tag = img.rsplit(":", 1)[1]
        mirror = "docker.io/amazon/aws-cli:" + tag

        def digest(ref):
            out = subprocess.run(["docker", "buildx", "imagetools", "inspect", ref, "--format", "{{.Manifest.Digest}}"], capture_output=True, text=True)
            return out.stdout.strip() if out.returncode == 0 else None
        d_chart, d_mirror = digest(img) or S3CLI_DIGESTS.get(tag), digest(mirror)
        print(f"INFO  {img} refused for a data limit; digests: chart image {d_chart}, mirror {d_mirror}", flush=True)
        if not d_chart or d_chart != d_mirror:
            raise RuntimeError(f"cannot use the mirror: its digest ({d_mirror}) is not the chart image's ({d_chart})")
        sh("docker", "pull", "--quiet", mirror)
        sh("docker", "tag", mirror, img)


NS = 1_000_000_000
DAY_NS = 86400 * NS
H = 3600 * NS
GENESIS = hashlib.sha256(b"krateo-audit-genesis").hexdigest()
EMPTY = hashlib.sha256(b"").hexdigest()


def sh(*a, check=True, input=None, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input, **k)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(a[:6])} failed ({r.returncode}): {(r.stderr or r.stdout)[-800:]}")
    return r


class Checks:
    def __init__(self):
        self.fails = 0
        self.passes = 0

    def __call__(self, ok, what, detail=""):
        self.fails += not ok
        self.passes += bool(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:700]}", flush=True)
        return ok


def today_ns():
    d = datetime.datetime.now(datetime.timezone.utc).date()
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc).timestamp()) * NS


def day_name(ns):
    return datetime.datetime.fromtimestamp(ns // NS, datetime.timezone.utc).strftime("%Y-%m-%d")


def deep_merge(a, b):
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def find_request(node):
    """The first dict in a trace record that looks like an HTTP request (it has a method and headers); the layout of the record is the store's."""
    if isinstance(node, dict):
        if "method" in node and "headers" in node and isinstance(node["headers"], dict):
            return node
        for v in node.values():
            r = find_request(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = find_request(v)
            if r:
                return r
    return None


class Result:
    def __init__(self):
        self.rc = {}
        self.out = {}
        self.err = {}
        self.line = None  # the attributes of the run line
        self.ended = {}  # container name -> the time it ended

    def reason(self):
        return (self.line or {}).get("krateo.audit.export.reason", "")

    def result(self):
        return (self.line or {}).get("krateo.audit.export.result", "")

    def attr(self, name):
        return (self.line or {}).get("krateo.audit.export." + name, "")


class Lab:
    def __init__(self, tz="UTC", dash=False, tls=False):
        tag = uuid.uuid4().hex[:8]
        self.tls = tls  # True: the server has ONLY the encrypted ports and the chart is rendered with clickhouse.tls.enabled (make_pki)
        self.ca_dir = None  # the directory the pods' CA ConfigMap stands for; a test sets another CA here for the wrong-CA control
        self.dash = dash  # the store's root secret and the two database passwords start with "-", as a generated one may
        self.net, self.srv, self.s3 = f"ax-{tag}", f"ax-ch-{tag}", f"ax-s3-{tag}"
        self.root_key, self.root_secret = "r" + secrets.token_hex(6), "s" + secrets.token_urlsafe(24)  # a fixed first character: one in 64 of the bare value starts with "-", which `mc alias set` takes for an option
        self.admin_pw, self.exporter_pw, self.verifier_pw = secrets.token_hex(12), secrets.token_hex(12), secrets.token_hex(12)
        if dash:  # the store's root secret (the key the export and its verifier are given unless a scenario makes a user) and the two database passwords
            self.exporter_pw, self.verifier_pw, self.root_secret = "-" + self.exporter_pw, "-" + self.verifier_pw, "-" + self.root_secret
        self.tz = tz
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ax-lab-"))
        self.tmp.chmod(0o755)
        self.created = []
        self.port = None
        self.endpoint = f"http://{self.s3}:9000"
        self.runs = 0
        self.mutate = {}
        self.bao_name = None
        self.write_key, self.write_secret = self.root_key, self.root_secret  # the key the export's store container is given
        self.read_key, self.read_secret = self.root_key, self.root_secret  # the key the verifier's store container is given

    # -- lifecycle ------------------------------------------------------------------------------------------------------------
    def start(self, keyservice=False):
        pull_images([S3CLI, CLIENT, SERVER, MINIO, MC, *([BAO_IMAGE, SSL_IMAGE] if keyservice else []), *([SSL_IMAGE] if self.tls else [])])
        sh("docker", "network", "create", self.net)
        self.created.append(("network", self.net))
        # Without its web console, which nobody opens here: the console takes a random port, and the server ends when that port is in use.
        sh("docker", "run", "-d", "--name", self.s3, "--network", self.net, "-p", "127.0.0.1::9000", "--tmpfs", "/data",
           "-e", "MINIO_BROWSER=off", "-e", f"MINIO_ROOT_USER={self.root_key}", "-e", f"MINIO_ROOT_PASSWORD={self.root_secret}", MINIO, "server", "/data")
        self.created.append(("container", self.s3))
        users = {"admin": {"password": self.admin_pw, "profile": "default", "quota": "default", "access_management": 1},
                 # the grants krateo-observability defines, as they are (one statement per user)
                 "audit_exporter": {"password": self.exporter_pw, "profile": USERS["audit_exporter"]["profile"], "grants": USERS["audit_exporter"]["grants"]},
                 "audit_export_verifier": {"password": self.verifier_pw, "profile": USERS["audit_export_verifier"]["profile"], "grants": USERS["audit_export_verifier"]["grants"]}}
        (self.tmp / "users.yaml").write_text(yaml.safe_dump({"users": users}))
        (self.tmp / "users.yaml").chmod(0o644)
        if self.tls:
            self.make_pki()
        sh("docker", "run", "-d", "--name", self.srv, "--network", self.net, "-e", f"TZ={self.tz}",
           "-v", f"{self.tmp}/users.yaml:/etc/clickhouse-server/users.d/t.yaml:ro", *self.server_extra(), SERVER)
        self.created.append(("container", self.srv))
        pr = sh("docker", "port", self.s3, "9000/tcp", check=False)
        if pr.returncode != 0 or not pr.stdout.strip():
            self.diagnose(self.s3, "docker has no port mapping for the store (the container did not start or has exited)", with_port=True)
        self.port = pr.stdout.split(":")[-1].strip()
        self.wait_store()
        for _ in range(120):
            if self.ch("SELECT 1", check=False) == "1":
                break
            if self.container_gone(self.srv):
                self.diagnose(self.srv, "the ClickHouse container is not running")
            time.sleep(1)
        else:
            self.diagnose(self.srv, "the ClickHouse server did not answer SELECT 1 in 120 s")
        # the audit tables, as the chart's own schema.sql defines them (and the source table the collector would have made)
        docs = self.render({})
        schema = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts") and "schema.sql" in d["data"])["data"]["schema.sql"]
        self.ch("CREATE TABLE krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String),"
                " ServiceName LowCardinality(String), Body String, ResourceAttributes Map(LowCardinality(String), String),"
                " LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
        r = sh("docker", "exec", "-i", self.srv, *self.cli(), "--user", "admin", f"--password={self.admin_pw}", "--multiquery", input=schema, check=False)
        if r.returncode != 0:
            raise RuntimeError("schema.sql: " + r.stderr[-400:])
        m = re.search(r"SHA256\((concat\(.*?\))\)\)\) AS row_hash", schema, re.S)
        self.preimage = re.sub(r"\s+", " ", m.group(1))

    # -- the key service (a real OpenBao dev server) -------------------------------------------------------------------------------
    def bao(self, *args, token=None, inp=None, check=True):
        r = sh("docker", "exec", *(["-i"] if inp is not None else []), "-e", "BAO_ADDR=http://127.0.0.1:8200", "-e", f"BAO_TOKEN={token or self.bao_root}", self.bao_name, "bao", *args, input=inp, check=check)
        return r.stdout.strip()

    def start_keyservice(self):
        """A Transit engine with the manifest key and the head key (both ecdsa-p256, not exportable), the export role's policy (sign with the manifest key, read it, nothing
        else), and the login method at the Kubernetes path: the JWT method with a throwaway RSA key, because a Kubernetes login needs a real API server (tests/e2e-kind.sh proves
        that one on kind). The token file the pod mounts is written by set_token()."""
        if self.bao_name:
            return
        pull_images([BAO_IMAGE, SSL_IMAGE])  # already there when the scenario was started with keyservice=True
        tag = uuid.uuid4().hex[:6]
        self.bao_name, self.bao_root = f"ax-bao-{tag}", "root-" + secrets.token_hex(8)
        sh("docker", "run", "-d", "--name", self.bao_name, "--network", self.net, "--cap-add", "IPC_LOCK", "-e", f"BAO_DEV_ROOT_TOKEN_ID={self.bao_root}",
           "-e", "BAO_DEV_LISTEN_ADDRESS=0.0.0.0:8200", BAO_IMAGE, "server", "-dev")
        self.created.append(("container", self.bao_name))
        for _ in range(90):
            if subprocess.run(["docker", "exec", "-e", "BAO_ADDR=http://127.0.0.1:8200", self.bao_name, "bao", "status"], capture_output=True).returncode == 0:
                break
            if self.container_gone(self.bao_name):
                self.diagnose(self.bao_name, "the key service container is not running")
            time.sleep(1)
        else:
            self.diagnose(self.bao_name, "the key service did not answer `bao status` in 90 s")
        self.bao("secrets", "enable", "-path=transit", "transit")
        for k in (MKEY, HKEY):
            self.bao("write", "-f", f"transit/keys/{k}", "type=ecdsa-p256", "exportable=false", "allow_plaintext_backup=false")
        self.bao("policy", "write", "export-sign", "-", inp=f'path "transit/sign/{MKEY}" {{ capabilities = ["update"] }}\npath "transit/sign/{MKEY}/*" {{ capabilities = ["update"] }}\n'
                                                           f'path "transit/keys/{MKEY}" {{ capabilities = ["read"] }}\n')
        # a policy that may read the key and not sign: the role the pod would have if the operator forgot the sign path
        self.bao("policy", "write", "export-nosign", "-", inp=f'path "transit/keys/{MKEY}" {{ capabilities = ["read"] }}\n')
        pub = self.tmp / "pub"
        pub.mkdir(exist_ok=True)
        pub.chmod(0o777)
        sh("docker", "run", "--rm", "-v", f"{pub}:/pub", "--user", f"{os.getuid()}:{os.getgid()}", SSL_IMAGE, "genrsa", "-out", "/pub/jwt.key", "2048")
        sh("docker", "run", "--rm", "-v", f"{pub}:/pub", "--user", f"{os.getuid()}:{os.getgid()}", SSL_IMAGE, "rsa", "-in", "/pub/jwt.key", "-pubout", "-out", "/pub/jwt.pub")
        self.bao("auth", "enable", "-path=kubernetes", "jwt")
        self.bao("write", "auth/kubernetes/config", "jwt_validation_pubkeys=-", inp=(pub / "jwt.pub").read_text())
        for role, sub, pol in (("export-role", "sa-export", "export-sign"), ("nosign-role", "sa-nosign", "export-nosign")):
            self.bao("write", f"auth/kubernetes/role/{role}", "role_type=jwt", f"bound_audiences={AUD}", "user_claim=sub", f"bound_subject={sub}", f"token_policies={pol}", "token_ttl=5m")
        (self.tmp / "tok").mkdir(exist_ok=True)
        (self.tmp / "tok").chmod(0o755)
        self.set_token()

    def make_jwt(self, sub="sa-export", aud=AUD, exp_in=3000):
        def b64u(b):
            return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        head = b64u(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        body = b64u(json.dumps({"aud": aud, "sub": sub, "iss": "audit-test", "exp": int(time.time()) + exp_in, "iat": int(time.time())}).encode())
        pub = self.tmp / "pub"
        (pub / "signing_input").write_text(f"{head}.{body}")
        sh("docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{pub}:/pub", SSL_IMAGE, "dgst", "-sha256", "-sign", "/pub/jwt.key", "-out", "/pub/jwt.sig", "/pub/signing_input")
        return f"{head}.{body}." + b64u((pub / "jwt.sig").read_bytes())

    def set_token(self, **kw):
        (self.tmp / "tok" / "token").write_text(self.make_jwt(**kw))  # no newline: that is how the projected token file is

    def key_pem(self, key, version=1):
        out = self.bao("read", "-format=json", f"transit/export/public-key/{key}/{version}")
        return json.loads(out)["data"]["keys"][str(version)]

    def bao_sign(self, key, message: bytes):
        """What the sealer's key service would sign for a head: used by the tests to make heads (the root token stands in for the seal role)."""
        enc = base64.b64encode(message).decode()
        return self.bao("write", "-field=signature", f"transit/sign/{key}/sha2-256", f"input={enc}", "marshaling_algorithm=asn1")

    def bao_offline(self):
        """Cut the key service off the network (state kept: a dev server loses its keys when restarted), and bring it back."""
        sh("docker", "network", "disconnect", self.net, self.bao_name)

    def bao_online(self):
        sh("docker", "network", "connect", "--alias", self.bao_name, self.net, self.bao_name)

    def signing(self, **extra):
        """The values of a signed export: the key service's connection (the chart's checkpoint.signer.transit), the manifest key and its pin, and the head pin."""
        pem = self.key_pem(MKEY)
        sig = {"enabled": True, "keyName": MKEY, "role": "export-role", "installationId": "lab", "publicKeys": [{"keyId": f"{MKEY}.v1", "pem": pem}], "timeoutSeconds": 20}
        sig.update(extra)
        return {"checkpoint": {"enabled": True, "graceSeconds": 3600,
                               "signer": {"transit": {"address": f"http://{self.bao_name}:8200", "keyName": HKEY, "auth": {"sealRole": "seal-role", "verifyRole": "verify-role", "audience": AUD}}},
                               "publicKeys": [{"keyId": f"{HKEY}.v1", "pem": self.key_pem(HKEY)}]},
                "export": {"signing": sig}}

    def container_state(self, name):
        """(status, exit code) of a container, or (None, None) when docker cannot say."""
        r = sh("docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", name, check=False)
        parts = r.stdout.split()
        return (parts[0], parts[1]) if r.returncode == 0 and len(parts) == 2 else (None, None)

    def container_gone(self, name):
        """True when the container is no longer running (exited, dead, removed): waiting longer can only waste the time."""
        status, _ = self.container_state(name)
        return status in (None, "exited", "dead")

    def diagnose(self, name, what, with_port=False):
        """Raise with everything that tells why a container is not answering: its state and exit code, the last 50 lines of its log (both streams), the
        port mapping, and every container docker knows. No retry and no longer timeout: the next failure says its reason."""
        status, code = self.container_state(name)
        log = sh("docker", "logs", "--tail", "50", name, check=False)
        parts = [f"{what}: container {name} state={status} exit_code={code}"]
        if with_port:
            parts.append("port mapping: " + (sh("docker", "port", name, check=False).stdout.strip() or "(none)"))
        parts.append("last 50 log lines:\n" + ((log.stdout + log.stderr).strip() or "(empty)"))
        parts.append("docker ps -a:\n" + sh("docker", "ps", "-a", "--format", "{{.Names}}\t{{.Status}}\t{{.Image}}", check=False).stdout.strip())
        raise RuntimeError("\n".join(parts))

    def wait_store(self):
        for _ in range(120):
            try:
                if urllib.request.urlopen(f"http://127.0.0.1:{self.port}/minio/health/ready", timeout=2).status == 200:
                    return
            except Exception:
                pass
            if self.container_gone(self.s3):
                self.diagnose(self.s3, "the store container is not running", with_port=True)
            time.sleep(1)
        self.diagnose(self.s3, "the store did not become ready in 120 s", with_port=True)

    def stop(self):
        for kind, name in reversed(self.created):
            if kind == "container":
                sh("docker", "rm", "-f", "-v", name, check=False)
            else:
                sh("docker", "network", "rm", name, check=False)
        # the files of the stages belong to another user: root removes them
        sh("docker", "run", "--rm", "-v", f"{self.tmp}:/host", "--entrypoint", "rm", CLIENT, "-rf", "/host/work", "/host/dl", check=False)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- ClickHouse -----------------------------------------------------------------------------------------------------------
    def cli(self):
        """The clickhouse-client the TEST itself runs inside the server container: over the encrypted port, checking the test CA, when the lab is a TLS lab."""
        if not self.tls:
            return ["clickhouse-client"]
        return ["clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost"]

    def make_pki(self):
        """A throwaway CA and a server certificate for the server's name (and localhost); a second CA that signed nothing, for the wrong-CA control. All files are readable
        by everybody (test keys that live for this run), so that the server's own user reads the key whatever user docker maps."""
        pki = self.tmp / "pki"
        pki.mkdir()
        pki.chmod(0o777)
        u = ["--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{pki}:/pki", SSL_IMAGE]
        sh("docker", "run", "--rm", *u, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "/pki/ca.key", "-out", "/pki/ca.crt", "-days", "2", "-subj", "/CN=ax-ca")
        sh("docker", "run", "--rm", *u, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "/pki/other.key", "-out", "/pki/other.crt", "-days", "2", "-subj", "/CN=ax-other-ca")
        sh("docker", "run", "--rm", *u, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "/pki/server.key", "-out", "/pki/server.csr", "-subj", "/CN=clickhouse")
        (pki / "san.cnf").write_text(f"subjectAltName=DNS:{self.srv},DNS:localhost\n")
        sh("docker", "run", "--rm", *u, "x509", "-req", "-in", "/pki/server.csr", "-CA", "/pki/ca.crt", "-CAkey", "/pki/ca.key", "-CAcreateserial", "-out", "/pki/server.crt", "-days", "2", "-extfile", "/pki/san.cnf")
        (pki / "client.xml").write_text("<clickhouse><openSSL><client><caConfig>/pki/ca.crt</caConfig><verificationMode>strict</verificationMode>"
                                        "<loadDefaultCAFile>false</loadDefaultCAFile></client></openSSL></clickhouse>")
        (pki / "tls.xml").write_text("""<clickhouse>
  <tcp_port remove="1"/><http_port remove="1"/><interserver_http_port remove="1"/><mysql_port remove="1"/><postgresql_port remove="1"/>
  <tcp_port_secure>9440</tcp_port_secure><https_port>8443</https_port>
  <listen_host>0.0.0.0</listen_host>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode>
    <loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions><preferServerCiphers>true</preferServerCiphers></server></openSSL>
</clickhouse>""")
        for f in pki.iterdir():
            f.chmod(0o644)
        for name, files in (("ca-good", ("ca.crt",)), ("ca-wrong", ("other.crt",))):  # what the CA ConfigMap holds: key ca.crt
            d = self.tmp / name
            d.mkdir()
            d.chmod(0o755)
            for f in files:
                (d / "ca.crt").write_text((pki / f).read_text())
                (d / "ca.crt").chmod(0o644)
        self.ca_dir = self.tmp / "ca-good"

    def server_extra(self):
        return ["-v", f"{self.tmp}/pki:/pki:ro", "-v", f"{self.tmp}/pki/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro"] if self.tls else []

    def ch(self, q, user="admin", pw=None, check=True):
        pw = pw or {"admin": self.admin_pw, "audit_exporter": self.exporter_pw, "audit_export_verifier": self.verifier_pw}[user]
        r = sh("docker", "exec", self.srv, *self.cli(), "--user", user, f"--password={pw}", "-q", q, check=False)
        if r.returncode != 0:
            if check:
                raise RuntimeError(f"clickhouse: {r.stderr[-500:]}")
            m = re.search(r"Code: (\d+)", r.stderr)
            return "ERR " + (m.group(1) if m else r.stderr[:80])
        return r.stdout.strip()

    def reset_chain(self):
        for t in ("krateo_audit_worm", "krateo_audit_seal"):
            self.ch(f"TRUNCATE TABLE {t}")
        self.reset_export()

    def reset_export(self):
        self.ch("DROP TABLE IF EXISTS krateo_audit_export SYNC")
        self.ch("DROP TABLE IF EXISTS krateo_audit_export_verify SYNC")

    def seed(self, ends, rows, after=None):
        """Rows and a valid seal chain over them, the way seal.sh would have made them: window k is (end[k-1], end[k]] in Unix ns, with
        rows[k] rows spread inside it and one more exactly on its end (which belongs to it, and is excluded from the next window).
        Returns the seals as dicts."""
        prev_end, prev_hash, seals = (after["window_end_ns"], after["seal_hash"], []) if after else (0, GENESIS, [])
        big = os.environ.get("AX_BIG_BODY")
        first_seq = after["seal_seq"] + 1 if after else 1
        for seq, (end, n) in enumerate(zip(ends, rows), first_seq):
            count = n + (1 if n else 0)
            if n:
                body = "concat('row ', toString(number), ' tab\\there \"q\" back\\\\slash nl\\nend \u00e9 ', randomPrintableASCII(200))" if big else \
                    "multiIf(number % 11 = 5, concat('bad utf8 ', unhex('fffe'), ' ', toString(number)), concat('row ', toString(number), ' tab\\there \"q\" back\\\\slash nl\\nend \u00e9'))"
                t = f"if(number = {n}, {end}, {prev_end} + intDiv({end} - {prev_end}, {n + 1}) * (number + 1))"
                self.ch("INSERT INTO krateo_audit_worm SELECT ingested_at, Timestamp, TraceId, SpanId, SeverityText, ServiceName, Body, ResourceAttributes, LogAttributes, "
                        f"lower(hex(SHA256({self.preimage}))) AS row_hash FROM (SELECT fromUnixTimestamp64Nano(toInt64({t})) AS ingested_at, "
                        f"fromUnixTimestamp64Nano(toInt64({t}) - 5000000000) AS Timestamp, lower(hex(rand64())) AS TraceId, '' AS SpanId, 'INFO' AS SeverityText, 'audit' AS ServiceName, "
                        f"{body} AS Body, map('a', '1') AS ResourceAttributes, map('b', '2') AS LogAttributes FROM numbers({count}))")
            hashes = self.ch(f"SELECT row_hash FROM krateo_audit_worm WHERE ingested_at > fromUnixTimestamp64Nano({prev_end}) AND ingested_at <= fromUnixTimestamp64Nano({end}) ORDER BY row_hash").split()
            segment = hashlib.sha256("".join(hashes).encode()).hexdigest()
            seal = hashlib.sha256((segment + prev_hash).encode()).hexdigest()
            self.ch("INSERT INTO krateo_audit_seal (seal_seq, window_start, window_end, row_count, segment_hash, prev_seal_hash, seal_hash, sealed_at) VALUES "
                    f"({seq}, fromUnixTimestamp64Nano({prev_end}), fromUnixTimestamp64Nano({end}), {len(hashes)}, '{segment}', '{prev_hash}', '{seal}', fromUnixTimestamp64Nano({end} + 1000000000))")
            seals.append(dict(seal_seq=seq, window_start_ns=prev_end, window_end_ns=end, row_count=len(hashes), segment_hash=segment, prev_seal_hash=prev_hash, seal_hash=seal))
            prev_end, prev_hash = end, seal
        return seals

    # -- the store ------------------------------------------------------------------------------------------------------------
    def aws(self, *args, key=None, secret=None, check=True, stdin=None, mounts=()):
        key, secret = key or self.root_key, secret or self.root_secret
        env = self.tmp / "aws.env"
        env.write_text(f"AWS_ACCESS_KEY_ID={key}\nAWS_SECRET_ACCESS_KEY={secret}\nAWS_EC2_METADATA_DISABLED=true\nAWS_DEFAULT_REGION=us-east-1\n"
                       "AWS_REQUEST_CHECKSUM_CALCULATION=when_required\nAWS_RESPONSE_CHECKSUM_VALIDATION=when_required\n")
        env.chmod(0o600)
        cmd = ["docker", "run", "--rm", "-i", "--network", self.net, "--env-file", str(env), "-v", f"{self.tmp}:/host", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", *mounts, S3CLI,
               "--endpoint-url", self.endpoint, *args]
        return sh(*cmd, check=check, input=stdin)

    def mc(self, *args, check=True):
        """The store's admin client. The login is the environment form (MC_HOST_l), never an argument: a secret that starts with a dash would be read as an option."""
        env = self.tmp / "mc"
        env.mkdir(exist_ok=True)
        env.chmod(0o777)
        base = ["docker", "run", "--rm", "-i", "--network", self.net, "-v", f"{env}:/mc", "-v", f"{self.tmp}:/host", "-e", "MC_CONFIG_DIR=/mc",
                "-e", f"MC_HOST_l=http://{self.root_key}:{self.root_secret}@{self.s3}:9000", MC]
        if not getattr(self, "_mc_ready", False):
            err = ""
            for _ in range(30):  # the store may answer "ready" a moment before it takes a login
                r = sh(*base, "admin", "info", "l", check=False)
                if r.returncode == 0:
                    self._mc_ready = True
                    break
                err = (r.stderr or r.stdout)
                time.sleep(1)
            else:
                for secret in (self.root_key, self.root_secret):
                    err = err.replace(secret, "<redacted>")
                raise RuntimeError("the store did not take the admin login in 30 tries: " + err[-400:])
        return sh(*base, *args, check=check)

    def bucket(self, lock=False):
        name = "b" + uuid.uuid4().hex[:10]
        args = ["s3api", "create-bucket", "--bucket", name]
        if lock:
            args.append("--object-lock-enabled-for-bucket")
        self.aws(*args)
        return name

    def user(self, name, actions, bucket, prefix="*"):
        """A store user with exactly these actions on the bucket (bucket-level ones) and on its objects. Returns (key, secret, policy)."""
        bucket_level = {"s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketVersions", "s3:GetBucketObjectLockConfiguration", "s3:GetBucketVersioning"}
        stmts, b, o = [], [a for a in actions if a in bucket_level], [a for a in actions if a not in bucket_level]
        if b:
            stmts.append({"Effect": "Allow", "Action": b, "Resource": [f"arn:aws:s3:::{bucket}"]})
        if o:
            stmts.append({"Effect": "Allow", "Action": o, "Resource": [f"arn:aws:s3:::{bucket}/{prefix}"]})
        pol = {"Version": "2012-10-17", "Statement": stmts}
        pname = name + uuid.uuid4().hex[:6]
        (self.tmp / f"{pname}.json").write_text(json.dumps(pol))
        key, secret = "u" + secrets.token_hex(6), "s" + secrets.token_hex(16)
        self.mc("admin", "policy", "create", "l", pname, f"/host/{pname}.json")
        self.mc("admin", "user", "add", "l", key, secret)
        self.mc("admin", "policy", "attach", "l", pname, "--user", key)
        return key, secret, pol

    def keys(self, bucket, prefix=""):
        r = self.aws("s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix, "--query", "Contents[].Key", "--output", "json")
        return sorted(json.loads(r.stdout or "null") or [])

    def head(self, bucket, key, **kw):
        r = self.aws("s3api", "head-object", "--bucket", bucket, "--key", key, "--checksum-mode", "ENABLED", check=False, **kw)
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None

    def sha_map(self, bucket, prefix):
        """key -> sha256 hex of every object under the prefix (read through the store)."""
        out = {}
        for k in self.keys(bucket, prefix):
            data = self.aws("s3", "cp", f"s3://{bucket}/{k}", "/host/obj.bin", check=True) and (self.tmp / "obj.bin").read_bytes()
            out[k] = hashlib.sha256(data).hexdigest()
        return out

    def versions_json(self, bucket, prefix):
        r = self.aws("s3api", "list-object-versions", "--bucket", bucket, "--prefix", prefix, "--output", "json")
        return json.loads(r.stdout or "{}") or {}

    def list_versions(self, bucket, prefix):
        """key -> [(versionId, sha256 hex)] of every version under the prefix (each read through the store)."""
        out = {}
        for v in self.versions_json(bucket, prefix).get("Versions", []):
            self.aws("s3api", "get-object", "--bucket", bucket, "--key", v["Key"], "--version-id", v["VersionId"], "/host/ver.bin")
            out.setdefault(v["Key"], []).append((v["VersionId"], hashlib.sha256((self.tmp / "ver.bin").read_bytes()).hexdigest()))
        return out

    def trace_start(self):
        """Records every request the store sees (method, query, headers) until trace_stop: what the exporter really sent."""
        (self.tmp / "mc").mkdir(exist_ok=True)  # the client runs as another user: its config directory must be writable (mc() makes it the same way)
        (self.tmp / "mc").chmod(0o777)
        self.mc("admin", "info", "l")  # the store takes the login, and the trace does not start into an error
        self.trace_name = f"ax-trace-{uuid.uuid4().hex[:6]}"
        self.created.append(("container", self.trace_name))
        sh("docker", "run", "-d", "--name", self.trace_name, "--network", self.net, "-v", f"{self.tmp}/mc:/mc", "-e", "MC_CONFIG_DIR=/mc",
           "-e", f"MC_HOST_l=http://{self.root_key}:{self.root_secret}@{self.s3}:9000", MC, "admin", "trace", "l", "--call", "s3", "--verbose", "--json")
        time.sleep(4)

    def trace_stop(self):
        time.sleep(3)
        out = sh("docker", "logs", self.trace_name, check=False)
        sh("docker", "rm", "-f", self.trace_name, check=False)
        res = dict(puts=0, lock_headers=0, retention_calls=0)
        for line in (out.stdout + out.stderr).splitlines():
            try:
                t = json.loads(line)
            except ValueError:
                continue
            req = find_request(t)
            if not req:
                continue
            method, query = req.get("method", ""), (req.get("rawQuery") or req.get("query") or "")
            heads = {k.lower(): v for k, v in (req.get("headers") or {}).items()}
            if method == "PUT" and not query and "x-amz-copy-source" not in heads and (req.get("path") or "").count("/") >= 2:
                res["puts"] += 1
            if any(k.startswith("x-amz-object-lock") for k in heads):
                res["lock_headers"] += 1
            if "retention" in query.lower():
                res["retention_calls"] += 1
        return res

    def download(self, bucket, prefix, versions=False):
        """The day directories under prefix, downloaded to dl/<YYYY-MM-DD>/. Returns the sorted list of paths."""
        dl = self.tmp / "dl"
        sh("docker", "run", "--rm", "-v", f"{self.tmp}:/host", "--entrypoint", "rm", CLIENT, "-rf", "/host/dl", check=False)
        dl.mkdir()
        dl.chmod(0o777)
        self.aws("s3", "cp", f"s3://{bucket}/{prefix}/", "/host/dl/raw/", "--recursive")
        raw = dl / "raw"
        if versions:
            vs = self.versions_json(bucket, prefix)
            latest = {v["Key"]: v["VersionId"] for v in vs.get("Versions", []) if v.get("IsLatest")}
            for v in vs.get("Versions", []):
                if v.get("IsLatest"):
                    continue
                rest = v["Key"][len(prefix):].lstrip("/")
                target = raw / f"{rest}.v-{v['VersionId']}"
                target.parent.mkdir(parents=True, exist_ok=True)
                self.aws("s3api", "get-object", "--bucket", bucket, "--key", v["Key"], "--version-id", v["VersionId"], f"/host/dl/raw/{rest}.v-{v['VersionId']}")
            del latest
        days = []
        for p in sorted(raw.glob("*/*/*")):
            target = dl / f"{p.parts[-3]}-{p.parts[-2]}-{p.parts[-1]}"
            shutil.copytree(p, target)
            days.append(target)
        return days

    def strip_proxy(self, header, key, secret):
        """A store that IGNORES a request header (If-None-Match: a store that does not know conditional writes). A proxy on the host in front of MinIO:
        it drops the header and signs the request again with the (throwaway) key it is given, which is the only way, since SigV4 signs that header.
        Returns the endpoint the containers use (the lab network's gateway address)."""
        import hmac
        import http.client
        import http.server
        import urllib.parse
        upstream = f"127.0.0.1:{self.port}"
        drop = {header.lower(), "authorization", "host", "connection", "accept-encoding", "x-amz-security-token"}

        def sign(method, rawpath, query, headers, payload_hash, scope_date, region):
            signed = {"host": upstream}
            for k, v in headers.items():
                kl = k.lower()
                if kl.startswith("x-amz-") or kl in ("content-type", "content-encoding", "content-md5"):
                    signed[kl] = " ".join(v.split())
            names = sorted(signed)
            pairs = sorted((urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~")) for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True))
            canon_q = "&".join(f"{k}={v}" for k, v in pairs)
            canon = "\n".join([method, rawpath, canon_q, "".join(f"{n}:{signed[n]}\n" for n in names), ";".join(names), payload_hash])
            amzdate = headers["x-amz-date"]
            sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, f"{scope_date}/{region}/s3/aws4_request", hashlib.sha256(canon.encode()).hexdigest()])

            def h(k, m):
                return hmac.new(k, m.encode(), hashlib.sha256).digest()
            kk = h(h(h(h(("AWS4" + secret).encode(), scope_date), region), "s3"), "aws4_request")
            sig = hmac.new(kk, sts.encode(), hashlib.sha256).hexdigest()
            return f"AWS4-HMAC-SHA256 Credential={key}/{scope_date}/{region}/s3/aws4_request, SignedHeaders={';'.join(names)}, Signature={sig}"

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_one(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                hd = {k.lower(): v for k, v in self.headers.items()}
                m = re.search(r"Credential=[^/]+/(\d{8})/([^/]+)/", hd.get("authorization", ""))
                path, _, query = self.path.partition("?")
                fwd = {k: v for k, v in self.headers.items() if k.lower() not in drop}
                fwd["Host"] = upstream
                if m:
                    fwd["Authorization"] = sign(self.command, path, query, hd, hd.get("x-amz-content-sha256", "UNSIGNED-PAYLOAD"), m.group(1), m.group(2))
                c = http.client.HTTPConnection("127.0.0.1", self.server.up_port, timeout=600)
                c.request(self.command, self.path, body=body, headers=fwd)
                r = c.getresponse()
                data = r.read()
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                c.close()

            do_GET = do_PUT = do_HEAD = do_POST = do_DELETE = handle_one

        srv = http.server.ThreadingHTTPServer(("0.0.0.0", 0), H)
        srv.up_port = int(self.port)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        gw = sh("docker", "network", "inspect", self.net, "--format", "{{(index .IPAM.Config 0).Gateway}}").stdout.strip()
        return f"http://{gw}:{srv.server_address[1]}"

    # -- the export, run the way the cluster runs it ----------------------------------------------------------------------------
    def render(self, overrides):
        vf = self.tmp / "values.yaml"
        vf.write_text(yaml.safe_dump(overrides))
        out = sh("helm", "template", "t", str(CHART), "-f", str(vf)).stdout
        return [d for d in yaml.safe_load_all(out) if d]

    def values(self, bucket, prefix, top=None, **export):
        base = {"export": {"enabled": True, "graceSeconds": 0, "maxDaysPerRun": 50, "recheckDays": 3,
                           "s3": {"endpoint": self.endpoint, "bucket": bucket, "prefix": prefix},
                           "credentials": {"existingSecret": {"name": "s3keys"}},
                           "networkPolicy": {"enabled": False}, "alerting": {"maxAgeSeconds": 3600, "logRetentionSeconds": 7200}},
                "clickhouse": {"host": self.srv, **({"tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}} if self.tls else {})}}
        base["export"] = deep_merge(base["export"], export)
        return deep_merge(base, top) if top else base

    def export_script(self, name, body):
        """A mutation hook: a function from script text to script text, applied to that script of the rendered ConfigMap."""
        return self.mutate.get(name, lambda t: t)(body)

    def run_export(self, values, key=None, secret=None, work="work", memory=None, on_start=None, container_names=None, user_pw=None, env_patch=None, job="export"):
        """Run the export CronJob of the render as two containers at once. Returns a Result. on_start(names) is called with the two
        container names right after they start (watchers run in threads of their own)."""
        self.runs += 1
        docs = self.render(values)
        cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-" + job))
        cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-export-scripts"))
        sd = self.tmp / f"scripts-{work}"
        shutil.rmtree(sd, ignore_errors=True)
        sd.mkdir()
        for n, body in cm["data"].items():
            (sd / n).write_text(self.export_script(n, body))
            (sd / n).chmod(0o644)
        sd.chmod(0o755)
        wd = self.tmp / work
        if wd.exists():
            sh("docker", "run", "--rm", "-v", f"{self.tmp}:/host", "--entrypoint", "rm", CLIENT, "-rf", f"/host/{work}")
        wd.mkdir()
        wd.chmod(0o777)
        # the pinned manifest keys, as the pod mounts them (the chart's own ConfigMap)
        kd = self.tmp / f"keys-{work}"
        shutil.rmtree(kd, ignore_errors=True)
        kd.mkdir()
        kd.chmod(0o755)
        for d in docs:
            if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-export-keys"):
                for n, body in d["data"].items():
                    (kd / n).write_text(body)
                    (kd / n).chmod(0o644)
        pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        secrets_by = {("clickhouse-audit-exporter-credentials", "username"): "audit_exporter",
                      ("clickhouse-audit-exporter-credentials", "password"): user_pw or self.exporter_pw,
                      ("clickhouse-audit-export-verifier-credentials", "username"): "audit_export_verifier",
                      ("clickhouse-audit-export-verifier-credentials", "password"): user_pw or self.verifier_pw,
                      ("s3keys", "accessKeyId"): key or self.write_key, ("s3keys", "secretAccessKey"): secret or self.write_secret,
                      ("rkeys", "accessKeyId"): key or self.read_key, ("rkeys", "secretAccessKey"): secret or self.read_secret}
        names, procs, files = {}, {}, {}
        res = Result()
        for c in pod["containers"]:
            name = (container_names or {}).get(c["name"]) or f"ax-{c['name']}-{uuid.uuid4().hex[:6]}"
            names[c["name"]] = name
            lines = []
            for e in c.get("env", []):
                v = e["value"] if "value" in e else secrets_by[(e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])]
                lines.append(f"{e['name']}={v}")
            for k, v in (env_patch or {}).items():
                lines = [x for x in lines if not x.startswith(k + "=")] + [f"{k}={v}"] if any(x.startswith(k + "=") for x in lines) else lines
            envf = self.tmp / f"{work}-{c['name']}.env"
            envf.write_text("\n".join(lines) + "\n")
            envf.chmod(0o600)
            cmd = ["docker", "run", "--name", name, "--network", self.net, "--env-file", str(envf), "-v", f"{sd}:/scripts:ro", "-v", f"{wd}:/work"]
            for vm in c.get("volumeMounts", []):  # what the pod mounts besides the scripts and the work volume: the pinned keys, the service-account token
                if vm["name"] == "keys":
                    cmd += ["-v", f"{kd}:{vm['mountPath']}:ro"]
                elif vm["name"] == "token":
                    cmd += ["-v", f"{self.tmp}/tok:{vm['mountPath']}:ro"]
                elif vm["name"] == "clickhouse-ca":  # the CA ConfigMap (self.ca_dir stands for it)
                    cmd += ["-v", f"{self.ca_dir}:{vm['mountPath']}:ro"]
                elif vm["name"] == "clickhouse-client":  # the chart's own client config ConfigMap
                    cd = self.tmp / f"chcfg-{work}"
                    shutil.rmtree(cd, ignore_errors=True)
                    cd.mkdir()
                    cd.chmod(0o755)
                    for d in docs:
                        if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-clickhouse-client"):
                            (cd / "config.xml").write_text(d["data"]["config.xml"])
                            (cd / "config.xml").chmod(0o644)
                    cmd += ["-v", f"{cd}:{vm['mountPath']}:ro"]
            cmd += ["--user", "65534:65534", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
            if memory:
                cmd += ["--memory", memory, "--memory-swap", memory]
            cmd += ["--entrypoint", c["command"][0], c["image"], *c["command"][1:]]
            files[c["name"]] = (open(self.tmp / f"{work}-{c['name']}.out", "w"), open(self.tmp / f"{work}-{c['name']}.err", "w"))
            procs[c["name"]] = (cmd, files[c["name"]])
        self.created.extend(("container", n) for n in names.values())
        running = {k: subprocess.Popen(cmd, stdout=f[0], stderr=f[1]) for k, (cmd, f) in procs.items()}
        if on_start:
            threading.Thread(target=on_start, args=(names, self.tmp / f"{work}-ship.err"), daemon=True).start()
        # Each container's own end time is kept (res.ended): the run ends when the LAST one ends, which says nothing about when the first one did.
        deadline = time.time() + 1800
        while len(res.rc) < len(running):
            for k, p in running.items():
                if k not in res.rc and p.poll() is not None:
                    res.rc[k] = p.returncode
                    res.ended[k] = time.time()
            if time.time() > deadline:
                for k, p in running.items():
                    if k not in res.rc:
                        p.kill()
                        res.rc[k] = "timeout"
                break
            time.sleep(0.05)
        for k, f in files.items():
            f[0].close()
            f[1].close()
            res.out[k] = (self.tmp / f"{work}-{k}.out").read_text()
            res.err[k] = (self.tmp / f"{work}-{k}.err").read_text()
        for n in names.values():
            sh("docker", "rm", "-f", "-v", n, check=False)
        for ln in reversed(res.out.get("produce" if job == "export" else "verify", "").splitlines()):
            if ln.startswith("{") and "krateo.audit.export" in ln:
                res.line = json.loads(ln)["attributes"]
                break
        return res

    def ship_alone(self, values, tasks, work="alone"):
        """Only the STORE container of the export Job, fed hand-written tasks (so nothing the producer decides is in play). tasks: list of dicts of task
        fields; a 'content' key is written as the task's file under /work. Returns the list of result dicts, in order."""
        docs = self.render(values)
        cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-export"))
        cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-export-scripts"))
        sd = self.tmp / f"scripts-{work}"
        shutil.rmtree(sd, ignore_errors=True)
        sd.mkdir()
        for n, body in cm["data"].items():
            (sd / n).write_text(self.export_script(n, body))
            (sd / n).chmod(0o644)
        sd.chmod(0o755)
        wd = self.tmp / work
        if wd.exists():
            sh("docker", "run", "--rm", "-v", f"{self.tmp}:/host", "--entrypoint", "rm", CLIENT, "-rf", f"/host/{work}")
        (wd / "q").mkdir(parents=True)
        wd.chmod(0o777)
        (wd / "q").chmod(0o777)
        c = next(c for c in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"] if c["name"] == "ship")
        lines = []
        for e in c["env"]:
            v = e["value"] if "value" in e else {"accessKeyId": self.write_key, "secretAccessKey": self.write_secret}[e["valueFrom"]["secretKeyRef"]["key"]]
            lines.append(f"{e['name']}={v}")
        envf = self.tmp / f"{work}.env"
        envf.write_text("\n".join(lines) + "\n")
        envf.chmod(0o600)
        name = f"ax-alone-{uuid.uuid4().hex[:6]}"
        self.created.append(("container", name))
        cmd = ["docker", "run", "-d", "--name", name, "--network", self.net, "--env-file", str(envf), "-v", f"{sd}:/scripts:ro", "-v", f"{wd}:/work",
               "--user", "65534:65534", "--read-only", "--cap-drop", "ALL", "--entrypoint", c["command"][0], c["image"], *c["command"][1:]]
        sh(*cmd)
        out = []
        try:
            for _ in range(600):
                if (wd / "ship.ready").exists():
                    break
                time.sleep(0.2)
            for i, t in enumerate(tasks, 1):
                t = dict(t)
                content = t.pop("content", None)
                if content is not None:
                    (wd / f"f{i}").write_bytes(content)
                    (wd / f"f{i}").chmod(0o666)
                    t.setdefault("file", f"/work/f{i}")
                    t.setdefault("bytes", str(len(content)))
                    t.setdefault("sha256", hashlib.sha256(content).hexdigest())
                text = "".join(f"{k}={v}\n" for k, v in t.items())
                (wd / "q" / f"{i:06d}.tmp").write_text(text)
                (wd / "q" / f"{i:06d}.tmp").rename(wd / "q" / f"{i:06d}.task")
                res = wd / "q" / f"{i:06d}.result"
                for _ in range(600):
                    if res.exists():
                        break
                    time.sleep(0.2)
                out.append(dict(l.split("=", 1) for l in res.read_text().splitlines() if "=" in l) if res.exists() else {})
        finally:
            sh("docker", "rm", "-f", "-v", name, check=False)
        return out

    def term_after(self, count, names, ship_err, grace=30):
        """As the kubelet does at a Job's time limit: TERM to both containers once the store container has reported `count` objects, and KILL after `grace` seconds.
        self.term_at is the time of the TERM."""
        for _ in range(6000):
            try:
                if ship_err.read_text().count("ship: put ") >= count:
                    break
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        self.term_at = time.time()
        self.line_at = None
        for n in names.values():
            sh("docker", "kill", "--signal=TERM", n, check=False)
        threading.Timer(grace, lambda: [sh("docker", "kill", n, check=False) for n in names.values()]).start()
        # The time the producer's last line itself appeared in its output (polled every 50 ms), apart from when the container ended.
        out = ship_err.with_name(ship_err.name.replace("-ship.err", "-produce.out"))
        for _ in range(int((grace + 15) / 0.05)):
            try:
                if "krateo.audit.export" in out.read_text():
                    self.line_at = time.time()
                    break
            except FileNotFoundError:
                pass
            time.sleep(0.05)

    def kill_after(self, count, names, ship_err):
        """Kill both containers once the store container has reported `count` objects written (its stderr has one line per object)."""
        for _ in range(6000):
            try:
                if ship_err.read_text().count("ship: put ") >= count:
                    break
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        for n in names.values():
            sh("docker", "kill", n, check=False)
