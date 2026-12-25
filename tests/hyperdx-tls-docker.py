#!/usr/bin/env python3
"""HyperDX over the encrypted ClickHouse port (hyperdxClickhouse.tls), changed over off -> on -> off -> on with queries counted in the server every time.

Usage (a machine with docker, helm 3, python3-yaml; not the Mac): hyperdx-tls-docker.py <repo> [--results DIR]

What is the chart's own and what is the test's:
  * the chart is rendered twice (switch off, switch on) and the HyperDX pod is started the way the rendered Deployment says: each init container, then the app, with
    their image, command, env (Secrets and ConfigMaps resolved from the same render), and the CA ConfigMap as a directory. A pod is "rolled" like a Deployment does it:
    the new pod's init containers run first, the old pod keeps serving until the new one answers, then it is stopped.
  * not the chart's, said here: MongoDB is a plain mongo container without a login (MONGO_URI is the test's); the ClickHouse `app` password is a fixed test value
    written into the connection Secret's JSON (a render makes a new random one each time, a cluster keeps one); OTEL_SDK_DISABLED=true; WEBHOOK_HOSTNAME_ALLOWLIST
    names the test's receiver; the test server keeps the plain ports (8123, 9000) in the first phase, as a platform does while it is changed over, and loses them in the last.
  * MongoDB is read from a separate throwaway container (never inside mongod), with the HyperDX image's own driver. No password is ever printed.
What is counted (every number comes from the server's system.query_log, user `app`, by a marker in log_comment):
  1. a missing CA file is only a warning for Node (NODE_EXTRA_CA_CERTS names a file that is not there: the process starts and exits 0).
  2. A  switch off, right CA: N queries through HyperDX's own API (/clickhouse-proxy) return N markers; the server saw N queries with is_secure = 0; the stored host is http :8123.
  3. B  switch on, WRONG CA: the new pod's init container does not finish and its log names the certificate; the stored host is UNCHANGED; the old pod still answers N queries.
  4. C  switch on, right CA: the new pod passes, the stored host is https :8443, N queries return N markers, the server saw N with is_secure = 1 and none with 0.
     A query loop runs through the API during the roll and counts failed queries.
  5. D  off again (stored host http :8123 again, is_secure = 0), E  on again (https again, is_secure = 1), each counted, each with the loop.
  6. an alert (a saved search, count above the threshold on made-up rows, notification to the test's receiver): the receiver gets the notification, and the server saw at least
     one query of that alert's source table by `app` with is_secure = 1 and none with 0 (the alert checks run inside the HyperDX pod, which has the CA).
  7. G  the plain ports are closed in the server: the same count with the pod that is running (is_secure = 1: there is no other port).
  8. users, connections and saved searches in MongoDB are the same number before and after.
"""
import json, os, pathlib, re, shutil, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error, base64
import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

args = sys.argv[1:]
ROOT = pathlib.Path(args[0]).resolve()
RES = pathlib.Path(args[args.index("--results") + 1]) if "--results" in args else pathlib.Path(tempfile.mkdtemp(prefix="hdxtls-results-"))
WORK = pathlib.Path(tempfile.mkdtemp(prefix="hdxtls-work-"))
EMPTY = tempfile.mkdtemp(prefix="hdxtls-cwd-")
RES.mkdir(parents=True, exist_ok=True)
FAILS = []
LOG = (RES / "run.log").open("a")
NET, SRV, MONGO, RECV = "hdxtls-net", "hdxtls-ch", "hdxtls-mongo", "hdxtls-recv"
CH_HOST = "krateo-clickstack-clickhouse-clickhouse-headless"
APP_PW = "test-app-" + base64.b32encode(os.urandom(10)).decode().lower()
N = int(os.environ.get("QUERIES", "30"))
CHART = ROOT / "charts/krateo-observability"
RUN = base64.b32encode(os.urandom(4)).decode().lower()


def log(m):
    print(m, flush=True)
    LOG.write(m + "\n")
    LOG.flush()


def sh(cmd, check=True, timeout=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=EMPTY, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, 124, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), "timeout")
    if check and p.returncode != 0:
        raise SystemExit(f"{' '.join(cmd[:4])} failed rc={p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return p


def check(ok, what):
    log(("PASS " if ok else "FAIL ") + what)
    if not ok:
        FAILS.append(what)


def rm_all():
    names = sh(["docker", "ps", "-aq", "--filter", "name=hdxtls-"], check=False).stdout.split()
    if names:
        sh(["docker", "rm", "-f", *names], check=False)
    sh(["docker", "network", "rm", NET], check=False)


# ---- the chart, rendered -------------------------------------------------------------------------------------------------
def render(on):
    cmd = ["helm", "template", "t", str(CHART), "-n", "ns"]
    for f in sorted((CHART / "ci").glob("*.yaml")) if (CHART / "ci").is_dir() else []:
        cmd += ["-f", str(f)]
    if on:
        vf = pathlib.Path(tempfile.mkdtemp()) / "on.yaml"
        # the switch AND the pod annotation the chart asks for with it (its value is the port): the rendered change is what restarts the pod
        vf.write_text(yaml.safe_dump({"hyperdxClickhouse": {"tls": {"enabled": True}}, "clickstack": {"hyperdx": {"deployment": {"podAnnotations": {"krateo.io/clickhouse-tls": "8443"}}}}}))
        cmd += ["-f", str(vf)]
    p = sh(cmd)
    return [d for d in yaml.safe_load_all(p.stdout) if d]


DOCS = {False: render(False), True: render(True)}


def find(docs, kind, name):
    for d in docs:
        if d["kind"] == kind and d["metadata"]["name"] == name:
            return d
    raise SystemExit(f"{kind}/{name} is not in the render")


def deployment(docs):
    for d in docs:
        if d["kind"] == "Deployment" and any(c["name"] == "wait-for-clickhouse-connection" for c in d["spec"]["template"]["spec"].get("initContainers", [])):
            return d["spec"]["template"]["spec"]
    raise SystemExit("no HyperDX deployment in the render")


def template_of(docs):
    for d in docs:
        if d["kind"] == "Deployment" and any(c["name"] == "wait-for-clickhouse-connection" for c in d["spec"]["template"]["spec"].get("initContainers", [])):
            return json.dumps(d["spec"]["template"], sort_keys=True)
    raise SystemExit("no HyperDX deployment in the render")


def secret_value(docs, name, key):
    return base64.b64decode(find(docs, "Secret", name)["data"][key]).decode()


APP_IMAGE = deployment(DOCS[False])["containers"][0]["image"]
CH_IMAGE = os.environ.get("CH_IMAGE")
if not CH_IMAGE:
    v = yaml.safe_load((CHART / "values.yaml").read_text())
    img = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    CH_IMAGE = f"{img.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{img['tag']}"
MONGO_IMAGE = os.environ.get("MONGO_IMAGE", "mongo:5.0.32")
SIDE_IMAGE = os.environ.get("SIDE_IMAGE", "python:3.12-alpine")


# ---- the server, a CA, MongoDB, a receiver ---------------------------------------------------------------------------------
def make_ca(d, cn):
    d.mkdir(parents=True, exist_ok=True)
    sh(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"), "-days", "2", "-subj", f"/CN={cn}"])


GOOD_CA, WRONG_CA = WORK / "ca-good", WORK / "ca-wrong"


def server_config(plain):
    """The test ClickHouse. plain=True keeps 8123 and 9000 beside 8443 and 9440 (a platform in the middle of the change-over); False has only the secure ports."""
    cfgd = WORK / "config.d"
    cfgd.mkdir(exist_ok=True)
    ports = "<tcp_port>9000</tcp_port><http_port>8123</http_port>" if plain else "<tcp_port remove=\"1\"/><http_port remove=\"1\"/>"
    (cfgd / "tls.xml").write_text(f"""<clickhouse>
  <interserver_http_port remove="1"/><mysql_port remove="1"/><postgresql_port remove="1"/>
  {ports}
  <tcp_port_secure>9440</tcp_port_secure><https_port>8443</https_port>
  <listen_host>0.0.0.0</listen_host>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode>
    <loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions><preferServerCiphers>true</preferServerCiphers></server></openSSL>
</clickhouse>""")


def start_server(plain):
    pki, usersd = WORK / "pki", WORK / "users.d"
    if not pki.exists():
        pki.mkdir()
        usersd.mkdir()
        sh(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(pki / "server.key"), "-out", str(pki / "server.csr"), "-subj", "/CN=clickhouse"])
        (pki / "san.cnf").write_text("subjectAltName=DNS:" + ",DNS:".join([CH_HOST, SRV, "localhost"]) + "\n")
        sh(["openssl", "x509", "-req", "-in", str(pki / "server.csr"), "-CA", str(GOOD_CA / "ca.crt"), "-CAkey", str(GOOD_CA / "ca.key"), "-CAcreateserial", "-out", str(pki / "server.crt"), "-days", "2", "-extfile", str(pki / "san.cnf")])
        shutil.copy(GOOD_CA / "ca.crt", pki / "ca.crt")
        (pki / "client.xml").write_text("<clickhouse><openSSL><client><caConfig>/pki/ca.crt</caConfig><verificationMode>strict</verificationMode></client></openSSL></clickhouse>")
        (usersd / "users.xml").write_text(f"<clickhouse><users><default><password></password><networks><ip>::/0</ip></networks><access_management>1</access_management></default>"
                                          f"<app><password>{APP_PW}</password><networks><ip>::/0</ip></networks><grants><query>GRANT ALL ON *.*</query></grants></app></users></clickhouse>")
        os.chmod(WORK, 0o755)
        for p in WORK.rglob("*"):
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
        sh(["docker", "run", "--rm", "-u", "0", "-v", f"{pki}:/pki", "--entrypoint", "sh", CH_IMAGE, "-c", "chown 101:101 /pki/server.key && chmod 600 /pki/server.key"])
    server_config(plain)
    for p in (WORK / "config.d").rglob("*"):
        os.chmod(p, 0o644)
    sh(["docker", "rm", "-f", SRV], check=False)
    sh(["docker", "run", "-d", "--user", "101:101", "--name", SRV, "--network", NET, "--network-alias", CH_HOST, "-v", f"{pki}:/pki:ro",
        "-v", f"{WORK}/config.d/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro", "-v", f"{usersd}/users.xml:/etc/clickhouse-server/users.d/users.xml:ro",
        "--entrypoint", "clickhouse-server", CH_IMAGE, "--config-file=/etc/clickhouse-server/config.xml"])
    for _ in range(90):
        if chq("SELECT 1", check_=False) == "1":
            return
        time.sleep(2)
    raise SystemExit("the test ClickHouse does not answer on 9440: " + sh(["docker", "logs", "--tail", "30", SRV], check=False).stderr[-1500:])


def chq(sql, check_=True, user=None):
    cmd = ["docker", "exec", SRV, "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost"]
    if user:
        cmd += ["--user", user[0], "--password", user[1]]
    p = sh(cmd + ["-q", sql], check=check_)
    return p.stdout.strip()


def start_mongo():
    sh(["docker", "run", "-d", "--name", MONGO, "--network", NET, "--network-alias", "krateo-clickstack-mongodb-svc", MONGO_IMAGE, "--bind_ip_all"])
    ping = "const { MongoClient } = require('mongodb'); (async () => { const c = new MongoClient(process.env.MONGO_URI, { serverSelectionTimeoutMS: 3000 }); await c.connect(); await c.db().command({ ping: 1 }); console.log('PONG'); await c.close(); })().catch(() => process.exit(1));"
    for _ in range(60):
        if "PONG" in node_in_image(ping, timeout=30).stdout:
            return
        time.sleep(2)
    raise SystemExit("mongo does not answer: " + sh(["docker", "logs", "--tail", "20", MONGO], check=False).stderr[-600:])


MONGO_URI = f"mongodb://{MONGO}:27017/hyperdx"


def node_in_image(script, extra_env=None, timeout=120):
    """A throwaway container of the HyperDX image that runs one node script with the image's own mongodb driver (the way the chart's init containers do)."""
    env = [x for k, v in (extra_env or {}).items() for x in ("-e", f"{k}={v}")]
    return sh(["docker", "run", "--rm", "--network", NET, "-w", "/app", "-e", f"MONGO_URI={MONGO_URI}", *env, "--entrypoint", "node", APP_IMAGE, "-e", script], check=False, timeout=timeout)


READ_MONGO = """
const { MongoClient } = require('mongodb');
(async () => {
  const c = new MongoClient(process.env.MONGO_URI); await c.connect(); const db = c.db();
  const conns = await db.collection('connections').find({}, { projection: { host: 1, username: 1, name: 1 } }).toArray();
  const out = { users: await db.collection('users').countDocuments({}), connections: conns.map(x => ({ host: x.host, username: x.username, name: x.name })),
                savedsearches: await db.collection('savedsearches').countDocuments({}) };
  console.log('RESULT ' + JSON.stringify(out)); await c.close();
})().catch(e => { console.log('ERROR ' + (e.codeName || e.name)); process.exit(1); });
"""


def mongo_state():
    p = node_in_image(READ_MONGO)
    for line in p.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[7:])
    raise SystemExit("could not read MongoDB: " + (p.stdout + p.stderr)[-400:])


class Stop(Exception):
    """The run cannot go on (the sign-in does not work): one red line, not the checks that would follow."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The login answers with a redirect to the front end; the cookie is on that answer and the redirect itself goes nowhere in this test."""

    def redirect_request(self, *a, **k):
        return None


# ---- a pod, started the way the rendered Deployment says -------------------------------------------------------------------
class Pod:
    def __init__(self, tag, on, ca_dir, port):
        self.tag, self.on, self.ca_dir, self.port = tag, on, ca_dir, port
        self.docs = DOCS[on]
        self.spec = deployment(self.docs)
        self.names = []
        # No cookie jar: HyperDX sets the session cookie with `Domain=` the host of FRONTEND_URL (api-app.ts, sess.cookie.domain), and a jar
        # drops it when the test talks to 127.0.0.1. The test keeps the `connect.sid` pair itself and sends it back as a header.
        self.sid = None
        self.last = {"status": None, "location": None, "cookie": None, "body": ""}
        self.opener = urllib.request.build_opener(NoRedirect)

    # env of one container, resolved from the same render (a test value only where the header says so)
    def env_of(self, c):
        env = {}
        for ef in c.get("envFrom", []):
            ref = ef.get("configMapRef") or ef.get("secretRef")
            kind = "ConfigMap" if "configMapRef" in ef else "Secret"
            d = find(self.docs, kind, ref["name"])
            for k, v in (d.get("data") or {}).items():
                env[k] = base64.b64decode(v).decode() if kind == "Secret" else v
        order = []
        for e in c.get("env", []):
            if "value" in e:
                val = e["value"]
            else:
                vf = e["valueFrom"]
                if "secretKeyRef" in vf:
                    r = vf["secretKeyRef"]
                    val = secret_value(self.docs, r["name"], r["key"])
                    if (r["name"], r["key"]) == ("hyperdx-clickhouse-connections", "connections.json"):
                        j = json.loads(val)
                        for x in j:
                            x["password"] = APP_PW
                        val = json.dumps(j)
                    if (r["name"], r["key"]) == ("mongodb-hyperdx-credentials", "uri"):
                        val = MONGO_URI
                elif "configMapKeyRef" in vf:
                    r = vf["configMapKeyRef"]
                    val = find(self.docs, "ConfigMap", r["name"])["data"][r["key"]]
                elif "fieldRef" in vf:
                    val = "127.0.0.1"
                else:
                    raise SystemExit(f"env {e['name']} has a source this test does not know")
            for k, v in env.items():  # $(VAR) from the entries before it
                val = val.replace(f"$({k})", v)
            env[e["name"]] = val
            order.append(e["name"])
        env["OTEL_SDK_DISABLED"] = "true"
        env["WEBHOOK_HOSTNAME_ALLOWLIST"] = RECV
        env["MONGO_URI"] = MONGO_URI
        return env

    def docker_args(self, c, name):
        a = ["docker", "run", "--name", name, "--network", NET]
        if c.get("workingDir"):
            a += ["-w", c["workingDir"]]
        for k, v in self.env_of(c).items():
            a += ["-e", f"{k}={v}"]
        vols = {v["name"]: v for v in self.spec.get("volumes", [])}
        for m in c.get("volumeMounts", []):
            v = vols[m["name"]]
            if "configMap" in v:  # the ConfigMap as files; an absent optional ConfigMap is an empty directory
                a += ["-v", f"{self.ca_dir}:{m['mountPath']}:ro"]
        return a

    def run_inits(self, timeout=240):
        """Run the init containers in order. Returns (ok, log of the last one that did not finish)."""
        for c in self.spec.get("initContainers", []):
            name = f"hdxtls-{self.tag}-{c['name']}"
            self.names.append(name)
            a = self.docker_args(c, name) + [c["image"]]
            if c.get("command"):
                a = a[:-1] + ["--entrypoint", c["command"][0], c["image"], *c["command"][1:], *c.get("args", [])]
            t0 = time.time()
            p = subprocess.Popen(a, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=EMPTY)
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                sh(["docker", "kill", name], check=False)
                out, _ = p.communicate()
                return False, out
            (RES / f"{self.tag}-{c['name']}.log").write_text(out)
            if p.returncode != 0:
                return False, out
        return True, ""

    def start_app(self):
        c = [x for x in self.spec["containers"] if x["name"] == "app"][0]
        name = f"hdxtls-{self.tag}-app"
        self.names.append(name)
        a = self.docker_args(c, name)
        a[2:2] = ["-d", "-p", f"127.0.0.1:{self.port}:8000"]
        sh(a + [c["image"]])
        last = "no answer yet"
        for _ in range(120):
            try:
                r = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/ready", timeout=3)
                last = f"/ready answered {r.status}"
                if r.status == 200:
                    return True
            except urllib.error.HTTPError as e:
                last = f"/ready answered {e.code}"
            except Exception as e:  # noqa: BLE001
                last = f"/ready: {type(e).__name__}"
            time.sleep(2)
        self.why = f"the app waited for GET /ready to answer 200 for 240 s; last answer: {last}"
        log(f"pod {self.tag}: not ready ({self.why}); log tail: " + sh(["docker", "logs", "--tail", "30", name], check=False).stdout[-1500:])
        return False

    def stop(self):
        for n in self.names:
            sh(["docker", "rm", "-f", n], check=False)

    # ---- HyperDX's own API
    def api(self, method, path, body=None, headers=None, raw=False):
        h = dict(headers or {})
        if self.sid:
            h.setdefault("Cookie", f"connect.sid={self.sid}")
        data = None
        if body is not None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json" if not isinstance(body, str) else "text/plain")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=h)
        try:
            r = self.opener.open(req, timeout=20)
            st, hd, txt = r.status, r.headers, r.read().decode()
        except urllib.error.HTTPError as e:
            st, hd, txt = e.code, e.headers, e.read().decode()
        except Exception as e:  # noqa: BLE001
            self.last = {"status": 0, "location": None, "cookie": None, "body": type(e).__name__}
            return 0, f"{type(e).__name__}"
        sc = hd.get_all("Set-Cookie") or []
        m = next((re.match(r"connect\.sid=([^;]+)", c) for c in sc if c.startswith("connect.sid=")), None)
        if m:
            self.sid = m.group(1)
        self.last = {"status": st, "location": hd.get("Location"), "cookie": bool(sc), "body": txt[:120]}
        return st, txt

    def login(self):
        """True when a session is held and /connections answers 200 with it. What it saw is in self.last (status, Location, whether a cookie came; never its value)."""
        st, _ = self.api("POST", "/login/password", {"email": EMAIL, "password": PASSWORD})
        seen = dict(self.last)
        loc = seen["location"] or ""
        if st not in (200, 301, 302, 303, 307, 308) or re.search(r"err=|/login", loc):
            self.why = f"login answered {st}, Location {seen['location']!r}, cookie sent: {seen['cookie']}, body {seen['body']!r}"
            return False
        st2, _ = self.api("GET", "/connections")
        if st2 != 200:
            self.why = (f"login answered {st}, Location {seen['location']!r}, cookie sent: {seen['cookie']}; "
                        f"then /connections answered {st2} (session held: {self.sid is not None})")
            return False
        self.why = ""
        return True

    def connection_id(self):
        st, txt = self.api("GET", "/connections")
        if st != 200:
            return None
        cs = json.loads(txt)
        return cs[0]["id"] if cs else None

    def query(self, conn_id, sql):
        return self.api("POST", "/clickhouse-proxy/", sql, headers={"x-hyperdx-connection-id": conn_id})


EMAIL, PASSWORD = "tester@example.invalid", "Test-pass-12345!"
PORTS = iter(range(18000, 18100))
CURRENT = {"pod": None, "conn": None}


# ---- counting --------------------------------------------------------------------------------------------------------------
def count_step(label, step, expect_secure):
    """N distinct markers through HyperDX's API: N answers, and the server's own count of them by is_secure."""
    pod, conn = CURRENT["pod"], CURRENT["conn"]
    ok = 0
    bad = []
    for i in range(N):
        marker = f"hdxtls-{RUN}-{step}-{i}"
        st, txt = pod.query(conn, f"SELECT '{marker}' AS m SETTINGS log_comment='{marker}' FORMAT TabSeparated")
        if st == 200 and txt.strip() == marker:
            ok += 1
        else:
            bad.append((st, txt[:100]))
    chq("SYSTEM FLUSH LOGS")
    row = chq(f"SELECT countIf(is_secure = 1), countIf(is_secure = 0), uniqExact(log_comment) FROM system.query_log WHERE type = 'QueryFinish' AND user = 'app' AND log_comment LIKE 'hdxtls-{RUN}-{step}-%'")
    sec, plain, uniq = [int(x) for x in row.split("\t")]
    log(f"{label}: answers {ok}/{N}; server saw {uniq} distinct markers: is_secure=1: {sec}, is_secure=0: {plain}" + (f"; first failures {bad[:2]}" if bad else ""))
    want_sec, want_plain = (N, 0) if expect_secure else (0, N)
    check(ok == N and uniq == N and sec == want_sec and plain == want_plain, f"{label}: {N} queries answered, counted in the server with is_secure={'1' if expect_secure else '0'} only")


class Loop(threading.Thread):
    """Queries through the API all the time; counts the ones that failed. The pod it uses is the one that serves (CURRENT)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.stop_ = False
        self.ok = self.fail = 0
        self.failures = []
        self.n = 0

    def run(self):
        while not self.stop_:
            pod, conn = CURRENT["pod"], CURRENT["conn"]
            self.n += 1
            marker = f"hdxtls-{RUN}-loop-{self.n}"
            st, txt = pod.query(conn, f"SELECT '{marker}' AS m FORMAT TabSeparated")
            if st == 200 and txt.strip() == marker:
                self.ok += 1
            else:
                self.fail += 1
                self.failures.append((round(time.time() - STARTED_AT, 1), st, txt[:80]))
            time.sleep(0.4)


def roll(tag, on, ca_dir, init_timeout=None):
    """Start a new pod; the old one serves until the new one answers, then it is stopped. Returns the new pod, or None when its init containers did not finish."""
    pod = Pod(tag, on, ca_dir, next(PORTS))
    old = CURRENT["pod"]
    if old is not None:
        # What Kubernetes does: a Deployment makes a new pod only when its pod TEMPLATE changed. The run proves that the rendered change is one, not a restart made by hand.
        check(template_of(old.docs) != template_of(pod.docs), f"{tag}: the rendered pod template differs from the running pod's (so the upgrade itself starts the new pod)")
    ok, out = pod.run_inits(timeout=init_timeout or int(os.environ.get("INIT_WAIT", "240")))
    if not ok:
        return pod, out
    if not pod.start_app():
        return pod, "the app did not become ready: " + pod.why
    if not pod.login():
        raise Stop(f"{tag}: the pod is ready but the sign-in fails: {pod.why}")
    old = CURRENT["pod"]
    CURRENT["conn"] = pod.connection_id() or CURRENT["conn"]
    CURRENT["pod"] = pod
    if old:
        time.sleep(3)   # the Service takes the old pod out of its endpoints before the pod ends: requests that are on it finish
        old.stop()
    return pod, ""


def stored_host():
    s = mongo_state()
    return [c["host"] for c in s["connections"]], s


# ---- the run ---------------------------------------------------------------------------------------------------------------
STARTED_AT = time.time()
try:
    rm_all()
    sh(["docker", "network", "create", NET])
    for img in (APP_IMAGE, CH_IMAGE, MONGO_IMAGE, SIDE_IMAGE):
        p = sh(["docker", "pull", "-q", img], check=False)
        if p.returncode != 0:
            raise SystemExit(f"cannot pull {img}: {p.stderr[-200:]}")
    make_ca(GOOD_CA, "hdxtls-good-ca")
    make_ca(WRONG_CA, "hdxtls-wrong-ca")
    start_server(plain=True)
    chq("CREATE TABLE default.hdxtls_logs (Timestamp DateTime64(9), Body String) ENGINE = MergeTree ORDER BY Timestamp")
    start_mongo()

    # 1. a CA file that is not there is a warning for Node, not an error
    p = sh(["docker", "run", "--rm", "-e", "NODE_EXTRA_CA_CERTS=/etc/clickhouse-ca/ca.crt", "--entrypoint", "node", APP_IMAGE, "-e", "console.log('started')"], check=False)
    check(p.returncode == 0 and "started" in p.stdout, f"Node starts with NODE_EXTRA_CA_CERTS naming a file that is not there (rc {p.returncode}); what it says: {(p.stderr or '').strip()[:160]!r}")

    # A. switch off, right CA, an installation with a user, a stored connection and a saved search
    ca_good_dir = WORK / "cm-good"
    ca_good_dir.mkdir()
    shutil.copy(GOOD_CA / "ca.crt", ca_good_dir / "ca.crt")
    ca_wrong_dir = WORK / "cm-wrong"
    ca_wrong_dir.mkdir()
    shutil.copy(WRONG_CA / "ca.crt", ca_wrong_dir / "ca.crt")
    pod1 = Pod("p1", False, ca_good_dir, next(PORTS))
    ok, out = pod1.run_inits(timeout=240)
    check(ok, "A: the init containers of the first pod (switch off) finish")
    check(pod1.start_app(), "A: the first pod is ready")
    st, txt = pod1.api("POST", "/register/password", {"email": EMAIL, "password": PASSWORD, "confirmPassword": PASSWORD})
    check(st == 200, f"A: a user is registered through the API ({st})")
    ok = pod1.login()
    check(ok, "A: the user logs in" + ("" if ok else f" ({pod1.why})"))
    if not ok:
        raise Stop("A: sign-in fails, nothing after it can be read: " + pod1.why)
    CURRENT.update(pod=pod1, conn=pod1.connection_id())
    check(CURRENT["conn"] is not None, "A: HyperDX stored a connection for the new team")
    st, txt = pod1.api("POST", "/sources", {"kind": "log", "name": "hdxtls", "connection": CURRENT["conn"], "from": {"databaseName": "default", "tableName": "hdxtls_logs"},
                                            "timestampValueExpression": "Timestamp", "defaultTableSelectExpression": "Timestamp, Body", "bodyExpression": "Body"})
    check(st == 200, f"A: a source on the test table is created ({st}) {'' if st == 200 else txt[:200]}")
    src = json.loads(txt).get("id") or json.loads(txt).get("_id") if st == 200 else None
    st, txt = pod1.api("POST", "/saved-search", {"name": "a note", "select": "Timestamp, Body", "where": "", "whereLanguage": "sql", "source": src, "tags": []})
    check(st == 200, f"A: a saved search (the user's note) is stored ({st})")
    ssid = (json.loads(txt).get("id") or json.loads(txt).get("_id")) if st == 200 else None
    hosts, before = stored_host()
    log(f"A: stored connections before: {before['connections']}, users {before['users']}, saved searches {before['savedsearches']}")
    check(hosts == [f"http://{CH_HOST}:8123"], f"A: the stored host is http :8123 ({hosts})")
    count_step("A  switch off", "a", expect_secure=False)

    loop = Loop()
    loop.start()
    time.sleep(2)

    # B. switch on, WRONG CA: the init container must not finish, the stored host stays, the old pod answers
    pod2, out = roll("p2", True, ca_wrong_dir, init_timeout=int(os.environ.get("WRONG_CA_WAIT", "45")))
    check(out != "" and pod2 is not None and CURRENT["pod"] is pod1, "B: the new pod (switch on, wrong CA) does not finish its init container and does not replace the old pod")
    tail = out[-600:]
    log("B: the init container's log ends: " + " | ".join(tail.strip().splitlines()[-3:]))
    check(re.search(r"certificate|CERT|SIGNATURE", tail, re.I) is not None, "B: the log names the certificate")
    check(APP_PW not in out and "password" not in tail.lower().replace("credential", ""), "B: the log prints no password")
    hosts, _ = stored_host()
    check(hosts == [f"http://{CH_HOST}:8123"], f"B: the stored host is UNCHANGED ({hosts})")
    pod2.stop()
    count_step("B  old pod after the wrong-CA attempt", "b", expect_secure=False)

    # C. switch on, right CA
    pod3, out = roll("p3", True, ca_good_dir)
    check(out == "", f"C: the new pod (switch on, right CA) is ready {out[-200:]}")
    hosts, _ = stored_host()
    check(hosts == [f"https://{CH_HOST}:8443"], f"C: the stored host is https :8443 ({hosts})")
    count_step("C  switch on", "c", expect_secure=True)

    # D. off again
    pod4, out = roll("p4", False, ca_good_dir)
    check(out == "", f"D: the new pod (switch off) is ready {out[-200:]}")
    hosts, _ = stored_host()
    check(hosts == [f"http://{CH_HOST}:8123"], f"D: the stored host is http :8123 again ({hosts})")
    count_step("D  switch off again", "d", expect_secure=False)

    # E. on again
    pod5, out = roll("p5", True, ca_good_dir)
    check(out == "", f"E: the new pod (switch on) is ready {out[-200:]}")
    hosts, _ = stored_host()
    check(hosts == [f"https://{CH_HOST}:8443"], f"E: the stored host is https :8443 again ({hosts})")
    count_step("E  switch on again", "e", expect_secure=True)

    loop.stop_ = True
    loop.join(timeout=10)
    log(f"loop: {loop.ok} answered, {loop.fail} failed in {round(time.time() - STARTED_AT)} s; failures: {loop.failures[:10]}")
    check(loop.ok > 20, "the query loop ran through the changes")
    check(loop.fail == 0, f"the query loop failed {loop.fail} time(s) over the changes on, off, on (aim: 0)")

    # F. alert: made-up rows, a saved-search alert, a notification to the test's receiver; counted in the server (still with the plain ports there)
    recv_dir = WORK / "recv"
    recv_dir.mkdir()
    os.chmod(recv_dir, 0o777)
    recv_py = ("import http.server\n"
               "class H(http.server.BaseHTTPRequestHandler):\n"
               "    def do_POST(self):\n"
               "        n = int(self.headers.get('content-length') or 0); b = self.rfile.read(n)\n"
               "        open('/out/hits.log','ab').write(b + b'\\n'); self.send_response(200); self.end_headers(); self.wfile.write(b'ok')\n"
               "    def log_message(self, *a): pass\n"
               "http.server.HTTPServer(('0.0.0.0', 8080), H).serve_forever()\n")
    sh(["docker", "run", "-d", "--name", RECV, "--network", NET, "-v", f"{recv_dir}:/out", SIDE_IMAGE, "python", "-c", recv_py])
    cur = CURRENT["pod"]
    st, txt = cur.api("POST", "/webhooks", {"name": "receiver", "service": "generic", "url": f"http://{RECV}:8080/hook", "body": "{\"text\": \"{{title}}\"}"})
    check(st == 200, f"alert: a webhook to the test receiver is created ({st}) {'' if st == 200 else txt[:200]}")
    whid = (json.loads(txt).get("data") or {}).get("_id") or (json.loads(txt).get("data") or {}).get("id") if st == 200 else None
    chq("INSERT INTO default.hdxtls_logs SELECT now64(9) - number, 'made-up row' FROM numbers(50)")
    st, txt = cur.api("POST", "/alerts", {"source": "saved_search", "savedSearchId": ssid, "interval": "1m", "threshold": 1, "thresholdType": "above",
                                          "channel": {"type": "webhook", "webhookId": whid}, "name": "hdxtls alert", "message": "made-up rows"})
    check(st == 200, f"alert: the alert is created ({st}) {'' if st == 200 else txt[:300]}")
    t1 = time.time()
    t1_epoch = int(t1) - 5
    got = False
    while time.time() - t1 < int(os.environ.get("ALERT_WAIT", "420")):
        chq("INSERT INTO default.hdxtls_logs SELECT now64(9) - number, 'made-up row' FROM numbers(20)")
        hits = recv_dir / "hits.log"
        if hits.exists() and hits.stat().st_size > 0:
            got = True
            break
        time.sleep(15)
    check(got, f"alert: the receiver got a notification ({round(time.time() - t1)} s)")
    chq("SYSTEM FLUSH LOGS")
    row = chq(f"SELECT countIf(is_secure = 1), countIf(is_secure = 0) FROM system.query_log WHERE type = 'QueryFinish' AND user = 'app' AND query LIKE '%hdxtls_logs%' AND log_comment NOT LIKE 'hdxtls-%' AND event_time >= toDateTime({t1_epoch})")
    sec, plain = [int(x) for x in row.split("\t")]
    log(f"alert: queries of the alert's table by app: is_secure=1: {sec}, is_secure=0: {plain}")
    check(sec >= 1 and plain == 0, "alert: the server saw at least one query of the alert's source table with is_secure = 1 and none with 0")
    check(mongo_state()["savedsearches"] == before["savedsearches"], "the number of saved searches is the same after the alert (the alert is an alert, not a search)")

    # G. the plain ports closed, the same pod counted again
    start_server(plain=False)
    time.sleep(5)
    count_step("G  plain ports closed in the server", "g", expect_secure=True)

    _, after = stored_host()
    check(after["users"] == before["users"] and len(after["connections"]) == len(before["connections"]) and after["savedsearches"] == before["savedsearches"],
          f"users, connections and saved searches are the same number after the changes (users {before['users']}->{after['users']}, connections {len(before['connections'])}->{len(after['connections'])}, saved searches {before['savedsearches']}->{after['savedsearches']})")
except Stop as e:
    check(False, "STOPPED: " + str(e))
finally:
    try:
        for p in (RES.glob("*.log")):
            pass
        sh(["docker", "ps", "-a", "--format", "{{.Names}} {{.Status}}"], check=False)
        for n in sh(["docker", "ps", "-a", "--format", "{{.Names}}", "--filter", "name=hdxtls-"], check=False).stdout.split():
            (RES / f"docker-{n}.log").write_text(sh(["docker", "logs", n], check=False).stdout[-60000:] + sh(["docker", "logs", n], check=False).stderr[-60000:])
    except Exception:  # noqa: BLE001
        pass
    if not os.environ.get("KEEP"):
        rm_all()

log(f"{len(FAILS)} check(s) failed")
sys.exit(1 if FAILS else 0)
