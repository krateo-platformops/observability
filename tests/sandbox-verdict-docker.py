#!/usr/bin/env python3
"""GET /sandbox-verdict on the pinned ClickHouse, with this checkout's rendered users and HTTP handlers.

What it holds (docs/sandbox-verdict.md is the contract):
  1. Render (helm template, default values): the handler rule is next to /events, before the catch-all `/`
     rule that stays last; it is a predefined_query_handler on GET /sandbox-verdict whose query is
     charts/krateo-observability/files/sandbox-verdict.sql, byte for byte; the OpenAPI document
     (files/sandbox-verdict.openapi.yaml) names exactly the four `param_*` parameters the statement's typed
     placeholders take, and it is a valid OpenAPI 3 document.
  2. Start clickhouse/clickhouse-server:26.10.3.7 with the rendered users.d (every user, the sandbox_reader
     profile, the row filter) and the rendered http_handlers, create otel_metrics_gauge / _sum / _histogram with the
     ClickHouse exporter's DDL, and call the REAL handler over HTTP as sandbox-reader with basic auth, planted
     rows and an explicit expected verdict and reason list per case, each answer ONE row and valid against the
     OpenAPI response schema:
       pending, never an early pass, while every criterion is met and the deadline is ahead; pass from the deadline;
       pending (zero rows, before the deadline); fail (zero rows, after it); counter_stopped (a counter whose last point is
       older than 1.5 intervals before the deadline; the boundary at 89 s and 91 s); declared_missing; unit_mismatch;
       kind_mismatch (a counter sent as a gauge, a cumulative sum, a wrong krateo.usage.kind attribute, a
       histogram under krateo.usage.*); undeclared_metric (also in a histogram); health_missing; health_not_ok
       (the latest value-1 row per component wins, either way round; a value-0 row is ignored); counter gaps
       and a missing interval; rows outside the time window; another run's and another blueprint's rows (and rows with no krateo.blueprint) never
       affect the verdict; invalid_request (empty declared, 201 entries, a bad kind, a deadline too far, an
       empty run id and blueprint) and a malformed or missing parameter, which is an HTTP error and never a pass.
  3. Grant scope and limits: sandbox-reader reads only the three metric tables, sees only krateo.usage.*
     histogram rows (the row filter), while other users see all of them; it cannot read any other table, write,
     create or alter; the profile's limits are in force and its constraints refuse a raise.

Needs docker, helm with the chart's subchart vendored under charts/ (nothing is downloaded), PyYAML, jsonschema and openapi-spec-validator (the workflow pins both libraries).
Run: python3 tests/sandbox-verdict-docker.py [repo-root]
     --render-only   step 1 only (no docker; the OpenAPI document is validated only if the libraries are present)
     --self-test     the helpers' own controls (no docker, no helm)
Exit 0 = every check passed, 1 = at least one did not.
"""
import base64
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
from free_ports import free_port  # noqa: E402  (tests take their ports from one helper)
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

CHART = "charts/krateo-observability"
IMAGE = "clickhouse/clickhouse-server:26.10.3.7"  # SELECT version() on a production cluster (since 2026-11-11)
SQL_FILE = f"{CHART}/files/sandbox-verdict.sql"
OAS_FILE = f"{CHART}/files/sandbox-verdict.openapi.yaml"
USER = "sandbox-reader"
SVC = "bp-a"  # the blueprint the planted rows carry (resource attribute krateo.blueprint)
APP = "sandbox-adapter"  # the service.name they carry: not what the handler matches
DEFAULT_OPEN_VAR = "CLICKHOUSE_USER_DEFAULT_SHA256_OPEN"

failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)
    return ok


def info(msg):
    print("     " + msg, flush=True)


# --- the exporter's DDL (opentelemetry-collector-contrib clickhouseexporter, the tables the node collectors create) ----

_COMMON = """
    ResourceAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    ResourceSchemaUrl String CODEC(ZSTD(1)),
    ScopeName String CODEC(ZSTD(1)),
    ScopeVersion String CODEC(ZSTD(1)),
    ScopeAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    ScopeDroppedAttrCount UInt32 CODEC(ZSTD(1)),
    ScopeSchemaUrl String CODEC(ZSTD(1)),
    ServiceName LowCardinality(String) CODEC(ZSTD(1)),
    MetricName String CODEC(ZSTD(1)),
    MetricDescription String CODEC(ZSTD(1)),
    MetricUnit String CODEC(ZSTD(1)),
    Attributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    StartTimeUnix DateTime64(9) CODEC(Delta, ZSTD(1)),
    TimeUnix DateTime64(9) CODEC(Delta, ZSTD(1)),
"""
_EXEMPLARS = """
    Exemplars Nested (
        FilteredAttributes Map(LowCardinality(String), String),
        TimeUnix DateTime64(9),
        Value Float64,
        SpanId String,
        TraceId String
    ) CODEC(ZSTD(1)),
"""
_TAIL = """
) ENGINE = MergeTree
PARTITION BY toDate(TimeUnix)
ORDER BY (ServiceName, MetricName, Attributes, toUnixTimestamp64Nano(TimeUnix))
"""
DDL = {
    "otel_metrics_gauge": "CREATE TABLE default.otel_metrics_gauge (" + _COMMON + "    Value Float64 CODEC(ZSTD(1)),\n"
                          "    Flags UInt32 CODEC(ZSTD(1)),\n" + _EXEMPLARS.rstrip().rstrip(",") + _TAIL,
    "otel_metrics_sum": "CREATE TABLE default.otel_metrics_sum (" + _COMMON + "    Value Float64 CODEC(ZSTD(1)),\n"
                        "    Flags UInt32 CODEC(ZSTD(1)),\n" + _EXEMPLARS +
                        "    AggregationTemporality Int32 CODEC(ZSTD(1)),\n    IsMonotonic Bool CODEC(Delta, ZSTD(1))" + _TAIL,
    "otel_metrics_histogram": "CREATE TABLE default.otel_metrics_histogram (" + _COMMON +
                              "    Count UInt64 CODEC(Delta, ZSTD(1)),\n    Sum Float64 CODEC(ZSTD(1)),\n"
                              "    BucketCounts Array(UInt64) CODEC(ZSTD(1)),\n    ExplicitBounds Array(Float64) CODEC(ZSTD(1)),\n"
                              + _EXEMPLARS + "    Flags UInt32 CODEC(ZSTD(1)),\n    Min Float64 CODEC(ZSTD(1)),\n"
                              "    Max Float64 CODEC(ZSTD(1)),\n    AggregationTemporality Int32 CODEC(ZSTD(1))" + _TAIL,
    # Stand-ins for tables the user must not read, so a refusal is ACCESS_DENIED and never UNKNOWN_TABLE.
    "otel_metrics_exponential_histogram": "CREATE TABLE default.otel_metrics_exponential_histogram (x UInt8) ENGINE = MergeTree ORDER BY x",
    "otel_metrics_summary": "CREATE TABLE default.otel_metrics_summary (x UInt8) ENGINE = MergeTree ORDER BY x",
}


# --- helpers -----------------------------------------------------------------------------------------------------

def ch_ts(t):
    return t.strftime("%Y-%m-%d %H:%M:%S.%f")


def lit(declared):
    """The ClickHouse literal for Array(Tuple(String, String, String)) that param_declared carries."""
    esc = lambda s: s.replace("\\", "\\\\").replace("'", "\\'")
    return "[" + ",".join("(" + ",".join("'" + esc(x) + "'" for x in t) + ")" for t in declared) + "]"


def row(table, run, svc, name, unit, kind, ts, value=1.0, interval="60", attrs=None, res=None, metric=None,
        temporality=2, monotonic=True):
    """One planted row of the exporter's schema. `metric` overrides the full MetricName (default krateo.usage.<name>)."""
    # `svc` is the BLUEPRINT (resource attribute krateo.blueprint, which the host gateway stamps); the service name the rows
    # carry is a fixed one that the handler does not read.
    r = {"ResourceAttributes": {"krateo.sandbox.run_id": run, "krateo.blueprint": svc, "service.name": APP,
                                **({"krateo.usage.interval": interval} if interval else {}), **(res or {})},
         "ServiceName": APP, "MetricName": metric or f"krateo.usage.{name}", "MetricUnit": unit,
         "Attributes": {"krateo.usage.kind": kind, "krateo.resource.id": "r1", **(attrs or {})},
         "StartTimeUnix": ch_ts(ts), "TimeUnix": ch_ts(ts)}
    if table == "otel_metrics_histogram":
        r.update({"Count": 1, "Sum": value, "BucketCounts": [1], "ExplicitBounds": [], "AggregationTemporality": 1})
    else:
        r["Value"] = value
        if table == "otel_metrics_sum":
            r.update({"AggregationTemporality": temporality, "IsMonotonic": monotonic})
    return (table, r)


def health(run, svc, component, status, ts, value=1.0):
    t, r = row("otel_metrics_gauge", run, svc, "", "1", "", ts, value, interval="", metric="krateo.service.health.status")
    r["Attributes"] = {"krateo.health.component": component, "krateo.health.status": status}
    return (t, r)


def self_test():
    ok = True

    def t(name, cond):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + name)
        ok &= bool(cond)
    t("literal of two tuples", lit([("a.b", "count", "gauge"), ("c", "1", "counter")]) == "[('a.b','count','gauge'),('c','1','counter')]")
    t("literal escapes a quote and a backslash", lit([("a'b", "x\\y", "gauge")]) == "[('a\\'b','x\\\\y','gauge')]")
    t("literal of nothing is []", lit([]) == "[]")
    t("a password that starts with a dash is one --password= argument, not an option of its own",
      "--password=-abc_" in client_argv("c", "u", "-abc_", (), "SELECT 1") and "-abc_" not in client_argv("c", "u", "-abc_", (), "SELECT 1")
      and client_argv("c", "u", "", (), "SELECT 1").count("--password=") == 1)
    tb, r = row("otel_metrics_sum", "run1", "s", "n", "1", "counter", dt.datetime(2026, 11, 30, 12, 0, 0))
    t("a sum row is cumulative-by-default only when asked, monotonic, with the run key",
      tb == "otel_metrics_sum" and r["AggregationTemporality"] == 2 and r["IsMonotonic"] is True
      and r["ResourceAttributes"]["krateo.sandbox.run_id"] == "run1" and r["MetricName"] == "krateo.usage.n")
    t("a histogram row has no Value and has a Count", "Value" not in row("otel_metrics_histogram", "r", "s", "n", "1", "gauge", dt.datetime(2026, 1, 1))[1])
    t("a health row carries the component and status", health("r", "s", "_service", "OK", dt.datetime(2026, 1, 1))[1]["Attributes"] == {
        "krateo.health.component": "_service", "krateo.health.status": "OK"})
    t("the timestamp keeps its microseconds", ch_ts(dt.datetime(2026, 11, 30, 1, 2, 3)) == "2026-11-30 01:02:03.000000")
    t("the DDLs are the three tables and two stand-ins", sorted(DDL) == ["otel_metrics_exponential_histogram", "otel_metrics_gauge",
                                                                       "otel_metrics_histogram", "otel_metrics_sum", "otel_metrics_summary"])
    t("the sum DDL has the delta and monotonic columns", "AggregationTemporality Int32" in DDL["otel_metrics_sum"] and "IsMonotonic Bool" in DDL["otel_metrics_sum"])
    t("the gauge DDL ends its Nested column without a dangling comma", re.search(r",\s*\)\s*ENGINE", DDL["otel_metrics_gauge"]) is None)
    return 0 if ok else 1


# --- step 1: the render and the OpenAPI document -----------------------------------------------------------------

def render(root, *extra):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # not on the path under `python3 -I`
    from vendored import require as require_vendored
    require_vendored(str(root / CHART))
    r = subprocess.run(["helm", "template", "krateo-observability", str(root / CHART), "-n", "krateo-system", *extra],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit("helm template failed")
    return [x for x in yaml.safe_load_all(r.stdout) if x]


def check_render(root, docs):
    chc = next(x for x in docs if x["kind"] == "ClickHouseCluster")
    spec = chc["spec"]
    rules = spec["settings"]["extraConfig"]["http_handlers"]["rule"]
    urls = [x.get("url") for x in rules]
    sql = (root / SQL_FILE).read_text()
    check(urls == ["/events", "/sandbox-verdict", "/ping", "/replicas_status", "/metrics", "/"],
          f"http_handlers rules, in order: /events, /sandbox-verdict next to it, then the rest, `/` last ({urls})")
    rule = rules[urls.index("/sandbox-verdict")] if "/sandbox-verdict" in urls else {}
    h = rule.get("handler", {})
    check(rule.get("methods") == "GET" and h.get("type") == "predefined_query_handler", "/sandbox-verdict is GET, predefined_query_handler")
    check(h.get("query") == sql, "the handler's query is files/sandbox-verdict.sql, byte for byte")
    check(rules[-1] == {"url": "/", "methods": "GET,POST", "handler": {"type": "dynamic_query_handler", "query_param_name": "query"}},
          "the dynamic `/` rule is unchanged and last")
    params = sorted(set(re.findall(r"\{(\w+):", sql)))
    check(params == ["blueprint", "deadline", "declared", "run_id"], f"the statement takes exactly the four typed placeholders ({params})")
    check(set(re.findall(r"\{(\w+):([^}]*)\}", sql)) == {("run_id", "String"), ("blueprint", "String"),
                                                          ("declared", "Array(Tuple(String, String, String))"),
                                                          ("deadline", "DateTime('UTC')")},
          "their types: String, String, Array(Tuple(String, String, String)), DateTime('UTC')")
    check("{{" not in sql, "the statement has no template delimiter (the subchart renders values through tpl)")
    oas = yaml.safe_load((root / OAS_FILE).read_text())
    op = oas["paths"]["/sandbox-verdict"]["get"]
    check(sorted(p["name"] for p in op["parameters"]) == sorted(f"param_{p}" for p in params) and all(p["in"] == "query" and p["required"] for p in op["parameters"]),
          "the OpenAPI document has GET /sandbox-verdict with exactly param_<placeholder> for each placeholder, all required, in the query")
    check(oas["openapi"].startswith("3.") and "200" in op["responses"] and set(op["responses"]["200"]["content"]) == {"application/json"},
          "OpenAPI 3, response 200 with application/json")
    check(any(s.get("scheme") == "basic" for s in oas["components"]["securitySchemes"].values()) and op.get("security"),
          "basic authentication is declared and applied to the operation")
    try:
        from openapi_spec_validator import validate
        validate(oas)
        check(True, "the OpenAPI document validates (openapi-spec-validator)")
    except ImportError:
        info("openapi-spec-validator is not installed here: the document's validation is left to CI")
    return chc, oas, sql


def response_validator(oas):
    from jsonschema import Draft7Validator
    ref = oas["paths"]["/sandbox-verdict"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    schema = oas["components"]["schemas"][ref.rsplit("/", 1)[1]]
    Draft7Validator.check_schema(schema)
    return Draft7Validator(schema)


# --- step 2: ClickHouse ------------------------------------------------------------------------------------------

class Server:
    def __init__(self, name, port, pws):
        self.name, self.port, self.pws = name, port, pws

    def cli(self, sql, user="default", pw="", stdin=None, settings=()):
        cmd = client_argv(self.name, user, pw, settings, sql, stdin)
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
        m = re.search(r"Code: (\d+)", p.stderr)
        return (True, p.stdout.strip()) if p.returncode == 0 else (False, m.group(1) if m else p.stderr[:200])

    def http(self, path, user=USER, pw=None, headers=None, method="GET", body=None):
        pw = self.pws[user] if pw is None else pw
        h = {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(), **(headers or {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers=h, data=body)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    def plant(self, rows):
        by = {}
        for table, r in rows:
            by.setdefault(table, []).append(r)
        for table, rs in by.items():
            ok, out = self.cli(f"INSERT INTO default.{table} FORMAT JSONEachRow", stdin="\n".join(json.dumps(r) for r in rs) + "\n")
            if not ok:
                raise SystemExit(f"planting into {table} failed: {out}")


def qs(oas_params, run, svc, declared_literal, deadline):
    vals = {"run_id": run, "blueprint": svc, "declared": declared_literal, "deadline": deadline}
    return "&".join(f"{urllib.parse.quote('param_' + k)}={urllib.parse.quote(vals[k], safe='')}" for k in oas_params if k in vals)


def one_row(body):
    lines = [l for l in body.split("\n") if l.strip()]
    if len(lines) != 1:
        return None
    try:
        return json.loads(lines[0])
    except ValueError:  # ClickHouse's error text is not JSON
        return None


def verdict_case(srv, validator, name, run, rows, declared, deadline, want, reasons, svc=SVC, observed=None, health_want=None,
                 declared_lit=None):
    """Plant `rows`, call the real handler as sandbox-reader, and assert ONE row, the verdict, the reasons (exactly, in the
    statement's order), the echoed fields and the OpenAPI response schema."""
    srv.plant(rows)
    status, hdrs, body = srv.http("/sandbox-verdict?" + qs(("run_id", "blueprint", "declared", "deadline"), run, svc,
                                                          declared_lit if declared_lit is not None else lit(declared), deadline.strftime("%Y-%m-%d %H:%M:%S")))
    got = one_row(body) if status == 200 else None
    if not check(status == 200 and got is not None, f"{name}: HTTP 200 with exactly ONE JSON row (status {status}, {len(body.splitlines())} line(s)) {'' if status == 200 else body[:200]}"):
        return None
    errs = sorted(e.message for e in validator.iter_errors(got))
    check(not errs, f"{name}: the response is valid against the OpenAPI schema {errs[:2]}")
    gr = [(x["metric"], x["reason"]) for x in got["reasons"]]
    check(got["verdict"] == want, f"{name}: verdict {want} (got {got['verdict']}; reasons {gr})")
    check(gr == sorted(reasons, key=lambda x: (x[1], x[0])), f"{name}: reasons are exactly {sorted(reasons, key=lambda x: (x[1], x[0]))} (got {gr})")
    check(got["run_id"] == run and got["blueprint"] == svc and got["deadline"] == deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
          f"{name}: run_id, blueprint and deadline are echoed")
    if observed is not None:
        check(got["observed_metrics"] == observed, f"{name}: observed_metrics = {observed} (got {got['observed_metrics']})")
    if health_want is not None:
        check(got["health"] == health_want, f"{name}: health = {health_want} (got {got['health']})")
    return got


def client_argv(container, user, pw, settings, sql, stdin=None):
    """The clickhouse-client command. The password goes as --password=<pw>, one argument: the passwords are
    secrets.token_urlsafe(24), which starts with '-' one time in 64, and `--password -abc` makes the client read
    -abc as an option (error 552, UNRECOGNIZED_ARGUMENTS), which failed one user's check at random."""
    return ["docker", "exec", *(["-i"] if stdin is not None else []), container, "clickhouse-client", "--user", user, f"--password={pw}", *settings, "-q", sql]


def start(root, chc):
    spec = chc["spec"]
    euc = spec["settings"]["extraUsersConfig"]
    env_lines, pws, var_user = [], {}, {}
    plain_user = {}  # 0.1.112: app and otelcollector read the plain password from a variable
    for u, v in euc["users"].items():
        h = v.get("password_sha256_hex")
        if isinstance(h, dict):
            var_user[h["@from_env"]] = u
        if isinstance(v.get("password"), dict):
            plain_user[v["password"]["@from_env"]] = u
    for e in spec["containerTemplate"]["env"]:
        if "value" in e:
            env_lines.append(f"{e['name']}={e['value']}")
        elif e["name"] in var_user:
            pw = secrets.token_urlsafe(24)
            pws[var_user[e["name"]]] = pw
            env_lines.append(f"{e['name']}={hashlib.sha256(pw.encode()).hexdigest()}")
        elif e["name"] in plain_user:
            pw = secrets.token_urlsafe(24)
            pws[plain_user[e["name"]]] = pw
            env_lines.append(f"{e['name']}={pw}")
    pws["default"] = ""  # this server is OPEN: the empty password
    work = tempfile.mkdtemp(prefix="ch-sandbox-")
    os.chmod(work, 0o700)
    usersd, configd, envfile = (os.path.join(work, n) for n in ("99-extra-users-config.yaml", "99-extra-config.yaml", "env"))
    with open(usersd, "w") as f:
        yaml.safe_dump(euc, f, sort_keys=True)  # the operator writes this map with its keys sorted
    # The rendered http_handlers, as the operator writes extraConfig to config.d: the rules in their rendered order.
    with open(configd, "w") as f:
        yaml.safe_dump({"http_handlers": spec["settings"]["extraConfig"]["http_handlers"]}, f, sort_keys=True)
    for p in (usersd, configd):
        os.chmod(p, 0o644)
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(env_lines + ["CLICKHOUSE_SKIP_USER_SETUP=1"]) + "\n")
    port = free_port()
    name = f"ch-sandbox-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "--env-file", envfile,
                    "-v", f"{usersd}:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro",
                    "-v", f"{configd}:/etc/clickhouse-server/config.d/99-extra-config.yaml:ro", IMAGE], check=True, capture_output=True)
    return Server(name, port, pws), (work, usersd, configd, envfile)


def wait_ready(srv):
    for _ in range(90):
        if srv.cli("SELECT 1") == (True, "1"):
            return True
        time.sleep(1)
    return False


def run_checks(srv, oas, validator):
    NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0, tzinfo=None)
    FUT, PAST = NOW + dt.timedelta(hours=1), NOW - dt.timedelta(minutes=2)
    T = NOW - dt.timedelta(minutes=10)
    D = [("instances.count", "count", "gauge"), ("storage.bytes", "By", "capacity"), ("requests.total", "1", "counter")]
    GAUGE, SUM, HIST = "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"
    TC = NOW - dt.timedelta(minutes=5)  # a 60 s counter planted from here is still emitting at PAST (the last interval before it)

    def good(run, svc=SVC, drop=(), t=T, points=3, step=60, cstep=None):
        """The rows of a conformant run: both gauges, the counter's delta points every interval (zero deltas too), health OK.
        The counter declares an interval of one hour, so a run that is still going (the deadline an hour away) is not
        stopped; the cases about stopping and gaps plant their own series with a 60 s interval."""
        rows = []
        if "instances.count" not in drop:
            rows.append(row(GAUGE, run, svc, "instances.count", "count", "gauge", t, 3))
        if "storage.bytes" not in drop:
            rows.append(row(GAUGE, run, svc, "storage.bytes", "By", "capacity", t, 1024))
        if "requests.total" not in drop:
            for i in range(points):
                rows.append(row(SUM, run, svc, "requests.total", "1", "counter", t + dt.timedelta(seconds=(cstep or step) * i), 0 if i == 1 else 5,
                                temporality=1, interval="3600"))
        if "health" not in drop:
            rows.append(health(run, svc, "_service", "OK", t))
        return rows
    n = [0]

    def rid():
        n[0] += 1
        return f"run-{n[0]}-{secrets.token_hex(3)}"

    def vc(name, run, rows, want, reasons, deadline=FUT, declared=D, **kw):
        return verdict_case(srv, validator, name, run, rows, declared, deadline, want, reasons, **kw)

    print("\n== the verdict branches, over HTTP as sandbox-reader")
    r = rid()
    vc("every criterion met, before the deadline: pending, never an early pass", r, good(r), "pending", [], observed=3, health_want={"components": 1, "not_ok": []})
    vc("the same rows once the deadline has passed (rows inside the window): pass", r, [], "pass", [], deadline=PAST, observed=3,
       health_want={"components": 1, "not_ok": []})
    r = rid()
    vc("pending: zero rows before the deadline", r, [], "pending",
       [("", "health_missing")] + [(d[0], "declared_missing") for d in D], observed=0, health_want={"components": 0, "not_ok": []})
    r = rid()
    vc("fail: zero rows after the deadline", r, [], "fail", [("", "health_missing")] + [(d[0], "declared_missing") for d in D], deadline=PAST)
    r = rid()
    vc("declared_missing, before the deadline: pending", r, good(r, drop=("storage.bytes",)), "pending", [("storage.bytes", "declared_missing")], observed=2)
    r = rid()
    vc("declared_missing, after the deadline: fail", r, good(r, drop=("storage.bytes",)), "fail", [("storage.bytes", "declared_missing")], deadline=PAST)
    r = rid()
    rows = [x for x in good(r) if x[1]["MetricName"] != "krateo.usage.instances.count"] + [row(GAUGE, r, SVC, "instances.count", "items", "gauge", T, 3)]
    vc("unit_mismatch", r, rows, "fail", [("instances.count", "unit_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r, drop=("requests.total",)) + [row(GAUGE, r, SVC, "requests.total", "1", "counter", T, 5)]
    vc("kind_mismatch: a counter emitted as a gauge", r, rows, "fail", [("requests.total", "kind_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r, drop=("requests.total",)) + [row(SUM, r, SVC, "requests.total", "1", "counter", T, 5, temporality=2)]
    vc("kind_mismatch: a cumulative sum for the counter", r, rows, "fail", [("requests.total", "kind_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r, drop=("requests.total",)) + [row(SUM, r, SVC, "requests.total", "1", "counter", T, 5, temporality=1, monotonic=False)]
    vc("kind_mismatch: a non-monotonic delta sum for the counter", r, rows, "fail", [("requests.total", "kind_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r, drop=("instances.count",)) + [row(GAUGE, r, SVC, "instances.count", "count", "capacity", T, 3)]
    vc("kind_mismatch: krateo.usage.kind says capacity, declared gauge", r, rows, "fail", [("instances.count", "kind_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r) + [row(HIST, r, SVC, "instances.count", "count", "gauge", T, 3)]
    vc("kind_mismatch: a histogram under a declared name", r, rows, "fail", [("instances.count", "kind_mismatch")], deadline=PAST)
    r = rid()
    rows = good(r) + [row(HIST, r, SVC, "latency", "s", "gauge", T, 0.2)]
    vc("undeclared_metric: a histogram under krateo.usage.* that is not declared", r, rows, "fail", [("latency", "undeclared_metric")], deadline=PAST)
    r = rid()
    rows = good(r) + [row(GAUGE, r, SVC, "extra.thing", "1", "gauge", T, 1)]
    vc("undeclared_metric: an extra gauge", r, rows, "fail", [("extra.thing", "undeclared_metric")], deadline=PAST, observed=4)
    r = rid()
    vc("undeclared_metric, before the deadline: pending", r, good(r) + [row(SUM, r, SVC, "extra.sum", "1", "counter", T, 1, temporality=1)],
       "pending", [("extra.sum", "undeclared_metric")])
    r = rid()
    vc("a metric that is not krateo.usage.* is not undeclared", r, good(r) + [row(GAUGE, r, SVC, "", "1", "", T, 1, metric="process.cpu.time")], "pass", [], deadline=PAST)
    r = rid()
    vc("health_missing", r, good(r, drop=("health",)), "fail", [("", "health_missing")], deadline=PAST, health_want={"components": 0, "not_ok": []})
    r = rid()
    rows = good(r) + [health(r, SVC, "db", "OK", T - dt.timedelta(minutes=5)), health(r, SVC, "db", "Critical", T - dt.timedelta(minutes=1))]
    vc("health_not_ok: an older OK and a newer Critical (the latest wins)", r, rows, "fail", [("db", "health_not_ok")], deadline=PAST,
       health_want={"components": 2, "not_ok": ["db"]})
    r = rid()
    rows = good(r) + [health(r, SVC, "db", "Critical", T - dt.timedelta(minutes=5)), health(r, SVC, "db", "OK", T - dt.timedelta(minutes=1))]
    vc("health: an older Critical and a newer OK (the latest wins)", r, rows, "pass", [], deadline=PAST)
    r = rid()
    vc("health: a newer value-0 Critical row is ignored", r, good(r) + [health(r, SVC, "_service", "Critical", T + dt.timedelta(minutes=1), value=0)], "pass", [], deadline=PAST)
    for status in ("Warning", "Unknown", "ok", "Fine"):
        r = rid()
        vc(f"health_not_ok: status {status!r} is not OK", r, good(r, drop=("health",)) + [health(r, SVC, "_service", status, T)], "fail",
           [("_service", "health_not_ok")], deadline=PAST)
    print("\n== counters: every interval, zero deltas included")
    r = rid()
    vc("counter_gap: a missed interval (points 60 s, 60 s, 180 s)", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", TC + dt.timedelta(seconds=s), 1, temporality=1) for s in (0, 60, 240)],
       "fail", [("requests.total", "counter_gap")], deadline=PAST)
    r = rid()
    vc("a counter with timestamp jitter (61.4 s, 59.1 s) passes", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", TC + dt.timedelta(seconds=s), 0, temporality=1) for s in (0, 61.4, 120.5)],
       "pass", [], deadline=PAST)
    r = rid()
    vc("a counter with one point passes", r, good(r, points=1), "pass", [], deadline=PAST)
    r = rid()
    vc("a counter's two series, each regular, interleaved, pass", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", TC + dt.timedelta(seconds=s), 1, temporality=1, attrs={"krateo.resource.id": rid_})
        for rid_ in ("a", "b") for s in (0, 60, 120)], "pass", [], deadline=PAST)
    r = rid()
    vc("counter_gap: one of two series has a gap", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", TC + dt.timedelta(seconds=s), 1, temporality=1, attrs={"krateo.resource.id": rid_})
        for rid_, ss in (("a", (0, 60, 120)), ("b", (0, 200))) for s in ss], "fail", [("requests.total", "counter_gap")], deadline=PAST)
    r = rid()
    vc("interval_missing: a counter without krateo.usage.interval", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", T, 1, temporality=1, interval="")], "fail", [("requests.total", "interval_missing")], deadline=PAST)
    print("\n== judging the whole window: a counter must keep emitting to the last interval before the deadline")

    def ctr(run, last_before_dl, n=3, step=60, interval="60", attrs=None, dl=PAST):
        """n delta points of the counter `step` s apart, the last one `last_before_dl` s before `dl`."""
        return [row(SUM, run, SVC, "requests.total", "1", "counter", dl - dt.timedelta(seconds=last_before_dl + step * (n - 1 - i)), 1,
                    temporality=1, interval=interval, attrs=attrs) for i in range(n)]
    r = rid()
    vc("counter_stopped: the last point is minutes before the deadline: fail at the deadline", r,
       good(r, drop=("requests.total",)) + ctr(r, 600), "fail", [("requests.total", "counter_stopped")], deadline=PAST)
    vc("counter_stopped: the same rows before the deadline: pending, already named", r, [], "pending", [("requests.total", "counter_stopped")], deadline=FUT)
    r = rid()
    vc("counter_stopped: 91 s before the deadline is past 1.5 intervals", r, good(r, drop=("requests.total",)) + ctr(r, 91), "fail",
       [("requests.total", "counter_stopped")], deadline=PAST)
    r = rid()
    vc("a counter 89 s before the deadline is within 1.5 intervals: pass", r, good(r, drop=("requests.total",)) + ctr(r, 89), "pass", [], deadline=PAST)
    r = rid()
    vc("a counter that keeps emitting to the last interval before the deadline: no counter_stopped, pass", r,
       good(r, drop=("requests.total",)) + ctr(r, 30, n=10), "pass", [], deadline=PAST)
    r = rid()
    vc("counter_stopped: one of two series stopped, the other did not", r, good(r, drop=("requests.total",))
       + ctr(r, 30, attrs={"krateo.resource.id": "a"}) + ctr(r, 600, attrs={"krateo.resource.id": "b"}), "fail", [("requests.total", "counter_stopped")], deadline=PAST)
    r = rid()
    vc("a counter that stopped and also had a gap names both reasons", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", PAST - dt.timedelta(seconds=s), 1, temporality=1) for s in (900, 700, 600)],
       "fail", [("requests.total", "counter_gap"), ("requests.total", "counter_stopped")], deadline=PAST)
    r = rid()
    vc("counter_stopped is not added to interval_missing (no interval, no reference)", r, good(r, drop=("requests.total",)) + [
        row(SUM, r, SVC, "requests.total", "1", "counter", PAST - dt.timedelta(minutes=15), 1, temporality=1, interval="")],
       "fail", [("requests.total", "interval_missing")], deadline=PAST)
    r = rid()
    vc("a stopped gauge is not a stopped counter: gauges are not required to repeat", r,
       good(r, drop=("instances.count",)) + [row(GAUGE, r, SVC, "instances.count", "count", "gauge", PAST - dt.timedelta(minutes=15), 3)],
       "pass", [], deadline=PAST)
    print("\n== the window, and other runs and blueprints")
    r = rid()
    rows = good(r, drop=("storage.bytes",)) + [row(GAUGE, r, SVC, "storage.bytes", "By", "capacity", NOW - dt.timedelta(hours=30), 1)]
    vc("a row older than deadline - 24 h is not counted", r, rows, "fail", [("storage.bytes", "declared_missing")], deadline=PAST)
    r = rid()
    vc("rows after deadline + 5 min are not counted", r, good(r), "fail",
       [("", "health_missing")] + [(d[0], "declared_missing") for d in D], deadline=NOW - dt.timedelta(minutes=20))
    r_a, r_b = rid(), rid()
    other = good(r_b) + [row(GAUGE, r_b, SVC, "extra.thing", "1", "gauge", T, 1), health(r_b, SVC, "db", "Critical", T + dt.timedelta(minutes=1))]
    vc("isolation: run B has rows, run A has none: A is pending", r_a, other, "pending", [("", "health_missing")] + [(d[0], "declared_missing") for d in D])
    vc("isolation: run B's undeclared metric and Critical health are B's own", r_b, [], "pending", [("db", "health_not_ok"), ("extra.thing", "undeclared_metric")])
    r_c = rid()
    vc("isolation: run A conformant beside run B's bad rows", r_c, good(r_c), "pass", [], deadline=PAST)
    r = rid()
    vc("isolation: the same run id under another blueprint is another run", r, good(r, svc="bp-other"), "pending",
       [("", "health_missing")] + [(d[0], "declared_missing") for d in D])
    vc("isolation: that other blueprint's own call passes", r, [], "pass", [], svc="bp-other", deadline=PAST)
    r = rid()
    no_bp = good(r)
    for _t, _r in no_bp:
        _r["ResourceAttributes"].pop("krateo.blueprint")
    vc("rows of this run with NO krateo.blueprint are not counted for any blueprint", r, no_bp, "pending",
       [("", "health_missing")] + [(d[0], "declared_missing") for d in D])
    r = rid()
    other_app = good(r)
    for _t, _r in other_app:
        _r["ServiceName"] = "another-app"
        _r["ResourceAttributes"]["service.name"] = "another-app"
    vc("the blueprint is matched, not ServiceName: the same blueprint under another service.name passes", r, other_app, "pass", [], deadline=PAST)
    r = rid()
    vc("a metric name with a quote in the declared literal is data, not SQL", r, [], "pending",
       [("", "health_missing"), ("a'b", "declared_missing")], declared=[("a'b", "1", "gauge")])
    print("\n== invalid_request, and parameters ClickHouse refuses")
    r = rid()
    vc("invalid_request: empty declared", r, good(r), "invalid_request", [("", "declared_size_out_of_range")], declared=[], observed=0)
    r = rid()
    vc("invalid_request: 201 entries", r, good(r), "invalid_request", [("", "declared_size_out_of_range")], declared=[(f"m{i}", "1", "gauge") for i in range(201)])
    r = rid()
    vc("200 entries are accepted", r, [], "pending", [("", "health_missing")] + [(f"m{i}", "declared_missing") for i in range(200)],
       declared=[(f"m{i}", "1", "gauge") for i in range(200)])
    r = rid()
    vc("invalid_request: a bad kind (sum)", r, good(r), "invalid_request", [("requests.total", "kind_invalid")],
       declared=[("instances.count", "count", "gauge"), ("requests.total", "1", "sum")])
    r = rid()
    vc("invalid_request: histogram is not a kind", r, good(r), "invalid_request", [("h", "kind_invalid")], declared=[("h", "1", "histogram")])
    r = rid()
    vc("invalid_request: a deadline 30 h away", r, good(r), "invalid_request", [("", "deadline_out_of_range")], deadline=NOW + dt.timedelta(hours=30))
    r = rid()
    vc("invalid_request: a deadline 30 h ago", r, good(r), "invalid_request", [("", "deadline_out_of_range")], deadline=NOW - dt.timedelta(hours=30))
    r = rid()
    vc("a deadline 23 h away is valid (and pending, not rejected)", r, good(r), "pending", [], deadline=NOW + dt.timedelta(hours=23))
    vc("invalid_request: an empty run id", "", good("x"), "invalid_request", [("", "run_id_empty")])
    r = rid()
    vc("invalid_request: an empty blueprint", r, good(r), "invalid_request", [("", "blueprint_empty")], svc="")
    r = rid()
    vc("invalid_request: every violation is listed", "", [], "invalid_request",
       [("", "declared_size_out_of_range"), ("", "deadline_out_of_range"), ("", "run_id_empty"), ("", "blueprint_empty")],
       declared=[], deadline=NOW + dt.timedelta(hours=30), svc="")
    dl = FUT.strftime("%Y-%m-%d %H:%M:%S")
    base = dict(run_id="r", blueprint=SVC, declared=lit(D), deadline=dl)
    for label, over in (("a malformed declared literal", {"declared": "[(broken"}),
                        ("a declared literal of pairs, not triples", {"declared": "[('a','b')]"}),
                        ("a declared literal that is not an array", {"declared": "('a','b','gauge')"}),
                        ("a declared literal with a number where a string is", {"declared": "[(1,2,3)]"}),
                        ("a malformed deadline", {"deadline": "tomorrow"}),
                        ("an empty deadline", {"deadline": ""})):
        v = {**base, **over}
        status, hdrs, body = srv.http("/sandbox-verdict?" + "&".join(f"param_{k}={urllib.parse.quote(x, safe='')}" for k, x in v.items()))
        check(status >= 400 and one_row(body) is None, f"{label} fails parameter parsing with an HTTP error, not a verdict (HTTP {status}: {body.strip()[:90]!r})")
    for k in base:
        v = {x: y for x, y in base.items() if x != k}
        status, hdrs, body = srv.http("/sandbox-verdict?" + "&".join(f"param_{x}={urllib.parse.quote(y, safe='')}" for x, y in v.items()))
        check(status >= 400 and one_row(body) is None, f"a missing param_{k} is an HTTP error, not a verdict (HTTP {status})")
    status, hdrs, body = srv.http("/sandbox-verdict?" + "&".join(f"{k}={urllib.parse.quote(x, safe='')}" for k, x in base.items()))
    info(f"the plain names (run_id=..., without the param_ prefix) answer HTTP {status}: {body.strip()[:80]!r}")
    status, hdrs, body = srv.http("/sandbox-verdict?" + qs(("run_id", "blueprint", "declared", "deadline"), "x", SVC, lit(D), dl))
    ctype = {k.lower(): v for k, v in hdrs.items()}.get("content-type", "")
    check(status == 200 and ctype.lower().startswith("application/json"), f"the response's Content-Type is application/json ({ctype!r})")
    check(body.count("\n") == 1 and body.endswith("\n"), "the body is one line of JSONEachRow")
    status, _, body = srv.http("/sandbox-verdict?" + qs(("run_id", "blueprint", "declared", "deadline"), "x", SVC, lit(D), dl), method="POST", body=b"")
    check(status >= 400, f"POST /sandbox-verdict is refused (HTTP {status})")
    print("\n== who may call it, and what the profile bounds")
    q = "/sandbox-verdict?" + qs(("run_id", "blueprint", "declared", "deadline"), "x", SVC, lit(D), dl)
    check(srv.http(q, pw="wrong")[0] >= 400, "a wrong password is refused")
    check(srv.http(q, user="nightly_reader")[0] >= 400, "a user without the grants (nightly_reader) gets an error, not a verdict")
    check(srv.http(q + "&max_execution_time=30")[0] >= 400, "a URL setting that raises max_execution_time past the constraint is refused")
    check(srv.http(q + "&readonly=0")[0] >= 400, "a URL setting readonly=0 is refused")
    check(srv.http(q + "&max_threads=1")[0] == 200, "a URL setting that lowers max_threads is accepted")
    return NOW, T


def check_scope(srv, NOW, T):
    print("\n== grant scope, the row filter, the limits")
    u, k = USER, srv.pws[USER]
    for tbl in ("otel_logs", "otel_traces", "krateo_audit"):
        ddl = (pathlib.Path(__file__).resolve().parent / "fixtures" / f"{tbl}.sql").read_text().replace(f"CREATE TABLE {tbl}", f"CREATE TABLE IF NOT EXISTS default.{tbl}", 1)
        check(srv.cli(ddl)[0], f"(setup) default.{tbl} from tests/fixtures/{tbl}.sql")
    for t_ in ("otel_metrics_exponential_histogram", "otel_metrics_summary"):
        check(srv.cli(DDL[t_].replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))[0], f"(setup) stand-in default.{t_}")
    ok, out = srv.cli("SHOW GRANTS", u, k)
    want = "\n".join(f"GRANT SELECT ON default.{t} TO `{USER}`" for t in ("otel_metrics_gauge", "otel_metrics_histogram", "otel_metrics_sum"))
    check((ok, out) == (True, want), f"{u}: SHOW GRANTS is exactly SELECT on gauge, histogram and sum")
    for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"):
        check(srv.cli(f"SELECT count() FROM default.{t}", u, k)[0], f"{u}: SELECT on default.{t}")
    refused = [
        ("SELECT count() FROM default.otel_logs", "otel_logs"), ("SELECT count() FROM default.otel_traces", "otel_traces"),
        ("SELECT count() FROM default.krateo_audit", "krateo_audit"),
        ("SELECT count() FROM default.otel_metrics_exponential_histogram", "otel_metrics_exponential_histogram"),
        ("SELECT count() FROM default.otel_metrics_summary", "otel_metrics_summary"),
        ("SELECT count() FROM system.query_log", "system.query_log"), ("SELECT count() FROM system.users", "system.users"),
        ("SELECT count() FROM system.grants", "system.grants"),
        ("SELECT * FROM url('http://127.0.0.1:8123/', 'TSV', 'x String')", "the url table function"),
        ("SELECT * FROM file('x.tsv', 'TSV', 'x String')", "the file table function"),
        ("SELECT * FROM remote('127.0.0.1', 'system', 'one')", "the remote table function"),
        ("SHOW USERS", "SHOW USERS"),
    ]
    for sql, what in refused:
        got = srv.cli(sql, u, k)
        check(got[0] is False and got[1] in ("497", "164"), f"{u}: refused ({got[1]}): {what}")
    writes = [
        ("INSERT INTO default.otel_metrics_gauge (MetricName) VALUES ('x')", "INSERT into the gauge table"),
        ("CREATE TABLE default.sbx_x (x UInt8) ENGINE = MergeTree ORDER BY x", "CREATE TABLE"),
        ("CREATE DATABASE sbx_db", "CREATE DATABASE"), ("DROP TABLE default.otel_metrics_gauge", "DROP TABLE"),
        ("TRUNCATE TABLE default.otel_metrics_sum", "TRUNCATE"), ("ALTER TABLE default.otel_metrics_gauge DELETE WHERE 1", "ALTER DELETE"),
        ("CREATE USER sbx_u", "CREATE USER"), ("GRANT SELECT ON default.otel_logs TO `sandbox-reader`", "GRANT"),
    ]
    for sql, what in writes:
        got = srv.cli(sql, u, k)
        check(got[0] is False and got[1] in ("497", "164"), f"{u}: refused ({got[1]}): {what}")
    for g, allowed in (("SELECT ON default.otel_metrics_gauge", True), ("SELECT ON default.otel_metrics_sum", True), ("SELECT ON default.otel_metrics_histogram", True),
                       ("SELECT ON default.otel_logs", False), ("SELECT ON default.krateo_audit", False), ("SELECT ON system.query_log", False),
                       ("INSERT ON default.otel_metrics_gauge", False), ("CREATE TABLE ON default.*", False), ("ALTER DELETE ON default.otel_metrics_gauge", False),
                       ("DROP TABLE ON default.otel_metrics_gauge", False)):
        check(srv.cli(f"CHECK GRANT {g}", u, k) == (True, "1" if allowed else "0"), f"{u}: CHECK GRANT {g} = {int(allowed)}")
    status, _, body = srv.http("/?query=" + urllib.parse.quote("SELECT count() FROM default.otel_logs"))
    check(status >= 400 and "497" in body, f"{u}: the dynamic `/` handler refuses SELECT on otel_logs too (HTTP {status})")
    status, _, body = srv.http("/?query=" + urllib.parse.quote("SELECT count() FROM default.otel_metrics_gauge"))
    check(status == 200, f"{u}: the dynamic `/` handler reads the gauge table (HTTP {status})")

    # The row filter on the histogram table: sandbox-reader alone sees only krateo.usage.* rows.
    srv.plant([row("otel_metrics_histogram", "run-h", SVC, "lat", "s", "gauge", T), row("otel_metrics_histogram", "run-h", SVC, "lat2", "s", "gauge", T),
               row("otel_metrics_histogram", "run-h", SVC, "", "s", "", T, metric="http.server.duration"),
               row("otel_metrics_histogram", "run-h", SVC, "", "s", "", T, metric="krateo.usage"),
               row("otel_metrics_histogram", "run-h", SVC, "", "s", "", T, metric="krateo.service.health.status"),
               row("otel_metrics_histogram", "run-h", SVC, "", "s", "", T, metric="xkrateo.usage.lat")])
    total = srv.cli("SELECT count() FROM default.otel_metrics_histogram")
    as_sbx = srv.cli("SELECT count() FROM default.otel_metrics_histogram", u, k)
    check(total[0] and int(total[1]) >= 6, f"(as default) the histogram table holds the planted rows ({total[1]})")
    check(as_sbx[0] and int(as_sbx[1]) < int(total[1]) and int(as_sbx[1]) >= 2, f"{u}: sees fewer histogram rows than default ({as_sbx[1]} of {total[1]})")
    names = srv.cli("SELECT arrayStringConcat(arraySort(groupUniqArray(MetricName)), ',') FROM default.otel_metrics_histogram", u, k)
    check(names[0] and all(x.startswith("krateo.usage.") for x in names[1].split(",")), f"{u}: every histogram MetricName it sees starts with krateo.usage. ({names[1][:120]})")
    check(srv.cli("SELECT count() FROM default.otel_metrics_histogram WHERE MetricName = 'http.server.duration'", u, k) == (True, "0"),
          f"{u}: asking for a non-krateo.usage.* histogram row by name returns nothing")
    check(srv.cli("SELECT count() FROM default.otel_metrics_histogram WHERE NOT startsWith(MetricName, 'krateo.usage.')", u, k) == (True, "0"),
          f"{u}: the negation of the filter returns nothing")
    for what, sql in (("PREWHERE 1", "SELECT count() FROM default.otel_metrics_histogram PREWHERE 1"),
                      ("an additional_table_filters setting", "SELECT count() FROM default.otel_metrics_histogram SETTINGS additional_table_filters = {'default.otel_metrics_histogram': '1'}"),
                      ("merge()", "SELECT count() FROM merge('default', '^otel_metrics_histogram$')"),
                      ("a self-join", "SELECT count() FROM default.otel_metrics_histogram a, default.otel_metrics_histogram b WHERE a.MetricName = b.MetricName AND a.MetricName = 'http.server.duration'")):
        got = srv.cli(sql, u, k)
        check(got[0] is False or got[1] in (as_sbx[1], "0"), f"{u}: {what} does not get around the filter ({got})")
    for other in ("snowplow_reader", "analyst", "mcp_reader", "hyperdx", "portal_rollup", "slo_rollup"):
        got = srv.cli("SELECT count() FROM default.otel_metrics_histogram", other, srv.pws[other])
        check(got == total, f"{other}: the row filter is not its own: sees all {total[1]} histogram rows (got {got})")
    for t in ("otel_metrics_gauge", "otel_metrics_sum"):
        srv.plant([row(t, "run-f", SVC, "", "1", "", T, metric="process.cpu.time")])
        want_n = srv.cli(f"SELECT count() FROM default.{t} WHERE MetricName = 'process.cpu.time'")
        check(want_n[0] and int(want_n[1]) >= 1 and srv.cli(f"SELECT count() FROM default.{t} WHERE MetricName = 'process.cpu.time'", u, k) == want_n,
              f"{u}: no row filter on default.{t} (sees the {want_n[1]} non-krateo.usage.* rows default sees)")
    ok, pol = srv.cli("SELECT count() FROM system.row_policies")
    info(f"system.row_policies holds {pol} policy/policies (as default)")

    # The profile's limits are in force and its constraints refuse a raise.
    for setting, want in (("readonly", "2"), ("max_execution_time", "10"), ("max_threads", "2"), ("max_rows_to_read", "20000000"),
                          ("max_bytes_to_read", str(2 * 1024 ** 3)), ("max_memory_usage", str(512 * 1024 ** 2)), ("max_concurrent_queries_for_user", "8"),
                          ("cancel_http_readonly_queries_on_client_close", "1")):
        got = srv.cli(f"SELECT getSetting('{setting}')", u, k)
        # a Bool setting prints as true
        check(got == (True, want) or (setting.startswith("cancel_") and got == (True, "true")), f"{u}: {setting} = {want} (got {got[1]})")
    for sql, allowed in (("SELECT 1 SETTINGS max_execution_time = 10", True), ("SELECT 1 SETTINGS max_execution_time = 11", False),
                         ("SELECT 1 SETTINGS max_threads = 1", True), ("SELECT 1 SETTINGS max_threads = 3", False),
                         ("SELECT 1 SETTINGS max_rows_to_read = 1000", True), ("SELECT 1 SETTINGS max_rows_to_read = 20000001", False),
                         ("SELECT 1 SETTINGS max_bytes_to_read = 4294967296", False), ("SELECT 1 SETTINGS max_memory_usage = 1073741824", False),
                         ("SELECT 1 SETTINGS max_concurrent_queries_for_user = 9", False), ("SELECT 1 SETTINGS readonly = 0", False),
                         ("SELECT 1 SETTINGS readonly = 1", False)):
        check(srv.cli(sql, u, k)[0] == allowed, f"{u}: {'accepted' if allowed else 'refused'}: {sql.split('SETTINGS ')[1]}")
    got = srv.cli("SELECT sum(Value) FROM default.otel_metrics_gauge", u, k, settings=("--max_rows_to_read=1",))
    check(got[0] is False and got[1] == "158", f"{u}: a lowered max_rows_to_read is enforced on a read of the gauge table (TOO_MANY_ROWS 158; got {got[1]})")
    # A slow statement is cut at max_execution_time.
    t0 = time.time()
    got = srv.cli("SELECT sum(sleepEachRow(0.2)) FROM default.otel_metrics_gauge", u, k, settings=("--max_block_size=1",))
    check(got[0] is False and got[1] in ("159", "160") and time.time() - t0 < 30,
          f"{u}: a runaway statement is stopped by max_execution_time (TIMEOUT_EXCEEDED 159 or TOO_SLOW 160; got {got[1]} after {time.time() - t0:.0f} s)")


def main():
    argv = sys.argv[1:]
    if "--self-test" in argv:
        return self_test()
    args = [a for a in argv if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    docs = render(root, "--set", "global.clickhouseDefaultUser.closed=false")  # the servers here are OPEN (0.1.112 closes it by default)
    chc, oas, sql = check_render(root, docs)
    if "--render-only" not in argv:
        validator = response_validator(oas)
        srv, files = start(root, chc)
        try:
            if check(wait_ready(srv), "ClickHouse answered"):
                for t, ddl in DDL.items():
                    if t.startswith("otel_metrics_") and t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram"):
                        check(srv.cli(ddl)[0], f"(setup) default.{t} from the exporter's DDL")
                check(srv.cli("SELECT currentUser()", USER, srv.pws[USER]) == (True, USER), f"{USER} logs in")
                NOW, T = run_checks(srv, oas, validator)
                check_scope(srv, NOW, T)
        finally:
            subprocess.run(["docker", "logs", "--tail", "40", srv.name], capture_output=False) if failures else None
            subprocess.run(["docker", "rm", "-f", srv.name], capture_output=True)
            for p in files[1:]:
                os.unlink(p)
            os.rmdir(files[0])
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
