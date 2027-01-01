#!/usr/bin/env python3
"""otel-collector-daemonset's shortening of visitors' addresses (0.1.59), through the REAL collector.

The chart is rendered, the processor transform/address-minimise-log is taken from the rendered config as it is, and a collector
with only that processor (otlp receiver in, file exporter out) is fed log records that carry addresses in every place a gateway
row or line carries one: the attributes client.address, src.addr, raw_peer_address and verified_client_address, the list
source_xff, and free text (`src.addr=<address>[:port]`, a connection error or a console line). What the collector writes is read
back and checked against the answers of Python's `ipaddress` module, never against a hand-written table:

  * a TABLE of fixed addresses (IPv4, IPv6 in many spellings, IPv4-mapped, internal and public, broken ones) and, per run, 200
    random IPv4 and 200 random IPv6 addresses in different spellings (the seed is printed; SEED=<n> repeats a run);
  * a supported public address becomes exactly the network Python computes (a different network is a FALSE statement and fails),
    an unsupported spelling and a broken value become the placeholder (0.0.0.0/0 or ::/0), an internal address stays whole;
  * the whole output row (attributes, body, resource, scope) is searched for every planted public address: found nowhere;
  * one MUTATION per part (the attribute fields, the list, the free text): that part's statements removed, the same planted
    addresses must then be FOUND, so the checks above can fail at all.

Run: python3 tests/address-shortening-docker.py [repo-root]
Needs docker and helm. Exit 0 = all passed.
"""
import copy
import ipaddress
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

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vendored import require as require_vendored  # noqa: E402
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)

CHART = "charts/otel-collector-daemonset"
PROC = "transform/address-minimise-log"
V4P, V6P = 24, 48
INTERNAL = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.0/8",
                                              "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")]
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sh(*args, check=True, **kw):
    return subprocess.run(list(args), check=check, capture_output=True, text=True, **kw)


def render(root, *extra):
    require_vendored(str(root / CHART))
    out = sh("helm", "template", "addr", str(root / CHART), "-n", "krateo-system", *extra).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {}))
    ds = next(d for d in docs if d["kind"] in ("DaemonSet", "Deployment"))
    return ottl_text.load(cm["data"]["relay"]), ds["spec"]["template"]["spec"]["containers"][0]["image"]


# ----------------------------------------------------------------------------------- the oracle --
def spellings_v6(ip, rng):
    """Several textual forms of one IPv6 address: compressed, exploded, upper case, leading zeros stripped, and the zero
    runs compressed differently (any run of one or more zero groups, which a library does not write but a header may carry)."""
    groups = ip.exploded.split(":")
    out = {ip.compressed, ip.exploded, ip.compressed.upper(), ip.exploded.upper(), ":".join(g.lstrip("0") or "0" for g in groups)}
    runs = []
    i = 0
    while i < 8:
        if int(groups[i], 16) == 0:
            j = i
            while j < 8 and int(groups[j], 16) == 0:
                j += 1
            for a in range(i, j):
                for b in range(a + 1, j + 1):
                    runs.append((a, b))
            i = j
        else:
            i += 1
    for a, b in rng.sample(runs, min(3, len(runs))):
        left = ":".join(g.lstrip("0") or "0" for g in groups[:a])
        right = ":".join(g.lstrip("0") or "0" for g in groups[b:])
        out.add(f"{left}::{right}")
    return sorted(out)


def clean(text):
    """The address a spelling stands for, or None: port, brackets and zone removed."""
    t = text.strip()
    m = re.match(r"^\[(.*)\]:\d+$", t) or re.match(r"^\[(.*)\]$", t) or re.match(r"^([0-9.]+):\d+$", t)
    if m:
        t = m.group(1)
    t = t.split("%")[0]
    try:
        return ipaddress.ip_address(t)
    except ValueError:
        return None


def v6_supported(text, n=V6P // 16):
    """The shapes the chart enumerates: eight groups, or `::` with b groups before and a after, b >= n or a <= 8 - n."""
    t = text.strip().lower().split("%")[0]
    t = re.sub(r"^\[(.*)\](?::\d+)?$", r"\1", t)
    if not re.fullmatch(r"[0-9a-f:]+", t) or t.count("::") > 1 or ":::" in t:
        return False
    if "::" not in t:
        parts = t.split(":")
        return len(parts) == 8 and all(1 <= len(p) <= 4 for p in parts)
    left, right = t.split("::")
    b = len(left.split(":")) if left else 0
    a = len(right.split(":")) if right else 0
    if any(not (1 <= len(p) <= 4) for p in (left.split(":") if left else []) + (right.split(":") if right else [])):
        return False
    if b + a > 7:
        return False
    return b >= n or a <= 8 - n


def expected(text):
    """('internal', ip) | ('net', network) | ('placeholder', '0.0.0.0/0' or '::/0'), as the chart must answer."""
    ip = clean(text)
    t = text.strip()
    looks4 = re.fullmatch(r"[0-9.]+(?::[0-9]+)?", t) is not None
    ph = "0.0.0.0/0" if looks4 else "::/0"
    if ip is None:
        return ("placeholder", ph)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and re.fullmatch(r"(?i)::ffff:[0-9.]+", t.split("%")[0]):
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        # leading zeros are refused (ambiguous)
        if any(len(o) > 1 and o.startswith("0") for o in re.sub(r":\d+$", "", t).split(".")) and "." in t:
            return ("placeholder", ph)
        if any(ip in n for n in INTERNAL if n.version == 4):
            return ("internal", ip)
        return ("net", ipaddress.ip_network((ip, V4P), strict=False))
    if not v6_supported(text) and not any(ip in n for n in INTERNAL if n.version == 6):
        return ("placeholder", ph)
    if any(ip in n for n in INTERNAL if n.version == 6):
        return ("internal", ip)
    return ("net", ipaddress.ip_network((ip, V6P), strict=False))


def judge(kind, want, got):
    """True when the chart's answer `got` is the right one: a placeholder, the same internal address, or exactly the network."""
    g = got.strip()
    if kind == "placeholder":
        return g in ("0.0.0.0/0", "::/0")
    if kind == "internal":
        return clean(g) == want
    try:
        return ipaddress.ip_network(g, strict=True) == want
    except ValueError:
        return False


# ----------------------------------------------------------------------------------- the inputs --
FIXED = [
    "203.0.113.9", "203.0.113.9:54162", "198.51.100.200", "8.8.8.8", "1.1.1.1:443", "255.255.255.255", "0.0.0.0",
    "10.0.0.7", "10.255.255.255:8080", "172.16.5.4", "172.31.255.1", "172.32.0.1", "192.168.1.1", "100.64.0.1", "100.128.0.1",
    "127.0.0.1", "169.254.169.254", "::1", "[::1]:8080",
    "2001:db8::1", "2001:db8:1::5", "2001:db8:1:2:3:4:5:6", "[2001:db8::7]:54162", "2001:DB8::ABCD", "2001:0db8:0000:0000:0000:0000:0000:0001",
    "::", "::2:3:4:5", "1::2:3:4:5:6:7", "1:2::3:4:5:6", "1:2:3::4", "1:2:3:4:5:6:7::", "1:2:3:4:5:6:7:8", "1::", "1:2::", "::1:2",
    "fc00::1", "fd12:3456:789a::1", "fe80::1", "fe80::1%eth0", "febf::1", "fec0::1",
    "::ffff:203.0.113.9", "::ffff:10.1.2.3", "::FFFF:198.51.100.7", "::ffff:cb00:7109",
    "2001:db8::1.2.3.4",
    "203.0.113.9:abc", "unknown", "", "[2001:db8::7", "2001:db8:::1", "999.1.1.1", "010.1.1.1", "1.2.3", "1.2.3.4.5",
    "2001:db8:1:2:3:4:5:6:7", "gggg::1", "1" * 5000,
]


def random_inputs(rng):
    out = []
    for _ in range(200):
        ip = ipaddress.IPv4Address(rng.getrandbits(32))
        out.append(str(ip))
        if rng.random() < 0.3:
            out.append(f"{ip}:{rng.randint(1, 65535)}")
    for _ in range(200):
        bits = rng.getrandbits(128)
        # sometimes zero out runs so that the compressed forms differ
        if rng.random() < 0.6:
            for g in rng.sample(range(8), rng.randint(1, 5)):
                bits &= ~(0xFFFF << (16 * g))
        ip = ipaddress.IPv6Address(bits)
        out.extend(rng.sample(spellings_v6(ip, rng), 2))
    return out


# ------------------------------------------------------------------------------------ the run --
def attr(k, v):
    return {"key": k, "value": {"stringValue": v}}


def record(tid, attrs, body=None):
    lr = {"timeUnixNano": str(time.time_ns()), "severityText": "INFO", "attributes": [attr("t", tid)] + [attr(k, v) for k, v in attrs.items()]}
    if body is not None:
        lr["body"] = {"stringValue": body}
    return {"resourceLogs": [{"resource": {"attributes": [attr("service.name", "addr-test")]},
                              "scopeLogs": [{"scope": {"name": "request"}, "logRecords": [lr]}]}]}


def run_collector(image, cfg, requests, signal="logs"):
    work = pathlib.Path(tempfile.mkdtemp(prefix="addrshort-"))
    os.chmod(work, 0o755)
    (work / "out").mkdir()
    os.chmod(work / "out", 0o777)
    (work / "otel.yaml").write_text(ottl_text.dump(cfg))
    os.chmod(work / "otel.yaml", 0o644)
    name = "addrshort-" + uuid.uuid4().hex[:8]
    port = free_port()
    try:
        sh("docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:4318", "-v", f"{work}:/cfg:ro", "-v", f"{work / 'out'}:/out",
           image, "--config=/cfg/otel.yaml")
        up = False
        for _ in range(120):
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/{signal}", data=b"{}", headers={"content-type": "application/json"}), timeout=2).read()
                up = True
                break
            except urllib.error.HTTPError:
                up = True
                break
            except OSError:
                time.sleep(0.5)
        if not up:
            raise SystemExit("collector never answered:\n" + sh("docker", "logs", "--tail", "60", name, check=False).stderr[-4000:])
        for req in requests:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/v1/{signal}", data=json.dumps(req).encode(),
                                                          headers={"content-type": "application/json"}, method="POST"), timeout=10).read()
        time.sleep(6)
        rows = {}
        path = work / "out" / "logs.jsonl"
        for line in path.read_text().rpartition("\n")[0].splitlines() if path.exists() else []:  # whole lines only: the collector may be writing the last one
            for rl in json.loads(line).get("resourceLogs", []):
                for sl in rl.get("scopeLogs", []):
                    for lr in sl.get("logRecords", []):
                        a = {x["key"]: x["value"] for x in lr.get("attributes", [])}
                        rows[a["t"]["stringValue"]] = (rl, sl, lr)
            for rs in json.loads(line).get("resourceSpans", []):
                for ss in rs.get("scopeSpans", []):
                    for sp in ss.get("spans", []):
                        rows[sp["name"]] = (rs, ss, sp)
        return rows
    finally:
        sh("docker", "rm", "-f", name, check=False)
        shutil.rmtree(work, ignore_errors=True)


def collector_config(relay, drop=None):
    proc = copy.deepcopy(relay["processors"][PROC])
    if drop:
        for g in proc["log_statements"]:
            g["statements"] = [s for s in g["statements"] if not drop(s)]
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "processors": {PROC: proc},
            "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": [PROC], "exporters": ["file"]}}}}


FIELDS = ("client.address", "src.addr", "raw_peer_address", "verified_client_address")


def build(inputs):
    """One record per (input, place). Ids: f:<field>:<i>, x:<i> (a source_xff of that one entry), l:<i> (a list of up to 12 entries), t:<i> (free text)."""
    reqs, ids = [], []
    for i, text in enumerate(inputs):
        for f in FIELDS:
            tid = f"f:{f}:{i}"
            reqs.append(record(tid, {f: text}))
            ids.append(tid)
        tid = f"x:{i}"
        reqs.append(record(tid, {"source_xff": f"203.0.113.250, {text}, 198.51.100.251"}))
        ids.append(tid)
        tid = f"t:{i}"
        reqs.append(record(tid, {}, body=f"2026-12-22T03:46:34Z\tWARN\ttransport: failed to terminate TLS\tconnection.id=10 src.addr={text} extra=1"))
        ids.append(tid)
    # a long list: entries past the 8th are one placeholder, the last is kept and shortened
    long_list = ", ".join(f"198.51.100.{i}" for i in range(1, 13)) + ", 203.0.113.77"
    reqs.append(record("xlong", {"source_xff": long_list}))
    return reqs, ids


def serialise(row):
    return json.dumps(row)


# ------------------------------------------------------------------------------------ the audit records --
APROC = "transform/address-minimise-audit"


def alist(k, values):
    return {"key": k, "value": {"arrayValue": {"values": [{"stringValue": v} for v in values]}}}


def audit_record(tid, action, outcome, client, ips, scope="github.com/example/audit", extra=None, claimed=None):
    attrs = [attr("t", tid), attr("event.name", "audit"), attr("krateo.action", action)]
    if outcome is not None:
        attrs.append(attr("krateo.audit.outcome", outcome))
    for k, v in (extra or {}).items():
        attrs.append({"key": k, "value": {"boolValue": v}} if isinstance(v, bool) else attr(k, v))
    if client is not None:
        attrs.append(attr("krateo.request.client_address", client))
    if ips is not None:
        attrs.append(alist("krateo.request.source_ips", ips))
    if claimed is not None:  # a list of texts, or an attribute value as it goes on the wire
        attrs.append({"key": CLAIMED, "value": claimed} if isinstance(claimed, dict) else alist(CLAIMED, claimed))
    lr = {"timeUnixNano": str(time.time_ns()), "severityText": "INFO", "attributes": attrs}
    return {"resourceLogs": [{"resource": {"attributes": [attr("service.name", "audit-test")]},
                              "scopeLogs": [{"scope": {"name": scope}, "logRecords": [lr]}]}]}


def audit_config(relay, drop=None):
    proc = copy.deepcopy(relay["processors"][APROC])
    if drop:
        for g in proc["log_statements"]:
            g["statements"] = [x for x in g["statements"] if not drop(x)]
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "processors": {APROC: proc},
            "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"logs": {"receivers": ["otlp"], "processors": [APROC], "exporters": ["file"]}}}}


CLAIMED = "krateo.request.claimed_addresses"  # 0.1.77: the addresses named by a request's headers
PUB4, PUB6, INT4, INT6 = "203.0.113.9", "2001:db8:1::5", "10.1.2.3", "fd00::5"
PUBLIC_NEEDLES = (PUB4, "2001:db8:1::5", "198.51.100.77", "2001:db8:ffff::9")
LISTED = ["authn.login.basic", "authn.login.ldap", "authn.login.oidc", "authn.login.oauth", "authn.login.serviceaccount", "authn.stepup.oidc",
          "pam.request", "pam.stream", "pam.replay", "pam.replay.list", "membership.join", "membership.leave", "grant.exchange",
          "idp.signin", "idp.signout", "idp.account.credential_set", "idp.account.credential_removed", "idp.account.reset_requested", "idp.account.email_changed", "idp.account.email_verified", "idp.account.profile_changed", "idp.account.setup_link_used", "idp.account.created", "idp.account.provider_linked", "idp.account.provider_unlinked", "idp.account.impersonated", "idp.admin.create", "idp.admin.update", "idp.admin.delete", "idp.admin.action",
          "authn.delegate", "token.exchange", "authn.session.end", "authn.session.unblock", "authn.username.reserve", "authn.username.release",
          "group.create", "group.describe", "group.delete",
          "authn.username.retire", "authn.username.move", "user.deactivate", "user.reactivate", "user.deletion_request", "user.deletion_withdraw"]
RESOURCES = [{"group": "", "resource": "secrets", "verbs": ["get"]},
             {"group": "rbac.authorization.k8s.io", "resource": "roles", "subresource": "status", "verbs": ["update"]},
             {"group": "", "resource": "configmaps", "namespace": "krateo-system", "verbs": ["create", "update"]}]
OR = "krateo.audit.object_ref."
# (id, action, outcome, extra attributes): the address stays
EXACT_CASES = [(f"act:{a}", a, "success", {}) for a in LISTED] + [
    ("denied", "gateway.a2a", "denied", {}),
    ("res-core-missing", "kube.request", "success", {"krateo.audit.verb": "get", OR + "resource": "secrets"}),
    ("res-core-empty", "kube.request", "success", {"krateo.audit.verb": "get", OR + "resource": "secrets", OR + "api_group": ""}),
    ("res-ns", "kube.request", "success", {"krateo.audit.verb": "create", OR + "resource": "configmaps", "k8s.namespace.name": "krateo-system"}),
    ("res-ns-update", "kube.request", "success", {"krateo.audit.verb": "update", OR + "resource": "configmaps", "k8s.namespace.name": "krateo-system"}),
    ("res-sub", "kube.request", "success", {"krateo.audit.verb": "update", OR + "resource": "roles", OR + "api_group": "rbac.authorization.k8s.io", OR + "subresource": "status"}),
]
# one control per kind: the nearest record that is NOT of it; the address goes
CONTROLS = [("loginx", "authn.login.saml", "success", {}), ("stepupx", "authn.stepup.other", "success", {}), ("pamx", "pam.other", "success", {}),
            ("joinx", "membership.joinx", "success", {}), ("grantx", "grant.exchangex", "success", {}), ("plain", "gateway.mcp", "success", {}),
            ("prefix", "authn.login.basic.extra", "success", {}),
            ("idpx", "idp.something", "success", {}), ("username-check", "authn.username.check", "success", {}), ("username-lookup", "authn.username.lookup", "success", {}),
            ("user-read", "user.read", "success", {}), ("user-prefix", "user.deactivate.extra", "success", {}), ("user-short", "user.deletion", "success", {}), ("group-list", "group.list", "success", {}), ("idp-prefix", "idp.signin.extra", "success", {}), ("idp-bare", "idp", "success", {}),
            ("old-outcome-field", "gateway.a2a", "failure", {"outcome": "denied"}),
            ("intent-no-outcome", "gateway.a2a", None, {}),
            ("res-ns-other", "kube.request", "success", {"krateo.audit.verb": "create", OR + "resource": "configmaps", "k8s.namespace.name": "tenant-a"}),
            ("res-ns-none", "kube.request", "success", {"krateo.audit.verb": "create", OR + "resource": "configmaps"}),
            ("res-ns-prefix", "kube.request", "success", {"krateo.audit.verb": "create", OR + "resource": "configmaps", "k8s.namespace.name": "krateo-systemx"}),
            ("res-ns-verb", "kube.request", "success", {"krateo.audit.verb": "delete", OR + "resource": "configmaps", "k8s.namespace.name": "krateo-system"}),
            ("res-verb", "kube.request", "success", {"krateo.audit.verb": "list", OR + "resource": "secrets"}),
            ("res-group", "kube.request", "success", {"krateo.audit.verb": "get", OR + "resource": "secrets", OR + "api_group": "apps"}),
            ("res-sub-extra", "kube.request", "success", {"krateo.audit.verb": "get", OR + "resource": "secrets", OR + "subresource": "log"}),
            ("res-dry-run", "kube.request", "success", {"krateo.audit.verb": "get", OR + "resource": "secrets", "krateo.audit.dry_run": True}),
            ("res-sub-missing", "kube.request", "success", {"krateo.audit.verb": "update", OR + "resource": "roles", OR + "api_group": "rbac.authorization.k8s.io"}),
            ("res-sub-wrong", "kube.request", "success", {"krateo.audit.verb": "update", OR + "resource": "roles", OR + "api_group": "rbac.authorization.k8s.io", OR + "subresource": "scale"})]
IPS = [PUB4, INT4, PUB6, INT6, "198.51.100.77", "bad value", "2001:db8:ffff::9"]


def audit_part(root, image, relay_default):
    relay, _ = render(root, "--set-json", "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps(RESOURCES))
    check(APROC in relay["processors"], f"the rendered config has {APROC}")
    pipes = relay["service"]["pipelines"]
    for name in ("logs/audit", "logs/gateway-audit"):
        procs = pipes[name]["processors"]
        check(APROC in procs and procs[procs.index(APROC):] == [APROC],
              f"pipeline {name}: {APROC} is the last processor (the exporter batches, no batch processor follows), so no later processor can write an address field ({procs})")
    for label, val in (("no verbs", [{"group": "", "resource": "secrets"}]), ("empty verbs", [{"group": "", "resource": "secrets", "verbs": []}]),
                       ("a wildcard verb", [{"group": "", "resource": "secrets", "verbs": ["*"]}]),
                       ("a wildcard resource", [{"group": "", "resource": "*", "verbs": ["get"]}]),
                       ("a wildcard namespace", [{"group": "", "resource": "configmaps", "namespace": "*", "verbs": ["get"]}]),
                       ("a namespace prefix wildcard", [{"group": "", "resource": "configmaps", "namespace": "krateo-*", "verbs": ["get"]}])):
        r = sh("helm", "template", "addr", str(root / CHART), "-n", "krateo-system", "--set-json",
               "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps(val), check=False)
        check(r.returncode != 0, f"a resources entry with {label} fails the render ({(r.stderr or '').strip().splitlines()[-1][:120] if r.stderr else 'rendered'})")
    check(pipes["logs/audit"]["processors"].count(APROC) == 1 and relay["processors"][APROC] is not None,
          "both audit pipelines name the one definition")
    reqs = []
    for tid, action, outcome, extra in EXACT_CASES:
        reqs.append(audit_record("e:" + tid, action, outcome, PUB4, IPS, extra=extra))
    for tid, action, outcome, extra in CONTROLS:
        reqs.append(audit_record("c:" + tid, action, outcome, PUB4, IPS, extra=extra))
    reqs.append(audit_record("long", "gateway.mcp", "success", None, [f"198.51.100.{i}" for i in range(1, 13)] + ["203.0.113.77"]))
    reqs.append(audit_record("noips", "gateway.mcp", "success", PUB4, None))
    rows = run_collector(image, audit_config(relay), reqs)

    def a_of(row):
        out = {}
        for x in row[2]["attributes"]:
            v = x["value"]
            out[x["key"]] = [e.get("stringValue", "") for e in v["arrayValue"].get("values", [])] if "arrayValue" in v else next(iter(v.values()))
        return out

    for tid, *_ in EXACT_CASES:
        a = a_of(rows["e:" + tid])
        check(a.get("krateo.request.client_address") == PUB4 and a.get("krateo.request.source_ips") == IPS,
              f"audit, exact kind {tid}: the client address and the source_ips entries are written as they came ({a.get('krateo.request.client_address')}, {a.get('krateo.request.source_ips')})")
    want = ["203.0.113.0/24", INT4, "2001:db8:1::/48", INT6, "198.51.100.0/24", "::/0", "2001:db8:ffff::/48"]
    for tid, *_ in CONTROLS:
        a = a_of(rows["c:" + tid])
        check("krateo.request.client_address" not in a and a.get("krateo.request.source_ips") == want,
              f"audit, CONTROL for {tid}: the client address is removed and source_ips holds networks, internal entries whole ({a.get('krateo.request.client_address')}, {a.get('krateo.request.source_ips')})")
        blob = serialise(rows["c:" + tid])
        check(not any(n in blob for n in PUBLIC_NEEDLES), f"audit, CONTROL for {tid}: the whole row holds no planted public address")
    a = a_of(rows["long"])
    ips = a.get("krateo.request.source_ips", [])
    check(len(ips) == 10 and ips[0] == "198.51.100.0/24" and ips[8] == "::/0" and ips[9] == "203.0.113.0/24",
          f"audit, 14 entries: eight, one placeholder for the middle ones, the last (the peer) shortened on its own ({ips})")
    check("krateo.request.source_ips" not in a_of(rows["noips"]) and "krateo.request.client_address" not in a_of(rows["noips"]),
          "audit, a record without source_ips: nothing invented, the client address removed")

    claimed_part(image, relay, a_of)

    # MUTATIONS, one per part
    small = [audit_record("m:plain", "gateway.mcp", "success", PUB4, [PUB4]), audit_record("m:login", "authn.login.basic", "success", PUB4, [PUB4])]
    muts = (
        ("the client address removal", lambda st: st.startswith("delete_key(attributes, \"krateo.request.client_address\")"),
         lambda r: a_of(r["m:plain"]).get("krateo.request.client_address") == PUB4),
        ("the source_ips shortening", lambda st: "krateo.request.source_ips" in st or 'cache["s' in st or 'cache["nips"]' in st,
         lambda r: a_of(r["m:plain"]).get("krateo.request.source_ips") == [PUB4]),
        ("the exact kinds", lambda st: st.startswith('set(cache["exact"], true)'),
         lambda r: "krateo.request.client_address" not in a_of(r["m:login"])),
    )
    for name, drop, found in muts:
        r = run_collector(image, audit_config(relay, drop), small)
        check(all(k in r for k in ("m:plain", "m:login")) and found(r), f"MUTATION {name}: the part removed, the planted address shows (so the checks above can fail)")


def claimed_part(image, relay, a_of):
    """krateo.request.claimed_addresses (0.1.77): no address of it is stored in full unless the record keeps the exact ones, whatever arrives: a list as long as
    allowed and longer, entries that are no address, hold a port, a zone or a whole header, a text or another value in the place of the list.
    COUNTER-TEST: with the statements of the field taken out, every planted address is in the row."""
    many = [f"198.51.{100 + i}.{i + 1}" for i in range(40)]  # each in a network of its own
    lists = {
        "one": ([PUB4], ["203.0.113.0/24"]),
        "mixed": (IPS, ["203.0.113.0/24", INT4, "2001:db8:1::/48", INT6, "198.51.100.0/24", "::/0", "2001:db8:ffff::/48"]),
        "port": (["203.0.113.9:4711", "[2001:db8:1::5]:443", "[2001:db8:1::5]", INT4 + ":80"], ["203.0.113.0/24", "2001:db8:1::/48", "2001:db8:1::/48", INT4]),
        "zone": (["2001:db8:1::5%eth0", "fe80::1%eth0", "[2001:db8:1::5%25eth0]:443"], ["2001:db8:1::/48", "fe80::1", None]),
        "mapped": (["::ffff:203.0.113.9", "2001:db8:1::203.0.113.9"], ["203.0.113.0/24", "::/0"]),
        "no-address": (["unknown", "", "for=203.0.113.9;proto=https", "203.0.113.9, 198.51.100.77", "203.0.113.9 ", "a\",\"203.0.113.9", "@@203.0.113.9", "203.0.113.9\\"], ["::/0"] * 8),
        "nine": (many[:9], [n[:n.rindex(".")] + ".0/24" for n in many[:8]] + ["::/0", "198.51.108.0/24"]),
        "32": (many[:32], [n[:n.rindex(".")] + ".0/24" for n in many[:8]] + ["::/0", "198.51.131.0/24"]),
        "40": (many, [n[:n.rindex(".")] + ".0/24" for n in many[:8]] + ["::/0", "198.51.139.0/24"]),
        "last-is-none": (many[:31] + ["203.0.113.9 x"], [n[:n.rindex(".")] + ".0/24" for n in many[:8]] + ["::/0", "::/0"]),
        "last-quoted": (many[:31] + ['x","203.0.113.9'], None),
    }
    sv = lambda x: {"stringValue": x}  # noqa: E731
    others = {
        "text": sv(PUB4), "text-list": sv("203.0.113.9, 198.51.100.77"), "text-json": sv('["203.0.113.9","198.51.100.77"]'), "text-empty": sv(""),
        "number": {"intValue": "3405803785"}, "bool": {"boolValue": True},
        "map": {"kvlistValue": {"values": [{"key": "a", "value": sv(PUB4)}]}},
    }
    nested = {"arrayValue": {"values": [{"arrayValue": {"values": [sv(PUB4)]}}, {"kvlistValue": {"values": [{"key": "a", "value": sv(PUB4)}]}}, {"intValue": "3405803785"}, {}, sv(PUB4)]}}
    planted = (PUB4, "2001:db8:1::5", "2001:db8:ffff::9", "198.51.100.77", "3405803785", *many)

    def whole(blob):
        return [n for n in planted if re.search(r"(?<![0-9a-f.:])" + re.escape(n) + r"(?![0-9a-f.:])", blob)]

    def raw(row):
        return next((x["value"] for x in row[2]["attributes"] if x["key"] == CLAIMED), None)
    reqs = [audit_record("q:" + n, "gateway.mcp", "success", PUB4, [INT4], claimed=v) for n, (v, _) in lists.items()]
    reqs += [audit_record("o:" + n, "gateway.mcp", "success", None, None, claimed=v) for n, v in others.items()]
    reqs += [audit_record("nested", "gateway.mcp", "success", None, None, claimed=nested), audit_record("empty", "gateway.mcp", "success", None, None, claimed=[]),
             audit_record("both", "gateway.mcp", "success", PUB4, many[:12], claimed=[INT4, "2001:db8:1::5"]),
             audit_record("e:long", "gateway.mcp", "denied", PUB4, [PUB4], claimed=many), audit_record("e:text", "gateway.mcp", "denied", None, None, claimed=sv(PUB4))]
    reqs += [audit_record("e:" + tid, action, outcome, None, None, extra=extra, claimed=IPS) for tid, action, outcome, extra in EXACT_CASES]
    reqs += [audit_record("c:" + tid, action, outcome, None, None, extra=extra, claimed=IPS) for tid, action, outcome, extra in CONTROLS]
    rows = run_collector(image, audit_config(relay), reqs)
    check(len(rows) == len(reqs), f"claimed addresses: every record came out ({len(rows)} of {len(reqs)})")
    for n, (_, want) in lists.items():
        row = rows["q:" + n]
        got, found = a_of(row).get(CLAIMED), whole(serialise(row))
        right = got is not None and (want is None or len(got) == len(want) and all(w is None or g == w or (w in ("::/0", "0.0.0.0/0") and g in ("::/0", "0.0.0.0/0")) for g, w in zip(got, want)))
        check(right and not found, f"claimed addresses, {n}: networks and placeholders, no address in full in the row ({got}; found {found})")
    for n in others:
        row = rows["o:" + n]
        got, found = raw(row), whole(serialise(row))
        check(got == {"arrayValue": {"values": [sv("::/0")]}} and not found, f"claimed addresses, {n} in the place of the list: one placeholder ({got}; found {found})")
    vals = [next(iter(e.values()), None) for e in (raw(rows["nested"]) or {}).get("arrayValue", {}).get("values", [])]
    check(len(vals) == 5 and all(v in ("::/0", "0.0.0.0/0") for v in vals[:4]) and vals[4] == "203.0.113.0/24" and not whole(serialise(rows["nested"])), f"claimed addresses, entries that are no text: placeholders ({vals})")
    check(CLAIMED not in a_of(rows["empty"]) and "krateo.request.source_ips" not in a_of(rows["empty"]), "claimed addresses, an empty list: nothing is written, nothing invented")
    a = a_of(rows["both"])
    check(a.get(CLAIMED) == [INT4, "2001:db8:1::/48"] and len(a.get("krateo.request.source_ips", [])) == 10 and not whole(serialise(rows["both"])), f"both lists in one record, of 12 and of 2 entries, do not mix ({a.get(CLAIMED)}, {a.get('krateo.request.source_ips')})")
    check(a_of(rows["e:long"]).get(CLAIMED) == many and raw(rows["e:text"]) == sv(PUB4), "claimed addresses of a refusal stay as they came, also a list that is too long and a text")
    bad = [t for t, *_ in EXACT_CASES if a_of(rows["e:" + t]).get(CLAIMED) != IPS]
    check(not bad, f"claimed addresses stay exact on the same {len(EXACT_CASES)} kinds of record as the client address (not: {bad})")
    bad = [t for t, *_ in CONTROLS if a_of(rows["c:" + t]).get(CLAIMED) != lists["mixed"][1] or whole(serialise(rows["c:" + t]))]
    check(not bad, f"claimed addresses are shortened on the {len(CONTROLS)} nearest records that are not of these kinds (not: {bad})")
    # the counter-test
    drop = lambda st: CLAIMED in st or re.search(r'cache\["(?:c[0-7l][to]|clast|nclaimed)"\]', st) is not None  # noqa: E731
    r = run_collector(image, audit_config(relay, drop), reqs)
    full = [n for n, (v, _) in lists.items() if a_of(r["q:" + n]).get(CLAIMED) == v]
    check(len(full) == len(lists) and all(raw(r["o:" + n]) == v for n, v in others.items() if n != "text-empty") and PUB4 in whole(serialise(r["q:one"])) and set(many) <= set(whole(serialise(r["q:40"]))),
          f"COUNTER-TEST claimed addresses: without the statements of the field every list and every value is stored in full ({len(full)} of {len(lists)} lists)")
    check("krateo.request.client_address" not in a_of(r["q:one"]) and a_of(r["both"])["krateo.request.source_ips"] == a_of(rows["both"])["krateo.request.source_ips"], "COUNTER-TEST: the other fields are still shortened without them")


def admin_fixture_part(root, image):
    """A platform operator's real list of administrators' actions (tests/fixtures/admin-actions-exact-address.yaml, 29 entries, two of them
    limited to a namespace): it renders, every (entry, verb) keeps the exact address, a verb that is not listed, another namespace and a
    record without a namespace lose it."""
    entries = yaml.safe_load((pathlib.Path(__file__).resolve().parent / "fixtures" / "admin-actions-exact-address.yaml").read_text())
    relay, _ = render(root, "--set-json", "opentelemetry-collector.config.addressMinimisation.audit.exactAddress.resources=" + json.dumps(entries))
    stmts = [x for g in relay["processors"][APROC]["log_statements"] for x in g["statements"] if x.startswith("set(cache[\"exact\"], true) where IsMatch(String(attributes[\"krateo.audit.verb\"])")]
    check(len(stmts) == len(entries), f"the fixture list renders one statement per entry, the verbs an anchored alternation ({len(stmts)})")

    def rec(tid, e, verb, ns=None):
        extra = {"krateo.audit.verb": verb, OR + "resource": e["resource"]}
        if e["group"]:
            extra[OR + "api_group"] = e["group"]
        if e.get("subresource"):
            extra[OR + "subresource"] = e["subresource"]
        if ns:
            extra["k8s.namespace.name"] = ns
        return audit_record(tid, "kube.request", "success", PUB4, [PUB4], extra=extra)
    reqs, keep, lose = [], [], []
    for i, e in enumerate(entries):
        for verb in e["verbs"]:
            tid = f"k:{i}:{verb}"
            reqs.append(rec(tid, e, verb, e.get("namespace")))
            keep.append(tid)
        tid = f"l:{i}:verb"
        reqs.append(rec(tid, e, "list", e.get("namespace")))
        lose.append(tid)
        tid = f"l:{i}:sub"
        e2 = dict(e, subresource="" if e.get("subresource") else "scale")
        reqs.append(rec(tid, e2, e["verbs"][0], e.get("namespace")))
        lose.append(tid)
        if e.get("namespace"):
            for tag, ns in (("other", "tenant-a"), ("none", None), ("prefix", e["namespace"] + "x")):
                tid = f"l:{i}:ns-{tag}"
                reqs.append(rec(tid, e, e["verbs"][0], ns))
                lose.append(tid)
    rows = run_collector(image, audit_config(relay), reqs)

    def has_client(tid):
        return any(x["key"] == "krateo.request.client_address" for x in rows[tid][2]["attributes"])
    check(all(t in rows for t in keep + lose), f"every record of the fixture test came out ({len(rows)} of {len(keep) + len(lose)})")
    bad_keep = [t for t in keep if not has_client(t)]
    bad_lose = [t for t in lose if has_client(t)]
    check(not bad_keep, f"the fixture list: every (entry, verb) of the {len(keep)} keeps the exact address ({len(bad_keep)} lost it): {bad_keep[:5]}")
    check(not bad_lose, f"the fixture list: a verb that is not listed, a subresource that is not the entry's, another namespace, none, a longer name: all {len(lose)} lose it ({len(bad_lose)} kept it): {bad_lose[:5]}")


# ------------------------------------------------------------------------------------------ traces --
TPROC = "transform/address-minimise-trace"
TKEYS = ("client.address", "network.peer.address", "source.address", "http.client_ip", "net.peer.ip", "net.sock.peer.addr", "src.addr")
SERVER, CLIENT, CONSUMER = 2, 3, 5


def fixture_part(image, relay):
    """22 real lines of agentgateway 0.8.29 (the gateway's own request rows and its warnings, text and JSON, IPv4 and IPv6; planted
    addresses only, tests/fixtures/agentgateway-0.8.29-edge-samples.txt, a line each, tabs kept). Through the rendered rules: the
    planted visitor address is nowhere in full, and the rest of every line is exactly what it was."""
    lines = (pathlib.Path(__file__).resolve().parent / "fixtures" / "agentgateway-0.8.29-edge-samples.txt").read_text().splitlines()
    check(len(lines) == 22 and sum("src.addr" in x for x in lines) == 12, f"the fixture holds the 22 real lines, 12 of them proxy warnings ({len(lines)})")
    reqs = [record(f"fx:{i}", {}, body=l) for i, l in enumerate(lines)]
    rows = run_collector(image, collector_config(relay), reqs)
    swaps = [("src.addr=192.0.2.55:40000", "src.addr=192.0.2.0/24"), ("src.addr=[2001:db8::55]:40000", "src.addr=2001:db8::/48"),
             ('"src.addr":"192.0.2.55:40000"', '"src.addr":"192.0.2.0/24"'), ('"src.addr":"[2001:db8::55]:40000"', '"src.addr":"2001:db8::/48"')]
    bad, changed = [], 0
    for i, l in enumerate(lines):
        want = l
        for a, b in swaps:
            want = want.replace(a, b)
        changed += want != l
        row = rows.get(f"fx:{i}")
        got = next(iter(row[2]["body"].values())) if row else None
        if got != want or (got and ("192.0.2.55" in got or "2001:db8::55" in got)):
            bad.append(f"line {i}: got {str(got)[:160]!r}, wanted {want[:160]!r}")
    check(changed == 12, f"the fixture: the 12 lines with src.addr are the ones that change ({changed})")
    check(not bad, f"the fixture: no planted address stays in full, and every other byte of every line is unchanged ({len(bad)} wrong): {bad[:3]}")


def textkeys_part(root, image, relay_default):
    """config.addressMinimisation.textKeys: a third key (ipAddress) in all three forms, IPv4 and IPv6; a key that only ends like a listed one
    (myipAddress=) is not touched; the same lines are untouched while the key is not listed; a key with a character outside the set is refused."""
    relay, _ = render(root, "--set-json", 'opentelemetry-collector.config.addressMinimisation.textKeys=["src.addr","client.address","ipAddress"]')
    forms = [("{k}={a}", "{k}={n}"), ('{k}="{a}"', '{k}="{n}"'), ('{{"{k}":"{a}"}}', '{{"{k}":"{n}"}}')]
    addrs = [("203.0.113.9", "203.0.113.0/24"), ("203.0.113.9:4000", "203.0.113.0/24"), ("[2001:db8::7]:443", "2001:db8::/48"), ("2001:db8::7", "2001:db8::/48"),
             ("10.1.2.3", "10.1.2.3")]
    cases = []
    for ki, key in enumerate(("ipAddress", "src.addr", "client.address")):
        for fi, (f, g) in enumerate(forms):
            for ai, (a, n) in enumerate(addrs):
                cases.append((f"k{ki}f{fi}a{ai}", "ts=1 info login " + f.format(k=key, a=a) + " user=x", "ts=1 info login " + g.format(k=key, n=n) + " user=x", key))
    # the line of one program logged inside the JSON string of another: a backslash before each quote (\\"src.addr\\":\\"203.0.113.9\\")
    BS = chr(92)
    esc_addrs = addrs + [("abc", "::/0"), ("203.0.113.9:abc", "::/0")]
    for ki, key in enumerate(("src.addr", "ipAddress")):
        for fi, mk in enumerate((lambda k, a: f'{k}={BS}"{a}{BS}"', lambda k, a: f'{BS}"{k}{BS}":{BS}"{a}{BS}"',
                                 lambda k, a: '{"msg":"{' + f'{BS}"{k}{BS}":{BS}"{a}{BS}"' + '}"}')):
            for ai, (a, n) in enumerate(esc_addrs):
                cases.append((f"e{ki}f{fi}a{ai}", "ts=1 info " + mk(key, a) + " user=x", "ts=1 info " + mk(key, n) + " user=x", key + " (escaped quotes)"))
    # a key that only ends like a listed one, and a listed key's near miss, are not touched, listed or not
    for ai, (a, _) in enumerate(addrs[:4]):
        for ki, key in enumerate(("myipAddress", "ipAddressX", "x.src.addr")):
            line = f"ts=1 info {key}={a} user=x"
            cases.append((f"m{ki}a{ai}", line, line, key))
    reqs = [record(c[0], {}, body=c[1]) for c in cases]
    rows = run_collector(image, collector_config(relay), reqs)
    bad = []
    for tid, line, want, key in cases:
        row = rows.get(tid)
        got = next(iter(row[2]["body"].values())) if row else None
        if got != want:
            bad.append(f"{key}: {line!r} -> {str(got)!r}, wanted {want!r}")
    check(not bad, f"textKeys with ipAddress added: all three forms, IPv4 and IPv6, shortened; a key that only ends like a listed one is untouched ({len(bad)} wrong of {len(cases)}): {bad[:8]}")
    # not listed: the third key is left alone (the default list is src.addr and client.address)
    reqs = [record(f"d{i}", {}, body=f"ts=1 info ipAddress={a} user=x") for i, (a, _) in enumerate(addrs[:4])]
    rows = run_collector(image, collector_config(relay_default), reqs)
    got = [next(iter(rows[f"d{i}"][2]["body"].values())) if f"d{i}" in rows else None for i in range(4)]
    check(got == [f"ts=1 info ipAddress={a} user=x" for a, _ in addrs[:4]], f"textKeys: ipAddress is not touched while it is not listed ({got})")
    for label, val in (("a space", "a b"), ("a quote", 'a"b'), ("a bracket", "a[b"), ("a backslash", "a\\b"), ("an empty key", "")):
        r = sh("helm", "template", "addr", str(root / CHART), "-n", "krateo-system", "--set-json",
               "opentelemetry-collector.config.addressMinimisation.textKeys=" + json.dumps([val]), check=False)
        check(r.returncode != 0, f"render refused: textKeys with {label}")


def span_request(name, kind, attrs, res_attrs=None, event_attrs=None):
    sp = {"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": name, "kind": kind,
          "startTimeUnixNano": str(time.time_ns()), "endTimeUnixNano": str(time.time_ns() + 1000),
          "attributes": [attr(k, v) for k, v in attrs.items()]}
    if event_attrs:
        sp["events"] = [{"name": "e", "timeUnixNano": str(time.time_ns()), "attributes": [attr(k, v) for k, v in event_attrs.items()]}]
    return {"resourceSpans": [{"resource": {"attributes": [attr(k, v) for k, v in (res_attrs or {"service.name": "trace-test"}).items()]},
                               "scopeSpans": [{"scope": {"name": "otelhttp"}, "spans": [sp]}]}]}


def trace_config(relay, drop=None):
    proc = copy.deepcopy(relay["processors"][TPROC])
    if drop:
        for g in proc["trace_statements"]:
            if drop(g):
                g["statements"] = []
    return {"receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "processors": {TPROC: proc},
            "exporters": {"file": {"path": "/out/logs.jsonl", "flush_interval": "1s"}},
            "service": {"pipelines": {"traces": {"receivers": ["otlp"], "processors": [TPROC], "exporters": ["file"]}}}}


def traces_part(image, relay):
    check(TPROC in relay["processors"], f"the rendered config has {TPROC}")
    procs = relay["service"]["pipelines"]["traces"]["processors"]
    check(procs.index(TPROC) == procs.index("transform") + 1, f"pipeline traces: {TPROC} runs right after transform ({procs})")
    planted = {k: PUB4 for k in TKEYS}
    planted["source_xff"] = "203.0.113.250, 198.51.100.7"
    res = {"service.name": "trace-test", "client.address": "198.51.100.200"}
    ev = {"source.address": "198.51.100.201", "http.client_ip": PUB6}
    reqs = [span_request("srv", SERVER, planted, res, ev), span_request("cons", CONSUMER, planted, res),
            span_request("gw", CLIENT, {**planted, "gateway": "default/edge"}, res),
            span_request("cli", CLIENT, {"network.peer.address": PUB4, "net.peer.ip": PUB4}, res),
            span_request("int", SERVER, {"client.address": INT4, "source.address": INT6}, {"service.name": "trace-test"}),
            span_request("v6", SERVER, {"client.address": PUB6}, {"service.name": "trace-test"})]
    rows = run_collector(image, trace_config(relay), reqs, signal="traces")
    check(all(k in rows for k in ("srv", "cons", "gw", "cli", "int", "v6")), f"every span came out ({sorted(rows)})")

    def sa(row):
        return {x["key"]: next(iter(x["value"].values())) for x in row[2].get("attributes", [])}

    needles = (PUB4, "203.0.113.250", "198.51.100.7", "198.51.100.200", "198.51.100.201", PUB6)
    for name in ("srv", "cons", "gw"):
        blob = serialise(rows[name])
        check(not any(n in blob for n in needles), f"span {name}: the whole span row (span, resource, events) holds no planted public address")
        a = sa(rows[name])
        check(all(a.get(k) == "203.0.113.0/24" for k in TKEYS) and a.get("source_xff") == "203.0.113.0/24,198.51.100.0/24",
              f"span {name}: every key is the network ({ {k: a.get(k) for k in TKEYS[:3]} }, {a.get('source_xff')})")
    rs = {x["key"]: next(iter(x["value"].values())) for x in rows["srv"][0]["resource"]["attributes"]}
    check(rs.get("client.address") == "198.51.100.0/24", f"span srv: the resource attribute is shortened ({rs.get('client.address')})")
    evs = {x["key"]: next(iter(x["value"].values())) for x in rows["srv"][2]["events"][0]["attributes"]}
    check(evs == {"source.address": "198.51.100.0/24", "http.client_ip": "2001:db8:1::/48"}, f"span srv: the span event's attributes are shortened ({evs})")
    a = sa(rows["cli"])
    check(a.get("network.peer.address") == PUB4 and a.get("net.peer.ip") == PUB4,
          f"a CLIENT span keeps the address of the server it called (the destination) ({a.get('network.peer.address')})")
    rc = {x["key"]: next(iter(x["value"].values())) for x in rows["cli"][0]["resource"]["attributes"]}
    check(rc.get("client.address") == "198.51.100.0/24", "span cli: its resource attribute is shortened all the same")
    a = sa(rows["int"])
    check(a.get("client.address") == INT4 and a.get("source.address") == INT6, f"internal addresses stay whole on a server span ({a})")
    check(sa(rows["v6"]).get("client.address") == "2001:db8:1::/48", "an IPv6 address on a server span is its /48")
    r = run_collector(image, trace_config(relay, lambda g: g["context"] == "span"), reqs[:1], signal="traces")
    check("srv" in r and PUB4 in serialise(r["srv"]), "MUTATION the span statements removed: the planted address is written in full (so the checks above can fail)")
    r = run_collector(image, trace_config(relay, lambda g: g["context"] == "resource"), reqs[:1], signal="traces")
    check("srv" in r and "198.51.100.200" in serialise(r["srv"]), "MUTATION the resource statements removed: the planted address is written in full")


def store_coverage(label, relay):
    """Every pipeline of this mode that writes logs or traces to a store runs the processor that fits it."""
    bad = []
    for name, p in relay["service"]["pipelines"].items():
        if not (name.startswith("logs") or name.startswith("traces")):
            continue
        if all(e.split("/")[0] in ("count", "span_metrics", "spanmetrics", "debug") for e in p.get("exporters", [])):
            continue  # a counter or a connector, not a store
        want = APROC if name in ("logs/audit", "logs/gateway-audit") else (TPROC if name.startswith("traces") else PROC)
        if want not in p.get("processors", []):
            bad.append(f"{name} lacks {want} ({p.get('processors')})")
    check(not bad, f"{label}: every pipeline that writes logs or traces to a store runs its shortening processor ({bad})")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    seed = int(os.environ.get("SEED", random.SystemRandom().randrange(1 << 30)))
    print(f"seed {seed} (SEED={seed} repeats this run)")
    rng = random.Random(seed)
    relay, image = render(root)
    check(PROC in relay["processors"], f"the rendered config has {PROC}")
    pipes = relay["service"]["pipelines"]
    for name in ("logs", "logs/gateway"):
        procs = pipes[name]["processors"]
        check(PROC in procs and procs.index(PROC) == procs.index("transform") + 1,
              f"pipeline {name}: {PROC} runs right after transform, before anything that writes ({procs})")
    check(not any(PROC in p["processors"] for n, p in pipes.items() if "audit" in n),
          "the audit pipelines do not run the ordinary-log processor (their rule is the audit one)")
    check(not [n for n, p in pipes.items() if any(e.split("/")[0] == "debug" for e in p["exporters"]) and PROC not in p["processors"] and "logs" in n],
          "a log pipeline with a debug exporter runs the shortening before it")
    inputs = FIXED + random_inputs(rng)
    reqs, ids = build(inputs)
    rows = run_collector(image, collector_config(relay), reqs)
    check(len(rows) >= len(ids), f"every record came out ({len(rows)} of {len(ids) + 1})")

    def attrs(row):
        return {x["key"]: next(iter(x["value"].values())) for x in row[2].get("attributes", [])}

    bad = []
    for i, text in enumerate(inputs):
        kind, want = expected(text)
        for f in FIELDS:
            row = rows.get(f"f:{f}:{i}")
            got = attrs(row).get(f) if row else None
            if got is None or not judge(kind, want, got):
                bad.append(f"{f} {text[:50]!r} -> {str(got)[:60]!r}, wanted {kind} {str(want)[:50]}")
    check(not bad, f"the attribute fields: every one of {len(inputs) * len(FIELDS)} answers is the right one ({len(bad)} wrong): {bad[:6]}")

    badx = []
    for i, text in enumerate(inputs):
        kind, want = expected(text)
        row = rows.get(f"x:{i}")
        got = attrs(row).get("source_xff") if row else None
        parts = (got or "").split(",")
        if got is None or len(parts) != 3 or parts[0] != "203.0.113.0/24" or parts[2] != "198.51.100.0/24" or not judge(kind, want, parts[1]):
            badx.append(f"{text[:40]!r}: {str(got)[:100]!r}, wanted {kind} {str(want)[:50]}")
    check(not badx, f"source_xff, three entries: each entry shortened on its own ({len(badx)} wrong): {badx[:6]}")

    xl = attrs(rows["xlong"]).get("source_xff", "") if "xlong" in rows else ""
    xp = xl.split(",")
    check(len(xp) == 10 and xp[-1] == "203.0.113.0/24" and xp[8] == "::/0" and xp[0] == "198.51.100.0/24" and xp[7] == "198.51.100.0/24",
          f"source_xff with 14 entries: eight, one placeholder for the middle ones, the last (the peer) shortened on its own ({xl[:140]!r})")

    badt = []
    for i, text in enumerate(inputs):
        if text == "" or len(text) > 100:
            continue
        kind, want = expected(text)
        row = rows.get(f"t:{i}")
        body = next(iter(row[2]["body"].values())) if row else ""
        m = re.search(r"src\.addr=(\S*) extra=1", body)
        if not m:
            badt.append(f"{text[:40]!r}: line {body[:120]!r}")
            continue
        token = m.group(1)
        if re.match(r"(?i)::ffff:", text):
            ok = token in ("::/0", "0.0.0.0/0") or token == text or judge(kind, want, token)  # a mapped address in free text may take the placeholder (the safe side)
        elif kind == "internal":
            ok = token == text
        else:
            ok = judge(kind, want, token)
        if not ok:
            badt.append(f"{text[:40]!r} -> {token[:60]!r}, wanted {kind} {str(want)[:50]}")
    check(not badt, f"free text src.addr=<address>: each answer is the right one ({len(badt)} wrong): {badt}")

    fixture_part(image, relay)
    textkeys_part(root, image, relay)

    # no planted public address is in the whole output row, whichever way it was spelled
    leaks = []
    for i, text in enumerate(inputs):
        kind, want = expected(text)
        ip = clean(text)
        if kind != "net" or ip is None or len(text) > 100 or ip == want.network_address:
            continue
        for tid in [f"f:{f}:{i}" for f in FIELDS] + [f"x:{i}", f"t:{i}"]:
            row = rows.get(tid)
            if row and str(ip) in serialise(row):
                leaks.append((tid, str(ip)))
    check(not leaks, f"the whole row (attributes, body, resource, scope) holds no planted public address ({len(leaks)} found): {leaks[:4]}")

    # MUTATIONS: one per part; that part's statements removed, and the planted address is found in the output
    small, small_ids = build(["203.0.113.9"])
    mutants = [
        ("the attribute fields", lambda st: any(f'attributes["{f}"]' in st for f in FIELDS),
         lambda r: attrs(r["f:client.address:0"]).get("client.address") == "203.0.113.9"),
        ("source_xff", lambda st: "source_xff" in st or 'cache["x' in st,
         lambda r: "203.0.113.250" in attrs(r["x:0"]).get("source_xff", "")),
        ("free text", lambda st: "body.string" in st,
         lambda r: "src.addr=203.0.113.9 " in next(iter(r["t:0"][2]["body"].values()))),
    ]
    for name, drop, found in mutants:
        r = run_collector(image, collector_config(relay, drop), small)
        check(all(k in r for k in ("f:client.address:0", "x:0", "t:0")) and found(r),
              f"MUTATION {name}: its statements removed, the planted address is written in full (so the checks above can fail)")
    traces_part(image, relay)
    audit_part(root, image, relay)
    admin_fixture_part(root, image)
    store_coverage("daemonset mode", relay)
    child, _ = render(root, "-f", str(root / "tests/fixtures/collector-child-values.yaml"))
    store_coverage("child mode (deployment)", child)
    print(f"\n{len(FAILS)} failed")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
