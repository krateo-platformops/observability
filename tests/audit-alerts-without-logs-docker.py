#!/usr/bin/env python3
"""The three alerts about audit records where container logs are not collected (defaultAlerts.containerLogs false), run in a real ClickHouse.

  sre-audit-queue-not-sent           the counter krateo.audit.queue.not_sent rose, or the audit trail holds a record audit.gap (written by the program's export queue)
  sre-audit-records-waiting          the oldest waiting audit record of a program is older than 5 minutes
  sre-audit-program-metrics-stopped  snowplow or authn runs and sent metrics before, but none for 10 minutes

Rendered with helm, both ways: with container logs the two new ones don't exist and the first is the form it always was. The where runs as HyperDX runs it:
SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND (<where>). Every rule is held to its quiet cases (an ordinary update, a program that isn't
installed, one that was switched off, one with an older audit library, planned work) as well as to its red ones, and every condition of the third one has its counter-test: without it the quiet
case is red. The runbooks' queries run on the same rows. The rows are made up, in a throwaway ClickHouse.

Run: python3 tests/audit-alerts-without-logs-docker.py [repo-root]   (needs docker, helm and PyYAML)
"""
import pathlib
import re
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
NOT_SENT, WAITING, STOPPED = "sre-audit-queue-not-sent", "sre-audit-records-waiting", "sre-audit-program-metrics-stopped"
AUTHN = "github.com/krateo-platformops/authn"
DAY = 1440
NAME = "stnologs-" + uuid.uuid4().hex[:6]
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


def metric(table, name, value, first, last, every, service="snowplow", pod="p1", attrs="map()", scope="", start=None, **res):
    """Readings from `first` to `last` minutes ago, one every `every` seconds."""
    ra = ", ".join(f"'{k.replace('__', '.')}', '{v}'" for k, v in {"k8s__pod__name": pod, "k8s__namespace__name": "krateo-system", **res}.items())
    n = int((first - last) * 60 / every) + 1
    cols, vals = "ResourceAttributes, ServiceName, ScopeName, Attributes, TimeUnix, MetricName, Value", f"map({ra}), '{service}', '{scope}', {attrs}, now64(9) - toIntervalSecond({int(first * 60)} - number * {every}), '{name}', {value}"
    if table.endswith("sum"):
        cols, vals = cols + ", StartTimeUnix", vals + f", toDateTime64({BEGAN - 60 * int(first if start is None else start)}, 9)"
    q(f"INSERT INTO {table} ({cols}) SELECT {vals} FROM numbers({n})")


def snowplow(first, last, pod="snowplow-6d9f-aaaaa"):
    metric("otel_metrics_gauge", "snowplow_build_info", 1, first, last, 60, pod=pod)


def authn(first, last, pod="authn-7c8d-aaaaa"):
    metric("otel_metrics_sum", "http.server.request.count", "number", first, last, 30, service="authn", pod=pod, scope=AUTHN)


def ready(container, first, last, value=1, pod=None):
    metric("otel_metrics_gauge", "k8s.container.ready", value, first, last, 30, service="", pod=pod or f"{container}-6d9f-aaaaa", k8s__container__name=container)


def gap(minutes, count="3", action="audit.gap", reason="queue_full"):
    q(f"INSERT INTO krateo_audit SELECT now64(9) - toIntervalMinute({minutes}), 'snowplow', map('krateo.action','{action}','krateo.audit.gap.count','{count}','krateo.audit.gap.reason','{reason}',"
      f"'krateo.audit.gap.first_unix_nano', toString(toUnixTimestamp64Nano(now64(9) - toIntervalMinute({minutes + 5}))), 'krateo.audit.gap.last_unix_nano', toString(toUnixTimestamp64Nano(now64(9) - toIntervalMinute({minutes}))))")


def reset():
    for t in ("otel_metrics_sum", "otel_metrics_gauge", "krateo_audit"):
        q(f"TRUNCATE TABLE {t}")


def red(where):
    return int(q(f"SELECT count() FROM otel_logs WHERE Timestamp > now() - INTERVAL 15 MINUTE AND ({where})")) >= 1


def runbook_queries(text):
    return [m.rstrip(" .;") for m in re.findall(r"\bSELECT .*?(?= [.;] )", text)]


def main():
    on, off = render("true"), render("false")
    check(not {WAITING, STOPPED} & set(on) and {NOT_SENT, WAITING, STOPPED} <= set(off), "with container logs the two new alerts don't render, without them all three do")
    check("krateo_audit" not in on[NOT_SENT]["where"] and "shutdown" in on[NOT_SENT]["where"], "with container logs sre-audit-queue-not-sent keeps its form: the counter and the program's line")
    for n in (NOT_SENT, WAITING, STOPPED):
        s = off[n]
        check(s["severity"] == "High" and s["threshold"] == 1 and s["thresholdType"] == "above" and "telemetry.source" not in s["where"], f"{n}: High, above 1, reads no container line")
        check(len(s["runbook"]) <= 3072 and len(s["description"]) + 2 + len(s["runbook"]) <= 4096, f"{n}: the text fits HyperDX ({len(s['description']) + 2 + len(s['runbook'])} of 4096)")
    w1, w2, w3 = (off[n]["where"] for n in (NOT_SENT, WAITING, STOPPED))

    sh("docker", "run", "-d", "--name", NAME, "-e", "CLICKHOUSE_DB=default", "-e", "CLICKHOUSE_USER=default", "-e", "CLICKHOUSE_PASSWORD=", "-e", "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1", CH_IMAGE)
    try:
        ch_ready.wait(NAME, lambda: sh("docker", "exec", NAME, "clickhouse-client", "-q", "SELECT 1", check=False).stdout)
        m = "Map(LowCardinality(String), String)"
        base = f"ResourceAttributes {m}, ServiceName LowCardinality(String), ScopeName String, Attributes {m}, TimeUnix DateTime64(9), MetricName String, Value Float64"
        order = "ENGINE = MergeTree PARTITION BY toDate(TimeUnix) ORDER BY (ServiceName, MetricName, Attributes, toUnixTimestamp64Nano(TimeUnix))"
        q(f"CREATE TABLE otel_metrics_gauge ({base}) {order}; CREATE TABLE otel_metrics_sum ({base}, StartTimeUnix DateTime64(9)) {order};"
          f"CREATE TABLE krateo_audit (Timestamp DateTime64(9), ServiceName LowCardinality(String), LogAttributes {m}) ENGINE = MergeTree ORDER BY Timestamp;"
          f"CREATE TABLE otel_logs (Timestamp DateTime64(9), Body String, ServiceName LowCardinality(String), ResourceAttributes {m}) ENGINE = MergeTree ORDER BY Timestamp;"
          "INSERT INTO otel_logs SELECT now64(9) - toIntervalSecond(number * 60), 'x', 'svc', map() FROM numbers(3)")

        def case(label, where, want, *rows):
            reset()
            for r in rows:
                r()
            got = red(where)
            check(got == want, f"{label}: {'red' if got else 'off'}, want {'red' if want else 'off'}")

        def counter(value, first, last, **kw):
            return lambda: metric("otel_metrics_sum", "krateo.audit.queue.not_sent", value, first, last, 60, attrs="map('reason','queue_full')", **kw)

        print("== 1. records that were not sent")
        case("not sent: nothing there", w1, False)
        case("not sent: a new series above 0", w1, True, counter(5, 30, 0))
        case("not sent: a series of 60 h that didn't move", w1, False, counter(5, 60 * 60, 0))
        case("not sent: that series, then higher", w1, True, counter(5, 60 * 60, 61), counter(9, 60, 0, start=60 * 60))
        case("not sent: always 0", w1, False, counter(0, 60 * 60, 0))
        case("not sent: only the record audit.gap, 10 minutes ago", w1, True, lambda: gap(10))
        case("not sent: the record of 23 h ago", w1, True, lambda: gap(23 * 60))
        case("not sent: the record of 25 h ago", w1, False, lambda: gap(25 * 60))
        case("not sent: ordinary audit records", w1, False, lambda: gap(10, action="gateway.http"), lambda: gap(5, action="authn.login"))
        case("not sent: a record audit.gap that counts nothing", w1, False, lambda: gap(10, count="0"), lambda: gap(9, count=""))
        case("not sent: counter and record of the same records", w1, True, counter(5, 30, 0), lambda: gap(10))
        half = w1.split(" OR (SELECT count() FROM krateo_audit")
        check(len(half) == 2, "the where is the counter half and the record half")
        reset(); gap(10)
        check(not red(half[0] + ")"), "counter-test: without its half the record is not seen")
        reset(); counter(5, 30, 0)()
        check(not red("(0 > 1 OR (SELECT count() FROM krateo_audit" + half[1]), "counter-test: without its half the counter is not seen")

        print("== 2. records that wait")

        def age(value, first=30, last=0, **kw):
            return lambda: metric("otel_metrics_gauge", "krateo.audit.queue.waiting.oldest_age", value, first, last, 60, **kw)

        case("waiting: a program with an older library (no reading), beside its other metrics", w2, False, lambda: snowplow(DAY, 0), lambda: authn(DAY, 0))
        case("waiting: nothing waits", w2, False, age(0))
        case("waiting: 299 s", w2, False, age(299))
        case("waiting: 301 s", w2, True, age(301))
        case("waiting: waited, then sent", w2, False, age(900, 30, 2), age(0, 1, 0))
        case("waiting: one program waits beside one that doesn't", w2, True, age(0, pod="p2"), age(900, service="authn", pod="p3"))
        case("waiting: the pod ended 5 minutes ago while records waited (not waiting any more)", w2, False, age(900, 30, 5))
        reset(); metric("otel_metrics_gauge", "krateo.audit.queue.waiting", 900, 30, 0, 60)
        check(not red(w2), "waiting: 900 records wait, but for no time that is known: off (the age decides)")

        print("== 3. a program that sends nothing")
        up = lambda c, first=DAY, last=0, **kw: (lambda: ready(c, first, last, **kw))  # noqa: E731
        case("stopped: not installed", w3, False, up("web"))
        case("stopped: both send", w3, False, up("snowplow"), up("authn"), lambda: snowplow(DAY, 0), lambda: authn(DAY, 0))
        case("stopped: snowplow silent for 11 minutes, its pod Ready", w3, True, up("snowplow"), lambda: snowplow(DAY, 11))
        case("stopped: snowplow silent for 24 minutes, its pod Ready", w3, True, up("snowplow"), lambda: snowplow(DAY, 24))
        case("stopped: snowplow silent for 9 minutes", w3, False, up("snowplow"), lambda: snowplow(DAY, 9))
        case("stopped: the collector has been away for 8 minutes, nobody sends", w3, False, up("snowplow"), up("authn"), lambda: snowplow(DAY, 8), lambda: authn(DAY, 8))
        case("stopped: the collector was away for 8 minutes and is back", w3, False, up("snowplow"), up("authn"), lambda: snowplow(DAY, 9), lambda: snowplow(1, 0), lambda: authn(DAY, 9), lambda: authn(1, 0))
        case("stopped: authn silent for 11 minutes, snowplow sends", w3, True, up("snowplow"), up("authn"), lambda: snowplow(DAY, 0), lambda: authn(DAY, 11))
        case("stopped: authn's container under a release name of its own", w3, True, up("krateo-authn"), lambda: authn(DAY, 11))
        case("stopped: the last reading is 25 h old", w3, False, up("snowplow", 26 * 60), lambda: snowplow(26 * 60, 25 * 60))
        switched_off = (up("snowplow", DAY, 11), lambda: snowplow(DAY, 11))
        case("stopped: switched off 11 minutes ago (no pod)", w3, False, *switched_off)
        case("stopped: an ordinary update (the new pod sends after a minute)", w3, False, up("snowplow", DAY, 3, pod="snowplow-6d9f-aaaaa"), up("snowplow", 4, 0, pod="snowplow-7777-bbbbb"),
             lambda: snowplow(DAY, 3), lambda: snowplow(2, 0, pod="snowplow-7777-bbbbb"))
        starting = (up("snowplow", DAY, 17), up("snowplow", 16, 8, value=0, pod="snowplow-7777-bbbbb"), up("snowplow", 7.5, 0, pod="snowplow-7777-bbbbb"), lambda: snowplow(DAY, 17))
        case("stopped: replaced, and the new pod took 8 minutes until it was Ready", w3, False, *starting)
        case("stopped: replaced while the collector was away, the new pod Ready for 20 minutes and never heard", w3, True, up("snowplow", DAY, 21), up("snowplow", 20, 0, pod="snowplow-7777-bbbbb"), lambda: snowplow(DAY, 21))
        case("stopped: the collector replaced (one minute without readings)", w3, False, up("snowplow"), lambda: snowplow(DAY, 6), lambda: snowplow(5, 0))
        store_back = (up("snowplow", DAY, 25), up("snowplow", 2, 0), lambda: snowplow(DAY, 25))
        case("stopped: the store was away for 23 minutes and is back for 2", w3, False, *store_back)
        case("stopped: ClickHouse was away for 12 minutes and is back for 9, snowplow sends again", w3, False, up("snowplow", DAY, 21), up("snowplow", 9, 0), lambda: snowplow(DAY, 21), lambda: snowplow(8, 0))
        case("stopped: ClickHouse is back after 12 minutes, the pod's readings of that time came late, snowplow sends again", w3, False, up("snowplow"), lambda: snowplow(DAY, 13), lambda: snowplow(1, 0))
        case("stopped: nothing is stored at all any more", w3, False, up("snowplow", DAY, 20), lambda: snowplow(DAY, 20))
        case("stopped: two pods, one of them silent", w3, False, up("snowplow"), up("snowplow", pod="snowplow-6d9f-bbbbb"), lambda: snowplow(DAY, 11), lambda: snowplow(DAY, 0, pod="snowplow-6d9f-bbbbb"))

        def loose(old, new=""):
            if old not in w3:
                raise SystemExit(f"FAIL the where of {STOPPED} does not hold {old}")
            return w3.replace(old, new)
        case("counter-test: without 'Ready at every reading' the starting pod is red", loose("count() >= 16 AND min(Value) = 1", "count() >= 1"), True, *starting)
        case("counter-test: without the number of readings the returned store is red", loose("count() >= 16 AND "), True, *store_back)
        case("counter-test: without the age of the newest reading the program that is switched off is red", loose("count() >= 16 AND min(Value) = 1 AND max(TimeUnix) > now() - INTERVAL 120 SECOND", "1").replace(
             "TimeUnix > now() - INTERVAL 600 SECOND AND ResourceAttributes", "TimeUnix > now() - INTERVAL 86400 SECOND AND ResourceAttributes"), True, *switched_off)

        print("== 4. the runbooks' queries")
        reset()
        counter(5, 30, 0)(); gap(10); age(900)(); metric("otel_metrics_gauge", "krateo.audit.queue.waiting", 7, 30, 0, 60); snowplow(60, 0); authn(60, 0)
        for n, least in ((NOT_SENT, 2), (WAITING, 1), (STOPPED, 3)):
            found = runbook_queries(off[n]["runbook"])
            check(len(found) == least, f"{n}: {least} queries in the runbook ({len(found)})")
            for sql in found:
                got = q(sql)
                check(bool(got) and "1970" not in got.split("\t")[-1], f"{n}: runs and gives a row: {sql[:60]}...: {got[:160]!r}")
        check(q(runbook_queries(off[WAITING]["runbook"])[0]).split("\t")[3:5] == ["7", "900"], "the query about waiting records gives their number and age")
    finally:
        sh("docker", "rm", "-fv", NAME, check=False)
    print(f"{'FAILED' if fails else 'OK'}: {fails} failed check(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
