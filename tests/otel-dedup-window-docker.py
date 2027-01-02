#!/usr/bin/env python3
"""The collector tables and their deduplication window (krateo-observability 0.1.87), against ClickHouse 26.10.3.7 and the real exporter.

The chart's schema Job (templates/clickhouse-schema.yaml, replacing extraConfig.startup_scripts) creates the seven tables the collectors' ClickHouse exporters write (otel_logs, otel_traces,
otel_metrics_*) with non_replicated_deduplication_window in their SETTINGS, and ALTERs the setting on a table that already exists. This test
renders the chart (helm template) and loads those scripts, with the chart's users.d, into the server a production cluster runs.

  A. THE REAL EXPORTER'S TABLES. A plain ClickHouse 26.10.3.7 and ONLY the collector-contrib 0.167.0 collector (the collector charts'
     appVersion) with create_schema true and ttl 168h, as the charts configure the exporter. SHOW CREATE TABLE of the seven tables is
     the reference.
  B. FRESH INSTALL. A ClickHouse with the chart's rendered startup scripts and no table. SHOW CREATE TABLE of every one of the seven must
     equal the reference, with the differences named in ACCEPTED taken out, plus exactly `non_replicated_deduplication_window = N` (the DRIFT
     GUARD: a collector bump that changes the exporter's DDL fails here; name the difference in ACCEPTED or change the scripts). The scripts also create krateo_audit and the trace-id lookup table and view (0.1.121), without a window.
     The collector, started AFTER the server with create_schema false (as the collector charts run since 0.1.121), then writes logs, traces and
     metrics through OTLP and rows land in otel_logs, otel_traces and otel_metrics_gauge; the tables are still the same, and krateo_audit,
     which only the exporter makes, has no window.
  C. UPGRADE. A server on a volume whose tables the exporter made WITHOUT the setting (with rows in them), then restarted with the
     startup scripts: every one of the seven shows the window, the rows are still there, krateo_audit does not. An older value (100)
     is replaced by the chart's at the next start.
  D. WINDOW 0 (--set global.otelDedup.window=0): the window steps are skipped; every table is still created, with no window.
  E. THE REGRESSION. On B's server: the same block inserted twice leaves ONE copy; a second block sharing one row with the first is kept
     whole; the same under the exporter's async_insert=1, async_insert_deduplicate=0. The control: krateo_audit has no window and stores
     the same block twice.
  G. THE `TimestampTime` COLUMN (0.1.89). The chart's otel_logs has exactly one column the exporter does not make:
     `TimestampTime DateTime DEFAULT toDateTime(Timestamp)`, right after Timestamp (what older exporters made; our readers select it).
     The drift guard in B allows that one column on otel_logs and nothing else (controls: an extra column, a changed definition, the
     column on another table and a second copy all still fail). Then, with the column list the REAL exporter's INSERT uses (read from
     query_log after the collector wrote), which has no TimestampTime: (1) a fresh server: a row inserted as the exporter does gets
     TimestampTime = toDateTime(Timestamp); (2) a table in the 0.1.87 shape (no column, rows in it), then the scripts: the column exists
     after Timestamp, old rows read it, new rows fill it; (3) a table in the old exporters' shape (PARTITION BY toDate(TimestampTime)), then
     the scripts twice: nothing changes, no error. Window 0 still creates otel_logs with the column and no other table.
  F. The render: a custom window shows up in every script, the default is 30000, no script touches a krateo_* table, cmp is first and
     llm_usage last.
Credentials are generated here and never printed.

Run: python3 tests/otel-dedup-window-docker.py [repo-root]
Exit 0 = every check passed.
"""
import difflib
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
COLLECTOR_IMAGE = "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0"
PID = os.getpid()
NET = f"dedup-net-{PID}"
SEVEN = ["otel_logs", "otel_traces", "otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram",
         "otel_metrics_exponential_histogram", "otel_metrics_summary"]
# Tables and the view the exporter makes besides the seven; the chart creates them too (0.1.121), without a window.
EXTRA = ["otel_traces_trace_id_ts", "otel_traces_trace_id_ts_mv", "krateo_audit"]
SETTING = re.compile(r", non_replicated_deduplication_window = \d+")
# The ONE column the chart adds to otel_logs (0.1.89), as SHOW CREATE TABLE prints it.
EXTRA_COL = "    `TimestampTime` DateTime DEFAULT toDateTime(Timestamp),\n"
failures = []


def check(ok, msg):
    print(("ok   " if ok else "FAIL ") + msg)
    if not ok:
        failures.append(msg)
    return ok


spec = importlib.util.spec_from_file_location("chusers", ROOT / "tests/clickhouse-users-docker.py")
sys.path.insert(0, str(ROOT / "tests"))
chusers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chusers)
ch, wait_ready, free_port = chusers.ch, chusers.wait_ready, chusers.free_port


def sh(*cmd, **kw):
    return subprocess.run(list(cmd), capture_output=True, text=True, **kw)


def render(*extra):
    r = sh("helm", "template", "t", str(ROOT / "charts/krateo-observability"), "-n", "krateo-system", "--set", "global.clickhouseDefaultUser.closed=false", *extra)
    if r.returncode != 0:
        print(r.stderr)
        raise SystemExit("helm template failed")
    docs = [x for x in yaml.safe_load_all(r.stdout) if x]
    chc = next(d for d in docs if d["kind"] == "ClickHouseCluster")
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("krateo-observability-clickhouse-schema-"))
    # The schema steps, in apply order, shaped like the startup scripts they replaced (query), plus the guard and the ConfigMap to apply.
    steps = [{"name": k[:-len(".guard.sql")], "guard": cm["data"][k], "query": cm["data"][k[:-len(".guard.sql")] + ".sql"]}
             for k in sorted(cm["data"]) if k.endswith(".guard.sql")]
    return chc["spec"]["settings"]["extraUsersConfig"], {"scripts": steps, "cm": cm["data"]}


def window_of(port, table):
    ok, out = ch(port, f"SELECT engine_full FROM system.tables WHERE database = 'default' AND name = '{table}' FORMAT TSVRaw")
    m = re.search(r"non_replicated_deduplication_window = (\d+)", out) if ok else None
    return int(m.group(1)) if m else None


def normalise(table, text):
    """The chart's SHOW CREATE TABLE as the drift guard compares it: the window removed and, on otel_logs only, the ONE allowed extra
    column removed (it must be there exactly once). Anything else stays, so it is a difference."""
    out = SETTING.sub("", text)
    if table == "otel_logs" and out.count(EXTRA_COL) == 1:
        out = out.replace(EXTRA_COL, "")
    return out


# ---------------------------------------------------------------------------------------------------------- accepted differences --
# The real exporter (the collector image the charts run) makes the tables with `create_schema` true; our schema Job makes them for the
# collectors, which run with create_schema false. Where the exporter's own DDL moved away from ours (0.167.0, measured on ClickHouse 26.10),
# the difference is ACCEPTED here by name, as the exact text on each side. Nothing is ignored in general: each entry must apply exactly once
# to the exporter's text of its table (else it is stale: red), and after all entries the two texts must be equal (a further difference: red).
# The tables the Job makes stay as they are; adopting an exporter layout is a change of its own.
CODEC_NAME = "the codec level: ZSTD(3) in the exporter, ZSTD(1) in our tables"
TRACES_INDEXES_EXPORTER = """    INDEX idx_trace_id TraceId TYPE text(tokenizer = 'array') GRANULARITY 100000000,
    INDEX idx_res_attr_key mapKeys(ResourceAttributes) TYPE text(tokenizer = 'array') GRANULARITY 100000000,
    INDEX idx_res_attr_items ResourceAttributeItems TYPE text(tokenizer = 'array') GRANULARITY 100000000,
    INDEX idx_span_attr_key mapKeys(SpanAttributes) TYPE text(tokenizer = 'array') GRANULARITY 100000000,
    INDEX idx_span_attr_items SpanAttributeItems TYPE text(tokenizer = 'array') GRANULARITY 100000000,
    INDEX idx_duration Duration TYPE minmax GRANULARITY 1,
    INDEX idx_lower_span_name lower(SpanName) TYPE tokenbf_v1(32768, 3, 0) GRANULARITY 8
"""
TRACES_INDEXES_OURS = """    INDEX idx_trace_id TraceId TYPE bloom_filter(0.001) GRANULARITY 1,
    INDEX idx_res_attr_key mapKeys(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_res_attr_value mapValues(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_span_attr_key mapKeys(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_span_attr_value mapValues(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_duration Duration TYPE minmax GRANULARITY 1
"""
DICT_BLOCK = (", text_index_dictionary_block_size = 8192", "")
ACCEPTED = {
    "otel_logs": [("the text-index dictionary block size setting (ClickHouse 26.6 and later)", *DICT_BLOCK)],
    "krateo_audit": [("the text-index dictionary block size setting (ClickHouse 26.6 and later)", *DICT_BLOCK)],
    "otel_traces": [
        ("a ScopeAttributes column", "    `ScopeAttributes` Map(LowCardinality(String), String) CODEC(ZSTD(1)),\n", ""),
        ("Duration with the T64 codec", "`Duration` UInt64 CODEC(T64, ZSTD(1)),", "`Duration` UInt64 CODEC(ZSTD(1)),"),
        ("two ALIAS columns, ResourceAttributeItems and SpanAttributeItems",
         "    `ResourceAttributeItems` Array(String) ALIAS arrayMap(kv -> concat(kv.1, '=', kv.2), CAST(ResourceAttributes, 'Array(Tuple(String, String))')),\n"
         "    `SpanAttributeItems` Array(String) ALIAS arrayMap(kv -> concat(kv.1, '=', kv.2), CAST(SpanAttributes, 'Array(Tuple(String, String))')),\n", ""),
        ("text indexes instead of bloom filters, and idx_lower_span_name", TRACES_INDEXES_EXPORTER, TRACES_INDEXES_OURS),
        ("a PRIMARY KEY, and Timestamp at the end of ORDER BY",
         "PRIMARY KEY (ServiceName, SpanName, toDateTime(Timestamp))\nORDER BY (ServiceName, SpanName, toDateTime(Timestamp), Timestamp)",
         "ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))"),
        ("the text-index dictionary block size setting (ClickHouse 26.6 and later)", *DICT_BLOCK),
    ],
    "otel_traces_trace_id_ts": [
        ("Start and End as SimpleAggregateFunction without Delta, and no bloom filter on TraceId",
         "    `Start` SimpleAggregateFunction(min, DateTime) CODEC(ZSTD(1)),\n    `End` SimpleAggregateFunction(max, DateTime) CODEC(ZSTD(1))\n",
         "    `Start` DateTime CODEC(Delta(4), ZSTD(1)),\n    `End` DateTime CODEC(Delta(4), ZSTD(1)),\n"
         "    INDEX idx_trace_id TraceId TYPE bloom_filter(0.01) GRANULARITY 1\n"),
        ("AggregatingMergeTree, partitioned by week, ordered by TraceId",
         "ENGINE = AggregatingMergeTree\nPARTITION BY toStartOfWeek(Start)\nORDER BY (TraceId)",
         "ENGINE = MergeTree\nPARTITION BY toDate(Start)\nORDER BY (TraceId, Start)"),
    ],
    "otel_traces_trace_id_ts_mv": [
        ("Start and End as DateTime, selected with toDateTime()",
         "    `Start` DateTime,\n    `End` DateTime\n", "    `Start` DateTime64(9),\n    `End` DateTime64(9)\n"),
        ("min and max of toDateTime(Timestamp)",
         "    min(toDateTime(Timestamp)) AS Start,\n    max(toDateTime(Timestamp)) AS End",
         "    min(Timestamp) AS Start,\n    max(Timestamp) AS End"),
    ],
}


def accepted(table, exporter_text):
    """(the exporter's text with the named differences taken out, the names that did not apply exactly once)."""
    out, stale = exporter_text, []
    levels = set(re.findall(r"ZSTD\((\d+)\)", out))
    if not table.endswith("_mv") and ("3" not in levels or levels - {"3"} - {"1"}):
        stale.append(f"{CODEC_NAME} (levels found: {sorted(levels)})")
    out = out.replace("ZSTD(3)", "ZSTD(1)")
    for name, theirs, ours in ACCEPTED.get(table, []):
        if out.count(theirs) != 1:
            stale.append(name)
            continue
        out = out.replace(theirs, ours)
    return out, stale


def show(port, table):
    ok, out = ch(port, f"SHOW CREATE TABLE default.{table} FORMAT TSVRaw")
    return out if ok else None


# The day is yesterday (UTC), not a fixed date: the real otel_logs DDL has TTL TimestampTime + toIntervalDay(7), which
# drops a fixed-date row once it is 7 days old (llm-usage-writer-docker.py lost rows that way on 2026-12-08).
DAY = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
ROWS = [{"Timestamp": f"{DAY} 10:00:0{i}.000000000", "ServiceName": "dedup-test", "SeverityText": "INFO",
         "Body": f"line {n}"} for i, n in enumerate("ABCD")]


def block(*idx):
    return "\n".join(json.dumps(ROWS[i]) for i in idx)


def insert(port, table, rows, settings=""):
    return ch(port, f"INSERT INTO default.{table} (Timestamp, ServiceName, SeverityText, Body) {settings} FORMAT JSONEachRow\n" + rows)


class Env:
    """Throwaway files, one network, the containers started so far."""

    def __init__(self):
        self.work = pathlib.Path(tempfile.mkdtemp(prefix="otel-dedup-"))
        os.chmod(self.work, 0o755)
        self.started = []
        self.volumes = []
        sh("docker", "network", "create", NET)
        self.applied = {}
        self.pws = {u: secrets.token_urlsafe(24) for u in [*chusers.USERS, *chusers.PLAIN, "default"]}
        self.n = 0

    def ch_server(self, name, alias, startup=None, euc=None, volume=None):
        """startup None: a plain server (the exporter-only reference). Else the chart's users.d, then the schema applier run against it."""
        self.n += 1
        d = self.work / f"cfg{self.n}"
        d.mkdir()
        os.chmod(d, 0o755)
        port = free_port()
        cmd = ["docker", "run", "-d", "--name", name, "--network", NET, "--network-alias", alias, "-p", f"127.0.0.1:{port}:8123"]
        if volume:
            cmd += ["-v", f"{volume}:/var/lib/clickhouse"]
        if startup is None:
            cmd += ["-e", "CLICKHOUSE_SKIP_USER_SETUP=1"]
        else:
            (d / "users.yaml").write_text(yaml.safe_dump(euc, sort_keys=True))
            fd = os.open(d / "env", os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(chusers.env_file_lines(self.pws)) + "\nCLICKHOUSE_SKIP_USER_SETUP=1\n")
            os.chmod(d / "users.yaml", 0o644)
            cmd += ["--env-file", str(d / "env"),
                    "-v", f"{d}/users.yaml:/etc/clickhouse-server/users.d/99-extra-users-config.yaml:ro"]
        subprocess.run(cmd + [chusers.IMAGE], check=True, capture_output=True)
        self.started.append(name)
        ok = wait_ready(port)
        if ok and startup is not None:
            # The schema Job, as the first thing that runs against a new server: the chart's applier as chart_ddl.
            self.applied[name] = chusers.apply_schema(name, startup["cm"], "chart_ddl", self.pws["chart_ddl"], page_ddl_password=self.pws.get("page_ddl"))[0]
        return port if check(ok, f"[{name}] ClickHouse answers") else None

    def collector(self, name, alias, otlp_port=None, create_schema=True):
        self.n += 1
        cfg = self.work / f"coll{self.n}.yaml"
        ep = f"tcp://{alias}:9000"
        cfg.write_text(yaml.safe_dump({
            "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
            "exporters": {
                # the settings of the collector charts: the tables, create_schema, ttl 168h, MergeTree by default
                "clickhouse": {"endpoint": ep, "database": "default", "logs_table_name": "otel_logs", "traces_table_name": "otel_traces",
                               "metrics_table_name": "otel_metrics", "create_schema": create_schema, "ttl": "168h", "timeout": "10s"},
                "clickhouse/audit": {"endpoint": ep, "database": "default", "logs_table_name": "krateo_audit",
                                     "create_schema": create_schema, "ttl": "17568h", "timeout": "10s"}},
            "service": {"pipelines": {
                "logs": {"receivers": ["otlp"], "exporters": ["clickhouse", "clickhouse/audit"]},
                "traces": {"receivers": ["otlp"], "exporters": ["clickhouse"]},
                "metrics": {"receivers": ["otlp"], "exporters": ["clickhouse"]}}}}))
        os.chmod(cfg, 0o644)
        cmd = ["docker", "run", "-d", "--name", name, "--network", NET, "-v", f"{cfg}:/c.yaml:ro"]
        if otlp_port:
            cmd += ["-p", f"127.0.0.1:{otlp_port}:4318"]
        subprocess.run(cmd + [COLLECTOR_IMAGE, "--config", "/c.yaml"], check=True, capture_output=True)
        self.started.append(name)

    def stop(self, name):
        sh("docker", "stop", "-t", "20", name)

    def remove(self, name):
        sh("docker", "rm", "-f", name)
        if name in self.started:
            self.started.remove(name)

    def close(self):
        for n in reversed(self.started):
            sh("docker", "rm", "-f", n)
        for v in self.volumes:
            sh("docker", "volume", "rm", "-f", v)
        sh("docker", "network", "rm", NET)
        for p in sorted(self.work.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        self.work.rmdir()


def wait_tables(port, names, secs=60):
    for _ in range(secs):
        ok, out = ch(port, "SELECT groupArray(name) FROM system.tables WHERE database = 'default' AND name IN ('" + "','".join(names) + "') FORMAT TSVRaw")
        if ok and all(f"'{t}'" in out for t in names):
            return True
        time.sleep(1)
    return False


def otlp(port, path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except Exception as e:  # noqa: BLE001
        return str(e)[:80]


def main():
    euc, startup = render()
    scripts = startup["scripts"]
    # ------------------------------------------------------------------------------------------------ F. render --
    window_q = [s for s in scripts if "non_replicated_deduplication_window" in s["query"]]
    creates = [s for s in window_q if s["query"].lstrip().startswith("CREATE TABLE")]
    alters = [s for s in window_q if s["query"].startswith("ALTER TABLE")]
    check(len(creates) == 7 and len(alters) == 7, f"render: seven CREATE TABLE and seven ALTER steps carry the window ({len(creates)}, {len(alters)})")
    check(sorted(re.search(r"EXISTS\s+[`\"]default[`\"]\.[`\"](\w+)[`\"]", s["query"]).group(1) for s in creates) == sorted(SEVEN)
          and sorted(re.search(r"default\.(\w+)", s["query"]).group(1) for s in alters) == sorted(SEVEN), "render: exactly the seven tables, in both")
    check(all(re.search(r"non_replicated_deduplication_window = 30000$", s["query"].strip()) for s in window_q), "render: the default window is 30000 in every step")
    logs_create = next(s for s in creates if "`otel_logs`" in s["query"])
    every_add = [s for s in scripts if "ADD COLUMN" in s["query"]]
    add_col = [s for s in every_add if "ALTER TABLE default.otel_logs" in " ".join(s["query"].split())]
    check(sorted(re.search(r"ALTER TABLE\s+(\S+)", s["query"]).group(1) for s in every_add) == ["default.krateo_audit_seal", "default.otel_logs"],
          "render: two steps add columns, one on otel_logs and one on krateo_audit_seal, and no other")
    check(all("= 0 FROM system.tables" in s["guard"] for s in creates), "render: every CREATE TABLE is guarded by a table-does-not-exist SELECT (no DDL when the table exists)")
    check(all(f"!= '30000'" in s["guard"] and "system.tables" in s["guard"] for s in alters),
          "render: every window ALTER is guarded by the live setting differing from the window (no DDL when it is already set)")
    check(len(add_col) == 1 and "system.columns" in add_col[0]["guard"] and " ".join(add_col[0]["query"].split()) == "ALTER TABLE default.otel_logs ADD COLUMN IF NOT EXISTS TimestampTime DateTime DEFAULT toDateTime(Timestamp) AFTER Timestamp"
          and scripts.index(add_col[0]) == scripts.index(logs_create) + 1, "render: ONE ADD COLUMN step, guarded by system.columns, right after the otel_logs CREATE")
    check(sum("TimestampTime" in s["query"] for s in creates) == 1 and logs_create["query"].count("TimestampTime") == 1, "render: TimestampTime is in the otel_logs CREATE only, once")
    check(not any("krateo_" in s["query"] for s in window_q), "render: no dedup step names a krateo_* table")
    last = [re.sub(r"^\d+-", "", s["name"]) for s in scripts[-2:]]
    check(scripts[0]["query"].strip() == "CREATE DATABASE IF NOT EXISTS cmp ENGINE = Atomic" and last == ["database-llm_usage", "report-collector-user-views"]
          and scripts[-2]["query"].strip() == "CREATE DATABASE IF NOT EXISTS llm_usage ENGINE = Atomic",
          f"render: cmp first; the last two steps are llm_usage and the report on the collectors' views, in this order ({last})")
    check(scripts[-1]["name"] + ".report" in startup["cm"] and scripts[-1]["query"].lstrip().startswith("SELECT ") and ";" not in scripts[-1]["query"],
          "render: the last step is a report, one SELECT that changes nothing")
    first_view = min(i for i, s in enumerate(scripts) if "MATERIALIZED VIEW" in s["query"] and "otel_traces_trace_id_ts_mv" not in s["query"])  # the billing views; the trace-id view is a collector table
    check(max(scripts.index(s) for s in window_q) < first_view, "render: every dedup step comes before the billing views, whose guards need the metric tables")
    _, startup_x = render("--set", "global.otelDedup.window=12345")
    xs = [s for s in startup_x["scripts"] if "non_replicated_deduplication_window" in s["query"]]
    check(len(xs) == 14 and all(re.search(r"non_replicated_deduplication_window = 12345$", s["query"].strip()) for s in xs), "render: a custom window (12345) is in all 14 steps")
    _, startup_0 = render("--set", "global.otelDedup.window=0")
    z = [s for s in startup_0["scripts"] if "non_replicated_deduplication_window" in s["query"]]
    zl = [s for s in startup_0["scripts"] if s["query"].lstrip().startswith("CREATE TABLE")]
    check(len(z) == 0 and len(zl) == 14 and all("non_replicated_deduplication_window" not in s["query"] for s in startup_0["scripts"]),
          "render: window 0 renders no window clause and no dedup ALTER anywhere; the 14 CREATE TABLEs are the nine collector tables (the seven with the window, krateo_audit and the trace-id lookup table), the three billing and maintenance tables and the two audit page tables (krateo_audit_page_data_2, page_check_2)")
    check(sh("helm", "template", "t", str(ROOT / "charts/krateo-observability"), "--set", "global.otelDedup.window=-1").returncode != 0,
          "render: a negative window is refused by the schema")
    WINDOW = 30000

    env = Env()
    try:
        # --------------------------------------------------------------------------- A. the real exporter's tables --
        pa = env.ch_server(f"dedup-a-{PID}", "dedup-a")
        if pa is None:
            return 1
        env.collector(f"dedup-ca-{PID}", "dedup-a")
        if not check(wait_tables(pa, SEVEN + EXTRA), "[A] the exporter made the seven tables, the trace-id lookup table and view, and krateo_audit"):
            print(sh("docker", "logs", f"dedup-ca-{PID}").stderr[-1500:])
            return 1
        ref = {t: show(pa, t) for t in SEVEN + EXTRA}
        check(all(ref.values()) and all("non_replicated_deduplication_window" not in v for v in ref.values()),
              "[A] reference: SHOW CREATE TABLE of the exporter's seven tables, with no window")
        # The exporter's text, less the named accepted differences (see ACCEPTED). From here on `ref` is what OUR tables must equal.
        ref_exporter = ref
        ref, stale_by_table = {}, {}
        for tbl, txt in ref_exporter.items():
            ref[tbl], stale_by_table[tbl] = accepted(tbl, txt or "")
        for tbl in SEVEN + EXTRA:
            check(not stale_by_table[tbl], f"[A] every accepted difference is present in the exporter's {tbl}" +
                  ("" if not stale_by_table[tbl] else ": not found exactly once: " + "; ".join(stale_by_table[tbl])))
        # Controls: a text that does not carry the differences (ours, as it was) reports every entry stale, and one more difference is not hidden.
        for tbl in ("otel_traces", "otel_traces_trace_id_ts"):
            _, stale_ctl = accepted(tbl, ref[tbl])
            check(len(stale_ctl) == len(ACCEPTED[tbl]) + 1, f"[A] control: {tbl} without the differences reports each accepted entry as missing ({len(stale_ctl)})")
        extra_line, _ = accepted("otel_logs", ref_exporter["otel_logs"].replace("\nENGINE", "\n    `Unlisted` String,\nENGINE", 1))
        check(extra_line != ref["otel_logs"], "[A] control: a difference that is not in the list stays a difference")
        check("TYPE text(" in ref["otel_logs"], "[A] the exporter picked the text indexes on 26.10 (what the scripts copy)")

        # ----------------------------------------------------------------------------------------- B. fresh install --
        pb_name = f"dedup-b-{PID}"
        pb = env.ch_server(pb_name, "dedup-b", startup, euc)
        if pb is None:
            return 1
        check(env.applied.get(pb_name) == 0, "[B] the schema applier succeeded")
        check(not chusers.server_errors(chusers.server_log(pb_name) or ["unreadable"]), "[B] no server <Error> at that start")
        for t in SEVEN:
            got = show(pb, t)
            same = got is not None and normalise(t, got) == ref[t]
            check(got is not None and f"non_replicated_deduplication_window = {WINDOW}" in got and same,
                  f"[B] drift guard, {t}: SHOW CREATE TABLE equals the real exporter's plus exactly the window {WINDOW}")
            if got is not None and not same:
                print("\n".join(list(difflib.unified_diff(ref[t].splitlines(), normalise(t, got).splitlines(), "exporter", "chart", lineterm=""))))
        for t in EXTRA:
            got = show(pb, t)
            same = got is not None and normalise(t, got) == ref[t]
            check(same and "non_replicated_deduplication_window" not in got,
                  f"[B] drift guard, {t}: SHOW CREATE TABLE equals the real exporter's, with no window")
            if got is not None and not same:
                print("\n".join(list(difflib.unified_diff(ref[t].splitlines(), normalise(t, got).splitlines(), "exporter", "chart", lineterm=""))))
        logs_text = show(pb, "otel_logs") or ""
        check(logs_text.index("`Timestamp` ") < logs_text.index(EXTRA_COL) < logs_text.index("`TraceId`"),
              "[B] otel_logs: TimestampTime is the second column, right after Timestamp")
        # The drift guard's controls: anything but that one column on otel_logs is still drift.
        extra = "    `Unexpected` String,\n"
        controls = [
            ("an extra column on otel_logs", "otel_logs", logs_text.replace(EXTRA_COL, EXTRA_COL + extra)),
            ("TimestampTime with another definition", "otel_logs", logs_text.replace(EXTRA_COL, EXTRA_COL.replace("DateTime DEFAULT", "DateTime CODEC(ZSTD(1)) DEFAULT"))),
            ("TimestampTime twice", "otel_logs", logs_text.replace(EXTRA_COL, EXTRA_COL * 2)),
            ("a different column instead of TimestampTime", "otel_logs", logs_text.replace(EXTRA_COL, extra)),
            ("TimestampTime on otel_traces", "otel_traces", (show(pb, "otel_traces") or "").replace("    `TraceId`", EXTRA_COL + "    `TraceId`", 1)),
            ("a changed ORDER BY on otel_logs", "otel_logs", logs_text.replace("ORDER BY", "ORDER BY TimestampTime,", 1)),
        ]
        for what, t, text in controls:
            check(text != (show(pb, t) or "") and normalise(t, text) != ref[t], f"[B] control: {what} is still drift")
        check(normalise("otel_logs", logs_text) == ref["otel_logs"], "[B] the allowed difference alone is not drift (control)")
        check(ch(pb, "SELECT count() FROM system.tables WHERE database = 'showback' AND name IN ('mv_otel_usage_gauge', 'mv_otel_usage_sum')") == (True, "2"),
              "[B] the billing views exist after the FIRST start (the metric tables they read are made before them)")
        before_b = {tbl: show(pb, tbl) for tbl in SEVEN + EXTRA}  # the DDL as the scripts left it, before the collector exists
        coll_b, otlp_port = f"dedup-cb-{PID}", free_port()
        env.collector(coll_b, "dedup-b", otlp_port, create_schema=False)
        check(wait_tables(pb, ["krateo_audit"]), "[B] krateo_audit exists (made by the scripts; the collector runs with create_schema false)")
        # The tables exist before the collector does now, so the table wait no longer waits for it: wait until it answers OTLP.
        for _ in range(90):
            if otlp(otlp_port, "/v1/logs", {"resourceLogs": []}) == 200:
                break
            time.sleep(1)
        check(otlp(otlp_port, "/v1/logs", {"resourceLogs": []}) == 200, "[B] the collector started with ClickHouse's tables in place and answers OTLP")
        check(window_of(pb, "krateo_audit") is None, "[B] krateo_audit has no window")
        check(all(show(pb, t) is not None and normalise(t, show(pb, t)) == ref[t] and window_of(pb, t) == WINDOW for t in SEVEN),
              "[B] the seven tables are as the scripts made them")
        check(all(v is not None for v in before_b.values()) and all(show(pb, tbl) == before_b[tbl] for tbl in SEVEN + EXTRA),
              "[B] the collector changed no table: SHOW CREATE TABLE of all ten is byte for byte what it was before the collector started")
        now = int(time.time() * 1e9)
        res = {"attributes": [{"key": "service.name", "value": {"stringValue": "dedup-e2e"}}]}
        st = [otlp(otlp_port, "/v1/logs", {"resourceLogs": [{"resource": res, "scopeLogs": [{"logRecords": [
                  {"timeUnixNano": str(now), "severityText": "INFO", "body": {"stringValue": "hello"}}]}]}]}),
              otlp(otlp_port, "/v1/traces", {"resourceSpans": [{"resource": res, "scopeSpans": [{"spans": [
                  {"traceId": "0123456789abcdef0123456789abcdef", "spanId": "0123456789abcdef", "name": "op", "kind": 1,
                   "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000)}]}]}]}),
              otlp(otlp_port, "/v1/metrics", {"resourceMetrics": [{"resource": res, "scopeMetrics": [{"metrics": [
                  {"name": "m", "gauge": {"dataPoints": [{"timeUnixNano": str(now), "asDouble": 1.5}]}}]}]}]})]
        check(st == [200, 200, 200], f"[B] the collector accepted logs, traces and metrics over OTLP ({st})")
        for t in ("otel_logs", "otel_traces", "otel_metrics_gauge", "krateo_audit"):
            q = f"SELECT count() FROM default.{t} WHERE ServiceName = 'dedup-e2e'"
            for _ in range(40):
                if ch(pb, q) == (True, "1"):
                    break
                time.sleep(1)
            check(ch(pb, q) == (True, "1"), f"[B] the collector's insert landed in {t}")

        # The column list of the real exporter's INSERT into otel_logs, from query_log (the collector wrote above).
        ch(pb, "SYSTEM FLUSH LOGS")
        ok, qtext = ch(pb, "SELECT query FROM system.query_log WHERE type = 'QueryStart' AND query LIKE 'INSERT INTO %otel_logs%' ORDER BY event_time DESC LIMIT 1 FORMAT TSVRaw")
        m = re.search(r"otel_logs[`\"]?\s*(?:SETTINGS[^(]*)?\(([^)]*)\)", qtext) if ok else None
        exporter_cols = [c.strip().strip('`"') for c in m.group(1).split(",")] if m else []
        check(len(exporter_cols) >= 14 and "Timestamp" in exporter_cols and "TimestampTime" not in exporter_cols,
              f"[G] the real exporter's INSERT column list was read from query_log ({len(exporter_cols)} columns, none is TimestampTime)")

        def exporter_insert(port, ts, body):
            """A row inserted as the exporter does: its column list, no TimestampTime."""
            vals = {"Timestamp": f"toDateTime64('{ts}', 9)", "SeverityText": "'INFO'", "SeverityNumber": "9", "ServiceName": "'ts-test'", "Body": f"'{body}'",
                    "TraceFlags": "0", "ResourceAttributes": "map('a','b')", "ScopeAttributes": "map()", "LogAttributes": "map()"}
            sel = ", ".join(vals.get(c, "''") for c in exporter_cols)
            return ch(port, f"INSERT INTO default.otel_logs ({', '.join(exporter_cols)}) SELECT {sel}")

        def tt_ok(port, body, ts):
            return ch(port, f"SELECT TimestampTime = toDateTime(Timestamp) AND TimestampTime = toDateTime('{ts}') FROM default.otel_logs WHERE Body = '{body}'") == (True, "1")

        if exporter_cols:
            TS1 = f"{DAY} 10:00:01"
            check(exporter_insert(pb, TS1 + ".123456789", "g1")[0], "[G.1] fresh server: a row inserted with the exporter's column list (no TimestampTime)")
            check(tt_ok(pb, "g1", TS1), "[G.1] TimestampTime = toDateTime(Timestamp) on that row")
            check(ch(pb, "SELECT position FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime'") == (True, "2"),
                  "[G.1] TimestampTime is the second column of the fresh otel_logs")

        # ------------------------------------------------------------------------------------------ E. regression --
        def count(table):
            return ch(pb, f"SELECT count() FROM default.{table} WHERE ServiceName = 'dedup-test'")

        for table, with_window in (("otel_logs", True), ("krateo_audit", False)):
            tag = f"{table} ({'window' if with_window else 'NO window, the control'})"
            check(insert(pb, table, block(0, 1))[0] and insert(pb, table, block(0, 1))[0], f"[E] {tag}: block 1 (rows A, B) sent twice (a retry after a lost reply)")
            w = "2" if with_window else "4"
            check(count(table) == (True, w), f"[E] {tag}: {'ONE copy of the block' if with_window else 'the block stored TWICE'}: {w} rows ({count(table)[1]})")
            check(insert(pb, table, block(1, 2))[0], f"[E] {tag}: block 2 (rows B, C), sharing row B with block 1")
            w = "4" if with_window else "6"
            check(count(table) == (True, w), f"[E] {tag}: a different block sharing a row is kept whole: {w} rows ({count(table)[1]})")
            ok, out = ch(pb, f"SELECT Body, count() FROM default.{table} WHERE ServiceName = 'dedup-test' GROUP BY Body ORDER BY Body FORMAT TSVRaw")
            want_rows = "line A\t1\nline B\t2\nline C\t1" if with_window else "line A\t2\nline B\t3\nline C\t1"
            check(ok and out == want_rows, f"[E] {tag}: rows per body {out.replace(chr(10), ' | ')}")
        s = "SETTINGS async_insert=1, wait_for_async_insert=1, async_insert_deduplicate=0"
        check(insert(pb, "otel_logs", block(3), s)[0] and insert(pb, "otel_logs", block(3), s)[0], "[E] otel_logs: block 3 sent twice with async_insert=1, async_insert_deduplicate=0")
        check(ch(pb, "SELECT count() FROM default.otel_logs WHERE Body = 'line D'") == (True, "1"), "[E] otel_logs: as the exporter forces async_insert: ONE copy")
        for t in SEVEN:
            ok, text = ch(pb, f"SHOW CREATE TABLE default.{t} FORMAT TSVRaw")
            check(ok and "ttl_only_drop_parts = 1" in text and "TTL " in text and "index_granularity" in text, f"[E] {t}: its TTL and its other settings are intact beside the window")
        env.remove(coll_b)

        # ------------------------------------------------------------------------------------------------ C. upgrade --
        vol = f"dedup-vol-{PID}"
        sh("docker", "volume", "create", vol)
        env.volumes.append(vol)
        pc1_name = f"dedup-c1-{PID}"
        pc1 = env.ch_server(pc1_name, "dedup-c", volume=vol)
        if pc1 is None:
            return 1
        coll_c = f"dedup-cc-{PID}"
        env.collector(coll_c, "dedup-c")
        if not check(wait_tables(pc1, SEVEN + ["krateo_audit"]), "[C] before the upgrade: the exporter made the tables, without the setting"):
            return 1
        check(all(window_of(pc1, t) is None for t in SEVEN + ["krateo_audit"]), "[C] none of them has a window (an install from before 0.1.87)")
        ch(pc1, "INSERT INTO default.otel_logs (Timestamp, ServiceName, Body) VALUES (now64(9), 'dedup-upgrade', 'kept')")
        ch(pc1, "INSERT INTO default.otel_metrics_gauge (TimeUnix, ServiceName, MetricName, Value) VALUES (now(), 'dedup-upgrade', 'm', 1)")
        env.remove(coll_c)
        env.stop(pc1_name)
        env.remove(pc1_name)
        pc2_name = f"dedup-c2-{PID}"
        pc2 = env.ch_server(pc2_name, "dedup-c", startup, euc, volume=vol)
        if pc2 is None:
            return 1
        check(env.applied.get(pc2_name) == 0, "[C] the schema applier succeeded on the existing tables")
        check(all(window_of(pc2, t) == WINDOW for t in SEVEN), f"[C] UPGRADE over tables created without the setting: the seven have the window {WINDOW} (ALTER)")
        check(window_of(pc2, "krateo_audit") is None and show(pc2, "krateo_audit") is not None, "[C] krateo_audit is untouched")
        check(ch(pc2, "SELECT count() FROM default.otel_logs WHERE ServiceName = 'dedup-upgrade'") == (True, "1")
              and ch(pc2, "SELECT count() FROM default.otel_metrics_gauge WHERE ServiceName = 'dedup-upgrade'") == (True, "1"), "[C] the rows written before the upgrade are still there")
        check(not chusers.server_errors(chusers.server_log(pc2_name) or ["unreadable"]), "[C] no server <Error> at that start")
        ch(pc2, "ALTER TABLE default.otel_logs MODIFY SETTING non_replicated_deduplication_window = 100")
        env.stop(pc2_name)
        env.remove(pc2_name)
        pc3 = env.ch_server(f"dedup-c3-{PID}", "dedup-c", startup, euc, volume=vol)
        if pc3 is None:
            return 1
        check(all(window_of(pc3, t) == WINDOW for t in SEVEN), "[C] the next start replaces an older value (100) and keeps the others; a second start fails nothing")

        # ----------------------------------------------------------------------------- G.2 a table without the column --
        def table_on_volume(label, ddl):
            """A plain server on a new volume, the table made from ddl, then stopped; returns the volume."""
            v = f"dedup-{label}-vol-{PID}"
            sh("docker", "volume", "create", v)
            env.volumes.append(v)
            name = f"dedup-{label}1-{PID}"
            port = env.ch_server(name, f"dedup-{label}", volume=v)
            if port is None:
                return None
            ok, out = ch(port, ddl)
            check(ok, f"[G] {label}: the table is made before the scripts run" + ("" if ok else f" ({out[:200]})"))
            return v, port, name

        if exporter_cols:
            create_q = next(x["query"] for x in scripts if x["query"].lstrip().startswith("CREATE TABLE") and "`otel_logs`" in x["query"])
            create_087 = re.sub(r"\n\s*`TimestampTime` DateTime DEFAULT toDateTime\(Timestamp\),", "", create_q)
            check("TimestampTime" not in create_087, "[G.2] the 0.1.87 shape: the chart's CREATE without the column")
            got = table_on_volume("g2", create_087)
            if got:
                vol2, p2, n2 = got
                check(ch(p2, "SELECT count() FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime'") == (True, "0"),
                      "[G.2] before the upgrade the table has no TimestampTime")
                check(exporter_insert(p2, f"{DAY} 10:00:02.000000001", "g2old")[0], "[G.2] a row written before the upgrade")
                env.stop(n2)
                env.remove(n2)
                n2b = f"dedup-g22-{PID}"
                p2b = env.ch_server(n2b, "dedup-g2", startup, euc, volume=vol2)
                if p2b is not None:
                    check(env.applied.get(n2b) == 0, "[G.2] the schema applier succeeded")
                    check(ch(p2b, "SELECT position, type, default_expression FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime' FORMAT TSVRaw")
                          == (True, "2\tDateTime\ttoDateTime(Timestamp)"), "[G.2] the scripts added TimestampTime after Timestamp, DateTime DEFAULT toDateTime(Timestamp)")
                    check(tt_ok(p2b, "g2old", f"{DAY} 10:00:02"), "[G.2] the row written before reads TimestampTime = toDateTime(Timestamp)")
                    check(exporter_insert(p2b, f"{DAY} 10:00:03.500000000", "g2new")[0] and tt_ok(p2b, "g2new", f"{DAY} 10:00:03"),
                          "[G.2] a new row inserted as the exporter does fills TimestampTime")
                    check(window_of(p2b, "otel_logs") == WINDOW, "[G.2] the window is applied as well")
                    check(not chusers.server_errors(chusers.server_log(n2b) or ["unreadable"]), "[G.2] no server <Error> at that start")

        # ------------------------------------------------------------------- G.3 a table that already has the column --
        OLD_DDL = """CREATE TABLE default.otel_logs (
            Timestamp DateTime64(9) CODEC(Delta(8), ZSTD(1)),
            TimestampTime DateTime DEFAULT toDateTime(Timestamp),
            TraceId String CODEC(ZSTD(1)), SpanId String CODEC(ZSTD(1)), TraceFlags UInt8,
            SeverityText LowCardinality(String) CODEC(ZSTD(1)), SeverityNumber UInt8,
            ServiceName LowCardinality(String) CODEC(ZSTD(1)), Body String CODEC(ZSTD(1)),
            ResourceSchemaUrl LowCardinality(String) CODEC(ZSTD(1)),
            ResourceAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
            ScopeSchemaUrl LowCardinality(String) CODEC(ZSTD(1)), ScopeName String CODEC(ZSTD(1)),
            ScopeVersion LowCardinality(String) CODEC(ZSTD(1)),
            ScopeAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)),
            LogAttributes Map(LowCardinality(String), String) CODEC(ZSTD(1)), EventName String CODEC(ZSTD(1))
        ) ENGINE = MergeTree PARTITION BY toDate(TimestampTime) PRIMARY KEY (ServiceName, TimestampTime)
        ORDER BY (ServiceName, TimestampTime, Timestamp) TTL TimestampTime + toIntervalDay(7)"""
        if exporter_cols:
            got = table_on_volume("g3", OLD_DDL)
            if got:
                vol3, p3, n3 = got
                check(exporter_insert(p3, f"{DAY} 10:00:04.000000000", "g3old")[0], "[G.3] a row in the old-exporter-shaped table")
                before = ch(p3, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'otel_logs' FORMAT TSVRaw")[1]
                env.stop(n3)
                env.remove(n3)
                for rnd in (1, 2):
                    n3b = f"dedup-g3{rnd + 1}-{PID}"
                    p3b = env.ch_server(n3b, "dedup-g3", startup, euc, volume=vol3)
                    if p3b is None:
                        break
                    check(env.applied.get(n3b) == 0, f"[G.3] start {rnd}: the schema applier succeeded on the table that has the column")
                    after = ch(p3b, "SELECT create_table_query FROM system.tables WHERE database = 'default' AND name = 'otel_logs' FORMAT TSVRaw")[1]
                    keep = "PARTITION BY toDate(TimestampTime) PRIMARY KEY (ServiceName, TimestampTime) ORDER BY (ServiceName, TimestampTime, Timestamp) TTL TimestampTime + toIntervalDay(7)"
                    norm = lambda q: " ".join(q.replace("\\n", " ").split())
                    check(keep in norm(before) and keep in norm(after) and after.count("TimestampTime") == before.count("TimestampTime"),
                          f"[G.3] start {rnd}: the table is as it was (still partitioned by toDate(TimestampTime), the same key, one TimestampTime column; only the window is added)")
                    check(ch(p3b, "SELECT count() FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime'") == (True, "1"), f"[G.3] start {rnd}: one TimestampTime column")
                    check(ch(p3b, "SELECT count() FROM default.otel_logs WHERE Body = 'g3old'") == (True, "1") and tt_ok(p3b, "g3old", f"{DAY} 10:00:04"), f"[G.3] start {rnd}: the row is intact")
                    check(not chusers.server_errors(chusers.server_log(n3b) or ["unreadable"]), f"[G.3] start {rnd}: no server <Error>")
                    if rnd == 1:
                        env.stop(n3b)
                        env.remove(n3b)

        # ------------------------------------------------------------------------------------------- D. window 0 --
        pd = env.ch_server(f"dedup-d-{PID}", "dedup-d", startup_0, euc)
        if pd is None:
            return 1
        check(env.applied.get(f"dedup-d-{PID}") == 0, "[D] the schema applier succeeded with window 0")
        check(all(show(pd, t) is not None and normalise(t, show(pd, t)) == ref[t] for t in SEVEN + EXTRA),
              "[D] window 0: every table is created, equal to the real exporter's, and no setting is altered")
        check(all(window_of(pd, t) == 0 or window_of(pd, t) is None for t in SEVEN + EXTRA), "[D] window 0: no table carries a window")
        check(ch(pd, "SELECT count() FROM system.columns WHERE database = 'default' AND table = 'otel_logs' AND name = 'TimestampTime'") == (True, "1"),
              "[D] window 0: otel_logs has TimestampTime (its scripts do not depend on the window)")
        check(window_of(pd, "otel_logs") in (0, None), "[D] window 0: the otel_logs table has no window clause (ClickHouse's default is 0, no deduplication)")
    finally:
        env.close()
    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
