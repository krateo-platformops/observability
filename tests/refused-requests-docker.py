#!/usr/bin/env python3
"""krateo_collector_requests_refused (otel-collector-daemonset 0.1.65), with the REAL contrib collector and the chart's OWN rendered telemetry
(level, views), self-telemetry processors and pipelines; only the sink is a file exporter (JSON lines) instead of ClickHouse, and a dead exporter
(otlp_grpc/dead) lets a record fail to send.

What is shown, from what the collector WROTE (whole lines only):
  1  HTTP malformed body, 200 requests, each with a DIFFERENT Host header: ONE stored series {transport=http, status 400, route /v1/logs}, value 200
  2  HTTP body over the receiver's 8 MiB limit, plain and gzip: counted (status 400)
  3  gRPC 9 MB: counted (RESOURCE_EXHAUSTED); a call to a method that does not exist (200 different names): UNIMPLEMENTED, not counted, no series per name
  4  NOT counted: a normal HTTP request (200), GET /v1/logs, a POST with another Content-Type, an empty JSON request, a TCP connect that sends
     nothing, the health check port; a normal gRPC call
  5  the labels of every stored series of the new metric are exactly transport, status and (HTTP) route; no server.address, server.port, method
  6  krateo_collector_records_lost from the dead exporter has no error.type / error.permanent label (as before the level change)
  7  the collector's own pull endpoint: the number of series, none with a server_address label; memory figures printed (before and after 2,000
     requests with 2,000 different Host headers)
Run: python3 tests/refused-requests-docker.py [repo-root]   Needs docker, helm, PyYAML, network for pip (the gRPC sender runs in a python container)."""
import gzip
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".").resolve()
failures = []
# the gRPC sender runs in this image, by digest (python:3.12-slim)
PY_IMAGE = "python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def sh(*cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(list(cmd), **kw)


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def render():
    r = sh("helm", "template", "t", str(ROOT / "charts/otel-collector-daemonset"), "-n", "krateo-system", "--set", "auditCollector.enabled=true")
    if r.returncode:
        raise SystemExit("helm template failed: " + r.stderr[-400:])
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-audit"))
    wl = next(d for d in docs if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit"))
    return yaml.safe_load(cm["data"]["relay"]), wl["spec"]["template"]["spec"]["containers"][0]["image"]


def build_config(relay):
    """The chart's audit pod config, cut down: its telemetry and its self pipelines as rendered, the sink swapped for a file."""
    pipes = {n: dict(p) for n, p in relay["service"]["pipelines"].items() if n.startswith("metrics/self-")}
    assert "metrics/self-refused" in pipes, "the chart did not render metrics/self-refused"
    need_proc = {x for p in pipes.values() for x in p.get("processors", [])}
    cfg = {
        "extensions": {"health_check": {"endpoint": "0.0.0.0:13133"}},
        "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317", **{k: v for k, v in relay["receivers"]["otlp"]["protocols"]["grpc"].items() if k != "endpoint"}},
                                             "http": {"endpoint": "0.0.0.0:4318", **{k: v for k, v in relay["receivers"]["otlp"]["protocols"]["http"].items() if k != "endpoint"}}}},
                      "otlp/self": relay["receivers"]["otlp/self"]},
        "processors": {k: relay["processors"][k] for k in need_proc},
        "exporters": {"file/metrics": {"path": "/out/metrics.json", "flush_interval": "1s"},
                      "otlp_grpc/dead": {"endpoint": "dead-host.invalid:4317", "tls": {"insecure": True}, "retry_on_failure": {"enabled": False}, "sending_queue": {"enabled": True, "queue_size": 10}, "timeout": "2s"}},
        "service": {"extensions": ["health_check"], "telemetry": yaml.safe_load(yaml.safe_dump(relay["service"]["telemetry"])), "pipelines": {}},
    }
    for n, p in pipes.items():
        p["exporters"] = ["file/metrics"]
        cfg["service"]["pipelines"][n] = p
    cfg["service"]["pipelines"]["logs"] = {"receivers": ["otlp"], "exporters": ["otlp_grpc/dead"]}
    readers = cfg["service"]["telemetry"]["metrics"]["readers"]
    for r in readers:  # an export every 5 s, not 60 s
        if "periodic" in r:
            r["periodic"]["interval"] = 5000
    # the chart's own pull reader listens on the pod's address (an environment value of the pod); here on every address, and never two readers on one port
    pull = [x for x in readers if "pull" in x]
    for x in pull:
        x["pull"]["exporter"]["prometheus"].update({"host": "0.0.0.0", "port": 8888})
    if not pull:
        readers.append({"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}})
    return cfg


def record(size):
    return {"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"logRecords": [{"timeUnixNano": "1700000000000000000", "severityNumber": 9, "body": {"stringValue": "x" * size}}]}]}]}


def http(port, data=None, headers=None, method=None, path="/v1/logs"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


GRPC = r"""
import sys, grpc
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as p, logs_service_pb2_grpc as g
from opentelemetry.proto.logs.v1 import logs_pb2 as l
from opentelemetry.proto.common.v1 import common_pb2 as c
target, mode = sys.argv[1], sys.argv[2]
ch = grpc.insecure_channel(target, options=[("grpc.max_send_message_length", 40 << 20)])
def req(size):
    rec = l.LogRecord(time_unix_nano=1700000000000000000, severity_number=9, body=c.AnyValue(string_value="x" * size))
    return p.ExportLogsServiceRequest(resource_logs=[l.ResourceLogs(scope_logs=[l.ScopeLogs(log_records=[rec])])])
if mode == "unknown":
    out = {}
    for i in range(200):
        try:
            ch.unary_unary(f"/no.such.Service{i}/Method", request_serializer=lambda x: x, response_deserializer=lambda x: x)(b"", timeout=10)
        except grpc.RpcError as e:
            out[e.code().name] = out.get(e.code().name, 0) + 1
    print("GRPC-CODES", out)
else:
    try:
        g.LogsServiceStub(ch).Export(req(9 * 1024 * 1024 if mode == "big" else 100), timeout=60)
        print("GRPC-CODES OK")
    except grpc.RpcError as e:
        print("GRPC-CODES", e.code().name)
"""


def read_series(path):
    """Whole lines only (the file is being written): every data point of krateo_collector_requests_refused and krateo_collector_records_lost."""
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return {}
    out = {}
    for ln in raw.rpartition("\n")[0].splitlines():
        try:
            doc = json.loads(ln)
        except ValueError:
            continue
        for rm in doc.get("resourceMetrics", []):
            for sm in rm.get("scopeMetrics", []):
                for m in sm.get("metrics", []):
                    for dp in (m.get("sum") or {}).get("dataPoints", []):
                        attrs = tuple(sorted((a["key"], next(iter(a["value"].values()))) for a in dp.get("attributes", [])))
                        val = float(dp.get("asInt", dp.get("asDouble", 0)))
                        out.setdefault(m["name"], {})[attrs] = val  # the last (cumulative) value of each series
    return out


def mem(name):
    r = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", name)
    return r.stdout.strip()


def main():
    relay, image = render()
    work = pathlib.Path(tempfile.mkdtemp(prefix="rreq-"))
    work.chmod(0o755)
    out = work / "out"
    out.mkdir()
    out.chmod(0o777)
    (work / "otel.yaml").write_text(yaml.safe_dump(build_config(relay), sort_keys=False))
    (work / "otel.yaml").chmod(0o644)
    (work / "sender.py").write_text(GRPC)
    (work / "sender.py").chmod(0o644)
    pip = work / "pip"
    pip.mkdir()
    pip.chmod(0o777)
    net, name = f"rreq-net-{int(time.time())}", f"rreq-{int(time.time())}"
    sh("docker", "network", "create", net)
    try:
        sh("docker", "pull", PY_IMAGE)
        pr = sh("docker", "run", "--rm", "-v", f"{pip}:/pip", PY_IMAGE, "pip", "install", "-q", "--target", "/pip", "grpcio", "opentelemetry-proto")
        print(f"  pip install of the sender's libraries: rc {pr.returncode} {pr.stderr[-200:]}", flush=True)
        http_p, hp, mp = free_port(), free_port(), free_port()
        # the pod variables the chart's config reads (the pull reader's host and the resource attributes)
        envs = [x for n in ("MY_POD_IP", "OTEL_K8S_NODE_NAME", "OTEL_K8S_NAMESPACE", "OTEL_K8S_NODE_IP", "OTEL_K8S_POD_IP", "OTEL_K8S_POD_NAME") for x in ("-e", f"{n}={'127.0.0.1' if n.endswith('IP') else 'test'}")]
        r = sh("docker", "run", "-d", *envs, "--name", name, "--network", net, "--network-alias", name, "--user", "10001", "-p", f"127.0.0.1:{http_p}:4318", "-p", f"127.0.0.1:{hp}:13133",
               "-p", f"127.0.0.1:{mp}:8888", "-v", f"{work}/otel.yaml:/cfg/otel.yaml:ro", "-v", f"{out}:/out", image, "--config=/cfg/otel.yaml")
        if not check(r.returncode == 0, f"the collector started ({r.stderr[-200:]})"):
            return 1
        ok = False
        for _ in range(60):
            if http(hp, path="/") == 200:
                ok = True
                break
            time.sleep(1)
        if not check(ok, "the collector is ready"):
            print(sh("docker", "logs", "--tail", "30", name).stderr)
            return 1
        mem0 = mem(name)

        def grpc(mode):
            rr = sh("docker", "run", "--rm", "--network", net, "-v", f"{work}/sender.py:/s/sender.py:ro", "-v", f"{pip}:/pip", "-e", "PYTHONPATH=/pip", PY_IMAGE, "python", "/s/sender.py", f"{name}:4317", mode)
            m = re.search(r"GRPC-CODES (.*)", rr.stdout)
            if not m:
                print(f"  sender {mode}: stdout {rr.stdout[-200:]!r} stderr {rr.stderr[-300:]!r}", flush=True)
            return m.group(1) if m else "no-answer"

        # NOT counted
        n_not = {}
        n_not["http 200"] = http(http_p, json.dumps(record(100)).encode(), {"Content-Type": "application/json"})
        n_not["GET /v1/logs"] = http(http_p, None, {})
        n_not["POST text/plain"] = http(http_p, b"x", {"Content-Type": "text/plain"})
        n_not["POST {}"] = http(http_p, b"{}", {"Content-Type": "application/json"})
        n_not["health check"] = http(hp, path="/")
        import socket
        s = socket.create_connection(("127.0.0.1", http_p), timeout=5)
        s.close()
        n_not["tcp connect only"] = "closed"
        n_not["grpc normal"] = grpc("normal")
        n_not["grpc 200 unknown methods"] = grpc("unknown")
        print(f"  answers to what must NOT be counted: {n_not}", flush=True)
        # counted
        codes = {}
        for i in range(200):
            code = http(http_p, b"this is not otlp", {"Content-Type": "application/json", "Host": f"host-{i}.example"})
            codes[code] = codes.get(code, 0) + 1
        print(f"  200 x malformed with different Host headers: {codes}", flush=True)
        big = 9 * 1024 * 1024
        c_plain = http(http_p, json.dumps(record(big)).encode(), {"Content-Type": "application/json"})
        c_gzip = http(http_p, gzip.compress(json.dumps(record(big)).encode()), {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        c_grpc = grpc("big")
        check(c_plain == 400 and c_gzip == 400, f"2: the 9 MB request answered 400, plain {c_plain} and gzip {c_gzip}")
        check(c_grpc == "RESOURCE_EXHAUSTED", f"3: gRPC 9 MB answered RESOURCE_EXHAUSTED ({c_grpc})")
        mem1 = mem(name)
        for i in range(2000):
            http(http_p, b"not otlp", {"Content-Type": "application/json", "Host": f"many-{i}.example:{20000 + i}"})
        # let the SDK export (5 s) and the file flush
        time.sleep(15)
        mem2 = mem(name)
        print(f"  memory of the collector: at the start {mem0}; after the first refusals {mem1}; after 2,000 more requests with 2,000 different Host headers {mem2}", flush=True)
        series = read_series(out / "metrics.json")
        ref = series.get("krateo_collector_requests_refused", {})
        print("  stored series of krateo_collector_requests_refused:", flush=True)
        for a, v in sorted(ref.items()):
            print(f"       {dict(a)}  value {v:g}", flush=True)
        http_400 = [(a, v) for a, v in ref.items() if dict(a).get("transport") == "http" and str(dict(a).get("http.response.status_code")) == "400"]
        check(len(http_400) == 1, f"1: ONE stored series for HTTP 400 although every request had its own Host ({len(http_400)})")
        check(http_400 and http_400[0][1] >= 200 + 2 + 2000 - 5, f"1: its value counts the refusals (is {http_400[0][1] if http_400 else None})")
        check(any(dict(a).get("transport") == "grpc" and dict(a).get("rpc.response.status_code") == "RESOURCE_EXHAUSTED" for a in ref), "3: a series for gRPC RESOURCE_EXHAUSTED is stored")
        bad = [dict(a) for a in ref if not set(dict(a)) <= {"transport", "http.route", "http.response.status_code", "rpc.response.status_code"}]
        check(not bad, f"5: the stored series carry only transport, route and status ({bad[:2]})")
        extra = [dict(a) for a in ref if dict(a).get("transport") == "grpc" and ("rpc.response.status_code" not in dict(a) or dict(a)["rpc.response.status_code"] not in ("RESOURCE_EXHAUSTED", "INVALID_ARGUMENT"))]
        check(not extra and all(str(dict(a).get("http.response.status_code")) in ("400", "413") for a in ref if dict(a).get("transport") == "http"),
              f"4: nothing but 400/413 and RESOURCE_EXHAUSTED/INVALID_ARGUMENT is stored ({len(ref)} series: the 200s, the 405, the 415, the unknown methods are not)")
        lost = series.get("krateo_collector_records_lost", {})
        print(f"  krateo_collector_records_lost series: {[dict(a) for a in lost]}", flush=True)
        check(all(not ({"error.type", "error.permanent"} & set(dict(a))) for a in lost), "6: the lost-records series carry no error.type / error.permanent label")
        with urllib.request.urlopen(f"http://127.0.0.1:{mp}/metrics", timeout=10) as r:
            body = r.read().decode()
        lines = [ln for ln in body.rpartition("\n")[0].splitlines() if ln and not ln.startswith("#")]
        # only the servers' own families: the exporters' series carry server.address of OUR configured target (the dead exporter), which is not the caller's
        sa = [ln for ln in lines if ln.startswith(("http_server", "rpc_server")) and ("server_address" in ln or "server_port" in ln)]
        hits = {}
        for ln in lines:
            if "server_address" in ln or "server_port" in ln:
                hits[re.match(r"^(\S+?)[{ ]", ln).group(1)] = hits.get(re.match(r"^(\S+?)[{ ]", ln).group(1), 0) + 1
        print(f"  series with a server_address or server_port label, by name: {hits}", flush=True)
        made_up = re.findall(r"(?:host-\d+\.example|many-\d+\.example)", body) + re.findall(r"(?:host-\d+\.example|many-\d+\.example)", (out / "metrics.json").read_text() if (out / "metrics.json").exists() else "")
        check(not made_up, f"7: none of the 2,200 made-up Host names appears on the pull endpoint or in the stored metrics ({len(made_up)} hits)")
        names = {}
        for ln in lines:
            n = re.match(r"^(\S+?)[{ ]", ln).group(1)
            names[n] = names.get(n, 0) + 1
        print(f"  pull endpoint: {len(lines)} series; http_server_*/rpc_server_*: {sum(c for n, c in names.items() if n.startswith(('http_server', 'rpc_server')))}; per name (top 12): " + ", ".join(f"{n}={c}" for n, c in sorted(names.items(), key=lambda x: -x[1])[:12]), flush=True)
        check(not sa, f"7: no http_server_* / rpc_server_* series carries server_address or server_port ({len(sa)})")
        check(n_not["http 200"] == 200 and n_not["grpc normal"] == "OK", f"4: the controls: a normal HTTP request is answered 200 and a normal gRPC call OK ({n_not['http 200']}, {n_not['grpc normal']}), and neither is stored (above)")
    finally:
        sh("docker", "logs", "--tail", "5", name)
        sh("docker", "rm", "-f", name)
        sh("docker", "network", "rm", net)
    print(f"{'FAIL' if failures else 'PASS'}: {len(failures)} failures", flush=True)
    return 1 if failures else 0


sys.exit(main())
