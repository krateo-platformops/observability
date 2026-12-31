#!/usr/bin/env python3
"""Three alerts about the collectors' own counters where container logs are not collected (defaultAlerts.containerLogs false, krateo-observability 0.1.139).

  sre-collector-audit-records-lost, sre-collector-losing-data   a counter of records a collector did not deliver rose in the last 24 hours
  sre-collector-queue-filling                                   a sending queue stayed more than half full for 15 minutes

Rendered with helm, both ways: the condition, severity, threshold and interval are the same, the runbook too except for the name of another alert; with container logs the evidence is a container line, without them a log row in the same
five minutes as a reading of a collector's queue. Then the condition and the evidence run in a real ClickHouse where the only log rows are events: the condition as HyperDX runs it (the log
rows of 15 minutes while it holds), the evidence as alert-provider asks for it (rows in every 15-minute piece). The ages and steps of the conditions themselves are held by
tests/collector-loss-window-docker.py and tests/collector-queue-filling-docker.py. The rows are made up.

Run: python3 tests/collector-alerts-without-logs-docker.py [repo-root]   (needs docker, helm and PyYAML)
"""
import pathlib
import subprocess
import sys
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import ch_ready  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CHART = ROOT / "charts/krateo-observability"
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
AUDIT, DATA, QUEUE = "sre-collector-audit-records-lost", "sre-collector-losing-data", "sre-collector-queue-filling"
SEVERITY = {AUDIT: "Critical", DATA: "High", QUEUE: "High"}
COUNTER = {AUDIT: "krateo_collector_audit_records_lost", DATA: "krateo_collector_records_lost"}
SENTENCE = " The alert reads the collector's own counters, as last stored by a running collector."
FILELOG = "ResourceAttributes['telemetry.source'] = ''"
NAME = "stlossnologs-" + uuid.uuid4().hex[:6]
BEGAN = int(time.time())
fails = 0


def check(ok, msg):
    global fails
    print(("ok   " if ok else "FAIL ") + msg, flush=True)
    fails += not ok


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def q(sql):
    r = sh("docker", "exec", NAME, "clickhouse-client", "--multiquery", "-q", sql, check=False)
    if r.returncode:
        raise SystemExit(f"FAIL query refused: {r.stderr[-1500:]}\n{sql[:600]}")
    return r.stdout.strip()


def render(logs):
    out = sh("helm", "template", "obs", str(CHART), "-n", "krateo-system", "--set", f"defaultAlerts.containerLogs={logs}").stdout
    return {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(out) if d and d["kind"] == "Alert"}


def readings(table, metric, value, first, last, attrs):
    """One reading a minute from `first` to `last` minutes ago."""
    cols, vals = "ResourceAttributes, Attributes, TimeUnix, MetricName, Value", f"map('k8s.pod.name', 'p1'), {attrs}, now64(9) - toIntervalSecond({first * 60} - number * 60), '{metric}', {value}"
    if table.endswith("sum"):
        cols, vals = cols + ", StartTimeUnix", vals + f", toDateTime64({BEGAN - 200000}, 9)"
    q(f"INSERT INTO {table} ({cols}) SELECT {vals} FROM numbers({first - last + 1})")


def lost(metric, value, first, last):
    readings("otel_metrics_sum", metric, value, first, last, "map('reason', 'send_failed', 'exporter', 'clickhouse')")


def queue(used, first, last):
    for metric, value in (("otelcol_exporter_queue_size", used), ("otelcol_exporter_queue_capacity", 100)):
        readings("otel_metrics_gauge", metric, value, first, last, "map('exporter', 'clickhouse', 'data_type', 'logs')")


def log_rows(first, last, source="k8s-events", every=5):
    q(f"INSERT INTO otel_logs SELECT now64(9) - toIntervalMinute({first} - number * {every}), 'x', map('telemetry.source', '{source}') FROM numbers({(first - last) // every + 1})")


def reset(events=True):
    q("TRUNCATE TABLE otel_metrics_sum; TRUNCATE TABLE otel_metrics_gauge; TRUNCATE TABLE otel_logs")
    if events:
        log_rows(70, 0)      # one event about every 5 minutes, and nothing else


def red(where):
    return int(q(f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")) >= 1


def pieces(evidence):
    """How many of the last four whole 15-minute pieces have a row that matches."""
    return int(q("SELECT uniqExact(toStartOfFifteenMinutes(Timestamp)) FROM otel_logs WHERE Timestamp < toStartOfFifteenMinutes(now() - INTERVAL 2 MINUTE) "
                 f"AND Timestamp >= toStartOfFifteenMinutes(now() - INTERVAL 2 MINUTE) - INTERVAL 1 HOUR AND ({evidence})"))


def main():
    on, off = render("true"), render("false")
    check(set(SEVERITY) <= set(on) and set(SEVERITY) <= set(off), "the three render with and without container logs")
    for n, severity in SEVERITY.items():
        a, b = on[n], off[n]
        same = ("where", "threshold", "thresholdType", "interval", "severity", "displayName", "maintenancePolicy")
        check(all(a.get(k) == b.get(k) for k in same) and b["severity"] == severity, f"{n}: the same condition and severity ({b['severity']}) in both")
        check(b["runbook"] == (a["runbook"].replace("(their log lines recordsLost / recordsDropped, see sre-audit-export-failing)", "(see sre-audit-queue-not-sent)") if n == AUDIT else a["runbook"]) and "sre-audit-export-failing" not in b["runbook"] and "log lines" not in b["runbook"],
              f"{n}: the runbook is the same" + (", but names the alert that exists without container logs" if n == AUDIT else ""))
        check(a["evidenceWhere"] == FILELOG and FILELOG not in b["evidenceWhere"] and FILELOG not in b["where"], f"{n}: the evidence is a container line only with container logs")
        check(b["description"] == a["description"] + ("" if n == QUEUE else SENTENCE), f"{n}: the description is the same" + ("" if n == QUEUE else ", and says what is read"))
        check(len(b["runbook"]) <= 3072 and len(b["description"]) + 2 + len(b["runbook"]) <= 4096, f"{n}: the text fits HyperDX ({len(b['description']) + 2 + len(b['runbook'])} of 4096)")
    evidence = {off[n]["evidenceWhere"] for n in SEVERITY}
    check(len(evidence) == 1, "one evidence for the three")
    evidence = evidence.pop()

    sh("docker", "run", "-d", "--name", NAME, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(NAME, lambda: sh("docker", "exec", NAME, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        m = "Map(LowCardinality(String), String)"
        base = f"ResourceAttributes {m}, Attributes {m}, TimeUnix DateTime64(9), MetricName String, Value Float64"
        q(f"CREATE TABLE otel_metrics_gauge ({base}) ENGINE = MergeTree ORDER BY (MetricName, TimeUnix); CREATE TABLE otel_metrics_sum ({base}, StartTimeUnix DateTime64(9)) ENGINE = MergeTree ORDER BY (MetricName, TimeUnix);"
          f"CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String, ResourceAttributes {m}) ENGINE = MergeTree ORDER BY Timestamp")

        print("== 1. the conditions, over events only")
        for n, metric in COUNTER.items():
            w, other = off[n]["where"], off[DATA if n == AUDIT else AUDIT]["where"]
            reset()
            check(not red(w), f"{n}: no counter: off")
            lost(metric, 0, 60, 0)
            check(not red(w), f"{n}: a counter at 0, as after a fresh installation: off")
            reset(); lost(metric, 0, 60, 21); lost(metric, 7, 20, 0)
            check(red(w), f"{n}: the counter rose to 7: red")
            check(not red(other), f"{n}: the other alert reads its own counter: off")
            q("TRUNCATE TABLE otel_logs")
            check(not red(w), f"{n}: the same rise, but no log row at all in 15 minutes: off (the limit named in docs/alerts.md)")
            log_rows(4, 4)
            check(red(w), f"{n}: one event 4 minutes ago is enough: red")
        w = off[QUEUE]["where"]
        reset(); queue(10, 30, 0)
        check(not red(w), f"{QUEUE}: a tenth full: off")
        reset(); queue(80, 30, 0)
        check(red(w), f"{QUEUE}: 80 of 100 for half an hour: red")

        print("== 2. the evidence that data still arrives")
        reset(); queue(10, 90, 0)
        check(pieces(evidence) == 4, "events and readings all the time: evidence in all four pieces")
        reset(); queue(10, 90, 35)
        n = pieces(evidence)
        check(0 < n < 4, f"the readings stopped 35 minutes ago while events go on: not in every piece ({n} of 4), so an incident stays open")
        reset()
        check(pieces(evidence) == 0, "events, but no reading: no evidence")
        check(pieces("1 = 1") == 4, "CONTROL: without the condition the events alone would be evidence in all four pieces")
        reset(events=False); queue(10, 90, 0)
        check(pieces(evidence) == 0, "readings, but no log row: no evidence")
        reset(); lost(COUNTER[DATA], 0, 90, 0)
        check(pieces(evidence) == 0, "another metric is no evidence")
        reset(); queue(10, 90, 0)
        check(pieces(FILELOG) == 0, "CONTROL: a container line as evidence would never come here, and an incident of the queue alert, the only one of the three that is closed without a person, would never close")
    finally:
        sh("docker", "rm", "-f", NAME, check=False)
    print(f"\n{fails} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
