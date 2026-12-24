#!/usr/bin/env python3
"""Which of the collector's own metrics move when a request is refused as over the size limit or unreadable (otel-collector-daemonset 0.1.65).

The REAL contrib collector (the chart's image) with the chart's own otlp receiver (the audit pod's: grpc max_recv_msg_size_mib and http
max_request_body_size from the render), the exporter replaced by `nop`, its own metrics pulled from :8888 at two telemetry levels (normal, detailed).
Per action the output lists EVERY series that moved (name, labels, change), so that an alert can be written against what is really there:
  http-normal      one normal record, HTTP JSON
  http-9mb         one record of 9 MB, HTTP JSON, plain                 (over the 8 MiB limit)
  http-gzip-9mb    the same, gzip: a few kB on the wire, over the limit once unpacked
  http-malformed   a body that is not OTLP
  grpc-normal      one normal record, gRPC
  grpc-9mb         one record of 9 MB, gRPC                          (the sender runs in a python container: pip install grpcio opentelemetry-proto)
CHECKS: every oversized or malformed action must show at least one moved series that carries the status (HTTP 400 / gRPC code 8 RESOURCE_EXHAUSTED);
the normal ones must show the 200 / OK series; otelcol_receiver_refused_log_records is printed beside them.
Run: python3 tests/receiver-refused-metrics-docker.py [repo-root]    Needs docker, helm, PyYAML, network for pip."""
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

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ".").resolve()
failures = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def sh(*cmd, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(list(cmd), **kw)


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def render():
    r = sh("helm", "template", "t", str(ROOT / "charts/otel-collector-daemonset"), "-n", "krateo-system", "--set", "auditCollector.enabled=true")
    if r.returncode:
        raise SystemExit("helm template failed: " + r.stderr[-400:])
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-audit"))
    wl = next(d for d in docs if d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"].endswith("-audit"))
    return yaml.safe_load(cm["data"]["relay"]), wl["spec"]["template"]["spec"]["containers"][0]["image"]


def record(size):
    return {"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"logRecords": [{"timeUnixNano": "1700000000000000000", "severityNumber": 9, "body": {"stringValue": "x" * size}}]}]}]}


def post(port, data, headers):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}"


def scrape(port):
    out = {}
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=10) as r:
        for ln in r.read().decode().splitlines():
            if ln.startswith("#") or not ln.strip():
                continue
            m = re.match(r"^(\S+?)(\{.*\})?\s+(\S+)(\s+\S+)?$", ln)
            if m:
                try:
                    out[(m.group(1), m.group(2) or "")] = float(m.group(3))
                except ValueError:
                    pass
    return out


def moved(before, after):
    rows = []
    for k, v in after.items():
        d = v - before.get(k, 0.0)
        if d != 0 and not k[0].endswith(("_bucket", "_sum")) and not k[0].startswith(("process_", "go_", "otelcol_process_")):
            rows.append((k[0], k[1], d))
    return sorted(rows)


GRPC_SENDER = r"""
import sys, grpc
from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as p, logs_service_pb2_grpc as g
from opentelemetry.proto.logs.v1 import logs_pb2 as l
from opentelemetry.proto.common.v1 import common_pb2 as c
size = int(sys.argv[2])
rec = l.LogRecord(time_unix_nano=1700000000000000000, severity_number=9, body=c.AnyValue(string_value="x" * size))
req = p.ExportLogsServiceRequest(resource_logs=[l.ResourceLogs(scope_logs=[l.ScopeLogs(log_records=[rec])])])
ch = grpc.insecure_channel(sys.argv[1], options=[("grpc.max_send_message_length", 40 << 20)])
try:
    g.LogsServiceStub(ch).Export(req, timeout=60)
    print("GRPC-CODE OK")
except grpc.RpcError as e:
    print("GRPC-CODE", e.code().name)
"""


def run_level(level, relay, image, net, work):
    name = f"rrm-{level}-{int(time.time())}"
    cfg = {
        "extensions": {"health_check": {"endpoint": "0.0.0.0:13133"}},
        "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317", "max_recv_msg_size_mib": relay["receivers"]["otlp"]["protocols"]["grpc"]["max_recv_msg_size_mib"]},
                                             "http": {"endpoint": "0.0.0.0:4318", "max_request_body_size": relay["receivers"]["otlp"]["protocols"]["http"]["max_request_body_size"]}}}},
        "exporters": {"nop": {}},
        "service": {"extensions": ["health_check"],
                    "telemetry": {"metrics": {"level": level, "readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                    "pipelines": {"logs": {"receivers": ["otlp"], "exporters": ["nop"]}}},
    }
    (work / "sender.py").write_text(GRPC_SENDER)
    (work / "sender.py").chmod(0o644)
    if not (work / "pip").exists():
        sh("docker", "pull", "python:3.12-slim")
        (work / "pip").mkdir()
        (work / "pip").chmod(0o777)
        pr = sh("docker", "run", "--rm", "-v", f"{work}/pip:/pip", "python:3.12-slim", "pip", "install", "-q", "--target", "/pip", "grpcio", "opentelemetry-proto")
        print(f"  pip install of the sender's libraries: rc {pr.returncode} {pr.stderr[-300:]}", flush=True)
    path = work / f"otel-{level}.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    path.chmod(0o644)
    http, met, hp = free_port(), free_port(), free_port()
    sh("docker", "rm", "-f", name)
    r = sh("docker", "run", "-d", "--name", name, "--network", net, "--network-alias", name, "-p", f"127.0.0.1:{http}:4318", "-p", f"127.0.0.1:{met}:8888", "-p", f"127.0.0.1:{hp}:13133",
           "-v", f"{path}:/cfg/otel.yaml:ro", image, "--config=/cfg/otel.yaml")
    if not check(r.returncode == 0, f"{level}: collector started ({r.stderr[-200:]})"):
        return
    ok = False
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{hp}/", timeout=2) as rr:
                ok = rr.status == 200
        except Exception:  # noqa: BLE001
            pass
        if ok:
            break
        time.sleep(1)
    if not check(ok, f"{level}: collector ready"):
        print(sh("docker", "logs", "--tail", "20", name).stderr)
        return
    big = 9 * 1024 * 1024
    series_start = len(scrape(met))
    hdr = {"Content-Type": "application/json"}
    actions = [
        ("http-normal", lambda: post(http, json.dumps(record(100)).encode(), hdr)),
        ("http-9mb", lambda: post(http, json.dumps(record(big)).encode(), hdr)),
        ("http-gzip-9mb", lambda: post(http, gzip.compress(json.dumps(record(big)).encode()), {**hdr, "Content-Encoding": "gzip"})),
        ("http-malformed", lambda: post(http, b"this is not otlp", hdr)),
    ]
    results = {}
    for label, fn in actions:
        before = scrape(met)
        code = fn()
        time.sleep(1)
        results[label] = (code, moved(before, scrape(met)))
    for label, size in (("grpc-normal", 100), ("grpc-9mb", big)):
        before = scrape(met)
        r = sh("docker", "run", "--rm", "--network", net, "-v", f"{work}/sender.py:/s/sender.py:ro", "-v", f"{work}/pip:/pip", "-e", "PYTHONPATH=/pip", "python:3.12-slim", "python", "/s/sender.py", f"{name}:4317", str(size))
        m = re.search(r"GRPC-CODE (\S+)", r.stdout)
        if not m:
            print(f"  sender stdout: {r.stdout[-300:]!r}\n  sender stderr: {r.stderr[-500:]!r}", flush=True)
        time.sleep(1)
        results[label] = (m.group(1) if m else "no-answer", moved(before, scrape(met)))
    total = scrape(met)
    sh("docker", "rm", "-f", name)
    names = {}
    for (n, _), _v in total.items():
        names[n] = names.get(n, 0) + 1
    print(f"  ==== telemetry level {level}: the endpoint has {len(total)} series now ({series_start} before the actions)", flush=True)
    print("       series per metric name: " + ", ".join(f"{n}={c}" for n, c in sorted(names.items(), key=lambda x: -x[1])[:15]), flush=True)
    print(f"       series of http_server_* / rpc_server_*: {sum(c for n, c in names.items() if n.startswith(('http_server', 'rpc_server')))}", flush=True)
    for label, (code, rows) in results.items():
        print(f"  -- {label}: the sender was answered {code}; {len(rows)} series moved", flush=True)
        for n, lab, d in rows:
            print(f"       {n}{lab}  +{d:g}", flush=True)
    return results


def has(rows, needle_re, name_re=""):
    return any(re.search(needle_re, lab) and re.search(name_re, n) for n, lab, _ in rows)


def main():
    relay, image = render()
    net = f"rrm-net-{int(time.time())}"
    sh("docker", "network", "create", net)
    work = pathlib.Path(tempfile.mkdtemp(prefix="rrm-"))
    work.chmod(0o755)
    try:
        for level in ("normal", "detailed"):
            res = run_level(level, relay, image, net, work)
            if not res:
                continue
            for label in ("http-9mb", "http-gzip-9mb", "http-malformed"):
                code, rows = res[label]
                check(code == 400, f"{level} {label}: HTTP answer is 400 (is {code})")
                check(has(rows, r'http_response_status_code="400"'), f"{level} {label}: a moved series carries http_response_status_code=\"400\"")
                check(not has(rows, "", r"^otelcol_receiver_refused_log_records"), f"{level} {label}: otelcol_receiver_refused_log_records did NOT move (the read of the source)")
            check(res["http-normal"][0] == 200 and has(res["http-normal"][1], r'http_response_status_code="200"'), f"{level} http-normal: 200, and a series with status 200 moved")
            code, rows = res["grpc-9mb"]
            check(code == "RESOURCE_EXHAUSTED", f"{level} grpc-9mb: the sender was answered RESOURCE_EXHAUSTED (is {code})")
            check(has(rows, r'rpc_grpc_status_code="8"|rpc_response_status_code="RESOURCE_EXHAUSTED"|status_code="RESOURCE_EXHAUSTED"|="8"'), f"{level} grpc-9mb: a moved series carries the gRPC status 8 / RESOURCE_EXHAUSTED (if red: the gRPC refusal is not on a metric; read the rows above)")
            check(not has(rows, "", r"^otelcol_receiver_refused_log_records"), f"{level} grpc-9mb: otelcol_receiver_refused_log_records did NOT move")
            check(res["grpc-normal"][0] == "OK", f"{level} grpc-normal: OK")
    finally:
        sh("docker", "network", "rm", net)
    print(f"{'FAIL' if failures else 'PASS'}: {len(failures)} failures", flush=True)
    return 1 if failures else 0


sys.exit(main())
