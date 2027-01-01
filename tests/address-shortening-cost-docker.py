#!/usr/bin/env python3
"""What the shortening of visitors' addresses costs a collector on ordinary pod log lines (otel-collector-daemonset 0.1.59).

200,000 log records WITHOUT `src.addr` or `client.address` (the common case: every statement is gated on the line mentioning one) go
through the rendered `logs` pipeline (the masking `transform`, then the file exporter), twice with the shortening processor and twice
without, alternating. Printed: the wall time until the last record is written and, where the host exposes the container's cgroup
(Linux, cgroup v2), the CPU seconds it used. A difference above 5 percent is printed as a FINDING
for a person to read. Above 15 percent it FAILS: that is the gate (0.1.59 measured about 5 percent with statement groups; without them 336).

Run: python3 tests/address-shortening-cost-docker.py [repo-root]
"""
import copy
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
PROC = "transform/address-minimise-log"
APROC = "transform/address-minimise-audit"
CLAIMED = "krateo.request.claimed_addresses"  # 0.1.77: the addresses named by a request's headers
RECORDS, PER_REQUEST = 200_000, 500


def sh(*args, check=True):
    return subprocess.run(list(args), check=check, capture_output=True, text=True)


def render(root):
    require_vendored(str(root / CHART))
    out = sh("helm", "template", "cost", str(root / CHART), "-n", "krateo-system", "--set-json",
             'opentelemetry-collector.config.addressMinimisation.textKeys=["src.addr","client.address","ipAddress"]').stdout  # three keys: one text search each
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return ottl_text.load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def config(relay, with_proc):
    procs = ["transform"] + ([PROC] if with_proc else [])
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "processors": {k: copy.deepcopy(relay["processors"][k]) for k in procs},
            "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": procs, "exporters": ["file"]}}}}


def request(i, addr=False):
    tail = " src.addr=203.0.113.7:40000" if addr else ""
    recs = [{"timeUnixNano": str(time.time_ns()), "severityText": "INFO",
             "body": {"stringValue": f"2026-12-22T10:00:00Z info request handled id={i * PER_REQUEST + j} path=/v1/items/{j} status=200 duration_ms={j % 90}{tail}"},
             "attributes": [{"key": "k8s.pod.name", "value": {"stringValue": "p"}}] + ([{"key": "client.address", "value": {"stringValue": "203.0.113.7"}}] if addr else [])} for j in range(PER_REQUEST)]
    return json.dumps({"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"scope": {"name": "app"}, "logRecords": recs}]}]}).encode()


def cpu_seconds(cid):
    for path in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/cpu.stat", f"/sys/fs/cgroup/docker/{cid}/cpu.stat"):
        try:
            for line in pathlib.Path(path).read_text().splitlines():
                if line.startswith("usage_usec"):
                    return int(line.split()[1]) / 1e6
        except OSError:
            continue
    return None


def run_once(image, cfg, bodies):
    work = pathlib.Path(tempfile.mkdtemp(prefix="addrcost-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    os.chmod(work / "otel.yaml", 0o644)
    name = "addrcost-" + uuid.uuid4().hex[:8]
    port = free_port()
    try:
        cid = sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out",
                 image, "--config=/cfg/otel.yaml").stdout.strip()
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
                break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.5)
        c0 = cpu_seconds(cid)
        t0 = time.time()
        for body in bodies:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=body, headers={"content-type": "application/json"}, method="POST"), timeout=60).read()
        out = work / "out" / "logs.jsonl"
        last, stable = -1, 0
        while stable < 3:
            time.sleep(1)
            size = out.stat().st_size if out.exists() else 0
            stable = stable + 1 if size == last else 0
            last = size
        wall = time.time() - t0 - 3
        c1 = cpu_seconds(cid)
        return wall, (None if c0 is None or c1 is None else c1 - c0), last
    finally:
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def audit_request(i, n=500, claimed=()):
    recs = []
    for j in range(n):
        attrs = {"event.name": "audit", "krateo.action": "kube.request", "krateo.audit.outcome": "success", "krateo.audit.verb": "get",
                 "krateo.audit.object_ref.resource": "pods", "krateo.request.client_address": "203.0.113.9", "k8s.namespace.name": "tenant-a"}
        recs.append({"timeUnixNano": str(time.time_ns()), "severityText": "INFO",
                     "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]
                     + [{"key": "krateo.request.source_ips", "value": {"arrayValue": {"values": [{"stringValue": "203.0.113.9"}, {"stringValue": "10.0.0.7"}]}}}]
                     + ([{"key": CLAIMED, "value": {"arrayValue": {"values": [{"stringValue": x} for x in claimed]}}}] if claimed else [])})
    return json.dumps({"resourceLogs": [{"resource": {"attributes": []}, "scopeLogs": [{"scope": {"name": "audit"}, "logRecords": recs}]}]}).encode()


def audit_cost(root, image, relay):
    """Information only: the audit processor on 100,000 records that match nothing, with the default (no resources) and with a real list of
    administrators' actions (tests/fixtures/admin-actions-exact-address.yaml: about 80 more statements per record)."""
    entries = yaml.safe_load((root / "tests" / "fixtures" / "admin-actions-exact-address.yaml").read_text())
    out = sh("helm", "template", "cost", str(root / CHART), "-n", "krateo-system", "--set-json",
             "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps(entries)).stdout
    cm = next(d for d in yaml.safe_load_all(out) if d and d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    with_list = ottl_text.load(cm["data"]["relay"])
    bodies = [audit_request(i) for i in range(200)]
    for label, rl in (("default (no resources)", relay), ("the real list", with_list)):
        name = "transform/address-minimise-audit"
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
               "processors": {name: copy.deepcopy(rl["processors"][name])},
               "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
               "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": [name], "exporters": ["file"]}}}}
        n = sum(len(g["statements"]) for g in cfg["processors"][name]["log_statements"])
        wall, cpu, size = run_once(image, cfg, bodies)
        print(f"audit processor, {label}, {n} statements, 100000 records: {wall:.1f} s wall, cpu {'n/a' if cpu is None else f'{cpu:.1f} s'} (information, not a gate)", flush=True)


def claimed_cost(image, relay):
    """Information: what the second list of addresses costs an audit record (0.1.77), on 100,000 records each: without the statements of the field (the
    processor as it was), with them on records that do not have the field, and on records with 2 and with 32 entries. Every run must write its records."""
    without = copy.deepcopy(relay)
    for g in without["processors"][APROC]["log_statements"]:
        g["statements"] = [x for x in g["statements"] if CLAIMED not in x and not re.search(r'cache\["(?:c[0-7l][to]|clast|nclaimed)"\]', x)]
    many = [f"198.51.{100 + i}.{i + 1}" for i in range(32)]
    seen, ok = {}, True
    for rnd in range(2):
        for label, rl, claimed in (("without the statements of the field", without, ()), ("records without the field", relay, ()),
                                   ("records with 2 entries", relay, many[:2]), ("records with 32 entries", relay, many)):
            cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {APROC: copy.deepcopy(rl["processors"][APROC])},
                   "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
                   "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": [APROC], "exporters": ["file"]}}}}
            wall, cpu, size = run_once(image, cfg, [audit_request(i, claimed=claimed) for i in range(200)])
            ok = ok and size > 100_000 * 200
            seen.setdefault(label, []).append(wall if cpu is None else cpu)
            print(f"second list, run {rnd + 1}, {label}, {sum(len(g['statements']) for g in cfg['processors'][APROC]['log_statements'])} statements: {wall:.1f} s wall, cpu {'n/a' if cpu is None else f'{cpu:.1f} s'}, {size} bytes", flush=True)
    base = min(seen["without the statements of the field"])
    for label, v in seen.items():
        print(f"measured: second list, {label}: {min(v) * 10:.1f} microseconds per record, {(min(v) - base) * 10:+.1f} against the processor without it", flush=True)
    print(("PASS " if ok else "FAIL ") + "second list: every run wrote its 100000 records", flush=True)
    return ok


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = render(root)
    bodies = [request(i) for i in range(RECORDS // PER_REQUEST)]
    res = {True: [], False: []}
    for rnd in range(2):
        for with_proc in (False, True):
            wall, cpu, size = run_once(image, config(relay, with_proc), bodies)
            res[with_proc].append((wall, cpu, size))
            print(f"run {rnd + 1} {'with   ' if with_proc else 'without'} the shortening: {wall:.1f} s wall, cpu {'n/a' if cpu is None else f'{cpu:.1f} s'}, {size} bytes written", flush=True)
    ok = all(r[2] > 1_000_000 for v in res.values() for r in v)
    print(("PASS " if ok else "FAIL ") + f"every run wrote its {RECORDS} records")
    base, withp = min(r[0] for r in res[False]), min(r[0] for r in res[True])
    print(f"wall: {base:.1f} s without, {withp:.1f} s with ({(withp / base - 1) * 100:+.1f} percent)")
    cb = [r[1] for r in res[False] if r[1] is not None]
    cw = [r[1] for r in res[True] if r[1] is not None]
    if cb and cw:
        print(f"cpu: {min(cb):.1f} s without, {min(cw):.1f} s with ({(min(cw) / min(cb) - 1) * 100:+.1f} percent)")
        if min(cw) / min(cb) > 1.05:
            print("FINDING: more than 5 percent extra CPU on lines without an address; tell the owner before going on")
        if min(cw) / min(cb) > 1.15:
            print("FAIL more than 15 percent extra CPU on lines without an address")
            ok = False
    elif withp / base > 1.05:
        print("FINDING: more than 5 percent extra wall time on lines without an address; tell the owner before going on")
        if withp / base > 1.15:
            print("FAIL more than 15 percent extra wall time on lines without an address")
            ok = False
    # for information only: every line WITH an address (in the body and in client.address): what the work itself costs
    bodies2 = [request(i, addr=True) for i in range(RECORDS // PER_REQUEST)]
    for with_proc in (False, True):
        wall, cpu, size = run_once(image, config(relay, with_proc), bodies2)
        print(f"every line WITH an address, {'with   ' if with_proc else 'without'} the shortening: {wall:.1f} s wall, cpu {'n/a' if cpu is None else f'{cpu:.1f} s'} (information, not a gate)", flush=True)
    audit_cost(root, image, relay)
    ok = claimed_cost(image, relay) and ok
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
