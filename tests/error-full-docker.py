#!/usr/bin/env python3
"""error_full never reaches the store or an export (docs/error-full.md), run as rendered in the pinned collector image.

  1. node agent: the RENDERED filelog operators and `transform` processor, fed container-format lines from a file (the real receiver
     path: CRI parser, JSON severity operators, recombine), and the same lines over OTLP, plus a record with the attribute. Each line of
     tests/fixtures/error-full-lines.json is checked: the sample text never comes out, in any field, and the result is the `expect` of the line
     (removed: other fields stay and the level is kept; withheld: the fixed text and the level; unchanged: byte for byte).
  2. export collector: the RENDERED log condition (`filter/scope`), run on the same lines and on the attribute: a record that carries the
     field in any spelling does not arrive, a record without it does (positive control).
  3. the cost, with --cost: CPU of the transform on ordinary lines with and without the rule (the median of five rounds, at most 0.04 cores more; the percentage is only printed).

Run: python3 tests/error-full-docker.py [repo-root] [--cost]      (needs docker, helm and PyYAML)
Exit 0 = every check passed.
"""
import copy
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml
from vendored import require as require_vendored
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

DS, EX = "charts/otel-collector-daemonset", "charts/otel-collector-export"
FIX = json.loads((pathlib.Path(__file__).resolve().parent / "fixtures" / "error-full-lines.json").read_text())
SAMPLE, WITHHELD = FIX["sample"], FIX["withheldText"]
LINES = FIX["lines"]


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def render(root, chart, *extra):
    require_vendored(str(root / chart))
    out = sh("helm", "template", "ef", str(root / chart), "-n", "krateo-system", *extra).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and any(k in d.get("data", {}) for k in ("relay", "config.yaml")))
    key = "relay" if "relay" in cm["data"] else "config.yaml"
    wl = next(d for d in docs if d["kind"] in ("DaemonSet", "Deployment"))
    return ottl_text.load(cm["data"][key]), wl["spec"]["template"]["spec"]["containers"][0]["image"]


from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)


def run(image, cfg, files, otlp_bodies, wait_files, mounts=(), after=None):
    """Start the collector with cfg, put `files` (relative path -> text) under /var/log/pods, post the OTLP bodies, return the lines of
    the output files named in wait_files (once they stop growing)."""
    work = pathlib.Path(tempfile.mkdtemp(prefix="errfull-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "pods").mkdir()
    for rel, text in files.items():
        f = work / "pods" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    for d in [work / "pods"] + [p for p in (work / "pods").rglob("*") if p.is_dir()]:
        os.chmod(d, 0o755)
    for f in (work / "pods").rglob("*"):
        if f.is_file():
            os.chmod(f, 0o644)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    os.chmod(work / "otel.yaml", 0o644)
    port, name = free_port(), "errfull-%d" % int(time.time() * 1000)
    sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-e", "MY_POD_IP=0.0.0.0", "-e", "K8S_NODE_NAME=n",
       "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", "-v", f"{work / 'pods'}:/var/log/pods:ro", image, "--config=/cfg/otel.yaml")
    try:
        for _ in range(90):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
                break
            except urllib.error.HTTPError:
                break
            except OSError:
                time.sleep(1)
        for body in otlp_bodies:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=body, headers={"content-type": "application/json"}, method="POST"), timeout=30).read()
        if after:
            after(port)
        last, stable = {}, 0
        for _ in range(60):
            time.sleep(1)
            cur = {n: ((work / "out" / n).stat().st_size if (work / "out" / n).exists() else 0) for n in wait_files}
            stable = stable + 1 if cur == last and all(cur.values()) else 0
            last = cur
            if stable >= 3:
                break
        res = {n: (work / "out" / n).read_text().rpartition("\n")[0].splitlines() if (work / "out" / n).exists() else [] for n in wait_files}  # whole lines only: the collector may be writing the last one
        if not any(res.values()):
            print(sh("docker", "logs", name, check=False).stderr[-3000:])
        return res
    finally:
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def records(jsonl):
    out = []
    for l in jsonl:
        for rl in json.loads(l).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for r in sl.get("logRecords", []):
                    b = r.get("body") or {}
                    out.append({"body": b.get("stringValue") if "stringValue" in b else json.dumps(b, sort_keys=True), "sev": r.get("severityText", ""),
                                "attrs": {a["key"]: a["value"] for a in r.get("attributes", [])},
                                "res": {a["key"]: a["value"] for a in rl.get("resource", {}).get("attributes", [])}})
    return out


def otlp(bodies=(), attrs=None, res=None, n=1):
    recs = []
    for b in bodies:
        recs.append({"timeUnixNano": str(time.time_ns()), "severityText": "ERROR", "body": {"stringValue": b},
                     "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in (attrs or {}).items()]})
    return json.dumps({"resourceLogs": [{"resource": {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in (res or {}).items()]},
                                         "scopeLogs": [{"scope": {"name": "t"}, "logRecords": recs}]}]}).encode()


def go_sender(port):
    """The OpenTelemetry slog bridge in a small Go program (tests/otelslog-sender), straight to the collector's OTLP/HTTP port: what the
    bridge really sends, not a hand-written body. go.mod and go.sum are committed and the vendor folder is not, so the modules come from the module
    proxy (checked against go.sum). A package that carries a vendor folder made with `go mod vendor` from the same go.mod is built from it, with no network."""
    sender = pathlib.Path(__file__).resolve().parent / "otelslog-sender"
    vendored = (sender / "vendor" / "modules.txt").is_file()
    src = pathlib.Path(tempfile.mkdtemp(prefix="sender-"))
    shutil.copytree(sender, src, dirs_exist_ok=True)
    os.chmod(src, 0o777)
    flags = ["-e", "GOFLAGS=-mod=vendor", "-e", "GOPROXY=off"] if vendored else ["-e", "GOFLAGS=-mod=readonly", "-e", "GOPROXY=https://proxy.golang.org,direct"]
    r = sh("docker", "run", "--rm", "--network", "host", "-v", f"{src}:/src", "-w", "/src", "-e", f"ENDPOINT=127.0.0.1:{port}", "-e", f"SAMPLE={SAMPLE}",
           *flags, "-e", "GOTOOLCHAIN=local", "-e", "GOCACHE=/tmp/gocache", "-e", "HOME=/tmp", "golang:1.26", "go", "run", ".", check=False)
    shutil.rmtree(src, ignore_errors=True)
    if r.returncode:
        print("FAIL the Go sender did not run:\n" + (r.stdout + r.stderr)[-2500:], flush=True)
    return r.returncode == 0


def sv(x):
    return {"stringValue": x}


def kvl(d):
    return {"kvlistValue": {"values": [{"key": k, "value": v} for k, v in d.items()]}}


def arr(items):
    return {"arrayValue": {"values": items}}


def attrs_of(d):
    return [{"key": k, "value": v} for k, v in d.items()]


def raw_record(body, attrs=None, res=None):
    return {"body": body, "attrs": attrs or {}, "res": res or {}}


def otlp_raw(recs):
    """OTLP/JSON with attribute and body values of any shape (maps, lists): one resourceLogs entry per record."""
    return json.dumps({"resourceLogs": [{"resource": {"attributes": attrs_of(r["res"])}, "scopeLogs": [{"scope": {"name": "t"}, "logRecords": [
        {"timeUnixNano": str(time.time_ns()), "severityText": "ERROR", "body": r["body"], "attributes": attrs_of(r["attrs"])}]}]} for r in recs]}).encode()


# the shapes a field can arrive in over OTLP, other than a plain top-level string attribute. `survives` = what must still be on the record.
SHAPES = [
    ("nested-attr", raw_record(sv("case:nested-attr"), {"keep": sv("yes"), "error": kvl({"error_full": sv(SAMPLE), "type": sv("t")})}), {"keep"}),
    ("dotted-key", raw_record(sv("case:dotted-key"), {"keep": sv("yes"), "g.error_full": sv(SAMPLE)}), {"keep"}),
    ("deep-attr", raw_record(sv("case:deep-attr"), {"keep": sv("yes"), "a": kvl({"b": kvl({"error_full": sv(SAMPLE)})})}), {"keep"}),
    ("list-of-maps", raw_record(sv("case:list-of-maps"), {"keep": sv("yes"), "items": arr([kvl({"error_full": sv(SAMPLE)})])}), set()),
    ("resource-nested", raw_record(sv("case:resource-nested"), {"keep": sv("yes")}, {"service.name": sv("s"), "grp": kvl({"error_full": sv(SAMPLE)})}), {"keep"}),
    ("body-map-top", raw_record(kvl({"error_full": sv(SAMPLE), "level": sv("info")}), {"case": sv("body-map-top")}), {"case"}),
    ("body-map-nested", raw_record(kvl({"a": kvl({"error_full": sv(SAMPLE)})}), {"case": sv("body-map-nested")}), {"case"}),
]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    failed = False

    def check(ok, msg):
        nonlocal failed
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)

    relay, image = render(root, DS)
    fl = copy.deepcopy(relay["receivers"]["filelog"])
    for k in ("exclude", "storage", "include_file_name_resolved"):
        fl.pop(k, None)
    fl.update({"include": ["/var/log/pods/*/*/*.log"], "start_at": "beginning"})
    # a line, alone in its own container
    files = {f"ns_pod{i}_00000000-0000-0000-0000-00000000000{i % 10}/app/0.log":
             f"2026-12-23T10:00:00.000000000Z stdout F {l['line']}\n" for i, l in enumerate(LINES)}
    cfg = {"receivers": {"filelog": fl, "otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
           "processors": {"transform": copy.deepcopy(relay["processors"]["transform"])},
           "exporters": {"file/fl": {"path": "/out/fl.jsonl", "flush_interval": "1s"}, "file/ot": {"path": "/out/ot.jsonl", "flush_interval": "1s"}},
           "service": {"pipelines": {"logs/fl": {"receivers": ["filelog"], "processors": ["transform"], "exporters": ["file/fl"]},
                                     "logs/ot": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file/ot"]}}}}
    bodies = [otlp([l["line"] for l in LINES]),
              otlp(["ordinary line"], attrs={"error_full": SAMPLE, "keep": "yes"}, res={"error_full": SAMPLE, "k8s.pod.name": "p"}),
              otlp_raw([x[1] for x in SHAPES] + [raw_record(sv("case:clean"), {"keep": sv("yes")})])]
    out = run(image, cfg, files, bodies, ["fl.jsonl", "ot.jsonl"])
    allout = "\n".join(out["fl.jsonl"] + out["ot.jsonl"])
    check(bool(out["fl.jsonl"]) and bool(out["ot.jsonl"]), "the node agent wrote records on both paths (filelog, OTLP)")
    check(SAMPLE not in allout and "error_full" not in allout, "node agent: neither the sample text nor the name is in anything written")
    fl_recs, ot_recs = records(out["fl.jsonl"]), records(out["ot.jsonl"])
    for path, recs in (("filelog", fl_recs), ("otlp", ot_recs)):
        by_body = recs
        print(f"--- {path}: every output record", flush=True)
        for r in recs:
            print(f"    out  sev={r['sev']!r} body={r['body']!r} attrs={sorted(r['attrs'])}", flush=True)
        check(len(by_body) >= len(LINES), f"{path}: {len(by_body)} records for {len(LINES)} lines")
        for l in LINES:
            print(f"    in   [{l['expect']}] {l['name']}: {l['line']!r}", flush=True)
            name = f"{path}: {l['name']} ({l['expect']})"
            ex = l["expect"]
            if ex == "unchanged":
                check(any(r["body"] == l["line"] for r in recs), name)
            elif ex == "withheld":
                # the line's level survives where it was parsed (filelog); the fixed text is the whole body
                hit = [r for r in recs if r["body"] == WITHHELD]
                check(len(hit) >= 1, name + " -> fixed text")
            else:
                src = json.loads(l["line"].replace("\\u005f", "_"))
                src.pop("error_full", None)
                ok = any(r["body"].startswith("{") and json.loads(r["body"]) == src for r in recs)
                check(ok, name + " -> the other fields stay")
    n_withheld = sum(1 for l in LINES if l["expect"] == "withheld")
    check(sum(1 for r in fl_recs if r["body"] == WITHHELD) == n_withheld, f"filelog: exactly {n_withheld} withheld records")
    check(any(r["sev"].upper() in ("ERROR",) for r in fl_recs if r["body"] == WITHHELD), "filelog: a withheld record keeps its level")
    attr_rec = [r for r in ot_recs if r["body"] == "ordinary line"]
    check(len(attr_rec) == 1 and "error_full" not in attr_rec[0]["attrs"] and "error_full" not in attr_rec[0]["res"]
          and attr_rec[0]["attrs"].get("keep") == {"stringValue": "yes"}, "OTLP: attribute and resource attribute error_full deleted, the rest kept")

    for name, rec, survives in SHAPES:
        hit = [r for r in ot_recs if r["body"] == f"case:{name}" or r["attrs"].get("case") == sv(name)]
        ok = len(hit) == 1 and survives <= set(hit[0]["attrs"]) and SAMPLE not in json.dumps(hit) and "error_full" not in json.dumps(hit)
        if name == "body-map-top":
            ok = ok and len(hit) == 1 and "error_full" not in hit[0]["body"] and '"level"' in hit[0]["body"]
        if name == "body-map-nested":
            ok = ok and len(hit) == 1 and hit[0]["body"] == WITHHELD
        print(f"    shape {name}: {hit}", flush=True)
        check(ok, f"OTLP shape {name}: the record stays, the field and its value are gone" + (", the other keys stay" if survives else ""))
    clean = [r for r in ot_recs if r["body"] == "case:clean"]
    check(len(clean) == 1 and clean[0]["attrs"] == {"keep": sv("yes")}, "OTLP: an ordinary record with attributes is unchanged")

    # 2. the export collector's condition, as rendered
    exrelay, eximage = render(root, EX, "-f", str(root / EX / "ci" / "default-values.yaml"))
    conds = exrelay["processors"]["filter/scope"]["logs"]["log_record"]
    ef = [c for c in conds if "error_full" in c]
    check(len(ef) == 1, "export: one built-in error_full condition in filter/scope logs")
    ecfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "processors": {"filter/ef": {"error_mode": "propagate", "logs": {"log_record": ef}}},
            "exporters": {"file": {"path": "/out/ex.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["filter/ef"], "exporters": ["file"]}}}}
    ebodies = [otlp([l["line"] for l in LINES] + ["control: ordinary line"]),
               otlp(["control: attribute"], attrs={"error_full": SAMPLE}), otlp(["control: resource"], res={"error_full": SAMPLE}),
               otlp(["control: clean"], attrs={"keep": "yes"}),
               otlp_raw([x[1] for x in SHAPES])]
    eout = run(eximage, ecfg, {}, ebodies, ["ex.jsonl"])["ex.jsonl"]
    erecs = records(eout)
    got = {r["body"] for r in erecs}
    check("control: ordinary line" in got and "control: clean" in got, "export: records without the field arrive (positive control)")
    check(SAMPLE not in "\n".join(eout), "export: the sample text is in nothing that arrived")
    for l in LINES:
        carries = l["expect"] != "unchanged"
        check((l["line"] not in got) == carries, f"export: {l['name']} {'dropped' if carries else 'passes'}")
    for name, rec, survives in SHAPES:
        shape_hit = [r for r in erecs if r["body"] == f"case:{name}" or r["attrs"].get("case") == sv(name)]
        check(not shape_hit, f"export: OTLP shape {name} is dropped")
    check("control: attribute" not in got and "control: resource" not in got, "export: a record with the attribute, or on its resource, is dropped")

    if "--no-bridge" not in sys.argv:
        BR = ["bridge control", "plain", "in a group", "with group", "two groups"]
        for label, img, procs, procdefs in (("node agent", image, ["transform"], {"transform": copy.deepcopy(relay["processors"]["transform"])}),
                                            ("export", eximage, ["filter/ef"], {"filter/ef": {"error_mode": "propagate", "logs": {"log_record": ef}}})):
            bcfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procdefs,
                    "exporters": {"file/o": {"path": "/out/o.jsonl", "flush_interval": "1s"}, "file/raw": {"path": "/out/raw.jsonl", "flush_interval": "1s"}},
                    "service": {"pipelines": {"logs/o": {"receivers": ["otlp"], "processors": procs, "exporters": ["file/o"]},
                                              "logs/raw": {"receivers": ["otlp"], "processors": [], "exporters": ["file/raw"]}}}}
            sent = []
            res = run(img, bcfg, {}, [], ["o.jsonl", "raw.jsonl"], after=lambda port: sent.append(go_sender(port)))
            check(bool(sent) and sent[0], f"bridge/{label}: the Go sender ran")
            if not (sent and sent[0]):
                print(f"NOT JUDGED bridge/{label}: the sender did not run, so nothing was sent and no case below can say anything", flush=True)
                continue
            raw, got = records(res["raw.jsonl"]), records(res["o.jsonl"])
            print(f"--- bridge/{label}: what the bridge sent (before any processor)", flush=True)
            for r in raw:
                print(f"    sent body={r['body']!r} attrs={json.dumps(r['attrs'], sort_keys=True)}", flush=True)
            check(any("error_full" in json.dumps(r["attrs"]) for r in raw), f"bridge/{label}: the bridge really sent the field (the cases are not empty)")
            check(SAMPLE not in "\n".join(res["o.jsonl"]), f"bridge/{label}: the value is in nothing that came out")
            bodies = {r["body"]: r for r in got}
            check("bridge control" in bodies, f"bridge/{label}: the control record comes out")
            if label == "node agent":
                for b in BR[1:]:
                    check(b in bodies and "error_full" not in json.dumps(bodies[b]) and any(k == "keep" or k.endswith(".keep") for k in bodies[b]["attrs"]) and SAMPLE not in json.dumps(bodies[b]),
                          f"bridge/node agent: {b!r} stays, without the field, with its other attribute")
            else:
                for b in BR[1:]:
                    check("bridge control" in bodies and b not in bodies, f"bridge/export: {b!r} is dropped (the control record arrived, so a missing record is a drop)")

    if "--cost" in sys.argv:
        cost(root, image, relay)
    return 1 if failed else 0


def ordinary(i, n=500):
    recs = [{"timeUnixNano": str(time.time_ns()), "severityText": "INFO",
             "body": {"stringValue": f'{{"level":"info","ts":"2026-12-23T10:00:00Z","msg":"reconciled","id":{i * n + j},"path":"/v1/items/{j}","duration_ms":{j % 90}}}'},
             "attributes": [{"key": "log.iostream", "value": {"stringValue": "stdout"}}, {"key": "k8s.pod.name", "value": {"stringValue": "p"}}]} for j in range(n)]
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


def cost(root, image, relay):
    """CPU of the node agent's transform on ordinary lines at 5,000 lines a second for 30 s, with the rule's four groups and without them,
    alternating, five rounds each; the limit is absolute: at most 0.04 cores more (median of five). Printed as CPU seconds per second of wall time (one core = 1.0)."""
    full = copy.deepcopy(relay["processors"]["transform"])
    base = copy.deepcopy(full)
    base["log_statements"] = [g for g in base["log_statements"]
                              if not any("error_full" in s or "error-full" in s for s in g.get("statements", []) + g.get("conditions", []))]
    assert len(base["log_statements"]) == len(full["log_statements"]) - 4, "the rule is four groups"
    res = {"without": [], "with": []}
    for rnd in range(5):
        for label, proc in (("without", base), ("with", full)):
            cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": proc},
                   "exporters": {"file": {"path": "/out/o.jsonl", "flush_interval": "1s"}},
                   "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["file"]}}}}
            work = pathlib.Path(tempfile.mkdtemp(prefix="errfullcost-"))
            os.chmod(work, 0o755)
            (work / "out").mkdir()
            os.chmod(work / "out", 0o777)
            (work / "otel.yaml").write_text(ottl_text.dump(cfg))
            os.chmod(work / "otel.yaml", 0o644)
            port, name = free_port(), "errfullcost-%d" % int(time.time() * 1000)
            cid = sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/otel.yaml").stdout.strip()
            try:
                for _ in range(90):
                    try:
                        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
                        break
                    except urllib.error.HTTPError:
                        break
                    except OSError:
                        time.sleep(1)
                bodies = [ordinary(i, 500) for i in range(300)]  # 500 lines per call, 10 calls a second = 5,000 lines a second
                c0, t0 = cpu_seconds(cid), time.time()
                for i in range(300):
                    due = t0 + i * 0.1
                    time.sleep(max(0, due - time.time()))
                    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=bodies[i], headers={"content-type": "application/json"}, method="POST"), timeout=60).read()
                time.sleep(2)
                c1, wall = cpu_seconds(cid), time.time() - t0
                if label == "with":
                    bare = total = 0
                    for line in (work / "out" / "o.jsonl").open():
                        for rl in json.loads(line).get("resourceLogs", []):
                            for sl in rl.get("scopeLogs", []):
                                for r in sl.get("logRecords", []):
                                    total += 1
                                    bare += 0 if r.get("attributes") else 1
                    print(f"{'ok  ' if bare == 0 and total >= 150000 else 'FAIL'} cost run: {total} ordinary records written, {bare} of them lost all their attributes (must be 0)", flush=True)
                res[label].append(None if c0 is None or c1 is None else (c1 - c0) / wall)
                print(f"cost round {rnd + 1} {label}: {res[label][-1]} cpu-seconds per second, {wall:.0f} s, 150000 lines", flush=True)
            finally:
                sh("docker", "rm", "-f", name, check=False)
                shutil.rmtree(work, ignore_errors=True)
    cw = [x for x in res["with"] if x is not None]
    cb = [x for x in res["without"] if x is not None]
    if cw and cb:
        import statistics
        mb, mw = statistics.median(cb), statistics.median(cw)
        print(f"cpu at 5,000 lines/s (median of {len(cw)}): {mb:.3f} cores without, {mw:.3f} cores with ({mw - mb:+.3f} cores, {(mw / mb - 1) * 100:+.1f} percent)")
        print(f"{'ok  ' if mw - mb <= 0.04 else 'FAIL'} cost: at most 0.04 cores more at 5,000 lines/s ({mw - mb:+.3f})", flush=True)
    else:
        print("no cgroup cpu counter on this host: cost not measured")


if __name__ == "__main__":
    sys.exit(main())
