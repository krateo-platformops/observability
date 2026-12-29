#!/usr/bin/env python3
"""The audit row of a caller with many groups reaches krateo_audit whole (otel-collector-daemonset, user.roles from `groups`).

tests/gateway-audit-docker.py proves what the projection writes; this proves what the table keeps. A throwaway ClickHouse (the
production image) and the collector as the chart renders it, its `clickhouse/audit` exporter pointed at that server, are started on
one Docker network. The gateway's own samples with a comma, quotes, non-ASCII and 200 groups (tests/fixtures/agentgateway-0.8.30-
groups-samples.txt) are sent as access-log records; the row is read back from krateo_audit with `groups` undone to the list it
was, and compared with the list the gateway sent: the same entries, the same order, nothing cut, nothing split.

Run: python3 tests/gateway-audit-groups-clickhouse-docker.py [repo-root]
Needs docker, helm. Exit 0 = every expectation held.
"""
import copy
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("gwaudit", HERE / "gateway-audit-docker.py")
G = importlib.util.module_from_spec(spec)
spec.loader.exec_module(G)

IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # the production version, as tests/audit-reconcile-join-docker.py
CASES = ["gtext-comma", "gtext-quotes", "gtext-nonascii", "gtext-many200", "gjson-comma", "gjson-quotes", "gjson-nonascii", "gjson-many200"]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    relay, image = G.render(root)
    svc = relay["service"]["pipelines"]
    pipe = copy.deepcopy(svc["logs/gateway-audit"])
    used = {x for x in pipe["processors"]} - {"k8sattributes"}
    pipe["processors"] = [x for x in pipe["processors"] if x != "k8sattributes"]
    assert pipe["exporters"] == ["clickhouse/audit"] or "clickhouse/audit" in pipe["exporters"], pipe["exporters"]
    pipe["exporters"] = ["clickhouse/audit"]
    pipe["receivers"] = ["otlp"]
    net = "gwgrp-" + uuid.uuid4().hex[:6]
    ch = net + "-ch"
    exp = copy.deepcopy(relay["exporters"]["clickhouse/audit"])
    exp["endpoint"] = f"tcp://{ch}:9000"
    exp.pop("username", None); exp.pop("password", None)
    exp["timeout"] = "30s"
    cfg = {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {k: v for k, v in relay["processors"].items() if k in used},
        "exporters": {"clickhouse/audit": exp},
        "service": {"pipelines": {"logs/gateway-audit": pipe}},
    }
    work = pathlib.Path(tempfile.mkdtemp(prefix="gwgrp-")); os.chmod(work, 0o755)
    (work / "otel.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False)); os.chmod(work / "otel.yaml", 0o644)
    col = net + "-col"
    base = G.fixtures(root)
    a2a = next(r for r in base if (lambda a: a.get("protocol") == "a2a" and a.get("principal") == "human" and "act" not in a)(G.attrs_of(r[2])))
    samples = G.groups_samples()
    G.sh("docker", "network", "create", net)
    try:
        G.sh("docker", "run", "-d", "--name", ch, "--network", net, "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", IMAGE)
        for _ in range(120):
            if G.sh("docker", "exec", ch, "clickhouse-client", "-q", "SELECT 1", check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            raise SystemExit("clickhouse never answered")
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        import chart_schema  # krateo_audit comes from the chart's schema Job: the chart's audit exporter creates no table
        rc_schema, log_schema = chart_schema.make_tables(ch, pathlib.Path(__file__).resolve().parent.parent)
        if rc_schema != 0:
            raise SystemExit("the chart's schema Job failed: " + log_schema[-300:])
        G.sh("docker", "run", "-d", "--name", col, "--network", net, "-p", "127.0.0.1::4318", "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
        port = G.sh("docker", "port", col, "4318/tcp").stdout.split(":")[-1].strip()
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read(); break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(0.5)
        together = []
        for tid in CASES:
            team, grp = samples[tid]
            res, sc, lr = a2a
            lr = copy.deepcopy(lr)
            G.set_attr(lr, "team", team); G.set_attr(lr, "groups", grp); G.set_attr(lr, "user_agent", f"facts-test/{tid}")
            req = G.wrap(res, sc, lr)
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(),
                                   headers={"content-type": "application/json"}, method="POST"), timeout=10).read()
            lr = copy.deepcopy(lr); G.set_attr(lr, "user_agent", f"facts-test/{tid}/together")
            together.append(G.convert_request(G.wrap(res, sc, lr)))
        # the same cases once more, all in one request and in the names of agentgateway 1.6 and later
        packets = G.one_packet(together)
        G.check(len(packets) == 1, f"{len(together)} rows in {len(packets)} request")
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(packets[0]).encode(),
                               headers={"content-type": "application/json"}, method="POST"), timeout=10).read()
        rows = {}
        for _ in range(60):
            time.sleep(1)
            out = G.sh("docker", "exec", ch, "clickhouse-client", "-q",
                       "SELECT LogAttributes['user_agent.original'] AS ua, LogAttributes['user.roles'] AS roles FROM krateo_audit FORMAT JSONEachRow", check=False).stdout
            rows = {}
            for line in out.splitlines():
                j = json.loads(line)
                rows[j["ua"]] = j["roles"]
            if len(rows) >= 2 * len(CASES):
                break
        for tid in [*CASES, *(f"{t}/together" for t in CASES)]:
            want = json.loads(samples[tid.split("/")[0]][1])
            raw = rows.get(f"facts-test/{tid}")
            try:
                got = json.loads(raw) if raw is not None else None
            except ValueError:
                got = f"not JSON: {raw[:60]!r}"
            G.check(got == want, f"{tid}: krateo_audit holds user.roles whole ({len(want)} entries, {len(raw or '')} characters stored; got {str(got)[:80]})")
    finally:
        if os.environ.get("SHOW_LOGS") == "1":
            print(G.sh("docker", "logs", "--tail", "60", col, check=False).stderr[-4000:])
        G.sh("docker", "rm", "-f", col, ch, check=False)
        G.sh("docker", "network", "rm", net, check=False)
    if G.FAILS:
        print(f"{len(G.FAILS)} expectation(s) failed"); sys.exit(1)
    print("all expectations held")


if __name__ == "__main__":
    main()
