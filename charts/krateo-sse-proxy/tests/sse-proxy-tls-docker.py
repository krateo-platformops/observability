#!/usr/bin/env python3
"""krateo-sse-proxy against a ClickHouse that has ONLY the encrypted ports (9440 and 8443) and a test CA: the chart's own rendered container does its real work.

Usage (a machine with docker, helm 3, openssl, python3-yaml; not the Mac): sse-proxy-tls-docker.py <repo> [--results DIR]

What is the chart's and what is the test's:
  * the chart is rendered with clickhouse.tls.enabled (url https://<alias>:8443, the CA ConfigMap name) and its container is started the way the pod spec says:
    its image, its env (CLICKHOUSE_URL, SSL_CERT_FILE), its volume mounts. The proxy's own program is unchanged: its ClickHouse client is Go's default transport.
  * not the chart's, said here: the ClickHouse login is the test server's default user with an empty password; the key set that checks the token and a small
    Kubernetes API stand-in are one http server on the docker network (JWT_JWKS_URL replaces the URL derived from URL_AUTHN, KUBERNETES_API_URL points at the
    stand-in); the token is signed by a key made here (RS256, kid, exp). The chart's own render has RBAC scoping ON, so the proxy asks the API at start and per
    request: the stand-in answers exactly the two calls the 1.11.1 source makes (POST /apis/authorization.k8s.io/v1/subjectaccessreviews and GET
    /api/v1/namespaces): the test person may see namespace "proof" (created an hour ago) and not "other". Events of "other" are inserted too and must NOT come back.
The proof: (1) N events are inserted into otel_logs (tag in the message) over the encrypted port; GET /events with the signed token returns exactly those N, and
the server counts the same N; (2) the server's query_log shows the proxy's HTTP queries (interface 2) with is_secure = 1 and no query of any client with is_secure = 0
(the only ones left out: the server's own AsyncInsertFlush with no client name, and an empty user); (3) the same proxy with a wrong CA: /events answers an error and
returns no event, and the proxy's log names the certificate; (4) the same proxy with the switch off against the same server cannot connect (control: the plain
port does not exist, so a green run above was not the plain port).
"""
import base64, json, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.request, urllib.error
import yaml
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

args = sys.argv[1:]
ROOT = pathlib.Path(args[0]).resolve()
RES = pathlib.Path(args[args.index("--results") + 1]) if "--results" in args else pathlib.Path(tempfile.mkdtemp(prefix="sseproxy-results-"))
WORK = pathlib.Path(tempfile.mkdtemp(prefix="sseproxy-work-"))
EMPTY = tempfile.mkdtemp(prefix="sseproxy-cwd-")
RES.mkdir(parents=True, exist_ok=True)
FAILS = []
LOG = (RES / "run.log").open("a")
NET, SRV, JWKS, PROXY = "sseproxy-net", "sseproxy-server", "sseproxy-jwks", "sseproxy-proxy"
ALIAS = "krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc"
N = 30
OTHER = 5   # events of a namespace the test person may NOT see: they must never come back
TAG = str(int(time.time()))
PORT = 18080


def log(m):
    print(m, flush=True)
    LOG.write(m + "\n")
    LOG.flush()


def sh(cmd, check=True, timeout=None, input_=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=EMPTY, timeout=timeout, input=input_)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), "timeout")
    if check and p.returncode != 0:
        raise SystemExit(f"{' '.join(cmd[:4])} failed rc={p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return p


def check(ok, what):
    log(("PASS " if ok else "FAIL ") + what)
    if not ok:
        FAILS.append(what)


def shipped_server_image():
    v = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    img = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    return f"{img.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{img['tag']}"


CH_IMAGE = os.environ.get("CH_IMAGE") or shipped_server_image()


def q(sql, check_=True):
    p = sh(["docker", "exec", SRV, "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost", "-q", sql], check=check_)
    return p.stdout.strip()


def make_ca(d, name):
    d.mkdir(parents=True, exist_ok=True)
    sh(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"), "-days", "2", "-subj", f"/CN={name}"])


def start_server(ca):
    pki = WORK / "pki"
    pki.mkdir()
    sh(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(pki / "server.key"), "-out", str(pki / "server.csr"), "-subj", "/CN=clickhouse"])
    (pki / "san.cnf").write_text("subjectAltName=" + ",".join(f"DNS:{h}" for h in (ALIAS, "localhost", SRV)) + "\n")
    sh(["openssl", "x509", "-req", "-in", str(pki / "server.csr"), "-CA", str(ca / "ca.crt"), "-CAkey", str(ca / "ca.key"), "-CAcreateserial", "-out", str(pki / "server.crt"), "-days", "2", "-extfile", str(pki / "san.cnf")])
    shutil.copy(ca / "ca.crt", pki / "ca.crt")
    (pki / "client.xml").write_text("<clickhouse><openSSL><client><caConfig>/pki/ca.crt</caConfig><verificationMode>strict</verificationMode></client></openSSL></clickhouse>")
    cfgd, usersd = WORK / "config.d", WORK / "users.d"
    cfgd.mkdir(), usersd.mkdir()
    (cfgd / "tls.xml").write_text("""<clickhouse>
  <tcp_port remove="1"/><http_port remove="1"/><interserver_http_port remove="1"/><mysql_port remove="1"/><postgresql_port remove="1"/>
  <tcp_port_secure>9440</tcp_port_secure><https_port>8443</https_port>
  <listen_host>0.0.0.0</listen_host>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode>
    <loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions><preferServerCiphers>true</preferServerCiphers></server></openSSL>
</clickhouse>""")
    (usersd / "open.xml").write_text("<clickhouse><users><default><password></password><networks><ip>::/0</ip></networks></default></users></clickhouse>")
    os.chmod(WORK, 0o755)  # mkdtemp makes it 0700
    for p in WORK.rglob("*"):
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    # The key belongs to the server's own user (uid 101 in the image), mode 600, set from inside a throwaway container.
    sh(["docker", "run", "--rm", "-u", "0", "-v", f"{pki}:/pki", "--entrypoint", "sh", CH_IMAGE, "-c", "chown 101:101 /pki/server.key && chmod 600 /pki/server.key"])
    sh(["docker", "network", "rm", NET], check=False)
    sh(["docker", "network", "create", NET])
    sh(["docker", "rm", "-f", SRV], check=False)
    sh(["docker", "run", "-d", "--user", "101:101", "--name", SRV, "--network", NET, "--network-alias", ALIAS, "-v", f"{pki}:/pki:ro",
        "-v", f"{cfgd}/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro", "-v", f"{usersd}/open.xml:/etc/clickhouse-server/users.d/open.xml:ro",
        "--entrypoint", "clickhouse-server", CH_IMAGE, "--config-file=/etc/clickhouse-server/config.xml"])
    for _ in range(90):
        if q("SELECT 1", check_=False) == "1":
            return True
        time.sleep(2)
    log("---- the test ClickHouse does not answer on 9440; docker logs tail:\n" + sh(["docker", "logs", "--tail", "40", SRV], check=False).stderr[-2500:])
    log("err.log tail:\n" + sh(["docker", "exec", SRV, "sh", "-c", "tail -n 40 /var/log/clickhouse-server/clickhouse-server.err.log 2>&1"], check=False).stdout[-3000:])
    return False


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token_and_jwks():
    """An RSA key made here; the key set (one RSA key, kid) and an RS256 token with sub, groups and exp, signed with openssl."""
    d = WORK / "jwt"
    d.mkdir()
    sh(["openssl", "genrsa", "-out", str(d / "k.pem"), "2048"])
    mod = sh(["openssl", "rsa", "-in", str(d / "k.pem"), "-noout", "-modulus"]).stdout.strip().split("=")[1]
    n = bytes.fromhex(mod)
    jwks = {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": "tlsproof", "n": b64u(n), "e": b64u((65537).to_bytes(3, "big"))}]}
    (d / "jwks.json").write_text(json.dumps(jwks))
    head = b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "tlsproof"}).encode())
    now = int(time.time())
    body = b64u(json.dumps({"sub": "tls-proof", "groups": ["proof"], "iat": now, "nbf": now - 5, "exp": now + 3600}).encode())
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(d / "k.pem")], input=f"{head}.{body}".encode(), capture_output=True, check=True).stdout
    (d / "serve.py").write_text("""import http.server, json, time
CREATED = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 3600))
class H(http.server.BaseHTTPRequestHandler):
    def _send(self, obj):
        b = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith('/api/v1/namespaces'):
            print('K8S list namespaces', flush=True)
            self._send({'kind': 'NamespaceList', 'metadata': {}, 'items': [{'metadata': {'name': n, 'creationTimestamp': CREATED}} for n in ('proof', 'other', 'kube-system')]})
        else:
            self._send(open('/j/jwks.json', 'rb').read())
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        ra = body.get('spec', {}).get('resourceAttributes', {})
        ns = ra.get('namespace', '')
        allowed = ns == 'proof'   # cluster-wide (empty namespace) and every other namespace: no
        print('K8S SAR namespace=%r verb=%s resource=%s allowed=%s' % (ns, ra.get('verb'), ra.get('resource'), allowed), flush=True)
        self._send({'apiVersion': 'authorization.k8s.io/v1', 'kind': 'SubjectAccessReview', 'status': {'allowed': allowed}})
    def log_message(self, *a): pass
http.server.HTTPServer(('0.0.0.0', 8000), H).serve_forever()
""")
    for p in d.rglob("*"):
        p.chmod(0o755 if p.is_dir() else 0o644)
    d.chmod(0o755)
    sh(["docker", "rm", "-f", JWKS], check=False)
    sh(["docker", "run", "-d", "--name", JWKS, "--network", NET, "--network-alias", "jwks", "-v", f"{d}:/j:ro", "python:3.12-slim", "python3", "/j/serve.py"])
    return f"{head}.{body}.{b64u(sig)}"


def render(tls_on, ca_name="internal-ca"):
    vals = {"clickhouse": {"tls": {"enabled": tls_on, "url": f"https://{ALIAS}:8443", "caConfigMap": {"name": ca_name}}}} if tls_on else {}
    f = WORK / f"vals-{int(tls_on)}.yaml"
    f.write_text(yaml.safe_dump(vals))
    out = sh(["helm", "template", "t", str(ROOT / "charts/krateo-sse-proxy"), "-n", "ns", "-f", str(f)]).stdout
    dep = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "Deployment")
    return dep["spec"]["template"]["spec"]


def start_proxy(label, pod, ca_dir, extra_env=None):
    """The chart's container, started as the pod spec says: image, env, mounts; the CA ConfigMap volume is a host folder holding ca.crt."""
    c = pod["containers"][0]
    vols = {}
    for v in pod.get("volumes", []):
        d = WORK / f"vol-{label}-{v['name']}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        if "configMap" in v:
            (d / v["configMap"].get("items", [{"path": "ca.crt"}])[0]["path"]).write_text((ca_dir / "ca.crt").read_text())
        for p in [d, *d.rglob("*")]:
            p.chmod(0o755 if p.is_dir() else 0o644)
        vols[v["name"]] = d
    envs = []
    for e in c.get("env", []):
        if "value" in e:
            envs += ["-e", f"{e['name']}={e['value']}"]
        elif "secretKeyRef" in (e.get("valueFrom") or {}):
            envs += ["-e", f"{e['name']}=" + ("default" if "user" in e["valueFrom"]["secretKeyRef"]["key"].lower() else "")]
    for k, v in {"JWT_JWKS_URL": "http://jwks:8000/jwks.json", "KUBERNETES_API_URL": "http://jwks:8000", "LOG_LEVEL": "debug", **(extra_env or {})}.items():
        envs += ["-e", f"{k}={v}"]
    mounts = []
    for m in c.get("volumeMounts", []):
        if m["name"] in vols:
            mounts += ["-v", f"{vols[m['name']]}:{m['mountPath']}:ro"]
    sh(["docker", "rm", "-f", PROXY], check=False)
    ro = ["--read-only", "--tmpfs", "/tmp"] if (c.get("securityContext") or {}).get("readOnlyRootFilesystem") else []
    sh(["docker", "run", "-d", "--name", PROXY, "--network", NET, "--user", "65532:65532", *ro, "-p", f"127.0.0.1:{PORT}:8080", *envs, *mounts, c["image"], *(c.get("args") or [])])
    for _ in range(40):
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=3).status == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    log(f"the proxy ({label}) does not answer /health; its log:\n" + sh(["docker", "logs", "--tail", "30", PROXY], check=False).stderr[-2500:])
    return False


def get_events(token):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/events?window=1h", headers={"Authorization": f"Bearer {token}"})
    try:
        r = urllib.request.urlopen(req, timeout=20)
        return r.status, json.loads(r.read() or b"[]"), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, [], dict(e.headers)
    except Exception as e:  # noqa: BLE001  (no proxy there, a reset, a timeout: a line, not a traceback)
        log(f"GET /events did not get an answer: {type(e).__name__}: {e}")
        return 0, [], {}


def mine(rows):
    return [r for r in rows if TAG in str(r.get("message", "")) and "-other-" not in str(r.get("message", ""))]


def others(rows):
    return [r for r in rows if "-other-" in str(r.get("message", ""))]


INSECURE_SQL = ("SELECT query_kind, client_name, user, count() FROM system.query_log WHERE type = 'QueryFinish' AND is_secure = 0 AND event_time > now() - 3600 "
                "AND NOT (query_kind = 'AsyncInsertFlush' AND client_name = '') AND user != '' AND query NOT LIKE '%system.query_log%' "
                "GROUP BY query_kind, client_name, user ORDER BY 4 DESC FORMAT TSV")


def main():
    for t in ("docker", "helm", "openssl"):
        if not shutil.which(t):
            raise SystemExit(f"{t} is needed")
    # a leftover of an earlier run (a container or the network) must not decide this one
    sh(["docker", "rm", "-f", PROXY, JWKS, SRV], check=False)
    sh(["docker", "network", "rm", NET], check=False)
    ca_good, ca_bad = WORK / "ca-good", WORK / "ca-bad"
    make_ca(ca_good, "test-ca")
    make_ca(ca_bad, "other-ca")
    if not start_server(ca_good):
        raise SystemExit("the test ClickHouse did not start")
    token = make_token_and_jwks()
    q("CREATE TABLE otel_logs (Timestamp DateTime64(9), TimestampTime DateTime DEFAULT toDateTime(Timestamp), Body String, "
      "LogAttributes Map(String, String), ResourceAttributes Map(String, String)) ENGINE = MergeTree ORDER BY Timestamp")
    for i in range(N + OTHER):
        ns, msg = ("proof", f"sse-tls-{TAG}-{i}") if i < N else ("other", f"sse-tls-{TAG}-other-{i}")
        body = json.dumps({"object": {"reason": f"Proof{i}", "message": msg, "type": "Normal", "involvedObject": {"kind": "Pod", "name": f"p{i}", "namespace": ns, "apiVersion": "v1", "uid": f"u{i}"}, "source": {"component": "proof"}}})
        q("INSERT INTO otel_logs (Timestamp, Body, LogAttributes, ResourceAttributes) VALUES (now64(9), '" + body.replace("'", "\\'") + "', map('krateo.io/composition-id', 'c1'), map('telemetry.source', 'k8s-events', 'k8s.namespace.name', '" + ns + "'))")
    stored = int(q(f"SELECT count() FROM otel_logs WHERE Body LIKE '%sse-tls-{TAG}-%'"))
    check(stored == N + OTHER, f"the server holds the {N} + {OTHER} inserted events (over the encrypted port): {stored}")
    log(f"server image {CH_IMAGE}")

    # 1. right CA
    pod = render(True)
    envn = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
    check(envn.get("CLICKHOUSE_URL", "").startswith("https://") and envn.get("SSL_CERT_FILE") == "/etc/clickhouse-ca/ca.crt", f"the chart's container: CLICKHOUSE_URL {envn.get('CLICKHOUSE_URL')}, SSL_CERT_FILE {envn.get('SSL_CERT_FILE')}")
    check(start_proxy("good", pod, ca_good), "the proxy starts with the chart's own env and mounts (right CA)")
    t0 = sh(["docker", "exec", SRV, "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "-q", "SELECT now()"]).stdout.strip()
    st, rows, hdr = get_events(token)
    got = mine(rows)
    log(f"/events right CA: status {st}, {len(rows)} rows, {len(got)} of ours, X-Events-Status {hdr.get('X-Events-Status')}")
    check(st == 200 and len(got) == N and len({r['message'] for r in got}) == N, f"right CA: GET /events with the signed token returns exactly the {N} events of the namespace the person may see, each message once")
    check(len(others(rows)) == 0, f"right CA: none of the {OTHER} events of the namespace the person may not see comes back (scoping really filters)")
    klog = sh(["docker", "logs", JWKS], check=False)
    kl = (klog.stdout or "") + (klog.stderr or "")
    check("K8S SAR namespace='proof'" in kl and "K8S list namespaces" in kl, "the proxy asked the Kubernetes API stand-in (access reviews and the namespace list), as the chart's scoping does")
    q("SYSTEM FLUSH LOGS", check_=False)
    http_rows = q(f"SELECT is_secure, count() FROM system.query_log WHERE type = 'QueryFinish' AND interface = 2 AND query LIKE '%otel_logs%' AND event_time >= toDateTime('{t0}') - 120 GROUP BY is_secure ORDER BY is_secure FORMAT TSV")
    log("the proxy's HTTP queries on otel_logs by is_secure: " + http_rows.replace("\n", " | "))
    sec = {l.split("\t")[0]: int(l.split("\t")[1]) for l in http_rows.splitlines() if l}
    check(sec.get("1", 0) >= 1 and sec.get("0", 0) == 0, "the proxy's HTTP queries on otel_logs: at least one, all with is_secure = 1")
    ins = q(INSECURE_SQL, check_=False)
    check(ins == "", "no query of any client came in unencrypted (left out: the server's own AsyncInsertFlush with no client name, and an empty user)" + ("" if ins == "" else f": {ins}"))
    (RES / "proxy-right.log").write_text(sh(["docker", "logs", PROXY], check=False).stderr[-20000:])

    # 2. wrong CA
    sh(["docker", "rm", "-f", PROXY], check=False)
    check(start_proxy("bad", render(True), ca_bad), "the proxy starts with a wrong CA (control)")
    time.sleep(4)
    st, rows, hdr = get_events(token)
    log(f"/events wrong CA: status {st}, {len(rows)} rows")
    check(len(mine(rows)) == 0, f"wrong CA: no event of ours is returned ({len(mine(rows))})")
    check(st != 200 or hdr.get("X-Events-Status") not in (None, "complete"), f"wrong CA: the answer is not a complete 200 (status {st}, X-Events-Status {hdr.get('X-Events-Status')})")
    time.sleep(3)
    plog = sh(["docker", "logs", PROXY], check=False).stderr
    (RES / "proxy-wrong-ca.log").write_text(plog[-20000:])
    check(bool(re.search(r"x509|unknown authority|certificate", plog, re.I)), "wrong CA: the proxy's log names the certificate")

    # 3. switch off, same server: the plain port does not exist
    sh(["docker", "rm", "-f", PROXY], check=False)
    ok = start_proxy("off", render(False), ca_good)
    st, rows, hdr = get_events(token) if ok else (0, [], {})
    check(len(mine(rows)) == 0, f"control: with the switch off against a server that has only encrypted ports, no event is returned ({len(mine(rows))})")
    sh(["docker", "rm", "-f", PROXY, JWKS, SRV], check=False)
    sh(["docker", "network", "rm", NET], check=False)
    log(f"\n{len(FAILS)} FAIL" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
