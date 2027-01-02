"""A lab for the krateo-store-backup docker tests: a real ClickHouse server, a real S3 server (MinIO), and the chart's own
scripts run the way the CronJob runs them (three containers, one shared /work, the CronJob's own environment).

Nothing here is a test by itself; backup-flow-docker.py, backup-prune-docker.py, backup-secrets-docker.py and
backup-alerts-docker.py use it. Keys are generated at run time and never printed.

Needs docker, helm, PyYAML.
"""
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.request
import uuid

import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

ROOT = pathlib.Path(__file__).resolve().parents[3]
CHART = pathlib.Path(os.environ.get("STORE_BACKUP_CHART", ROOT / "charts/krateo-store-backup"))
VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
OBS = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())["clickstack"]["clickhouse"]["cluster"]["spec"]
SERVER = "clickhouse/clickhouse-server:" + OBS["containerTemplate"]["image"]["tag"]
CLIENT = f"{VALUES['image']['clickhouse']['repository']}:{VALUES['image']['clickhouse']['tag']}"
S3CLI = f"{VALUES['image']['s3cli']['repository']}:{VALUES['image']['s3cli']['tag']}"
# MinIO upstream no longer publishes images to Docker Hub or quay.io; this is the same server, built by Chainguard.
MINIO = "cgr.dev/chainguard/minio@sha256:c20251e189233dc49ed79646784d8ffa01ce5571f9a77754d2a53af0447ab904"
MC = "cgr.dev/chainguard/minio-client@sha256:42e12600bb3c827e81f6d65edd19d1f627f781963c614061b8b00d4453b02a86"  # MinIO admin client, same builder



def grant_statement(user=None, databases=(), tables=()):
    """The ONE statement the README gives for the backup user (users.d reads a single grants item). The flow test proves each
    part is needed and that the whole is enough: BACKUP and SELECT on what the sets back up, WRITE on the S3 source (BACKUP TO
    S3), READ on it for an incremental (base_backup is read), and SELECT on system.backups (the run reads its own status)."""
    on = [f"BACKUP, SELECT ON {d}.*" for d in databases] + [f"BACKUP, SELECT ON {t}" for t in tables]
    return "GRANT " + ", ".join(on + ["READ, WRITE ON S3", "SELECT ON system.backups"]) + (f" TO {user}" if user else "")

BUCKET = "backups"

# The profile of the platform's `backup` user (krateo-observability values, users.backup and profiles.backup): the tests run as a
# user with exactly this profile and its constraints, so a clash with it shows up in CI and not on a cluster at night.
BACKUP_PROFILE = {
    "readonly": 0, "max_execution_time": 21600, "max_threads": 4, "max_concurrent_queries_for_user": 8, "max_memory_usage": 2147483648,
    "constraints": {"max_execution_time": {"max": 21600}, "max_threads": {"max": 4}, "max_concurrent_queries_for_user": {"const": True},
                    "max_memory_usage": {"max": 2147483648}},
}


# One-node Keeper inside the server and the macros a Replicated database needs: what a single-replica test server needs.
KEEPER_XML = """<clickhouse>
  <keeper_server>
    <tcp_port>9181</tcp_port><server_id>1</server_id>
    <log_storage_path>/var/lib/clickhouse/coordination/log</log_storage_path>
    <snapshot_storage_path>/var/lib/clickhouse/coordination/snapshots</snapshot_storage_path>
    <raft_configuration><server><id>1</id><hostname>localhost</hostname><port>9234</port></server></raft_configuration>
  </keeper_server>
  <zookeeper><node><host>localhost</host><port>9181</port></node></zookeeper>
  <macros><shard>01</shard><replica>r1</replica></macros>
</clickhouse>
"""


# Macros only: a server that can name a Replicated table's paths but has no Keeper to create it in.
MACROS_XML = """<clickhouse><macros><shard>01</shard><replica>r1</replica></macros></clickhouse>
"""


def sh(*a, check=True, input=None, **k):
    r = subprocess.run(list(a), capture_output=True, text=True, input=input, **k)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(a[:6])} failed ({r.returncode}): {(r.stderr or r.stdout)[-600:]}")
    return r


# The manifest digest of each tag the chart has used for the AWS CLI image, the same on public.ecr.aws and on Docker Hub. A new tag
# in values.yaml needs its line here, or a run that has to use the mirror stops (the mirror's digest is then compared with nothing).
S3CLI_DIGESTS = {"2.44.2": "sha256:8e55a5c3781f1955396e0192a05385a2f654796a17f77dee5180ea34a7dac315"}


def ensure_s3cli():
    """Pull the chart's AWS CLI image. The registry it comes from (public.ecr.aws) refuses an anonymous client over a data limit
    ("Data limit exceeded"), which CI runners sometimes hit. ONLY for that refusal the same image is pulled from its mirror on
    Docker Hub and tagged with the chart's name, after both manifests are shown to have the same digest. Any other error fails.
    One attempt each: no retry loop. The chart still renders the public.ecr.aws name."""
    if sh("docker", "image", "inspect", S3CLI, check=False).returncode == 0:
        return
    r = sh("docker", "pull", "--quiet", S3CLI, check=False)
    if r.returncode == 0:
        return
    err = (r.stderr or "") + (r.stdout or "")
    if "data limit exceeded" not in err.lower():
        raise RuntimeError(f"pulling {S3CLI} failed, and not for a data limit: {err[-400:]}")
    mirror = "docker.io/amazon/aws-cli:" + S3CLI.rsplit(":", 1)[1]

    def digest(ref):
        out = sh("docker", "buildx", "imagetools", "inspect", ref, "--format", "{{.Manifest.Digest}}", check=False)
        return out.stdout.strip() if out.returncode == 0 else None
    # While the registry refuses, it refuses the manifest too, so the chart image's digest is read live when it can be and
    # otherwise taken from the table above (the digest of that tag, checked against the registry when it was written).
    d_chart, d_mirror = digest(S3CLI) or S3CLI_DIGESTS.get(S3CLI.rsplit(":", 1)[1]), digest(mirror)
    print(f"INFO  {S3CLI} refused for a data limit; digests: chart image {d_chart}, mirror {d_mirror}", flush=True)
    if not d_chart or d_chart != d_mirror:
        raise RuntimeError(f"cannot use the mirror: its digest ({d_mirror}) is not the chart image's ({d_chart})")
    sh("docker", "pull", "--quiet", mirror)
    sh("docker", "tag", mirror, S3CLI)


class Checks:
    def __init__(self):
        self.fails = 0

    def __call__(self, ok, what, detail=""):
        self.fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {what}{'' if ok else '  ' + str(detail)[:600]}", flush=True)
        if not ok and os.environ.get("FAIL_FAST"):
            # A mutation run needs only to see the first assertion break; the lab is torn down by the test's finally.
            raise SystemExit(f"FAIL_FAST: {what}")
        return ok


class Lab:
    def __init__(self, databases=("appdb",), tables=(), user="backup_user", store=True, replicated=False, profile=None, dash=False):
        tag = uuid.uuid4().hex[:8]
        self.net, self.srv, self.s3 = f"sb-{tag}", f"sb-ch-{tag}", f"sb-s3-{tag}"
        # A generated secret that starts with "-" is read as an option by a program that takes it as an argument (one in 64 of token_urlsafe's): the lab's secrets
        # carry a fixed first character so that it is stable, and `dash=True` makes the store key and secret and the ClickHouse passwords START with "-" on purpose,
        # because a real password can look like that and the shipped scripts must take it (backup-secrets-docker.py).
        d = "-" if dash else ""
        self.root_key, self.root_secret = d + "r" + secrets.token_hex(6), (d or "s") + secrets.token_urlsafe(24)
        self.ch_admin_pw = d + secrets.token_hex(12)
        self.user, self.user_pw = user, d + secrets.token_hex(12)
        self.databases, self.tables, self.store = list(databases), list(tables), store
        self.replicated, self.bucket = replicated, BUCKET
        self.profile = {**BACKUP_PROFILE, **(profile or {})}
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="sb-lab-"))
        self.tmp.chmod(0o755)
        self.created = []
        self.port = None
        self.endpoint = f"http://{self.s3}:9000"

    # -- lifecycle ---------------------------------------------------------------------------------------------------
    def start(self, grants=True):
        ensure_s3cli()
        sh("docker", "network", "create", self.net)
        self.created.append(("network", self.net))
        if self.store:
            # Without its web console, which nobody opens here: the console takes a random port, and the server ends when that port is in use.
            sh("docker", "run", "-d", "--name", self.s3, "--network", self.net, "-p", "127.0.0.1::9000", "--tmpfs", "/data",
               "-e", "MINIO_BROWSER=off", "-e", f"MINIO_ROOT_USER={self.root_key}", "-e", f"MINIO_ROOT_PASSWORD={self.root_secret}", MINIO, "server", "/data")
            self.created.append(("container", self.s3))
        # The backup user is defined the way krateo-observability defines its users: in users.d, with ONE grants item.
        import hashlib
        usersd = self.tmp / "users.yaml"
        usersd.write_text(yaml.safe_dump({"profiles": {"backup_profile": self.profile},
                                          "users": {self.user: {"password_sha256_hex": hashlib.sha256(self.user_pw.encode()).hexdigest(), "profile": "backup_profile",
                          "grants": [{"query": grant_statement(None, self.databases, self.tables)}] if grants else []}}}))
        usersd.chmod(0o644)
        extra = []
        if self.replicated:
            kc = self.tmp / "keeper.xml"
            kc.write_text(KEEPER_XML)
            kc.chmod(0o644)
            extra = ["-v", f"{kc}:/etc/clickhouse-server/config.d/keeper.xml:ro"]
        sh("docker", "run", "-d", "--name", self.srv, "--network", self.net, *extra, "-v", f"{usersd}:/etc/clickhouse-server/users.d/backup.yaml:ro", "-e", "CLICKHOUSE_USER=admin",
           "-e", f"CLICKHOUSE_PASSWORD={self.ch_admin_pw}", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", SERVER)
        self.created.append(("container", self.srv))
        if self.store:
            self.port = sh("docker", "port", self.s3, "9000/tcp").stdout.split(":")[-1].strip()
            last = ""
            for _ in range(120):
                try:
                    if urllib.request.urlopen(f"http://127.0.0.1:{self.port}/minio/health/ready", timeout=2).status == 200:
                        break
                except Exception as e:
                    last = str(e)[:200]
                    time.sleep(1)
            else:
                raise RuntimeError(f"the object store was not ready after 120 s: {last}")
        for _ in range(120):
            if self.ch("SELECT 1", check=False) == "1":
                break
            time.sleep(1)
        else:
            raise RuntimeError("ClickHouse did not answer SELECT 1 within 120 s")
        if self.store:
            self.aws("s3api", "create-bucket", "--bucket", BUCKET)

    def stop(self):
        for kind, name in reversed(self.created):
            if kind == "container":
                sh("docker", "rm", "-f", "-v", name, check=False)
            else:
                sh("docker", "network", "rm", name, check=False)
        if self.tmp.exists():
            sh("docker", "run", "--rm", "-v", f"{self.tmp}:/host", "--entrypoint", "sh", CLIENT, "-c", "rm -rf /host/work-* 2>/dev/null; true", check=False)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- ClickHouse and the store ------------------------------------------------------------------------------------
    def ch(self, q, user=None, pw=None, check=True):
        user, pw = (user or "admin"), (pw or (self.ch_admin_pw if not user else self.user_pw))
        r = sh("docker", "exec", self.srv, "clickhouse-client", "--user", user, f"--password={pw}", "-q", q, check=False)
        if r.returncode != 0:
            if check:
                raise RuntimeError(f"clickhouse: {r.stderr[-400:]}")
            return "ERR " + (re.search(r"Code: (\d+)", r.stderr) or re.search(r"(.*)", r.stderr)).group(1)[:60]
        return r.stdout.strip()

    def aws(self, *args, key=None, secret=None, check=True, stdin=None):
        key, secret = key or self.root_key, secret or self.root_secret
        env = self.tmp / "aws.env"
        env.write_text(f"AWS_ACCESS_KEY_ID={key}\nAWS_SECRET_ACCESS_KEY={secret}\nAWS_EC2_METADATA_DISABLED=true\nAWS_DEFAULT_REGION=us-east-1\n"
                       "AWS_REQUEST_CHECKSUM_CALCULATION=when_required\nAWS_RESPONSE_CHECKSUM_VALIDATION=when_required\n")
        env.chmod(0o600)
        cmd = ["docker", "run", "--rm", "-i", "--network", self.net, "--env-file", str(env), "-v", f"{self.tmp}:/host", S3CLI,
               "--endpoint-url", self.endpoint, *args]
        return sh(*cmd, check=check, input=stdin)

    def mc(self, *args, check=True, stdin=None):
        """The MinIO admin client, as the root user, against this lab's store. The alias comes from the environment (MC_HOST_l), never from `alias set`: a key or secret that starts
        with "-" would be read there as an option and mc would print its help text."""
        env = self.tmp / "mc"
        env.mkdir(exist_ok=True)
        env.chmod(0o777)
        host = self.endpoint.replace("://", f"://{self.root_key}:{self.root_secret}@", 1)
        base = ["docker", "run", "--rm", "-i", "--network", self.net, "-v", f"{env}:/mc", "-v", f"{self.tmp}:/host", "-e", "MC_CONFIG_DIR=/mc", "-e", f"MC_HOST_l={host}", MC]
        # The store must answer to the admin client before anything else runs: wait for it, and fail with ITS error (never the key or the secret).
        last = ""
        for _ in range(30):
            r = sh(*base, "admin", "info", "l", check=False)
            if r.returncode == 0:
                break
            last = self.mc_error(r.stderr or r.stdout)
            time.sleep(1)
        else:
            raise RuntimeError(f"the admin client got no answer from the store in 30 s: {last}")
        return sh(*base, *args, check=check, input=stdin)

    def mc_error(self, text):
        """What mc said, short and without secrets: the END of a help text is worthless, so a help text gives its first ERROR line or its beginning."""
        text = text.replace(self.root_secret, "[secret]").replace(self.root_key, "[key]")
        lines = [" ".join(l.split()) for l in text.splitlines() if l.strip()]
        if "USAGE" in text or len(text) > 400:
            err = next((l for l in lines if "ERROR" in l or "error" in l.lower()), "")
            return (err or " ".join(lines))[:400]
        return " ".join(lines)[-400:]

    def make_user(self, name, actions, bucket=None, prefix="*"):
        """A store user with exactly `actions` on the bucket (bucket-level actions) and its objects. Returns (key, secret)."""
        bucket = bucket or self.bucket
        bucket_level = {"s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads", "s3:ListBucketVersions", "s3:GetBucketVersioning"}
        stmts = []
        b = [a for a in actions if a in bucket_level]
        o = [a for a in actions if a not in bucket_level]
        if b:
            stmts.append({"Effect": "Allow", "Action": b, "Resource": [f"arn:aws:s3:::{bucket}"]})
        if o:
            stmts.append({"Effect": "Allow", "Action": o, "Resource": [f"arn:aws:s3:::{bucket}/{prefix}"]})
        pol = {"Version": "2012-10-17", "Statement": stmts}
        (self.tmp / f"{name}.json").write_text(json.dumps(pol))
        key, secret = "u" + secrets.token_hex(6), "s" + secrets.token_hex(16)
        self.mc("admin", "policy", "create", "l", name, f"/host/{name}.json")
        self.mc("admin", "user", "add", "l", key, secret)
        self.mc("admin", "policy", "attach", "l", name, "--user", key)
        return key, secret, pol

    def keys(self, prefix=""):
        r = self.aws("s3api", "list-objects-v2", "--bucket", self.bucket, "--prefix", prefix, "--query", "Contents[].Key", "--output", "json")
        return [k for k in (json.loads(r.stdout or "null") or [])]

    def get(self, key):
        return self.aws("s3", "cp", f"s3://{self.bucket}/{key}", "-").stdout

    def put(self, key, body):
        p = self.tmp / "put.bin"
        p.write_text(body)
        self.aws("s3api", "put-object", "--bucket", self.bucket, "--key", key, "--body", "/host/put.bin")

    def image_path(self, image):
        if not hasattr(self, "_paths"):
            self._paths = {}
        if image not in self._paths:
            self._paths[image] = sh("docker", "run", "--rm", "--entrypoint", "printenv", image, "PATH").stdout.strip()
        return self._paths[image]

    # -- the chart's scripts, run the way the CronJob runs them ------------------------------------------------------
    def render(self, values):
        vf = self.tmp / "values.yaml"
        vf.write_text(yaml.safe_dump(values))
        out = sh("helm", "template", "t", str(CHART), "-f", str(vf)).stdout
        return [d for d in yaml.safe_load_all(out) if d]

    def sets_values(self, sets, **extra):
        v = {"s3": {"endpoint": self.endpoint, "bucket": self.bucket, "prefix": "pre"},
             "credentials": {"existingSecret": {"name": "s3keys"}},
             "clickhouse": {"host": self.srv, "user": self.user, "credentialsSecret": {"name": "chcreds"}},
             "networkPolicy": {"enabled": False}, "pollSeconds": 1, "sets": sets}
        for k, val in extra.items():
            v[k] = val
        return v

    def run(self, docs, set_name, key=None, secret=None, ch_pw=None, env_extra=None, watch=None, shims=None, stage_env=None, allow_retries=False, extra_mounts=None, job=None):
        """Run one CronJob of the render as three containers. Returns (exit code of the last, the three outputs, the run line or None).
        watch(stage, container name, process) is called while a stage runs. shims: a directory of wrapper scripts put first on PATH
        (the secrets test records every argument vector of clickhouse-client and aws with them). extra_mounts: container name -> a list of docker arguments
        (the TLS test mounts the CA and the client config the chart's volumes name, into the backup container only). job: "cleanup" for a frequent set's clean-up CronJob."""
        cj = next(d for d in docs if d["kind"] == "CronJob" and d["metadata"]["labels"].get("krateo.io/backup-set") == set_name and d["metadata"]["labels"].get("krateo.io/backup-job") == job)
        vol = next(v for v in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["volumes"] if v["name"] == "scripts")["configMap"]["name"]
        cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == vol)  # the scripts THIS job mounts
        tag = uuid.uuid4().hex[:6]
        sd = self.tmp / f"scripts-{tag}"
        sd.mkdir()
        for n, body in cm["data"].items():
            (sd / n).write_text(body)
        sd.chmod(0o755)
        for f in sd.iterdir():
            f.chmod(0o644)
        # One work directory per call (two sets may run at once). The stages run as another user (65534): on Linux the files they
        # leave are not ours to delete, so the lab's teardown removes the directories as root.
        work = self.tmp / f"work-{tag}"
        work.mkdir()
        work.chmod(0o777)
        pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        secrets_by = {"s3keys": {"accessKeyId": key or self.root_key, "secretAccessKey": secret or self.root_secret},
                      "chcreds": {"username": self.user, "password": ch_pw or self.user_pw}}
        outs, rc = [], 0
        for c in pod.get("initContainers", []) + pod["containers"]:
            envf = self.tmp / f"{tag}-{c['name']}.env"
            lines = []
            for e in c["env"]:
                if "value" in e:
                    v = e["value"]
                else:
                    ref = e["valueFrom"]["secretKeyRef"]
                    v = secrets_by[ref["name"]][ref["key"]]
                lines.append(f"{e['name']}={v}")
            # short pauses between the chart's store attempts, so a retrying run does not slow a suite
            lines.append("STORE_RETRY_PAUSE=1")
            for k, v in {**(env_extra or {}), **((stage_env or {}).get(c["name"]) or {})}.items():
                lines.append(f"{k}={v}")
            if shims:
                lines.append("PATH=/shim:" + self.image_path(c["image"]))
            envf.write_text("\n".join(lines) + "\n")
            envf.chmod(0o600)
            name = f"sb-run-{uuid.uuid4().hex[:6]}"
            cmd = ["docker", "run", "--rm", "--name", name, "--network", self.net, "--user", "65534:65534", "--read-only", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "--env-file", str(envf), "-v", f"{sd}:/scripts:ro", "-v", f"{work}:/work",
                   *(["-v", f"{shims}:/shim:ro"] if shims else []),
                   *((extra_mounts or {}).get(c["name"], [])),
                   "--entrypoint", c["command"][0], c["image"], *c["command"][1:]]
            if watch:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                watch(c["name"], name, p)
                o, _ = p.communicate()
                r = subprocess.CompletedProcess(cmd, p.returncode, o, "")
            else:
                r = sh(*cmd, check=False)
            outs.append((c["name"], r.returncode, (r.stdout or "") + (r.stderr or "")))
            rc = r.returncode
        text = "\n".join(o for _, _, o in outs)
        line = None
        for ln in text.splitlines():
            if ln.startswith(('{"event":"krateo.backup.run"', '{"event":"krateo.backup.cleanup"')):
                line = json.loads(ln)
        self.last_work = work
        if line and line.get("store_retries", 0) > 0 and not allow_retries:
            # A run that needed the chart's store retry is a defect to be explained, even though it succeeded: fail the suite, with the evidence.
            print(f"DIAG  set {set_name}: store_retries={line['store_retries']}: {line}", flush=True)
            for n, code, o in outs:
                print(f"DIAG  stage {n} exit {code}: {o[-2500:]!r}", flush=True)
            if self.store:
                print("DIAG  store log:", sh("docker", "logs", "--tail", "60", self.s3, check=False).stderr[-3000:], flush=True)
            raise RuntimeError(f"set {set_name}: the run needed {line['store_retries']} store retries on a store that was not made to fail")
        if line and line.get("result") == "failed" and line.get("reason") in ("store_unreachable", "clickhouse_unreachable", "metadata_failed", "store_credentials"):
            # A run that could not reach a server is a defect until its cause is known: keep every stage's output and the store's log.
            print(f"DIAG  set {set_name}: {line}", flush=True)
            for n, code, o in outs:
                print(f"DIAG  stage {n} exit {code}: {o[-1500:]!r}", flush=True)
            dl = work / "detail.txt"
            print(f"DIAG  detail.txt: {dl.read_text()[-1500:]!r}" if dl.exists() else "DIAG  no detail.txt", flush=True)
            if self.store:
                print("DIAG  store log:", sh("docker", "logs", "--tail", "40", self.s3, check=False).stderr[-2500:], flush=True)
        return rc, outs, line
