#!/usr/bin/env python3
"""A counted record, per ClickHouse exporter, for the three collector charts deployment, tailsampling and gateway (and, with --chart, any other chart
with config.clickhouseTls). A rendered chart proves nothing about arrival (a lone tls.ca_pem rendered and nothing arrived): this starts the chart's own
collector image with the chart's own rendered config in docker, next to a ClickHouse that only listens on 9440 with a test CA, sends 50 records of each
kind the exporter takes, and counts them in ClickHouse.

Usage (on a machine with docker, helm 3, python3-yaml; not on the Mac): collector-clickhouse-tls-docker.py <repo> [--results DIR] [--chart NAME ...]
The ClickHouse server is the image the platform chart ships (CH_IMAGE overrides it).

What is replaced (the report prints it too), and nothing else:
  * receivers, processors and extensions: every one is dropped. They need Kubernetes (k8s_cluster, k8sattributes, kubeletstats), files or the node. Each
    ClickHouse exporter gets pipelines of its own, fed by its own otlp/http receiver, for every kind (logs, traces, metrics) the chart's pipelines send to it.
  * sending_queue.storage (a file_storage extension) is removed, the queue stays as the chart sets it; create_schema is set to true (the chart creates no
    tables: krateo-observability's schema Job does, and its tables are not part of this test). Every other exporter setting (endpoint, tls, timeout,
    retry, table names, database, username, password) stays as rendered, the endpoint's host name included: the ClickHouse container answers to it (a network alias)
    and its server certificate names it, so the host name check is part of what is proven.
  * the secrets the pod reads (CH_USERNAME, CH_PASSWORD) are the test server's default user and an empty password; pod-field variables get 127.0.0.1 / a name.
The control per chart: the same config with a CA the server's certificate does not chain to; every record count must be 0 and the collector's log must say the
certificate is signed by an unknown authority. Results are per exporter and kind, one line each: RESULT <chart> <exporter> <kind> arrived N of 50.
"""
import json, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.request
import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

args = [a for a in sys.argv[1:]]
ROOT = pathlib.Path(args[0]).resolve()
RES = pathlib.Path(args[args.index("--results") + 1]) if "--results" in args else pathlib.Path(tempfile.mkdtemp(prefix="chtls-results-"))
CHARTS = [args[i + 1] for i, a in enumerate(args) if a == "--chart"] or ["otel-collector-tailsampling", "otel-collector-gateway"]  # otel-collector-deployment: its image has no otlp receiver and reads TLS from the address only; tests/collector-deployment-tls-kind.py counts it with Events
def shipped_server_image():
    """The ClickHouse server image the platform chart ships (charts/krateo-observability values clickstack.clickhouse.cluster: the operator's default repository
    and the pinned tag). Read from the chart, never written here, so it moves with the next image change; tests/clickhouse-image-pin.py holds that."""
    v = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    img = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"]
    return f"{img.get('repository') or 'docker.io/clickhouse/clickhouse-server'}:{img['tag']}"


CH_IMAGE = os.environ.get("CH_IMAGE") or shipped_server_image()
N = 50
WORK = pathlib.Path(tempfile.mkdtemp(prefix="chtls-work-"))
EMPTY = tempfile.mkdtemp(prefix="chtls-cwd-")  # helm takes a folder of the working directory that has a chart's name
RES.mkdir(parents=True, exist_ok=True)
FAILS = []
LOG = (RES / "run.log").open("a")


def log(m):
    print(m, flush=True)
    LOG.write(m + "\n")
    LOG.flush()


def sh(cmd, check=True, input_=None, cwd=EMPTY):
    p = subprocess.run(cmd, capture_output=True, text=True, input=input_, cwd=cwd)
    if check and p.returncode != 0:
        raise SystemExit(f"{' '.join(cmd[:4])} failed rc={p.returncode}: {(p.stderr or p.stdout)[-600:]}")
    return p


def check(ok, what):
    log(("PASS " if ok else "FAIL ") + what)
    if not ok:
        FAILS.append(what)


def render(chart):
    """The chart rendered with the switch on, the CA volume where the chart's pod needs it. The gateway too is given only the switch: the chart writes its encrypted address itself."""
    oc = {"config": {"clickhouseTls": {"enabled": True, "caConfigMap": {"name": "test-ca", "key": "ca.crt"}}},
          "extraVolumes": [{"name": "clickhouse-ca", "configMap": {"name": "test-ca"}}],
          "extraVolumeMounts": [{"name": "clickhouse-ca", "mountPath": "/etc/clickhouse-ca", "readOnly": True}]}
    base = yaml.safe_load(sh(["helm", "show", "values", str(ROOT / "charts" / chart)]).stdout)
    f = WORK / f"{chart}-values.yaml"
    f.write_text(yaml.safe_dump({"opentelemetry-collector": oc}))
    out = sh(["helm", "template", "t", str(ROOT / "charts" / chart), "-n", "ns", "-f", str(f)]).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    wl = next(d for d in docs if d["kind"] in ("Deployment", "DaemonSet"))
    return yaml.safe_load(cm["data"]["relay"]), wl["spec"]["template"]["spec"]["containers"][0]


def ch_exporters(cfg):
    return sorted(n for n in cfg["exporters"] if n == "clickhouse" or n.startswith("clickhouse/"))


def kinds_of(cfg, exporter):
    ks = []
    for pn, p in cfg["service"]["pipelines"].items():
        if exporter in (p.get("exporters") or []) and pn.split("/")[0] in ("logs", "traces", "metrics"):
            ks.append(pn.split("/")[0])
    return sorted(set(ks))


def test_config(cfg):
    """The chart's config with the receivers/processors/extensions replaced; returns (config, plan [(exporter, kind, marker, port)])."""
    exporters = {}
    for n in ch_exporters(cfg):
        e = json.loads(json.dumps(cfg["exporters"][n]))
        e["create_schema"] = True
        (e.get("sending_queue") or {}).pop("storage", None)
        exporters[n] = e
    receivers, pipelines, plan = {}, {}, []
    port = 43100
    for i, n in enumerate(sorted(exporters)):
        for kind in kinds_of(cfg, n):
            port += 1
            r = f"otlp/p{port}"
            receivers[r] = {"protocols": {"http": {"endpoint": f"0.0.0.0:{port}"}}}
            pipelines[f"{kind}/p{port}"] = {"receivers": [r], "exporters": [n]}
            plan.append((n, kind, f"tlsproof-{i}-{kind}", port))
    return {"receivers": receivers, "exporters": exporters, "service": {"pipelines": pipelines, "telemetry": {"metrics": {"level": "none"}}}}, plan


def pod_env(container):
    env = {}
    for e in container.get("env", []):
        n = e["name"]
        if "value" in e:
            env[n] = e["value"]
        elif "USER" in n:
            env[n] = "default"
        elif "PASS" in n:
            env[n] = ""
        else:
            env[n] = "127.0.0.1"
    for _ in range(3):  # $(NAME) as Kubernetes expands it
        for n, v in list(env.items()):
            env[n] = re.sub(r"\$\((\w+)\)", lambda m: env.get(m.group(1), m.group(0)), v)
    env.pop("GOMEMLIMIT", None)
    return env


def make_ca(d, name):
    d.mkdir(parents=True, exist_ok=True)
    sh(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "ca.key"), "-out", str(d / "ca.crt"), "-days", "2", "-subj", f"/CN={name}"])


def sign(ca, host_names, d):
    sh(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "server.key"), "-out", str(d / "server.csr"), "-subj", "/CN=clickhouse"])
    (d / "san.cnf").write_text("subjectAltName=" + ",".join(f"DNS:{h}" for h in host_names) + "\n")
    sh(["openssl", "x509", "-req", "-in", str(d / "server.csr"), "-CA", str(ca / "ca.crt"), "-CAkey", str(ca / "ca.key"), "-CAcreateserial", "-out", str(d / "server.crt"),
        "-days", "2", "-extfile", str(d / "san.cnf")])


def docker(*a, check_=True):
    return sh(["docker", *a], check=check_)


def count(table, col, marker):
    p = docker("exec", "chtls-server", "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost",
               "-q", f"SELECT count() FROM default.{table} WHERE {col} LIKE '{marker}-%'", check_=False)
    try:
        return int(p.stdout.strip())
    except ValueError:
        return 0


def send(kind, port, marker, tries=60):
    now = time.time_ns()
    if kind == "logs":
        recs = [{"timeUnixNano": str(now + i), "body": {"stringValue": f"{marker}-{i}"}} for i in range(N)]
        body = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "tlsproof"}}]}, "scopeLogs": [{"scope": {"name": "t"}, "logRecords": recs}]}]}
    elif kind == "traces":
        spans = [{"traceId": f"{i + 1:032x}", "spanId": f"{i + 1:016x}", "name": f"{marker}-{i}", "kind": 1, "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000)} for i in range(N)]
        body = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "tlsproof"}}]}, "scopeSpans": [{"scope": {"name": "t"}, "spans": spans}]}]}
    else:
        pts = [{"timeUnixNano": str(now + i), "asDouble": float(i)} for i in range(N)]
        body = {"resourceMetrics": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "tlsproof"}}]},
                "scopeMetrics": [{"scope": {"name": "t"}, "metrics": [{"name": f"{marker}-x", "gauge": {"dataPoints": pts}}]}]}]}
    # the metric name is marker-x; the count below looks for marker-%
    url = f"http://127.0.0.1:{port}/v1/{kind}"
    last = None
    for _ in range(tries):
        try:
            urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=5).read()
            return True
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    log(f"could not send {kind} to {port}: {last}")
    return False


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


def diagnose(pki):
    """Why the test ClickHouse does not answer on 9440: the client's own error, the server's error log, the mounted files with their owners, the ports that listen."""
    log("---- DIAGNOSIS: the test ClickHouse does not answer on 9440")
    st = docker("inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}", "chtls-server", check_=False)
    log(f"container state: {(st.stdout or st.stderr).strip()}")
    log("FIRST ERROR LINE of clickhouse-server.err.log: " + first_error_line(lambda c: subprocess.run(c, capture_output=True), "chtls-server"))
    for label, cfg in (("with the test CA (as the test asks)", "/pki/client.xml"), ("WITHOUT certificate verification (if this answers, the server is up and the CA or the name is the problem)", "/pki/client-noverify.xml")):
        p = docker("exec", "chtls-server", "clickhouse-client", "--config-file", cfg, "--secure", "--port", "9440", "--host", "localhost", "-q", "SELECT 1", check_=False)
        log(f"client {label}: rc={p.returncode} stdout={p.stdout.strip()!r} stderr={p.stderr.strip()[-700:]!r}")
    p = docker("exec", "chtls-server", "sh", "-c", "tail -n 60 /var/log/clickhouse-server/clickhouse-server.err.log 2>&1; echo ---; tail -n 25 /var/log/clickhouse-server/clickhouse-server.log 2>&1", check_=False)
    log("clickhouse-server.err.log tail (and the log's):\n" + (p.stdout or p.stderr)[-4500:])
    log("docker logs tail:\n" + docker("logs", "--tail", "40", "chtls-server", check_=False).stderr[-2500:])
    p = docker("run", "--rm", "-v", f"{pki}:/pki:ro", "--entrypoint", "ls", CH_IMAGE, "-ln", "/pki")
    log("ls -ln of the mounted files, seen from the image (uid 101 is the server's user):\n" + p.stdout)
    p = docker("exec", "chtls-server", "sh", "-c", "cat /proc/net/tcp /proc/net/tcp6 2>&1", check_=False)
    ports = sorted({int(l.split()[1].split(":")[1], 16) for l in p.stdout.splitlines() if len(l.split()) > 3 and l.split()[3] == "0A"})
    log(f"ports in LISTEN state in the container: {ports}")


def target(cfg_exp, kind):
    """(table, column) a kind lands in, from the exporter's own settings and the exporter's defaults."""
    if kind == "logs":
        return cfg_exp.get("logs_table_name", "otel_logs"), "Body"
    if kind == "traces":
        return cfg_exp.get("traces_table_name", "otel_traces"), "SpanName"
    base = cfg_exp.get("metrics_table_name") or "otel_metrics"
    return f"{base}_gauge", "MetricName"


def run_chart(chart, ca_good, ca_bad):
    log(f"=== {chart}")
    cfg, container = render(chart)
    tcfg, plan = test_config(cfg)
    exps = ch_exporters(cfg)
    check(bool(exps) and bool(plan), f"{chart}: the chart has ClickHouse exporters {exps} and pipelines that feed them ({len(plan)} exporter/kind pairs)")
    for n in exps:
        e = cfg["exporters"][n]
        check(":9440" in str(e["endpoint"]) or "${env:" in str(e["endpoint"]), f"{chart}: {n} endpoint as rendered: {e['endpoint']}")
    env = pod_env(container)
    ca_path = None
    for n in exps:
        ca_path = cfg["exporters"][n].get("tls", {}).get("ca_file")
    check(bool(ca_path), f"{chart}: the exporters name a CA file ({ca_path})")
    hosts = set()
    for n in exps:
        ep = str(cfg["exporters"][n]["endpoint"])
        ep = re.sub(r"\$\{env:(\w+)\}", lambda m: env.get(m.group(1), ""), ep)
        m = re.search(r"@?([A-Za-z0-9.\-]+):\d+", ep.split("://", 1)[-1])
        hosts.add(m.group(1))
    log(f"{chart}: the server answers to {sorted(hosts)}")
    results = {}
    for label, ca in (("right CA", ca_good), ("control, wrong CA", ca_bad)):
        pki = WORK / f"{chart}-{label.split(',')[0].replace(' ', '')}"
        pki.mkdir(parents=True, exist_ok=True)
        for x in ("ca.crt",):
            shutil.copy(ca / x, pki / x)
        os.chmod(pki / "ca.crt", 0o644)
        conf = pki / "relay.yaml"
        conf.write_text(yaml.safe_dump(tcfg))
        os.chmod(conf, 0o644)
        docker("rm", "-f", "chtls-collector", check_=False)
        # fresh tables for each run: the counts are per run
        for n, kind, marker, port in plan:
            t, c = target(tcfg["exporters"][n], kind)
            docker("exec", "chtls-server", "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost", "-q", f"DROP TABLE IF EXISTS default.{t}", check_=False)
        ports = []
        for _, _, _, port in plan:
            ports += ["-p", f"127.0.0.1:{port}:{port}"]
        envs = []
        for k, v in env.items():
            envs += ["-e", f"{k}={v}"]
        cmd = (container.get("command") or []) + [a.replace("/conf/relay.yaml", "/run/relay.yaml") for a in (container.get("args") or [])]
        docker("run", "-d", "--name", "chtls-collector", "--network", "chtls-net", *ports, *envs, "-v", f"{conf}:/run/relay.yaml:ro",
               "-v", f"{pki}/ca.crt:{ca_path}:ro", "--entrypoint", cmd[0], container["image"], *cmd[1:])
        time.sleep(5)
        for n, kind, marker, port in plan:
            send(kind, port, marker, 60 if label == "right CA" else 4)
        arrived = {}
        deadline = time.time() + (90 if label == "right CA" else 25)
        while time.time() < deadline:
            arrived = {(n, kind): count(*target(tcfg["exporters"][n], kind), marker) for n, kind, marker, _ in plan}
            if label == "right CA" and all(v >= N for v in arrived.values()):
                break
            time.sleep(3)
        clog = docker("logs", "chtls-collector", check_=False)
        text = (clog.stdout + clog.stderr)
        (RES / f"{chart}-{label.split(',')[0].replace(' ', '-')}.collector.log").write_text(text[-30000:])
        for (n, kind), v in sorted(arrived.items()):
            log(f"RESULT {chart} {n} {kind} arrived {v} of {N} ({label})")
            if label == "right CA":
                check(v == N, f"{chart}: exporter {n}, {kind}: {v} of {N} arrived over the encrypted port")
            else:
                check(v == 0, f"{chart}: control, wrong CA, exporter {n}, {kind}: {v} arrived (must be 0)")
        if label != "right CA":
            check("unknown authority" in text, f"{chart}: control, the collector's log says the certificate is signed by an unknown authority")
        results[label] = arrived
    docker("rm", "-f", "chtls-collector", check_=False)
    return hosts


def main():
    for t in ("docker", "helm", "openssl"):
        if not shutil.which(t):
            raise SystemExit(f"{t} is needed")
    ca_good, ca_bad = WORK / "ca-good", WORK / "ca-bad"
    make_ca(ca_good, "test-ca")
    make_ca(ca_bad, "other-ca")
    # the names the chart's endpoints use are only known after rendering: render all first
    all_hosts = set()
    for c in CHARTS:
        cfg, container = render(c)
        env = pod_env(container)
        for n in ch_exporters(cfg):
            ep = re.sub(r"\$\{env:(\w+)\}", lambda m: env.get(m.group(1), ""), str(cfg["exporters"][n]["endpoint"]))
            all_hosts.add(re.search(r"@?([A-Za-z0-9.\-]+):\d+", ep.split("://", 1)[-1]).group(1))
    log(f"server certificate names: {sorted(all_hosts)}")
    pki = WORK / "pki"
    pki.mkdir()
    sign(ca_good, sorted(all_hosts | {"localhost"}), pki)
    shutil.copy(ca_good / "ca.crt", pki / "ca.crt")
    (pki / "client.xml").write_text("<clickhouse><openSSL><client><caConfig>/pki/ca.crt</caConfig><verificationMode>strict</verificationMode></client></openSSL></clickhouse>")
    cfgd = WORK / "config.d"
    cfgd.mkdir()
    (cfgd / "tls.xml").write_text("""<clickhouse>
  <tcp_port remove="1"/><http_port remove="1"/><interserver_http_port remove="1"/><mysql_port remove="1"/><postgresql_port remove="1"/>
  <tcp_port_secure>9440</tcp_port_secure>
  <listen_host>0.0.0.0</listen_host>
  <openSSL><server><certificateFile>/pki/server.crt</certificateFile><privateKeyFile>/pki/server.key</privateKeyFile><verificationMode>none</verificationMode>
    <loadDefaultCAFile>true</loadDefaultCAFile><cacheSessions>true</cacheSessions><preferServerCiphers>true</preferServerCiphers></server></openSSL>
</clickhouse>""")
    usersd = WORK / "users.d"
    usersd.mkdir()
    (usersd / "open.xml").write_text("<clickhouse><users><default><password></password><networks><ip>::/0</ip></networks><access_management>1</access_management></default></users></clickhouse>")
    (pki / "client-noverify.xml").write_text("<clickhouse><openSSL><client><verificationMode>none</verificationMode><loadDefaultCAFile>false</loadDefaultCAFile></client></openSSL></clickhouse>")
    os.chmod(WORK, 0o755)  # mkdtemp makes it 0700
    for p in WORK.rglob("*"):
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    # The key belongs to the server's own user (uid 101 in the image) and nobody else may read it: set from inside a container, so the machine's user needs no sudo.
    docker("run", "--rm", "-u", "0", "-v", f"{pki}:/pki", "--entrypoint", "sh", CH_IMAGE, "-c", "chown 101:101 /pki/server.key && chmod 600 /pki/server.key")
    docker("rm", "-f", "chtls-server", "chtls-collector", check_=False)
    docker("network", "rm", "chtls-net", check_=False)
    docker("network", "create", "chtls-net")
    docker("rm", "-f", "chtls-server", check_=False)
    alias = []
    for h in sorted(all_hosts):
        alias += ["--network-alias", h]
    docker("run", "-d", "--user", "101:101", "--name", "chtls-server", "--network", "chtls-net", *alias, "-v", f"{pki}:/pki:ro", "-v", f"{cfgd}/tls.xml:/etc/clickhouse-server/config.d/tls.xml:ro",
           "-v", f"{usersd}/open.xml:/etc/clickhouse-server/users.d/open.xml:ro", "--entrypoint", "clickhouse-server", CH_IMAGE, "--config-file=/etc/clickhouse-server/config.xml")
    up = False
    for _ in range(90):
        p = docker("exec", "chtls-server", "clickhouse-client", "--config-file", "/pki/client.xml", "--secure", "--port", "9440", "--host", "localhost", "-q", "SELECT 1", check_=False)
        if p.stdout.strip() == "1":
            up = True
            break
        time.sleep(2)
    check(up, "the test ClickHouse answers on 9440 with the test CA")
    if not up:
        diagnose(pki)
        return 1
    plain = docker("exec", "chtls-server", "clickhouse-client", "--port", "9000", "-q", "SELECT 1", check_=False)
    check(plain.returncode != 0, "the plain port 9000 is closed on the test ClickHouse")
    try:
        for c in CHARTS:
            run_chart(c, ca_good, ca_bad)
    finally:
        docker("rm", "-f", "chtls-collector", "chtls-server", check_=False)
        docker("network", "rm", "chtls-net", check_=False)
    log(f"\n{len(FAILS)} failed")
    for f in FAILS:
        log("  FAIL " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
