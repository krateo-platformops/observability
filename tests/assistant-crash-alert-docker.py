#!/usr/bin/env python3
"""sre-assistant-crashed: an assistant's crash report or restart, and one alert only for one crash. The rendered conditions run in a ClickHouse.

The rows are made up. A crash report has the shape otel-collector-daemonset 0.1.73 stores (config.jsonOnlyContainers): the text is gone, the row names the words the
alerts look for and carries krateo.not_stored. The restarts are k8s.container.restarts, one reading every 30 seconds.

1. Render. High, one row, 15 minutes; the texts fit HyperDX.
2. Crash reports: exactly one of the three alerts fires, for assistants with and without a name the other two leave out; a quoted text does not count; an older collector.
3. Restarts: one, three within an hour, one while the collector was away, a pod whose first reading is 1; a rollout and a new pod are silent.
4. The reason of the last end, which a later collector adds to the readings, is no restart.
5. The runbook's two queries. 6. Counter-tests: the condition with one term changed gives the other answer on the same rows.

Not covered: a real assistant, HyperDX, alert-provider.
Run: python3 tests/assistant-crash-alert-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

CRASHED, PANIC, OOM = NAMES = ("sre-assistant-crashed", "sre-app-panic", "sre-app-out-of-memory")
MARK, GONE = "krateo.not_stored", "text not stored, not a JSON line"
REASON = "k8s.container.status.last_terminated_reason"


def row(minutes, body, service="helper", container="kagent", mark=None):
    r = da.log_row(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=minutes), body, service)
    r["ResourceAttributes"].update({"k8s.namespace.name": "agents", "k8s.pod.name": f"{service}-1", "k8s.container.name": container})
    r["LogAttributes"] = {"log.file.path": f"/var/log/pods/agents_{service}-1_0/{container}/0.log", **({MARK: mark} if mark else {})}
    return r


def report(minutes, words, **kw):
    """A crash report's line: the words stand in the row, the text does not."""
    return row(minutes, GONE + (f'; it contains "{words}"' if words else ""), mark="not a JSON line", **kw)


def pod(name="helper-1", restarts=(), before=0, first=300, last=0.25, container="kagent", away=None, reason=None, uid=None):
    """One container's readings, `first` to `last` minutes ago. restarts: minutes ago; before: the number at the first reading; away: (from, to) minutes ago without readings;
    reason: (minutes ago, text) from when the reason of the last end stands on them."""
    rows, age = [], first
    while age >= last:
        if not (away and away[1] < age < away[0]):
            rows.append((name, uid or f"uid-{name}", container, reason[1] if reason and age <= reason[0] else "", before + sum(1 for x in restarts if x >= age), age))
        age -= 0.5
    return rows


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check, alerts = da.check, da.render(root)
    a = alerts[CRASHED]
    where, text, runbook = a["where"], a["description"], a["runbook"]
    print("== 1. render")
    check((a["severity"], a["threshold"], a["thresholdType"], a["interval"]) == ("High", 1, "above", "15m"), "High, one row, 15 minutes")
    check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "ratio")), "a log alert, so it opens an incident")
    check(len(runbook) <= 3072 and len(text) + 2 + len(runbook) <= 4096 and not re.search(r"(^|\s)@[A-Za-z]|\{\{|%[A-Z_]+%", text + runbook + where), f"HyperDX takes the texts ({len(text) + 2 + len(runbook)} characters)")
    check("Not seen: a pod that is replaced" in text and "OK says only" in text and "0.1.73 or later" in text, "the description says what is not seen, what OK means, and the collector's version")
    phrases = {x for n in (PANIC, OOM) for x in re.findall(r"position(?:CaseInsensitive)?\(Body, '([^']+)'\)", alerts[n]["where"])}
    pattern = re.search(r"match\(Body, '([^']+)'\)", where)[1]
    named = re.search(r"\(([^()]*(?:\[[()]\][^()]*)*)\)\"$", pattern)[1].replace("[(]", "(").replace("[)]", ")").split("|")
    check(set(named) == phrases and len(named) == 6, f"it looks for the six phrases of the two other alerts ({sorted(set(named) ^ phrases)})")
    check(pattern.startswith("^" + GONE + "; it contains "), "only for a row that begins with the node collector's text")

    with da.DB(root) as db:
        ordinary = [row(m, {"msg": "an ordinary line"}, "any", "any") for m in (1, 2, 3)]

        def load(rows, readings):
            """A silence must not come from rows that were not stored."""
            db.load(ordinary + rows)
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_gauge")
            t = time.time_ns()
            for i in range(0, len(readings), 1000):
                da.ch(db.port, "INSERT INTO otel_metrics_gauge (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('k8s.namespace.name', 'agents', 'k8s.pod.name', '{name}', 'k8s.pod.uid', '{uid}', 'k8s.container.name', '{c}'" + (f", '{REASON}', '{reason}'" if reason else "") +
                    f"), '', map('none', ''), toDateTime64('2026-01-01 00:00:00', 9), fromUnixTimestamp64Nano({t - int(age * 60 * 10**9)}), 'k8s.container.restarts', {value})"
                    for name, uid, c, reason, value, age in readings[i:i + 1000]))
            stored = [int(da.ch(db.port, f"SELECT count() FROM {table}")) for table in ("otel_logs", "otel_metrics_gauge")]
            if stored != [len(ordinary + rows), len(readings)]:
                raise SystemExit(f"FAIL {len(ordinary + rows)} rows and {len(readings)} readings were sent, {stored} are stored")

        def case(label, rows, readings, want, **changed):
            """want: the alerts that fire, of the three."""
            load(rows, readings)
            got = {n for n in NAMES if db.count(changed.get("where", where) if n == CRASHED else alerts[n]["where"]) >= 1}
            check(got == set(want), f"{label}: {sorted(want) or 'silent'} (got {sorted(got)})")

        calm = pod()
        print("== 2. crash reports")
        for service in ("helper", "autopilot"):     # autopilot: a name the two other alerts leave out
            for words in ("panic: ", "Traceback (most recent call last)", "Unhandled exception", "out of memory", "OutOfMemoryError", "cannot allocate memory"):
                case(f"{service}, {words.strip()}", [report(5, words, service=service)], calm, {CRASHED})
        case("several words in one row", [report(5, 'panic: ", "out of memory')], calm, {CRASHED})
        case("50 minutes ago", [report(50, "panic: ")], calm, {CRASHED})
        case("70 minutes ago", [report(70, "panic: ")], calm, set())
        case("a line that is not JSON, without any of the words", [report(5, None)], calm, set())
        case("with words of another alert", [report(5, "connection refused")], calm, set())
        case("an excluded assistant's JSON line quotes a crash", [row(5, {"level": "info", "msg": "the log says panic: made up"}, "autopilot")], calm, set())
        case("a word before it in the row", [report(5, 'connection refused", "panic: ')], calm, {CRASHED})
        case("a marked row that only quotes the collector's text", [row(5, f'a line: {GONE}; it contains "panic: "', mark="not a JSON line")], calm, set())
        case("the alert's own query in a line of an assistant", [row(5, {"level": "info", "msg": where}, "autopilot"), row(5, "query: " + where, mark="not a JSON line")], calm, set())
        case("another program's crash", [row(5, "panic: made up", "web", "web")], calm, {PANIC})
        case("another program's lack of memory", [row(5, "fatal: out of memory", "web", "web")], calm, {OOM})
        case("the mark on another container's row", [report(5, "panic: ", service="web", container="web")], calm, {PANIC})
        case("an older collector: the text is stored without the mark", [row(5, "panic: made up")], calm, {PANIC})
        case("an older collector, an excluded assistant", [row(5, "panic: made up", "autopilot")], calm, set())

        print("== 3. restarts")
        gap = pod(restarts=(30,), away=(45, 20))
        first_is_one, three = pod(restarts=(8,), first=7), pod(restarts=(55, 32, 10))
        case("nothing at all", [], [], set())
        case("one restart, no crash report", [], pod(restarts=(10,)), {CRASHED})
        case("the crash report and the restart", [report(10, "panic: ")], pod(restarts=(10,)), {CRASHED})
        case("three within an hour", [], three, {CRASHED})
        case("58 minutes after it", [], pod(restarts=(58,)), {CRASHED})
        case("65 minutes after it", [], pod(restarts=(65,)), set())
        case("restarts of long ago", [], pod(before=7), set())
        case("one more after restarts of long ago", [], pod(before=7, restarts=(10,)), {CRASHED})
        case("the collector was away, one restart meanwhile", [], gap, {CRASHED})
        case("away for 3 hours until 2 minutes ago, one restart meanwhile", [], pod(restarts=(100,), away=(180, 2)), {CRASHED})
        case("the collector was away, no restart", [], pod(before=3, away=(180, 2)), set())
        case("a pod whose first reading is 1", [], first_is_one, {CRASHED})
        case("a new pod", [], pod(first=5), set())
        case("a rollout: another pod, no restart", [], pod(before=2, last=10) + pod("helper-2", first=10), set())
        case("the same name with a new uid, no restart", [], pod(before=2, last=10, uid="old") + pod(first=10, uid="new"), set())
        case("another container restarts", [], calm + pod("web-1", restarts=(10,), container="web"), set())
        case("a sidecar of the assistant restarts", [], calm + pod(restarts=(10,), container="proxy"), set())

        print("== 4. the reason of the last end")
        labelled = pod(before=1, reason=(20, "OOMKilled"))
        case("it appears, no restart", [], labelled, set())
        case("it appears with a restart", [], pod(restarts=(20,), reason=(20, "OOMKilled")), {CRASHED})

        print("== 5. the runbook")
        load([report(5, "panic: "), report(6, "panic: "), report(7, None), report(8, "out of memory", service="autopilot"), row(5, "panic: made up", "web", "web")], pod(before=2, restarts=(10, 20)) + pod("calm-1", before=4) + pod("web-1", restarts=(10,), container="web"))
        queries = re.findall(r"(SELECT .*? LIMIT 100) \.", runbook)
        check(len(queries) == 2, "it has two queries")
        got = [[json.loads(x) for x in da.ch(db.port, q + " FORMAT JSONEachRow").splitlines()] for q in queries]
        check([(r["pod"], int(r["restarts_before"]), int(r["restarts_now"])) for r in got[0]] == [("helper-1", 2, 4)], f"query 1 names the pod and its restarts ({got[0]})")
        check([(r["pod"], r["row"].split("contains ")[1], int(r["lines"])) for r in got[1]] == [("helper-1", '"panic: "', 2), ("autopilot-1", '"out of memory"', 1)], f"query 2 names the pods and the words ({got[1]})")

        print("== 6. counter-tests")

        def changed(old, new):
            if old not in where:
                raise SystemExit(f"FAIL the condition does not hold: {old}")
            return where.replace(old, new)
        before = "argMaxIf(Value, TimeUnix, TimeUnix <= now() - INTERVAL 3600 SECOND)"
        case("compared only inside the hour, a first reading of 1 is not seen", [], first_is_one, set(), where=changed(before, "min(Value)"))
        case("with a window of 15 minutes it is over between two restarts", [], pod(restarts=(40, 18)), set(), where=changed("INTERVAL 3600 SECOND", "INTERVAL 900 SECOND"))
        case("the same with the hour", [], pod(restarts=(40, 18)), {CRASHED})
        case("grouped by all attributes, the reason looks like a restart", [], labelled, {CRASHED}, where=changed("ResourceAttributes['k8s.namespace.name'], ResourceAttributes['k8s.pod.uid'], ResourceAttributes['k8s.container.name'] HAVING", "cityHash64(ResourceAttributes) HAVING"))
        case("without the restarts, a stop that writes nothing is not seen", [], pod(restarts=(10,)), set(), where=changed("'k8s.container.restarts'", "'made.up'"))
        case("without the container, another program's row counts here too", [report(5, "panic: ", service="web", container="web")], calm, {CRASHED, PANIC}, where=changed("ResourceAttributes['k8s.container.name'] = 'kagent' AND LogAttributes", "LogAttributes"))
        loose = where.replace(f" AND LogAttributes['{MARK}'] = 'not a JSON line'", "").replace(f"match(Body, '{pattern}')", "position(Body, 'panic: ') > 0").replace("hasAllTokens(lower(Body), ['text', 'not', 'stored', 'json']) AND ", "")
        case("without the mark and the anchored text, a quoted crash fires it", [row(5, {"level": "info", "msg": "the log says panic: made up"}, "autopilot")], calm, {CRASHED}, where=loose)
        case("without the anchor, a marked row that quotes the text fires it", [row(5, f'a line: {GONE}; it contains "panic: "', mark="not a JSON line")], calm, {CRASHED}, where=changed("match(Body, '^text", "match(Body, 'text"))
    print(f"{'FAILED' if da.FAILS else 'OK'}: {da.FAILS} failed check(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
