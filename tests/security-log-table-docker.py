#!/usr/bin/env python3
"""The table for security logs (values securityLogs, docs/security-log-table.md), made by the schema applier, on the pinned ClickHouse, with this
checkout's rendered users and schema.

What it holds:
  1. Render: off by default, and then no step, no database and no table of it, while the three logins and their Secrets exist (so that switching it on
     changes nothing of the ClickHouseCluster); on, its steps in order and nothing but CREATE, the view's ALTER and one SELECT that warns; what is
     refused: no source, a name twice, a source recognised in two ways, half a container, class B kept longer than the rest, no schema applier.
  2. A real server (the render's users and schema, run by the Job's own script):
       - class and source are computed from the row's attributes: only the exact text B is class B, and the writer cannot set either column;
       - rights: the writer writes and cannot read, the reader reads and cannot write, the check's login reads two columns and no text, and NO other
         login of the chart reads the table (each one is tried);
       - expiry: class B goes after its own period and class A stays until its own; a part holds one class. CONTROL: with one period for both, B stays;
       - the check: one row per expected source, also for one that never wrote; the compared hour, the texts left out, the newest row.
         CONTROLS: with an inner join the silent source has no row; without the excluded text the count is higher. The definer works with the rights it has
         in the chart, column by column: another ClickHouse version that asks for more turns this red;
       - what a question with a time range reads through the two narrow views: a small part of the table. CONTROL: a view of the same answers without the
         condition (v_otel_rows as it was before 0.1.143), or with one computed column, reads all of it;
       - what the setting of v_otel_rows costs over one hour of otel_logs with SECURITY_LOG_ROWS rows (1000000), printed;
       - a second run issues no DDL; another source changes the view in place; another expiry changes nothing and says so in one WARN line;
       - switched off again: the table and its rows stay, and the run issues no DDL.
SECURITY_LOG_REPLICATED=1 makes `default` a Replicated database first, as in a cluster.
Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/security-log-table-docker.py [repo-root]     (--render-only: step 1 only, no docker)
Exit 0 = every check passed, 1 = at least one did not."""
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/krateo-observability"
DOC = "docs/security-log-table.md"
TABLE = "krateo_security.krateo_security_logs"
VIEW = "krateo_security.rv_security_log_check"
CHECK = "default.security_log_check"
USERS = ("security_writer", "security_reader", "security_check")
QUIET = "it's a \\ quiet line"   # a quote and a backslash: both must reach the server as they are
SOURCES = [
    {"name": "gateway", "maxSilenceMinutes": 1560, "otelLogs": {"scopeNames": ["request", "agentgateway.access"]}},
    {"name": "sign-in", "maxSilenceMinutes": 4440, "otelLogs": {"namespace": "ns-a", "container": "login", "excludeText": [QUIET]}},
    {"name": "silent", "maxSilenceMinutes": 0},
]
SETTING = " SETTINGS optimize_functions_to_subcolumns = 0"
EVERY = 10   # securityLogs.checkSeconds in the server part (the smallest the schema takes)

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def load(root, name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), str(root / "tests" / f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Values:
    """A values file that exists while the block runs."""
    def __init__(self, sources=None, enabled=True, retention=None, **more):
        self.v = {"securityLogs": {"enabled": enabled, "checkSeconds": EVERY, "sources": SOURCES if sources is None else sources},
                  "global": {"clickhouseDefaultUser": {"closed": False}, "otelRetention": retention or {}},
                  "auditPage": {"enabled": False}, **more}   # its switch to the table is DDL that comes when its checks agree, not when this test expects it

    def __enter__(self):
        fd, self.path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(self.v, f)
        return self.path

    def __exit__(self, *_):
        os.unlink(self.path)


def render(B, root, **kw):
    with Values(**kw) as f:
        return B.render(root, "-f", f)


def refused(root, words, **kw):
    """helm template must fail with an error that holds every word."""
    with Values(**kw) as f:
        r = subprocess.run(["helm", "template", "krateo-observability", str(root / CHART), "-n", "krateo-system", "-f", f], capture_output=True, text=True)
    return r.returncode != 0 and all(w in r.stderr for w in words), (r.stderr.strip().splitlines() or ["rendered"])[-1][:240]


def security_steps(B, cm):
    out = []
    for s in B.steps_of(cm):
        if "krateo_security" in s["query"] or "security_log_check" in s["query"]:
            out.append((re.sub(r"^\d+-", "", s["name"]), s["query"].strip(), s["guard"], f"{s['name']}.warn" in cm["data"]))
    return out


# --- 1: the render ---------------------------------------------------------------------------------------------------

def check_render(B, root):
    off, on = render(B, root, enabled=False), render(B, root)
    by = lambda docs, kind: next(x for x in docs if x["kind"] == kind)
    check(security_steps(B, B.schema_cm(B.render(root))) == [] and security_steps(B, B.schema_cm(off)) == [], "with the default values, and with enabled false, no step of it is rendered")
    check(by(on, "ClickHouseCluster") == by(off, "ClickHouseCluster"), "switching it on changes nothing of the ClickHouseCluster (so nothing restarts)")
    secrets = {x["metadata"]["name"] for x in off if x["kind"] == "Secret"}
    want = {f"clickhouse-{u.replace('_', '-')}-credentials" for u in USERS}
    check(want <= secrets, f"the three logins' Secrets exist while it is off ({sorted(want - secrets)} missing)")
    st = security_steps(B, B.schema_cm(on))
    names = [s[0] for s in st]
    v = "view-rv_security_log_check"
    check(names == ["database-krateo_security", "table-krateo_security_logs", "expiry-krateo_security_logs", "table-security_log_check", "view-v_security_rows", "view-v_otel_rows", f"{v}-create", f"{v}-modify-query",
                    f"{v}-modify-refresh", f"{v}-comment"], f"the steps, in this order ({names})")
    allowed = re.compile(r"CREATE (DATABASE|TABLE|MATERIALIZED VIEW) IF NOT EXISTS |CREATE OR REPLACE VIEW krateo_security\.v_(security|otel)_rows |ALTER TABLE krateo_security\.rv_security_log_check MODIFY (QUERY|REFRESH|COMMENT)[ \n]")
    check(all((q.startswith("SELECT ") if warn else allowed.match(q)) for _, q, _, warn in st) and [n_ for n_, _, _, w in st if w] == ["expiry-krateo_security_logs"],
          "they create, replace the two narrow views, change the check view in place, and one step only warns: none alters or drops the table")
    check(all(g.startswith("SELECT ") for _, _, g, _ in st), "every step has a guard that is a SELECT")
    spec = importlib.util.spec_from_file_location("security_log_reads_docker", root / "tests/security-log-reads-docker.py")
    with_reads = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(with_reads)
    every = B.plain_views(B.schema_cm(render(B, root, auditPage={"enabled": True}))) | B.plain_views(B.schema_cm(with_reads.render(root)))   # with the record of reads on, two more
    check(every == set(B.PLAIN_VIEWS), f"every plain view of the schema is one whose reads a test looks at (PLAIN_VIEWS in tests/billing-views-docker.py): {sorted(every ^ set(B.PLAIN_VIEWS)) or 'all'}")
    other = lambda docs: [(re.sub(r"^\d+-", "", s["name"]), s["guard"], s["query"]) for s in B.steps_of(B.schema_cm(docs)) if "security" not in s["query"]]
    check(other(on) == other(off), "every other statement of the schema is the same with it and without it")
    for words, kw in (
            (["securityLogs.sources is empty"], {"sources": []}),
            (["is there twice"], {"sources": [SOURCES[2], SOURCES[2]]}),
            (["not both"], {"sources": [{"name": "x", "maxSilenceMinutes": 1, "otelLogs": {"scopeNames": ["a"], "namespace": "ns-a", "container": "login"}}]}),
            (["needs both namespace and container"], {"sources": [{"name": "x", "maxSilenceMinutes": 1, "otelLogs": {"namespace": "ns-a"}}]}),
            (["excludeText needs"], {"sources": [{"name": "x", "maxSilenceMinutes": 1, "otelLogs": {"excludeText": ["a"]}}]}),
            (["sources", "name"], {"sources": [{"name": "a' OR 1", "maxSilenceMinutes": 1}]}),
            (["ordinary rows must not be kept longer"], {"retention": {"securityLogDays": 100, "securityLogOrdinaryDays": 101}}),
            (["schemaApplier.enabled"], {"schemaApplier": {"enabled": False}})):
        ok, msg = refused(root, words, **kw)
        check(ok, f"refused, and it says why ({' '.join(words)}): {msg}")
    ok, _ = refused(root, [""], retention={"securityLogDays": 100, "securityLogOrdinaryDays": 100})
    check(not ok, "(control) the same period for both is accepted")
    doc = (root / DOC).read_text() if (root / DOC).exists() else ""
    check(all(w in doc for w in (TABLE, CHECK, VIEW, *USERS, "securityLogDays", "securityLogOrdinaryDays", "krateo.security.source", "krateo.security.class")),
          f"{DOC} names the objects, the logins, the values and the two attributes")
    return on


# --- 2: the server ---------------------------------------------------------------------------------------------------

def wait_until(fn, limit, step=2):
    t0 = time.time()
    while time.time() - t0 < limit:
        if fn():
            return round(time.time() - t0)
        time.sleep(step)
    return None


def put(srv, table, rows, user):
    """rows: (seconds ago, body, row's own fields). The server's clock gives the time."""
    now = float(srv.s("SELECT toUnixTimestamp64Milli(now64(3)) / 1000"))
    lines = [json.dumps({"Timestamp": f"{now - ago:.9f}", "Body": body, **more}) for ago, body, more in rows]
    return srv.cli(f"INSERT INTO {table} FORMAT JSONEachRow", user, "\n".join(lines) + "\n")


def sec(source, cls=None):
    return {"LogAttributes": {"krateo.security.source": source, **({} if cls is None else {"krateo.security.class": cls})}}


def ddl_since(srv, t):
    srv.s("SYSTEM FLUSH LOGS")
    return srv.s(f"SELECT count() FROM system.query_log WHERE user IN ('chart_ddl', 'page_ddl') AND type = 'QueryFinish' "
                 f"AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') AND event_time_microseconds >= toDateTime64('{t}', 6)")


def apply(srv, cm):
    srv.load_schema(cm)
    t = srv.s("SELECT toString(now64(6))")
    rc, log = srv.apply()
    return rc, log, ddl_since(srv, t)


def newest(srv):
    """The newest run of the check: {source: (allowed silence, seconds since the newest row or -1, rows here, rows in otel_logs)}."""
    out = srv.s(f"SELECT source, max_silence_seconds, if(toUnixTimestamp(last_row) = 0, -1, dateDiff('second', last_row, checked_at)), rows_security, rows_otel_logs "
                f"FROM {CHECK} WHERE checked_at = (SELECT max(checked_at) FROM {CHECK}) FORMAT TSV")
    return {l.split("\t")[0]: tuple(int(x) for x in l.split("\t")[1:]) for l in out.splitlines() if l.count("\t") == 4}


def classes(srv):
    for cls, want in ((None, "A"), ("", "A"), ("A", "A"), ("b", "A"), ("B ", "A"), ("B", "B")):
        ok, out = put(srv, TABLE, [(5, "class-test", sec("class-test", cls))], "security_writer")
        got = srv.s(f"SELECT Class, Source FROM {TABLE} WHERE Body = 'class-test' ORDER BY Class FORMAT TSV", "security_reader")
        check(ok and got == f"{want}\tclass-test", f"attribute krateo.security.class {cls!r}: class {want} ({out or got!r})")
        srv.s(f"TRUNCATE TABLE {TABLE}")
    ok, out = put(srv, TABLE, [(5, "no source", {})], "security_writer")
    check(ok and srv.s(f"SELECT Class, Source = '' FROM {TABLE} FORMAT TSV", "security_reader") == "A\t1", "a row without either attribute is stored, class A, without a source")
    for col in ("Class", "Source"):
        ok, out = srv.cli(f"INSERT INTO {TABLE} (Timestamp, {col}) VALUES (now(), 'B')", "security_writer")
        check(not ok and out == "44", f"the writer cannot set the column {col} itself ({out})")
    srv.s(f"TRUNCATE TABLE {TABLE}")


def rights(srv, users):
    put(srv, TABLE, [(5, "a text", sec("gateway"))], "security_writer")
    no = lambda r: r[0] is False and r[1] in ("497", "164")
    r = srv.cli(f"SELECT Body FROM {TABLE}", "security_reader")
    check(r == (True, "a text"), f"security_reader reads the table ({r})")
    for user, sql in (("security_writer", f"SELECT count() FROM {TABLE}"), ("security_writer", f"SELECT Timestamp FROM {TABLE}"), ("security_writer", f"ALTER TABLE {TABLE} DELETE WHERE 1"),
                      ("security_writer", "SELECT count() FROM default.otel_logs"),
                      ("security_reader", f"INSERT INTO {TABLE} (Timestamp) VALUES (now())"), ("security_reader", f"TRUNCATE TABLE {TABLE}"), ("security_reader", "SELECT count() FROM default.otel_logs"),
                      ("security_check", "SELECT LogAttributes FROM default.otel_logs"), ("security_check", f"SELECT Body FROM {TABLE}"), ("security_check", f"SELECT LogAttributes FROM {TABLE}"), ("security_check", f"INSERT INTO {TABLE} (Timestamp) VALUES (now())"),
                      ("chart_ddl", "SELECT LogAttributes FROM default.otel_logs"), ("chart_ddl", f"SELECT Body FROM {TABLE}"), ("chart_ddl", f"INSERT INTO {TABLE} (Timestamp) VALUES (now())"), ("chart_ddl", f"DROP TABLE {TABLE}"),
                      ("chart_ddl", f"ALTER TABLE {TABLE} MODIFY TTL toDateTime(Timestamp) + toIntervalDay(1)")):
        r = srv.cli(sql, user)
        check(no(r), f"{user}: refused ({r[1]}): {sql[:90]}")
    r = srv.cli(f"SELECT count(), max(Timestamp) > 0 FROM {TABLE} WHERE Source = 'gateway'", "security_check")
    check(r[0], f"(control) security_check reads the two columns it counts by ({r[1]})")
    # every login of the chart, one by one: only these may read a text of the table
    may = {"default", "security_reader", "backup"}
    can = {u for u in srv.pws if srv.cli(f"SELECT Body FROM {TABLE} LIMIT 1", u)[0]}
    check(set(users) - {"exec_reader"} <= set(srv.pws) and can == may, f"of {len(srv.pws)} logins only {sorted(may)} read a text of the table ({sorted(can)})")
    p = subprocess.run(["docker", "exec", srv.name, "clickhouse-client", "--user", "exec_reader", "-q", f"SELECT Body FROM {TABLE}"], capture_output=True, text=True)
    check(p.returncode != 0 and "Code: 497" in p.stderr, "exec_reader, the login without a password inside the pod, does not read it")
    check(srv.cli(f"SELECT count() FROM {CHECK}", "app")[0] and srv.cli(f"SELECT count() FROM {CHECK}", "hyperdx")[0], "app and hyperdx read the check table")
    srv.s(f"TRUNCATE TABLE {TABLE}")


def expiry(srv, cm):
    create = next(s["query"] for s in B_steps(cm) if s["name"].endswith("-table-krateo_security_logs"))
    days = "if(Class = 'B', 180, 732)"
    check(create.count(days) == 1, f"the table's expiry is {days} days with the default values")
    ctl = create.replace(TABLE, "krateo_security.control").replace(days, "732")
    check(srv.cli(ctl)[0], "(control) the same table with one period for both classes")
    d = 86400
    rows = [(400 * d, "A 400", sec("x")), (400 * d, "B 400", sec("x", "B")), (800 * d, "A 800", sec("x")), (170 * d, "B 170", sec("x", "B")), (190 * d, "B 190", sec("x", "B"))]
    for t in (TABLE, "krateo_security.control"):
        srv.s(f"SYSTEM STOP TTL MERGES {t}")
        ok, out = put(srv, t, rows, "default")
        check(ok and srv.s(f"SELECT count() FROM {t}") == "5", f"{t}: five rows of 170 to 800 days ago are planted {out}")
    one = srv.s("SELECT max(c) FROM (SELECT _part, uniqExact(Class) AS c FROM krateo_security.krateo_security_logs GROUP BY _part)")
    check(one == "1", "a part holds rows of one class")
    left = {}
    for t, want in ((TABLE, "A 400,B 170"), ("krateo_security.control", "A 400,B 170,B 190,B 400")):
        srv.s(f"SYSTEM START TTL MERGES {t}")
        read = lambda: srv.s(f"SELECT arrayStringConcat(arraySort(groupArray(Body)), ',') FROM {t}")

        def done():
            srv.s(f"OPTIMIZE TABLE {t} FINAL")
            return read() == want
        wait_until(done, 90, 3)
        left[t] = read()
        check(left[t] == want, f"{t}: after the expiry ran, left are {want} (got {left[t]})")
    srv.s("DROP TABLE krateo_security.control SYNC")
    srv.s(f"TRUNCATE TABLE {TABLE}")


def the_check(srv, cm):
    """The compared hour is 70 to 10 minutes ago. Plant, in both tables, rows inside it, newer and older."""
    m = 60
    here = [(30 * m, "g1", sec("gateway", "B")), (31 * m, "g2", sec("gateway")), (2 * m, "g new", sec("gateway")), (90 * m, "g old", sec("gateway")),
            (40 * m, "s1", sec("sign-in")), (41 * m, "other", sec("not-expected"))]
    pod = {"ResourceAttributes": {"k8s.namespace.name": "ns-a", "k8s.container.name": "login"}}
    there = [(30 * m, "g1", {"ScopeName": "request"}), (31 * m, "g2", {"ScopeName": "agentgateway.access"}), (32 * m, "g3", {"ScopeName": "request"}),
             (2 * m, "g new", {"ScopeName": "request"}), (90 * m, "g old", {"ScopeName": "request"}),
             (40 * m, "s1", pod), (41 * m, f"x {QUIET} y", pod), (42 * m, "it is a quiet line", pod),
             (43 * m, "another container", {"ResourceAttributes": {"k8s.namespace.name": "ns-a", "k8s.container.name": "side"}})]
    a, b = put(srv, TABLE, here, "security_writer"), put(srv, "default.otel_logs", there, "otel_writer")
    if not check(a[0] and b[0], f"rows are planted in both tables {a[1]} {b[1]}"):
        return
    # checked_at counts whole seconds. A refresh that began before the rows were there may carry the second in which they arrived, and one asked for in the same
    # second would be a second answer with the same time. So the next one starts in a later second: the newest answer has then seen every row.
    planted = srv.s("SELECT toUnixTimestamp(now())")
    wait_until(lambda: int(srv.s("SELECT toUnixTimestamp(now())")) > int(planted), 10, 0.3)
    ran = srv.cli(f"SYSTEM REFRESH VIEW {VIEW}")[0] and subprocess.run(["docker", "exec", srv.name, "clickhouse-client", "-q", f"SYSTEM WAIT VIEW {VIEW}"], capture_output=True, text=True)
    check(ran and ran.returncode == 0, "the check refreshes with the rights its definer has in the chart" + ("" if not ran or ran.returncode == 0 else ": " + " ".join(ran.stderr.split())[:500]))
    got = wait_until(lambda: int(srv.s(f"SELECT toUnixTimestamp(max(checked_at)) FROM {CHECK}")) > int(planted), 4 * EVERY + 20)
    r = newest(srv)
    check(got is not None and sorted(r) == ["gateway", "sign-in", "silent"], f"the check has one row per expected source, also for the one that never wrote, and none for another ({r})")
    g, s, q = (r.get(k, (0, 0, 0, 0)) for k in ("gateway", "sign-in", "silent"))
    check(g[2:] == (2, 3), f"gateway: 2 rows of the compared hour here, 3 in otel_logs: the missing one shows ({g})")
    check(g[0] == 1560 * 60 and 110 <= g[1] <= 110 + 8 * EVERY + 120, f"gateway: the newest row is the one of two minutes ago, not only of the compared hour ({g[1]} s)")
    check(s[2:] == (1, 2), f"sign-in: 1 here, 2 in otel_logs: the excluded text is left out, a similar one is not ({s})")
    check(q == (0, -1, 0, 0), f"silent: no row at all, and it is in the result with zeros ({q})")
    body = next(x["query"] for x in B_steps(cm) if x["name"].endswith("rv_security_log_check-modify-query")).split("MODIFY QUERY\n", 1)[1]
    names = lambda sql: sorted(srv.s(f"SELECT source FROM ({sql})").splitlines())
    check(names(body) == ["gateway", "sign-in", "silent"] and "silent" not in names(body.replace("LEFT JOIN", "INNER JOIN")), "(control) with an inner join the silent source has no row")
    text = otel_select(cm)
    bare = re.sub(r" AND position\(Body, '(?:[^'\\]|\\.)*'\) = 0", "", text)
    count = lambda sql: srv.s(f"SELECT countIf(name = 'sign-in') FROM ({sql})")
    check(bare != text and (count(text), count(bare)) == ("2", "3"), f"(control) without the excluded text sign-in counts 3 in otel_logs, not 2 ({count(text)}, {count(bare)})")
    cols = srv.s("SELECT arrayStringConcat(arraySort(groupArray(concat(table, '.', name))), ',') FROM system.columns WHERE database = 'krateo_security' AND table IN ('v_security_rows', 'v_otel_rows')")
    check(cols == "v_otel_rows.Timestamp,v_otel_rows.name,v_security_rows.Source,v_security_rows.Timestamp", f"the two views the check reads hold times and names of sources only ({cols})")
    held = srv.cli(f"SELECT count(), max(name) FROM ({text})", "security_check")
    loose = srv.cli(f"SELECT count(), max(name) FROM ({text.replace(SETTING, '')})", "security_check")
    check(SETTING in text and held[0], f"security_check reads what v_otel_rows reads, with its four columns ({held[1]})")
    print(f"     measured: the same query without{SETTING}: {'accepted' if loose[0] else 'refused, ' + loose[1]}")
    cols = srv.s("SELECT arrayStringConcat(groupArray(name), ',') FROM system.columns WHERE database = 'default' AND table = 'security_log_check'")
    check(cols == "checked_at,source,max_silence_seconds,last_row,rows_security,rows_otel_logs", f"the check table holds names, times and counts, no text of a log ({cols})")


RECENT = " WHERE Timestamp >= now() - INTERVAL 80 MINUTE"   # the condition inside v_otel_rows


def what_is_read(B, srv, cm):
    """A question about the last 24 hours reads a small part of the table behind each of the two views. The six days before hold 30000 rows each, in both tables."""
    base = "(Timestamp, Body{}) SELECT now64(9) - toIntervalDay(1 + number % 6) - toIntervalMinute(1), 'an older row'{} FROM numbers(180000)"
    for t, more in (("default.otel_logs", ("", "")), (TABLE, (", LogAttributes", ", map('krateo.security.source', 'older')"))):
        ok, out = srv.cli(f"INSERT INTO {t} {base.format(*more)}")
        check(ok, f"180000 older rows are planted in {t} {out}")
    text = otel_select(cm)
    check(text.count(RECENT) == 1, "v_otel_rows holds the condition of 80 minutes, once")
    views = (("v_otel_rows", "name", text.replace(RECENT, "")), ("v_security_rows", "Source", f"SELECT Timestamp, toString(Source) AS Source FROM {TABLE}"))
    for name, col, planted in views:
        view, ctl = f"krateo_security.{name}", f"krateo_security.{name}_planted"
        ask = lambda v: f"SELECT Timestamp, {col} FROM {v} WHERE Timestamp >= now() - INTERVAL 24 HOUR"
        got = srv.plan(ask(view), "security_check")
        check(B.reads_little(got), f"{view}: 24 hours read a small part of the table (sealed {got[0]}, {got[1]} of {got[2]} granules)")
        ok, out = srv.cli(f"CREATE VIEW {ctl} DEFINER = `security_check` SQL SECURITY DEFINER AS {planted}")
        red = srv.plan(ask(ctl))
        check(ok and red[0] is True and red[1] == red[2] and red[1] is not None and not B.reads_little(red), f"(control) {ctl}: sealed, and the same question reads all of it ({out}; sealed {red[0]}, {red[1]} of {red[2]} granules)")
        hour = lambda v: srv.s(f"SELECT {col} AS n, count() FROM {v} WHERE Timestamp >= toStartOfMinute(now()) - INTERVAL 70 MINUTE AND Timestamp < toStartOfMinute(now()) - INTERVAL 10 MINUTE GROUP BY n ORDER BY n FORMAT TSV")
        a, b = hour(view), hour(ctl)
        check(a == b and "sign-in" in a, f"{view}: the check's hour has the same rows as without the repair ({a.splitlines()})")
        srv.s(f"DROP VIEW {ctl} SYNC")


def otel_select(cm):
    """The SELECT of v_otel_rows, with its setting."""
    q = next(s["query"] for s in B_steps(cm) if s["name"].endswith("-view-v_otel_rows"))
    return re.search(r" AS\n(.*)\nCOMMENT '", q, re.S).group(1).replace("\n", " ")


def cost(srv, cm, rows):
    """What the setting costs: the comparison's read of one hour of otel_logs, which holds `rows` rows, with it and without it. A measurement; only a read that takes
    longer than the default interval between two checks is a failure."""
    keys = ", ".join(f"'k8s.key.{i}', concat('value-', toString(number % {i + 7}))" for i in range(14))
    ok, out = srv.cli(f"INSERT INTO default.otel_logs (Timestamp, Body, ScopeName, ResourceAttributes) SELECT now64(9) - INTERVAL 11 MINUTE - toIntervalMillisecond(number % 3400000), "
                      f"concat('level=info msg=\"a line of the usual length\" id=', toString(sipHash64(number)), ' path=/a/b/c/', toString(number % 5000), repeat(' text', 20)), 'other', "
                      f"map('k8s.namespace.name', if(number % 50 = 0, 'ns-a', concat('ns-', toString(number % 40))), 'k8s.container.name', if(number % 50 = 0, 'login', 'app'), {keys}) FROM numbers({rows})")
    if not check(ok, f"{rows} rows are planted in one hour of otel_logs {out}"):
        return
    took = {}
    for label, text in (("with it", otel_select(cm)), ("without it", otel_select(cm).replace(SETTING, ""))):
        best = []
        for i in range(3):
            tag = f"cost-{label.split()[0]}-{i}-{time.time_ns()}"
            srv.s(f"SELECT name, count() FROM ({text}) WHERE Timestamp >= toStartOfMinute(now()) - INTERVAL 70 MINUTE AND Timestamp < toStartOfMinute(now()) - INTERVAL 10 MINUTE GROUP BY name SETTINGS log_comment = '{tag}'")
            srv.s("SYSTEM FLUSH LOGS")
            best.append(srv.s(f"SELECT query_duration_ms, read_bytes, read_rows, memory_usage FROM system.query_log WHERE type = 'QueryFinish' AND log_comment = '{tag}' FORMAT TSV"))
        if not check(all(re.fullmatch(r"\d+\t\d+\t\d+\t\d+", b) for b in best), f"{label}: three runs are in the query log ({best})"):
            return
        took[label] = min(tuple(int(x) for x in b.split("\t")) for b in best)
        ms, by, n, mem = took[label]
        print(f"     measured: one hour of {n} rows,{SETTING} {label}: {ms} ms, {by / 1e6:.0f} MB read, {mem / 1e6:.0f} MB memory (best of 3)")
    check(took["with it"][0] < 300_000, "the read is done well before the next check is due")


def B_steps(cm):
    d = cm["data"]
    return [{"name": k[:-len(".guard.sql")], "query": d[k[:-len(".guard.sql")] + ".sql"]} for k in sorted(d) if k.endswith(".guard.sql")]


def run_server(B, root, on):
    chc = next(x for x in on if x["kind"] == "ClickHouseCluster")
    cm, cm_off = B.schema_cm(on), B.schema_cm(render(B, root, enabled=False))
    srv, files = B.start(chc)
    try:
        if not check(srv.ready(), "ClickHouse answers"):
            return
        if os.environ.get("SECURITY_LOG_REPLICATED"):
            A = load(root, "audit-page-table-docker")
            A.make_replicated(srv)
            failures.extend(A.failures)
        rc, log, _ = apply(srv, cm_off)
        have = lambda: srv.s("SELECT count() FROM system.tables WHERE (database = 'krateo_security' AND name IN ('krateo_security_logs', 'rv_security_log_check', 'v_security_rows', 'v_otel_rows')) OR "
                             "(database = 'default' AND name = 'security_log_check')")
        check(rc == 0 and have() == "0" and srv.s("SELECT count() FROM system.databases WHERE name = 'krateo_security'") == "0", f"off: the run is green and makes nothing of it (rc {rc})")
        rc, log, ddl = apply(srv, cm)
        check(rc == 0 and have() == "5", f"switched on, on the running server: table, check table and the three views are there (rc {rc}; {(log.strip().splitlines() or [''])[-1][:300]})")
        if have() != "5":
            print("\n".join(log.splitlines()[-20:]))
            return
        rc, log, ddl = apply(srv, cm)
        check(rc == 0 and ddl == "0" and "WARN" not in log, f"a second run issues no DDL and warns of nothing (rc {rc}, DDL {ddl})")
        classes(srv)
        rights(srv, chc["spec"]["settings"]["extraUsersConfig"]["users"])
        expiry(srv, cm)
        the_check(srv, cm)
        what_is_read(B, srv, cm)
        # another expiry: nothing is altered, one line says so, and the statement in it puts it right
        engine = lambda: srv.s("SELECT engine_full FROM system.tables WHERE database = 'krateo_security' AND name = 'krateo_security_logs'")
        e0 = engine()
        cm_ttl = B.schema_cm(render(B, root, retention={"securityLogDays": 800, "securityLogOrdinaryDays": 400}))
        rc, log, ddl = apply(srv, cm_ttl)
        warn = [l for l in log.splitlines() if "schema: WARN" in l]
        check(rc == 0 and ddl == "0" and engine() == e0 and len(warn) == 1 and "400 days for class B and 800" in warn[0] and "krateo_security_logs: expiry too short: found: " in warn[0], f"another expiry in the values: no DDL, the table as it was, one WARN line ({warn[:1]})")
        by_hand = re.search(r"ALTER TABLE krateo_security\.krateo_security_logs MODIFY TTL .*$", warn[0]) if warn else None
        check(by_hand is not None and srv.cli(by_hand.group(0))[0], "the statement in that line runs as it is written")
        rc, log, ddl = apply(srv, cm_ttl)
        check(rc == 0 and "WARN" not in log and engine() != e0, "and after it the run warns of nothing")
        # the word in the line, over tables of other periods: made anew with that expiry, empty of rows that count here
        made = srv.s("SELECT create_table_query FROM system.tables WHERE database = 'krateo_security' AND name = 'krateo_security_logs' FORMAT TSVRaw")   # raw: the plain format escapes the quotes
        step = next(s for s in B_steps(cm) if s["name"].endswith("-expiry-krateo_security_logs"))
        ttl = re.search(r" TTL (.+?) SETTINGS ", made)
        base = "toDateTime(Timestamp) + "
        for label, expr, word in (("class B shorter", base + "toIntervalDay(if(Class = 'B', 179, 732))", "too short"), ("the rest shorter", base + "toIntervalDay(if(Class = 'B', 180, 731))", "too short"),
                                  ("one shorter, one longer", base + "toIntervalDay(if(Class = 'B', 400, 700))", "too short"), ("both longer", base + "toIntervalDay(if(Class = 'B', 181, 733))", "too long"),
                                  ("one period for all", base + "toIntervalDay(732)", "not as expected"), ("months", base + "toIntervalMonth(if(Class = 'B', 12, 24))", "not as expected"), ("no expiry", None, "missing")):
            name = "krateo_security_logs_made_up"
            srv.s(f"DROP TABLE IF EXISTS krateo_security.{name} SYNC")
            ddl_ = made.replace("krateo_security.krateo_security_logs", f"krateo_security.{name}", 1).replace(ttl[0], f" TTL {expr} SETTINGS " if expr else " SETTINGS ") if ttl else ""
            ddl_ = re.sub(r" UUID '[0-9a-f-]+'", "", ddl_)
            ok, out = srv.cli(ddl_)
            line = srv.s(step["query"].replace("name = 'krateo_security_logs'", f"name = '{name}'"))
            check(ok and line.startswith(f"table krateo_security.krateo_security_logs: expiry {word}: found: ") and len(line) <= 800, f"{label}: the line says {word} ({out}; {line[:200]})")
        srv.s("DROP TABLE IF EXISTS krateo_security.krateo_security_logs_made_up SYNC")
        # another source: the view changes in place
        rows = srv.s(f"SELECT count() FROM {TABLE}")
        cm_more = B.schema_cm(render(B, root, sources=SOURCES + [{"name": "added", "maxSilenceMinutes": 5}], retention={"securityLogDays": 800, "securityLogOrdinaryDays": 400}))
        rc, log, ddl = apply(srv, cm_more)
        got = wait_until(lambda: "added" in newest(srv), 4 * EVERY + 20)
        check(rc == 0 and got is not None and srv.s(f"SELECT count() FROM {TABLE}") == rows, f"one more source: it is in the check after {got} s, the rows are untouched (rc {rc})")
        cost(srv, cm, int(os.environ.get("SECURITY_LOG_ROWS", "1000000")))
        rc, log, ddl = apply(srv, cm_off)
        check(rc == 0 and ddl == "0" and have() == "5" and srv.s(f"SELECT count() FROM {TABLE}") == rows != "0", f"switched off again: table, view and {rows} rows stay, no DDL (rc {rc}, DDL {ddl})")
    finally:
        if failures:
            subprocess.run(["docker", "logs", "--tail", "60", srv.name])
        subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
        for p in files[1:]:
            pathlib.Path(p).unlink(missing_ok=True)
        try:
            os.rmdir(files[0])
        except OSError:
            pass


def main():
    argv = sys.argv[1:]
    root = pathlib.Path(([a for a in argv if not a.startswith("--")] or ["."])[0]).resolve()
    B = load(root, "billing-views-docker")
    on = check_render(B, root)
    if "--render-only" not in argv:
        run_server(B, root, on)
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
