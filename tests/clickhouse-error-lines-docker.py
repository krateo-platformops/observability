#!/usr/bin/env python3
"""The error texts of ClickHouse are not stored with the pod logs (otel-collector-daemonset, config.scriptOutput.clickhouseErrorContainers; docs/configuration.md).

  1. Render: off by default, and then no statement of it; on, two groups in front of the others; what is refused. The patterns, run here over lines as ClickHouse writes them.
  2. The pinned ClickHouse, its log on the console at level information as the operator sets it: statements that fail over a table with made-up rows, over the native port and
     over HTTP. CONTROL: the planted words are in these lines.
  3. Those very lines as a log file, through the chart's `logs` pipeline in the pinned collector image: of an error the code is stored, and not its text;
     a line that is no error is stored byte for byte. CONTROLS: in a container that is not in the list, and without the rule, the lines stay as they are.
Run: python3 tests/clickhouse-error-lines-docker.py [repo-root] [--render-only]    Needs docker (not with --render-only), helm and PyYAML. Exit 0 = all passed."""
import importlib.util
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hack"))
sys.path.insert(0, str(HERE))
from collector_shapes import relays  # noqa: E402

KEY = "opentelemetry-collector.config.scriptOutput.clickhouseErrorContainers"
ON = ["--set-json", f'{KEY}=["clickhouse-server"]']
NOT_OURS, CUT = "text not stored, not a line of ClickHouse's log", "(text not stored)"
ROW, ASKED = "PLANTED-row", "PLANTED-asked"     # two planted words: one in the rows, one in the statements
HEAD = re.compile(r"\d{4}\.\d\d\.\d\d \d\d:\d\d:\d\d\.\d{6} \[ \d+ \] \{.*?\} <[A-Z][a-z]+> ")
T = "2027.01.31 18:00:00.123456 [ 7 ] {0a1b} "
# a line, and what is stored of it
LINES = [
    (f"{T}<Error> executeQuery: Code: 6. DB::Exception: Cannot parse string '{ROW}' as UInt64: while executing. (CANNOT_PARSE_TEXT) (from 127.0.0.1:1) (in query: SELECT toUInt64(Body) FROM a WHERE b = '{ASKED}')", f"{T}<Error> executeQuery: Code: 6. DB::Exception: {CUT}"),
    (f"{T.replace('0a1b', '')}<Error> TCPHandler: Code: 6. DB::Exception: Cannot parse string '{ROW}' as UInt64, Stack trace (when copying this message, always include the lines below):\n  {ROW}", f"{T.replace('0a1b', '')}<Error> TCPHandler: Code: 6. DB::Exception: {CUT}"),
    (f"{T}<Error> void f(): Poco::Exception. Code: 1000, e.code() = 1, {ROW}", f"{T}<Error> void f(): Poco::Exception: {CUT}"),
    (f"{T}<Error> void f(): std::exception. Code: 1001, type: x, e.what() = {ROW}", f"{T}<Error> void f(): std::exception: {CUT}"),
    (f"{T}<Fatal> BaseDaemon: (version 26.10.3.7) (from thread 7) (query_id: 0a1b) (query: SELECT '{ASKED}') Received signal 6", f"{T}<Fatal> BaseDaemon: {CUT}"),
    (f"{T}<Fatal> BaseDaemon: Changed settings: max_threads = 2, filter = 'Body = \\'{ASKED}\\''", f"{T}<Fatal> BaseDaemon: {CUT}"),
    (f"{T}<Fatal> : Logical error: 'Bad cast of {ROW}'.", f"{T}<Fatal> : {CUT}"),
    (f"{T}<Fatal> BaseDaemon: what(): {ROW}", f"{T}<Fatal> BaseDaemon: {CUT}"),
    (f"{T}<Error> executeQuery: Code: 210. DB::NetException: I/O error: Broken pipe, while writing to socket. (NETWORK_ERROR) (from 127.0.0.1:1) (in query: SELECT Body FROM a WHERE b = '{ASKED}')", f"{T}<Error> executeQuery: Code: 210. DB::NetException: {CUT}"),
    (f"{T}<Error> DynamicQueryHandler: Code: 74. DB::ErrnoException: Cannot read {ROW}: errno: 5", f"{T}<Error> DynamicQueryHandler: Code: 74. DB::ErrnoException: {CUT}"),
    (f"{T}<Error> x: failed for '{ROW}': Code: 6. DB::Exception: y", f"{T}<Error> x: {CUT}"),
    (f"{T}<Warning> x: slow (in query: SELECT '{ASKED}')", f"{T}<Warning> x: slow (in query: {CUT}"),
    (f"{T}<Warning> x: Code: 210. DB::NetException: {ROW}", f"{T}<Warning> x: Code: 210. DB::NetException: {CUT}"),
    (f"{T}<Warning> x: the disk is nearly full: 5%", f"{T}<Warning> x: the disk is nearly full: 5%"),
    (f"{T}<Information> executeQuery: Read 3 rows, 30.00 B in 0.001 sec.", f"{T}<Information> executeQuery: Read 3 rows, 30.00 B in 0.001 sec."),
    (f"{T}<Information> x: one\n  {ROW}", f"{T}<Information> x: one\n{CUT}"),
    (f"0. DB::Exception::Exception({ROW}) @ 0x01", NOT_OURS), (f"{ROW} the rest of a long line", NOT_OURS), (json.dumps({"level": "Error", "message": ROW}), NOT_OURS),
]
FAILS = []


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)
    return bool(ok)


def helm(root, *args):
    return subprocess.run(["helm", "template", "t", str(root / "charts/otel-collector-daemonset"), "-n", "krateo-system", *args], capture_output=True, text=True)


def relay_of(root, *args):
    r = helm(root, *args)
    if r.returncode:
        raise SystemExit(f"helm template {args} failed: {r.stderr[-800:]}")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return next(c for c in relays(docs).values() if "filelog" in c["receivers"])


def ours(block):
    return any("clickhouse-server" in c and "krateo.not_stored" in c for c in block.get("conditions") or [])


def stored(groups, text):
    """A text after the rendered groups: the one condition that looks at it, and the statements that change it."""
    un = lambda s: s.replace("\\\\", "\\").replace('\\"', '"')
    for g in groups:
        m = re.search(r'(not )?IsMatch\((?:log\.)?body\.string, "((?:[^"\\]|\\.)*)"\)', " ".join(g["conditions"][0].split()))
        if bool(re.search(un(m.group(2)), text)) == bool(m.group(1)):
            continue
        for s in g["statements"]:
            m = re.fullmatch(r'set\((?:log\.)?body, "(.*)"\)', s)
            if m:
                return m.group(1)     # the row has its mark now, and the second group leaves it out
            m = re.fullmatch(r'replace_pattern\((?:log\.)?body\.string, "((?:[^"\\]|\\.)*)", "((?:[^"\\]|\\.)*)"\)', s)
            if m:
                text = re.sub(un(m.group(1)), m.group(2).replace("$$1", r"\g<1>"), text)
    return text


def rendered(root):
    off, on = (relay_of(root, *a)["processors"]["transform"]["log_statements"] for a in ((), ON))
    mine = [g for g in on if ours(g)]
    check(not [g for g in off if ours(g)] and len(mine) == 2 and [g for g in on if not ours(g)] == off, f"1. off by default; on: two groups more, and the others as before ({len(mine)})")
    for line, want in LINES:
        got = stored(mine, line)
        check(got == want and ROW not in got and ASKED not in got, f"1. {line[len(T):][:70]!r}: {got[-90:]!r}")
    for what, value in (("a pattern", '["a|.*"]'), ("null", "null"), ("a text", '"clickhouse-server"')):
        r = helm(root, "--set-json", f"{KEY}={value}")
        check(r.returncode != 0 and "clickhouseErrorContainers" in r.stderr, f"1. {what}: refused")


def server_lines(image):
    """The console lines of the pinned ClickHouse for statements that fail. -> its lines"""
    name = "ch-errors-" + uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory() as tmp:
        os.chmod(tmp, 0o755)
        conf = pathlib.Path(tmp) / "log.yaml"
        conf.write_text(yaml.safe_dump({"logger": {"console": True, "level": "information"}}))
        conf.chmod(0o644)
        try:
            subprocess.run(["docker", "run", "-d", "--name", name, "-p", "127.0.0.1::8123", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", "-v", f"{conf}:/etc/clickhouse-server/config.d/99-log.yaml:ro", image], check=True, capture_output=True)
            ask = lambda sql, *o: subprocess.run(["docker", "exec", name, "clickhouse-client", *o, "-q", sql], capture_output=True, text=True)
            for _ in range(120):
                if ask("SELECT 1").stdout.strip() == "1":
                    break
                time.sleep(1)
            port = subprocess.run(["docker", "port", name, "8123/tcp"], check=True, capture_output=True, text=True).stdout.split()[0].rsplit(":", 1)[1]

            def http(sql, **settings):
                try:
                    return urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/?" + urllib.parse.urlencode(settings), data=sql.encode()), timeout=60).status
                except urllib.error.HTTPError as e:
                    return e.code
            half = ROW[:4], ROW[4:]     # the statements that plant a row do not hold it
            for s in ("CREATE DATABASE krateo_security", "CREATE TABLE krateo_security.krateo_security_logs (n UInt8, Body String) ENGINE = MergeTree ORDER BY n",
                      f"INSERT INTO krateo_security.krateo_security_logs SELECT 1, concat('{half[0]}', '{half[1]}')",
                      f"INSERT INTO krateo_security.krateo_security_logs SELECT 2, concat('{half[0]}', '{half[1]}', '\\n  second line ', '{half[0]}', '{half[1]}')",
                      f"INSERT INTO krateo_security.krateo_security_logs SELECT 3, concat(repeat('z', 150000), '{half[0]}', '{half[1]}')"):
                r = ask(s)
                check(r.returncode == 0, f"2. (set-up) {s[:60]} {r.stderr[:200]}")
            failed = []
            for n in (1, 2, 3):
                for e in ("toUInt64(Body)", "CAST(Body AS Enum8('a' = 1))", "toDateTime(Body)", "JSONExtractInt(Body, n) + toUUID(Body)"):
                    sql = f"SELECT {e} FROM krateo_security.krateo_security_logs WHERE n = {n} AND Body != '{ASKED}'"
                    failed += [ask(sql).returncode != 0, http(sql) != 200]
            failed += [ask(f"SELECT count() FROM krateo_security.krateo_security_logs WHERE Body = = '{ASKED}'").returncode != 0, http("SELECT toUInt64(Body) FROM krateo_security.krateo_security_logs", filter=f"Body != '{ASKED}'") != 200]
            check(all(failed), f"2. each of the {len(failed)} statements fails ({failed.count(False)} did not)")
            ask("SELECT count() FROM krateo_security.krateo_security_logs")
            # a client that ends a large answer in the middle of it: another class of error
            sql = f"SELECT Body, repeat('y', 1000) FROM krateo_security.krateo_security_logs, numbers(3000000) AS many WHERE n = 1 AND Body != '{ASKED}'".encode()
            with socket.create_connection(("127.0.0.1", int(port)), timeout=60) as s:
                s.sendall(b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n" % len(sql) + sql)
                head = s.recv(4096)
                check(head.startswith(b"HTTP/1.1 200"), f"2. (set-up) a large answer has begun, and its reader goes away ({head[:40]!r})")
            time.sleep(8)
            r = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            return [x for x in (r.stdout + r.stderr).split("\n") if x]
        finally:
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def piped(root):
    def load(name):
        spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    import docker_guard  # noqa: F401  (every docker call has a time limit and says where it stopped)
    so, B = load("script-output-docker"), load("billing-views-docker")
    lines = server_lines(B.IMAGE)
    bare = [x for x in lines if ROW in x and "krateo_security" not in x and HEAD.match(x)]
    check(any(ROW in x and "executeQuery: Code:" in x for x in lines) and bare, f"2. CONTROL: the planted words are in the lines, in {len(bare)} of the short form ({(bare or [''])[0][:160]!r})")
    print(f"     measured: lines of a broken connection: {[x[:230] for x in lines if 'NetException' in x][:2]}")
    _, image = so.gw.daemonset(root)
    todo = [(c, so.folder("krateo-system", f"db-{i}", c, 300 + i), "stderr", lines) for i, c in enumerate(("clickhouse-server", "app"))]
    out = {}
    for what, args in (("on", ON), ("off", [])):
        relay = relay_of(root, *args)
        got, raw, log = so.run(image, so.agent_config(relay, relay["processors"]["transform"]), todo, so.PATH)
        bad = [x for x in log.splitlines() if "\terror\t" in x]
        check(not bad and "?" not in got, f"3. {what}: the collector ran the chart's pipeline without an error {bad[:1]}")
        out[what] = {c: so.gw.bodies(got.get(c)) for c in ("clickhouse-server", "app")}
    db, app, before = out["on"]["clickhouse-server"], out["on"]["app"], out["off"]["clickhouse-server"]
    left = [x for x in db if "PLANTED" in x]
    check(db and not left, f"3. no planted word is stored ({len(db)} rows, {len(left)} with a made-up word: {left[:1]})")
    check(len(db) == len(app) and app == before and any(ROW in x for x in app) and any(ASKED in x for x in app), f"3. CONTROLS: in a container that is not in the list, and without the rule, the lines stay as they are, in as many rows ({len(db)}, {len(app)}, {len(before)})")
    plain = [(a, b) for a, b in zip(app, db) if HEAD.match(a) and "xception" not in a and "\n" not in a and "query: " not in a and not re.search("<(Error|Critical|Fatal)>", a)]
    check(len(plain) > 10 and all(a == b for a, b in plain), f"3. {len(plain)} lines that are no error are stored byte for byte")
    codes = lambda rows: sorted(re.findall(r"> [^ ]+: (Code: \d+)\. DB::[A-Za-z]*Exception", "\n".join(rows)))
    check(codes(db) and codes(db) == codes(app), f"3. each error keeps its code ({len(codes(db))}, {sorted(set(codes(db)))})")


def main():
    args = [a for a in sys.argv[1:] if a != "--render-only"]
    root = pathlib.Path(args[0] if args else HERE.parent).resolve()
    rendered(root)
    if "--render-only" not in sys.argv:
        piped(root)
    print(f"\n{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
