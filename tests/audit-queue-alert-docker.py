#!/usr/bin/env python3
"""The `where` of sre-audit-queue-not-sent, run in a real ClickHouse over rows of known ages.

The alert is a LOG alert with a look-back gate, like the collector loss alerts: the where is one scalar subquery over otel_metrics_sum, true while a
counter series of krateo.audit.queue.not_sent rose in the last 24 hours. The where is read from charts/krateo-observability/values.yaml and run as HyperDX
does:  SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND (<where>)   (red = a count of 1 or more).

A series is one program (ServiceName), every resource attribute (namespace, pod), every attribute (reason) and the counter's start time. Cases: a rise is red
(also 23 h later, off 25 h later); nothing moved is off; a series that first appears above 0 is red; a pod that restarts (old series stops high, new
series does not exist or starts below it) is not a rise by itself, a new series above 0 is; two pods and two reasons are told apart (a small series
that rises beside a big still one is red); another metric name, the underscored name and a counter of another program of the same name are judged as written.
Rows are written at 10 minute spacing with timestamps in the past, like a cumulative counter that reports every interval.

Run: python3 tests/audit-queue-alert-docker.py [repo-root]   (needs docker and PyYAML)
"""
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import uuid

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import line_source  # noqa: E402
import hyperdx_lines  # noqa: E402  (the line HyperDX writes after a check, as its source builds it)
import ch_ready  # noqa: E402  (ready = the final server, not the one the image's entrypoint starts for the setup)

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CH_IMAGE = "clickhouse/clickhouse-server:26.10.3.7"
ALERT = "sre-audit-queue-not-sent"
METRIC = "krateo.audit.queue.not_sent"
fails = 0
T_ZERO = int(time.time())


def check(cond, msg):
    global fails
    print(("ok   " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails += 1


def sh(*a, check=True):
    return subprocess.run(list(a), check=check, capture_output=True, text=True)


def q(ch, sql):
    for _ in range(60):
        r = sh("docker", "exec", ch, "clickhouse-client", "-q", sql, check=False)
        if not r.returncode or not any(t in r.stderr for t in ("Connection refused", "QUERY_WAS_CANCELLED", "NETWORK_ERROR", "Code: 394", "Code: 210")):
            break
        time.sleep(1)
    if r.returncode:
        raise SystemExit(f"query failed: {r.stderr[-1500:]}\n{sql[:600]}")
    return r.stdout.strip()


def alert():
    vals = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    a = [x for x in vals["defaultAlerts"]["alerts"] if x["name"] == ALERT]
    assert len(a) == 1, "the alert is in values.yaml once"
    a = [{**a[0], **a[0]["fromContainerLogs"]}]      # the form with container logs; the other one is in tests/audit-alerts-without-logs-docker.py
    a = {**a[0], "where": line_source.fill(ROOT, a[0]["where"])}
    assert "metricRef" not in a and "gate" not in a, "a log alert with no gate: silent until a program writes the counter"
    return a


def put(ch, pod, reason, start_h, from_h, to_h, value, service="snowplow", ns="krateo-system", metric=METRIC):
    """A counter series: reports `value` every 10 minutes from `from_h` hours ago to `to_h` hours ago; start_h = its StartTimeUnix age."""
    n = int(round((from_h - to_h) * 6)) + 1
    q(ch, f"INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name','{pod}','k8s.namespace.name','{ns}','service.name','{service}'), '{service}', map('reason','{reason}'), "
          f"toDateTime64({T_ZERO - int(start_h * 3600)}, 9), now64(9) - toIntervalSecond({int(from_h * 3600)} - number * 600), '{metric}', {value} FROM numbers({n})")


def ready_control():
    """The setup server of the image answers too, and it is not the final one: ch_ready tells them apart (an init script holds the setup for a few seconds)."""
    name = "streadyc-" + uuid.uuid4().hex[:6]
    with tempfile.TemporaryDirectory() as d:
        script = pathlib.Path(d) / "hold.sh"
        script.write_text("#!/bin/bash\nsleep 8\n")
        script.chmod(0o755)
        pathlib.Path(d).chmod(0o755)
        sh("docker", "run", "-d", "--name", name, "-e", "CLICKHOUSE_DB=default", "-v", f"{d}:/docker-entrypoint-initdb.d:ro", CH_IMAGE)
        try:
            early = False
            for _ in range(300):
                # the answer first, then process 1: an early answer counts only when the entrypoint is still there afterwards
                if sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout.strip() == "1":
                    early = not ch_ready.is_final(name)
                    break
                time.sleep(0.2)
            check(early, "control: the setup server answers SELECT 1 while process 1 is still the entrypoint")
            ch_ready.wait(name, lambda: sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
            check(ch_ready.is_final(name), "after the wait process 1 is the server")
        finally:
            sh("docker", "rm", "-fv", name, check=False)


def main():
    a = alert()
    check(a["severity"] == "High" and a["maintenancePolicy"] == "Ignore" and a["threshold"] == 1 and a["thresholdType"] == "above", "High, Ignore, above 1 like sre-audit-export-failing")
    where = a["where"]
    ready_control()
    name = "stauditq-" + uuid.uuid4().hex[:6]
    sh("docker", "run", "-d", "--name", name, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(name, lambda: sh("docker", "exec", name, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        q(name, "CREATE TABLE otel_metrics_sum (ResourceAttributes Map(LowCardinality(String), String), ServiceName LowCardinality(String), Attributes Map(LowCardinality(String), String), "
                "StartTimeUnix DateTime64(9), TimeUnix DateTime64(9), MetricName String, Value Float64) ENGINE = MergeTree PARTITION BY toDate(TimeUnix) "
                "ORDER BY (ServiceName, MetricName, Attributes, toUnixTimestamp64Nano(TimeUnix))")
        q(name, "CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String, ServiceName LowCardinality(String), ResourceAttributes Map(LowCardinality(String), String), ScopeName String) ENGINE = MergeTree ORDER BY Timestamp")
        q(name, "INSERT INTO otel_logs (Timestamp, Body, ServiceName, ResourceAttributes) SELECT now64(9) - toIntervalSecond(number * 60), 'x', 'svc', map() FROM numbers(3)")

        def logline(body, age_h, source=None, service="snowplow", pod="p1"):
            ra = f"map('k8s.pod.name','{pod}','k8s.namespace.name','krateo-system'" + (f",'telemetry.source','{source}'" if source else "") + ")"
            b = body.replace("\\", "\\\\").replace("'", "\\'")
            q(name, f"INSERT INTO otel_logs (Timestamp, Body, ServiceName, ResourceAttributes) VALUES (now64(9) - toIntervalSecond({int(age_h * 3600)}), '{b}', '{service}', {ra})")

        def clearlogs():
            q(name, "ALTER TABLE otel_logs DELETE WHERE Body != 'x' SETTINGS mutations_sync = 2")

        def R(w=None):
            return int(q(name, f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({w or where})")) >= 1

        def reset():
            q(name, "TRUNCATE TABLE otel_metrics_sum")

        reset()
        check(not R(), "no series at all (nobody writes the counter): off")
        for reason in ("queue_full", "refused", "too_large", "shutdown"):
            reset(); put(name, "p1", reason, 72, 0.5, 0, 200)
            check(R(), f"records not sent for reason {reason}, 30 minutes ago: red")
        # age of the rise
        for age, want in ((23, True), (25, False)):
            reset(); put(name, "p1", "queue_full", 100, age, 0, 200)
            check(R() == want, f"a series that first appears {age} h ago above 0 and then stays: {'red' if want else 'off'}")
        # a rise in a series that existed before: 5 -> 9
        reset(); put(name, "p1", "queue_full", 100, 60, 1, 5); put(name, "p1", "queue_full", 100, 1, 0, 9)
        check(R(), "a series at 5 that rises to 9: red")
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 5)
        check(not R(), "the same series at 5 for 60 h, nothing moved: off")
        # a rise 23 h ago, nothing since
        reset(); put(name, "p1", "queue_full", 100, 60, 23, 5); put(name, "p1", "queue_full", 100, 23, 0, 9)
        check(R(), "a rise 23 h ago and flat since: red")
        reset(); put(name, "p1", "queue_full", 100, 60, 26, 5); put(name, "p1", "queue_full", 100, 26, 0, 9)
        check(not R(), "a rise 26 h ago and flat since: off")
        # restart: the old series stops at 900, the pod starts again; a restarted pod writes no series before its first failure
        reset(); put(name, "p1", "queue_full", 60, 40, 5, 900)
        check(not R(), "a pod that restarted (old series at 900 stops 5 h ago, no new series): off")
        reset(); put(name, "p1", "queue_full", 60, 40, 5, 900); put(name, "p1", "queue_full", 5, 0.5, 0, 3)
        check(R(), "after the restart the new series appears at 3 (lower than the old 900): red")
        # a new series that is one reading below another's maximum: keyed apart by the start time
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900); put(name, "p1", "queue_full", 5, 0.5, 0, 3)
        check(R(), "a new series (new start time) of the same pod and reason beside a big still one: red")
        # two pods
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900); put(name, "p2", "queue_full", 100, 60, 1, 0); put(name, "p2", "queue_full", 100, 1, 0, 4)
        check(R(), "pod p2 rises by 4 while p1 is still at 900: red")
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900); put(name, "p2", "queue_full", 100, 60, 0, 4)
        check(not R(), "two pods, neither moved: off")
        # two reasons
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900); put(name, "p1", "refused", 100, 60, 1, 0); put(name, "p1", "refused", 100, 1, 0, 2)
        check(R(), "reason refused rises by 2 beside queue_full at 900: red")
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900); put(name, "p1", "refused", 100, 60, 0, 2)
        check(not R(), "two reasons, neither moved: off")
        # two programs and two namespaces
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900, service="snowplow"); put(name, "p1", "queue_full", 100, 60, 1, 0, service="authn"); put(name, "p1", "queue_full", 100, 1, 0, 6, service="authn")
        check(R(), "another program (same pod name and reason) rises while snowplow is still: red")
        reset(); put(name, "p1", "queue_full", 100, 60, 0, 900, ns="a"); put(name, "p1", "queue_full", 100, 60, 1, 0, ns="b"); put(name, "p1", "queue_full", 100, 1, 0, 6, ns="b")
        check(R(), "the same program and pod name in another namespace rises: red")
        # outage with no rows then the counter higher
        reset(); put(name, "p1", "queue_full", 100, 40, 3, 20); put(name, "p1", "queue_full", 100, 1, 0, 40)
        check(R(), "readings missing for 2 h, then a higher counter: red")
        reset(); put(name, "p1", "queue_full", 100, 40, 3, 20); put(name, "p1", "queue_full", 100, 1, 0, 20)
        check(not R(), "readings missing for 2 h, the same counter: off")
        # other metric names
        reset(); put(name, "p1", "queue_full", 72, 0.5, 0, 200, metric="krateo_audit_queue_not_sent")
        check(not R(), "the underscored name is not this counter (the exporter keeps the dotted name): off")
        reset(); put(name, "p1", "queue_full", 72, 0.5, 0, 200, metric="krateo_collector_audit_records_lost")
        check(not R(), "a collector's own loss counter is the other alerts': off")
        # exactly one record not sent fires
        reset(); clearlogs(); put(name, "p1", "queue_full", 72, 0.5, 0, 1)
        check(R(), "a new series at exactly 1: red")
        reset(); clearlogs(); put(name, "p1", "queue_full", 100, 60, 1, 0); put(name, "p1", "queue_full", 100, 1, 0, 1)
        check(R(), "an existing series that goes from 0 to 1: red")
        reset(); clearlogs(); put(name, "p1", "queue_full", 100, 60, 0, 1)
        check(not R(), "an existing series at 1 for 60 h: off")
        # the library's line at shutdown, read from the container log
        LINE = "audit queue: records could not be sent before shutdown"
        JSONL = '{"time":"2026-12-24T10:00:00Z","level":"WARN","msg":"' + LINE + '","count":7,"reason":"shutdown","metric":"krateo.audit.queue.not_sent"}'
        TEXTL = 'time=2026-12-24T10:00:00.000Z level=WARN msg="' + LINE + '" count=7 reason=shutdown metric=krateo.audit.queue.not_sent'
        PLAIN = "2026/12/24 10:00:00 WARN " + LINE + " count=7 reason=shutdown metric=krateo.audit.queue.not_sent"
        for label, body in (("JSON", JSONL), ("text (key=value)", TEXTL), ("plain text", PLAIN)):
            reset(); clearlogs(); logline(body, 1)
            check(R(), f"only the shutdown line ({label}), no counter rows: red")
        reset(); clearlogs(); logline(JSONL, 23)
        check(R(), "only the shutdown line, 23 h ago: red")
        reset(); clearlogs(); logline(JSONL, 25)
        check(not R(), "only the shutdown line, 25 h ago: off")
        reset(); clearlogs(); logline(JSONL.replace('"count":7', '"count":1'), 1)
        check(R(), "only the shutdown line with count 1: red")
        reset(); clearlogs(); put(name, "p1", "shutdown", 72, 0.5, 0, 7)
        check(R(), "only the counter (reason shutdown), no line: red")
        reset(); clearlogs(); put(name, "p1", "shutdown", 72, 0.5, 0, 7); logline(JSONL, 0.4)
        check(R(), "the counter and the line for the same stop: red (one alert, not two)")
        for src in ("collector", "otlp"):
            reset(); clearlogs(); logline(JSONL, 1, source=src)
            check(not R(), f"the same text in a row of telemetry.source = {src} (not the container's own line): off")
        # how each program writes it: zerolog names the field "message" (after the others), slog's JSON "msg", slog's text msg="...", and slog's default a plain line
        SENDERS = {
            "zerolog JSON": '{"level":"warn","service":"authn","signal":"audit","count":7,"reason":"shutdown","metric":"krateo.audit.queue.not_sent","time":1798106400,"message":"' + LINE + '"}',
            "slog JSON": JSONL, "slog text": TEXTL, "slog's default handler": PLAIN,
            "slog JSON with a severity number": '{"timestamp":"2026-12-24T10:00:00.1Z","level":"WARN","msg":"' + LINE + '","service.name":"x","count":7,"reason":"shutdown","SeverityNumber":13}',
        }
        # a text that contains it: the alert's own query and runbook, in the lines of the programs that log a query or talk about an alert
        QUOTES = {
            "HyperDX's line about a check": hyperdx_lines.received(where),
            "HyperDX's line about a check that counted": hyperdx_lines.received(where, 3),
            "HyperDX's line about a failed check": json.dumps({"level": 50, "alertId": "x", "error": {"message": "Unknown table", "query": "SELECT count() FROM otel_logs WHERE " + where}, "msg": "Alert query failed"}),
            "ClickHouse's line about a failed query": "2026.12.24 10:00:00.123456 [ 77 ] {0f} <Error> executeQuery: Code: 60. DB::Exception: Unknown table expression identifier 'otel_metrics_sum'. (UNKNOWN_TABLE) "
                                                      "(from 10.0.0.1:50000) (in query: SELECT count() FROM otel_logs WHERE (" + where + "))",
            "alert-provider's line with the runbook": json.dumps({"level": "info", "msg": "[incident] alert " + ALERT + ": no comparison verdict (" + a["runbook"] + ")"}),
            "an agent's JSON answer": json.dumps({"level": "INFO", "message": "snowplow wrote \"" + LINE + "\" with count 7", "text": JSONL}),
            "an agent's plain answer": "The line \"" + LINE + "\" was written by snowplow: " + PLAIN,
            "a longer message": json.dumps({"level": "WARN", "msg": "retry: " + LINE}),
            "a plain line about it": "2026/12/24 10:00:00 WARN seen: " + LINE,
        }
        for label, body in SENDERS.items():
            reset(); clearlogs(); logline(body, 1)
            check(R(), f"a program's own message, {label}: red")
        for label, body in QUOTES.items():
            reset(); clearlogs(); logline(body, 0.1, service="svc")
            stored = q(name, "SELECT Body FROM otel_logs WHERE Body != 'x' FORMAT RawBLOB")
            check(stored == body.strip() and LINE in stored, f"{label}: stored as written, and it holds the sentence")
            check(not R(), f"{label}, a text that contains the message: off")
        # the control: the same condition as a search in the whole text counts every one of them; each of the four forms is needed for its sender
        FORMS = f"(JSONExtractString(Body, 'msg') = '{LINE}' OR JSONExtractString(Body, 'message') = '{LINE}' OR match(Body, '^[0-9/]+ [0-9:.]+ WARN {LINE}( |$)') OR match(Body, '^time=[^ ]+ level=WARN msg=\"{LINE}\"( |$)'))"
        check(where.count(FORMS) == 1, "the where holds the four forms of the program's own message once")
        for label, body in QUOTES.items():
            reset(); clearlogs(); logline(body, 0.1, service="svc")
            check(R(where.replace(FORMS, f"position(Body, '{LINE}') > 0")), f"control: a search in the whole text is red on {label}")
        for label, form in (("zerolog JSON", f" OR JSONExtractString(Body, 'message') = '{LINE}'"), ("slog JSON", f"JSONExtractString(Body, 'msg') = '{LINE}' OR "),
                            ("slog's default handler", f" OR match(Body, '^[0-9/]+ [0-9:.]+ WARN {LINE}( |$)')"), ("slog text", f" OR match(Body, '^time=[^ ]+ level=WARN msg=\"{LINE}\"( |$)')")):
            reset(); clearlogs(); logline(SENDERS[label], 1)
            check(where.count(form) == 1 and not R(where.replace(form, "")), f"control: without its form the {label} line is not seen")
        reset(); clearlogs(); put(name, "p1", "queue_full", 72, 0.5, 0, 200); logline(QUOTES["HyperDX's line about a check"], 0.1)
        check(R(), "the counter half is as it was: a rise is red, with or without such a text")
        reset(); clearlogs(); logline("audit queue: records could not be sent", 1); logline("records could not be sent before shutdown", 1)
        check(not R(), "other lines with part of the words: off")
        reset(); clearlogs()
        # a limit the sibling alerts share: the alert counts the log rows of the last 15 minutes, so with no log row at all it cannot fire
        reset(); clearlogs(); put(name, "p1", "queue_full", 72, 0.5, 0, 200)
        q(name, "ALTER TABLE otel_logs DELETE WHERE 1 SETTINGS mutations_sync = 2")
        check(int(q(name, "SELECT count() FROM otel_logs")) == 0 and not R(), "NO log row at all in the window: the counter is up but the alert cannot fire (the limit of every alert of this kind)")
        q(name, "INSERT INTO otel_logs (Timestamp, Body, ServiceName, ResourceAttributes) SELECT now64(9) - toIntervalSecond(number * 60), 'x', 'svc', map() FROM numbers(3)")
        check(R(), "the same counter with log rows in the window again: red")
        # the two halves of the OR, each switched off in the same run: the control must be red, the text to cut must be found, the mutant must be off
        SPLIT = " OR (SELECT count() FROM otel_logs WHERE "
        check(where.count(SPLIT) == 1 and where.startswith("((SELECT count() FROM (SELECT 1 FROM otel_metrics_sum") and where.endswith(") > 0)"), "the where is one OR of the counter half and the line half (the text to cut is found once)")
        head, tail = where.split(SPLIT)
        no_counter = "(0 > 1" + SPLIT + tail
        no_line = head + " OR 0 > 1)"
        LINE_J = '{"level":"WARN","msg":"audit queue: records could not be sent before shutdown","count":3,"reason":"shutdown"}'
        reset(); clearlogs(); put(name, "p1", "queue_full", 72, 0.5, 0, 5)
        check(R() and R(no_line) and not R(no_counter), "only the counter: the where is red, the where without the line half is red, the where without the counter half is OFF")
        reset(); clearlogs(); logline(LINE_J, 1)
        check(R() and R(no_counter) and not R(no_line), "only the line: the where is red, the where without the counter half is red, the where without the line half is OFF")
        reset(); clearlogs(); put(name, "p1", "queue_full", 72, 0.5, 0, 5); logline(LINE_J, 1)
        check(R() and R(no_counter) and R(no_line), "both: each half alone is enough")
        # the query reads a small part of a metrics table with many other metrics
        reset()
        q(name, "INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name', concat('pod', toString(p))), 'svc', map('x', toString(m)), toDateTime64(now() - 400000, 9), "
                "now64(9) - toIntervalSecond(number * 60), concat('other_metric_', toString(m)), 1 FROM numbers(4320) ARRAY JOIN range(40) AS p ARRAY JOIN range(40) AS m")
        q(name, f"INSERT INTO otel_metrics_sum SELECT map('k8s.pod.name', concat('pod', toString(p))), 'snowplow', map('reason','queue_full'), toDateTime64(now() - 400000, 9), "
                f"now64(9) - toIntervalSecond(number * 60), '{METRIC}', 0 FROM numbers(4320) ARRAY JOIN range(10) AS p")
        total = int(q(name, "SELECT count() FROM otel_metrics_sum"))
        q(name, f"SELECT /* costprobe */ count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")
        q(name, "SYSTEM FLUSH LOGS")
        rr = int(q(name, "SELECT read_rows FROM system.query_log WHERE type = 'QueryFinish' AND query LIKE '%costprobe%' AND query NOT LIKE '%query_log%' ORDER BY event_time DESC LIMIT 1"))
        print(f"rows in the table {total}; rows the where read: {rr}")
        check(rr < total / 4, f"the query reads a small part of the table ({rr} of {total} rows)")
    finally:
        sh("docker", "rm", "-f", name, check=False)
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
