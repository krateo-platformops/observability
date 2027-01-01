#!/usr/bin/env python3
"""The security logs of otel-collector-daemonset (config.securityLogs, docs/security-log-table.md), as rendered. No docker.

  1. Off: with the sources filled in and enabled false the text is, byte for byte, the text of the default values.
  2. On: the config gains its own pipelines, processors, exporters and reader, and logs/gateway one more exporter; every other part is the one it has without it.
     The DaemonSet differs only in the password's variable and the two checksums.
  3. The fields: both transforms keep a list of names, no row keeps its text before a statement names what may stay, and every condition list has one entry.
     The masks of an ordinary line, run here as written: no value behind a quote, an apostrophe, "=", ":" or a bracket stays. The list of groups with an escape is not read.
  4. The audit collector takes the gateway's rows with it, and keeps their queue in memory in every case: no file of theirs can stop it. The exporter behind the file reader
     repeats by itself without an end, the reader has no step with a timer, and with queue.onDisk both exporters have a file in a folder of their own.
  5. What is refused, each with the words of its error.
  6. The size of the config, with a room of 100,000 bytes below the chart's limit.
CONTROLS: a statement changed by hand is seen by the comparison of 2; masks that take quotes in pairs leave values; a pattern that takes the escape reads the list.

Run: python3 tests/security-log-collector-render.py [repo-root]     needs helm and PyYAML. Exit 0 = all passed."""
import copy
import json
import pathlib
import re
import subprocess
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
from collector_shapes import relays  # noqa: E402

FIXTURE = "tests/fixtures/security-logs-values.yaml"
KEY = "opentelemetry-collector.config.securityLogs"
LIMIT = 950_000
FAILS = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def helm(root, *args):
    return subprocess.run(["helm", "template", "t", str(root / "charts/otel-collector-daemonset"), "-n", "krateo-system", *args], capture_output=True, text=True)


def docs(root, *args):
    r = helm(root, *args)
    if r.returncode:
        raise SystemExit(f"helm template {args} failed: {r.stderr[-800:]}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def agent(ds):
    return next(c for n, c in relays(ds).items() if n.endswith("-agent"))


def without_ours(cfg):
    """The config less everything of the security logs."""
    c = copy.deepcopy(cfg)
    for part in ("receivers", "processors", "exporters", "connectors", "extensions"):
        for n in [n for n in c.get(part) or {} if "/security" in n]:
            del c[part][n]
        if part == "connectors" and not c.get(part):
            c.pop(part, None)
    pl = c["service"]["pipelines"]
    for n in [n for n in pl if n.startswith("logs/security-")]:
        del pl[n]
    pl["logs/gateway"]["exporters"] = [e for e in pl["logs/gateway"]["exporters"] if e != "forward/security-gateway"]
    c["service"]["extensions"] = [e for e in c["service"]["extensions"] if "/security" not in e]
    return c


def regex(text):
    """A pattern as it stands in a statement, for Python."""
    return re.sub(r"\\x\{([0-9A-Fa-f]{4})\}", lambda m: "\\u" + m.group(1), text.replace("\\\\", "\\"))


def masked(statements, text):
    """An ordinary line's text after the statements that change it."""
    for s in statements:
        m = re.fullmatch(r'replace_pattern\(cache\["text"\], "((?:[^"\\]|\\.)*)", "([^"]*)"\) where cache\["text"\] != nil', s)
        if m:
            text = re.sub(regex(m.group(1)), lambda _: m.group(2), text)
    return text


LINES = {  # text: what must not stay
    "Couldn't find user 'bob.smith' in realm": "bob", "Can't authenticate 'S3cretTyped'": "S3cret", 'Value "x"typedsecret" refused': "typedsecret", "No such user 'bob' of O'Brien": "Brien",
    "LDAP bind failed for uid=bob,ou=people": "bob", "Unknown user: bob": "bob", "No account [bob]": "bob", "No account (bob)": "bob", "No account \u201cbob\u201d": "bob", "No account `bob`": "bob",
    'Uncaught error for "a\nbob"': "bob", "see https://x.example/p?user bob@x.example from 203.0.113.8": "203.0.113.8", "mail to bob@x.example": "bob"}
PAIRS = [r'replace_pattern(cache["text"], "\\x22(?:[^\\x22\\x5c]|\\x5c.)*(?:\\x22|$)", "(value)") where cache["text"] != nil',
         r'replace_pattern(cache["text"], "\\x27[^\\x27]*(?:\\x27|$)", "(value)") where cache["text"] != nil']


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else HERE.parent).resolve()
    f = ["-f", str(root / FIXTURE)]
    env_only = json.dumps(yaml.safe_load((root / FIXTURE).read_text())["opentelemetry-collector"]["extraEnvs"][:2])
    off = helm(root, *f, "--set", f"{KEY}.enabled=false", "--set-json", f"opentelemetry-collector.extraEnvs={env_only}")
    plain = helm(root)
    check(plain.returncode == 0 and off.stdout == plain.stdout and "krateo_security" not in "".join(str(relays([d])) for d in yaml.safe_load_all(plain.stdout) if d),
          "1. off: the text is that of the default values, and no config names a security log")

    base, on = docs(root), docs(root, *f)
    b, c = agent(base), agent(on)
    check(without_ours(c) == without_ours(b) == b, "2. on: every other part of the config is the one it has without it")
    bad = copy.deepcopy(c)
    bad["processors"]["transform"]["log_statements"][0]["statements"].append("set(body, \"x\")")
    check(without_ours(bad) != b, "2. CONTROL: one more statement in another processor is seen")
    own = sorted(n for n in c["service"]["pipelines"] if n.startswith("logs/security-"))
    check(own == ["logs/security-files", "logs/security-gateway"], f"2. its pipelines: {own}")
    pods = lambda ds: next(d for d in ds if d["kind"] == "DaemonSet")
    x, y = copy.deepcopy(pods(base)), copy.deepcopy(pods(on))
    for d in (x, y):
        d["spec"]["template"]["metadata"].pop("annotations")
        for e in d["spec"]["template"]["spec"]["containers"][0]["env"][:]:
            if e["name"] == "CH_SECURITY_PASSWORD":
                check(e["valueFrom"]["secretKeyRef"]["optional"] is True, "2. a missing Secret of the security login does not hold the pod back")
                d["spec"]["template"]["spec"]["containers"][0]["env"].remove(e)
    check(x == y, "2. the DaemonSet differs only in the password's variable and the annotations")
    other = lambda ds: [d for d in ds if d["kind"] not in ("DaemonSet", "ConfigMap")]
    check(other(base) == other(on), "2. every other object is the same")
    for n in ("clickhouse/security", "clickhouse/security-files"):
        e = c["exporters"][n]
        check((e["username"], e["password"], e["database"], e["logs_table_name"], e["create_schema"]) == ("security_writer", "${env:CH_SECURITY_PASSWORD}", "krateo_security", "krateo_security_logs", False)
              and e["endpoint"] == b["exporters"]["clickhouse"]["endpoint"], f"2. {n}: its own login and table, the store of `clickhouse`")

    files, gw = (c["processors"][f"transform/security-{k}"]["log_statements"] for k in ("files", "gateway"))
    check(all(len(g.get("conditions") or [1]) == 1 for g in files + gw), "3. every list of conditions has one entry (a list is an OR)")
    check(any(s.startswith("keep_keys(attributes, [") for s in gw[0]["statements"]) and 'set(body, "")' in gw[0]["statements"], "3. the gateway's row keeps a list of names and no text")
    for g in files[1:3]:
        st = g["statements"]
        check([s.split("(")[0] for s in st[:5]] == ["set"] * 4 + ["keep_keys"] and st[2] == 'set(body, "text dropped")', f"3. {g['conditions'][0][-60:]}: the text and the fields go first")
    admin = next(s for s in gw[0]["statements"] if '"B") where' in s)
    check('ContainsValue(cache["groups"], "platform-admins")' in admin and '"/operators")' in admin and "Operators" not in admin, "3. the administrators' groups are compared in lower case")
    keycloak = next(g["statements"] for g in files if any("org.keycloak.events" in s for s in g["statements"]))
    left = [x for x, secret in LINES.items() if secret in masked(keycloak, x)]
    check(not left and masked(keycloak, "Plain words stay") == "Plain words stay", f"3. an ordinary line: {len(LINES)} texts lose the value they name ({left})")
    left = [x for x, secret in LINES.items() if secret in masked(PAIRS, x)]
    check(len(left) >= 5, f"3. CONTROL: with quotes masked in pairs {len(left)} of them keep it")
    read = re.compile(regex(re.search(r'IsMatch\(cache\["text"\], "(.*)"\)$', next(s for s in gw[0]["statements"] if "ParseJSON" in s)).group(1)))
    lists = {'["dev", "a b"]': True, "[]": True, '["a\\"b"]': True, '["\\u0050latform-admins"]': False, '["platform\\u002dadmins"]': False, '["dev"': False, "[1]": False}
    check({x: bool(read.search(x)) for x in lists} == lists, "3. a list of groups with an escape for a letter is not read, so the row is class A")
    wider = re.compile(read.pattern.replace("/bfnrt]", "/bfnrtu]"))
    check(bool(wider.search('["\\u0050latform-admins"]')) and "platform-admins" not in json.loads('["\\u0050latform-admins"]'.lower()), "3. CONTROL: a pattern that takes the escape reads the list, and the group is not found in it")
    check(any('delete_key(attributes, "mcp.session.id") where' in s and "^sha256:[0-9a-f]{16}$" in s for s in gw[0]["statements"]), "3. a session id that is not the fingerprint is deleted here too")
    sid = [s for g in files for s in g["statements"] if 'attributes["session.id"]' in s]
    check(len(sid) == 1 and sid[0].startswith('set(attributes["session.id"], Concat(["sha256:", Substring(SHA256('), f"3. authn's session id is written as its fingerprint only ({sid})")
    check('keep_keys(attributes, ["krateo.security.class"]) where attributes["krateo.security.source"] == nil' in sum((g["statements"] for g in files), []), "3. a line without a source keeps no attribute of its file")
    spaced = agent(docs(root, *f, "--set-json", f'{KEY}.adminGroups=[" Platform-Admins ", "/Operators"]'))["processors"]["transform/security-gateway"]
    check(spaced == c["processors"]["transform/security-gateway"], "3. a blank around a name in adminGroups makes no difference")
    reader = c["receivers"]["filelog/security"]
    leave = [o["expr"] for o in reader["operators"] if o["type"] == "filter"]
    check(len(leave) == 1 and ' and not (body contains "[org.keycloak.events]") and (' in leave[0], "3. excludeText does not reach a line of the logger for events")
    check([o["type"] for o in reader["operators"]] == ["container", "filter"], "4. the reader has no step that hands lines on from a timer")
    e = c["exporters"]["clickhouse/security-files"]
    check(e["retry_on_failure"]["enabled"] is True and e["retry_on_failure"]["max_elapsed_time"] == 0 and e["sending_queue"] == {"enabled": False}, "4. the exporter behind the reader repeats by itself, without an end")
    check(reader["include"] == ["/var/log/pods/ns-login_*/login/*.log", "/var/log/pods/ns-identity_*/identity/*.log"] and reader["start_at"] == "beginning" and reader["storage"] == "file_storage",
          "3. the reader takes only the listed containers, from the start of a file, and keeps its position")

    both = relays(docs(root, *f, "--set", "auditCollector.enabled=true", "--set", f"{KEY}.queue.onDisk=true"))
    a, n = both["t-audit"], next(v for k, v in both.items() if k.endswith("-agent"))
    check("logs/security-gateway" in a["service"]["pipelines"] and "logs/security-files" not in a["service"]["pipelines"] and "file_storage/security" not in str(a), "4. the audit collector: the gateway's rows, no file of the node")
    check(n["exporters"]["clickhouse/security"]["sending_queue"]["storage"] == "file_storage/security" and n["extensions"]["file_storage/security"]["directory"].startswith("/var/lib/otelcol/")
          and "file_storage/security" in n["service"]["extensions"] and n["extensions"]["file_storage/security"]["recreate"] is True, "4. the node agent: a queue file of its own in the folder it has")
    for name in ("clickhouse/security", "clickhouse/security-files"):
        e = n["exporters"][name]
        check(e["sending_queue"]["storage"] == "file_storage/security" and e["retry_on_failure"]["max_elapsed_time"] == 0 and e["sending_queue"]["batch"]["max_size"] < e["sending_queue"]["queue_size"] < n["extensions"]["file_storage/security"]["max_size"],
              f"4. queue.onDisk: {name} waits in a file, without an end")
    check(n["exporters"]["clickhouse/security"]["sending_queue"]["block_on_overflow"] is False, "4. queue.onDisk: the gateway's queue never blocks")
    for on_node in ("true", "false"):
        disk = relays(docs(root, *f, "--set", "auditCollector.enabled=true", "--set", "auditCollector.queue.disk.enabled=true", "--set", f"{KEY}.queue.onDisk={on_node}"))["t-audit"]
        plain_disk = relays(docs(root, "--set", "auditCollector.enabled=true", "--set", "auditCollector.queue.disk.enabled=true"))["t-audit"]
        ch = {k: v["sending_queue"].get("storage") for k, v in disk["exporters"].items() if k.startswith("clickhouse")}
        check(ch.pop("clickhouse/security") is None and set(ch.values()) == {"file_storage"} and disk["extensions"] == plain_disk["extensions"] and disk["exporters"]["clickhouse/security"]["sending_queue"]["queue_size"] == 3145728
              and disk["exporters"]["clickhouse/security"]["retry_on_failure"] == disk["exporters"]["clickhouse"]["retry_on_failure"], f"4. the audit collector's queue on disk (onDisk {on_node}): the security queue is in memory, the files are those without it")

    src = lambda *s: ["--set-json", f"{KEY}.sources={json.dumps(list(s))}"]
    gate, files_ = {"name": "gateway", "from": "gatewayAccessLog"}, {"name": "a", "from": "containerLog", "namespace": "n", "container": "c", "format": "authn"}
    for words, more in ((["sources is empty"], src()), (["is there twice"], src(gate, {**files_, "name": "gateway"})), (["each row has one source"], src(gate, {**gate, "name": "b"})),
                        (["adminGroups is empty"], ["--set-json", f"{KEY}.adminGroups=[]"]), (["excludeText works with format keycloak only"], src({**files_, "excludeText": ["x"]})), (["format must be"], src({k: v for k, v in files_.items() if k != "format"})),
                        (["needs namespace"], src({k: v for k, v in files_.items() if k != "namespace"})), (["takes only a name"], src({**gate, "container": "c"})),
                        (["container n/c is there twice"], src(files_, {**files_, "name": "b"})), (["CH_SECURITY_PASSWORD", "optional: true", "CH_PASSWORD"], ["--set-json", f"opentelemetry-collector.extraEnvs={env_only}"]),
                        (["forward-only"], [x for v in ("config.krateoGateway.forwardOnly=true", "config.krateoGateway.endpoint=a.b.svc:4317") for x in ("--set", f"opentelemetry-collector.{v}")]), (["no file reader"], ["--set", "opentelemetry-collector.presets.logsCollection.enabled=false"]),
                        (["additional propert"], ["--set", f"{KEY}.made=up"])):
        r = helm(root, *f, *more)
        check(r.returncode != 0 and all(w in r.stderr for w in words), f"5. refused: {words[0]} ({(r.stderr.strip().splitlines() or ['rendered'])[0][:160]})")
    r = helm(root, "-f", str(root / "tests/fixtures/collector-child-values.yaml"), "--set", f"{KEY}.enabled=true")
    check(r.returncode != 0 and "node agent" in r.stderr, "5. refused: child mode")

    size = lambda ds: max(len(d["data"]["relay"].encode()) for d in ds if d["kind"] == "ConfigMap" and "relay" in (d.get("data") or {}))
    s0, s1 = size(base), size(on)
    check(s1 < LIMIT - 100_000, f"6. the config has {s1} bytes, {s1 - s0} more than without it ({s0})")
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
