#!/usr/bin/env python3
"""sre-authn-certificates-not-issued and sre-authn-certificates-delayed: the rendered wheres, run in a ClickHouse over authn's line and its two counters.

authn (0.108.0) asks the cluster's signer for a client certificate at every sign-in. When one does not come in time it writes the line "certificate not issued
in time" (the text in the field "message", at most one line per 10 seconds and pod) and adds 1 to authn.certificate.wait.timed_out; authn.certificate.issued
counts the ones that came. Both counters are cumulative, have the attribute listener, start at 0 and are sent every 30 seconds. The rows are made up in that format, but for part 5.

1. Render. Off by default; the gate adds the two and nothing else; the texts fit HyperDX; the namespace is a value.
2. Which one fires where somebody waits in vain (the line, or the counter of the timeouts): nobody gets a certificate, or no counters at all = High; some pod does = Medium.
   No timeout, no line, an older authn = none. Never both. Pods whose rows have no namespace count as this platform's. The conditions of 0.1.137 (tests/fixtures) must fail three of these cases.
3. A pod that starts anew, a pod that is gone, another namespace, a count from long ago, a timeout that is too fresh, a line that quotes the text.
4. Minute by minute: the signer stops, and works again.
5. What a real authn 0.108.0 sent and wrote while the signer was stopped (tests/fixtures/authn-certificate-rows.json), and two pods whose names are missing.
6. The runbooks' query. 7. Counter-tests: one part of a where changed must give the other answer.

Run: python3 tests/authn-certificate-alerts-docker.py [repo-root]     Needs docker and helm. Exit 0 = every expectation held.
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
import hyperdx_lines  # noqa: E402
import line_source  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

NONE, SOME = "sre-authn-certificates-not-issued", "sre-authn-certificates-delayed"
GATE = ["--set", "defaultAlerts.gates.authnCertificateTimeouts=true"]
TEXT = "certificate not issued in time"
DAY = 1440


def pod(name="authn-1", issued=(), late=(), since=DAY, until=0, ns=da.NS, before=100, step=0.5):
    """One pod's readings of both counters, one per 30 seconds. issued and late: minutes ago at which one more was counted; since and until: when the
    process started and stopped, in minutes ago. A process older than 30 minutes has counted `before` already."""
    out, start = [], before if since > 30 else 0
    age = until + 0.25
    while age < min(since, 40):
        for metric, times in (("authn.certificate.issued", issued), ("authn.certificate.wait.timed_out", late)):
            for listener in ("public", "internal"):
                value = start + (sum(1 for m in times if m >= age) if listener == "public" else 0)
                out.append((name, ns, metric, listener, value, age, since))
        age += step
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check = da.check
    off = da.render(root)
    check(NONE not in off and SOME not in off, "both are off by default")
    on = da.render(root, *GATE)
    check(set(on) - set(off) == {NONE, SOME} and not set(off) - set(on), "the gate adds the two and nothing else")
    for n, severity in ((NONE, "High"), (SOME, "Medium")):
        a = on[n]
        check((a["severity"], a["threshold"], a["thresholdType"], a["interval"]) == (severity, 1, "above", "5m"), f"{n}: {severity}, above 1, every 5 minutes")
        check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "ratio")), f"{n}: a log alert, so it opens an incident")
        check(len(a["runbook"]) <= 3072 and len(a["description"]) + 2 + len(a["runbook"]) <= 4096 and "{{" not in a["description"] + a["runbook"] + a["where"], f"{n}: texts HyperDX takes")
        check("it is silent" in a["description"] and "OK is not proof" in a["description"], f"{n}: the description says when it is silent and that OK is not proof")
        check("%AUTHN" not in a["where"] and f"IN ('{da.NS}', '')" in a["where"], f"{n}: reads the release's namespace when none is set")
    other = da.render(root, *GATE, "--set", "defaultAlerts.authn.namespace=sign-in")
    check(all("IN ('sign-in', '')" in other[n]["where"] and f"'{da.NS}'" not in other[n]["where"] for n in (NONE, SOME)), "defaultAlerts.authn.namespace is the namespace both read")

    with da.DB(root) as db:
        def load(readings, lines):
            """Both tables with one clock reading. A silence must not come from rows that were not stored."""
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_sum")
            t = time.time_ns()
            at = lambda age: f"fromUnixTimestamp64Nano({t - int(age * 60 * 10**9)})"  # noqa: E731
            if readings:
                da.ch(db.port, "INSERT INTO otel_metrics_sum (ResourceAttributes, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('service.name', 'authn', 'k8s.namespace.name', '{ns}', 'k8s.pod.name', '{name}'), 'authn', map('listener', '{listener}'), {at(since)}, {at(age)}, '{metric}', {value})"
                    for name, ns, metric, listener, value, age, since in readings))
            stored = int(da.ch(db.port, "SELECT count() FROM otel_metrics_sum"))
            if stored != len(readings):
                raise SystemExit(f"FAIL {len(readings)} readings were sent and {stored} are stored")
            now = dt.datetime.fromtimestamp(t / 10**9, dt.timezone.utc).replace(tzinfo=None)
            rows = [da.log_row(now - dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")]
            for age, body, service, ns, name in lines:
                r = da.log_row(now - dt.timedelta(minutes=age), body, service)
                r["ResourceAttributes"].update({"k8s.namespace.name": ns, "k8s.pod.name": name})
                rows.append(r)
            db.load(rows)

        def line(age, name="authn-1", ns=da.NS, issued=0, count=1, waited=40, service="authn"):
            return (age, json.dumps({"level": "warn", "service": service, "cause": "SignerTimeout", "waited_seconds": waited, "count": count, "issued_last_minute": issued,
                                     "time": 1798300800, "message": TEXT}, separators=(",", ":")), service, ns, name)

        def state(where=None):
            w = where or {}
            return tuple(db.count(w.get(n, on[n]["where"])) >= 1 for n in (NONE, SOME))

        def case(label, readings, lines, want, where=None):
            load(readings, lines)
            got = state(where)
            if where is None:
                check(got != (True, True), f"{label}: never both")
            check(got == want, f"{label}: High {'on' if want[0] else 'off'}, Medium {'on' if want[1] else 'off'} (got {got})")

        high, medium, quiet = (True, False), (False, True), (False, False)
        dead = pod(late=[3, 4])
        rush = pod(issued=[1, 2, 3, 5, 8], late=[3, 4])
        two = pod(late=[3, 4]) + pod("authn-2", issued=[2, 6])
        fresh = pod("authn-1", late=[3], since=6)
        case("one pod, timeouts, no certificate", dead, [line(3), line(4)], high)
        case("two pods, timeouts in both, no certificate", dead + pod("authn-2", late=[5]), [line(3), line(4), line(5, "authn-2")], high)
        case("one pod has 0, the other one gets certificates", two, [line(3), line(4)], medium)
        case("a rush: the same pod gets some and misses some", rush, [line(3, issued=3), line(4, issued=2)], medium)
        case("a line that reports what was held back, count 7", pod(issued=[2], late=[3] * 7), [line(3, count=7, issued=1)], medium)
        case("certificates and no timeout", pod(issued=[1, 2, 3, 4]), [], quiet)
        case("nobody signs in", pod(), [], quiet)
        case("no counters, lines", [], [line(3), line(4)], high)
        case("an older authn: no counters, no line", [], [], quiet)
        case("counters that count from 0 in a pod that started 6 minutes ago", fresh, [line(3)], high)
        case("a pod that started 6 minutes ago got its first certificate", pod(late=[3], since=DAY) + pod("authn-2", issued=[4], since=6), [line(3)], medium)
        case("the pod with the certificates is gone for 5 minutes", dead + pod("authn-old", issued=[7], until=5), [line(3)], medium)
        case("a pod that is gone for 12 minutes had certificates", dead + pod("authn-old", issued=[14], until=12), [line(3)], high)
        case("only another namespace's authn gets certificates", dead + pod("authn-x", issued=[1, 2, 3], ns="tenant-a"), [line(3)], high)
        case("only another namespace's authn waits", pod(issued=[2]) + pod("authn-x", late=[3], ns="tenant-a"), [line(3, "authn-x", "tenant-a")], quiet)
        case("timeouts of 10 minutes ago", pod(late=[10, 11]), [line(10), line(11)], quiet)
        case("a timeout of 30 seconds ago is looked at later", pod(late=[0.5]), [line(0.5)], quiet)
        case("an old count, nothing new", pod(before=5000), [], quiet)
        case("the last certificate 8 minutes ago", pod(issued=[8], late=[3]), [line(3)], medium)
        case("the last certificate 11 minutes ago", pod(issued=[11], late=[3]), [line(3)], high)
        quote = [(m, hyperdx_lines.received(on[SOME]["where"]), "krateo-clickstack", da.NS, "hdx-1") for m in (2, 4, 6)] + [(3, f"The line {TEXT} was found", "autopilot", da.NS, "ap-1"),
                 (4, json.dumps({"level": "info", "service": "autopilot", "message": "seen: " + line(4)[1]}), "autopilot", da.NS, "ap-1")]
        case("lines that quote the text", [], quote, quiet)
        case("another program's line with the same text", [], [line(3, service="other")], quiet)

        # rows without a namespace, and platforms whose metrics are missing (0.1.138)
        nameless = pod("", late=[3, 4], ns="")
        idle, rush_lines = pod("authn-2"), [line(3), line(4, "authn-2")]
        case("a pod without names waits, a named one gets certificates", nameless + pod("authn-2", issued=[2, 6]), [line(3), line(4)], medium)
        case("a named pod waits, one without names gets certificates", dead + pod("", issued=[2, 6], ns=""), [line(3), line(4)], medium)
        case("a pod without names waits in vain, an idle named one beside it", nameless, [], high)
        case("the same with the idle one", nameless + idle, [line(3)], high)
        case("an ordinary rush, metrics there", pod(issued=[1, 2, 5], late=[3]) + pod("authn-2", issued=[2], late=[4]), rush_lines, medium)
        case("an ordinary rush, no metrics", [], rush_lines, high)
        case("nobody waits, no metrics", [], [], quiet)
        case("nobody waits, rows without names", pod("", issued=[2, 3], ns=""), [], quiet)
        case("no pod has names, no certificate", nameless + pod("", late=[5], ns="", since=DAY - 5), [line(3)], high)
        case("no pod has names, certificates come", nameless + pod("", issued=[2, 6], ns="", since=DAY - 5), [line(3)], medium)
        case("the counter alone, no line, a named pod", dead, [], high)
        case("the counter alone, no line, a named pod, certificates come", two, [], medium)
        case("the counter alone, no line, no names, certificates come", nameless + pod("", issued=[2, 6], ns="", since=DAY - 5), [], medium)
        case("a line without a namespace", [], [line(3, ns="")], high)
        fixture = json.loads((HERE / "fixtures" / "authn-certificate-wheres-0.1.137.json").read_text())
        before = {}
        for n, w in fixture.items():
            for token, sql in line_source.tokens(root).items():
                w = w.replace(token, sql)
            before[n] = w.replace("%AUTHN_NAMESPACE%", da.NS)
        check(set(before) == {NONE, SOME} and not any(re.search(r"%[A-Z_]+%", w) for w in before.values()), "the conditions of 0.1.137 are complete")
        case("0.1.137's conditions: no metrics at all gives the Medium one", [], [line(3), line(4)], medium, before)
        case("0.1.137's conditions: the pod without names and the idle one give nothing", nameless + idle, [], quiet, before)
        case("0.1.137's conditions: with the line as well, still not the High one", nameless + idle, [line(3)], quiet, before)
        case("0.1.137's conditions: a rush without metrics gives the Medium one", [], rush_lines, medium, before)

        # the signer stops m minutes ago; two people a minute try to sign in, before that they got their certificates
        seen = []
        for m in range(0, 16):
            minutes = [x + 0.6 for x in range(0, 30)]
            load(pod(issued=[x for x in minutes if x > m], late=[x for x in minutes if x <= m]), [line(x) for x in minutes if x <= m])
            s = state()
            check(s != (True, True), f"stopped {m} minutes ago: never both")
            seen.append("H" if s[0] else "M" if s[1] else "-")
        shown = "".join(seen)
        check(re.fullmatch(r"-{2,3}M+H+", shown) is not None and shown.index("H") <= 10, f"the signer stops: Medium first, High after at most 10 minutes, and it stays ({shown})")
        seen = []
        for m in range(0, 16):
            minutes = [x + 0.6 for x in range(0, 30)]
            load(pod(issued=[x for x in minutes if x <= m], late=[x for x in minutes if x > m]), [line(x) for x in minutes if x > m])
            s = state()
            check(s != (True, True), f"works again for {m} minutes: never both")
            seen.append("H" if s[0] else "M" if s[1] else "-")
        shown = "".join(seen)
        check(re.fullmatch(r"H{1,2}M+-+", shown) is not None and shown.index("-") <= 9, f"the signer works again: High ends at once, Medium within 9 minutes ({shown})")

        # authn sends neither its pod nor its namespace: the node's collector adds them. Two pods whose names are missing differ in the start of their counters only.
        case("two pods without names: one gets none, the other one gets certificates", pod("", late=[3, 4]) + pod("", issued=[2, 6], before=10, since=DAY - 5), [line(3, ""), line(4, "")], medium)
        case("control: with one start for both they are one series, and the certificates are not seen", pod("", late=[3, 4]) + pod("", issued=[2, 6], before=10), [line(3, ""), line(4, "")], high)

        # what authn 0.108.0 really sent and wrote; the signer was stopped from 02:23:49 to 02:25:48. `clock` is the moment of looking, `last` the end of what is loaded.
        real = json.loads((HERE / "fixtures" / "authn-certificate-rows.json").read_text())
        at = lambda clock: 1798336800 * 10**9 + sum(int(x) * y for x, y in zip(clock.split(":"), (3600, 60, 1))) * 10**9 - 2 * 3600 * 10**9  # noqa: E731 - 1798336800 is 02:00:00 of that day

        def replay(label, clock, want, first="02:00:00", last="02:59:59", older=0):
            """`older`: the counters started that many minutes earlier than they really did."""
            now, a, z = at(clock), at(first), at(last)
            case(f"real rows, {label}", [("", da.NS, metric, listener, value, (now - t) / 6e10, (now - start) / 6e10 + older) for start, t, metric, listener, value in real["readings"] if a <= t <= min(z, now)],
                 [((now - t) / 6e10, body, "authn", da.NS, name) for t, name, body in real["lines"] if a <= t <= min(z, now)], want)
        check(len(real["readings"]) == 104 and len(real["lines"]) == 9 and len({x[0] for x in real["readings"] if x[2] == "authn.certificate.issued"}) == 2, "the real rows: 104 readings of two pods, 9 lines")
        replay("three sign-ins, the signer works", "02:23:48", quiet)
        replay("the signer stopped for a minute, nothing has timed out long enough ago", "02:24:50", quiet)
        replay("six timeouts, and three certificates a few minutes before", "02:26:30", medium)
        replay("the same, had the three certificates been issued long before", "02:27:00", high, first="02:23:30", last="02:25:59", older=30)
        replay("two minutes after the signer is back", "02:27:50", medium)

        # the runbooks' query, as somebody pastes it
        load(two, [line(3, count=2, waited=41), line(3, "authn-2", issued=5), line(70)])
        for n in (NONE, SOME):
            m = re.search(r"(SELECT .*? LIMIT 100) \.", on[n]["runbook"])
            check(m is not None, f"{n}: the runbook holds a query")
            if m:
                got = [json.loads(x) for x in da.ch(db.port, m[1].replace("<the authn namespace>", da.NS) + " FORMAT JSONEachRow").strip().split("\n") if x]
                check(sorted((r["pod"], int(r["timeouts"]), int(r["longest_wait"]), int(r["issued_last_minute"])) for r in got) == [("authn-1", 2, 41, 0), ("authn-2", 1, 40, 5)],
                      f"{n}: the runbook's query shows each pod of the last hour ({got})")

        # counter-tests: one part changed, the other answer
        def swapped(n, a, b):
            if a not in on[n]["where"]:
                raise SystemExit(f"FAIL the where of {n} does not hold: {a}")
            return {n: on[n]["where"].replace(a, b)}
        reads = [(3, line(3)[1], "authn", da.NS, "authn-1")]
        case("counter-test: with the count since the start as the rise the High one never fires", dead, reads, quiet, swapped(NONE, "maxIf(Value, TimeUnix <= now() - INTERVAL 540 SECOND)", "0"))
        ours = f"IN ('{da.NS}', '')"
        case("counter-test: with named rows only, a pod without names that gets certificates is not seen", pod("", issued=[2, 6], ns="") + dead, reads, (True, True), swapped(NONE, ours, f"= '{da.NS}'"))
        case("counter-test: without the counter, a platform whose line does not arrive is quiet", dead, [], quiet, swapped(NONE, "'authn.certificate.wait.timed_out'", "'made.up'"))
        case("counter-test: read from msg, authn's line is not seen", [], reads, quiet, swapped(NONE, "JSONExtractString(Body, 'message')", "JSONExtractString(Body, 'msg')"))
        case("counter-test: a pod that started 6 minutes ago must count from 0", pod("authn-1", late=[5.9], since=6), [], quiet,
             swapped(NONE, "if(StartTimeUnix > now() - INTERVAL 450 SECOND, 0, ", "if(StartTimeUnix > now() - INTERVAL 1 SECOND, 0, "))
        case("counter-test: the namespace decides whose certificates count", dead + pod("authn-x", issued=[1, 2, 3], ns="tenant-a"), reads, quiet, swapped(NONE, f"ResourceAttributes['k8s.namespace.name'] {ours}", "1"))
    print(f"{'FAILED' if da.FAILS else 'OK'}: {da.FAILS} failed check(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
