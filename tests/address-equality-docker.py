#!/usr/bin/env python3
"""The shortening of visitors' addresses, OLD chart against NEW chart, same input, same output (otel-collector-daemonset).

For each of the places that write an address, the processor is taken from the RENDERED config of the old chart and of the new chart and run
in the real collector image (otlp in, file out) on the same generated input; the output rows are compared one by one. Zero differences is the
pass. The places: the ordinary log rows (attributes, source_xff, free text), the audit records (source_ips, the exactAddress actions and
resources), the traces (span, resource and span event), and the tenant shipper (its statements are the log processor's, which is checked by
comparing the rendered shipper with the rendered log processor).

Input: tests/address-shortening-docker.py's fixed table and its seeded random addresses, plus per address spellings that a header or a
line may carry (brackets, port, zone, upper case, spaces, a marker lookalike, cut), plus lists of 0 to 12 entries. SEED=<n> repeats a run.

Also printed, old against new: the bytes of the node agent's ConfigMap, the statements and regular expressions of each address processor.
The new chart must refuse to render above 950,000 bytes, and must stay under SIZE_CAP with 40 entries (control: with 120 entries it does not). The closed side is tested by taking the
statements of one address entry out, one at a time: no original address may come out. (Start-up and memory under the chart's limits are
measured on a kind cluster by a separate script, not here.)

Run: python3 tests/address-equality-docker.py [new-repo-root] [--old OLD-ROOT]   (OLD-ROOT holds charts/otel-collector-daemonset at tag 3.1.195)
Exit 0 = every check passed.
"""
import copy
import importlib.util
import json
import os
import pathlib
import random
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

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from vendored import require as require_vendored  # noqa: E402
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

spec = importlib.util.spec_from_file_location("addrshort", HERE / "address-shortening-docker.py")
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)

CHART = "charts/otel-collector-daemonset"
# The node agent's ConfigMap with 40 resource entries: 531,257 bytes at 0.1.77, which shortens a second list of the audit records (42 kB more than 0.1.76),
# and a margin of 3%. It is a guard against growth and no limit of Kubernetes.
# The two real limits are 1,048,576 bytes each: of a ConfigMap (the chart refuses to render above 950,000), and of the Secret in which Helm stores the whole
# release. tests/collector-release-size-kind.py measures both on a cluster and holds the Secret under 700,000. A higher figure here needs that measurement first.
# Measured for the figure before (503,000, at 0.1.73): the Secret 230,028 bytes after an upgrade, 21% of its limit; the largest ConfigMap 488,558 bytes, 46% of its limit.
SIZE_CAP = 547_000
# What the second list may add to the config of the version before it.
SECOND_LIST = 45_000
FAILED = []


def check(ok, msg):
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    if not ok:
        FAILED.append(msg)


def sh(*a, check_=True):
    return subprocess.run(list(a), check=check_, capture_output=True, text=True)


def entries40():
    """Forty invented administrators' resource entries (public file: invented names)."""
    out = []
    for i in range(40):
        e = {"group": f"example{i % 7}.invalid", "resource": f"widgets{i}", "verbs": ["create", "delete"] if i % 3 else ["get", "update", "patch"]}
        if i % 4 == 0:
            e["namespace"] = f"ns-{i}"
        if i % 5 == 0:
            e["subresource"] = "status"
        out.append(e)
    out[0]["group"] = ""
    # verbs with a dot (the one character the schema allows that means something in a pattern), one verb or several (the entries must behave as exact names)
    out[37]["verbs"] = ["a.b", "a-b", "x_y", "v1.2"]
    out[38]["verbs"] = ["only.one"]
    out[39]["verbs"] = ["a.b"]
    return out


def render(root, *extra):
    require_vendored(str(root / CHART))
    out = sh("helm", "template", "eq", str(root / CHART), "-n", "krateo-system", *extra).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] in ("DaemonSet", "Deployment"))
    return cm["data"]["relay"], ds["spec"]["template"]["spec"]["containers"][0]["image"]


def with_entries(more=0):
    extra = [{"group": f"more{i}.invalid", "resource": f"gadgets{i}", "verbs": ["get", "update", "patch"], "namespace": f"more-{i}"} for i in range(more)]
    return ["--set-json", "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps(entries40() + extra)]


def size(text):
    """Bytes, as Kubernetes counts them."""
    return len(text.encode())


def within_cap(text):
    return size(text) <= SIZE_CAP


CLAIMED, SOURCE = "krateo.request.claimed_addresses", "krateo.request.source_ips"
PROCS = {"log": ("transform/address-minimise-log", "log_statements", "logs"),
         "audit": ("transform/address-minimise-audit", "log_statements", "logs"),
         "trace": ("transform/address-minimise-trace", "trace_statements", "traces")}


def pattern_literals(stmt):
    """The regular-expression literals of one statement: the second argument of IsMatch, replace_pattern, ExtractPatterns and replace_all_patterns."""
    out = []
    for m in re.finditer(r"\b(?:IsMatch|replace_pattern|ExtractPatterns|replace_all_patterns)\(", stmt):
        i, depth, args, cur, inq = m.end(), 1, [], "", False
        while i < len(stmt) and depth:
            c = stmt[i]
            if inq:
                cur += c
                if c == "\\":
                    i += 1
                    cur += stmt[i] if i < len(stmt) else ""
                elif c == '"':
                    inq = False
            elif c == '"':
                inq, cur = True, cur + c
            elif c in "([{":
                depth += 1
                cur += c
            elif c in ")]}":
                depth -= 1
                if depth:
                    cur += c
            elif c == "," and depth == 1:
                args.append(cur.strip())
                cur = ""
            else:
                cur += c
            i += 1
        args.append(cur.strip())
        if len(args) >= 2 and args[1].startswith('"') and args[1].endswith('"'):
            out.append(args[1])
    return out


def stats(relay_text):
    relay = ottl_text.load(relay_text)
    res = {}
    for key, (name, field, _) in PROCS.items():
        groups = relay["processors"][name][field]
        stmts = [s for g in groups for s in g["statements"]] + [c for g in groups for c in g.get("conditions", [])]
        pats = [p for s in stmts for p in pattern_literals(s)]
        res[key] = (len(json.dumps(groups)), len(stmts), len(pats), len(set(pats)))
    return res


FORGED = ["@", "@@", "@@@", "#", "##", "@@1.2.3.4", "@@8.8.8.8", "@@2001:db8::/48", "@@203.0.113.0/24", "@@10.1.2.3", "@@fd00::1", "@@::/48", "@@0.0.0.0/0",
          "1.2.3.4@@", "##1.2.3.4", "@#1.2.3.4", "[@@1.2.3.4]", "[@@2001:db8::1]", "[@2001:db8::1]:443", "@@[2001:db8::1]", "@@1.2.3.4:80", "@@8.8.8.0/24",
          "@@2001:db8::1", "@@2a00:1450:4001::1", "@@::1", "@@127.0.0.1", "@@999.1.1.1", "@@::ffff:8.8.8.8"]


def inputs(rng):
    base = list(A.FIXED) + A.random_inputs(rng)
    out = list(base) + FORGED
    for t in base[:400]:
        out += [f"[{t}]:{rng.randint(1, 65535)}", f"[{t}]", t.upper(), f"{t}%eth0", f" {t} ", f"@@{t}", f"{t}@", f"{t}:", t[:-1], "::ffff:" + t,
                f"@{t}", f"#{t}", f"[@@{t}]", f"[@{t}", f"@@{t}/24", f"@@[{t}]:443"]
    return out


def attr(k, v):
    return {"key": k, "value": v}


def sv(x):
    return {"stringValue": x}


def lst(xs):
    return {"arrayValue": {"values": [sv(x) for x in xs]}}


def lists(rng, pool, n):
    return [[rng.choice(pool) for _ in range(rng.randint(0, 12))] for _ in range(n)]


def log_req(recs):
    return {"resourceLogs": [{"resource": {"attributes": [attr("service.name", sv("eq"))]},
                              "scopeLogs": [{"scope": {"name": "request"}, "logRecords": recs}]}]}


def log_rec(tid, attrs, body=None):
    r = {"timeUnixNano": "1", "severityText": "INFO", "attributes": [attr("t", sv(tid))] + [attr(k, v) for k, v in attrs.items()]}
    if body is not None:
        r["body"] = sv(body)
    return r


def log_inputs(rng, pool):
    recs = []
    for i, t in enumerate(pool):
        for f in A.FIELDS:
            recs.append(log_rec(f"f:{f}:{i}", {f: sv(t)}))
        recs.append(log_rec(f"x:{i}", {"source_xff": sv(f"203.0.113.250, {t}, 198.51.100.251")}))
        recs.append(log_rec(f"t:{i}", {}, f"2026-12-22T03:46:34Z WARN transport src.addr={t} extra=1"))
        recs.append(log_rec(f"j:{i}", {}, '{"level":"warn","client.address":"%s","msg":"x"}' % t.replace('"', "")))
    for i, l in enumerate(lists(rng, pool, 600)):
        recs.append(log_rec(f"l:{i}", {"source_xff": sv(", ".join(l))}))
    recs.append(log_rec("none", {}, "no address here"))
    return [log_req(recs[i:i + 800]) for i in range(0, len(recs), 800)]


ACTIONS = A.LISTED + ["authn.login.basic.extra", "idp", "kube.request", "gateway.mcp", "x.y"] + [a.replace(".", "x") for a in A.LISTED] + [a + "x" for a in A.LISTED] + [a[:-1] for a in A.LISTED]
AOR = "krateo.audit.object_ref."


def audit_inputs(rng, pool):
    ents = entries40()
    recs = []

    def rec(tid, attrs):
        recs.append(log_rec(tid, attrs))

    for i, t in enumerate(pool):
        act = rng.choice(ACTIONS)
        out = rng.choice(["success", "denied", "failure", None])
        a = {"krateo.request.client_address": sv(t), "krateo.action": sv(act), "krateo.request.source_ips": lst([t, "10.1.2.3", rng.choice(pool)])}
        if out:
            a["krateo.audit.outcome"] = sv(out)
        rec(f"a:{i}", a)
    for i, l in enumerate(lists(rng, pool, 600)):
        rec(f"s:{i}", {"krateo.request.source_ips": lst(l), "krateo.request.client_address": sv("203.0.113.9")})
    # the resource entries: every entry, with every verb, near misses on each field
    n = 0
    for e in ents:
        near = [v + "x" for v in e["verbs"]] + [v[:-1] for v in e["verbs"]] + [v.replace(".", "z").replace("|", "z") for v in e["verbs"]]
        for verb in ["create", "delete", "get", "update", "patch", "list", "Create", "creat", "deletex", ""] + e["verbs"] + near:
            for variant in range(6):
                a = {"krateo.request.client_address": sv("203.0.113.9"), "krateo.request.source_ips": lst(["203.0.113.9", "198.51.100.5"]),
                     "krateo.action": sv("kube.request"), "krateo.audit.verb": sv(verb), AOR + "resource": sv(e["resource"] + ("x" if variant == 1 else ""))}
                if e["group"]:
                    a[AOR + "api_group"] = sv(e["group"] + ("x" if variant == 2 else ""))
                elif variant == 2:
                    a[AOR + "api_group"] = sv("apps")
                if e.get("subresource"):
                    if variant != 3:
                        a[AOR + "subresource"] = sv(e["subresource"])
                elif variant == 3:
                    a[AOR + "subresource"] = sv("log")
                if e.get("namespace"):
                    a["k8s.namespace.name"] = sv(e["namespace"] + ("x" if variant == 4 else ""))
                elif variant == 4:
                    a["k8s.namespace.name"] = sv("tenant-a")
                if variant == 5:
                    a["krateo.audit.dry_run"] = {"boolValue": True} if n % 2 else sv("true")
                rec(f"r:{n}", a)
                n += 1
    rec("noverb", {"krateo.request.client_address": sv("203.0.113.9"), AOR + "resource": sv(ents[1]["resource"])})
    rec("intverb", {"krateo.request.client_address": sv("203.0.113.9"), "krateo.audit.verb": {"intValue": "5"}, AOR + "resource": sv(ents[1]["resource"])})
    rec("noaction", {"krateo.request.client_address": sv("203.0.113.9")})
    return [log_req(recs[i:i + 800]) for i in range(0, len(recs), 800)]


def span(name, kind, attrs, res, ev):
    return {"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": name, "kind": kind, "startTimeUnixNano": "1", "endTimeUnixNano": "2",
            "attributes": [attr(k, v) for k, v in attrs.items()],
            "events": [{"name": "e", "timeUnixNano": "1", "attributes": [attr(k, v) for k, v in ev.items()]}]}, res


def trace_inputs(rng, pool):
    reqs, cur = [], []
    for i, t in enumerate(pool):
        keys = {k: sv(rng.choice([t, rng.choice(pool)])) for k in A.TKEYS}
        keys["source_xff"] = sv(", ".join([t, rng.choice(pool)]))
        kind = rng.choice([1, 2, 3, 4, 5])
        attrs = dict(keys)
        if kind == 3 and i % 3 == 0:
            attrs["gateway"] = sv("default/edge")
        sp, res = span(f"s{i}", kind, attrs, {"service.name": sv("eq"), "client.address": sv(t), "source_xff": sv(f"{t}, {rng.choice(pool)}")}, {"source.address": sv(t), "src.addr": sv(t)})
        cur.append((sp, res))
        if len(cur) == 400:
            reqs.append(cur)
            cur = []
    if cur:
        reqs.append(cur)
    return [{"resourceSpans": [{"resource": {"attributes": [attr(k, v) for k, v in res.items()]}, "scopeSpans": [{"scope": {"name": "otelhttp"}, "spans": [sp]}]} for sp, res in grp]} for grp in reqs]


def run(image, cfg, requests, signal, limits=None):
    work = pathlib.Path(tempfile.mkdtemp(prefix="addreq-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    os.chmod(work / "otel.yaml", 0o644)
    name = "addreq-" + uuid.uuid4().hex[:8]
    port = free_port()
    extra = list(limits or [])
    t0 = time.time()
    try:
        sh("docker", "run", "-d", "--name", name, *extra, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image, "--config=/cfg/otel.yaml")
        up = None
        for _ in range(240):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/{signal}", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
                up = time.time() - t0
                break
            except urllib.error.HTTPError:
                up = time.time() - t0
                break
            except OSError:
                time.sleep(0.25)
        if up is None:
            raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "40", name, check_=False).stderr[-3000:])
        for r in requests:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/{signal}", data=json.dumps(r).encode(), headers={"content-type": "application/json"}, method="POST"), timeout=120).read()
        mem = None
        last, stable = -1, 0
        out = work / "out" / "o.jsonl"
        for _ in range(180):
            time.sleep(1)
            size = out.stat().st_size if out.exists() else 0
            stable = stable + 1 if size == last and size > 0 else 0
            last = size
            if stable >= 3:
                break
        st = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", name, check_=False).stdout.strip()
        oom = sh("docker", "inspect", "-f", "{{.State.OOMKilled}}", name, check_=False).stdout.strip()
        rows = out.read_text().rpartition("\n")[0].splitlines() if out.exists() else []  # whole lines only: the collector may be writing the last one
        return rows, up, st, oom
    finally:
        sh("docker", "rm", "-f", name, check_=False)
        shutil.rmtree(work, ignore_errors=True)


def canon(rows):
    """id -> canonical text of the row (attributes sorted, no timestamps)."""
    def norm(attrs):
        return sorted(((a["key"], json.dumps(a["value"], sort_keys=True)) for a in attrs))
    out = {}
    for line in rows:
        d = json.loads(line)
        for rl in d.get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    a = {x["key"]: x["value"] for x in lr.get("attributes", [])}
                    out[a["t"]["stringValue"]] = json.dumps([norm(rl.get("resource", {}).get("attributes", [])), norm(lr.get("attributes", [])), lr.get("body")], sort_keys=True)
        for rs in d.get("resourceSpans", []):
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    out[sp["name"]] = json.dumps([norm(rs.get("resource", {}).get("attributes", [])), norm(sp.get("attributes", [])),
                                                  [norm(e.get("attributes", [])) for e in sp.get("events", [])]], sort_keys=True)
    return out


def cfg_for(relay_text, key, with_all=False):
    relay = ottl_text.load(relay_text)
    name, _, sig = PROCS[key]
    names = [n for n, _, _ in PROCS.values()] if with_all else [name]
    procs = {n: copy.deepcopy(relay["processors"][n]) for n in names}
    pipes = {"logs": {"receivers": ["otlp"], "processors": [n for n in names if n.endswith(("log", "audit"))] , "exporters": ["file"]},
             "traces": {"receivers": ["otlp"], "processors": [n for n in names if n.endswith("trace")], "exporters": ["file"]}}
    pipes = {k: v for k, v in pipes.items() if v["processors"]}
    if not with_all:
        pipes = {sig: pipes[sig]}
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": procs,
            "exporters": {"file": {"path": "/out/o.jsonl", "flush_interval": "1s"}}, "service": {"pipelines": pipes}}


PLACEHOLDERS = ("::/0", "0.0.0.0/0")


def xff_records(addrs):
    """For each address and each of the 8 positions: a list with the address at that position and a harmless one elsewhere."""
    recs = []
    for ai, t in enumerate(addrs):
        for i in range(8):
            entries = ["203.0.113.5"] * 8
            entries[i] = t
            recs.append(log_rec(f"m:{ai}:{i}", {"source_xff": sv(",".join(entries))}))
    return [log_req(recs[i:i + 800]) for i in range(0, len(recs), 800)]


def xff_out(rows):
    out = {}
    for line in rows:
        for rl in json.loads(line).get("resourceLogs", []):
            for sl in rl.get("scopeLogs", []):
                for lr in sl.get("logRecords", []):
                    a = {x["key"]: x["value"] for x in lr.get("attributes", [])}
                    if "source_xff" in a:
                        out[a["t"]["stringValue"]] = a["source_xff"].get("stringValue", "")
    return out


def mutation_test(new_text, old_text, image, old_image, addrs, p4, p6):
    """The closed side, for real: take the statements of one address entry out, one at a time (and the statement that turns "@" into "#"),
    and run the same input. Whatever is left must never let an original address out: every entry of the output is the old chart's answer,
    a placeholder, or a network at the configured length. Eight entries of the list are eight copies of the statements, so eight mutations
    run together."""
    relay = ottl_text.load(new_text)
    base = relay["processors"]["transform/address-minimise-log"]
    gi = next(i for i, g in enumerate(base["log_statements"]) if g["conditions"] == ['attributes["source_xff"] != nil'])
    stmts = base["log_statements"][gi]["statements"]
    spans = []
    for i in range(8):
        st = next(k for k, x in enumerate(stmts) if x.startswith(f'set(cache["x{i}t"]'))
        en = next(k for k, x in enumerate(stmts) if x.startswith(f'replace_pattern(cache["x{i}o"]'))
        spans.append((st, en))
    length = spans[0][1] - spans[0][0] + 1
    kinds = list(range(2, length - 1))  # not the two statements that set the placeholder, not the last one (it only removes the marker)
    reqs = xff_records(addrs)
    old_rows, _, _, _ = run(old_image, cfg_for(old_text, "log"), reqs, "logs")
    old = xff_out(old_rows)
    check(len(old) == len(addrs) * 8, f"mutation test: the old chart answered {len(old)} of {len(addrs) * 8} lists")
    netre = re.compile(rf"^(?:[0-9.]+/{p4}|[0-9a-f:]*::/{p6})$")
    leaks, changed = [], 0
    names = {}
    for r in range((len(kinds) + 7) // 8):
        cfg = cfg_for(new_text, "log")
        g = cfg["processors"]["transform/address-minimise-log"]["log_statements"][gi]["statements"]
        drop = {}
        for i in range(8):
            k = r * 8 + i
            if k < len(kinds):
                drop[spans[i][0] + kinds[k]] = (i, kinds[k])
        for idx in sorted(drop, reverse=True):
            names[drop[idx]] = g[idx][:90]
            del g[idx]
        rows, _, _, _ = run(image, cfg, reqs, "logs")
        new = xff_out(rows)
        for ai, t in enumerate(addrs):
            for i in range(8):
                o = old.get(f"m:{ai}:{i}", "").split(",")
                n = new.get(f"m:{ai}:{i}", "").split(",")
                if len(o) != 8 or len(n) != 8:
                    leaks.append((names.get((i, kinds[r * 8 + i]) if r * 8 + i < len(kinds) else None), t, "no answer"))
                    continue
                mutated = r * 8 + i < len(kinds)
                if n[i] != o[i]:
                    changed += mutated
                    if not (n[i] in PLACEHOLDERS or netre.match(n[i])):
                        leaks.append((names.get((i, kinds[r * 8 + i])) if mutated else "(control)", t, n[i]))
                elif not mutated:
                    pass
        print(f"  mutation round {r + 1}: {len(drop)} statements out", flush=True)
    check(not leaks, f"mutation test: {len(kinds)} statements taken out one at a time, {len(addrs)} addresses each: {len(leaks)} outputs that are not a placeholder, a network or the old answer")
    for l in leaks[:8]:
        print(f"    LEAK statement [{l[0]}] input {l[1]!r} output {l[2]!r}", flush=True)
    check(changed > 0, f"mutation test: the mutations do change outputs ({changed} entries differ), so the test is not looking at nothing")


def claimed_part(new_text, old_text, image, old_image, reqs):
    """The second list, krateo.request.claimed_addresses, against the first one: every audit record gets a copy of its source_ips under the other name, and
    both must come out the same, shortened or exact. The rest of the row is what it is without the second list. Then the same with two different lists in one
    record: no entry of one may show up in the other (their names in `cache` are apart). CONTROL: an old chart without the statements writes the copy as it came."""
    def rows_of(img, text, requests):
        out = {}
        for line in run(img, cfg_for(text, "audit"), requests, "logs")[0]:
            for rl in json.loads(line).get("resourceLogs", []):
                for sl in rl.get("scopeLogs", []):
                    for lr in sl.get("logRecords", []):
                        a = {x["key"]: x["value"] for x in lr.get("attributes", [])}
                        out[a["t"]["stringValue"]] = a
        return out

    def with_second(requests, make):
        out = copy.deepcopy(requests)
        for r in out:
            for lr in r["resourceLogs"][0]["scopeLogs"][0]["logRecords"]:
                first = next((x["value"] for x in lr["attributes"] if x["key"] == SOURCE), None)
                if first is not None:
                    lr["attributes"].append(attr(CLAIMED, make(first)))
        return out
    plain, both = rows_of(image, new_text, reqs), rows_of(image, new_text, with_second(reqs, copy.deepcopy))
    with_list = [t for t, a in plain.items() if SOURCE in a]
    check(len(plain) > 1000 and sorted(plain) == sorted(both) and len(with_list) > 1000, f"second list: {len(plain)} rows without it, {len(both)} with it, {len(with_list)} hold a list")
    bad = [t for t in both if both[t].get(CLAIMED) != both[t].get(SOURCE)]
    check(not bad, f"second list: the same entries give the same answer under both names ({len(bad)} rows differ): {[(t, both[t].get(SOURCE), both[t].get(CLAIMED)) for t in bad[:2]]}")
    bad = [t for t in both if {k: v for k, v in both[t].items() if k != CLAIMED} != plain.get(t)]
    check(not bad, f"second list: the rest of the row is what it is without it ({len(bad)} rows differ): {bad[:3]}")
    other = lst(["192.0.2.1", "2001:db8:77::1"] * 6)
    mixed = rows_of(image, new_text, with_second(reqs, lambda _: copy.deepcopy(other)))
    bad = [t for t in mixed if {k: v for k, v in mixed[t].items() if k != CLAIMED} != plain.get(t)]
    want = lst(["192.0.2.0/24", "2001:db8:77::/48"] * 4 + ["::/0", "2001:db8:77::/48"])
    got = [mixed[t][CLAIMED] for t in mixed if CLAIMED in mixed[t]]
    check(not bad and len(got) == sum(1 for r in reqs for lr in r["resourceLogs"][0]["scopeLogs"][0]["logRecords"] if any(x["key"] == SOURCE for x in lr["attributes"])) and all(g in (want, other) for g in got) and want in got and other in got,
          f"second list: two different lists in one record do not mix ({len(bad)} rows with another first list, {sum(1 for g in got if g not in (want, other))} wrong second lists)")
    if old_text and CLAIMED not in old_text:
        old = rows_of(old_image, old_text, with_second(reqs, lambda _: copy.deepcopy(other)))
        check(bool(old) and all(a[CLAIMED] == other for a in old.values() if CLAIMED in a) and any(CLAIMED in a for a in old.values()),
              "CONTROL second list: the old chart writes every entry of it in full, so the checks above can fail")


def main():
    argv = [a for a in sys.argv[1:]]
    old_root = None
    if "--old" in argv:
        i = argv.index("--old")
        old_root = pathlib.Path(argv[i + 1]).resolve()
        del argv[i:i + 2]
    new_root = pathlib.Path(argv[0] if argv else ".").resolve()
    seed = int(os.environ.get("SEED", random.SystemRandom().randrange(10 ** 6)))
    print(f"seed {seed}", flush=True)
    rng = random.Random(seed)
    pool = inputs(rng)
    print(f"{len(pool)} generated addresses", flush=True)

    new_default, image = render(new_root)
    new_40, _ = render(new_root, *with_entries())
    old_default, old_image = render(old_root) if old_root else (None, image)
    old_40, _ = render(old_root, *with_entries()) if old_root else (None, image)
    print(f"image {image}", flush=True)

    # 1. sizes
    print("\n--- sizes: the node agent's ConfigMap data (relay), bytes", flush=True)
    for label, text in (("old, default", old_default), ("old, 40 entries", old_40), ("new, default", new_default), ("new, 40 entries", new_40)):
        if text is None:
            continue
        print(f"  {label}: {size(text)} bytes", flush=True)
        for k, v in stats(text).items():
            print(f"      {k}: {v[0]} bytes of statements, {v[1]} statements, {v[2]} patterns ({v[3]} distinct)", flush=True)
    check(within_cap(new_40), f"new chart, 40 entries: {size(new_40)} bytes, at most {SIZE_CAP}")
    grown, _ = render(new_root, *with_entries(80))
    check(not within_cap(grown), f"control: with 80 entries more the config has {size(grown)} bytes and the same check refuses it")
    if old_40:
        more = 0 if CLAIMED in old_40 else SECOND_LIST
        check(size(new_40) <= size(old_40) + more, f"new chart, 40 entries: at most {more} bytes larger than the old one ({size(new_40)}, {size(old_40)})")
    # a verb with a pattern character other than the dot is refused at render (the schema)
    for bad in ("x|y", "a(b", "a*", 'q"t', "a\\b", "a b"):
        p = subprocess.run(["helm", "template", "eq", str(new_root / CHART), "-n", "krateo-system", "--set-json",
                            "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps([{"resource": "widgets", "verbs": [bad]}])],
                           capture_output=True, text=True)
        check(p.returncode != 0, f"a verb {bad!r} is refused at render")
    # the guard
    big = [{"group": f"g{i}.invalid", "resource": f"r{i}", "verbs": ["get", "list", "watch"], "namespace": f"n{i}", "subresource": "status"} for i in range(4000)]
    try:
        # as a values file: 4000 entries are too long for a command line
        vf = pathlib.Path(tempfile.mkdtemp(prefix="addrbig-")) / "big.yaml"
        vf.write_text(json.dumps({"opentelemetry-collector": {"config": {"addressMinimisation": {"audit": {"exactAddress": {"resources": big}}}}}}))
        p = subprocess.run(["helm", "template", "eq", str(new_root / CHART), "-n", "krateo-system", "-f", str(vf)], capture_output=True, text=True)
        shutil.rmtree(vf.parent, ignore_errors=True)
        msg = p.stderr
        check(p.returncode != 0 and "950000" in msg and "1048576" in msg and "exactAddress.resources" in msg and re.search(r"would hold \d+ bytes", msg),
              "the chart refuses 4000 entries with a sentence that has the size, the limit 950000 and the setting that grows it")
    except Exception as e:  # noqa: BLE001
        check(False, f"guard render raised {e}")

    # 2. equality
    makers = {"log": log_inputs, "audit": audit_inputs, "trace": trace_inputs}
    for key in ("log", "audit", "trace"):
        reqs = makers[key](random.Random(seed + 1), pool)
        sig = PROCS[key][2]
        res = {}
        for label, text, img in (("new", new_40, image), ("old", old_40, old_image)):
            if text is None:
                continue
            rows, up, st, oom = run(img, cfg_for(text, key), reqs, sig)
            res[label] = canon(rows)
        if "old" not in res:
            check(bool(res["new"]), f"{key}: the new chart wrote {len(res['new'])} rows (no old chart given: nothing compared)")
            continue
        o, n = res["old"], res["new"]
        diff = [i for i in sorted(set(o) | set(n)) if o.get(i) != n.get(i)]
        check(len(o) > 1000 and len(o) == len(n) and not diff, f"{key}: {len(o)} rows old, {len(n)} rows new, {len(diff)} differences")
        for i in diff[:5]:
            print(f"    DIFF {i}\n      old {o.get(i)}\n      new {n.get(i)}", flush=True)
    claimed_part(new_40, old_40, image, old_image, audit_inputs(random.Random(seed + 1), pool))
    # the closed side: statements taken out one at a time
    rng2 = random.Random(seed + 3)
    addrs = list(A.FIXED) + FORGED + [x for x in rng2.sample(pool, 120)]
    if old_default is not None:
        mutation_test(new_default, old_default, image, old_image, addrs, 24, 48)  # the chart's defaults: /24 and /48
    # tenant shipper: its statements are the log processor's
    for label, root in (("new", new_root), ("old", old_root)):
        if root is None:
            continue
        try:
            out = sh("helm", "template", "eq", str(root / CHART), "-n", "krateo-system", "--set", "hostAgent.enabled=false", "--set", "tenantShipper.enabled=true",
                     "--set", "tenantShipper.name=ts", "--set", "tenantShipper.tenantNamespace=tn", "--set", "tenantShipper.childName=child", "--set", "tenantShipper.endpoint=ch.tn.svc:9000",
                     "--set", "tenantShipper.secretName=sec", "--set", "global.compositionId=cid", check_=False)
            docs = [d for d in yaml.safe_load_all(out.stdout) if d] if out.returncode == 0 else []
            cms = [d for d in docs if d["kind"] == "ConfigMap"]
            ts = ottl_text.load(next(iter(cms[0]["data"].values()))) if cms else None
            host = ottl_text.load(new_default if label == "new" else old_default)
            ok = bool(ts) and ts["processors"]["transform/address-minimise"]["log_statements"] == host["processors"]["transform/address-minimise-log"]["log_statements"]
            check(ok, f"{label}: the tenant shipper's address statements are the log processor's, statement for statement")
        except Exception as e:  # noqa: BLE001
            check(False, f"{label}: tenant shipper render: {e}")

    print(f"\n{len(FAILED)} failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
