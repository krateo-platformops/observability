#!/usr/bin/env python3
"""The maintenance-aware SLI statements of ops/slo-alert/sli-span-metrics.sql against an independent computation.

The statements `-- === MAINTENANCE 1|2|3 ===` (API availability, page-ready p95, error rate) and the three series
tiles below them leave out the data points inside a declared maintenance window. The rule, computed here in Python
from the rows of krateo_maintenance_windows and never from the statements:

    a point with time t is EXCLUDED iff some window W, whose latest row (max synced_at) is not deleted, has
    W.start <= t < W.end + W.settle           (an open window, end NULL: t >= W.start)

and maintenance_seconds is the length of the UNION of the windows' effective intervals clipped to [start, end).

What is held, on ClickHouse 26.10.3.7 (the version a production cluster runs), over the table created by the chart's
own schema step (files/clickhouse-schema.yaml) and the collectors' otel_* tables with TimeUnix as DateTime (what the
exporter creates) and as DateTime64(9):

  1. A fixture with a point on each side of every boundary: exactly at W.start (excluded), exactly at W.end + settle
     (included), one nanosecond before it (excluded, DateTime64 only), settle 0, an OPEN window (runs to the range's
     end), two OVERLAPPING windows (the union, not the sum), a DELETED window (excludes nothing, and a window whose first
     row is open and whose latest closes it), a window entirely outside the range, a window straddling the range start.
     Each statement's figure, excluded count and maintenance_seconds equal the Python computation.
  2. No window (empty table, and a table whose only windows are deleted): each statement returns exactly what the same
     computation without the rule returns, with 0 excluded and maintenance_seconds 0; availability also equals SLI 1 of
     the file.
  3. No points at all: availability is NULL (never 100), page-ready has one row with n = 0 and a NULL p95, and the
     maintenance time is still reported.
  4. The series: with one bucket the series returns the statement's figures; with hourly buckets each bucket equals the
     Python computation, a bucket with no point still has its row and its maintenance_seconds, and the buckets'
     maintenance_seconds add up to the statement's.
  5. The rendered dashboard tiles (HyperDX's parameters) return what the series do.
  6. CONTROLS: each of ten mutations of the statements (a boundary moved, the deleted filter dropped, the first state
     read instead of the latest, the union replaced by a sum, the open window closed at its start, a filter dropped) makes
     check 1 fail, so the checks cannot pass on a broken rule.

Run: python3 tests/maintenance-sli-docker.py [repo-root]      (needs docker, helm, PyYAML)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import fractions
import importlib.util
import json
import math
import pathlib
import re
import subprocess
import sys
import time

import yaml

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
spec = importlib.util.spec_from_file_location("sli", ROOT / "tests" / "sli-span-metrics-docker.py")
sli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sli)

SQL_FILE = ROOT / "ops/slo-alert/sli-span-metrics.sql"
SCHEMA = ROOT / "charts/krateo-observability/files/clickhouse-schema.yaml"
LOGS_DDL = ROOT / "tests/fixtures/otel_logs.sql"
CHART = ROOT / "charts/krateo-observability"
D = dt.datetime(2026, 12, 1)
FAR = 10 ** 30
fails = 0


def check(ok, msg):
    global fails
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    fails += not ok
    return ok


# --- time -----------------------------------------------------------------------------------------

def T(h, m=0, s=0, ns=0, day=0):
    """A timestamp string, UTC."""
    t = D + dt.timedelta(days=day, hours=h, minutes=m, seconds=s)
    return t.strftime("%Y-%m-%d %H:%M:%S") + (f".{ns:09d}" if ns else "")


def N(h, m=0, s=0, ns=0, day=0):
    """The same instant in integer nanoseconds since the epoch."""
    t = D.replace(tzinfo=dt.timezone.utc) + dt.timedelta(days=day, hours=h, minutes=m, seconds=s)
    return int(t.timestamp()) * 10 ** 9 + ns


def ns_of(s):
    whole, _, frac = s.partition(".")
    t = dt.datetime.strptime(whole, "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp()) * 10 ** 9 + int(frac.ljust(9, "0") or 0)


# --- the windows (rows of krateo_maintenance_windows: every STATE a window has been in) ----------------
# (name, uid, start, end or None, settle_seconds, deleted, synced_at)
ROWS = [
    # w-nightly: first seen open, then closed 10:00-11:00 with a 10 m settle: effective [10:00:00, 11:10:00)
    ("w-nightly", "u1", T(10), None, 600, 0, T(10, 1)),
    ("w-nightly", "u1", T(10), T(11), 600, 0, T(11, 2)),
    # w-short: settle 0: effective [14:00:00, 14:30:00)
    ("w-short", "u2", T(14), T(14, 30), 0, 0, T(14, 31)),
    # two overlapping windows: [16:00, 16:40) and [16:20, 17:00): the union is one hour, the sum 100 minutes
    ("w-over-a", "u3", T(16), T(16, 30), 600, 0, T(16, 31)),
    ("w-over-b", "u4", T(16, 20), T(17), 0, 0, T(17, 1)),
    # w-open: from 20:00 and never ended: runs to the end of the range
    ("w-open", "u5", T(20), None, 600, 0, T(20, 1)),
    # w-deleted was declared, then deleted: its latest row is deleted, so it excludes nothing
    ("w-deleted", "u6", T(12), T(12, 30), 600, 0, T(12, 31)),
    ("w-deleted", "u6", T(12), T(12, 30), 600, 1, T(13, 0)),
    # w-before: entirely before the range (the day before)
    ("w-before", "u7", T(10, day=-1), T(11, day=-1), 600, 0, T(11, 1, day=-1)),
    # w-after: entirely after the range (the day after)
    ("w-after", "u8", T(10, day=1), T(11, day=1), 600, 0, T(11, 1, day=1)),
    # w-moved: first open, then ended at 19:30, then the end MOVED EARLIER to 18:40 (settle 0): effective [18:10, 18:40). The latest row has the
    # earliest end, so max(end) over its history (19:30) would be wrong, and points between 18:40 and 19:30 must stay in.
    ("w-moved", "u11", T(18, 10), None, 0, 0, T(18, 11)),
    ("w-moved", "u11", T(18, 10), T(19, 30), 0, 0, T(18, 20)),
    ("w-moved", "u11", T(18, 10), T(18, 40), 0, 0, T(18, 41)),
    # w-straddle: starts before the range and ends inside it: effective [08:30, 09:25), range starts at 09:00
    ("w-straddle", "u9", T(8, 30), T(9, 15), 600, 0, T(9, 16)),
]
RANGE = (T(9), T(22))
BIG = {"start": T(9), "end": T(22)}


def latest(rows):
    best = {}
    for r in rows:
        if r[1] not in best or ns_of(r[6]) > ns_of(best[r[1]][6]):
            best[r[1]] = r
    return [r for r in best.values() if not r[5]]


LO_NS, HI_NS = ns_of("1970-01-01 00:00:00"), ns_of("2200-01-01 00:00:00")


def clamp(n):
    return min(max(n, LO_NS), HI_NS)


def intervals(rows):
    """[(from_ns, to_ns)] of the windows that count, by the rule. A stored time outside 1970..2200 counts as the nearer of the two and a settle as
    at most a year, so that nothing a row can hold makes a statement fail."""
    return [(clamp(ns_of(r[2])), HI_NS if r[3] is None else clamp(ns_of(r[3])) + min(r[4], 31536000) * 10 ** 9) for r in latest(rows)]


def excluded(t, ivs):
    return any(a <= t < b for a, b in ivs)


def union_seconds(ivs, start, end):
    clipped = sorted((max(a, start), min(b, end)) for a, b in ivs if min(b, end) > max(a, start))
    total, cur_a, cur_b = 0, None, None
    for a, b in clipped:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return fractions.Fraction(total, 10 ** 9)


# --- the points -----------------------------------------------------------------------------------------------

def sum_row(t, value, err="false", svc="snowplow"):
    return {"ServiceName": svc, "MetricName": "traces.span.metrics.calls", "MetricUnit": "", "Attributes": {"krateo.sli.error": err, "span.name": "GET"},
            "ResourceAttributes": {"service.name": svc}, "ScopeName": "x", "StartTimeUnix": t, "TimeUnix": t, "Value": value,
            "AggregationTemporality": 1, "IsMonotonic": True}


# calls of snowplow: (time, calls, error). The comment says which side of which boundary the point is on.
CALLS = [
    (T(9, 0, 0), 3, "false"),            # exactly the range start, inside w-straddle [08:30, 09:25): excluded
    (T(9, 24, 59), 4, "true"),           # 09:24:59 inside w-straddle: excluded
    (T(9, 25, 0), 5, "false"),           # exactly w-straddle.end + settle: INCLUDED
    (T(9, 59, 59), 6, "false"),          # before w-nightly
    (T(10, 0, 0), 7, "true"),            # exactly w-nightly.start: excluded
    (T(11, 9, 59), 8, "false"),          # one second before end + settle: excluded
    (T(11, 10, 0), 9, "true"),           # exactly end + settle: INCLUDED
    (T(12, 10, 0), 10, "false"),         # inside the DELETED window: included
    (T(13, 0, 0), 11, "true"),           # nothing near it: included
    (T(14, 0, 0), 12, "true"),           # exactly w-short.start: excluded
    (T(14, 29, 59), 13, "false"),        # one second before w-short.end: excluded
    (T(14, 30, 0), 14, "true"),          # exactly w-short.end, settle 0: INCLUDED
    (T(16, 10, 0), 15, "false"),         # w-over-a only: excluded
    (T(16, 30, 0), 16, "true"),          # both windows: excluded once
    (T(16, 50, 0), 17, "false"),         # w-over-b only (w-over-a ended 16:40): excluded
    (T(17, 0, 0), 18, "true"),           # exactly w-over-b.end: INCLUDED
    (T(18, 20, 0), 29, "true"),          # inside w-moved: excluded
    (T(18, 40, 0), 30, "false"),         # exactly w-moved's LATEST end, settle 0: INCLUDED
    (T(19, 0, 0), 31, "true"),           # between the latest end (18:40) and the older one (19:30): INCLUDED (max(end) would exclude it)
    (T(19, 59, 59), 19, "false"),        # before the open window
    (T(20, 0, 0), 20, "true"),           # exactly w-open.start: excluded
    (T(21, 59, 59), 21, "false"),        # open: excluded
    (T(10, 30, 0, day=-1), 22, "true"),  # w-before's day, not in the range
    (T(10, 30, 0, day=1), 23, "true"),   # w-after's day, not in the range
    (T(22, 0, 0), 24, "true"),           # exactly the range end: not in [start, end)
]
# DateTime64(9) only: points one nanosecond either side of a boundary
CALLS_FINE = [
    (T(11, 9, 59, 999999999), 26, "true"),  # one ns before w-nightly.end + settle: excluded
    (T(14, 29, 59, 999999999), 27, "true"),  # one ns before w-short.end: excluded
    (T(9, 59, 59, 999999999), 28, "false"),  # one ns before w-nightly.start: included
]
OTHER_SVC = [(T(10, 5), 100, "true", "krateo-frontend"), (T(13), 101, "true", "otel-gateway")]  # never the API


def hist_row(t, buckets, nav="hard", incomplete=None, span="krateo.page.ready", svc="krateo-frontend", bounds=sli.NEW):
    attrs = {"span.name": span, "krateo.navigation.type": nav}
    if incomplete is not None:
        attrs["krateo.page.incomplete"] = incomplete
    return {"ServiceName": svc, "MetricName": "traces.span.metrics.duration", "MetricUnit": "ms", "Attributes": attrs,
            "ResourceAttributes": {"service.name": svc}, "ScopeName": "x", "StartTimeUnix": t, "TimeUnix": t,
            "Count": sum(buckets), "Sum": 1.0, "BucketCounts": buckets, "ExplicitBounds": bounds, "Min": 0.0, "Max": 1.0,
            "AggregationTemporality": 1}


def bk(**kw):
    """Bucket counts over NEW bounds (25 50 100 250 500 750 1000 1500 2000 2500 5000 10000, +inf) from {bound: count}."""
    out = [0] * (len(sli.NEW) + 1)
    for b, c in kw.items():
        out[sli.NEW.index(int(b[1:])) if b != "inf" else len(sli.NEW)] = c
    return out


# page-ready points: (time, bucket counts, navigation, incomplete flag). Each lands in one bucket of the histogram.
PAGES = [
    (T(9, 10), bk(b500=10), "hard", None),           # kept
    (T(9, 20), bk(b100=50), "hard", None),           # inside w-straddle: excluded
    (T(10, 0, 0), bk(b2000=40), "hard", None),       # exactly w-nightly.start: excluded
    (T(10, 30), bk(b5000=7), "hard", None),          # excluded
    (T(11, 10, 0), bk(b250=5, b1500=3), "hard", None),   # exactly end + settle: kept
    (T(13, 0), bk(b1000=9, b2000=2), "hard", None),  # kept
    (T(13, 5), bk(b10000=4), "soft", None),          # an in-app navigation: never counted
    (T(13, 6), bk(inf=6), "hard", "true"),           # an incomplete page: never counted
    (T(13, 7), bk(b750=1), "hard", "false"),         # a flag that is present and not 'true': counted
    (T(16, 45), bk(b25=12), "hard", None),           # w-over-b only: excluded
    (T(17, 0, 0), bk(b2500=2, b5000=1), "hard", None),   # exactly w-over-b.end: kept
    (T(18, 0), bk(inf=1), "hard", None),             # kept, in the overflow bucket
    (T(18, 30), bk(b100=9), "hard", None),           # inside w-moved: excluded
    (T(19, 0), bk(b250=4), "hard", None),            # after w-moved's latest end, before the older one: kept
    (T(20, 30), bk(b50=100), "hard", None),          # open window: excluded
    (T(12, 0), bk(b50=1), "hard", None),             # kept: outside every window, in the first buckets
]
DECOYS_PAGE = [hist_row(T(13), bk(b5000=99), span="krateo.page.load"),               # another span
               hist_row(T(13), bk(b5000=99), svc="snowplow"),                            # another service
               hist_row(T(23, 0), bk(b5000=99)),                                          # outside the range
               ]


def log_row(t, sev, ns="team-a", svc="app", src="logs"):
    return {"Timestamp": t, "TraceId": "", "SpanId": "", "TraceFlags": 0, "SeverityText": "", "SeverityNumber": sev, "ServiceName": svc,
            "Body": "x", "ResourceSchemaUrl": "", "ResourceAttributes": {"k8s.namespace.name": ns, "telemetry.source": src},
            "ScopeSchemaUrl": "", "ScopeName": "", "ScopeVersion": "", "ScopeAttributes": {}, "LogAttributes": {}}


# (time, severity, namespace, service, source)
LOGS = [
    (T(9, 0, 0), 17, "team-a", "app", "logs"),       # range start, inside w-straddle: excluded
    (T(9, 30), 17, "team-a", "app", "logs"),         # kept error
    (T(9, 31), 9, "team-a", "app", "logs"),          # kept info
    (T(10, 0, 0), 21, "team-a", "app", "logs"),      # exactly w-nightly.start: excluded error
    (T(10, 59), 9, "team-b", "app", "logs"),         # excluded info
    (T(11, 10, 0), 17, "team-b", "app", "logs"),     # exactly end + settle: kept
    (T(12, 15), 17, "team-b", "app", "logs"),        # inside the deleted window: kept
    (T(14, 29, 59), 17, "team-a", "app", "logs"),    # excluded
    (T(14, 30, 0), 17, "team-a", "app", "logs"),     # exactly w-short.end: kept
    (T(16, 50), 17, "team-b", "app", "logs"),        # excluded
    (T(18, 0), 9, "team-b", "app", "logs"),          # kept info
    (T(18, 30), 17, "team-a", "app", "logs"),        # inside w-moved: excluded
    (T(19, 0), 17, "team-a", "app", "logs"),         # after w-moved's latest end, before the older one: kept
    (T(21, 0), 17, "team-b", "app", "logs"),         # open: excluded
    (T(13, 0), 17, "team-a", "krateo-observability", "logs"),   # out of scope: the observability stack
    (T(13, 1), 17, "team-a", "app", "k8s-events"),   # out of scope: k8s events
    (T(13, 2), 17, "team-a", "krateo-budget-evaluator", "logs"),  # out of scope
    (T(22, 0), 17, "team-a", "app", "logs"),         # exactly the range end: out
]


# --- the independent computation ------------------------------------------------------------------------------

def ref_avail(calls, ivs, start, end):
    s, e = ns_of(start), ns_of(end)
    tot = err = exc = 0
    for t, v, flag in calls:
        n = ns_of(t)
        if not s <= n < e:
            continue
        if excluded(n, ivs):
            exc += v
        else:
            tot += v
            err += v if flag == "true" else 0
    return {"total_calls": tot, "sli_errors": err, "excluded_calls": exc,
            "availability": None if tot == 0 else 1 - err / tot,
            "window_seconds": float(fractions.Fraction(e - s, 10 ** 9)), "maintenance_seconds": float(union_seconds(ivs, s, e))}


def p95_upper(bc, bounds):
    n = sum(bc)
    run = 0
    for i, x in enumerate(bc, 1):
        run += x
        if run >= fractions.Fraction(95, 100) * n:
            return math.inf if i > len(bounds) else bounds[i - 1], (0 if i <= 1 else bounds[i - 2]), n


def ref_pages(pages, ivs, start, end):
    s, e = ns_of(start), ns_of(end)
    kept = [0] * (len(sli.NEW) + 1)
    exc = 0
    for t, bc, nav, inc in pages:
        n = ns_of(t)
        if nav != "hard" or inc == "true" or not s <= n < e:
            continue
        if excluded(n, ivs):
            exc += sum(bc)
        else:
            kept = [a + b for a, b in zip(kept, bc)]
    out = {"excluded_count": exc, "window_seconds": float(fractions.Fraction(e - s, 10 ** 9)),
           "maintenance_seconds": float(union_seconds(ivs, s, e))}
    if sum(kept) == 0:
        return {**out, "n": 0, "p95_upper_ms": None, "p95_lower_ms": None, "p95_within_target": None}
    up, lo, n = p95_upper(kept, sli.NEW)
    return {**out, "n": n, "p95_upper_ms": up, "p95_lower_ms": lo, "p95_within_target": up <= 2000}


IN_SCOPE_EXCLUDED_SERVICES = {"krateo-observability", "krateo-budget-evaluator"}


def ref_errors(logs, ivs, start, end):
    s, e = ns_of(start), ns_of(end)
    per = {}
    exc_total = 0
    for t, sev, ns, svc, src in logs:
        n = ns_of(t)
        if not s <= n < e or src == "k8s-events" or svc in IN_SCOPE_EXCLUDED_SERVICES:
            continue
        g = per.setdefault(ns, {"errors": 0, "total_lines": 0, "excluded_records": 0})
        if excluded(n, ivs):
            g["excluded_records"] += 1
        else:
            g["total_lines"] += 1
            g["errors"] += sev >= 17
    ws = float(fractions.Fraction(e - s, 10 ** 9))
    ms = float(union_seconds(ivs, s, e))
    return {k: {**v, "window_seconds": ws, "maintenance_seconds": ms,
                "errors_per_5m": None if ws - ms <= 0 else v["errors"] * 300 / (ws - ms)} for k, v in per.items()}


# --- the file's statements ---------------------------------------------------------------------------------

def strip_comments(sql):
    return "\n".join(l for l in sql.splitlines() if not re.match(r"^\s*--", l)).strip().rstrip(";")


def blocks(text):
    """{key: statement} for `-- === MAINTENANCE n: ...` (key "n") and `-- === SERIES tile=<id>-maint ===` (key <id>) blocks."""
    out = {}
    for piece in re.split(r"(?m)^-- === ", text)[1:]:
        head, _, body = piece.partition("\n")
        m = re.match(r"MAINTENANCE (\d):", head)
        if m:
            out[m.group(1)] = strip_comments(body)
            continue
        m = re.match(r"SERIES tile=([a-z0-9-]+-maint) ===", head)
        if m:
            out[m.group(1)] = strip_comments(body)
    return out


class CH:
    def __init__(self, container, port):
        self.container, self.port = container, port

    def q(self, sql, db, **params):
        args = ["docker", "exec", "-i", self.container, "clickhouse-client", "--database", db, "--format", "JSONEachRow",
                "--output_format_json_quote_64bit_integers=0", "--output_format_json_quote_denormals=1"]
        args += [f"--param_{k}={v}" for k, v in params.items()]
        out = subprocess.run(args, input=sql, capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip()[:500])
        return [json.loads(l) for l in out.stdout.splitlines() if l.strip()]


def num(v):
    return None if v is None else (math.inf if v in ("inf", math.inf) else float(v))


def close(a, b):
    a, b = num(a), num(b)
    if a is None or b is None:
        return a is None and b is None
    return a == b or math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)


def same(have, want):
    return all(close(have.get(k), v) for k, v in want.items())


def load(ch, db, tmvariant, windows, extra_calls=()):
    """A fresh database with the three source tables and the windows table; returns nothing."""
    ch.q(f"CREATE DATABASE {db}", "default")
    ddl = re.sub(r"(?m)^TTL .*\n", "", (ROOT / sli.DDL).read_text())
    if tmvariant == "dt64":
        ddl = (ddl.replace("`StartTimeUnix` DateTime CODEC(Delta(4),", "`StartTimeUnix` DateTime64(9) CODEC(Delta(8),")
                  .replace("`TimeUnix` DateTime CODEC(Delta(4),", "`TimeUnix` DateTime64(9) CODEC(Delta(8),"))
    for stmt in (s for s in ddl.split(";") if s.strip() and "CREATE TABLE" in s):
        ch.q(stmt, db)
    logs = re.sub(r"(?m)^TTL .*\n", "", LOGS_DDL.read_text())
    ch.q(logs, db)
    steps = yaml.safe_load(re.sub(r"\{\{.*?\}\}", "0", SCHEMA.read_text()))
    ddl_step = next(s for s in steps if s["name"] == "table-krateo_maintenance_windows")["query"]
    ch.q(ddl_step.replace("default.krateo_maintenance_windows", f"{db}.krateo_maintenance_windows"), db)


def insert(ch, db, table, rows):
    if not rows:
        return
    subprocess.run(["docker", "exec", "-i", ch.container, "clickhouse-client", "--database", db, "--date_time_input_format=best_effort",
                    "--query", f"INSERT INTO {table} FORMAT JSONEachRow"], input="\n".join(json.dumps(r) for r in rows),
                   text=True, check=True, capture_output=True)


def insert_windows(ch, db, rows):
    """One INSERT (one part) per state row, merges stopped: ReplacingMergeTree collapses rows of one key inside ONE insert, and a
    background merge would collapse the history, so neither may hide a reader that picks the wrong row of a uid."""
    ch.q("SYSTEM STOP MERGES krateo_maintenance_windows", db)
    for r in window_rows(rows):
        insert(ch, db, "krateo_maintenance_windows", [r])


def window_rows(rows):
    return [{"name": n, "uid": u, "start": s, "end": e, "settle_seconds": st, "reason": "fixture", "declared_at": s, "declared_late": 0,
             "deleted": d, "synced_at": sy} for n, u, s, e, st, d, sy in rows]


def point_rows(variant):
    fine = variant == "dt64"
    calls = list(CALLS) + (CALLS_FINE if fine else [])
    sums = [sum_row(t, v, e) for t, v, e in calls] + [sum_row(t, v, e, svc) for t, v, e, svc in OTHER_SVC]
    hists = [hist_row(t, bc, nav, inc) for t, bc, nav, inc in PAGES] + DECOYS_PAGE
    logs = [log_row(t, sev, ns, svc, src) for t, sev, ns, svc, src in LOGS]
    return calls, sums, hists, logs


def all_checks(ch, db, stmts, variant, label, windows, expect_windows=None, mutate=None):
    """Runs the three statements over BIG; returns the list of (what, ok)."""
    ivs = intervals(windows)
    calls, _, _, _ = point_rows(variant)
    res = []
    s = dict(stmts)
    if mutate:
        for key, (old, new) in mutate.items():
            assert old in s[key], f"mutation target missing in {key}: {old!r}"
            s[key] = s[key].replace(old, new)
    rows = ch.q(s["1"], db, **BIG)
    want = ref_avail(calls, ivs, **BIG)
    res.append((f"{label}: MAINTENANCE 1 {rows and {k: rows[0][k] for k in want}} == {want}", len(rows) == 1 and same(rows[0], want)))
    rows = ch.q(s["2"], db, **BIG)
    pg = [p for p in PAGES]
    want = ref_pages(pg, ivs, **BIG)
    res.append((f"{label}: MAINTENANCE 2 {rows and {k: rows[0].get(k) for k in want}} == {want}", len(rows) == 1 and same(rows[0], want)))
    rows = ch.q(s["3"], db, **BIG)
    want = ref_errors(LOGS, ivs, **BIG)
    have = {r["namespace"]: r for r in rows}
    res.append((f"{label}: MAINTENANCE 3 {sorted(have)} == {sorted(want)}, every column",
                set(have) == set(want) and all(same(have[k], want[k]) for k in want)))
    return res



# --- the document's worked example, generated from the fixture ---------------------------------------------
DOC = ROOT / "docs/maintenance-windows.md"
DOC_BEGIN, DOC_END = "<!-- BEGIN worked example (generated by tests/maintenance-sli-docker.py --write-doc; the test fails when it drifts) -->", "<!-- END worked example -->"


def fmt_ns(n):
    s, ns = divmod(n, 10 ** 9)
    return dt.datetime.fromtimestamp(s, dt.timezone.utc).strftime("%H:%M:%S") + (f".{ns:09d}" if ns else "")


def sec(x):
    return f"{x:g}" if isinstance(x, float) else str(x)


def covering(n, ws):
    """The windows (name, from, to) whose effective interval holds n."""
    return [w for w in ws if w[1] <= n < w[2]]


def example(ch, db, stmts):
    """The markdown of the worked example, computed from ROWS and the points above, and checked against the statements' own results."""
    live = latest(ROWS)
    ws = [(r[0], clamp(ns_of(r[2])), HI_NS if r[3] is None else clamp(ns_of(r[3])) + min(r[4], 31536000) * 10 ** 9) for r in live]
    ivs = [(a, b) for _, a, b in ws]
    s, e = ns_of(BIG["start"]), ns_of(BIG["end"])
    L = []
    day = BIG["start"][:10]
    L.append(f"Range `[{BIG['start']}, {BIG['end']})` UTC on a `TimeUnix DateTime64(9)` table, so `window_seconds = {(e - s) // 10 ** 9}`. Every time below is UTC, "
             "to the nanosecond where it has one.")
    L.append("")
    L.append("**Step 1, the rows of `krateo_maintenance_windows`** (`ORDER BY uid, synced_at`):")
    L.append("")
    L.append("| name | uid | start | end | settle_seconds | deleted | synced_at |")
    L.append("|------|-----|-------|-----|----------------|---------|-----------|")
    for r in sorted(ROWS, key=lambda r: (r[1], r[6])):
        L.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3] or 'NULL'} | {r[4]} | {r[5]} | {r[6]} |")
    L.append("")
    L.append("Keep the row with the greatest `synced_at` of each `uid`; drop the uid if that row is deleted. What is left, with its effective interval "
             "`[start, end + settle)` (`[start, +inf)` where `end` is NULL) and that interval cut to the range:")
    L.append("")
    L.append("| window | effective interval | inside the range |")
    L.append("|--------|--------------------|------------------|")
    segs = []
    for name, a, b in sorted(ws, key=lambda w: w[1]):
        ca, cb = max(a, s), min(b, e)
        L.append(f"| {name} | [{T_from_ns(a)}, {'+inf' if b >= HI_NS else T_from_ns(b)}) | "
                 + (f"[{T_from_ns(ca)}, {T_from_ns(cb)})" if cb > ca else "none: outside the range") + " |")
        if cb > ca:
            segs.append((ca, cb))
    L.append("")
    L.append("The deleted window (`w-deleted`) is not in the list: it excludes nothing.")
    # the union
    merged = []
    for a, b in sorted(segs):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    parts = " + ".join(str((b - a) // 10 ** 9) for a, b in merged)
    total = sum((b - a) // 10 ** 9 for a, b in merged)
    L.append("")
    L.append("`maintenance_seconds` is the length of the UNION of the intervals inside the range (overlaps counted once): "
             + ", ".join(f"[{fmt_ns(a)}, {fmt_ns(b)}) = {(b - a) // 10 ** 9} s" for a, b in merged) + f". Total {parts} = **{total}**.")
    st1 = ch.q(stmts["1"], db, **BIG)[0]
    assert st1["maintenance_seconds"] == total, (st1, total)

    # availability
    calls = [(ns_of(tm), tm, v, err) for tm, v, err in CALLS + CALLS_FINE if s <= ns_of(tm) < e]
    L.append("")
    L.append("**Step 2, availability: the points** (`SELECT TimeUnix, Value, Attributes['krateo.sli.error'] FROM otel_metrics_sum WHERE MetricName = "
             "'traces.span.metrics.calls' AND ServiceName = 'snowplow' AND TimeUnix >= {start} AND TimeUnix < {end}`):")
    L.append("")
    L.append("| TimeUnix | calls | error | inside a window? |")
    L.append("|----------|-------|-------|------------------|")
    kept_c = []
    for n, tm, v, err in sorted(calls):
        cov = covering(n, ws)
        notes = []
        for name, a, b in ws:
            if n == b:
                notes.append(f"kept: exactly the end + settle of {name}")
            if n == a:
                notes.append(f"{name}: exactly its start")
        if cov:
            why = ", ".join(w[0] for w in cov) + (f" ({'; '.join(x for x in notes if 'exactly its start' in x)})" if any("exactly its start" in x for x in notes) else "")
            L.append(f"| {fmt_ns(n)} | {v} | {err} | excluded by {why} |")
        else:
            kept_c.append((v, err))
            L.append(f"| {fmt_ns(n)} | {v} | {err} | " + ("; ".join(x for x in notes if x.startswith("kept")) or "no: kept") + " |")
    tot = sum(v for v, _ in kept_c)
    errs = [v for v, err in kept_c if err == "true"]
    exc = [v for n, tm, v, err in sorted(calls) if covering(n, ws)]
    L.append("")
    L.append(f"- `total_calls` = the calls of the kept rows = {' + '.join(str(v) for v, _ in kept_c)} = **{tot}**;")
    L.append(f"- `sli_errors` = those of them with error `true` = {' + '.join(map(str, errs))} = **{sum(errs)}**;")
    L.append(f"- `excluded_calls` = the calls of the excluded rows = {' + '.join(map(str, exc))} = **{sum(exc)}**;")
    av = 1 - sum(errs) / tot
    L.append(f"- `availability` = 1 - {sum(errs)} / {tot} = **{av:.6f}** (with `total_calls = 0` it would be NULL);")
    L.append(f"- `window_seconds` = {(e - s) // 10 ** 9}, `maintenance_seconds` = {total}.")
    assert (st1["total_calls"], st1["sli_errors"], st1["excluded_calls"]) == (tot, sum(errs), sum(exc)) and abs(st1["availability"] - av) < 1e-12, st1

    # page ready
    L.append("")
    L.append("**Step 3, page-ready p95: the points** (`SELECT TimeUnix, ExplicitBounds, BucketCounts, Count, Attributes FROM otel_metrics_histogram WHERE "
             "MetricName = 'traces.span.metrics.duration' AND ServiceName = 'krateo-frontend' AND Attributes['span.name'] = 'krateo.page.ready' AND "
             "TimeUnix >= {start} AND TimeUnix < {end}`), all with the bounds 25, 50, 100, 250, 500, 750, 1000, 1500, 2000, 2500, 5000, 10000 ms and an overflow bucket; "
             "the buckets shown are the non-empty ones:")
    L.append("")
    L.append("| TimeUnix | navigation | incomplete | non-empty buckets (upper bound: calls) | Count | counted? |")
    L.append("|----------|------------|------------|----------------------------------------|-------|----------|")
    bounds = sli.NEW
    kept_bc = [0] * (len(bounds) + 1)
    excluded_count = 0
    for tm, bc, nav, inc in sorted(PAGES, key=lambda p: ns_of(p[0])):
        n = ns_of(tm)
        if not s <= n < e:
            continue
        cells = ", ".join(f"{(bounds[i] if i < len(bounds) else 'overflow')}: {c}" for i, c in enumerate(bc) if c)
        if nav != "hard":
            why = "no: not a hard navigation"
        elif inc == "true":
            why = "no: incomplete page"
        elif covering(n, ws):
            why = "excluded by " + ", ".join(w[0] for w in covering(n, ws))
            excluded_count += sum(bc)
        else:
            why = "yes"
            kept_bc = [x + y for x, y in zip(kept_bc, bc)]
        L.append(f"| {fmt_ns(n)} | {nav} | {inc if inc is not None else '(absent)'} | {cells} | {sum(bc)} | {why} |")
    L.append("")
    L.append("Add the buckets of the rows counted (`yes`) element by element (never rows with different bounds):")
    L.append("")
    cum, run = [], 0
    for c in kept_bc:
        run += c
        cum.append(run)
    idx = [i for i, c in enumerate(kept_bc) if c]
    L.append("| upper bound (ms) | " + " | ".join(str(bounds[i]) if i < len(bounds) else "overflow" for i in idx) + " |")
    L.append("|---|" + "---|" * len(idx))
    L.append("| calls | " + " | ".join(str(kept_bc[i]) for i in idx) + " |")
    L.append("| running total | " + " | ".join(str(cum[i]) for i in idx) + " |")
    n_tot = sum(kept_bc)
    rank = 0.95 * n_tot
    i95 = next(i for i, c in enumerate(cum) if c >= rank)
    up = bounds[i95] if i95 < len(bounds) else None
    lo = bounds[i95 - 1] if i95 > 0 else 0
    L.append("")
    L.append(f"`n` = **{n_tot}**; the rank is 0.95 * {n_tot} = {rank:g}. The first running total at or above it is {cum[i95]} in the bucket **{up if up is not None else 'overflow'}**: the p95 "
             f"is reported as that bucket's upper bound, \"at most {up} ms\", and lies in ({lo}, {up}]"
             + (f". The target `p95 <= 2000` is {'met' if up <= 2000 else 'not met'}." if up is not None else ", above the last bound."))
    L.append(f"`excluded_count` = the Count of the rows excluded = **{excluded_count}**.")
    st2 = ch.q(stmts["2"], db, **BIG)[0]
    assert (st2["n"], st2["excluded_count"], st2["p95_upper_ms"], st2["p95_lower_ms"]) == (n_tot, excluded_count, up, lo), st2

    # error rate
    L.append("")
    L.append("**Step 4, error rate: the log records** (`SELECT Timestamp, ResourceAttributes['k8s.namespace.name'], SeverityNumber, ServiceName, "
             "ResourceAttributes['telemetry.source'] FROM otel_logs WHERE Timestamp >= {start} AND Timestamp < {end}`; a record is in scope unless its source is "
             "`k8s-events` or its service is one of the excluded ones of `sli-queries.sql`; an error is `SeverityNumber >= 17`):")
    L.append("")
    L.append("| Timestamp | namespace | severity | service | source | counted? |")
    L.append("|-----------|-----------|----------|---------|--------|----------|")
    per = {}
    for tm, sev, ns_, svc, src in sorted(LOGS, key=lambda l: ns_of(l[0])):
        n = ns_of(tm)
        if not s <= n < e:
            continue
        if src == "k8s-events" or svc in IN_SCOPE_EXCLUDED_SERVICES:
            why = "no: out of scope"
        elif covering(n, ws):
            why = "excluded by " + ", ".join(w[0] for w in covering(n, ws))
            per.setdefault(ns_, [0, 0, 0])[2] += 1
        else:
            why = "yes"
            g = per.setdefault(ns_, [0, 0, 0])
            g[1] += 1
            g[0] += sev >= 17
        L.append(f"| {fmt_ns(n)} | {ns_} | {sev} | {svc} | {src} | {why} |")
    L.append("")
    rows3 = {r["namespace"]: r for r in ch.q(stmts["3"], db, **BIG)}
    for ns_ in sorted(per):
        er, tl, ex = per[ns_]
        rate = er * 300 / ((e - s) // 10 ** 9 - total)
        L.append(f"- `{ns_}`: `errors` = {er}, `total_lines` = {tl}, `excluded_records` = {ex}, `errors_per_5m` = {er} * 300 / ({(e - s) // 10 ** 9} - {total}) = **{rate:.6f}**.")
        r = rows3[ns_]
        assert (r["errors"], r["total_lines"], r["excluded_records"]) == (er, tl, ex) and abs(r["errors_per_5m"] - rate) < 1e-9, (r, per[ns_])
    return "\n".join(L)


def check_doc(ch, db, stmts, write):
    body = example(ch, db, stmts)
    block = f"{DOC_BEGIN}\n\n{body}\n\n{DOC_END}"
    text = DOC.read_text()
    m = re.search(re.escape(DOC_BEGIN) + r".*?" + re.escape(DOC_END), text, re.S)
    if write and m:
        DOC.write_text(text.replace(m.group(0), block))
        print("document block rewritten")
        return
    check(m is not None and m.group(0) == block,
          "docs/maintenance-windows.md holds the worked example exactly as generated from the fixture (every row, the arithmetic, and the statements' own figures, which equal it)")
    # the controls: a one-character change of the generated text is a different block, a drifting figure would be noticed
    check(m is not None and block.replace(" = **", " = *", 1) != m.group(0), "control: a changed figure would not equal the document")


def main():
    text = SQL_FILE.read_text()
    stmts = blocks(text)
    check(sorted(k for k in stmts if k.isdigit()) == ["1", "2", "3"], f"the file has the MAINTENANCE statements 1, 2, 3 ({sorted(stmts)})")
    check({"api-availability-maint", "page-ready-p95-maint", "error-rate-maint"} <= set(stmts), "and the three series tiles")
    check(all("{start:DateTime64(9)}" in v and "{end:DateTime64(9)}" in v for v in stmts.values()), "every statement takes [start, end)")
    # the three statements say what they are, in their own header
    hdr = text.split("-- ##### MAINTENANCE-AWARE STATEMENTS", 1)[1].split("-- === MAINTENANCE 1", 1)[0]
    check("CALL-BASED" in hdr.upper() and "nobody called" in hdr and "NOT maintenance-aware" in hdr and "W.start <= t < W.end + W.settle" in hdr,
          "the header states the rule, that availability is call-based and says nothing about a period with no calls, and that the 30-day statements are not maintenance-aware")
    # error rate keeps the filters of sli-queries.sql SLI 3
    logs_filter = re.search(r"WHERE ResourceAttributes.*?(?=\n  AND Timestamp)", (ROOT / "ops/slo-alert/sli-queries.sql").read_text(), re.S).group(0)
    check(logs_filter in stmts["3"] and logs_filter in stmts["error-rate-maint"], "the error rate keeps the filters of sli-queries.sql SLI 3 verbatim")
    # the dimension names the connector emits
    daemon = (ROOT / "charts/otel-collector-daemonset/values.yaml").read_text()
    check("krateo.navigation.type" in daemon and "krateo.page.incomplete" in daemon
          and "Attributes['krateo.navigation.type'] = 'hard'" in stmts["2"] and "Attributes['krateo.page.incomplete'] != 'true'" in stmts["2"],
          "page ready reads krateo.navigation.type and krateo.page.incomplete, the two dimensions the span-metrics connector emits")

    port = sli.free_port()
    name = f"maintenance-sli-test-{port}"
    subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1", sli.IMAGE],
                   check=True, capture_output=True)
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
        ch = CH(name, port)
        for variant in ("dt", "dt64"):
            db = f"mw_{variant}"
            print(f"--- TimeUnix as {'DateTime' if variant == 'dt' else 'DateTime64(9)'}")
            load(ch, db, variant, ROWS)
            calls, sums, hists, logs = point_rows(variant)
            insert(ch, db, "otel_metrics_sum", sums)
            insert(ch, db, "otel_metrics_histogram", hists)
            insert(ch, db, "otel_logs", logs)
            # ----- 3: no points at all is checked on its own database below; ----- 2: no window
            print("== no window: the figure of the same computation without the rule")
            for lab, rows_ in (("empty table", []), ("only a deleted window", [r for r in ROWS if r[0] == "w-deleted"])):
                ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
                insert_windows(ch, db, rows_)
                for what, ok in all_checks(ch, db, stmts, variant, f"[{variant}] {lab}", rows_):
                    check(ok, what)
                want = ref_avail(calls, [], **BIG)
                r = ch.q(stmts["1"], db, **BIG)[0]
                check(r["excluded_calls"] == 0 and r["maintenance_seconds"] == 0 and want["excluded_calls"] == 0,
                      f"[{variant}] {lab}: excluded 0 and maintenance_seconds 0")
                sli1 = strip_comments(text.split("-- === SLI 1", 1)[1].split("-- === SLI 2", 1)[0].split("\n", 1)[1])
                base = ch.q(sli1, db, **BIG)
                sp = next(x for x in base if x["sli_service"] == "snowplow")
                check(close(sp["availability"], r["availability"]) and int(sp["calls"]) == int(r["total_calls"]) and int(sp["sli_errors"]) == int(r["sli_errors"]),
                      f"[{variant}] {lab}: availability, calls and errors equal SLI 1 of the file for snowplow ({sp['availability']})")
            print("== the fixture windows")
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            insert_windows(ch, db, (ROWS))
            ivs = intervals(ROWS)
            for what, ok in all_checks(ch, db, stmts, variant, f"[{variant}] fixture", ROWS):
                check(ok, what)
            r = ch.q(stmts["1"], db, **BIG)[0]
            ws = float(union_seconds(ivs, ns_of(BIG["start"]), ns_of(BIG["end"])))
            check(ws == 1500 + 4200 + 1800 + 3600 + 1800 + 7200 and r["maintenance_seconds"] == ws,
                  f"the union is 20100 s (straddle 1500 + nightly 4200 + short 1800 + overlap 3600 + moved 1800 + open 7200), not the sum of the windows: {r['maintenance_seconds']}")
            check(r["excluded_calls"] == sum(v for t, v, e in calls if excluded(ns_of(t), ivs) and ns_of(BIG["start"]) <= ns_of(t) < ns_of(BIG["end"])) and r["excluded_calls"] > 0,
                  f"excluded_calls {r['excluded_calls']} is the independent count, and not zero")
            # boundary points, one by one
            def excl_of(t):
                return excluded(ns_of(t), ivs)
            check(excl_of(T(10)) and not excl_of(T(11, 10)) and not excl_of(T(14, 30)) and excl_of(T(14, 29, 59)) and not excl_of(T(17))
                  and not excl_of(T(9, 25)) and excl_of(T(21, 59, 59)) and not excl_of(T(12, 10)),
                  "the reference itself: start excluded, end + settle included, settle 0, the deleted window excludes nothing")
            if variant == "dt64":
                check_doc(ch, db, stmts, "--write-doc" in sys.argv)
            # the latest row of a window has no end although an earlier row had one: it is open (argMax alone skips a NULL)
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            reopened = [("w-reopened", "u10", T(15), T(15, 30), 0, 0, T(15, 31)), ("w-reopened", "u10", T(15), None, 0, 0, T(16, 0))]
            insert_windows(ch, db, (reopened))
            r = ch.q(stmts["1"], db, **BIG)[0]
            check(r["maintenance_seconds"] == 7 * 3600 and close(r["excluded_calls"], ref_avail(calls, intervals(reopened), **BIG)["excluded_calls"]),
                  f"[{variant}] a window whose latest row has no end is open, though an earlier row had one ({r['maintenance_seconds']} s)")
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            insert_windows(ch, db, (ROWS))
            # stored times at the extremes: no value a row can hold makes a statement fail
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            extremes = [("far-end", "ux1", T(10), "9999-12-31 23:59:59", 4294967295, 0, T(10, 1)),    # an end in year 9999, the largest settle
                        ("far-start", "ux2", "9999-01-01 00:00:00", "9999-12-31 23:59:59", 600, 0, T(10, 2)),  # a window that never begins
                        ("year-one", "ux3", "0001-01-01 00:00:00", T(9, 30), 600, 0, T(10, 3)),   # began in year 1, ended at 09:30 (+10 m)
                        ("settle-max", "ux4", T(20), T(20, 5), 4294967295, 0, T(10, 4)),           # an end plus the largest settle
                        ("end-2262", "ux5", T(21), "2262-06-01 00:00:00", 600, 0, T(10, 5))]       # just past what DateTime64(9) holds
            insert_windows(ch, db, extremes)
            for what, ok in all_checks(ch, db, stmts, variant, f"[{variant}] extremes", extremes):
                check(ok, what)
            r = ch.q(stmts["1"], db, **BIG)[0]
            check(r["maintenance_seconds"] > 0, f"[{variant}] extremes: the statements return (maintenance_seconds {r['maintenance_seconds']})")
            for tid in ("api-availability-maint", "page-ready-p95-maint", "error-rate-maint"):
                rows_ = ch.q(stmts[tid], db, step=3600, **BIG)
                check(len(rows_) == 13, f"[{variant}] extremes: the series {tid} returns its 13 hourly buckets")
            old_eff = re.sub(r"SELECT toDateTime64\(least\(greatest\(w_start.*?FROM wins", "SELECT toDateTime64(w_start, 9) AS f,\n               if(w_open, toDateTime64('2200-01-01 00:00:00', 9),\n                  toDateTime64(w_end, 9) + toIntervalSecond(w_settle)) AS t\n        FROM wins", stmts["1"], flags=re.S)
            try:
                ch.q(old_eff, db, **BIG)
                failed = False
            except RuntimeError as e:
                failed = "DECIMAL_OVERFLOW" in str(e)
                if not failed:
                    print("   control error:", str(e)[:300])
            check(failed, f"[{variant}] control: with the old arithmetic (no clamp) the same statement over the same rows fails with DECIMAL_OVERFLOW")
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            insert_windows(ch, db, ROWS)
            # a window entirely outside the range changes nothing
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            insert_windows(ch, db, ([r for r in ROWS if r[0] in ("w-before", "w-after")]))
            r = ch.q(stmts["1"], db, **BIG)[0]
            check(r["excluded_calls"] == 0 and r["maintenance_seconds"] == 0, f"[{variant}] windows entirely outside the range exclude nothing and add no time")
            ch.q("TRUNCATE TABLE krateo_maintenance_windows", db)
            insert_windows(ch, db, (ROWS))

            # ----- 4: the series
            print("== the series")
            for step in (3600, 10 ** 7):
                check_series(ch, db, stmts, variant, ivs, step)

            # ----- 5: the rendered dashboard tiles
            if variant == "dt":
                check_tiles(ch, db, stmts, ivs)

            # ----- 6: controls (once: they are about the statements, not the column type)
            if variant == "dt64":
                print("== controls: a broken rule fails the same checks")
                controls(ch, db, stmts, variant)

        # ----- 3: no points at all
        print("== no points at all")
        db = "mw_empty"
        load(ch, db, "dt", [])
        insert_windows(ch, db, ([r for r in ROWS if r[0] in ("w-nightly", "w-short")]))
        r = ch.q(stmts["1"], db, **BIG)
        check(len(r) == 1 and r[0]["availability"] is None and r[0]["total_calls"] == 0 and r[0]["excluded_calls"] == 0
              and r[0]["maintenance_seconds"] == 4200 + 1800,
              f"no calls: availability is NULL (not 100), total_calls 0, and the maintenance time is still reported ({r})")
        r = ch.q(stmts["2"], db, **BIG)
        check(len(r) == 1 and r[0]["n"] == 0 and r[0]["p95_upper_ms"] is None and r[0]["p95_within_target"] is None and r[0]["excluded_count"] == 0
              and r[0]["maintenance_seconds"] == 6000, f"page ready with no point: one row, n 0, p95 NULL ({r})")
        r = ch.q(stmts["3"], db, **BIG)
        check(r == [], "the error rate with no log line: no namespace, no row")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    print(f"\n{'ALL OK' if not fails else f'{fails} FAILED'}")
    return 1 if fails else 0


def check_series(ch, db, stmts, variant, ivs, step):
    s, e = ns_of(BIG["start"]), ns_of(BIG["end"])
    calls, _, _, _ = point_rows(variant)
    # buckets aligned to multiples of step since the epoch
    first = (s // 10 ** 9 // step) * step
    bks = []
    b = first
    while b * 10 ** 9 < e:
        bks.append(b)
        b += step
    rows = ch.q(stmts["api-availability-maint"], db, step=step, **BIG)
    have = {r["ts"]: r for r in rows}
    ok = len(rows) == len(bks)
    msum = 0
    for b in bks:
        lo, hi = max(b * 10 ** 9, s), min((b + step) * 10 ** 9, e)
        want = ref_avail([c for c in calls if b * 10 ** 9 <= ns_of(c[0]) < (b + step) * 10 ** 9], ivs, T_from_ns(lo), T_from_ns(hi))
        key = dt.datetime.fromtimestamp(b, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        r = have.get(key)
        # the bucket's points are those of the bucket within the range: ref_avail clips to [lo, hi)
        good = r is not None and close(r["availability"], want["availability"]) and r["total_calls"] == want["total_calls"] \
            and r["excluded_calls"] == want["excluded_calls"] and close(r["maintenance_seconds"], want["maintenance_seconds"])
        ok &= good
        msum += want["maintenance_seconds"]
        if not good:
            print("   bucket", key, r, want)
    check(ok and msum == float(union_seconds(ivs, s, e)), f"[{variant}] availability series, step {step}: {len(bks)} buckets, each equal to the independent computation, and the buckets' maintenance time adds up to the range's")
    # page ready and errors
    rows = ch.q(stmts["page-ready-p95-maint"], db, step=step, **BIG)
    ok = {r["ts"] for r in rows} == {dt.datetime.fromtimestamp(b, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") for b in bks}
    for b in bks:
        lo, hi = max(b * 10 ** 9, s), min((b + step) * 10 ** 9, e)
        want = ref_pages([p for p in PAGES if b * 10 ** 9 <= ns_of(p[0]) < (b + step) * 10 ** 9], ivs, T_from_ns(lo), T_from_ns(hi))
        key = dt.datetime.fromtimestamp(b, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        r = next((x for x in rows if x["ts"] == key), None)
        exp_p95 = None if want["n"] == 0 or want["p95_upper_ms"] == math.inf else want["p95_upper_ms"]
        good = r is not None and close(r["p95_ms"], exp_p95) and (r["samples"] or 0) == want["n"] \
            and (r["excluded_count"] or 0) == want["excluded_count"] and close(r["maintenance_seconds"], want["maintenance_seconds"])
        ok &= good
        if not good:
            print("   bucket", key, r, want)
    check(ok, f"[{variant}] page-ready series, step {step}: every bucket equal to the independent computation (overflow bucket as NULL)")
    rows = ch.q(stmts["error-rate-maint"], db, step=step, **BIG)
    ok = len(rows) == len(bks)
    for b in bks:
        lo, hi = max(b * 10 ** 9, s), min((b + step) * 10 ** 9, e)
        want = ref_errors([l for l in LOGS if b * 10 ** 9 <= ns_of(l[0]) < (b + step) * 10 ** 9], ivs, T_from_ns(lo), T_from_ns(hi))
        key = dt.datetime.fromtimestamp(b, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        r = next((x for x in rows if x["ts"] == key), None)
        good = r is not None and r["errors"] == sum(v["errors"] for v in want.values()) and r["total_lines"] == sum(v["total_lines"] for v in want.values()) \
            and r["excluded_records"] == sum(v["excluded_records"] for v in want.values()) \
            and close(r["maintenance_seconds"], float(union_seconds(ivs, lo, hi)))
        ok &= good
        if not good:
            print("   bucket", key, r, want)
    check(ok, f"[{variant}] error-rate series, step {step}: every bucket equal to the independent computation")
    if step == 10 ** 7:
        # one bucket: the series returns the statement's figures
        r = ch.q(stmts["api-availability-maint"], db, step=step, **BIG)
        a = ch.q(stmts["1"], db, **BIG)[0]
        check(len(r) == 1 and close(r[0]["availability"], a["availability"]) and r[0]["total_calls"] == a["total_calls"]
              and r[0]["excluded_calls"] == a["excluded_calls"] and close(r[0]["maintenance_seconds"], a["maintenance_seconds"]),
              f"[{variant}] with one bucket the availability series returns the statement's figures")
        r = ch.q(stmts["page-ready-p95-maint"], db, step=step, **BIG)
        a = ch.q(stmts["2"], db, **BIG)[0]
        check(len(r) == 1 and close(r[0]["p95_ms"], a["p95_upper_ms"]) and r[0]["samples"] == a["n"] and r[0]["excluded_count"] == a["excluded_count"]
              and close(r[0]["maintenance_seconds"], a["maintenance_seconds"]), f"[{variant}] with one bucket the page-ready series returns the statement's figures")


def T_from_ns(n):
    secs, ns = divmod(n, 10 ** 9)
    return dt.datetime.fromtimestamp(secs, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S") + (f".{ns:09d}" if ns else "")


def rendered_tiles():
    r = subprocess.run(["helm", "template", "obs", str(CHART), "-n", "krateo-system"], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("helm template failed: " + r.stderr[-500:])
    for d in yaml.safe_load_all(r.stdout):
        if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "krateo-slo-dashboard":
            return {t["id"]: t["config"].get("sqlTemplate") for t in json.loads(d["data"]["cmp-performance-slos.json"])["tiles"]}
    raise SystemExit("no dashboard ConfigMap")


def check_tiles(ch, db, stmts, ivs):
    tiles = rendered_tiles()
    s, e = ns_of(BIG["start"]), ns_of(BIG["end"])
    step = 3600
    for tid, col in (("api-availability-maint", "availability"), ("page-ready-p95-maint", "p95_ms"), ("error-rate-maint", "errors")):
        have = ch.q(tiles[tid], db, startDateMilliseconds=s // 10 ** 6, endDateMilliseconds=e // 10 ** 6, intervalSeconds=step)
        want = ch.q(stmts[tid], db, step=step, **BIG)
        check(tid in tiles and [r["ts"] for r in have] == [r["ts"] for r in want] and all(close(a[col], b[col]) for a, b in zip(have, want))
              and set(have[0]) == {"ts", col}, f"tile {tid}: the rendered query returns the series' {col} per bucket and nothing else drawn")
        ex = ch.q(tiles[tid + "-excluded"], db, startDateMilliseconds=s // 10 ** 6, endDateMilliseconds=e // 10 ** 6, intervalSeconds=step)
        check([r["maintenance_seconds"] for r in ex] == [r["maintenance_seconds"] for r in want] and set(ex[0]) == {"ts", "maintenance_seconds"}
              and sum(r["maintenance_seconds"] for r in ex) == 20100, f"tile {tid}-excluded: the excluded time per bucket, 20100 s in all")


def controls(ch, db, stmts, variant):
    base = all_checks(ch, db, stmts, variant, "control baseline", ROWS)
    check(all(ok for _, ok in base), "control baseline: the unmutated statements pass")
    muts = [
        ("the window start is exclusive", {"1": ("TimeUnix >= x.1 AND TimeUnix < x.2", "TimeUnix > x.1 AND TimeUnix < x.2"),
                                           "2": ("TimeUnix >= x.1 AND TimeUnix < x.2", "TimeUnix > x.1 AND TimeUnix < x.2"),
                                           "3": ("Timestamp >= x.1 AND Timestamp < x.2", "Timestamp > x.1 AND Timestamp < x.2")}),
        ("the window end + settle is inclusive", {"1": ("TimeUnix >= x.1 AND TimeUnix < x.2", "TimeUnix >= x.1 AND TimeUnix <= x.2"),
                                                  "2": ("TimeUnix >= x.1 AND TimeUnix < x.2", "TimeUnix >= x.1 AND TimeUnix <= x.2"),
                                                  "3": ("Timestamp >= x.1 AND Timestamp < x.2", "Timestamp >= x.1 AND Timestamp <= x.2")}),
        ("deleted windows still exclude", {"1": ("HAVING NOT argMax(deleted, synced_at)", "HAVING 1"),
                                           "2": ("HAVING NOT argMax(deleted, synced_at)", "HAVING 1"),
                                           "3": ("HAVING NOT argMax(deleted, synced_at)", "HAVING 1")}),
        ("the first state is read, not the latest", {k: ("argMax(", "argMin(") for k in "123"}),
        ("the history's LARGEST end is read, not the latest row's (an end moved earlier is missed)", {k: ("argMax(ifNull(`end`, `start`), synced_at)", "max(ifNull(`end`, `start`))") for k in "123"}),
        ("the settle is ignored", {k: ("+ toIntervalSecond(least(w_settle, 31536000))", "+ toIntervalSecond(0)") for k in "123"}),
        ("an open window ends at its start", {k: ("if(w_open, toDateTime64('2200-01-01 00:00:00', 9),", "if(w_open, toDateTime64(w_start, 9),") for k in "123"}),
        ("overlaps are counted twice", {k: ("intervalLengthSum(toUnixTimestamp64Nano(a), toUnixTimestamp64Nano(z))", "sum(toUnixTimestamp64Nano(z) - toUnixTimestamp64Nano(a))") for k in "123"}),
        ("the range is not clipped", {k: ("least(t, {end:DateTime64(9)})", "t") for k in "123"}),
        ("no window ever excludes (the rule is dropped)", {k: ("arrayExists(x -> ", "arrayExists(x -> 0 AND ") for k in "123"}),
    ]
    for label, m in muts:
        res = all_checks(ch, db, stmts, variant, "mutated", ROWS, mutate=m)
        check(not all(ok for _, ok in res), f"control: with `{label}` the checks fail ({sum(not ok for _, ok in res)} of {len(res)})")


if __name__ == "__main__":
    sys.exit(main())
