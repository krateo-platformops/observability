#!/usr/bin/env python3
"""sre-authn-not-running and sre-authn-signing-key-changed: the rendered wheres, run in a ClickHouse over authn's line "authn is running".

authn (zerolog) writes one JSON line per pod when it is ready and then once an hour, the text in the field "message", with keyThumbprint, kid, version and
uptimeSeconds. Both alerts are off by default (defaultAlerts.gates.authnRunningLine) and read one namespace (defaultAlerts.authn.namespace, empty = the
release's). Each where is rendered by helm and run as HyperDX runs it: SELECT count() FROM otel_logs WHERE (<where>) AND the last 15 minutes. The table is
the chart's otel_logs from tests/fixtures/otel_logs.sql without its TTL; every case has other container lines of the namespace, one per five minutes.

Not running: quiet while any pod writes, over a replaced pod, one missing line, a new installation, a stopped log collection; red after 130 minutes without a
line, also when only another namespace's authn writes, or a line that quotes the sentence. Key changed: red on a new thumbprint with the same kid, on a change
back to the former key, on a second key in the first day, and on two keys that stay; quiet on a rolling update without a key change, the first lines of a
platform, another namespace's key, and a day after a change. Counter-tests: one part of a where changed must give the other answer.

Run: python3 tests/authn-alerts-docker.py [repo-root]     Needs docker and helm. Exit 0 = every expectation held.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import hyperdx_lines  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

RUN, KEY = "sre-authn-not-running", "sre-authn-signing-key-changed"
GATE = ["--set", "defaultAlerts.gates.authnRunningLine=true"]
A, B = "A" * 43, "B" * 43
HOUR = 60


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    off = da.render(root)
    da.check(RUN not in off and KEY not in off, "both are off by default")
    on = da.render(root, *GATE)
    da.check(set(on) - set(off) == {RUN, KEY} and not set(off) - set(on), "the gate adds the two and nothing else")
    for n in (RUN, KEY):
        a = on[n]
        da.check((a["severity"], a["threshold"], a["thresholdType"], a["interval"]) == ("High", 1, "above", "15m"), f"{n}: High, above 1, every 15 minutes")
        da.check(len(a["runbook"]) <= 3072 and len(a["description"]) + 2 + len(a["runbook"]) <= 4096 and "{{" not in a["description"] + a["runbook"] + a["where"], f"{n}: texts HyperDX takes")
        da.check("%AUTHN" not in a["where"] and f"= '{da.NS}'" in a["where"], f"{n}: reads the release's namespace when none is set")
    da.check(on[KEY].get("maintenancePolicy") == "Ignore" and "maintenancePolicy" not in on[RUN] or on[RUN].get("maintenancePolicy") == "Suppress", "a maintenance window holds back the first, never the second")
    other = da.render(root, *GATE, "--set", "defaultAlerts.authn.namespace=sign-in")
    da.check(all("= 'sign-in'" in other[n]["where"] and f"'{da.NS}'" not in other[n]["where"] for n in (RUN, KEY)), "defaultAlerts.authn.namespace is the namespace both read")
    run, key = on[RUN]["where"], on[KEY]["where"]
    now = dt.datetime.now(dt.timezone.utc)

    def row(minutes, body, service="authn", ns=da.NS, pod="authn-1"):
        r = da.log_row(now - dt.timedelta(minutes=minutes), body, service)
        r["ResourceAttributes"].update({"k8s.namespace.name": ns, "k8s.pod.name": pod})
        return r

    def line(minutes, k=A, kid="key-1", **kw):
        return row(minutes, json.dumps({"level": "info", "service": "authn", "version": "1.2.3", "kid": kid, "keyThumbprint": k, "uptimeSeconds": 3600,
                                        "time": int(now.timestamp()) - int(minutes * 60), "message": "authn is running"}, separators=(",", ":")), **kw)

    def hourly(newest, oldest, k=A, **kw):
        out, m = [], newest
        while m <= oldest:
            out.append(line(m, k, **kw))
            m += HOUR
        return out

    def others(oldest=180, newest=1, ns=da.NS):
        return [row(m, {"level": "info", "msg": "listening"}, "svc", ns, "svc-1") for m in range(newest, oldest, 5)]

    with da.DB(root) as db:
        ddl = re.sub(r"\nTTL [^\n]*", "", db.ddl)
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, ddl)

        def red(where, rows):
            db.load(rows)
            return db.count(where) >= 1

        quote = [row(m, hyperdx_lines.received(run), "krateo-clickstack", pod="hdx-1") for m in (1, 16, 31)] + [row(5, "The line authn is running was not found", "autopilot", pod="ap-1")]
        for what, rows, want in (
            ("a line 10 minutes ago", others() + hourly(10, 170), False),
            ("one hourly line missing (the newest is 119 minutes old)", others() + [line(119)], False),
            ("the newest line is 135 minutes old", others() + [line(135)], True),
            ("no line at all, the installation is older than 130 minutes", others(), True),
            ("a replaced pod is silent, the new one writes", others() + hourly(140, 600, pod="authn-1") + [line(20, pod="authn-2")], False),
            ("one of two pods writes", others() + hourly(140, 600, pod="authn-1") + hourly(30, 600, pod="authn-2"), False),
            ("only another namespace's authn writes", others() + hourly(10, 170, ns="tenant-a"), True),
            ("lines that quote the sentence, no line of authn", others() + quote, True),
            ("another program's line with the same text", others() + [row(5, {"service": "x", "message": "authn is running"}, "x")], True),
            ("a new installation, 60 minutes of logs, authn not there yet", others(60), False),
            ("no container log of the namespace at all", [], False),
            ("the log collection was away for an hour and is back", others(180, 75) + others(15), False),
            ("other namespaces' logs arrive, this one's do not", others(ns="tenant-a"), False),
        ):
            da.check(red(run, rows) == want, f"{RUN}: {what}: {'red' if want else 'off'}")
        day = 24 * HOUR
        for what, rows, want in (
            ("one key for six days", hourly(10, 6 * day), False),
            ("a rolling update without a key change", hourly(70, 6 * day) + hourly(5, 60, pod="authn-2"), False),
            ("the first lines of a platform, two pods", hourly(5, 300) + hourly(20, 300, pod="authn-2"), False),
            ("no line at all", others(), False),
            ("a new thumbprint, the same kid, 2 hours ago", hourly(125, 6 * day) + hourly(5, 120, B, pod="authn-2"), True),
            ("a new thumbprint and a new kid, 20 hours ago", hourly(20 * HOUR + 5, 6 * day) + hourly(5, 20 * HOUR, B, kid="key-2"), True),
            ("a change 26 hours ago, every pod agrees", hourly(26 * HOUR + 5, 6 * day) + hourly(5, 26 * HOUR, B), False),
            ("back to the former key 2 hours ago, after two days of another", hourly(50 * HOUR, 6 * day) + hourly(125, 49 * HOUR, B) + hourly(5, 120), True),
            ("another key in the first day of a platform", hourly(125, 300) + hourly(5, 120, B, pod="authn-2"), True),
            ("two pods with two keys for three days", hourly(10, 3 * day) + hourly(30, 3 * day, B, pod="authn-2"), True),
            ("another namespace has another key", hourly(10, 6 * day) + hourly(20, 100, B, ns="tenant-a"), False),
            ("lines without the field", hourly(10, 6 * day) + hourly(20, 100, ""), False),
            ("a text that quotes a line with another key", hourly(10, 6 * day) + [row(5, {"message": "seen: " + line(5, B)["Body"]}, "autopilot", pod="ap-1")], False),
        ):
            da.check(red(key, rows) == want, f"{KEY}: {what}: {'red' if want else 'off'}")

        # counter-tests: one part changed, the other answer
        def swapped(where, a, b):
            if a not in where:
                raise SystemExit(f"FAIL the where does not hold: {a}")
            return where.replace(a, b)
        kid = swapped(key, "JSONExtractString(Body, 'keyThumbprint')", "JSONExtractString(Body, 'kid')")
        da.check(not red(kid, hourly(125, 6 * day) + hourly(5, 120, B, pod="authn-2")), "counter-test: comparing kid does not see a new key with the same kid")
        da.check(red(swapped(run, ">= 12", ">= 0"), others(60)), "counter-test: without the pieces of ten minutes a new installation is red")
        da.check(not red(swapped(run, f"'{da.NS}'", "'tenant-a'"), others(ns="tenant-a") + hourly(10, 170, ns="tenant-a")), "counter-test: the namespace decides whose line counts")
        da.check(red(swapped(run, "'message'", "'msg'"), others() + hourly(10, 170)), "counter-test: read from msg, authn's line is not seen")
        both = hourly(10, 3 * day) + hourly(30, 3 * day, B, pod="authn-2")
        da.check(not red(swapped(key, "Timestamp < now() - INTERVAL 65 MINUTE) >= 2", "Timestamp < now() - INTERVAL 65 MINUTE) >= 3"), both), "counter-test: only the second half sees two keys that stay")

        # the runbooks' queries, as somebody pastes them
        for n, rows, want in ((RUN, others() + hourly(140, 600), ["authn-1", "1.2.3"]), (KEY, hourly(125, 6 * day) + hourly(5, 120, B, pod="authn-2"), [A, B, "authn-2"])):
            m = re.search(r"(SELECT .*? DESC) \.", on[n]["runbook"])
            da.check(m is not None, f"{n}: the runbook holds a query")
            if m:
                db.load(rows)
                out = da.ch(db.port, m[1].replace("<the authn namespace>", da.NS))
                da.check(all(w in out for w in want), f"{n}: the runbook's query shows {len(want)} expected values ({out.strip()[:200]!r})")
    print(f"{'FAILED' if da.FAILS else 'OK'}: {da.FAILS} failed check(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
