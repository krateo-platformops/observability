#!/usr/bin/env python3
"""The forwarded chain in the agent gateway's console line (otel-collector-daemonset 0.1.68).

The gateway's console line carries the X-Forwarded-For header as `source_xff`: one address, a list, an IPv6 address or an address with a port.
The chart masks the value whole in the console line (text and JSON format); the exported record keeps the chain, shortened.

The chart is rendered and its own pipelines `logs` (the console line, fed over OTLP instead of filelog) and `logs/gateway` (the exported
record) run as rendered, with file exporters, k8sattributes left out. Checks, for the text line (quoted and unquoted) and the JSON line:
  1. source_xff holds one IPv4 address, a list of three, an IPv6 address, an address with a port, or a value with an escaped quote that holds a
     second address: the stored line is the sent line with the value replaced by <REDACTED>, byte for byte otherwise, and no address of the value is in it;
  2. an empty value is stored as it was;
  3. raw_peer_address (a bare address) is stored as its network when public and whole when internal, text and JSON;
  4. the exported record keeps source_xff: shortened, no <REDACTED> in it, no public address of the value left;
  5. CONTROL: without the statements that mask source_xff the same lines keep the value as sent (the test sees what it is looking for);
  6. a line with no source_xff is stored as it was;
  7. the gateway's other address fields: verified_client_network and unverified_client_network (IPv4 /24, IPv6 /48, text and JSON, line and
     exported record) are left as sent, an address in http.host and server.address is left as sent, a public src.addr is stored as its
     network, an exported record's raw_peer_address is stored as its network;
  8. a values file that sets textKeys (a list of four keys that holds source_xff, and a list that holds none of the defaults) stores exactly
     the lines and records the default list stores; CONTROL: the same list of four on a copy of the chart without the change (the key is not left
     out) writes the masked value as ::/0.
ONLY=bench python3 tests/gateway-forwarded-chain-docker.py: the collector's CPU per line with and without the statements, for gateway lines that
carry the key and for ordinary pod lines that do not. Not part of CI.

Run: python3 tests/gateway-forwarded-chain-docker.py [repo-root]    Needs docker and helm. Exit 0 = all passed.
"""
import copy
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402
from agentgateway_access_log_v16 import one_packet  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
DROP = {"k8sattributes", "transform/identity-claim", "transform/identity-verify"}
FAILS = []
LABEL = ""
# (case id, the value of source_xff, the public addresses in it)
VALUES = [("single", "203.0.113.7", ["203.0.113.7"]),
          ("list", "203.0.113.7, 198.51.100.9, 10.0.0.4", ["203.0.113.7", "198.51.100.9"]),
          ("ipv6", "2001:db8:1:2::7", ["2001:db8:1:2::7"]),
          ("port", "203.0.113.7:4433", ["203.0.113.7"]),
          ("escaped-quote", '203.0.113.7\\" next=\\"198.51.100.9', ["203.0.113.7", "198.51.100.9"])]
EMPTY = ("empty", "", [])


def check(cond, msg):
    msg = f"[{LABEL}] {msg}" if LABEL else msg
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def render(root, *extra, chart=None):
    require_vendored(str(root / CHART))
    out = sh("helm", "template", "gate", str(chart or root / CHART), "-n", "krateo-system", *extra).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] == "DaemonSet")
    return ottl_text.load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


def xff_blocks(tr):
    """The log_statements blocks of the transform processor that name source_xff (none on a chart that does not mask it)."""
    return [b for b in tr.get("log_statements") or [] if any("source_xff" in s for s in b.get("statements", []))]


def cap_blocks(tr):
    """The block of the shared transform that cuts the stored console line of the gateway (none on a chart that does not)."""
    return [b for b in tr.get("log_statements") or [] if any("16384" in s or ("FFFD" in s and "body.string" in s) for s in b.get("statements", []))]


def build_config(relay, drop_xff, drop_cap=False, cut_first=False):
    svc = relay["service"]["pipelines"]
    procs = {name: [x for x in svc[name]["processors"] if x not in DROP] for name in ("logs", "logs/gateway")}
    pipes = {"logs/text": {"receivers": ["otlp/text"], "processors": procs["logs"], "exporters": ["file/text"]},
             "logs/gateway": {"receivers": ["otlp"], "processors": procs["logs/gateway"], "exporters": ["file/otel"]}}
    used = {x for p in pipes.values() for x in p["processors"]}
    pc = {k: copy.deepcopy(v) for k, v in relay["processors"].items() if k in used}
    if drop_xff:
        tr = pc["transform"]
        tr["log_statements"] = [b for b in tr["log_statements"] if b not in xff_blocks(tr)]
    if drop_cap:
        tr = pc["transform"]
        tr["log_statements"] = [b for b in tr["log_statements"] if b not in cap_blocks(tr)]
    if cut_first:  # the control for the order: the cuts of the console line run before the masks
        tr = pc["transform"]
        tr["log_statements"] = cap_blocks(tr) + [b for b in tr["log_statements"] if b not in cap_blocks(tr)]
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}, "otlp/text": {"protocols": {"http": {"endpoint": "0.0.0.0:4319"}}}},
            "processors": pc,
            "exporters": {"file/text": {"path": "/out/text.jsonl", "flush_interval": "1s"}, "file/otel": {"path": "/out/otel.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": pipes}}


# ----------------------------------------------------------------------------------- lines --
def sv(v):
    return {"stringValue": v}


def text_line(xff=None, peer=None, quoted=True, extra="", src="10.244.0.10:50256", host="portal.example.com"):
    """The console line of the gateway (text), with an internal source address so that only the fields under test can hold a public one."""
    parts = [f"2026-12-24T23:12:14.023119Z\tinfo\trequest gateway=default/default listener=listener0 route=default/route0 endpoint=127.0.0.1:8098 src.addr={src}",
             "http.method=GET http.version=HTTP/1.1 http.status=200 protocol=http duration=1ms user=\"\" team=\"\" tenant=\"\" owner=\"\" path=\"/samples/ok\"",
             f"url.path=\"/samples/ok\" http.host=\"{host}\" server.address=\"{host}\" backend_host=\"kagent-controller.krateo-system.svc:8083\""]
    if peer is not None:
        parts.append(f'raw_peer_address="{peer}"')
    if xff is not None:
        parts.append(f'source_xff="{xff}"' if quoted else f"source_xff={xff}")
    if extra:
        parts.append(extra)
    parts.append('user_agent="samples/1.0 (made up)"')
    return " ".join(parts)


def json_line(xff=None, peer=None, extra=None, src="10.244.0.10:48462", host="portal.example.com"):
    o = {"level": "info", "time": "2026-12-24T23:12:45.789146Z", "scope": "request", "gateway": "default/default", "listener": "listener0", "route": "default/route0",
         "endpoint": "127.0.0.1:8098", "src.addr": src, "http.method": "GET", "http.version": "HTTP/1.1", "http.status": 200, "protocol": "http",
         "duration": "1ms", "user": "", "path": "/samples/ok", "url.path": "/samples/ok", "http.host": host, "server.address": host}
    if peer is not None:
        o["raw_peer_address"] = peer
    o.update(extra or {})
    s = json.dumps(o, separators=(",", ":"), ensure_ascii=False)
    if xff is not None:
        # the value is written as it stands in the line: an escaped quote stays escaped
        s = s[:-1] + ',"source_xff":"' + xff + '","user_agent":"samples/1.0 (made up)"}'
    return s


def request(cid, body, ts):
    lr = {"timeUnixNano": str(ts), "observedTimeUnixNano": str(ts), "severityNumber": 9, "severityText": "INFO", "body": sv(body),
          "attributes": [{"key": "t", "value": sv(cid)}]}
    return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": sv("gateway-console")}]},
                              "scopeLogs": [{"scope": {"name": "filelog"}, "logRecords": [lr]}]}]}


def row_request(cid, chain, ts, extra=None):
    """The exported record (scope request, the < 1.6 keys, which the chart reads) with source_xff as the gateway writes it."""
    at = {"gateway": "default/default", "listener": "listener0", "route": "default/route0", "src.addr": "10.244.0.10:50256", "http.method": "GET",
          "http.status": "200", "protocol": "http", "source_xff": chain, "t": cid, **(extra or {})}
    lr = {"timeUnixNano": str(ts), "observedTimeUnixNano": str(ts), "severityNumber": 9, "body": sv("request"),
          "attributes": [{"key": k, "value": sv(v)} for k, v in at.items()]}
    return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": sv("agentgateway")}]},
                              "scopeLogs": [{"scope": {"name": "request"}, "logRecords": [lr]}]}]}


def cases():
    """(id, kind, body, expected body, public addresses that must be gone). A line that must come out as sent has expected == body."""
    out = []
    for cid, val, pubs in VALUES + [EMPTY]:
        empty = cid == "empty"
        out.append((f"text-{cid}", "text", text_line(val), text_line(val if empty else "<REDACTED>"), pubs))
        out.append((f"json-{cid}", "json", json_line(val), json_line(val if empty else "<REDACTED>"), pubs))
        if cid in ("single", "list", "port"):
            out.append((f"text-unquoted-{cid}", "text", text_line(val.replace(" ", ""), quoted=False),
                        text_line(val.replace(" ", "") if empty else "<REDACTED>", quoted=False), pubs))
    # one line that carries the key in BOTH text forms (quoted first, unquoted later, and the reverse): both values are replaced
    out.append(("text-both-quoted-first", "text", text_line("203.0.113.7", extra="source_xff=198.51.100.9"),
                text_line("<REDACTED>", extra="source_xff=<REDACTED>"), ["203.0.113.7", "198.51.100.9"]))
    out.append(("text-both-unquoted-first", "text", text_line("203.0.113.7", quoted=False, extra='source_xff="198.51.100.9"'),
                text_line("<REDACTED>", quoted=False, extra='source_xff="<REDACTED>"'), ["203.0.113.7", "198.51.100.9"]))
    out += cap_cases() + error_cases()
    out.append(("text-no-xff", "text", text_line(), text_line(), []))
    out.append(("json-no-xff", "json", json_line(), json_line(), []))
    # the gateway's other address fields, which the rules must leave as they are ("addr-" cases: not part of the control of the mask)
    for form, mk, nets in (("v4", None, ("203.0.113.0/24", "198.51.100.0/24")), ("v6", None, ("2001:db8:1::/48", "2001:db8:2::/48"))):
        t = text_line(extra=f'verified_client_network="{nets[0]}" unverified_client_network="{nets[1]}"')
        j = json_line(extra={"verified_client_network": nets[0], "unverified_client_network": nets[1]})
        out.append((f"addr-text-network-{form}", "text", t, t, []))
        out.append((f"addr-json-network-{form}", "json", j, j, []))
    t, j = text_line(host="203.0.113.9"), json_line(host="203.0.113.9")
    out.append(("addr-text-host-is-an-address", "text", t, t, []))
    out.append(("addr-json-host-is-an-address", "json", j, j, []))
    # src.addr: a public one is stored as its network (the chart applies it whatever textKeys holds)
    out.append(("addr-text-src-public", "text", text_line(src="198.51.100.5:50256"), text_line(src="198.51.100.0/24"), ["198.51.100.5"]))
    out.append(("addr-json-src-public", "json", json_line(src="198.51.100.5:48462"), json_line(src="198.51.100.0/24"), ["198.51.100.5"]))
    return out


CAP = 16384
MARK = "...TRUNCATED"
CAP_CHAIN = "203.0.113.7, 198.51.100.9"
CAP_IDS = ("cap-text-exact", "cap-text-over", "cap-text-straddle", "cap-json-exact", "cap-json-over", "cap-json-straddle", "cap-pod-text", "cap-pod-json")


def _build(line, chain, k, j):
    """A line with a host of k bytes (written twice) and j more bytes in the first path."""
    s = line(chain, host="h" * k)
    return s.replace("/samples/ok", "/samples/ok" + "x" * j, 1) if j else s


def _fit(line, chain, n):
    """(k, j) that make the line n bytes long: the host moves the length by 2, the path by 1."""
    base = len(_build(line, chain, 1, 0).encode())
    d = n - base
    assert d >= 0
    return 1 + d // 2, d % 2


def cap_cases():
    """The stored console line of the gateway is cut at 16384 bytes AFTER the masking. For a text and a JSON line: a line whose masked form is 16384 bytes
    stays whole (the sent line is 14 bytes longer); one whose masked form is 16385 bytes is cut at 16384 and gets the mark; one whose forwarded chain lies
    across the cut is cut after it was masked, so no part of the chain is left. A line of another program, of any length, is not touched. The cases carry
    no list of public addresses (the control of the mask does not count them)."""
    out = []
    for kind, line in (("text", text_line), ("json", json_line)):
        k, j = _fit(line, "<REDACTED>", CAP)
        out.append((f"cap-{kind}-exact", kind, _build(line, CAP_CHAIN, k, j), _build(line, "<REDACTED>", k, j), []))
        k, j = _fit(line, "<REDACTED>", CAP + 1)
        m = _build(line, "<REDACTED>", k, j)
        assert len(m.encode()) == CAP + 1
        out.append((f"cap-{kind}-over", kind, _build(line, CAP_CHAIN, k, j), m[:CAP] + MARK, []))
        # the chain begins a few bytes before the cut in the SENT line
        found = None
        for k in range(1, 9000):
            s = _build(line, CAP_CHAIN, k, 0)
            i = s.find("source_xff") + len('source_xff="')
            if 0 < CAP - i <= 10:
                found = k
                break
        assert found, "cannot place the chain across the cut"
        m = _build(line, "<REDACTED>", found, 0)
        assert len(m.encode()) > CAP
        out.append((f"cap-{kind}-straddle", kind, _build(line, CAP_CHAIN, found, 0), m[:CAP] + MARK, []))
    # the cut falls inside a character: 1, 2 and 3 bytes of it before the border; the stored line ends with the whole characters before it and the mark
    for kind, mk in (("text", lambda pad: text_line(extra="pad=" + pad)), ("json", lambda pad: json_line(extra={"pad": pad}))):
        for name, ch, keep in (("half1", "\u20ac", 1), ("half2", "\u20ac", 2), ("half3", "\U0001F600", 3)):
            p = CAP - keep                      # byte offset where the character begins
            k = p - mk(ch + "yy").encode().find(ch.encode())
            s = mk("x" * k + ch + "yy")
            assert s.encode().find(ch.encode()) == p, "cannot place the character at the cut"
            b = s.encode()
            assert len(b) > CAP
            out.append((f"cap-{kind}-{name}", kind, s, b[:p].decode() + MARK, []))
    pod_text = "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\treconciling " + "x" * 20000
    pod_json = json.dumps({"level": "info", "msg": "x" * 20000, "logger": "controller"}, separators=(",", ":"))
    out.append(("cap-pod-text", "text", pod_text, pod_text, []))
    out.append(("cap-pod-json", "json", pod_json, pod_json, []))
    # ordinary lines that hold "gateway", "request gateway" or "source_xff" as plain text: none is a gateway line, none holds the key, so each is stored as sent
    plain = [
        ("plain-gateway-word", "text", "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tthe gateway answered " + "x" * 20000),
        ("plain-gateway-word-short", "text", "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tthe gateway answered"),
        ("plain-request-gateway-text", "text", "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tsent a request gateway-a to the pool " + "x" * 20000),
        ("plain-json-gateway-key", "json", json.dumps({"level": "info", "gateway": "a", "msg": "x" * 20000}, separators=(",", ":"))),
        ("plain-json-gateway-error", "json", json.dumps({"level": "info", "gateway": "a", "error": "failed to parse: " + "y" * 1500}, separators=(",", ":"))),
        ("plain-text-error", "text", '2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tthe gateway said error="failed to parse: ' + "y" * 1500 + '"'),
        ("plain-source-xff-word", "text", "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tthe field source_xff is not set " + "x" * 20000),
        ("plain-source-xff-other-key", "text", "2026-12-24T23:12:14.023119Z\tinfo\tcontroller\tx-source_xff=first and my_source_xff=\"second\""),
        ("plain-source-xff-json-other-key", "json", json.dumps({"level": "info", "x_source_xff": "first"}, separators=(",", ":"))),
    ]
    for cid, kind, line in plain:
        out.append((cid, kind, line, line, []))
    return out


ERR_PLANTS = ("PLANTEDPROMPT", "sk-madeup-KEY123456789", "PLANTEDRESP", "PLANTEDSTREAM")
ERR_TEXTS = [  # (id, sent, stored)
    ("request", 'failed to parse MCP request: invalid type: string "PLANTEDPROMPT sk-madeup-KEY123456789", expected a map at line 1 column 9',
     "failed to parse MCP request: (detail withheld)"),
    ("response", "failed to parse response: invalid value: PLANTEDRESP", "failed to parse response: (detail withheld)"),
    ("stream", "response body failed: connection reset: PLANTEDSTREAM", "response body failed: (detail withheld)"),
    ("nospace", "failed to parse request:PLANTEDRESP", "failed to parse request: (detail withheld)"),
    ("ordinary", "upstream call timeout", "upstream call timeout"),
    ("withheld", "failed to parse request: (detail withheld)", "failed to parse request: (detail withheld)"),
    ("long", "e" * 1500, "e" * 1024 + MARK),
    ("exact", "e" * 1024, "e" * 1024),
    ("jwt-border", "x" * 1016 + "eyJ" + "A" * 60 + " tail", "x" * 1016 + "<REDACTE" + MARK),
]


def error_cases():
    """The error field of the console line (text and JSON): the detail of a parse error is withheld, the field is cut to 1024 characters AFTER the masks, and an
    ordinary text is stored as sent. The sent text goes into the line as the gateway writes it (a quote inside the value is escaped)."""
    out = []
    for cid, sent, stored in ERR_TEXTS:
        esc = lambda v: v.replace('"', '\\"')
        out.append((f"cap-error-text-{cid}", "text", text_line(extra=f'error="{esc(sent)}"'), text_line(extra=f'error="{esc(stored)}"'), []))
        out.append((f"cap-error-json-{cid}", "json", json_line(extra={"error": sent}), json_line(extra={"error": stored}), []))
    return out


def peer_cases():
    """raw_peer_address, text and JSON: a public peer is stored as its network (the chart's ipv4Prefix 24), an internal one whole."""
    return [("text-peer-public", text_line(peer="198.51.100.77"), "198.51.100.0/24", "198.51.100.77"),
            ("json-peer-public", json_line(peer="198.51.100.77"), "198.51.100.0/24", "198.51.100.77"),
            ("text-peer-internal", text_line(peer="10.244.0.9"), "10.244.0.9", None),
            ("json-peer-internal", json_line(peer="10.244.0.9"), "10.244.0.9", None)]


# ------------------------------------------------------------------------------------- run --
def post(port, req):
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/logs", data=json.dumps(req).encode(),
                           headers={"content-type": "application/json"}, method="POST"), timeout=20).read()


def attrs_of(lr):
    return {a["key"]: (next(iter(a["value"].values())) if a.get("value") else None) for a in lr.get("attributes", [])}


def read_out(path):
    recs = []
    if path.exists():
        for line in path.read_bytes().decode("utf-8", errors="replace").rpartition("\n")[0].splitlines():  # whole lines only: the collector may be writing the last one
            if line.strip():
                for rl in json.loads(line).get("resourceLogs", []):
                    for sl in rl.get("scopeLogs", []):
                        recs.extend(sl.get("logRecords", []))
    return recs


def start(image, cfg, work):
    (work / "out").mkdir(); os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
    name = "gwxff-" + uuid.uuid4().hex[:8]
    p1, p2 = free_port(), free_port()
    sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{p1}:4318", "-p", f"127.0.0.1:{p2}:4319", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out", image,
       "--config=/cfg/otel.yaml")
    for _ in range(120):
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{p1}/v1/logs", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
            return name, p1, p2
        except urllib.error.HTTPError:
            return name, p1, p2
        except OSError:
            time.sleep(0.5)
    raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "60", name, check=False).stderr[-4000:])


def run(image, cfg, text_cases, rows, peers, packed=False):
    work = pathlib.Path(tempfile.mkdtemp(prefix="gwxff-")); os.chmod(work, 0o755)
    name = None
    try:
        name, p1, p2 = start(image, cfg, work)
        base = time.time_ns()
        n_text = 0
        for i, (cid, _, body, _, _) in enumerate(text_cases):
            post(p2, request(cid, body, base + i)); n_text += 1
        for j, (cid, body, _, _) in enumerate(peers):
            post(p2, request(cid, body, base + 500 + j)); n_text += 1
        exported = [row_request(cid, chain, base + 900 + k, ex) for k, (cid, chain, ex) in enumerate(rows)]
        for req in one_packet(exported) if packed else exported:
            post(p1, req)
        for _ in range(60):
            time.sleep(1)
            txt, otel = read_out(work / "out" / "text.jsonl"), read_out(work / "out" / "otel.jsonl")
            if len(txt) >= n_text and len(otel) >= len(rows):
                break
        return ({attrs_of(lr)["t"]: lr["body"]["stringValue"] for lr in txt}, {attrs_of(lr)["t"]: attrs_of(lr) for lr in otel},
                sh("docker", "logs", name, check=False).stderr)
    finally:
        if name:
            sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def errors(logs):
    out = []
    for line in logs.splitlines():
        parts = line.split("\t")
        level = parts[1].strip().lower() if len(parts) > 1 else ""
        if level in ("error", "fatal", "panic", "dpanic") or line.lstrip().lower().startswith("error:") or "finished with error" in line:
            out.append(line)
    return out


def main():
    global LABEL
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent).resolve()
    relay, image = render(root)
    if os.environ.get("ONLY") == "bench":
        return bench(relay, image)
    text_cases, peers = cases(), peer_cases()
    rows = [(f"row-{cid}", val, {}) for cid, val, _ in VALUES if "\\" not in val]
    rows.append(("row-peer", "203.0.113.7", {"raw_peer_address": "198.51.100.77", "verified_client_network": "203.0.113.0/24", "unverified_client_network": "2001:db8:1::/48"}))
    print(f"chart {root.name}: {len(xff_blocks(relay['processors']['transform']))} block(s) of the shared transform name source_xff; "
          f"{len(text_cases)} lines, {len(peers)} peer lines, {len(rows)} exported records")
    LABEL = "chart as rendered"
    txt, otel, log = run(image, build_config(relay, False), text_cases, rows, peers)
    check("Everything is ready" in log and not errors(log), "the collector started the chart's pipelines without error" + ("" if not errors(log) else f": {errors(log)[:2]}"))
    check(len(txt) == len(text_cases) + len(peers), f"every line reached otel_logs ({len(txt)} of {len(text_cases) + len(peers)})")
    check(len(otel) == len(rows), f"every exported record reached otel_logs ({len(otel)} of {len(rows)})")
    _, together, log_t = run(image, build_config(relay, False), [], rows, [], packed=True)
    check(together == otel and len(together) == len(rows) and not errors(log_t), f"with all exported records in one request the same is stored ({len(together)} of {len(rows)} records)")
    for cid, kind, body, want, pubs in text_cases:
        got = txt.get(cid)
        if got is None:
            check(False, f"{cid}: stored"); continue
        left = [a for a in pubs if a in got]
        check(got == want and not left, f"1/2/6. {cid}: stored as {got[got.find('source_xff'):][:70]!r}" + (f" (expected the sent line with the value replaced; a public address is still in it: {left})" if got != want or left else ""))
    for cid, body, net, whole in peers:
        got = txt.get(cid) or ""
        check(net in got and (whole is None or whole not in got), f"3. {cid}: raw_peer_address is stored as {net} ({got[got.find('raw_peer_address'):][:50]!r})")
    for cid, val, pubs in [v for v in VALUES if "\\" not in v[1]]:
        a = otel.get(f"row-{cid}", {})
        v = a.get("source_xff", "")
        left = [x for x in pubs if x in v]
        check(v != "" and "<REDACTED>" not in v and not left and ("/" in v),
              f"4. exported record {cid}: source_xff stays, shortened: {v!r}" + (f" (a public address is still in it: {left})" if left else ""))
    a = otel.get("row-peer", {})
    check(a.get("raw_peer_address") == "198.51.100.0/24" and "198.51.100.77" not in json.dumps(a),
          f"7. exported record: raw_peer_address is stored as its network ({a.get('raw_peer_address')!r})")
    check(a.get("verified_client_network") == "203.0.113.0/24" and a.get("unverified_client_network") == "2001:db8:1::/48",
          f"7. exported record: verified_client_network and unverified_client_network are left as sent ({a.get('verified_client_network')!r}, {a.get('unverified_client_network')!r})")
    # 8. a values file that sets textKeys: the same stored lines as the default
    four = ["src.addr", "client.address", "ipAddress", "source_xff"]
    for label, keys in (("a list of four that holds source_xff", four), ("a list that holds no default key", ["ipAddress"])):
        LABEL = f"textKeys: {label}"
        relay_k, image_k = render(root, "--set-json", "opentelemetry-collector.config.addressMinimisation.textKeys=" + json.dumps(keys))
        txt_k, otel_k, log_k = run(image_k, build_config(relay_k, False), text_cases, rows, peers)
        check("Everything is ready" in log_k and not errors(log_k), "8. the collector started the chart's pipelines without error")
        diff = [c for c in txt if txt.get(c) != txt_k.get(c)]
        check(len(txt_k) == len(txt) and not diff, f"8. every stored line is the same as with the default list (differs: {diff[:3]}; {len(txt_k)} of {len(txt)} lines)")
        check(otel_k == otel and len(otel_k) == len(rows), f"8. every exported record is the same as with the default list ({len(otel_k)} records)")
    # 8 control: the same list of four on a copy of the chart whose template does NOT leave source_xff out of the keys: the key list would hold source_xff, and the masked value is read as an address
    LABEL = "control: the chart without the change to the text keys"
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="gwxff-chart-"))
    try:
        shutil.copytree(root / CHART, tmp / "c", symlinks=True)
        tpl = tmp / "c" / "templates" / "_address-minimise.tpl"
        src = tpl.read_text()
        want = '{{- without (uniq $keys) "source_xff" | toJson }}'
        check(want in src, "8. control: the template line that leaves source_xff out is where the test expects it")
        tpl.write_text(src.replace(want, "{{- uniq $keys | toJson }}"))
        relay_c, image_c = render(root, "--set-json", "opentelemetry-collector.config.addressMinimisation.textKeys=" + json.dumps(four), chart=tmp / "c")
        txt_c, _, _ = run(image_c, build_config(relay_c, False), text_cases, [], [])
        turned = [c for c, k, b, w, p in text_cases if not c.startswith("addr-") and p and "::/0" in txt_c.get(c, "") and "<REDACTED>" not in txt_c.get(c, "")]
        n = sum(1 for c in text_cases if c[4] and not c[0].startswith("addr-"))
        check(len(turned) >= 10, f"8. control: the masked value is written as ::/0 in {len(turned)} of {n} lines that carry one (the test sees what it looks for)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # the cut of the stored line: the cases that must be cut are whole without the block (the test sees what it looks for)
    if cap_blocks(relay["processors"]["transform"]):
        LABEL = "control: the block that cuts the stored console line taken out"
        txt3, _, _ = run(image, build_config(relay, False, True), [c for c in text_cases if c[0] in CAP_IDS], [], [])
        cut_ids = [c[0] for c in text_cases if c[0] in CAP_IDS and c[3].endswith(MARK)]
        whole = [cid for cid in cut_ids if not (txt3.get(cid) or MARK).endswith(MARK) and len((txt3.get(cid) or "").encode()) >= CAP]
        check(len(cut_ids) == 4 and len(whole) == 4, f"9. control: without the block the {len(cut_ids)} lines that are cut are stored whole ({len(whole)} of {len(cut_ids)})")
        LABEL = "chart as rendered"
        for cid in ("cap-text-over", "cap-json-over", "cap-text-straddle", "cap-json-straddle"):
            got = txt.get(cid) or ""
            check(len(got.encode()) == CAP + len(MARK) and got.endswith(MARK) and "198.51.100.9" not in got and "203.0.113.7" not in got,
                  f"9. {cid}: stored as {len(got.encode())} bytes, ends with the mark, no part of the chain is left")
        for cid in ("cap-text-exact", "cap-json-exact", "cap-pod-text", "cap-pod-json"):
            got = txt.get(cid) or ""
            check(MARK not in got[-20:] and len(got.encode()) >= CAP, f"9. {cid}: stored whole ({len(got.encode())} bytes)")
    # the error field: no made-up text of a parse error is stored; the controls see what the test looks for (without the block the texts are there; with the cuts first the token is)
    for cid in [c[0] for c in text_cases if c[0].startswith("cap-error-")]:
        got = txt.get(cid) or ""
        check(not any(x in got for x in ERR_PLANTS), f"10. {cid}: no made-up text of a parse error is stored")
    if cap_blocks(relay["processors"]["transform"]):
        LABEL = "control: the block that cuts the console line taken out"
        txt4, _, _ = run(image, build_config(relay, False, True), [c for c in text_cases if c[0].startswith("cap-error-")], [], [])
        n_plant = sum(1 for c in text_cases if c[0].startswith("cap-error-") and any(x in (txt4.get(c[0]) or "") for x in ERR_PLANTS))
        check(n_plant >= 8, f"10. control: without the block the made-up texts are stored in {n_plant} lines (the test sees what it looks for)")
        LABEL = "control: the cuts run before the masks"
        txt5, _, _ = run(image, build_config(relay, False, False, True), [c for c in text_cases if c[0].startswith("cap-error-")], [], [])
        n_tok = sum(1 for k in ("text", "json") if "eyJAAAA" in (txt5.get(f"cap-error-{k}-jwt-border") or ""))
        check(n_tok == 2, f"10. control: when the cut runs first the start of the token is stored in {n_tok} of 2 lines (the test sees what it looks for)")
        LABEL = "chart as rendered"
    # 5. control
    LABEL = "control: the statements that mask source_xff taken out"
    if xff_blocks(relay["processors"]["transform"]):
        txt2, _, _ = run(image, build_config(relay, True), text_cases, [], [])
        seen = [cid for cid, kind, body, want, pubs in text_cases if pubs and not cid.startswith("addr-") and any(a in txt2.get(cid, "") for a in pubs[:1]) and "<REDACTED>" not in txt2.get(cid, "")]
        n = sum(1 for c in text_cases if c[4] and not c[0].startswith("addr-"))
        check(len(seen) == n and n >= 10, f"5. without the statements the value stays as sent in {len(seen)} of {n} lines that carry one (the test sees what it looks for)")
    else:
        print("INFO control: this chart has no statement naming source_xff, nothing to take out")
    print(f"\n{len(FAILS)} failed")
    for f in FAILS:
        print("  FAIL", f)
    sys.exit(1 if FAILS else 0)


def bench(relay, image, records=200_000, per_post=1000, repeats=3):
    """CPU seconds the collector spends on `records` log lines through otlp -> the chart's `transform` -> nop, with and without the block that masks
    source_xff, interleaved. Two loads: gateway console lines that carry the key, and ordinary pod lines that do not."""
    print("--- CPU cost of the source_xff block")
    print("TSV\tload\trun\trecords\tcpu_s_without\tcpu_s_with\tus_per_record_added")
    gw = text_line("203.0.113.7, 198.51.100.9")
    gw_err = text_line("203.0.113.7, 198.51.100.9", extra='error="upstream call timeout"')
    pod = ('{"level":"info","ts":"2026-12-21T10:00:00.123Z","logger":"controller.composition","msg":"reconcile finished","namespace":"tenant-a",'
           '"name":"web-%d","generation":7,"durationMs":%d,"requeueAfter":"30s","result":"ok"}')

    def batch(mix, n0):
        recs = [{"timeUnixNano": str(time.time_ns()), "severityNumber": 9, "body": sv(gw if mix == "gateway" else gw_err if mix == "gateway-error" else pod % (n0 + k, (n0 + k) % 900)),
                 "attributes": [{"key": "logger", "value": sv("controller")}]} for k in range(per_post)]
        return {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": sv("bench")}]}, "scopeLogs": [{"scope": {"name": "b"}, "logRecords": recs}]}]}

    def cpu(port):
        text = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        for l in text.splitlines():
            if l.startswith(("otelcol_process_cpu_seconds ", "otelcol_process_cpu_seconds{")):
                return float(l.split()[-1])
        raise SystemExit("no otelcol_process_cpu_seconds in the collector's metrics")

    def one(drop, mix, which):
        tr = copy.deepcopy(relay["processors"]["transform"])
        if drop:
            gone = xff_blocks(tr) if which == "xff" else cap_blocks(tr)
            tr["log_statements"] = [b for b in tr["log_statements"] if b not in gone]
        ports = [free_port(), free_port()]
        cfg = {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}}, "processors": {"transform": tr}, "exporters": {"nop": {}},
               "service": {"telemetry": {"metrics": {"level": "normal", "readers": [{"pull": {"exporter": {"prometheus": {"host": "0.0.0.0", "port": 8888}}}}]}},
                           "pipelines": {"logs": {"receivers": ["otlp"], "processors": ["transform"], "exporters": ["nop"]}}}}
        work = pathlib.Path(tempfile.mkdtemp(prefix="xffbench-")); os.chmod(work, 0o755)
        (work / "otel.yaml").write_text(ottl_text.dump(cfg)); os.chmod(work / "otel.yaml", 0o644)
        name = "xffbench-" + uuid.uuid4().hex[:6]
        try:
            sh("docker", "run", "-d", "--name", name, "--cpus=2", "-p", f"127.0.0.1:{ports[0]}:4318", "-p", f"127.0.0.1:{ports[1]}:8888", "-v", f"{work}:/cfg:ro", image, "--config=/cfg/otel.yaml")
            for _ in range(120):
                try:
                    cpu(ports[1]); break
                except OSError:
                    time.sleep(0.5)
            for n in range(20):
                post(ports[0], batch(mix, n * per_post))
            time.sleep(2)
            c0 = cpu(ports[1])
            for n in range(records // per_post):
                post(ports[0], batch(mix, n * per_post))
            time.sleep(2)
            return cpu(ports[1]) - c0
        finally:
            sh("docker", "rm", "-f", name, check=False)
            shutil.rmtree(work, ignore_errors=True)

    for which, mixes in (("xff", ("pod", "gateway")), ("cap", ("pod", "gateway", "gateway-error"))):
        print(f"--- {'the block that masks source_xff' if which == 'xff' else 'the cuts of the console line (the error field, the whole line)'}")
        for mix in mixes:
            res = {"before": [], "after": []}
            for _ in range(repeats):
                for tag, drop in (("before", True), ("after", False)):
                    res[tag].append(one(drop, mix, which))
            b, a = sorted(res["before"])[repeats // 2], sorted(res["after"])[repeats // 2]
            for k, (rb, ra) in enumerate(zip(res["before"], res["after"]), 1):
                print(f"TSV\t{which}\t{mix}\trun{k}\t{records}\t{rb:.3f}\t{ra:.3f}\t{(ra - rb) / records * 1e6:.2f}")
            print(f"TSV\t{which}\t{mix}\tmedian\t{records}\t{b:.3f}\t{a:.3f}\t{(a - b) / records * 1e6:.2f}")
            print(f"BENCH {which} {mix}: {records} lines; collector CPU seconds, median of {repeats}: without {b:.2f}, with {a:.2f}; +{(a / b - 1) * 100:.1f}% (+{(a - b) / records * 1e6:.2f} us per line)")


if __name__ == "__main__":
    main()
