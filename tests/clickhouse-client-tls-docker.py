#!/usr/bin/env python3
"""Every chart that runs clickhouse-client, against a ClickHouse that has ONLY the encrypted ports (9440 and 8443) and a test CA: the job's own rendered
container does its real work, and a wrong CA makes it fail and say why. Results are counted in the server, per client.

Usage (a machine with docker, helm 3, python3-yaml; not the Mac): clickhouse-client-tls-docker.py <repo> [--results DIR] [--client NAME ...]
Clients: schema (krateo-observability's schema Job), maintenance-sync (krateo-observability), slo-rollup, portal-rollup, llm-usage-ddl (the init
container of krateo-llm-usage-writer), audit-seal and audit-verify (krateo-audit-worm: its real scripts, a seal of made-up rows and the verifier's ok over it),
audit-export and audit-export-verify (krateo-audit-worm: the container's own image, env, mounts and login with the one query its script's CHQ makes; the export
scripts themselves need an object store and are not run here). krateo-store-backup has its own lab (charts/krateo-store-backup/tests/backup-tls-docker.py, a real object store).

What is the chart's own and what is the test's:
  * the chart is rendered with the switch on (the same values a user sets: tls.enabled, the CA ConfigMap name) and each container is started the way the pod
    spec says: its image, command, env, the ConfigMaps as files, read-only root where the spec says so. Secrets are the test server's default user with an
    empty password; an emptyDir is a host directory.
  * not the chart's, said here: the Kubernetes API of maintenance-sync is a small http server on the docker network answering one MaintenanceWindowList
    (KUBE_API); the schema applier's retries are 1 attempt for the control (SCHEMA_ATTEMPTS=1) and the sync's deadline is 20 s (MW_DEADLINE_SECONDS=20).
  * the server image is the one the platform chart ships (read from its values); CH_IMAGE overrides.
The proof of each client: (1) right CA: exit 0 (or the schema's own "applied N" line) AND the effect is counted in the server; (2) the server's query_log has
queries of the job's user with is_secure = 1 and none with is_secure = 0 (the plain port does not exist, so none could arrive; this shows the job used
the secure port); (3) wrong CA: a non-zero exit and a line that names the certificate.
"""
import json, os, pathlib, re, shutil, subprocess, sys, tempfile, time
import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

args = sys.argv[1:]
ROOT = pathlib.Path(args[0]).resolve()
RES = pathlib.Path(args[args.index("--results") + 1]) if "--results" in args else pathlib.Path(tempfile.mkdtemp(prefix="chclient-results-"))
ONLY = [args[i + 1] for i, a in enumerate(args) if a == "--client"]
WORK = pathlib.Path(tempfile.mkdtemp(prefix="chclient-work-"))
EMPTY = tempfile.mkdtemp(prefix="chclient-cwd-")
RES.mkdir(parents=True, exist_ok=True)
FAILS = []
LOG = (RES / "run.log").open("a")
# Every stage of a machine run has a name of its own (CHCLIENT_TAG), so one stage's leftovers are never the next one's network.
PFX = "chclient-" + (os.environ["CHCLIENT_TAG"] + "-" if os.environ.get("CHCLIENT_TAG") else "")
NET, SRV, ALIAS = PFX + "net", PFX + "server", "krateo-clickstack-clickhouse-clickhouse-headless.krateo-system.svc"
KUBE, CTL = PFX + "kube", PFX + "ctl"


import io as _io
import tarfile as _tarfile


def first_error_line(run, container):
    """The first <Error> line of the server's error log, read with docker cp (works on a stopped container): the server may exit at once and say why only there."""
    p = run(["docker", "cp", f"{container}:/var/log/clickhouse-server/clickhouse-server.err.log", "-"])
    try:
        raw = p.stdout if isinstance(p.stdout, bytes) else (p.stdout or "").encode("latin-1")
        text = _tarfile.open(fileobj=_io.BytesIO(raw)).extractfile("clickhouse-server.err.log").read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return f"(no error log to read: {e})"
    for line in text.splitlines():
        if "<Error>" in line or "Code:" in line:
            return line[:600]
    return "(no <Error> line in the error log)"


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


def start_server(ca, hosts):
    pki = WORK / "pki"
    pki.mkdir()
    sh(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(pki / "server.key"), "-out", str(pki / "server.csr"), "-subj", "/CN=clickhouse"])
    (pki / "san.cnf").write_text("subjectAltName=" + ",".join(f"DNS:{h}" for h in sorted(set(hosts) | {ALIAS, "localhost", SRV})) + "\n")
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
    (usersd / "open.xml").write_text("<clickhouse><users><default><password></password><networks><ip>::/0</ip></networks><access_management>1</access_management></default><billing-mv-definer><password></password><networks><ip>::/0</ip></networks><grants><query>GRANT ALL ON *.*</query></grants></billing-mv-definer></users></clickhouse>")
    (pki / "client-noverify.xml").write_text("<clickhouse><openSSL><client><verificationMode>none</verificationMode><loadDefaultCAFile>false</loadDefaultCAFile></client></openSSL></clickhouse>")
    os.chmod(WORK, 0o755)  # mkdtemp makes it 0700
    for p in WORK.rglob("*"):
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    # The key belongs to the server's own user (uid 101 in the image), mode 600, set from inside a throwaway container.
    sh(["docker", "run", "--rm", "-u", "0", "-v", f"{pki}:/pki", "--entrypoint", "sh", CH_IMAGE, "-c", "chown 101:101 /pki/server.key && chmod 600 /pki/server.key"])
    sh(["docker", "network", "rm", NET], check=False)
    sh(["docker", "network", "create", NET])
    sh(["docker", "rm", "-f", SRV], check=False)
    sh(["docker", "run", "-d", "--user", "101:101", "--name", SRV, "--network", NET, *[x for h in sorted(set(hosts) | {ALIAS}) for x in ("--network-alias", h)], "-v", f"{pki}:/pki:ro", "-v", f"{cfgd}/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro",
        "-v", f"{usersd}/open.xml:/etc/clickhouse-server/users.d/open.xml:ro", "--entrypoint", "clickhouse-server", CH_IMAGE, "--config-file=/etc/clickhouse-server/config.xml"])
    for _ in range(90):
        try:
            if q("SELECT 1", check_=False) == "1":
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    log("---- DIAGNOSIS: the test ClickHouse does not answer on 9440")
    log("FIRST ERROR LINE of clickhouse-server.err.log: " + first_error_line(lambda c: subprocess.run(c, capture_output=True), SRV))
    log("container state: " + sh(["docker", "inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}}", SRV], check=False).stdout.strip())
    for label, cfg in (("with the test CA", "/pki/client.xml"), ("WITHOUT verification", "/pki/client-noverify.xml")):
        p = sh(["docker", "exec", SRV, "clickhouse-client", "--config-file", cfg, "--secure", "--port", "9440", "--host", "localhost", "-q", "SELECT 1"], check=False)
        log(f"client {label}: rc={p.returncode} stdout={p.stdout.strip()!r} stderr={p.stderr.strip()[-600:]!r}")
    log("server err.log tail:\n" + sh(["docker", "exec", SRV, "sh", "-c", "tail -n 60 /var/log/clickhouse-server/clickhouse-server.err.log 2>&1"], check=False).stdout[-4000:])
    log("docker logs tail:\n" + sh(["docker", "logs", "--tail", "40", SRV], check=False).stderr[-2500:])
    log("ls -ln of /pki as the image sees it:\n" + sh(["docker", "run", "--rm", "-v", f"{pki}:/pki:ro", "--entrypoint", "ls", CH_IMAGE, "-ln", "/pki"], check=False).stdout)
    t = sh(["docker", "exec", SRV, "sh", "-c", "cat /proc/net/tcp /proc/net/tcp6 2>&1"], check=False).stdout
    log("ports in LISTEN state: " + str(sorted({int(l.split()[1].split(":")[1], 16) for l in t.splitlines() if len(l.split()) > 3 and l.split()[3] == "0A"})))
    return False


def render(chart, key, extra=None, ci_values=True):
    vals = dict(extra or {})
    vals[key] = {**vals.get(key, {}), "tls": {"enabled": True, "caConfigMap": {"name": "internal-ca"}}}
    f = WORK / f"{chart}.yaml"
    f.write_text(yaml.safe_dump(vals))
    cmd = ["helm", "template", "t", str(ROOT / "charts" / chart), "-n", "ns"]
    ci = ROOT / "charts" / chart / "ci"
    for x in sorted(ci.glob("*.yaml")) if ci.is_dir() and ci_values else []:  # the values the chart's own CI renders with (a chart that needs some to render at all)
        cmd += ["-f", str(x)]
    cmd += ["-f", str(f)]
    return [d for d in yaml.safe_load_all(sh(cmd).stdout) if d]


def pods(docs, kind_name_part):
    jobs = [d for d in docs if d["kind"] in ("CronJob", "Job")]
    # the one whose name ENDS with the part first (`-export` is also inside `-export-verify`), else the first that contains it
    for d in [j for j in jobs if j["metadata"]["name"].endswith(kind_name_part)] + [j for j in jobs if kind_name_part in j["metadata"]["name"]]:
        if True:
            spec = d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
            return d, spec["template"]["spec"]
    raise SystemExit(f"no {kind_name_part} Job/CronJob in the render of {[x['metadata']['name'] for x in docs if x['kind'] in ('CronJob', 'Job')]}")


def run_pod(tag, docs, pod, ca_dir, containers, env_extra=None, override=None):
    """Start the named containers of a rendered pod, in order; returns [(name, rc, output)]."""
    cms = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ConfigMap"}
    base = WORK / f"vol-{tag}"
    shutil.rmtree(base, ignore_errors=True)
    mounts_for = {}
    for v in pod.get("volumes", []):
        d = base / v["name"]
        d.mkdir(parents=True)
        d.chmod(0o777)
        if "configMap" in v:
            name = v["configMap"]["name"]
            if name == "internal-ca":
                data = {"ca.crt": (ca_dir / "ca.crt").read_text()}
            else:
                data = (cms.get(name) or {}).get("data", {})
            items = v["configMap"].get("items")
            for k, body in data.items():
                path = next((i["path"] for i in items if i["key"] == k), None) if items else k
                if path:
                    (d / path).write_text(body)
                    (d / path).chmod(0o755 if v["name"] in ("scripts", "schema") else 0o644)
        mounts_for[v["name"]] = d
    sec = pod.get("securityContext") or {}
    out = []
    for c in (pod.get("initContainers") or []) + (pod.get("containers") or []):
        if c["name"] not in containers:
            continue
        envs = []
        for e in c.get("env", []):
            if "value" in e:
                envs += ["-e", f"{e['name']}={e['value']}"]
            else:
                key = e["valueFrom"]["secretKeyRef"]["key"].lower()
                envs += ["-e", f"{e['name']}=" + ("default" if "user" in key else "")]
        for k, v in (env_extra or {}).items():
            envs += ["-e", f"{k}={v}"]
        vols = []
        for m in c.get("volumeMounts", []):
            vols += ["-v", f"{mounts_for[m['name']]}:{m['mountPath']}" + (":ro" if m.get("readOnly") else "")]
        user = []
        csec = c.get("securityContext") or {}
        if sec.get("runAsUser") is not None:
            user = ["--user", f"{sec['runAsUser']}:{sec.get('runAsGroup', sec['runAsUser'])}"]
        ro = ["--read-only", "--tmpfs", "/tmp"] if csec.get("readOnlyRootFilesystem") else []
        argv = list(override) if override else [*c["command"], *(c.get("args") or [])]
        cmd = ["docker", "run", "--rm", "--network", NET, *user, *ro, *envs, *vols, "--entrypoint", argv[0], c["image"], *argv[1:]]
        p = sh(cmd, check=False, timeout=240)
        out.append((c["name"], p.returncode, (p.stdout or "") + (p.stderr or "")))
    return out


def start_stub():
    sh(["docker", "rm", "-f", KUBE], check=False)
    d = WORK / "stub"
    d.mkdir()
    (d / "stub.py").write_text("""import http.server, json
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"kind": "MaintenanceWindowList", "apiVersion": "observability.krateo.io/v1alpha1", "metadata": {}, "items": [{
            "metadata": {"name": "tlsproof", "uid": "11111111-2222-3333-4444-555555555555", "creationTimestamp": "2026-12-24T10:00:00Z"},
            "spec": {"start": "2026-12-25T00:00:00Z", "end": "2026-12-25T01:00:00Z", "reason": "tls proof"}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
http.server.HTTPServer(("0.0.0.0", 8080), H).serve_forever()
""")
    d.chmod(0o755)
    (d / "stub.py").chmod(0o644)
    sh(["docker", "run", "-d", "--name", KUBE, "--network", NET, "--network-alias", "kube-stub", "-v", f"{d}:/s:ro", "python:3.12-slim", "python3", "/s/stub.py"])
    time.sleep(3)


TLS_WORDS = re.compile(r"certificate|SSL|TLS|verify|handshake|unknown authority|X509|openssl", re.I)


def secure_report():
    q("SYSTEM FLUSH LOGS", check_=False)
    rows = q("SELECT is_secure, count() FROM system.query_log WHERE type = 'QueryFinish' AND query NOT LIKE '%system.query_log%' AND event_time > now() - 3600 GROUP BY is_secure ORDER BY is_secure FORMAT TSV", check_=False)
    return rows


INSECURE_SQL = ("SELECT query_kind, client_name, user, count() FROM system.query_log WHERE type = 'QueryFinish' AND is_secure = 0 AND event_time > now() - 3600 "
                "AND NOT (query_kind = 'AsyncInsertFlush' AND client_name = '') AND user != '' AND query NOT LIKE '%system.query_log%' "
                "GROUP BY query_kind, client_name, user ORDER BY 4 DESC FORMAT TSV")


def insecure_rows(ask=None):
    """Every query that did NOT come in encrypted, grouped, so a red line shows who it was. Left out, exactly two things, neither of which a client can be:
    (a) query_kind AsyncInsertFlush with an empty client_name (the server flushing its own async inserts), and (b) an empty user (the server's own work, such as the refresh of a
    materialized view: no client can log in without a user name). Never by client_name, which a client sets itself. `ask` runs the SQL somewhere else (the control's server)."""
    if ask is None:
        q("SYSTEM FLUSH LOGS", check_=False)
        return q(INSECURE_SQL, check_=False)
    return ask("SYSTEM FLUSH LOGS; " + INSECURE_SQL)


def permitted_insecure():
    """The is_secure = 0 rows the rule leaves out, named: (a) the server's own async-insert flush (query_kind AsyncInsertFlush, client_name empty), (b) an empty user (the
    server's own work). Printed so nobody has to guess what the 'is_secure = 0' count in the report is."""
    q("SYSTEM FLUSH LOGS", check_=False)
    return q("SELECT query_kind, client_name, if(user = '', '(empty user)', user), count() FROM system.query_log WHERE type = 'QueryFinish' AND is_secure = 0 AND event_time > now() - 3600 "
             "AND ((query_kind = 'AsyncInsertFlush' AND client_name = '') OR user = '') AND query NOT LIKE '%system.query_log%' GROUP BY 1, 2, 3 FORMAT TSV", check_=False).replace("\t", " | ").replace("\n", "; ")


def cleanup():
    """Everything of this stage: the containers on its network (and the ones it named), then the network. At the start and at the end."""
    ids = sh(["docker", "ps", "-aq", "--filter", f"network={NET}"], check=False).stdout.split()
    if ids:
        sh(["docker", "rm", "-f", *ids], check=False)
    sh(["docker", "rm", "-f", SRV, KUBE, CTL], check=False)
    sh(["docker", "network", "rm", NET], check=False)


def control_plain_query():
    """CONTROL of the rule above: one real plain query by a test user, on a plain port of a second server, must turn the check red. A second server, because the test
    server has no plain port (that is its point)."""
    sh(["docker", "rm", "-f", CTL], check=False)
    sh(["docker", "run", "-d", "--user", "101:101", "--name", CTL, "--network", NET, "-v", f"{WORK}/ctl-users.xml:/etc/clickhouse-server/users.d/open.xml:ro",
        "--entrypoint", "clickhouse-server", CH_IMAGE, "--config-file=/etc/clickhouse-server/config.xml"])
    ask = lambda sql: sh(["docker", "exec", CTL, "clickhouse-client", "--multiquery", "-u", "plainprobe", "-q", sql], check=False).stdout.strip()
    up = False
    for _ in range(60):
        if sh(["docker", "exec", CTL, "clickhouse-client", "-q", "SELECT 1"], check=False).stdout.strip() == "1":
            up = True
            break
        time.sleep(2)
    if not check(up, "control: the second test ClickHouse (plain port) answers"):
        log(first_error_line(lambda c: subprocess.run(c, capture_output=True), CTL))
        return
    ask("SELECT 'one plain query by a test user'")
    rows = insecure_rows(ask)
    check("plainprobe" in rows, f"control: one plain query by a test user turns the unencrypted check red ({rows.strip()[:200] or 'no row'})")
    sh(["docker", "rm", "-f", CTL], check=False)


def client(name, spec, ca_good, ca_bad):
    log(f"=== {name}")
    docs = render(spec["chart"], spec["key"], spec.get("values"), spec.get("ci", True))
    d, pod = pods(docs, spec["pod"])
    cont = spec["containers"]
    if spec.get("prep"):
        spec["prep"]()
    good = run_pod(f"{name}-good", docs, pod, ca_good, cont, spec.get("env", {}), spec.get("override"))
    for n, rc, o in good:
        (RES / f"{name}-{n}-good.log").write_text(o[-20000:])
        log(f"{name}/{n}: exit {rc}; last: {o.strip().splitlines()[-1][:200] if o.strip() else ''}")
    ran = [n for n, _, _ in good]
    check(ran == list(cont), f"{name}: every container asked for ran (asked {list(cont)}, ran {ran}); an empty list is never a pass")
    ok_exit = bool(good) and (all(rc == 0 for _, rc, _ in good) if spec.get("exit0", True) else True)
    check(bool(good) and (ok_exit or spec["accept"](good)), f"{name}: the job ends well over the encrypted port with the right CA (exit {[rc for _, rc, _ in good]})")
    effect = spec["effect"](good) if spec.get("effect_out") else spec["effect"]()
    check(effect[0], f"{name}: the effect is counted in the server: {effect[1]}")
    sec = secure_report()
    ins = insecure_rows()
    check(bool(sec) and not ins.strip(), f"{name}: every query in the server's log so far came over the encrypted port (is_secure, count: {sec.replace(chr(9), ' ').replace(chr(10), '; ')})")
    log(f"{name}: queries NOT encrypted that the rule leaves out (query_kind, client_name, user): " + (permitted_insecure() or "none"))
    if ins.strip():
        log(f"{name}: queries NOT encrypted (query_kind, client_name, user, count):\n{ins}")
    before = spec["unchanged"]() if spec.get("unchanged") else None
    bad = run_pod(f"{name}-bad", docs, pod, ca_bad, cont, {**spec.get("env", {}), **spec.get("env_control", {})}, spec.get("override"))
    for n, rc, o in bad:
        (RES / f"{name}-{n}-wrongca.log").write_text(o[-20000:])
    rc_last = bad[-1][1] if bad else 0
    text = "\n".join(o for _, _, o in bad)
    check([n for n, _, _ in bad] == list(cont) and any(rc != 0 for _, rc, _ in bad), f"{name}: control, wrong CA: the job fails (exit {[rc for _, rc, _ in bad]}, containers {[n for n, _, _ in bad]})")
    words = re.compile(spec["bad_words"]) if spec.get("bad_words") else TLS_WORDS
    check(bool(words.search(text)), f"{name}: control, wrong CA: the output names the problem ({words.pattern[:60]})")
    if not words.search(text):
        log("OUTPUT of the control: " + text[-800:])
    if spec.get("unchanged"):
        check(spec["unchanged"]() == before, f"{name}: control, wrong CA: what the job writes is unchanged ({before})")


def main():
    cleanup()
    try:
        return main_()
    finally:
        cleanup()


def main_():
    for t in ("docker", "helm", "openssl"):
        if not shutil.which(t):
            raise SystemExit(f"{t} is needed")
    ca_good, ca_bad = WORK / "ca-good", WORK / "ca-bad"
    make_ca(ca_good, "test-ca")
    make_ca(ca_bad, "other-ca")
    obs_pod = {"chart": "krateo-observability", "key": "clickhouseClient"}
    clients = {
        "schema": {**obs_pod, "pod": "clickhouse-schema", "containers": ["apply"], "env": {}, "env_control": {"SCHEMA_ATTEMPTS": "1", "SCHEMA_BACKOFF": "0"},
                   "exit0": False, "accept": lambda out: any("schema: applied" in o for _, _, o in out),
                   "effect": lambda: (int(q("SELECT count() FROM system.tables WHERE database = 'default' AND name IN ('otel_logs', 'otel_metrics_sum', 'krateo_maintenance_windows')", False) or 0) == 3,
                                      "otel_logs, otel_metrics_sum and krateo_maintenance_windows exist")},
        "maintenance-sync": {**obs_pod, "pod": "maintenance-sync", "containers": ["sync"], "bad_words": r"Code: 210|NETWORK_ERROR", "unchanged": lambda: q("SELECT count() FROM default.krateo_maintenance_windows", False), "env": {"KUBE_API": "http://kube-stub:8080", "KUBE_TOKEN_FILE": "/etc/hostname", "MW_DEADLINE_SECONDS": "20"},
                             "effect": lambda: (q("SELECT count() FROM default.krateo_maintenance_windows WHERE name = 'tlsproof'", False) not in ("", "0"), "the window the stub API listed is a row of krateo_maintenance_windows")},
        "slo-rollup": {"chart": "krateo-slo-rollup", "key": "clickhouse", "pod": "apply", "containers": ["apply"],
                       "effect": lambda: (q("SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_slo_daily'", False) == "1", "the rollup table krateo_slo_daily exists")},
        "portal-rollup": {"chart": "krateo-portal-rollup", "key": "clickhouse", "pod": "apply", "containers": ["apply"],
                          "effect": lambda: (int(q("SELECT count() FROM system.tables WHERE database = 'default' AND name LIKE '%rollup%'", False) or 0) > 0, "a rollup table of the portal exists")},
        "llm-usage-ddl": {"chart": "krateo-llm-usage-writer", "key": "clickhouse", "pod": "krateo-llm-usage-writer", "containers": ["ensure-view"],
                          "effect": lambda: (q("SELECT count() FROM system.tables WHERE database = 'llm_usage' AND name = 'gateway_cost'", False) == "1", "the view llm_usage.gateway_cost exists")},
    }
    aw = {"chart": "krateo-audit-worm", "key": "clickhouse"}

    def audit_prep():
        if q("SELECT count() FROM system.tables WHERE database = 'default' AND name = 'krateo_audit'", False) == "1":
            return
        q("CREATE TABLE default.krateo_audit (Timestamp DateTime64(9), TraceId String, SpanId String, SeverityText LowCardinality(String), ServiceName LowCardinality(String), Body String, "
          "ResourceAttributes Map(LowCardinality(String), String), LogAttributes Map(LowCardinality(String), String)) ENGINE = MergeTree ORDER BY Timestamp")
        q("INSERT INTO default.krateo_audit SELECT now64(9) - INTERVAL 10 MINUTE, lower(hex(rand64())), lower(hex(rand64())), 'INFO', 'audit', concat('row ', toString(number)), map('a','1'), map('b','2') FROM numbers(5)")

    def probe(tag):
        """The container's own env, mounts and login, with the one query its script's CHQ makes (the script itself is not run)."""
        return ["sh", "-c", f"clickhouse-client --host \"$CH_HOST\" --port \"$CH_PORT\" --database \"$CH_DB\" --history_file=/dev/null -q \"SELECT 'probe-{tag}'\""]

    def probe_effect(tag):
        def f(out):
            q("SYSTEM FLUSH LOGS", False)
            n = q(f"SELECT countIf(is_secure = 1) FROM system.query_log WHERE type = 'QueryFinish' AND query = 'SELECT \\'probe-{tag}\\''", False)
            return (n not in ("", "0") and all(rc == 0 for _, rc, _ in out), f"the probe query of the {tag} container is in the server's log with is_secure = 1 ({n} time(s))")
        return f

    clients.update({
        "audit-seal": {**aw, "ci": False, "pod": "-seal", "containers": ["seal"], "prep": audit_prep, "env": {"LAG_SECONDS": "0"}, "effect_out": True, "bad_words": r"certificate|SSL|TLS|verify|handshake|unknown authority|X509|openssl|Code: 210|NETWORK_ERROR|store_unreachable",
                       "effect": lambda out: (any(l.startswith("sealed seq=") for _, _, o in out for l in o.splitlines()) and q("SELECT count() FROM default.krateo_audit_seal", False) not in ("", "0"),
                                              "a seal of the made-up rows is a row of krateo_audit_seal and the script said sealed")},
        "audit-verify": {**aw, "ci": False, "pod": "worm-verify", "containers": ["verify"], "env": {}, "effect_out": True, "bad_words": r"certificate|SSL|TLS|verify|handshake|unknown authority|X509|openssl|Code: 210|NETWORK_ERROR|store_unreachable|unreadable",
                         "effect": lambda out: (any('"krateo.audit.status":"ok"' in o for _, _, o in out), "the verifier's line says ok over the seal that was just written")},
        "audit-export": {**aw, "pod": "-export", "containers": ["produce"], "override": probe("export"), "env": {}, "effect_out": True, "effect": probe_effect("export")},
        "audit-export-verify": {**aw, "pod": "export-verify", "containers": ["verify"], "override": probe("export-verify"), "env": {}, "effect_out": True, "effect": probe_effect("export-verify")},
    })
    if not set(ONLY) <= set(clients):
        raise SystemExit(f"--client names a client that does not exist: {ONLY} (there are {sorted(clients)})")
    hosts = set()
    for n, spec in clients.items():
        if ONLY and n not in ONLY:
            continue
        docs = render(spec["chart"], spec["key"], spec.get("values"), spec.get("ci", True))
        _, pod = pods(docs, spec["pod"])
        for c in (pod.get("initContainers") or []) + (pod.get("containers") or []):
            for e in c.get("env", []):
                if e["name"] == "CH_HOST" and "value" in e:
                    hosts.add(e["value"])
    log(f"the server answers to {sorted(hosts)}")
    check(start_server(ca_good, hosts), f"the test ClickHouse ({CH_IMAGE}) answers on 9440 only")
    if FAILS:
        return 1
    plain = sh(["docker", "exec", SRV, "clickhouse-client", "--port", "9000", "-q", "SELECT 1"], check=False)
    check(plain.returncode != 0, "the plain port 9000 is closed")
    (WORK / "ctl-users.xml").write_text("<clickhouse><users><plainprobe><password></password><networks><ip>::/0</ip></networks><profile>default</profile></plainprobe></users></clickhouse>")
    os.chmod(WORK / "ctl-users.xml", 0o644)
    control_plain_query()
    start_stub()
    for n, spec in clients.items():
        if ONLY and n not in ONLY:
            continue
        try:
            client(n, spec, ca_good, ca_bad)
        except SystemExit as e:
            check(False, f"{n}: {str(e)[:400]}")
    log(f"\n{len(FAILS)} failed")
    for f in FAILS:
        log("  FAIL " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
