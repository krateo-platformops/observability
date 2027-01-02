#!/usr/bin/env python3
"""Who read the table for security logs (global.securityLogReads, docs/security-log-table.md, "Who read the table"), and the backup set of that page, on the pinned
ClickHouse with this checkout's rendered users and schema. The values, the statements that make, end and list a login, and the backup set are cut out of the page.

  render   off: no step, no role, no profile, no changed right. On: what changes in the ClickHouseCluster, the steps, and what the chart refuses.
  reads    switched on by a reload of the users; a person's login reads and is recorded (who, when, statement, number of rows, never a row); the settings of a login are fixed, and the list of the page
           shows a login made without the profile; the rights of every login of the chart on the table and the record; a login that ends, for a new and for an open session; no event twice;
           a restart; the server's own log table under another name; what one copy costs over SECURITY_READS_ROWS statements (1000000), printed; switched off again with the page's statements. What is sent
           beside a statement is in the record; the page's list; what a question to each of the two narrow views reads.
  alert    the two alerts over the check table, asked as hyperdx: quiet while the copy runs, also when no person has read anything; they fire for an hour without a good copy, a new line or a check (an hour is
           made by setting the stored times back, which is said where it is done), for a difference between the record and the server's log, and for a failed write the server counted; the schema applier makes a
           view again; the page's statement that copies by hand, run twice; too short an expiry; the queries of both runbooks are accepted.
  backup   the page's set, run by the scripts of krateo-store-backup as the login backup into a made-up object store: a full backup and an incremental one; CONTROLS: the
           whole database is refused, and backup cannot restore; the same rows in an empty server and in a new platform, where the views run again.

Needs docker, helm with the chart's subchart vendored under charts/, PyYAML.
Run: python3 tests/security-log-reads-docker.py [repo-root] [--part render|reads|alert|backup]     (no --part: all four)
Exit 0 = every check passed, 1 = at least one did not."""
import copy
import datetime
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/krateo-observability"
DOC = "docs/security-log-table.md"
CHECK, CHECKER = "default.security_reads_check", "krateo_security.rv_security_reads_check"
SILENT, SHORT = "sre-security-reads-not-recorded", "sre-security-reads-expiry-too-short"
LOGS, READS = "krateo_security.krateo_security_logs", "krateo_security.krateo_security_reads"
VIEW, CHECK_VIEW = "krateo_security.rv_security_reads", "krateo_security.rv_security_log_check"
SOURCES = [{"name": "gateway", "maxSilenceMinutes": 1560, "otelLogs": {"scopeNames": ["request"]}}]
BODY = ("made-up body ", "text 4711")        # in two halves: a statement of this test that looks for it must not hold it
# ClickHouse Keeper in a container of its own, and the folder of users the operator configures: the users of the chart from a file, the ones made by SQL in Keeper.
KEEPER_XML = """<clickhouse>
  <logger><console>1</console><level>warning</level></logger>
  <listen_host>0.0.0.0</listen_host>
  <path>/var/lib/clickhouse/</path>
  <keeper_server>
    <tcp_port>9181</tcp_port><server_id>1</server_id>
    <log_storage_path>/var/lib/clickhouse/coordination/log</log_storage_path>
    <snapshot_storage_path>/var/lib/clickhouse/coordination/snapshots</snapshot_storage_path>
    <raft_configuration><server><id>1</id><hostname>localhost</hostname><port>9234</port></server></raft_configuration>
  </keeper_server>
</clickhouse>
"""
ALL_PARTS = ("render", "reads", "alert", "backup")
failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return bool(ok)


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), str(path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def q(text):
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


# --- the page --------------------------------------------------------------------------------------------------------

def doc_yaml(root, name):
    m = re.findall(rf"<!-- BEGIN {name} -->\n```yaml\n(.*?)```\n<!-- END {name} -->", (root / DOC).read_text(), re.S)
    assert len(m) == 1, f"{DOC}: block {name} is there {len(m)} times"
    return yaml.safe_load(m[0])


def doc_sql(root, name):
    m = re.findall(rf"^-- BEGIN {name}\n(.*?)\n-- END {name}$", (root / DOC).read_text(), re.S | re.M)
    assert len(m) == 1, f"{DOC}: statement {name} is there {len(m)} times"
    return m[0]


def fingerprint(root, password):
    """The fingerprint as the page tells the reader to make it: its own command line, run in a shell."""
    line = 'printf %s "$PASSWORD" | sha256sum'
    assert f"`{line}`" in (root / DOC).read_text(), f"{DOC}: the command for the fingerprint is not there"
    return subprocess.run(["sh", "-c", line], env={**os.environ, "PASSWORD": password}, capture_output=True, text=True, check=True).stdout.split()[0]


def create_sql(root, person, password, until, role="security_log_reader"):
    s = doc_sql(root, "login-create")
    for a, b in (("<person>", person), ("<fingerprint>", fingerprint(root, password)), ("<2027-01-31T18:00:00Z>", until), ("DEFAULT ROLE security_log_reader", f"DEFAULT ROLE {role}")):
        assert s.count(a) == 1, f"login-create: {a}"
        s = s.replace(a, b)
    return s


def values(root, on=True):
    v = doc_yaml(root, "reads-values") if on else {}
    return {**v, "securityLogs": {"enabled": True, "checkSeconds": 10, "sources": SOURCES}, "auditPage": {"enabled": False}}


def helm(root, v):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        yaml.safe_dump(v, f)
        f.flush()
        return subprocess.run(["helm", "template", "krateo-observability", str(root / CHART), "-n", "krateo-system", "-f", f.name], capture_output=True, text=True)


def render(root, on=True):
    r = helm(root, values(root, on))
    if r.returncode:
        raise SystemExit(f"helm template failed: {r.stderr[-600:]}")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def cluster(docs):
    return next(x for x in docs if x["kind"] == "ClickHouseCluster")["spec"]


def users_of(docs):
    return cluster(docs)["settings"]["extraUsersConfig"]


# --- render ----------------------------------------------------------------------------------------------------------

def part_render(B, root):
    on, off = render(root), render(root, on=False)
    names = lambda docs: [re.sub(r"^\d+-", "", s["name"]) for s in B.steps_of(B.schema_cm(docs)) if "security_read" in s["query"] or "security_read" in s["name"]]
    check(names(off) == [], f"off: no step of it ({names(off)})")
    v, w = "view-rv_security_reads", "view-rv_security_reads_check"
    check(names(on) == ["table-krateo_security_reads", "expiry-krateo_security_reads", "view-v_security_read_log", f"{v}-create", f"{v}-modify-query", f"{v}-modify-refresh", f"{v}-comment",
                          "table-security_reads_check", "view-v_security_reads_check", f"{w}-create", f"{w}-modify-query", f"{w}-modify-refresh", f"{w}-comment"], f"on: its steps, in this order ({names(on)})")
    a, b = cluster(on), cluster(off)
    ua, ub = users_of(on), users_of(off)
    check("roles" not in ub and "security_read" not in ub["profiles"] and not any("krateo_security_reads" in json.dumps(u) or "system.query_log" in json.dumps(u.get("grants")) for u in ub["users"].values()),
          "off: no role, no profile, no right on the record or on the server's query log")
    changed = sorted(u for u in ua["users"] if ua["users"][u] != ub["users"].get(u))
    check(changed == ["backup", "chart_ddl", "hyperdx", "security_check", "security_reader"], f"on: the rights of these logins change and of no other ({changed})")
    rest = lambda spec: {**copy.deepcopy(spec), "settings": {k: x for k, x in spec["settings"].items() if k != "extraUsersConfig"}}
    check(rest(a) == rest(b), "on: nothing else of the ClickHouseCluster changes, so the users are reloaded and nothing restarts")
    grant = lambda u, d: d["users"][u]["grants"][0]["query"]
    for u in ("backup", "hyperdx", "security_check"):
        check(grant(u, ua).startswith(grant(u, ub) + ", "), f"{u}: gains rights and loses none")
    gone = [g for g in re.split(r", (?![^(]*\))", grant("chart_ddl", ub)) if g not in re.split(r", (?![^(]*\))", grant("chart_ddl", ua))]
    check(gone == [], f"chart_ddl: loses none ({gone})")
    check(not re.search(r"(ALTER (DELETE|UPDATE|TABLE)|DROP TABLE|TRUNCATE)[^,]* ON krateo_security", grant("chart_ddl", ua)), "chart_ddl: no right to change or delete a row of the record")
    sql = next(s["query"] for s in B.steps_of(B.schema_cm(on)) if s["name"].endswith("table-krateo_security_logs"))
    check("if(Class = 'B', 180, 732)" in sql, "class B is kept 180 days and class A 732 with the default values")
    check("toIntervalDay(732)" in next(s["query"] for s in B.steps_of(B.schema_cm(on)) if s["name"].endswith("table-krateo_security_reads")), "the record is kept as long as class A")

    alerts = {x["metadata"]["name"]: x["spec"] for x in on if x["kind"] == "Alert"}
    before = {x["metadata"]["name"]: x["spec"] for x in off if x["kind"] == "Alert"}
    check({n: s for n, s in alerts.items() if n not in (SILENT, SHORT)} == before and {SILENT, SHORT} <= set(alerts), "the two alerts are rendered only with the switch, and no other alert changes")
    looked_for = re.findall(r"'([^']+)'", re.search(r"multiSearchAny\(query, \[(.*?)\]\)", "".join(s["query"] for s in B.steps_of(B.schema_cm(on)))).group(1))
    check(len(looked_for) == 4 and not [x for x in looked_for for n in (SILENT, SHORT) if x in alerts[n]["where"]], f"no where of the two holds a name the record looks for, so a look of an alert is no read ({looked_for})")
    check(all("otel_logs" not in alerts[n]["where"] and "Body" not in alerts[n]["where"] for n in (SILENT, SHORT)), "and none reads the text of a log line, so none can find its own query")

    def refused(label, words, change):
        v = values(root)
        change(v, v["clickstack"]["clickhouse"]["cluster"]["spec"]["settings"]["extraUsersConfig"])
        r = helm(root, v)
        check(r.returncode != 0 and all(w in r.stderr for w in words), f"refused: {label} ({(re.findall(r'Error: (.*)', r.stderr) or ['rendered'])[-1][-160:]})")
    refused("without the table", ["securityLogs.enabled is false"], lambda v, u: v["securityLogs"].update(enabled=False))
    refused("with an open default", ["clickhouseDefaultUser.closed"], lambda v, u: v["global"].update(clickhouseDefaultUser={"closed": False}))
    refused("without the roles", ["security_log_reader"], lambda v, u: u.pop("roles"))
    refused("a role that reads more", ["security_log_reader"], lambda v, u: u["roles"]["security_log_reader"]["grants"].append({"query": "GRANT SELECT ON *.*"}))
    refused("without the profile", ["security_read"], lambda v, u: u.pop("profiles"))
    refused("a profile that may write", ["readonly"], lambda v, u: u["profiles"]["security_read"].update(readonly=0))
    refused("the record off and the two roles left", ["need global.securityLogReads.enabled", "security_log_reader"], lambda v, u: v["global"]["securityLogReads"].update(enabled=False))
    refused("the record off and one role left", ["need global.securityLogReads.enabled", "security_reads_reader"], lambda v, u: (v["global"]["securityLogReads"].update(enabled=False), u["roles"].pop("security_log_reader")))
    plain = lambda u: u["roles"]["security_log_reader"].update(grants=[{"query": f"GRANT SELECT ON {LOGS}"}])
    refused("a role whose grant names the table and not the chart's template", ["security_log_reader", "recordOfReads.table"], lambda v, u: plain(u))
    refused("the record off and a role left with a grant written out", ["enabled is false", "security_log_reader", "allowed only with the record"], lambda v, u: (v["global"]["securityLogReads"].update(enabled=False), plain(u), u["roles"].pop("security_reads_reader")))
    mine = lambda n, g: lambda v, u: u.setdefault("users", {}).update({n: {"grants": [{"query": g}]}})
    for n, g in (("security_reader", f"GRANT SELECT ON {LOGS}"), ("security_reader", "GRANT SELECT ON *.*"), ("security_reader", "GRANT security_log_reader"), ("security_writer", f"GRANT SELECT, INSERT ON {LOGS}")):
        refused(f"the chart's own {n} with {g}", [f"users.{n}", "has SELECT on the security logs"], mine(n, g))
    prof = lambda u: u["profiles"]["security_read"]
    for k in ("max_execution_time", "max_memory_usage"):
        refused(f"{k} missing", [k], lambda v, u, k=k: prof(u).pop(k))
        refused(f"{k} of 0, which is no limit", [k], lambda v, u, k=k: prof(u).update({k: 0}))
    refused("more than five minutes", ["max_execution_time"], lambda v, u: prof(u).update(max_execution_time=3600))
    refused("a profile with readonly 2", ["readonly"], lambda v, u: prof(u).update(readonly=2))
    refused("a profile with a constraint", ["security_read", "constraints"], lambda v, u: prof(u).update(constraints={"log_queries": {"changeable_in_readonly": True}}))
    refused("a profile with a parent", ["security_read", "profile"], lambda v, u: prof(u).update(profile="hyperdx"))
    other = lambda g: lambda v, u: u.setdefault("users", {}).update({"somebody": {"no_password": 1, **({"grants": [{"query": g}]} if g else {})}})
    for what, g in (("the whole database", "GRANT SELECT ON krateo_security.*"), ("one of the roles", "GRANT security_log_reader"), ("everything", "GRANT SELECT ON *.*"), ("no grants at all", ""),
                    ("everything, with another right in front", "GRANT SHOW, SELECT, dictGet ON *.*"), ("everything, with another right behind", "GRANT SELECT, INSERT ON *.*"), ("everything, over two lines", "GRANT SELECT ON\n*.*"),
                    ("every right", "GRANT ALL ON *.*"), ("a part of the name of the database", "GRANT SELECT ON krateo_s*.*"), ("a second grant on everything", "GRANT SELECT ON default.*, SELECT(a, b) ON *.*"),
                    ("the right to act as another", "GRANT IMPERSONATE ON *.*"), ("the right to make logins", "GRANT ACCESS MANAGEMENT ON *.*")):
        refused(f"another login with {what}", ["users.somebody"], other(g))
    refused("another role with the table", ["roles.more"], lambda v, u: u["roles"].update(more={"grants": [{"query": "GRANT SELECT ON krateo_security.krateo_security_logs"}]}))

    def accepted(label, change):
        v = values(root)
        change(v, v["clickstack"]["clickhouse"]["cluster"]["spec"]["settings"]["extraUsersConfig"])
        r = helm(root, v)
        check(r.returncode == 0, f"(control) accepted: {label} ({r.stderr[-200:]})")
    accepted("another login that reads a table of its own", other("GRANT SELECT ON default.otel_logs"))
    accepted("another login that reads a database and may see the grants of all", other("GRANT SELECT ON default.*, SHOW ACCESS ON *.*, SYSTEM RELOAD DICTIONARY ON *.*"))
    accepted("the chart's own security_writer with its right to insert", mine("security_writer", f"GRANT INSERT ON {LOGS}"))
    accepted("a shorter limit", lambda v, u: prof(u).update(max_execution_time=60))
    accepted("the record off and the two roles null", lambda v, u: (v["global"]["securityLogReads"].update(enabled=False), u["roles"].update(security_log_reader=None, security_reads_reader=None)))

    flat = lambda s: " ".join(s.split())
    view = next(s["query"] for s in B.steps_of(B.schema_cm(on)) if s["name"].endswith("view-v_security_read_log"))
    cond = flat(view[view.index("WHERE ") + 6:view.index("\nCOMMENT '")])
    mark = flat(view[view.index("toUInt8("):view.index(" AS Incomplete")])
    fill = flat(doc_sql(root, "reads-fill-renamed"))
    check(fill.endswith(" AND " + cond), f"the page's statement for a renamed log takes what the view takes ({fill[-80:]})")
    check(f" formatted_query, {mark} FROM system." in fill, "and marks an incomplete text as the view does")
    logs, page = cluster(on)["settings"]["extraConfig"], (root / DOC).read_text()
    check(all("ttl" in logs.get(x, {}) for x in ("query_log", "text_log")) and not [x for x in ("error_log", "opentelemetry_span_log") if "ttl" in logs.get(x, {})] and "Give `error_log` and `opentelemetry_span_log` the same expiry as `query_log`" in page,
          "the page says which two more tables of the server get the expiry of query_log")
    key = "clickhouseErrorContainers"
    check(f"{key}: [clickhouse-server]" in (root / DOC).read_text() and f"{key}: []" in (root / "charts/otel-collector-daemonset/values.yaml").read_text(), "the page names the node agent's setting for the texts of errors, and that chart has it")
    for k in ("log_queries", "log_queries_min_type", "log_queries_min_query_duration_ms", "log_queries_probability", "log_queries_cut_to_length", "log_query_settings", "log_formatted_queries", "max_query_size"):
        refused(f"{k} missing", [k], lambda v, u, k=k: prof(u).pop(k))


# --- a server with the chart's users ---------------------------------------------------------------------------------

class Ch:
    """The pinned ClickHouse with the users of a render. Two files are mounted and can be rewritten in place: the users, and the expiry of the server's query log."""
    def __init__(self, B, docs, name=None, net=None):
        self.B, self.name = B, name or f"ch-reads-{uuid.uuid4().hex[:8]}"
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ch-reads-"))
        self.tmp.chmod(0o755)
        self.ids = {}
        self.own_net, self.net, self.keeper = net is None, net or f"{self.name}-net", f"{self.name}-keeper"
        spec = cluster(docs)
        env, self.pws, var = [], {}, {}
        for u, v in users_of(docs)["users"].items():
            for k in ("password_sha256_hex", "password"):
                if isinstance(v.get(k), dict):
                    var[v[k]["@from_env"]] = (u, k)
            if v.get("no_password") is not None or v.get("password") == "":
                self.pws[u] = ""
        for e in spec["containerTemplate"]["env"]:
            if "value" in e:
                env.append(f"{e['name']}={e['value']}")
            elif e["name"] in var:
                u, k = var[e["name"]]
                self.pws[u] = "p" + secrets.token_urlsafe(24)
                env.append(f"{e['name']}={self.pws[u] if k == 'password' else hashlib.sha256(self.pws[u].encode()).hexdigest()}")
        self.users(docs)
        self.log_ttl(3)
        self._put("keeper.xml", KEEPER_XML)
        self._put("dirs.yaml", yaml.safe_dump({"zookeeper": {"node": {"host": self.keeper, "port": 9181}},
                                               "user_directories": {"@replace": "replace", "users_xml": {"path": "users.xml"}, "replicated": {"zookeeper_path": "/clickhouse/access"}}}))
        envf = self.tmp / "env"
        envf.touch(mode=0o600)
        envf.write_text("\n".join(env + ["CLICKHOUSE_SKIP_USER_SETUP=1"]) + "\n")
        if self.own_net:
            subprocess.run(["docker", "network", "create", self.net], check=True, capture_output=True)
        subprocess.run(["docker", "run", "-d", "--name", self.keeper, "--network", self.net, "--user", "clickhouse", "-v", f"{self.tmp}/keeper.xml:/etc/keeper.xml:ro", "--entrypoint", "clickhouse", B.IMAGE,
                        "keeper", "--config-file=/etc/keeper.xml"], check=True, capture_output=True)
        for _ in range(60):
            if subprocess.run(["docker", "exec", self.keeper, "clickhouse", "keeper-client", "-h", "127.0.0.1", "-p", "9181", "-q", "ls /"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            check(False, "ClickHouse Keeper answers")
        subprocess.run(["docker", "run", "-d", "--name", self.name, "--network", self.net, "--env-file", str(envf), "-v", f"{self.tmp}/dirs.yaml:/etc/clickhouse-server/config.d/98-dirs.yaml:ro", "-v", f"{self.tmp}/users.yaml:/etc/clickhouse-server/users.d/99-extra.yaml:ro",
                        "-v", f"{self.tmp}/log.yaml:/etc/clickhouse-server/config.d/99-log.yaml:ro", B.IMAGE], check=True, capture_output=True)
        self.old = B.Server(self.name, self.pws)     # its load_schema and apply: the Job's own script

    def users(self, docs):
        self._put("users.yaml", yaml.safe_dump(users_of(docs), sort_keys=True))

    def log_ttl(self, days):
        self._put("log.yaml", yaml.safe_dump({"query_log": {"ttl": f"event_date + INTERVAL {days} DAY DELETE"}}))

    def _put(self, name, text):
        with open(self.tmp / name, "w") as f:     # the same file: a mounted file follows its inode
            f.write(text)
        (self.tmp / name).chmod(0o644)

    def run(self, sql, user="default", *options, stdin=None, qid=None):
        """(ok, answer or error code, query id, error text). The password goes over in the environment."""
        qid = qid or str(uuid.uuid4())
        env = {**os.environ, "CLICKHOUSE_PASSWORD": self.pws[user]}
        p = subprocess.run(["docker", "exec", *(["-i"] if stdin is not None else []), "-e", "CLICKHOUSE_PASSWORD", self.name, "clickhouse-client", "--user", user, "--query_id", qid, *options, "-q", sql],
                           capture_output=True, text=True, env=env, input=stdin)
        m = re.search(r"Code: (\d+)", p.stderr)
        return p.returncode == 0, p.stdout.strip() if p.returncode == 0 else (m.group(1) if m else "no code"), qid, " ".join(p.stderr.split())[-300:]

    def s(self, sql, user="default"):
        ok, out, _, err = self.run(sql, user)
        return out if ok else f"ERR {out} {err[:200]}"

    def ready(self, limit=120):
        t0 = time.time()
        while time.time() - t0 < limit:
            if self.run("SELECT 1")[:2] == (True, "1"):
                return True
            time.sleep(1)
        return False

    def start_again(self):
        subprocess.run(["docker", "kill", "-s", "KILL", self.name], check=True, capture_output=True)
        subprocess.run(["docker", "start", self.name], check=True, capture_output=True)
        return self.ready()

    def apply(self, docs):
        self.old.load_schema(self.B.schema_cm(docs))
        t = self.s("SELECT toString(now64(6))")
        rc, log = self.old.apply()
        self.s("SYSTEM FLUSH LOGS")
        ddl = self.s("SELECT count() FROM system.query_log WHERE user IN ('chart_ddl', 'page_ddl') AND type = 'QueryFinish' AND query_kind IN ('Create', 'Alter', 'Drop', 'Rename') "
                     f"AND event_time_microseconds >= toDateTime64('{t}', 6)")
        return rc, log, ddl

    def write(self, rows):
        """rows: (days ago, body, class). Written by the collector's login."""
        now = float(self.s("SELECT toUnixTimestamp64Milli(now64(3)) / 1000"))
        lines = [json.dumps({"Timestamp": f"{now - d * 86400 - 5:.9f}", "Body": b, "LogAttributes": {"krateo.security.source": "gateway", "krateo.security.class": c}}) for d, b, c in rows]
        return self.run(f"INSERT INTO {LOGS} FORMAT JSONEachRow", "security_writer", stdin="\n".join(lines) + "\n")

    def sync(self):
        """Everything done until now is in the record: a statement of its own is made last and waited for. Returns how long it took, or None."""
        _, _, qid, err = self.run(f"SELECT 'sentinel', count() FROM {LOGS} WHERE 0")
        t0 = time.time()
        while time.time() - t0 < 120:
            self.s("SYSTEM FLUSH LOGS")
            self.s(f"SYSTEM REFRESH VIEW {VIEW}")
            for _ in range(5):
                time.sleep(1)
                if self.s(f"SELECT count() FROM {READS} WHERE QueryId = '{qid}' AND Event = 'QueryFinish'") == "1":
                    return round(time.time() - t0, 1)
        print("     the record's view: " + self.s("SELECT status, last_success_time, exception FROM system.view_refreshes WHERE view = 'rv_security_reads' FORMAT TSV")[:600])
        return None

    def rec(self, qid):
        """The record of one statement: [(event, user, signed in as, kind, rows, error code, statement)]."""
        out = self.s(f"SELECT Event, User, SignedInAs, Kind, ResultRows, ErrorCode, Statement FROM {READS} WHERE QueryId = '{qid}' ORDER BY EventTime, Event FORMAT JSONCompactEachRow")
        return [tuple(json.loads(x)) for x in out.splitlines()] if not out.startswith("ERR") else [("ERR", out)]

    def as_run(self, qid):
        """(the statement as it ran, 1 when its text is marked as incomplete), of the event that ended it."""
        out = self.s(f"SELECT AsRun, Incomplete FROM {READS} WHERE QueryId = '{qid}' AND Event != 'QueryStart' ORDER BY EventTime DESC LIMIT 1 FORMAT JSONCompactEachRow")
        return tuple(json.loads(out)) if out.startswith("[") else (out, None)

    def http(self, sql, user, **params):
        """Over HTTP inside the container, because a person's login is local. (status, body, query id). The password goes over on standard input."""
        qid = str(uuid.uuid4())
        body = sql.encode()
        head = f"POST /?{urllib.parse.urlencode({'query_id': qid, **params})} HTTP/1.1\r\nHost: localhost\r\nX-ClickHouse-User: {user}\r\nX-ClickHouse-Key: {self.pws[user]}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        p = subprocess.run(["docker", "exec", "-i", self.name, "bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/8123; cat >&3; cat <&3"], input=head.encode() + body, capture_output=True)
        text = p.stdout.decode(errors="replace")
        return (re.findall(r"^HTTP/1.1 (\d+)", text) or ["no answer"])[0], text.partition("\r\n\r\n")[2], qid

    def stop(self):
        if failures:
            subprocess.run(["docker", "logs", "--tail", "40", self.name])
            subprocess.run(["docker", "logs", "--tail", "20", self.keeper])
        subprocess.run(["docker", "rm", "-f", "-v", self.name, self.keeper], capture_output=True)
        if self.own_net:
            subprocess.run(["docker", "network", "rm", self.net], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


def until(srv, seconds):
    t = int(srv.s("SELECT toUnixTimestamp(now())")) + seconds
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def person(srv, root, name, seconds=86400, role="security_log_reader", profile=True):
    """A login as the page makes it. Returns its name."""
    user = f"security-read-{name}"
    srv.pws[user] = "p" + secrets.token_urlsafe(18)
    sql = create_sql(root, name, srv.pws[user], until(srv, seconds), role)
    if not profile:
        assert sql.endswith(" SETTINGS PROFILE 'security_read'")
        sql = sql[:-len(" SETTINGS PROFILE 'security_read'")]
    ok, out, srv.ids[user], err = srv.run(sql)
    check(ok, f"the operator makes the login {user}{'' if profile else ' WITHOUT the profile'} ({out if not ok else 'made'} {err if not ok else ''})")
    return user


def switched_on(B, root, srv):
    """Off first, then on while the server runs. Returns the render that is on."""
    off, on = render(root, on=False), render(root)
    if not check(srv.ready(), "ClickHouse answers"):
        return None
    rc, log, _ = srv.apply(off)
    check(rc == 0, f"the table is made while the record is off (rc {rc}; {(log.strip().splitlines() or [''])[-1][:200]})")
    srv.write([(0, "".join(BODY), "A")])
    check(srv.s(f"SELECT count() FROM {LOGS}", "security_reader") == "1", "(control) off: security_reader reads the table")
    began = srv.s("SELECT toUnixTimestamp(now()) - uptime()")
    srv.users(on)
    srv.s("SYSTEM RELOAD USERS")
    t0 = time.time()
    while time.time() - t0 < 60 and srv.run(f"SELECT count() FROM {LOGS}", "security_reader")[0]:
        time.sleep(1)
    check(srv.run(f"SELECT count() FROM {LOGS}", "security_reader")[1] == "497", "switched on by a reload of the users: security_reader does not read the table any more")
    rc, log, ddl = srv.apply(on)
    have = srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'krateo_security' AND name LIKE '%security_read%'")
    if not check(rc == 0 and have == "krateo_security_reads,rv_security_reads,rv_security_reads_check,v_security_read_log,v_security_reads_check", f"the schema applier makes the record and its views with the rights it has (rc {rc}; {have})"):
        print("\n".join(log.splitlines()[-20:]))
        return None
    rc, log, ddl = srv.apply(on)
    check(rc == 0 and ddl == "0" and "WARN" not in log, f"a second run issues no DDL and warns of nothing (rc {rc}, DDL {ddl})")
    check(abs(int(srv.s("SELECT toUnixTimestamp(now()) - uptime()")) - int(began)) <= 2, "the server did not restart for it")
    return on


# --- reads -----------------------------------------------------------------------------------------------------------

def part_reads(B, root):
    srv = Ch(B, render(root, on=False))
    try:
        on = switched_on(B, root, srv)
        if not on:
            return
        reading(srv, root)
        refusals(srv, root)
        others(srv, root)
        ends(srv, root)
        restarts(srv, root, on)
        cost(srv, root)
        large(srv, root)
        switched_off(srv, root)
    finally:
        srv.stop()


def reading(srv, root):
    a = person(srv, root, "a")
    where = srv.s(f"SELECT storage FROM system.users WHERE name = '{a}'")
    check(where == "replicated", f"the login is kept in Keeper, next to the chart's users in their file ({where})")
    sql = f"SELECT Body FROM {LOGS} WHERE Body != 'somebody searched for'"
    t0 = float(srv.s("SELECT toUnixTimestamp64Milli(now64(3)) / 1000"))
    ok, out, qid, err = srv.run(sql, a)
    check(ok and out == "".join(BODY), f"{a} reads the table ({err})")
    made = srv.ids[a]
    took = srv.sync()
    check(took is not None, f"the record is written after a refresh ({took} s)")
    r = srv.rec(qid)
    check([x[0] for x in r] == ["QueryStart", "QueryFinish"] and all(x[1:4] == (a, a, "Select") and x[6] == sql for x in r) and r[1][4:6] in ((1, 0), ("1", 0)),
          f"the read is recorded: the person, the statement as it was written, one row in the answer ({r})")
    at = float(srv.s(f"SELECT toUnixTimestamp64Milli(CAST(min(EventTime) AS DateTime64(3))) / 1000 FROM {READS} WHERE QueryId = '{qid}'"))
    check(-1 <= at - t0 <= 30, f"and the time is the time of the read ({at - t0:.1f} s after it was asked for)")
    check(srv.s(f"SELECT count() FROM {READS} WHERE position(Statement, concat({q(BODY[0])}, {q(BODY[1])})) > 0") == "0", "no text of a row is in the record")
    r = srv.rec(made)
    half = hashlib.sha256(srv.pws[a].encode()).hexdigest()
    check(r and r[-1][0] == "QueryFinish" and r[-1][1] == "default" and "VALID UNTIL" in r[-1][6] and a in r[-1][6], f"the statement that made the login is recorded too ({[x[:6] for x in r]})")
    check(srv.s(f"SELECT count() FROM {READS} WHERE positionCaseInsensitive(Statement, concat('{half[:32]}', '{half[32:]}')) > 0") == "0", "without the fingerprint of the password")
    # the name of the table sent as a parameter: the text of the statement does not hold it
    for user in (a, "default"):
        ok, out, qid, err = srv.run("SELECT count() FROM krateo_security.{t:Identifier}", user, "--param_t=krateo_security_logs")
        srv.sync()
        r = srv.rec(qid)
        check(ok and r and r[-1][0] == "QueryFinish" and r[-1][1] == user, f"{user}: a read with the table's name as a parameter is recorded ({r or err})")
    ok, out, qid, err = srv.run(f"SELECT count() FROM {LOGS} WHERE Body = {{w:String}}", a, "--param_w=word-of-a-parameter")
    srv.sync()
    r = srv.rec(qid)
    check(ok and r and "word-of-a-parameter" in r[-1][6], f"a value sent as a parameter stands in the recorded statement ({r or err})")
    # what is sent beside the text, as an option or in an address, also with a parameter inside, also inside the statement
    beside = {}
    beside["as an option"] = srv.run(f"SELECT Body FROM {LOGS}", a, "--filter=Body != 'word-beside-1'")
    st, body, i = srv.http(f"SELECT Body FROM {LOGS}", a, filter="Body != 'word-beside-2'")
    beside["in the address of an HTTP request"] = (st == "200", "", i, st + body[:200])
    beside["as an option with a parameter inside"] = srv.run(f"SELECT Body FROM {LOGS}", a, "--filter=Body != {p:String}", "--param_p=word-beside-3")
    st, body, i = srv.http(f"SELECT Body FROM {LOGS}", a, filter="Body != {p:String}", param_p="word-beside-4")
    beside["in an address with a parameter inside"] = (st == "200", "", i, st + body[:200])
    beside["as an order with a parameter inside"] = srv.run(f"SELECT Body FROM {LOGS}", a, "--order=position(Body, {p:String})", "--param_p=word-beside-5")
    st, body, i = srv.http(f"SELECT * FROM (SELECT Body FROM {LOGS} SETTINGS filter = 'Body != {{p:String}}')", a, param_p="word-beside-6")
    nested = (st == "200", "", i, st + body[:200])
    # a parameter of 110,000 bytes
    end = "Body != 'word-at-the-end'"
    ok4, _, qid4, err4 = srv.run(f"SELECT count() FROM {LOGS} WHERE {{pad:String}} != '' AND {end}", a, "--param_pad=" + "x" * 110000)
    # a statement that sends rows and then does not finish
    broken = srv.run(f"SELECT number, Body, throwIf(number = 2000000) FROM numbers(3000000) AS n, {LOGS} AS l", a)     # without the names ClickHouse refuses the join (206) before it starts
    srv.sync()
    r = srv.s(f"SELECT Event, ResultRows, ReadRows FROM {READS} WHERE QueryId = '{broken[2]}' ORDER BY EventTime DESC LIMIT 1 FORMAT TSV").split("\t")
    print(f"     measured: a statement that did not finish: event, ResultRows, ReadRows {r}")
    line = [x for x in srv.s(doc_sql(root, "reads-list") + " FORMAT TSV").splitlines() if broken[2] in x]
    check(not broken[0] and r[0] == "ExceptionWhileProcessing" and int(r[2]) > 0 and len(line) == 1 and "\tnot known\t" in line[0], f"a statement that did not finish: the record has the rows read, and the page's list does not say how many were in the answer ({r}, {line and line[0][:160]})")
    srv.s(f"INSERT INTO {READS} (EventTime, Event, User, SignedInAs, QueryId, Kind, Statement, Incomplete) SELECT now64(6), 'QueryStart', '{a}', '{a}', 'only-a-start', 'Select', 'made up', 1")
    full = srv.s(doc_sql(root, "reads-list") + " FORMAT TSV").splitlines()
    line = [x for x in full if "only-a-start" in x]
    check(len(line) == 1 and "NO END LOGGED, QUERY TEXT INCOMPLETE" in line[0], f"the page's list shows a statement whose end is not in the record, and says so ({line})")
    check(len([x for x in full if broken[2] in x]) == 1, "(control) and a statement with an end once")
    for n, (what, (ran, _, i, e)) in enumerate(beside.items(), 1):
        got = srv.as_run(i)
        check(ran and f"word-beside-{n}" in str(got[0]) and got[1] in (0, "0"), f"what is sent beside the statement, {what}, is in the record ({e if not ran else got})")
    got = srv.as_run(nested[2])
    check(not nested[0] or "word-beside-6" in str(got[0]), f"a filter with a parameter in a part of the statement is refused or recorded ({'refused ' + nested[3][-120:] if not nested[0] else got})")
    check(srv.as_run(qid)[1] in (0, "0"), f"(control) a read with a parameter is not marked ({srv.as_run(qid)})")
    r = srv.rec(qid4)
    # with a parameter ClickHouse writes the statement anew, each condition in brackets
    check(ok4 and r and r[-1][6].rstrip(")").endswith(end) and "x" * 110000 in r[-1][6] and srv.as_run(qid4)[1] in (0, "0"), f"behind a parameter of 110,000 bytes the end of the statement is in the record ({err4 if not ok4 else r and (len(r[-1][6]), r[-1][6][-60:])})")
    rows = srv.s(doc_sql(root, "reads-list") + " FORMAT TSV")
    check(not rows.startswith("ERR") and len(rows.splitlines()) >= 5, f"the page's list of reads answers ({len(rows.splitlines())} lines; {rows[:120] if rows.startswith('ERR') else ''})")


def refusals(srv, root):
    """What a person's login may change."""
    a = "security-read-a"
    settings = {"log_queries": "0", "log_queries_min_type": "'EXCEPTION_WHILE_PROCESSING'", "log_queries_min_query_duration_ms": "3600000", "log_queries_probability": "0", "log_queries_cut_to_length": "1", "log_query_settings": "0", "log_formatted_queries": "0", "max_query_size": "1000000",
                "allow_get_client_http_header": "1", "additional_table_filters": "{'a.b': '1'}"}
    for k, v in settings.items():
        ways = {"in the statement": (f"SELECT count() FROM {LOGS} SETTINGS {k} = {v}", ()), "with SET before it": (f"SET {k} = {v}; SELECT count() FROM {LOGS}", ()), "as an option of the client": (f"SELECT count() FROM {LOGS}", (f"--{k}={v.strip(chr(39))}",))}
        got = {}
        for w, (sql, opt) in ways.items():
            ok, out, qid, err = srv.run(sql, a, *opt)
            got[w] = (ok, out)
        check(all(not ok and code in ("452", "164") for ok, code in got.values()), f"{a} cannot change {k}: {got}")
    for k in ("max_execution_time", "max_memory_usage"):
        got = [srv.run(f"SELECT 1 SETTINGS {k} = {x}", a)[:2] for x in ("0", "DEFAULT", "99999999999")] + [srv.run("SELECT 1", a, f"--{k}=0")[:2]]
        check(all(x in ((False, "452"), (False, "164")) for x in got), f"{a} cannot take the limit {k} away: {got}")
    st, body, _ = srv.http("SELECT getSetting('SQL_mine')", a, SQL_mine="x")
    check(st not in ("200", "no answer") and "Code: 164" in body, f"{a} cannot send a setting of its own making ({st} {body[:120]})")
    # the whole class at once: what the server says this login may change
    free = set(srv.s("SELECT DISTINCT if(alias_for = '', name, alias_for) FROM system.settings WHERE readonly = 0", a).split("\n"))
    shapes = {"database", "default_format", "http_x_clickhouse_format_overrides_output_format", "format", "input_format", "output_format", "compression", "select", "order", "sort", "filter", "limit", "offset", "page", "implicit_table_at_top_level"}
    check("filter" in free and free <= shapes, f"{a} may change {len(free)} settings of the server, and only those that shape a request ({sorted(free - shapes)[:10]})")
    check(srv.run(f"SET profile = 'hyperdx'; SELECT count() FROM {LOGS}", a)[0] is False, f"{a} cannot take another profile")
    # a statement is stopped at its limit: five minutes are not waited for, the profile has three seconds here
    short = render(root)
    users_of(short)["profiles"]["security_read"]["max_execution_time"] = 3
    srv.users(short)
    srv.s("SYSTEM RELOAD USERS")
    t0 = time.time()
    ok, out, _, err = srv.run("SELECT max(sipHash64(number)) FROM numbers(100000000000000)", a)
    check(not ok and out == "159" and time.time() - t0 < 60, f"{a}: a statement is stopped at the limit of the profile ({out}, {time.time() - t0:.0f} s)")
    srv.users(render(root))
    srv.s("SYSTEM RELOAD USERS")
    for sql, codes in ((f"SELECT count() FROM {LOGS} SETTINGS readonly = 0", ("164", "452")), ("SYSTEM FLUSH LOGS", ("497", "164")), (f"INSERT INTO {READS} (User) SELECT 'x' WHERE 0", ("497", "164")),
                       (f"ALTER TABLE {READS} DELETE WHERE 1", ("497", "164")), (f"TRUNCATE TABLE {READS}", ("497", "164")), (f"SELECT count() FROM {READS}", ("497",)), (f"INSERT INTO {LOGS} (Body) SELECT 'x' WHERE 0", ("497", "164")),
                       (f"ALTER TABLE {LOGS} DELETE WHERE 1", ("497", "164")), ("SELECT count() FROM system.query_log", ("497",)), ("SELECT count() FROM default.otel_logs", ("497",)), (f"SYSTEM STOP VIEW {VIEW}", ("497", "164")),
                       ("ALTER USER `security-read-a` VALID UNTIL 'infinity'", ("497", "164"))):
        ok, out, qid, err = srv.run(sql, a)
        check(not ok and out in codes, f"{a}: refused ({out}): {sql[:80]}")
    ok, out, qid, err = srv.run(f"SELECT /* {' ' * 66000} */ count() FROM {LOGS}", a, qid=None)
    check(not ok, f"{a}: a statement longer than max_query_size is refused ({out})")
    ok, out, qid, err = srv.run("SELECT count() FROM merge('krateo_security', '^krateo_security_logs$')", a)
    srv.sync()
    check(not ok or srv.rec(qid), f"{a}: a statement with a table function is refused or recorded ({'accepted' if ok else 'refused, ' + out})")
    b = person(srv, root, "no-profile", profile=False)
    lst = srv.s(doc_sql(root, "login-list") + " FORMAT TSV").splitlines()
    has = {x.split("\t")[0]: x.split("\t")[-1] for x in lst}
    check(has.get(a) == "1" and has.get(b) == "0" and all("1970-01-01" not in x for x in lst), f"the page's list of logins shows which one lacks it, and when each ends ({lst})")
    ok, out, _, err = srv.run(doc_sql(root, "login-end").replace("<person>", "no-profile"))
    check(ok and srv.run("SELECT 1", b)[1] in ("516", "192"), f"the page's statement ends a login at once ({err if not ok else srv.run('SELECT 1', b)[1]})")


def others(srv, root):
    """Every other login of the chart: its rights on the table and on the record."""
    program = [u for u in srv.pws if not u.startswith("security-read-")]
    got = {u: srv.run(f"SELECT Body FROM {LOGS} LIMIT 1", u) for u in program}
    asked = {u: srv.run(f"SELECT Statement FROM {READS} LIMIT 1", u) for u in program}
    put = {u: srv.run(f"INSERT INTO {READS} (User) SELECT 'x' WHERE 0", u) for u in program}
    of_record, into_record = {u for u in program if asked[u][0]}, {u for u in program if put[u][0]}
    tries = {u: [got[u][2], asked[u][2], put[u][2]] for u in program}     # what this test does under the login of a program
    can = {u for u in program if got[u][0]}
    check(can == {"default", "backup"} and {"hyperdx", "security_writer", "app", "security_reader"} <= set(program) - can, f"of {len(program)} logins of the chart only default and backup read a text of the table ({sorted(can)})")
    check(of_record == {"default", "backup", "security_check", "chart_ddl"}, f"who reads the record ({sorted(of_record)})")
    check(into_record == {"default", "security_check", "chart_ddl"}, f"who may add to the record ({sorted(into_record)})")
    for u in ("chart_ddl", "security_check", "backup"):
        bad = []
        for x in (f"ALTER TABLE {READS} DELETE WHERE 1", f"ALTER TABLE {READS} UPDATE User = 'x' WHERE 1", f"TRUNCATE TABLE {READS}", f"DROP TABLE {READS}", f"ALTER TABLE {READS} MODIFY TTL toDateTime(EventTime) + toIntervalDay(1)"):
            r = srv.run(x, u)
            tries[u].append(r[2])
            bad += [x] if r[1] != "497" else []
        check(bad == [], f"{u}: cannot change, empty, drop or shorten the record ({bad})")
    srv.sync()
    for u in ("default", "backup"):
        r = srv.rec(got[u][2])
        check(r and r[-1][0] == "QueryFinish" and r[-1][1] == u, f"{u}: its read is recorded under its name ({[x[:6] for x in r]})")
    missing = [u for u in program if u not in of_record and not any(x[1] == u and x[5] in (497, "497") for x in srv.rec(got[u][2]))]
    check(missing == [], f"refused reads are recorded with their error ({missing})")
    srv.write([(0, "another row", "B")] * 3)
    srv.sync()
    mine = ", ".join(f"'{i}'" for u in program for i in tries[u])
    noise = srv.s(f"SELECT User, Kind, count() FROM {READS} WHERE QueryId NOT IN ({mine}) AND (User IN ('security_check', '') OR (User = 'chart_ddl' AND Kind = 'Select') OR (User = 'security_writer' AND Kind NOT IN ('Select', ''))) GROUP BY ALL FORMAT TSV")
    check(noise == "", f"the routine statements of the chart's programs are not part of the record ({noise!r})")
    ran = srv.s("SELECT uniqExact(extract(log_comment, '^refresh of ([^ ]+)')) FROM system.query_log WHERE user = '' AND type = 'QueryFinish' AND startsWith(log_comment, 'refresh of krateo_security.')")
    check(ran == "3", f"(control) the three views of the chart ran in that time, and the server's log has it ({ran})")
    made = srv.s(f"SELECT count() > 0 FROM {READS} WHERE User = 'chart_ddl' AND Kind = 'Create'")
    check(made == "1", f"what chart_ddl changed is in the record ({made})")
    ok, _, qid, err = srv.run(f"INSERT INTO {CHECK} (checked_at) SELECT now() WHERE 0", "chart_ddl")
    srv.sync()
    check(ok and srv.rec(qid), f"chart_ddl may add to the check table, and that is in the record ({err if not ok else 'recorded'})")
    twice = srv.s(f"SELECT count() - uniqExact(EventTime, QueryId, Event), count() > 20 FROM {READS} FORMAT TSV")
    check(twice == "0\t1", f"no event is there twice after several copies ({twice})")
    r = person(srv, root, "record", role="security_reads_reader")
    x, y = srv.run(f"SELECT count() > 0 FROM {READS}", r), srv.run(f"SELECT count() FROM {LOGS}", r)
    srv.sync()
    lst = srv.run(doc_sql(root, "reads-list") + " FORMAT TSV", r)
    srv.sync()
    check(srv.as_run(lst[2])[1] in (0, "0"), f"(control) the page's list, asked by a login with the profile, is not marked: a column named QueryId is no such value ({srv.as_run(lst[2])[1]})")
    check(lst[0] and len(lst[1].splitlines()) >= 5, f"and the page's list of reads answers to it ({len(lst[1].splitlines())} lines {lst[3] if not lst[0] else ''})")
    check(x[:2] == (True, "1") and y[1] == "497" and srv.rec(x[2]) and srv.rec(y[2]), f"a login with the role security_reads_reader reads the record and not the table, and both tries are recorded ({x[:2]}, {y[:2]})")
    # the two narrow views run with the rights of whoever asks
    srv.pws["view-only"] = "p" + secrets.token_urlsafe(18)
    views = {"krateo_security.v_security_read_log": "Statement", "krateo_security.v_security_reads_check": "missing"}
    # default holds its rights without the grant option, so this login comes from the server's own file, as an operator would add it
    before = (srv.tmp / "users.yaml").read_text()
    more = yaml.safe_load(before)
    more["users"]["view-only"] = {"password_sha256_hex": hashlib.sha256(srv.pws["view-only"].encode()).hexdigest(), "networks": {"ip": ["::1", "127.0.0.1"]}, "profile": "default", "quota": "default",
                                  "grants": [{"query": "GRANT " + ", ".join(f"SELECT ON {v}" for v in views)}]}
    srv._put("users.yaml", yaml.safe_dump(more, sort_keys=True))
    srv.s("SYSTEM RELOAD CONFIG")
    held = srv.run("SHOW GRANTS", "view-only")
    made = [(held[0] and all(v in held[1] for v in views), "", "", f"{held[1]} {held[3]}")]
    tried = {v: (srv.run(f"SELECT {c} FROM {v} LIMIT 1", "view-only")[1], srv.run(f"SELECT {c} FROM {v} LIMIT 1")[0]) for v, c in views.items()}
    check(all(x[0] for x in made) and all(x == ("497", True) for x in tried.values()), f"a login with SELECT on a narrow view alone is refused; (control) default reads it ({tried} {[x[3] for x in made if not x[0]]})")
    srv._put("users.yaml", before)
    srv.s("SYSTEM RELOAD CONFIG")
    del srv.pws["view-only"]


def ends(srv, root):
    c = person(srv, root, "short", seconds=14)
    check(srv.run(f"SELECT count() > 0 FROM {LOGS}", c)[:2] == (True, "1"), f"{c} reads while it is valid")
    script = f"SELECT 'first', count() > 0 FROM {LOGS}; {'SELECT sleep(3) FORMAT Null; ' * 8}SELECT 'second', count() > 0 FROM {LOGS}"
    p = subprocess.run(["docker", "exec", "-e", "CLICKHOUSE_PASSWORD", srv.name, "clickhouse-client", "--user", c, "-q", script], capture_output=True, text=True, env={**os.environ, "CLICKHOUSE_PASSWORD": srv.pws[c]})
    check("first\t1" in p.stdout and "second" not in p.stdout and "Code: 720" in p.stderr, f"a session that is open when the time is over: its next statement is refused ({p.stdout.split()}, {' '.join(p.stderr.split())[:200]})")
    ok, out, _, err = srv.run("SELECT 1", c)
    check(not ok and out in ("516", "720"), f"a new sign-in after the end is refused ({out})")
    check(srv.run("SELECT 1", "security-read-a")[0], "(control) a login whose time is not over still works")
    ok, out, _, err = srv.run(doc_sql(root, "login-stop").replace("<person>", "short"))
    check(ok, f"the page's statement that stops what a login is running is accepted ({err if not ok else ''})")


def restarts(srv, root, on):
    a = "security-read-a"
    _, _, kept, _ = srv.run(f"SELECT 'before the kill', count() FROM {LOGS}", a)
    srv.s("SYSTEM FLUSH LOGS")
    had = srv.rec(kept)
    check(srv.start_again(), "the server is stopped and started again")
    took = srv.sync()
    r = srv.rec(kept)
    check(took is not None and r and r[-1][0] == "QueryFinish", f"a statement from before the restart is in the record after it ({len(had)} rows before, {[x[0] for x in r]})")
    check(srv.run(f"SELECT count() FROM {LOGS}", a)[0], "the login made by hand is still there after the start")
    # the server makes its log table anew when its expiry changes, and keeps the old one under another name
    srv.log_ttl(4)
    _, _, early, _ = srv.run(f"SELECT 'before the two statements', count() FROM {LOGS}", a)
    ok, out, _, err = srv.run(doc_sql(root, "reads-before-restart"))
    check(ok and len(srv.rec(early)) == 2, f"the page's statements before a restart bring the record up to date ({err if not ok else srv.rec(early)})")
    _, _, late, _ = srv.run(f"SELECT 'right before the restart', count() FROM {LOGS}", a)
    subprocess.run(["docker", "restart", "-t", "90", srv.name], check=True, capture_output=True)
    check(srv.ready(), "the server is restarted with another expiry of its own log")
    _, _, qid, _ = srv.run(f"SELECT 'after the rename', count() FROM {LOGS}", a)
    took = srv.sync()
    old = srv.s("SELECT count() FROM system.tables WHERE database = 'system' AND match(name, '^query_log_[0-9]+$')")
    check(old != "0" and took is not None and srv.rec(qid), f"the server renamed its log table ({old} old one) and the record goes on")
    name = srv.s("SELECT name FROM system.tables WHERE database = 'system' AND match(name, '^query_log_[0-9]+$') ORDER BY metadata_modification_time DESC LIMIT 1")
    fill = doc_sql(root, "reads-fill-renamed").replace("<query_log_0>", name)
    # the page's statement needs something to copy: the rows of this statement are taken out first, if a copy of the schedule was faster
    print(f"     measured: the statement before the restart: {'copied by the schedule' if srv.rec(late) else 'in the renamed log'}")
    srv.run(f"ALTER TABLE {READS} DELETE WHERE QueryId = '{late}' SETTINGS mutations_sync = 2")
    where = srv.s(f"SELECT (SELECT count() FROM system.query_log WHERE query_id = '{late}'), (SELECT count() FROM system.{name} WHERE query_id = '{late}') FORMAT TSV")
    before, one, n1, two, n2 = srv.rec(late), srv.run(fill), len(srv.rec(late)), srv.run(fill), len(srv.rec(late))
    check(where == "0\t2" and before == [] and one[0] and two[0] and (n1, n2) == (2, 2), f"a statement in the renamed log is copied by the page's statement, once ({where!r}, {before}, {n1}, {n2} {one[3] if not one[0] else ''})")
    rc, log, ddl = srv.apply(on)
    check(rc == 0 and ddl == "0", f"and the schema applier has nothing to repair (rc {rc}, DDL {ddl})")


def cost(srv, root):
    n = int(os.environ.get("SECURITY_READS_ROWS", "1000000"))
    ok, out, _, err = srv.run("INSERT INTO system.query_log (event_date, event_time, event_time_microseconds, type, user, authenticated_user, query_id, query_kind, query, tables) "
                              "SELECT toDate(t), t, toDateTime64(t, 6), 'QueryFinish', 'app', 'app', toString(generateUUIDv4()), 'Select', concat('SELECT a FROM default.otel_logs WHERE b = ', toString(sipHash64(number)), repeat(' AND c = 1', 60)), ['default.otel_logs'] "
                              f"FROM (SELECT number, now() - (number % 21000) AS t FROM numbers({n}))")
    if not check(ok, f"{n} statements of other logins are planted in six hours of the server's log ({err if not ok else ''})"):
        return
    ok, out, _, err = srv.run("INSERT INTO system.query_log (event_date, event_time, event_time_microseconds, type, user, authenticated_user, query_id, query_kind, query, tables) "
                              "SELECT toDate(t), t, toDateTime64(t, 6), 'QueryFinish', 'app', 'app', toString(number), 'Select', 'SELECT a FROM default.otel_logs', ['default.otel_logs'] "
                              f"FROM (SELECT number, now() - 86400 - (number % 86400) AS t FROM numbers({2 * n}))")
    check(ok, f"and {2 * n} of the two days before ({err if not ok else ''})")
    view = "krateo_security.v_security_read_log"
    ten = "SELECT EventTime, User FROM {} WHERE EventDay >= toDate(now() - INTERVAL 10 MINUTE) AND EventSecond >= now() - INTERVAL 10 MINUTE"
    got = srv.old.plan(ten.format(view), "security_check")
    check(got[0] is False and srv.B.reads_little(got), f"{view}: ten minutes read a small part of the server's log (sealed {got[0]}, {got[1]} of {got[2]} granules)")
    as_made = srv.s(f"SELECT as_select FROM system.tables WHERE database = 'krateo_security' AND name = 'v_security_read_log' FORMAT TSVRaw")
    ok, out, _, err = srv.run(f"CREATE VIEW {view}_planted DEFINER = `security_check` SQL SECURITY DEFINER AS {as_made}")
    red = srv.old.plan(ten.format(view + "_planted"))
    check(ok and red[0] is True and not srv.B.reads_little(red), f"(control) the same view with the rights of a definer is sealed and reads all of it ({err if not ok else red})")
    srv.s(f"DROP VIEW {view}_planted SYNC")
    ok, out, qid, err = srv.run("SELECT missing FROM krateo_security.v_security_reads_check", "security_check")
    srv.s("SYSTEM FLUSH LOGS")
    took = srv.s(f"SELECT max(read_rows) FROM system.query_log WHERE query_id = '{qid}' AND type = 'QueryFinish'")
    check(ok and took.isdigit() and 0 < int(took) * 3 < 3 * n or n < 100000, f"krateo_security.v_security_reads_check: one look reads less than a third of the {3 * n} statements ({took} {err if not ok else ''})")
    # a question about ten minutes reads the part of the server's log that holds them
    rows = {}
    for what, cond in (("ten minutes", "EventDay >= toDate(now() - INTERVAL 10 MINUTE) AND EventSecond >= now() - INTERVAL 10 MINUTE"), ("everything", "1")):
        ok, out, qid, err = srv.run(f"SELECT count() FROM krateo_security.v_security_read_log WHERE {cond}")
        srv.s("SYSTEM FLUSH LOGS")
        rows[what] = int(srv.s(f"SELECT max(read_rows) FROM system.query_log WHERE query_id = '{qid}' AND type = 'QueryFinish'") if ok else -1)
    check(0 < rows["ten minutes"] < max(n // 5, 30000) and rows["everything"] >= n, f"a question to the narrow view about ten minutes reads few rows; (control) one about everything reads them all ({rows})")
    body = srv.s("SELECT as_select FROM system.tables WHERE database = 'krateo_security' AND name = 'rv_security_reads' FORMAT TSVRaw")
    ok, out, qid, err = srv.run(f"SELECT count() FROM ({body})")
    srv.s("SYSTEM FLUSH LOGS")
    m = srv.s(f"SELECT query_duration_ms, read_rows, intDiv(read_bytes, 1000000), intDiv(memory_usage, 1000000) FROM system.query_log WHERE query_id = '{qid}' AND type = 'QueryFinish' FORMAT TSV").split("\t")
    print(f"     measured: one copy over {n} statements: {m} (ms, rows read, MB read, MB memory)")
    t0 = time.time()
    missing = srv.s("SELECT missing FROM krateo_security.v_security_reads_check")
    print(f"     measured: one look of the check over the same statements: {time.time() - t0:.1f} s")
    check(missing == "0" and time.time() - t0 < 60, f"and the check finds nothing missing among them ({missing})")
    check(ok and len(m) == 4 and int(m[0]) < 60000, f"one copy is done well before the next one is due ({err if not ok else m[0] + ' ms'})")


def large(srv, root):
    """Large statements: the state of a copy is printed, and the page's statement with the runbook's condition works."""
    ok, out, _, err = srv.run("INSERT INTO system.query_log (event_date, event_time, event_time_microseconds, type, user, authenticated_user, query_id, query_kind, query) SELECT toDate(now()), now(), now64(6), 'QueryFinish', "
                              "'security-read-big', 'security-read-big', concat('big-', toString(number)), 'Select', repeat(repeat('x', 1000), 50000) FROM numbers(10) SETTINGS max_block_size = 1")
    check(ok, f"(set-up) ten large statements stand in the server's log ({err if not ok else ''})")
    srv.s(f"SYSTEM REFRESH VIEW {VIEW}")
    wait(lambda: srv.s("SELECT status FROM system.view_refreshes WHERE view = 'rv_security_reads'") != "Running", 120)
    time.sleep(5)
    print("     measured: a copy with ten large statements: " + srv.s(f"SELECT status, substring(exception, 1, 200), (SELECT count() FROM {READS} WHERE startsWith(QueryId, 'big-')) FROM system.view_refreshes WHERE view = 'rv_security_reads' FORMAT TSV"))
    srv.run(f"ALTER TABLE {READS} DELETE WHERE startsWith(QueryId, 'big-') SETTINGS mutations_sync = 2")
    fill = doc_sql(root, "reads-fill")
    assert fill.count("WHERE EventDay >= today() - 4 AND ") == 1
    ok, out, _, err = srv.run(fill.replace("WHERE EventDay >= today() - 4 AND ", "WHERE EventDay >= today() - 4 AND length(Statement) < 10000000 AND "))
    n = srv.s(f"SELECT count() FROM {READS} WHERE startsWith(QueryId, 'big-')")
    check(ok and n == "0", f"the page's statement with the runbook's condition copies the others ({err if not ok else n})")
    srv.run("ALTER TABLE system.query_log DELETE WHERE startsWith(query_id, 'big-') SETTINGS mutations_sync = 2")


def switched_off(srv, root):
    off = render(root, on=False)
    rows = int(srv.s(f"SELECT count() FROM {READS}"))
    srv.users(off)
    srv.s("SYSTEM RELOAD USERS")
    t0 = time.time()
    while time.time() - t0 < 60 and srv.run(f"SELECT count() FROM {LOGS}", "security-read-a")[0]:
        time.sleep(1)
    check(not srv.run(f"SELECT count() FROM {LOGS}", "security-read-a")[0], "switched off again: without the role a person's login reads nothing")
    bad = [(x, e) for x in doc_sql(root, "reads-drop-views").split(";\n") for ok, _, _, e in [srv.run(x)] if not ok]
    left = srv.s("SELECT arrayStringConcat(arraySort(groupArray(name)), ',') FROM system.tables WHERE database = 'krateo_security' AND name LIKE '%security_read%'")
    check(bad == [] and left == "krateo_security_reads", f"the page's statements drop the four views, and the record stays ({bad}, {left})")
    rc, log, ddl = srv.apply(off)
    check(srv.run(f"SELECT count() FROM {LOGS}", "security_reader")[0], "switched off: security_reader has its right on the table again")
    check(rc == 0 and ddl == "0" and int(srv.s(f"SELECT count() FROM {READS}")) >= rows, f"the record and its {rows} rows stay, and the schema applier does nothing (rc {rc}, DDL {ddl})")


# --- alert -----------------------------------------------------------------------------------------------------------

def wait(done, limit=60):
    t0 = time.time()
    while time.time() - t0 < limit:
        if done():
            return True
        time.sleep(1)
    return False


def part_alert(B, root):
    srv = Ch(B, render(root, on=False))
    try:
        on = switched_on(B, root, srv)
        if on:
            alerting(srv, root, on)
    finally:
        srv.stop()


def alert_tools(srv, on):
    """(the two alerts, state, look, back, newest, copied, by_hand): what a part that looks at the alerts works with."""
    spec = {x["metadata"]["name"]: x["spec"] for x in on if x["kind"] == "Alert" and x["metadata"]["name"] in (SILENT, SHORT)}
    srv.s("INSERT INTO default.otel_logs (Timestamp, Body) SELECT now64(9) - number, 'an ordinary line' FROM numbers(5)")

    def state(name, where=None, fresh=False):
        """As HyperDX counts: the stored log rows that match. 'quiet', 'fires', or the error, which is neither."""
        cond = where or spec[name]["where"]
        if not fresh:      # 15 minutes after the start are not waited for
            assert cond.count("uptime() > 900") == (name == SILENT), cond[:80]
            cond = cond.replace("uptime() > 900", "uptime() > 0")
        n = srv.s(f"SELECT count() FROM default.otel_logs WHERE ({cond}) AND Timestamp >= now() - INTERVAL 1 HOUR", "hyperdx")
        return "quiet" if n == "0" else "fires" if n == "5" else n

    def look():
        """One more row of the check table, by the view itself. checked_at has whole seconds: a second row in the same one would be as new as the first, so the next second is waited for."""
        if not wait(lambda: srv.s(f"SELECT now() > maxIf(checked_at, checked_at <= now()) FROM {CHECK}") == "1", 5):
            return False
        n = int(srv.s(f"SELECT count() FROM {CHECK}"))
        srv.s("SYSTEM FLUSH LOGS")
        srv.s(f"SYSTEM REFRESH VIEW {CHECKER}")
        return wait(lambda: int(srv.s(f"SELECT count() FROM {CHECK}")) > n)

    def back(minutes, *columns):
        """An hour is not waited for: the times in the check table are set back. 1970 stays 1970."""
        for c in columns:
            ok, _, _, err = srv.run(f"ALTER TABLE {CHECK} UPDATE {c} = {c} - INTERVAL {minutes} MINUTE WHERE {c} > toDateTime(0) SETTINGS mutations_sync = 2")
            check(ok, f"(set-up) {c} is set back {minutes} minutes {err if not ok else ''}")

    def newest():
        return srv.s(f"SELECT copied_at > now() - INTERVAL 10 MINUTE, log_at > now() - INTERVAL 10 MINUTE, period_days, expected_days FROM {CHECK} ORDER BY checked_at DESC LIMIT 1 FORMAT TSV")

    def copied():
        return srv.s("SELECT toString(last_success_time) FROM system.view_refreshes WHERE database = 'krateo_security' AND view = 'rv_security_reads'")

    def by_hand(view):
        """Only this test runs the view from here on: a run of its schedule between two steps would change what the second one sees. The schema applier goes by the view's comment, which stays."""
        ok, _, _, err = srv.run(f"ALTER TABLE {view} MODIFY REFRESH EVERY 1 YEAR APPEND")
        check(ok, f"(set-up) {view} runs when it is asked to {err if not ok else ''}")

    return spec, state, look, back, newest, copied, by_hand


def alerting(srv, root, on):
    spec, state, look, back, newest, copied, by_hand = alert_tools(srv, on)

    # 1. it works, and nobody has read anything
    by_hand(VIEW)
    by_hand(CHECKER)
    srv.s(f"SYSTEM REFRESH VIEW {VIEW}")
    wait(lambda: copied().startswith("20"))
    check(look() and newest() == "1\t1\t732\t732", f"the check table says: copied just now, the server's log is written, 732 days of 732 ({newest()!r})")
    nobody = srv.s(f"SELECT count() FROM {READS} WHERE startsWith(User, 'security-read-')")
    check(nobody == "0" and (state(SILENT), state(SHORT)) == ("quiet", "quiet"), f"no person has read anything ({nobody}) and the copy runs: both alerts are quiet ({state(SILENT)}, {state(SHORT)})")
    named = [x["spec"]["where"] for x in on if x["kind"] == "Alert" and "krateo_security" in x["spec"].get("where", "")]
    asked = [srv.run(f"SELECT count() FROM default.otel_logs WHERE ({w})", "hyperdx") for w in named]
    srv.sync()
    check(asked and all(x[0] for x in asked) and srv.s(f"SELECT count() FROM {READS} WHERE User = 'hyperdx'") == "0", f"the looks of the alerts do not count as reads, also of the {len(asked)} that name the table ({[x[3] for x in asked if not x[0]]})")
    back(50, "copied_at", "log_at")
    check(state(SILENT) == "quiet", f"the last good copy is 50 minutes old: {state(SILENT)}, want quiet")
    back(11, "copied_at", "log_at")
    check(state(SILENT) == "fires", f"61 minutes old: {state(SILENT)}, want fires")
    up = srv.s("SELECT uptime()")
    check(int(up) < 900 and state(SILENT, fresh=True) == "quiet", f"in the first 15 minutes after a start the age does not count ({up} s, {state(SILENT, fresh=True)})")
    check(look() and state(SILENT) == "quiet", "quiet again with the next good look")

    # 2. an hour without a good copy, and what is copied by hand after it
    a = person(srv, root, "a")
    check(srv.run(f"DROP VIEW {VIEW} SYNC")[0] and look() and newest().startswith("0\t1\t"), f"(set-up) the view that copies is not there, and the check says so ({newest()!r})")
    check(state(SILENT) == "quiet", "less than an hour after the last good copy: quiet")
    back(61, "copied_at")
    check(look() and state(SILENT) == "fires", f"after an hour, while the check still runs: {state(SILENT)}, want fires")
    ok, out, qid, err = srv.run(f"SELECT count() FROM {LOGS}", a)
    srv.s("SYSTEM FLUSH LOGS")
    check(ok and srv.rec(qid) == [], f"(set-up) there is a statement to copy by hand ({err})")
    fill = doc_sql(root, "reads-fill")
    first, n1 = srv.run(fill), len(srv.rec(qid))
    second, n2 = srv.run(fill), len(srv.rec(qid))
    check(first[0] and second[0] and (n1, n2) == (2, 2), f"the page's statement copies it by hand, and a second run adds nothing ({n1}, {n2} {first[3]} {second[3]})")
    rc, log, ddl = srv.apply(on)
    check(rc == 0 and ddl == "1", f"the schema applier makes the view again (rc {rc}, DDL {ddl})")
    by_hand(VIEW)
    took = srv.sync()
    check(took is not None and look() and state(SILENT) == "quiet" and len(srv.rec(qid)) == 2, f"quiet again, and the copied statement is there once ({took} s, {state(SILENT)})")

    # 3. a copy that fails, and one that is stopped
    good = copied()
    moved = srv.run(f"RENAME TABLE {READS} TO krateo_security.away", "default", "--check_table_dependencies=0")
    time.sleep(2)     # the time of a good copy has whole seconds
    srv.s(f"SYSTEM REFRESH VIEW {VIEW}")
    failed = wait(lambda: srv.s("SELECT count() FROM system.view_refreshes WHERE database = 'krateo_security' AND view = 'rv_security_reads' AND exception != ''") == "1")
    check(moved[0] and failed and copied() == good, f"a copy that fails is not counted as a good one ({good}, {copied()} {moved[3] if not moved[0] else ''})")
    srv.run(f"RENAME TABLE krateo_security.away TO {READS}", "default", "--check_table_dependencies=0")
    check(srv.sync() is not None, "with its table back it copies again")
    srv.s(f"SYSTEM STOP VIEW {VIEW}")
    look()
    back(61, "copied_at")
    check(state(SILENT) == "fires", f"the copying view is stopped and its last good copy an hour old: {state(SILENT)}, want fires")
    check(srv.run(f"SYSTEM START VIEW {VIEW}")[0] and srv.sync() is not None and look() and state(SILENT) == "quiet", "started with the runbook's statement: quiet again")

    # 4. only the server's log stands still
    back(61, "log_at")
    check(state(SILENT) == "fires", f"the copy runs, and the server's log has had no new line for an hour: {state(SILENT)}, want fires")
    check(look() and state(SILENT) == "quiet", "quiet again with a new line")

    # 4b. a row with a time ahead of the clock does not count
    back(61, "copied_at", "log_at")
    srv.s(f"INSERT INTO {CHECK} (checked_at, copied_at, log_at, expiry, period_days, expected_days) SELECT now() + INTERVAL 300 DAY AS t, t, t, 'x', 732, 732")
    bounds = " WHERE checked_at <= now() AND copied_at <= checked_at + INTERVAL 1 MINUTE AND log_at <= checked_at + INTERVAL 1 MINUTE"
    assert spec[SILENT]["where"].count(bounds) == 1
    check(state(SILENT) == "fires" and state(SILENT, spec[SILENT]["where"].replace(bounds, "")) == "quiet", f"an hour without a copy, and a check row with a time ahead of the clock: {state(SILENT)}, want fires; (control) without the bounds on the time it is quiet")
    srv.s(f"ALTER TABLE {CHECK} DELETE WHERE checked_at > now() SETTINGS mutations_sync = 2")
    check(srv.sync() is not None and look() and state(SILENT) == "quiet", "quiet again with the next good look")

    # 4c. the record differs from the server's log
    body = srv.s("SELECT as_select FROM system.tables WHERE database = 'krateo_security' AND name = 'rv_security_reads' FORMAT TSVRaw")
    ok, _, changed, err = srv.run(f"ALTER TABLE {VIEW} MODIFY QUERY {body.replace('WHERE ', 'WHERE 0 AND ', 1)}", "chart_ddl")
    check(ok, f"(set-up) the view that copies has another query ({err if not ok else ''})")
    planted = str(uuid.uuid4())     # a statement of 20 minutes ago: the check does not ask for what is younger than five minutes before the last copy
    ok, _, _, err = srv.run("INSERT INTO system.query_log (event_date, event_time, event_time_microseconds, type, user, authenticated_user, query_id, query_kind, query, tables) "
                            f"SELECT toDate(t), t, toDateTime64(t, 6), 'QueryFinish', 'security-read-a', 'security-read-a', '{planted}', 'Select', 'SELECT 1', [] FROM (SELECT now() - INTERVAL 20 MINUTE AS t)")
    check(ok, f"(set-up) a read of 20 minutes ago stands in the server's log ({err if not ok else ''})")
    was = copied()
    time.sleep(2)
    srv.s(f"SYSTEM REFRESH VIEW {VIEW}")
    check(wait(lambda: copied() != was) and look() and newest().startswith("1\t1\t"), f"(set-up) the times of the check are fresh ({newest()!r})")
    missing = lambda: srv.s(f"SELECT missing FROM {CHECK} ORDER BY checked_at DESC LIMIT 1")
    check(missing() == "1" and state(SILENT) == "fires", f"the record differs from the server's log, and the alert says so at once ({missing()}, {state(SILENT)}, want fires)")
    who = srv.s(f"SELECT User, Kind FROM krateo_security.v_security_read_log WHERE QueryId = '{changed}' AND Event = 'QueryFinish' FORMAT TSV")
    check(who == "chart_ddl\tAlter", f"the change of the view is in the server's log under its login ({who!r})")
    srv.s(f"DROP VIEW {VIEW} SYNC")
    rc, log, ddl = srv.apply(on)
    by_hand(VIEW)
    check(rc == 0 and srv.sync() is not None and look() and missing() == "0" and state(SILENT) == "quiet" and srv.rec(planted) and srv.rec(changed), f"made again by the schema applier it copies both, and the alert is quiet ({missing()}, {state(SILENT)})")

    # 4c, second: a row that differs in its text
    empty = re.sub(r"\bStatement,", "'' AS Statement,", body, count=1)
    ok, _, _, err = srv.run(f"ALTER TABLE {VIEW} MODIFY QUERY {empty}", "chart_ddl")
    check(ok and empty != body, f"(set-up) the view that copies has another query (second) ({err if not ok else ''})")
    planted = str(uuid.uuid4())
    srv.run("INSERT INTO system.query_log (event_date, event_time, event_time_microseconds, type, user, authenticated_user, query_id, query_kind, query, tables) "
            f"SELECT toDate(t), t, toDateTime64(t, 6), 'QueryFinish', 'security-read-a', 'security-read-a', '{planted}', 'Select', 'SELECT 2', [] FROM (SELECT now() - INTERVAL 20 MINUTE AS t)")
    was = copied()
    time.sleep(2)
    srv.s(f"SYSTEM REFRESH VIEW {VIEW}")
    check(wait(lambda: copied() != was) and look() and [x[6] for x in srv.rec(planted)] == [""], f"(set-up) the row in the record differs in its text ({srv.rec(planted)})")
    check(missing() not in ("0", "") and state(SILENT) == "fires", f"and the alert says so ({missing()}, {state(SILENT)}, want fires)")
    srv.s(f"DROP VIEW {VIEW} SYNC")
    rc, log, ddl = srv.apply(on)
    by_hand(VIEW)
    check(rc == 0 and srv.sync() is not None and look() and missing() == "0" and state(SILENT) == "quiet" and sorted(x[6] for x in srv.rec(planted)) == ["", "SELECT 2"], f"made again it writes the right row beside the wrong one, and the alert is quiet ({missing()}, {state(SILENT)}, {srv.rec(planted)})")

    # 4d. the server's count of failed writes
    for now_, want in ((2, "fires"), (0, "quiet"), (5, "quiet")):
        srv.s(f"TRUNCATE TABLE {CHECK}")
        srv.s(f"INSERT INTO {CHECK} (checked_at, copied_at, log_at, flush_errors) SELECT now() - INTERVAL 3 HOUR, now() - INTERVAL 3 HOUR, now() - INTERVAL 3 HOUR, 5 UNION ALL SELECT now(), now(), now(), {now_}")
        check(state(SILENT) == want, f"5 failed writes three hours ago and {now_} now (a start sets the counter to 0): {state(SILENT)}, want {want}")
    srv.s(f"TRUNCATE TABLE {CHECK}")
    check(look() and look() and state(SILENT) == "quiet", f"quiet when the last hour has no such rise (the older rows are taken away here): {state(SILENT)}")

    # 4e. the rows both alerts count are stored log rows
    back(61, "copied_at", "log_at")
    srv.s("TRUNCATE TABLE default.otel_logs")
    check((state(SILENT), state(SHORT)) == ("quiet", "quiet"), "(set-up) no stored log row, and so nothing to count")
    srv.s("INSERT INTO default.otel_logs (Timestamp, Body) SELECT now64(9) - number, 'an ordinary line' FROM numbers(5)")
    check(state(SILENT) == "fires" and look() and state(SILENT) == "quiet", f"with stored rows it fires, and is quiet with the next look ({state(SILENT)})")

    # 5. the expiry
    ttl = f"ALTER TABLE {READS} MODIFY TTL toDateTime(EventTime) + "
    for what, sql, want in (("100 days", ttl + "toIntervalDay(100)", "fires"), ("731 days", ttl + "toIntervalDay(731)", "fires"), ("800 days", ttl + "toIntervalDay(800)", "quiet"), ("another form", ttl + "toIntervalHour(48)", "fires"),
                            ("no expiry", f"ALTER TABLE {READS} REMOVE TTL", "quiet"), ("732 days", ttl + "toIntervalDay(732)", "quiet")):
        ok, _, _, err = srv.run(sql)
        seen = look()
        check(ok and seen and state(SHORT) == want, f"the record's expiry is {what}: {state(SHORT)}, want {want} ({newest()!r} {err if not ok else ''})")

    # 6. no new row of the check, and an empty check table
    check(srv.run(f"DROP VIEW {CHECKER} SYNC")[0] and state(SILENT) == "quiet", "the view that checks is not there: quiet at first")
    back(61, "copied_at", "log_at")
    check(state(SILENT) == "fires", f"an hour without a new row: {state(SILENT)}, want fires")
    srv.s(f"TRUNCATE TABLE {CHECK}")
    check((state(SILENT), state(SHORT)) == ("quiet", "quiet"), f"an empty check table, younger than an hour: quiet ({state(SILENT)}, {state(SHORT)})")
    young, rest = spec[SILENT]["where"].split(") = 0,", 1)
    assert young.count("INTERVAL 1 HOUR") == 1
    old = state(SILENT, young.replace("INTERVAL 1 HOUR", "INTERVAL 1 SECOND") + ") = 0," + rest)
    check(old == "fires", f"the same with a table older than the limit (set to one second here): {old}, want fires")

    # 7. the texts of the two alerts
    texts = load(root / "tests/runbook-queries-docker.py")
    for n in (SILENT, SHORT):
        for field in ("description", "runbook"):
            qs, sts, missed = texts.queries(spec[n][field])
            bad = [(s[:80], r[3]) for s in [texts.fill(x) for x in [*qs, *sts]] for r in [srv.run(s)] if not r[0]]
            check(not bad and missed == 0 and (field == "description" or qs), f"{n}: the {len(qs)} queries and {len(sts)} statements of its {field} are accepted ({bad})")
    ok, _, _, err = srv.run(f"SELECT checked_at, copied_at, log_at FROM {CHECK} ORDER BY checked_at DESC LIMIT 24", "exec_reader")
    check(ok, f"exec_reader may ask the check table ({err if not ok else ''})")


# --- backup ----------------------------------------------------------------------------------------------------------

def digest(ask, table, cut=None):
    extra = ", Source, Class" if table == LOGS else ""
    return ask(f"SELECT count(), sum(cityHash64(toString(tuple(*{extra})))) FROM {table}" + (f" WHERE EventTime <= toDateTime64('{cut}', 6, 'UTC')" if cut else "") + " FORMAT TSV")


def part_backup(B, root):
    lab = load(root / "charts/krateo-store-backup/tests/lab.py")
    L = lab.Lab(user="backup")
    srv = new = None
    bare = f"ch-bare-{uuid.uuid4().hex[:8]}"
    try:
        lab.ensure_s3cli()
        lab.sh("docker", "network", "create", L.net)
        L.created.append(("network", L.net))
        lab.sh("docker", "run", "-d", "--name", L.s3, "--network", L.net, "-p", "127.0.0.1::9000", "--tmpfs", "/data", "-e", "MINIO_BROWSER=off", "-e", f"MINIO_ROOT_USER={L.root_key}", "-e", f"MINIO_ROOT_PASSWORD={L.root_secret}", lab.MINIO, "server", "/data")
        L.created.append(("container", L.s3))
        srv = Ch(B, render(root, on=False), name=L.srv, net=L.net)
        L.user_pw = srv.pws["backup"]
        for _ in range(60):
            if L.aws("s3api", "create-bucket", "--bucket", lab.BUCKET, check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            check(False, "the made-up object store answers")
            return
        on = switched_on(B, root, srv)
        if not on:
            return
        a = person(srv, root, "a")
        # ages inside each class's period, one of them close to its end
        ok, out, _, err = srv.write([(1, "A 1", "A"), (100, "A 100", "A"), (400, "A 400", "A"), (700, "A 700", "A"), (1, "B 1", "B"), (100, "B 100", "B"), (170, "B 170", "B")])
        check(ok, f"rows of both classes are planted ({err if not ok else ''})")
        ok, out, _, err = srv.run(f"INSERT INTO {READS} SELECT now64(6) - toIntervalDay(d), 'QueryFinish', 'security-read-x', 'security-read-x', toString(d), 'Select', 'an old statement', d, d, 0, map('filter', 'made up'), 'an old statement WHERE made up', 0 FROM (SELECT arrayJoin([10, 300, 700]) AS d)")
        check(ok, f"and old rows of the record ({err if not ok else ''})")
        srv.run(f"SELECT Body FROM {LOGS}", a)
        srv.sync()
        sets = doc_yaml(root, "backup-values")["sets"]
        check(len(sets) == 1 and sets[0]["retentionDays"] == 35 and sets[0]["fullEvery"] == "7d" and sets[0]["schedule"].split()[2:] == ["*", "*", "*"], f"the page's set: one, every day, 35 days ({sets})")
        docs = L.render(L.sets_values(sets + [{**{k: v for k, v in sets[0].items() if k != "tables"}, "name": "whole", "databases": ["krateo_security"]}]))
        rc, outs, line = L.run(docs, "security")
        check(rc == 0 and line and line["result"] == "success" and line["kind"] == "full", f"the login backup makes the full backup of both tables with the rights it has ({line}; {outs[-1][2][-300:] if rc else ''})")
        srv.write([(2, "written after the full backup", "A")])
        srv.run(f"SELECT count() FROM {LOGS}", a)
        srv.sync()
        cut = srv.s(f"SELECT toString(max(EventTime)) FROM {READS}")
        want = {LOGS: digest(srv.s, LOGS), READS: digest(srv.s, READS, cut)}
        rc, outs, line2 = L.run(docs, "security")
        if not check(rc == 0 and line2 and line2["kind"] == "incremental", f"and the incremental one ({line2}; {outs[-1][2][-300:] if rc else ''})"):
            return
        chain, bid = line["backup_id"], line2["backup_id"]
        meta = json.loads(L.get(f"pre/security/{chain}/{bid}/metadata.json"))
        check(set(meta["tables"]) == {LOGS, READS} and str(meta["tables"][LOGS]["rows_after"]) == want[LOGS].split("\t")[0] == "9", f"metadata.json counts both tables ({ {k: v['rows_after'] for k, v in meta['tables'].items()} }, expected {want})")
        rc, outs, line3 = L.run(docs, "whole")
        text = " ".join(o for _, _, o in outs)
        check(rc != 0 and bool(line3) and line3["result"] == "failed" and ("ACCESS_DENIED" in text or "497" in text), f"(control) the whole database instead of the two tables is refused for missing rights ({line3})")
        src = f"S3('{L.endpoint}/{lab.BUCKET}/pre/security/{chain}/{bid}', '{L.root_key}', '{L.root_secret}')"
        ok, out, _, err = srv.run(f"RESTORE TABLE {LOGS} AS krateo_security.copy FROM {src}", "backup")
        check(not ok and out == "497", f"(control) backup cannot restore ({out})")
        srv.sync()
        half = len(L.root_secret) // 2
        check(srv.s(f"SELECT count() FROM {READS} WHERE position(Statement, concat({q(L.root_secret[:half])}, {q(L.root_secret[half:])})) > 0") == "0", "the key of the object store is not in the record")
        seen = srv.s(f"SELECT countIf(Kind = 'Backup') > 0 FROM {READS} WHERE User = 'backup'")
        check(seen == "1", f"the backup itself is recorded as a read by backup ({seen})")

        # an empty server: nothing of the chart
        subprocess.run(["docker", "run", "-d", "--name", bare, "--network", L.net, "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", lab.SERVER], check=True, capture_output=True)

        def ask(sql):
            p = subprocess.run(["docker", "exec", bare, "clickhouse-client", "-q", sql], capture_output=True, text=True)
            return p.stdout.strip() if p.returncode == 0 else "ERR " + " ".join(p.stderr.split())[:300].replace(L.root_secret, "***")
        for _ in range(120):
            if ask("SELECT 1") == "1":
                break
            time.sleep(1)
        ask("CREATE DATABASE krateo_security")
        r = ask(f"RESTORE TABLE {LOGS}, TABLE {READS} FROM {src}")
        check("RESTORED" in r, f"an empty server: both tables are restored from the incremental backup alone ({r})")
        for t in (LOGS, READS):
            got = digest(ask, t, cut if t == READS else None)
            check(got == want[t], f"an empty server: {t} has the same rows, computed columns included ({got!r}, source {want[t]!r})")
        check(ask(f"SELECT Class, count() FROM {LOGS} GROUP BY Class ORDER BY Class FORMAT TSV") == "A\t6\nB\t3", f"an empty server: the classes are as they were ({ask(f'SELECT Class, count() FROM {LOGS} GROUP BY Class ORDER BY Class FORMAT TSV')!r})")

        # a new platform: the chart's users and schema first, then the rows, in the order of the README of krateo-store-backup
        new = Ch(B, on, net=L.net)
        if not check(new.ready(), "a new platform: ClickHouse answers"):
            return
        new.s("SYSTEM FLUSH LOGS")
        rc, log, _ = new.apply(on)
        check(rc == 0, f"a new platform: the schema applier makes the tables and views (rc {rc})")
        readme = re.findall(r"^-- BEGIN expiry-([a-z]+)\n(.*?)\n-- END", (root / "charts/krateo-store-backup/README.md").read_text(), re.S | re.M)
        check([k for k, _ in readme] == ["hold", "restore", "renew", "wait", "check", "start"], f"the README of krateo-store-backup has its six steps in this order ({[k for k, _ in readme]})")
        for t in (LOGS, READS):
            bad = []
            for k, sql in readme:
                if k == "check" and t == LOGS:
                    sql = doc_sql(root, "restore-check")
                sql = sql.replace("default.krateo_audit", t).replace("'default'", "'krateo_security'").replace("'krateo_audit'", q(t.split(".")[1])).replace("<days>", "732")
                sql = re.sub(r"S3\('<url>', '<read key>', '<read secret>'\)", lambda m: src, sql)
                for one in [x for x in sql.split(";\n") if x.strip()]:
                    for _ in range(60):
                        ok, out, _, err = new.run(one)
                        if not ok or k != "wait" or out == "0":
                            break
                        time.sleep(1)
                    if not ok or (k == "wait" and out != "0") or (k == "check" and (out.split("\t")[0] != "0" or out.split("\t")[1] == "0")):
                        bad.append((k, out, err.replace(L.root_secret, "***")))
            ok, out, _, err = new.run(f"OPTIMIZE TABLE {t} FINAL")
            check(bad == [] and ok, f"a new platform: the operator restores {t} as default with the README's steps, and no old date is left ({bad} {err if not ok else ''})")
        check(digest(new.s, LOGS) == want[LOGS], f"a new platform: the same rows of the table after the expiry ran ({digest(new.s, LOGS)!r}, source {want[LOGS]!r})")
        ids = "SELECT count(), sum(cityHash64(toString(tuple(*)))) FROM {} WHERE EventTime <= toDateTime64('{}', 6, 'UTC') AND User IN ('security-read-a', 'security-read-x') FORMAT TSV"
        x, y = new.s(ids.format(READS, cut)), srv.s(ids.format(READS, cut))
        check(x == y and not x.startswith(("0\t", "ERR")), f"a new platform: the same rows of the record about persons ({x!r}, source {y!r})")
        new.pws[a] = srv.pws[a]
        check(not new.run("SELECT 1", a)[0], "a new platform: the login of a person did not come with the backup")
        d = person(new, root, "d")
        ok, out, qid, err = new.run(f"SELECT count() FROM {LOGS}", d)
        took = new.sync()
        check((ok, out) == (True, "9") and took is not None and new.rec(qid), f"a new platform: a new login reads the restored rows and is recorded ({out}, {took} s)")
        new.s(f"SYSTEM REFRESH VIEW {CHECK_VIEW}")
        t0, n = time.time(), "0"
        while time.time() - t0 < 60 and n in ("0", "1970-01-01 00:00:00"):
            time.sleep(2)
            n = new.s("SELECT max(last_row) FROM default.security_log_check")
        check(re.match(r"20\d\d-", n), f"a new platform: the check of the sources sees the restored rows ({n})")
    finally:
        for s in (srv, new):
            if s:
                s.stop()
        subprocess.run(["docker", "rm", "-f", "-v", bare], capture_output=True)
        L.stop()


def main():
    argv = sys.argv[1:]
    parts = ALL_PARTS
    if "--part" in argv:
        i = argv.index("--part")
        parts = (argv[i + 1],)
        del argv[i:i + 2]
        if parts[0] not in ALL_PARTS:
            raise SystemExit(f"--part is one of {ALL_PARTS}")
    root = pathlib.Path((argv or ["."])[0]).resolve()
    B = load(root / "tests/billing-views-docker.py")
    for p in parts:
        print(f"--- {p}", flush=True)
        {"render": part_render, "reads": part_reads, "alert": part_alert, "backup": part_backup}[p](B, root)
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
