#!/usr/bin/env python3
"""The dashboard's tile queries against the single SLI source (observability#243).

Holds, for the HyperDX dashboard "CMP performance SLOs" that charts/krateo-observability renders:

  1. The statements that were in ops/slo-alert/sli-span-metrics.sql before the dashboard series were
     added are byte-identical: the file starts with exactly the first 13,197 bytes (sha256 pinned
     below) of the committed original.
  2. charts/krateo-observability/files/sli-span-metrics.sql, the copy the chart renders from, is
     byte-equal to ops/slo-alert/sli-span-metrics.sql.
  3. Every tile's sqlTemplate in the rendered dashboard is the text of its statement in the file with
     nothing changed but the comments, the final `;` and the three parameters (the same rule
     _slo-dashboard.tpl applies, re-done here in Python) -- and, for the seven tiles whose statement
     returns more than the tile draws (five p95 series: ts, p95_ms; two failure shares: ts,
     failure_share), that text wrapped as `SELECT <those columns> FROM (<statement>) ORDER BY ts`:
     HyperDX 2.46.0 draws EVERY numeric column of a SQL line tile as a series (its own chart
     instructions say "Each numeric column will be plotted as a separate series"; inferValueColumns
     in ChartUtils.tsx), so the wrapper is what keeps the tiles drawing what they drew before the
     statements gained columns for the portal. And every SERIES/DIAGNOSTIC statement in
     the file is a tile of the dashboard and the other way round; and the 12 tiles have the order, titles
     and layout of the dashboard on a production cluster (x, y, w, h on 12 columns).
  4. Each RENDERED tile query (HyperDX's {startDateMilliseconds:Int64} etc.) runs on ClickHouse
     26.10.3.7, the version a production cluster runs, over the fixture rows of tests/sli-span-metrics-docker.py,
     twice (TimeUnix DateTime and DateTime64(9), as that test does):
       * with one bucket for the whole window, the series returns the value the corresponding SLI
         statement above returns for the same window: p95_upper_ms (NULL where the statement says
         inf) for the five latency tiles, sli_errors / calls for the two failure shares;
       * the RESULT COLUMNS of each of those seven tiles are exactly the pre-change ones (names and order),
         while the statement itself, run unwrapped, returns the pre-change columns first (same values, row
         for row) and then the portal's: p95_lower_ms and samples on the latency series, failed and total on
         the failure shares, held to an independent Python computation per bucket and, for one bucket, to the
         file's SLI statements (p95_lower_ms, n, sli_errors, calls). The fixtures hold a p95 in the first
         bucket (lower edge 0), one in the overflow bucket, two layouts in one bucket and buckets with no
         calls (no row); the test asserts each of them is there, so the checks cannot pass empty;
       * with 10-minute buckets it returns, bucket by bucket, what an independent Python computation
         of the definition gives, for every SLI tile including the two with no statement above
         (widget fetch 4xx, SLI spans by span name);
       * the two RUM-ingest diagnostics, over CUMULATIVE counters with a pod restart (a new series), a
         series whose only baseline is outside the 5-minute lookback, and another outcome that must not count;
       * tile 12, the abandoned share, over otel_traces: per action and bucket, abandoned / interactions,
         with spans of another service, another scope, another action, another value of the attribute, no
         attribute, and the window's edges.

Run: python3 tests/slo-dashboard-sql-docker.py [repo-root]     (needs helm, docker, PyYAML)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import calendar
import datetime as dt
import fractions
import hashlib
import importlib.util
import json
import math
import pathlib
import re
import subprocess
import sys
import time

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sys.path.insert(0, str(ROOT / "tests"))
from slo_grid import grid_problems  # noqa: E402
spec = importlib.util.spec_from_file_location("sli", ROOT / "tests" / "sli-span-metrics-docker.py")
sli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sli)

CANONICAL = "ops/slo-alert/sli-span-metrics.sql"
VENDORED = "charts/krateo-observability/files/sli-span-metrics.sql"
CHART = "charts/krateo-observability"
# The file as it was before the dashboard series were appended (main at 557965d, 2026-11-29).
ORIGINAL_BYTES = 13197
ORIGINAL_SHA256 = "3c1425bf836e71087cf909c286294d8a1bea42580eacc91b0600a2fbea28f69b"
# Tile id -> the SLI statement of the file it is the time series of (None: no statement above).
LATENCY = {"page-load-p95": "krateo.page.load", "composition-open-p95": "krateo.composition.open",
           "form-submit-p95": "krateo.form.submit", "page-publish-p95": "krateo.page.publish", "api-p95": None}
# The dashboard on a production cluster (frontend's order and pairing) on HyperDX's 24-column grid: id -> (x, y, w, h, title).
LAYOUT = {
    "page-load-p95": (0, 3, 16, 8, "Page load p95 (ms) — krateo.page.load (target 2 s)"),
    "rum-attributes-dropped": (16, 3, 8, 8, "RUM attributes dropped by snowplow"),
    "composition-open-p95": (0, 11, 8, 8, "Composition open p95 (ms) (target 2 s)"),
    "form-submit-p95": (8, 11, 8, 8, "Form submit p95 (ms) (target 2 s)"),
    "rum-spans-dropped-name": (16, 11, 8, 8, "RUM spans dropped for their NAME (a naming mistake if > 0)"),
    "page-publish-p95": (0, 19, 8, 8, "Page publish p95 (ms) (target 2 s)"),
    "widget-fetch-failure-share": (8, 19, 8, 8, "Widget fetch failure share (5xx or no response; 4xx is not a failure)"),
    "widget-fetch-4xx": (16, 19, 8, 8, "Widget fetch 4xx (shown, not counted as failures)"),
    "api-p95": (0, 27, 12, 8, "snowplow p95 (ms), all routes — Server spans (target 500 ms)"),
    "api-failure-share": (12, 27, 12, 8, "snowplow failure share (5xx or no response)"),
    "sli-spans-by-name": (0, 35, 12, 8, "SLI spans counted, by span name (the traffic behind every SLI)"),
    "abandoned-share": (12, 35, 12, 6, "Abandoned share per action, from SAMPLED traces (a sudden fall with steady traffic = the flag broke)"),
    # 0.1.109: the maintenance-aware figures, each with its excluded time beside it (tests/maintenance-sli-docker.py holds their queries)
    "api-availability-maint": (0, 43, 16, 8, "snowplow availability, maintenance excluded (call-based: says nothing about a period with no calls)"),
    "api-availability-maint-excluded": (16, 43, 8, 8, "Maintenance time excluded (seconds per bucket)"),
    "page-ready-p95-maint": (0, 51, 16, 8, "Page ready p95 (ms), hard loads, complete pages, maintenance excluded (target 2 s)"),
    "page-ready-p95-maint-excluded": (16, 51, 8, 8, "Maintenance time excluded (seconds per bucket)"),
    "error-rate-maint": (0, 59, 16, 8, "Error log lines per bucket, maintenance excluded"),
    "error-rate-maint-excluded": (16, 59, 8, 8, "Maintenance time excluded (seconds per bucket)"),
}
EXPECTED_TILES = list(LAYOUT)
# The text tile that comes first (id, x, y, w, h) and its config: it points readers at the portal, and carries no query.
POINTER = ("slo-portal-pointer", 0, 0, 24, 3)
POINTER_CONFIG = {"displayType": "markdown", "select": [], "source": "", "where": "",
                  "markdown": "**Primary view: Krateo portal \u2192 Observability \u2192 SLOs** (platform admins). This dashboard is the "
                              "deep-dive: same SLI definitions (ops/slo-alert/sli-span-metrics.sql), sliceable by any attribute."}
# The tiles whose statement returns more than the tile draws: id -> the columns the tile selected before the portal's were added.
TILE_COLS = {"page-load-p95": ["ts", "p95_ms"], "composition-open-p95": ["ts", "p95_ms"], "form-submit-p95": ["ts", "p95_ms"],
             "page-publish-p95": ["ts", "p95_ms"], "api-p95": ["ts", "p95_ms"],
             "api-failure-share": ["ts", "failure_share"], "widget-fetch-failure-share": ["ts", "failure_share"],
             "api-availability-maint": ["ts", "availability"], "page-ready-p95-maint": ["ts", "p95_ms"], "error-rate-maint": ["ts", "errors"],
             "api-availability-maint-excluded": ["ts", "maintenance_seconds"], "page-ready-p95-maint-excluded": ["ts", "maintenance_seconds"],
             "error-rate-maint-excluded": ["ts", "maintenance_seconds"]}
# A tile named <id>-excluded runs the statement of <id> (the template's `from`), wrapped to draw maintenance_seconds only.
def statement_id(tid):
    return tid[:-len("-excluded")] if tid.endswith("-excluded") else tid
# What the portal gets after them.
EXTRA_COLS = {"p95_ms": ["p95_lower_ms", "samples"], "failure_share": ["failed", "total"]}


def wrapped(sql, tid):
    """The tile's query as the chart renders it: the statement, wrapped to select only the tile's own columns."""
    return f"SELECT {', '.join(TILE_COLS[tid])}\nFROM (\n{sql}\n)\nORDER BY ts" if tid in TILE_COLS else sql

SUBS = (("{start:DateTime64(9)}", "fromUnixTimestamp64Milli({startDateMilliseconds:Int64})"),
        ("{end:DateTime64(9)}", "fromUnixTimestamp64Milli({endDateMilliseconds:Int64})"),
        ("{step:UInt32}", "{intervalSeconds:Int64}"))

fails = 0


def check(ok, msg):
    global fails
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    fails += not ok
    return ok


# --- the file ----------------------------------------------------------------------------------

def file_blocks(text):
    """{(kind, id): normalized statement} for every `-- === SERIES|DIAGNOSTIC tile=<id> ===` block.
    Normalized as the chart does: the header line goes, then comment lines, then blank lines, then
    the surrounding whitespace and one final `;`. (Parameters are swapped separately.)"""
    out = {}
    for piece in re.split(r"(?m)^-- === ", text)[1:]:
        m = re.match(r"(SERIES|DIAGNOSTIC) tile=([a-z0-9-]+) ===\n", piece)
        if not m:
            continue
        body = piece[m.end():]
        body = re.sub(r"(?m)^[ \t]*--[^\n]*(\n|$)", "", body)
        body = re.sub(r"(?m)^[ \t]*\n", "", body)
        body = body.strip()
        if body.endswith(";"):
            body = body[:-1]
        out[(m.group(1), m.group(2))] = body
    return out


def hyperdx_form(sql):
    for a, b in SUBS:
        sql = sql.replace(a, b)
    return sql


def rendered_dashboard():
    r = subprocess.run(["helm", "template", "obs", str(ROOT / CHART), "-n", "krateo-system"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("helm template failed: " + "\n".join(l for l in r.stderr.splitlines() if "coalesce" not in l))
    for d in yaml.safe_load_all(r.stdout):
        if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "krateo-slo-dashboard":
            return json.loads(d["data"]["cmp-performance-slos.json"])
    raise SystemExit("the render has no ConfigMap krateo-slo-dashboard")


# --- time and the reference definition ------------------------------------------------------------

def secs(s):
    """Seconds since the epoch of a fixture timestamp 'YYYY-MM-DD HH:MM:SS[.nnnnnnnnn]' (UTC), exactly."""
    whole, _, frac = s.partition(".")
    base = calendar.timegm(time.strptime(whole, "%Y-%m-%d %H:%M:%S"))
    return fractions.Fraction(base) + (fractions.Fraction(int(frac.ljust(9, "0")), 10 ** 9) if frac else 0)


def ms(s):
    v = secs(s) * 1000
    assert v.denominator == 1, f"{s} has sub-millisecond precision: a millisecond parameter cannot hold it"
    return int(v)


def bucket(t, step):
    return int(t // step) * step


def p95_upper(bc, bounds):
    n = sum(bc)
    cum, run = [], 0
    for x in bc:
        run += x
        cum.append(run)
    i = next(i for i, c in enumerate(cum, 1) if c >= fractions.Fraction(95, 100) * n)
    return None if i > len(bounds) else bounds[i - 1]


def ref_latency(hists, service, span, start, end, step):
    """[(bucket, p95 upper bound or None)] per (bucket, bounds layout), like the series."""
    groups = {}
    for h in hists:
        t = secs(h["TimeUnix"])
        a = h["Attributes"]
        if (h["MetricName"] != "traces.span.metrics.duration" or h["ServiceName"] != service
                or (span is not None and a.get("span.name") != span) or not start <= t < end):
            continue
        k = (bucket(t, step), tuple(h["ExplicitBounds"]))
        cur = groups.get(k, [0] * len(h["BucketCounts"]))
        groups[k] = [x + y for x, y in zip(cur, h["BucketCounts"])]
    return sorted(((k[0], p95_upper(v, list(k[1]))) for k, v in groups.items() if sum(v) > 0),
                  key=lambda x: (x[0], -1 if x[1] is None else x[1]))


def p95_edges(bc, bounds):
    """(upper or None, lower, n) of the bucket that holds rank 0.95 * n: the same index as p95_upper."""
    n = sum(bc)
    run = 0
    for i, x in enumerate(bc, 1):
        run += x
        if run >= fractions.Fraction(95, 100) * n:
            return (None if i > len(bounds) else bounds[i - 1]), (0 if i <= 1 else bounds[i - 2]), n


def ref_latency_full(hists, service, span, start, end, step):
    """[(bucket, p95 upper or None, p95 lower, samples)] per (bucket, bounds layout): what the series' four columns should say."""
    groups = {}
    for h in hists:
        t = secs(h["TimeUnix"])
        a = h["Attributes"]
        if (h["MetricName"] != "traces.span.metrics.duration" or h["ServiceName"] != service
                or (span is not None and a.get("span.name") != span) or not start <= t < end):
            continue
        k = (bucket(t, step), tuple(h["ExplicitBounds"]))
        cur = groups.get(k, [0] * len(h["BucketCounts"]))
        groups[k] = [x + y for x, y in zip(cur, h["BucketCounts"])]
    return sorted(((k[0],) + p95_edges(v, list(k[1])) for k, v in groups.items() if sum(v) > 0),
                  key=lambda x: (x[0], -1 if x[1] is None else x[1], x[2], x[3]))


def ref_sums(sums, service, span, start, end, step, what):
    """Per bucket: 'failure' = sli_errors / calls, '4xx' = 4xx calls, 'calls' = {span name: calls}."""
    groups = {}
    for r in sums:
        t = secs(r["TimeUnix"])
        a = r["Attributes"]
        if (r["MetricName"] != "traces.span.metrics.calls" or r["ServiceName"] not in service
                or (span is not None and a.get("span.name") != span) or not start <= t < end):
            continue
        g = groups.setdefault(bucket(t, step), {"calls": 0, "err": 0, "codes": {}, "names": {}})
        g["calls"] += r["Value"]
        g["err"] += r["Value"] if a.get("krateo.sli.error") == "true" else 0
        code = a.get("http.response.status_code", "")
        if re.fullmatch(r"4[0-9][0-9]", code):
            g["codes"][code] = g["codes"].get(code, 0) + r["Value"]
        g["names"][a["span.name"]] = g["names"].get(a["span.name"], 0) + r["Value"]
    if what == "failure":
        return sorted((b, fractions.Fraction(g["err"], g["calls"])) for b, g in groups.items() if g["calls"] > 0)
    if what == "counts":
        return sorted((b, g["err"], g["calls"]) for b, g in groups.items() if g["calls"] > 0)
    if what == "4xx":
        return sorted((b, c, v) for b, g in groups.items() for c, v in g["codes"].items())
    return sorted((b, n, v) for b, g in groups.items() for n, v in g["names"].items())


def ref_abandoned(rows, start, end, step):
    """Per (bucket, action): abandoned / interactions of the spans tile 12 counts."""
    groups = {}
    for r in rows:
        t = secs(r["Timestamp"])
        if (r["ServiceName"] != "krateo-frontend" or r["ScopeName"] != "snowplow/rum-ingest" or not start <= t < end
                or r["SpanName"] not in ("krateo.composition.open", "krateo.form.submit", "krateo.page.publish")):
            continue
        g = groups.setdefault((bucket(t, step), r["SpanName"]), [0, 0])
        g[0] += r["SpanAttributes"].get("krateo.interaction.abandoned") == "true"
        g[1] += 1
    return sorted((b, n, fractions.Fraction(a, c)) for (b, n), (a, c) in groups.items())


def ref_increase(rows, metric, outcome, start, end, step):
    """Per bucket: the increase of a cumulative counter. Per series (resource, attributes, start
    time) each point minus the one before it, whole when it is lower (a reset); points are read from
    5 minutes before start and only those at or after start count."""
    series = {}
    for r in rows:
        t = secs(r["TimeUnix"])
        if r["MetricName"] != metric or (outcome and r["Attributes"].get("outcome") != outcome):
            continue
        if not start - 300 <= t < end:
            continue
        key = (json.dumps(r["ResourceAttributes"], sort_keys=True), json.dumps(r["Attributes"], sort_keys=True), r["StartTimeUnix"])
        series.setdefault(key, []).append((t, r["Value"]))
    out = {}
    for pts in series.values():
        pts.sort()
        for (_, pv), (t, v) in zip(pts, pts[1:]):
            if t >= start:
                out[bucket(t, step)] = out.get(bucket(t, step), 0) + (v - pv if v >= pv else v)
    return sorted(out.items())


# --- ClickHouse ----------------------------------------------------------------------------------

def query(container, db, sql, **params):
    args = ["docker", "exec", container, "clickhouse-client", "--database", db, "--format", "JSONEachRow",
            "--output_format_json_quote_64bit_integers=0", "--output_format_json_quote_denormals=1"]
    args += [f"--param_{k}={v}" for k, v in params.items()]
    out = subprocess.run(args + ["--query", sql], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[-600:])
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def tile_rows(container, db, sql, start_s, end_s, step):
    return query(container, db, sql, startDateMilliseconds=int(start_s * 1000),
                 endDateMilliseconds=int(end_s * 1000), intervalSeconds=step)


def one_bucket_step(start, end):
    """A bucket size under which the whole window is one bucket (the window does not straddle a multiple)."""
    for step in (10 ** 6, 10 ** 7, 3 * 10 ** 6, 7 * 10 ** 6, 9 * 10 ** 6):
        if int(start // step) == int((end - fractions.Fraction(1, 10 ** 9)) // step):
            return step
    raise AssertionError("no bucket size holds the window in one bucket")


def num(v):
    return None if v is None else (math.inf if v in ("inf", math.inf) else float(v))


def cumulative(t, started, pod, metric, value, outcome=None):
    attrs = {"outcome": outcome} if outcome else {}
    return {"ServiceName": "snowplow", "MetricName": metric, "MetricUnit": "", "Attributes": attrs,
            "ResourceAttributes": {"service.name": "snowplow", "k8s.pod.name": pod}, "ScopeName": "snowplow",
            "StartTimeUnix": started, "TimeUnix": t, "Value": value, "AggregationTemporality": 2, "IsMonotonic": True}


def codes_fixture():
    """krateo.widget.fetch calls by status code, window 10:00-10:30 on 2026-11-12."""
    FE = "krateo-frontend"
    rows = [sli.calls(sli.at(10, 1), FE, "krateo.widget.fetch", 3, code="401"),
            sli.calls(sli.at(10, 2), FE, "krateo.widget.fetch", 5, code="404"),
            sli.calls(sli.at(10, 14), FE, "krateo.widget.fetch", 2, code="404"),   # another bucket, same code
            sli.calls(sli.at(10, 15), FE, "krateo.widget.fetch", 7, code="429"),
            sli.calls(sli.at(10, 3), FE, "krateo.widget.fetch", 100, code="200"),   # not 4xx
            sli.calls(sli.at(10, 4), FE, "krateo.widget.fetch", 4, err="true", code="500"),  # not 4xx
            sli.calls(sli.at(10, 5), FE, "krateo.widget.fetch", 9, err="true", code=None),   # no code: not 4xx
            sli.calls(sli.at(10, 6), FE, "krateo.page.load", 8, code="404"),        # another action
            sli.calls(sli.at(10, 7), "snowplow", "krateo.widget.fetch", 6, code="404"),  # another service
            sli.calls(sli.at(9, 59, 59), FE, "krateo.widget.fetch", 50, code="404"),  # before the window
            sli.calls(sli.at(10, 30), FE, "krateo.widget.fetch", 50, code="404")]     # == end: out
    return rows


def traces_fixture():
    """otel_traces rows for tile 12, window 02:00-02:30 on 2026-11-12, buckets of 600 s."""
    def span(t, name, abandoned, svc="krateo-frontend", scope="snowplow/rum-ingest"):
        attrs = {} if abandoned is None else {"krateo.interaction.abandoned": abandoned}
        return {"Timestamp": t, "TraceId": "t", "SpanId": "s", "SpanName": name, "SpanKind": "SPAN_KIND_INTERNAL",
                "ServiceName": svc, "ScopeName": scope, "SpanAttributes": attrs, "Duration": 1, "StatusCode": "STATUS_CODE_UNSET"}
    CO, FS, PP = "krateo.composition.open", "krateo.form.submit", "krateo.page.publish"
    rows = [span(sli.at(2, 0), CO, "false"), span(sli.at(2, 3), CO, "true"), span(sli.at(2, 5), CO, "false"),
            span(sli.at(2, 9, 59), CO, "false"),                                  # 4 in bucket 02:00, 1 abandoned
            span(sli.at(2, 10), CO, "true"), span(sli.at(2, 12), CO, "true"),     # 2 in 02:10, 2 abandoned
            span(sli.at(2, 1), FS, "false"), span(sli.at(2, 2), FS, None), span(sli.at(2, 4), FS, "false"),  # 3, none abandoned
            span(sli.at(2, 20), PP, "true"), span(sli.at(2, 21), PP, "false"), span(sli.at(2, 22), PP, "false"),  # 1 of 3
            span(sli.at(2, 29, 59, 999999999), PP, "true"),                       # just inside the window
            # none of these counts:
            span(sli.at(2, 1), CO, "true", svc="snowplow"),                       # another service
            span(sli.at(2, 1), CO, "true", scope="other"),                        # another scope
            span(sli.at(2, 1), "krateo.page.load", "true"),                       # another action
            span(sli.at(1, 59, 59), CO, "true"),                                  # before the window
            span(sli.at(2, 30), PP, "true")]                                      # == end: out
    return rows


def diagnostic_fixture():
    """Cumulative counters, 1 point a minute. Window 02:00-02:30 on 2026-11-12."""
    A, B = "snowplow-a", "snowplow-b"
    rows, SA, SB = [], sli.at(0, 30), sli.at(2, 11, 30)
    a = [("1:54", 100), ("1:55", 100), ("1:56", 110), ("1:57", 110), ("1:58", 125), ("1:59", 125), ("2:00", 130),
         ("2:01", 130), ("2:02", 150), ("2:03", 150), ("2:04", 151), ("2:05", 151)]
    # pod a runs to 02:11 and counts on; pod b starts at 02:11:30 (a new series) counting from 0.
    a += [(f"2:{m:02d}", 151 + 3 * (m - 5)) for m in range(6, 12)]
    b = [(f"2:{m:02d}", 4 * (m - 11)) for m in range(12, 30)]
    for metric, outcome_for in (("snowplow_rum_ingest_attributes_dropped_total", None),
                                ("snowplow_rum_ingest_spans_total", "dropped_name")):
        for pod, started, pts in ((A, SA, a), (B, SB, b)):
            for hm, v in pts:
                h, m = map(int, hm.split(":"))
                rows.append(cumulative(sli.at(h, m), started, pod, metric, v, outcome_for))
        # a series that begins inside the window: its first point is only a baseline
        for hm, v in (("2:20", 7), ("2:21", 9), ("2:22", 9)):
            h, m = map(int, hm.split(":"))
            rows.append(cumulative(sli.at(h, m), sli.at(2, 19, 30), "snowplow-c", metric, v, outcome_for))
        # a series whose last point before the window is 6 minutes old: no baseline inside the lookback
        for hm, v in (("1:54", 50), ("2:00", 80), ("2:01", 95), ("2:15", 140)):
            h, m = map(int, hm.split(":"))
            rows.append(cumulative(sli.at(h, m), sli.at(0, 10), "snowplow-d", metric, v, outcome_for))
    # the other outcome of the spans counter, which the dropped_name tile must not count
    for hm, v in (("1:59", 1000), ("2:00", 2000), ("2:10", 9000), ("2:20", 20000)):
        h, m = map(int, hm.split(":"))
        rows.append(cumulative(sli.at(h, m), SA, A, "snowplow_rum_ingest_spans_total", v, "accepted"))
    return rows


def main():
    sql_text = (ROOT / CANONICAL).read_text()
    raw = (ROOT / CANONICAL).read_bytes()

    print("== 1. the original statements are byte-identical")
    check(len(raw) > ORIGINAL_BYTES and hashlib.sha256(raw[:ORIGINAL_BYTES]).hexdigest() == ORIGINAL_SHA256,
          f"the first {ORIGINAL_BYTES} bytes of {CANONICAL} are the committed original (sha256 {ORIGINAL_SHA256[:12]}...)")
    print("== 2. the chart's copy")
    check((ROOT / VENDORED).read_bytes() == raw, f"{VENDORED} is byte-equal to {CANONICAL} (sha256 {hashlib.sha256(raw).hexdigest()})")

    print("== 3. the rendered tiles are the file's statements")
    blocks = file_blocks(sql_text)
    dash = rendered_dashboard()
    first = dash["tiles"][0]
    check((first["id"], first["x"], first["y"], first["w"], first["h"]) == POINTER and first["config"] == POINTER_CONFIG
          and "http" not in first["config"]["markdown"],
          "the first tile is a full-width markdown tile pointing at the portal's SLOs tab, with no URL")
    check(len(dash["tiles"]) == 19, f"19 tiles: the text tile, the 12 SLI tiles and the 6 maintenance-aware ones ({len(dash['tiles'])})")
    tiles = {t["id"]: t for t in dash["tiles"][1:]}
    check(list(tiles) == EXPECTED_TILES, f"the dashboard has the {len(EXPECTED_TILES)} defined tiles, in layout order ({list(tiles)})")
    check({tid: (t["x"], t["y"], t["w"], t["h"], t["config"]["name"]) for tid, t in tiles.items()} == LAYOUT,
          "every tile has the position, size and title of the dashboard on a production cluster")
    check(grid_problems(dash["tiles"]) == [], f"the rendered grid is 24 columns, in bounds, no overlap ({grid_problems(dash['tiles'])})")
    check(("DIAGNOSTIC", "abandoned-share") in blocks, "tile 12 (abandoned share) is a DIAGNOSTIC statement: from sampled traces, not an SLI")
    check(sorted(k[1] for k in blocks) == sorted({statement_id(t) for t in tiles}),
          "every SERIES/DIAGNOSTIC statement is a tile, and every tile has one (a tile `<id>-excluded` shares the statement of `<id>`)")
    for tid, t in tiles.items():
        cfg = t["config"]
        kinds = [k for k in blocks if k[1] == statement_id(tid)]
        want = wrapped(hyperdx_form(blocks[kinds[0]]), tid) if kinds else None
        check(cfg["configType"] == "sql" and cfg["connection"] == "$conn" and cfg["displayType"] == "line" and cfg["sqlTemplate"] == want,
              f"tile {tid}: raw SQL on connection $conn, sqlTemplate == the file's statement with only the parameters swapped"
              + (f", wrapped to select only {', '.join(TILE_COLS[tid])}" if tid in TILE_COLS else ", not wrapped"))
        check("{start:" not in cfg["sqlTemplate"] and "{end:" not in cfg["sqlTemplate"] and "{step:" not in cfg["sqlTemplate"]
              and "--" not in cfg["sqlTemplate"] and not cfg["sqlTemplate"].rstrip().endswith(";"),
              f"tile {tid}: no canonical parameter, no comment and no final ';' left")
    check(dash["filters"] == [{"id": "conn", "type": "CONNECTION", "name": "ClickHouse connection", "variableName": "conn",
                               "minSelections": 1, "maxSelections": 1, "isBroadcastEnabled": False, "isVariableEnabled": True}],
          "one filter, the CONNECTION variable conn")
    check(dash["savedFilterValues"] == [{"type": "variable", "name": "conn", "values": ["Local ClickHouse"]}],
          "the connection is seeded by name, not by id")
    check(dash["name"] == "CMP performance SLOs", "name")
    check(dash["tags"] == ["slo", "cmp"], "the dashboard's tags are exactly slo, cmp: the portal's SLOs tab links to it by tag (<observabilityConsoleUrl>/dashboards/list?tag=slo,cmp), so changing them breaks that link")

    print("== 4. the queries on ClickHouse")
    stmts = sli.statements(sql_text)
    ddl = re.sub(r"^TTL .*\n", "", (ROOT / sli.DDL).read_text(), flags=re.M)
    schemas = {
        "rollup_ddl": ddl,
        "dt64": ddl.replace("`StartTimeUnix` DateTime CODEC(Delta(4),", "`StartTimeUnix` DateTime64(9) CODEC(Delta(8),")
                   .replace("`TimeUnix` DateTime CODEC(Delta(4),", "`TimeUnix` DateTime64(9) CODEC(Delta(8),"),
    }
    cases = list(sli.CASES.values())
    sums = [s for c in cases for s in c[2]]
    hists = [h for c in cases for h in c[3]]
    diag = diagnostic_fixture()
    codes = codes_fixture()
    traces = traces_fixture()
    traces_ddl = re.sub(r"(?m)^TTL .*\n", "", (ROOT / "tests/fixtures/otel_traces.sql").read_text())
    assert "TTL" not in traces_ddl, "could not strip the TTL from the otel_traces fixture"

    port = sli.free_port()
    name = f"slo-dashboard-sql-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123",
                    "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", sli.IMAGE], check=True, capture_output=True)
    try:
        for _ in range(90):
            try:
                if sli.http(port, "SELECT 1").strip() == "1":
                    break
            except Exception:
                time.sleep(1)
        else:
            check(False, "ClickHouse never answered")
            return 1
        for db, schema in schemas.items():
            sli.http(port, f"CREATE DATABASE {db}")
            for stmt in (s for s in schema.split(";") if s.strip() and "CREATE TABLE" in s):
                sli.http(port, stmt, database=db)
            sli.http(port, traces_ddl, database=db)
            for table, rows in (("otel_metrics_sum", sums + diag + codes), ("otel_metrics_histogram", hists), ("otel_traces", traces)):
                sli.http(port, f"INSERT INTO {table} FORMAT JSONEachRow", "\n".join(json.dumps(x) for x in rows),
                         database=db, date_time_input_format="best_effort")
            print(f"--- {db}")
            seen = {"first bucket": 0, "overflow": 0, "two layouts in one bucket": 0, "empty bucket": 0, "failure rows": 0}
            for cname, (start, end, csums, chists, _) in sli.CASES.items():
                s0, e0 = secs(start), secs(end)
                big = one_bucket_step(s0, e0)

                def file_stmt(which):
                    return query(name, db, stmts[sli.STATEMENTS.index(which)], start=start, end=end)

                for tid, span in LATENCY.items():
                    series = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, big)
                    if span is None:
                        rows = file_stmt("api_latency")
                    else:
                        rows = [r for r in file_stmt("ui_latency") if r["interaction"] == span]
                    want = sorted(-1 if r["p95_upper_ms"] in ("inf", math.inf) else float(r["p95_upper_ms"]) for r in rows)
                    have = sorted(-1 if r["p95_ms"] is None else float(r["p95_ms"]) for r in series)
                    check(have == want, f"[{db}] {cname} / {tid}: one bucket == the file's p95_upper_ms {want} (inf as NULL), got {have}")
                for tid, svc in (("api-failure-share", "snowplow"),):
                    series = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, big)
                    row = next((r for r in file_stmt("availability") if r["sli_service"] == svc), None)
                    want = [] if row is None else [int(row["sli_errors"]) / int(row["calls"])]
                    have = [float(r["failure_share"]) for r in series]
                    check(len(have) == len(want) and all(math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-15) for a, b in zip(have, want)),
                          f"[{db}] {cname} / {tid}: one bucket == the file's sli_errors / calls {want}, got {have}")
                series = tile_rows(name, db, tiles["widget-fetch-failure-share"]["config"]["sqlTemplate"], s0, e0, big)
                row = file_stmt("widget_fetch")
                want = [float(row[0]["failure_share"])] if row and row[0]["failure_share"] is not None else []
                have = [float(r["failure_share"]) for r in series]
                check(len(have) == len(want) and all(math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-15) for a, b in zip(have, want)),
                      f"[{db}] {cname} / widget-fetch-failure-share: one bucket == the file's failure_share {want}, got {have}")

                # ten-minute buckets against the independent computation
                step = 600
                for tid, span in LATENCY.items():
                    svc = "snowplow" if span is None else "krateo-frontend"
                    series = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, step)
                    have = sorted(((secs(r["ts"]), None if r["p95_ms"] is None else float(r["p95_ms"])) for r in series),
                                  key=lambda x: (x[0], -1 if x[1] is None else x[1]))
                    want = [(fractions.Fraction(b), None if v is None else float(v)) for b, v in ref_latency(chists, svc, span, s0, e0, step)]
                    check(have == want, f"[{db}] {cname} / {tid}: 600 s buckets == the reference ({len(want)} rows)"
                          + ("" if have == want else f"\n       got      {have}\n       expected {want}"))
                for tid, svc, span in (("api-failure-share", ("snowplow",), None),
                                       ("widget-fetch-failure-share", ("krateo-frontend",), "krateo.widget.fetch")):
                    series = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, step)
                    have = [(int(secs(r["ts"])), float(r["failure_share"])) for r in series]
                    want = [(b, float(v)) for b, v in ref_sums(csums, svc, span, s0, e0, step, "failure")]
                    check(len(have) == len(want) and all(a[0] == b[0] and math.isclose(a[1], b[1], rel_tol=1e-12) for a, b in zip(have, want)),
                          f"[{db}] {cname} / {tid}: 600 s buckets == the reference {want}, got {have}")
                # the portal's columns: the tile draws only its own, the statement returns them all, from the same rows
                for tid, span in LATENCY.items():
                    svc = "snowplow" if span is None else "krateo-frontend"
                    raw_sql = hyperdx_form(blocks[("SERIES", tid)])
                    # one bucket: against the file's own SLI statement for the same window (p95_lower_ms and n of SLI 2 / 3)
                    raw = tile_rows(name, db, raw_sql, s0, e0, big)
                    rows = file_stmt("api_latency") if span is None else [r for r in file_stmt("ui_latency") if r["interaction"] == span]
                    have = sorted((float(r["p95_lower_ms"]), int(r["samples"])) for r in raw)
                    want = sorted((float(r["p95_lower_ms"]), int(r["n"])) for r in rows)
                    check(have == want, f"[{db}] {cname} / {tid}: one bucket, (p95_lower_ms, samples) == the file's (p95_lower_ms, n) {want}, got {have}")
                    for r in raw:
                        check(list(r) == ["ts", "p95_ms", "p95_lower_ms", "samples"], f"[{db}] {cname} / {tid}: the statement's columns are ts, p95_ms, p95_lower_ms, samples, in that order ({list(r)})")
                    # 600 s buckets: against the independent computation, and the tile's own columns against the statement's first two
                    raw = tile_rows(name, db, raw_sql, s0, e0, step)
                    tile = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, step)
                    order = lambda x: (x[0], -1 if x[1] is None else x[1], x[2], x[3])
                    have = sorted(((secs(r["ts"]), None if r["p95_ms"] is None else float(r["p95_ms"]), float(r["p95_lower_ms"]), int(r["samples"])) for r in raw), key=order)
                    want = [(fractions.Fraction(b), None if u is None else float(u), float(lo), int(n))
                            for b, u, lo, n in ref_latency_full(chists, svc, span, s0, e0, step)]
                    check(have == want, f"[{db}] {cname} / {tid}: 600 s buckets, (p95_ms, p95_lower_ms, samples) == the independent computation ({len(want)} rows)"
                          + ("" if have == want else f"\n       got      {have}\n       expected {want}"))
                    check(all(list(r) == TILE_COLS[tid] for r in tile) and
                          sorted(((r["ts"], r["p95_ms"]) for r in tile), key=str) == sorted(((r["ts"], r["p95_ms"]) for r in raw), key=str),
                          f"[{db}] {cname} / {tid}: the tile's result columns are exactly {TILE_COLS[tid]} (the pre-change ones), with the statement's values for them, row for row ({len(tile)} rows)")
                    seen["first bucket"] += sum(1 for x in want if x[2] == 0 and x[1] is not None)
                    seen["overflow"] += sum(1 for x in want if x[1] is None and x[2] > 0)
                    seen["two layouts in one bucket"] += len(want) - len({x[0] for x in want})
                    slots = {int(b) for b in range(bucket(s0, step), int(e0), step)}
                    present = {int(x[0]) for x in want}
                    seen["empty bucket"] += len(slots - present)
                    check(not ({int(secs(r["ts"])) for r in raw} & (slots - present)), f"[{db}] {cname} / {tid}: a bucket with no calls returns no row")
                for tid, svc, span in (("api-failure-share", ("snowplow",), None),
                                       ("widget-fetch-failure-share", ("krateo-frontend",), "krateo.widget.fetch")):
                    raw_sql = hyperdx_form(blocks[("SERIES", tid)])
                    raw = tile_rows(name, db, raw_sql, s0, e0, big)
                    if tid == "api-failure-share":
                        row = next((r for r in file_stmt("availability") if r["sli_service"] == "snowplow"), None)
                        want = [] if row is None else [(int(row["sli_errors"]), int(row["calls"]))]
                    else:
                        row = file_stmt("widget_fetch")
                        want = [(int(row[0]["failed"]), int(row[0]["fetches"]))] if row and row[0]["failure_share"] is not None else []
                    have = [(int(r["failed"]), int(r["total"])) for r in raw]
                    check(have == want, f"[{db}] {cname} / {tid}: one bucket, (failed, total) == the file's (sli_errors, calls) / (failed, fetches) {want}, got {have}")
                    for r in raw:
                        check(list(r) == ["ts", "failure_share", "failed", "total"], f"[{db}] {cname} / {tid}: the statement's columns are ts, failure_share, failed, total, in that order ({list(r)})")
                    raw = tile_rows(name, db, raw_sql, s0, e0, step)
                    tile = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, step)
                    have = sorted((int(secs(r["ts"])), int(r["failed"]), int(r["total"])) for r in raw)
                    want = ref_sums(csums, svc, span, s0, e0, step, "counts")
                    check(have == want, f"[{db}] {cname} / {tid}: 600 s buckets, (failed, total) == the independent computation {want}, got {have}")
                    check(all(math.isclose(float(r["failure_share"]), int(r["failed"]) / int(r["total"]), rel_tol=1e-12, abs_tol=1e-15) for r in raw),
                          f"[{db}] {cname} / {tid}: failure_share == failed / total in every row")
                    check(all(list(r) == TILE_COLS[tid] for r in tile) and
                          sorted(((r["ts"], r["failure_share"]) for r in tile), key=str) == sorted(((r["ts"], r["failure_share"]) for r in raw), key=str),
                          f"[{db}] {cname} / {tid}: the tile's result columns are exactly {TILE_COLS[tid]} (the pre-change ones), with the statement's values for them, row for row ({len(tile)} rows)")
                    seen["failure rows"] += len(want)
                    slots = {int(b) for b in range(bucket(s0, step), int(e0), step)}
                    seen["empty bucket"] += len(slots - {b for b, _, _ in want})
                    check(not ({int(secs(r["ts"])) for r in raw} & (slots - {b for b, _, _ in want})), f"[{db}] {cname} / {tid}: a bucket with no calls returns no row")

                series = tile_rows(name, db, tiles["widget-fetch-4xx"]["config"]["sqlTemplate"], s0, e0, step)
                have = sorted((int(secs(r["ts"])), r["status_code"], int(r["widget_fetch_4xx"])) for r in series)
                want = ref_sums(csums, ("krateo-frontend",), "krateo.widget.fetch", s0, e0, step, "4xx")
                check(have == want, f"[{db}] {cname} / widget-fetch-4xx: 600 s buckets == the reference {want}, got {have}")
                series = tile_rows(name, db, tiles["sli-spans-by-name"]["config"]["sqlTemplate"], s0, e0, step)
                have = sorted((int(secs(r["ts"])), r["span_name"], int(r["calls"])) for r in series)
                want = sorted(ref_sums(csums, ("snowplow", "krateo-frontend"), None, s0, e0, step, "names"))
                check(have == want, f"[{db}] {cname} / sli-spans-by-name: 600 s buckets == the reference ({len(want)} rows)"
                      + ("" if have == want else f"\n       got {have}\n       expected {want}"))

            check(all(seen.values()), f"[{db}] the fixtures reach every case the new columns are held on, so the checks cannot pass empty: {seen}")
            # the two diagnostics over cumulative counters
            s0, e0 = secs(sli.at(2)), secs(sli.at(2, 30))
            for tid, metric, outcome, col in (
                    ("rum-attributes-dropped", "snowplow_rum_ingest_attributes_dropped_total", None, "dropped attributes"),
                    ("rum-spans-dropped-name", "snowplow_rum_ingest_spans_total", "dropped_name", "dropped_name")):
                for step in (600, 60, 100000):
                    series = tile_rows(name, db, tiles[tid]["config"]["sqlTemplate"], s0, e0, step)
                    have = sorted((int(secs(r["ts"])), int(r[col])) for r in series)
                    want = sorted(ref_increase(diag, metric, outcome, s0, e0, step))
                    want = [(int(b), int(v)) for b, v in want]
                    check(have == want, f"[{db}] {tid}: increase per {step} s bucket == the reference ({len(want)} rows)"
                          + ("" if have == want else f"\n       got      {have}\n       expected {want}"))
                total = sum(v for _, v in ref_increase(diag, metric, outcome, s0, e0, 100000))
                # pod a: 130 -> 151 +... computed by hand below
                check(total == HAND_TOTAL[tid], f"[{db}] {tid}: the whole window's increase is {HAND_TOTAL[tid]} by hand ({total})")
            # tile 8 per status code: two different 4xx codes, a 5xx and a 2xx that must not appear
            c0, c1 = secs(sli.at(10)), secs(sli.at(10, 30))
            sql8 = tiles["widget-fetch-4xx"]["config"]["sqlTemplate"]
            for step in (600, 100000):
                have = sorted((int(secs(r["ts"])), r["status_code"], int(r["widget_fetch_4xx"])) for r in tile_rows(name, db, sql8, c0, c1, step))
                want = ref_sums(codes, ("krateo-frontend",), "krateo.widget.fetch", c0, c1, step, "4xx")
                check(have == want, f"[{db}] widget-fetch-4xx by status code: per {step} s bucket == the reference {want}"
                      + ("" if have == want else f", got {have}"))
            whole = {r["status_code"]: int(r["widget_fetch_4xx"]) for r in tile_rows(name, db, sql8, c0, c1, 100000)}
            check(whole == {"401": 3, "404": 7, "429": 7},
                  f"[{db}] widget-fetch-4xx: one series per 4xx code by hand: 401 3, 404 5+2, 429 7; no 200, 500 or other service ({whole})")
            # tile 12 over otel_traces
            sql12 = tiles["abandoned-share"]["config"]["sqlTemplate"]
            for step in (600, 60, 100000):
                series = tile_rows(name, db, sql12, s0, e0, step)
                have = sorted((int(secs(r["ts"])), r["SpanName"], float(r["abandoned"])) for r in series)
                want = [(b, n, float(v)) for b, n, v in ref_abandoned(traces, s0, e0, step)]
                check(len(have) == len(want) and all(a[:2] == b[:2] and math.isclose(a[2], b[2], rel_tol=1e-12) for a, b in zip(have, want)),
                      f"[{db}] abandoned-share: per {step} s bucket == the reference ({len(want)} rows)"
                      + ("" if have == want else f"\n       got      {have}\n       expected {want}"))
            whole = {r["SpanName"]: float(r["abandoned"]) for r in tile_rows(name, db, sql12, s0, e0, 100000)}
            check(whole == {"krateo.composition.open": 0.5, "krateo.form.submit": 0.0, "krateo.page.publish": 0.5},
                  f"[{db}] abandoned-share: the whole window by hand: open 3/6, submit 0/3, publish 2/4 ({whole})")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failed expectation(s)")
    return 1 if fails else 0


# By hand, for the diagnostic fixture (window 02:00-02:30, lookback from 01:55):
#   pod a (a series from 00:30), points 1:55 100 .. 2:11 [151 + 3 * 6 = 169]:
#     1:55 100 | 1:56 110 | 1:57 110 | 1:58 125 | 1:59 125 | 2:00 130 (in) +5 | 2:01 130 +0 | 2:02 150 +20 |
#     2:03 150 +0 | 2:04 151 +1 | 2:05 151 +0 | 2:06 154 +3 | 2:07 157 +3 | 2:08 160 +3 | 2:09 163 +3 |
#     2:10 166 +3 | 2:11 169 +3                                                 -> 5+0+20+0+1+0+3*6 = 44
#     (1:54 is outside the 5-minute lookback: 1:55 is the first point read, a baseline)
#   pod b (a new series from 02:11:30), 2:12 4 | 2:13 8 | ... | 2:29 72: first point 2:12 is a baseline
#     (4), then 17 points of +4                                                  -> 68
#   pod c (begins 02:19:30), 2:20 7 (baseline) | 2:21 9 +2 | 2:22 9 +0          -> 2
#   pod d (from 00:10): points 1:54 (outside the lookback), 2:00 80, 2:01 95, 2:15 140: 2:00 is the
#     first point read, so a baseline; 2:01 +15, 2:15 +45                        -> 60
#   attributes dropped = 44 + 68 + 2 + 60 = 174; the spans counter's dropped_name series are the
#   same shape, and its `accepted` series must not count.
HAND_TOTAL = {"rum-attributes-dropped": 174, "rum-spans-dropped-name": 174}


if __name__ == "__main__":
    sys.exit(main())
