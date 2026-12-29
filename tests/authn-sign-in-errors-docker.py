#!/usr/bin/env python3
"""sre-authn-sign-in-errors: the rendered where, run in a ClickHouse over authn's request counter.

authn counts its answers in http.server.request.count, cumulative, sent every 30 seconds, per address (http.route), method and status. A status has a series from its
first answer on. The rows are made up in that format (authn 0.110.0, go/authn/internal/telemetry/metrics_middleware.go).

1. Render. On by default, Medium; the texts fit HyperDX; the namespace is a value.
2. The rule: at least 5 answers with 500 and no 200 on one sign-in address in 15 minutes, all pods together.
3. Readings that must not count: a pod seen for the first time with an old counter, errors of long ago, another namespace, an older authn, no metrics.
4. The runbook's query. 5. Counter-tests: one part of the where changed must give the other answer.

Run: python3 tests/authn-sign-in-errors-docker.py [repo-root]     Needs docker and helm. Exit 0 = every expectation held.
"""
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

NAME, DAY = "sre-authn-sign-in-errors", 1440
OIDC = "/oidc/login"


def pod(answers=(), name="authn-1", since=DAY, first=60, ns=da.NS, version="0.110.0", before=None):
    """One pod's readings, one per 30 seconds. answers: (address, status, minutes ago, how many). since: when the process started, in minutes ago; first: its first stored
    reading. before: {(address, status): answers counted before anything here}. /health is asked all the time, so the pod itself is always seen."""
    before, out = before or {}, []
    series = {(a, s) for a, s, _, _ in answers} | set(before) | {("/health", 200)}
    age = 0.25
    while age < min(since, first):
        for a, s in sorted(series):
            n = before.get((a, s), 0) + sum(k for x, y, m, k in answers if (x, y) == (a, s) and m >= age)
            if a == "/health":
                n = int((min(since, 5000) - age) * 6) + 1
            if n:      # no series before the first answer with that status
                out.append((name, ns, version, a, s, n, age, since))
        age += 0.5
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    check = da.check
    on = da.render(root)
    check(NAME in on, "it renders by default")
    a = on[NAME]
    check((a["severity"], a["threshold"], a["thresholdType"], a["interval"]) == ("Medium", 1, "above", "5m"), "Medium, above 1, every 5 minutes")
    check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "ratio")), "a log alert, so it opens an incident")
    check(len(a["runbook"]) <= 3072 and len(a["description"]) + 2 + len(a["runbook"]) <= 4096 and "{{" not in a["description"] + a["runbook"] + a["where"], "texts HyperDX takes")
    check("it is silent" in a["description"] and "OK is not proof" in a["description"], "the description says when it is silent and that OK is not proof")
    check("%AUTHN" not in a["where"] and f"IN ('{da.NS}', '')" in a["where"], "reads the release's namespace when none is set")
    check("IN ('sign-in', '')" in da.render(root, "--set", "defaultAlerts.authn.namespace=sign-in")[NAME]["where"], "defaultAlerts.authn.namespace is the namespace it reads")

    with da.DB(root) as db:
        def load(readings):
            da.ch(db.port, "TRUNCATE TABLE otel_metrics_sum")
            t = time.time_ns()
            at = lambda age: f"fromUnixTimestamp64Nano({t - int(age * 60 * 10**9)})"  # noqa: E731
            for i in range(0, len(readings), 500):
                da.ch(db.port, "INSERT INTO otel_metrics_sum (ResourceAttributes, ScopeName, ServiceName, Attributes, StartTimeUnix, TimeUnix, MetricName, Value) VALUES " + ",".join(
                    f"(map('service.name', 'authn', 'service.version', '{version}', 'k8s.namespace.name', '{ns}', 'k8s.pod.name', '{name}'), 'github.com/krateo-platformops/authn', 'authn', "
                    f"map('http.route', '{route}', 'http.request.method', 'POST', 'http.response.status_code', '{status}'), {at(since)}, {at(age)}, 'http.server.request.count', {value})"
                    for name, ns, version, route, status, value, age, since in readings[i:i + 500]))
            stored = int(da.ch(db.port, "SELECT count() FROM otel_metrics_sum"))
            if stored != len(readings):
                raise SystemExit(f"FAIL {len(readings)} readings were sent and {stored} are stored")
            db.load([da.log_row(da.dt.datetime.now(da.dt.timezone.utc).replace(tzinfo=None) - da.dt.timedelta(seconds=30), {"msg": "an ordinary line"}, "any")])

        def case(label, readings, want, where=None):
            load(readings)
            got = db.count(where or a["where"]) >= 1
            check(got == want, f"{label}: {'on' if want else 'off'} (got {'on' if got else 'off'})")

        five = [(OIDC, 500, m, 1) for m in (2, 4, 6, 8, 10)]
        case("five answers with 500, none with 200", pod(five), True)
        case("four", pod(five[:4]), False)
        case("five, and one sign-in that worked", pod(five + [(OIDC, 200, 5, 1)]), False)
        case("five, and sign-ins that worked at another address", pod(five + [("/basic/login", 200, 5, 3)]), True)
        case("two and three at two addresses", pod(five[:2] + [("/basic/login", 500, 3, 3)]), False)
        case("two pods, three and two", pod(five[:3]) + pod(five[3:], "authn-2"), True)
        case("one pod fails, a sign-in works at the other one", pod(five) + pod([(OIDC, 200, 5, 1)], "authn-2"), False)
        case("all five at once, the series begins with 5", pod([(OIDC, 500, 3, 5)]), True)
        for address in ("/basic/login", "/ldap/login", "/oauth/login", "/oidc/stepup", "/serviceaccount/login", "/delegate", "/delegate/token", "/exchange", "/pam/exchange", "/token"):
            case(f"five at {address}", pod([(address, 500, 3, 5)]), True)
        for address in ("/usernames/check", "/strategies", ""):
            case(f"five at {address or 'no address'}, which is no sign-in", pod([(address, 500, 3, 5)]), False)
        for status in (401, 403, 499, 503):
            case(f"twenty answers with {status}", pod([(OIDC, status, 3, 20)]), False)

        case("no metrics at all", [], False)
        case("nobody signs in", pod(), False)
        case("errors of 20 minutes ago", pod([(OIDC, 500, 20, 9)]), False)
        case("a sign-in that worked 20 minutes ago does not cover the errors now", pod(five + [(OIDC, 200, 20, 9)]), True)
        case("an old count, nothing new", pod(before={(OIDC, 500): 5000}), False)
        case("an old count and four new ones", pod(five[:4], before={(OIDC, 500): 5000}), False)
        case("an old count and five new ones", pod(five, before={(OIDC, 500): 5000}), True)
        case("a pod that started 9 minutes ago", pod(five[:4] + [(OIDC, 500, 3, 1)], since=9.5), True)
        case("an old pod read for the first time 5 minutes ago, with an old count", pod(before={(OIDC, 500): 50}, first=5), False)
        case("the same, and five new ones", pod([(OIDC, 500, 2, 5)], before={(OIDC, 500): 50}, first=5), True)
        # after a gap in the metrics: the process is old, its first reading lies in the window, and what appears later is new
        gap = pod([(OIDC, 500, m, 1) for m in (4, 3.5, 3, 2.5, 1.5)] + [(OIDC, 200, 2, 1)], before={(OIDC, 500): 50}, first=5)
        case("after a gap: five new errors, and the first sign-in that worked", gap, False)
        case("after a gap: five new errors", pod([(OIDC, 500, m, 1) for m in (4, 3.5, 3, 2.5, 1.5)], before={(OIDC, 500): 50}, first=5), True)
        case("after a gap: the first five errors at once", pod([(OIDC, 500, 2, 5)], first=5), True)
        case("two pods without names, the second one old and read for the first time", pod((), "", ns="") + pod((), "", since=DAY - 5, first=5, ns="", before={(OIDC, 500): 50}), False)
        case("another namespace's authn", pod(five, ns="tenant-a"), False)
        case("a sign-in that worked in another namespace's authn does not cover it", pod(five) + pod([(OIDC, 200, 5, 3)], "authn-x", ns="tenant-a"), True)
        case("rows without names", pod(five, "", ns=""), True)
        for version, want in (("0.109.0", False), ("0.99.3", False), ("", False), ("dev", False), ("0.110.0-rc.1", True), ("0.115.2", True), ("1.0.0", True)):
            case(f"authn {version or 'without a version'}", pod(five, version=version), want)

        load(pod(five + [("/basic/login", 200, 5, 3)], before={(OIDC, 500): 2, ("/basic/login", 200): 7}) + pod([(OIDC, 401, 3, 4)], "authn-2"))
        q = re.search(r"(SELECT .*? LIMIT 100) \.", a["runbook"])
        got = [json.loads(x) for x in da.ch(db.port, q[1].replace("<the authn namespace>", da.NS) + " FORMAT JSONEachRow").strip().split("\n") if x] if q else []
        got = [(r["address"], r["status"], r["pod"], int(r["rise_at_least"]), int(r["since_start"])) for r in got if r["address"] != "/health"]
        check(got == [("/basic/login", "200", "authn-1", 3, 10), (OIDC, "500", "authn-1", 5, 7)], f"the runbook's query shows address, status and pod ({got})")

        def swapped(x, y):
            if x not in a["where"]:
                raise SystemExit(f"FAIL the where does not hold: {x}")
            return a["where"].replace(x, y)
        case("counter-test: without the comparison a sign-in that worked does not matter", pod(five + [(OIDC, 200, 5, 1)]), True, swapped(" AND sumIf(rise, status = '200') = 0", ""))
        case("counter-test: without the version an older authn fires it", pod(five, version="0.109.0"), True, swapped("toUInt32(110)", "toUInt32(0)"))
        case("counter-test: with the window as the limit, the first sign-in that worked after a gap is not seen", gap, True, swapped("first_seen > known_since", "known_since <= now() - INTERVAL 900 SECOND"))
        case("counter-test: counted from 0 always, an old count fires it", pod(before={(OIDC, 500): 50}, first=5), True, swapped("0, lowest)", "0, 0)"))
        case("counter-test: counted from the first reading always, five at once are not seen", pod([(OIDC, 500, 3, 5)]), False, swapped("INTERVAL 900 SECOND, 0, lowest)", "INTERVAL 900 SECOND, lowest, lowest)"))
    print(f"{'FAILED' if da.FAILS else 'OK'}: {da.FAILS} failed check(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
