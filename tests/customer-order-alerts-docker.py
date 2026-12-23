#!/usr/bin/env python3
"""Alerts that an ordinary customer order set off (0.1.117), and the certificate probe's alerts.

A. sre-volume-attach-failure. The old rule counted FailedMount / FailedAttachVolume event UPDATES, at least 4 in 15 minutes. A pod that
   mounts a certificate Secret that does not exist yet retries at once; the kubelet patches the SAME event for each retry (client-go
   tools/record: count + 1, firstTimestamp kept, also when the event expired and is created again), so a normal start gave 5 rows within
   seconds. The new rule counts a row when lastTimestamp - firstTimestamp >= 600 s and the event was updated in the 6 minutes before the row.
   Cases (each is its own table state, dated from now()): a normal start (the old rule fires, the new does not), a heal after 60 s, a pod that
   waits for ever (silent at 9 minutes, fires from 10, stays on at 30 and 60 minutes), an event that expired and was created again with its
   first timestamp, a heal after 12 minutes (still on for the window, then off), a collector restart that sends an old healed event again, a
   DELETED row, the events.k8s.io shape (eventTime, series.lastObservedTime), a combined event of client-go's aggregator (its span starts at the
   combining), the incident-check namespace, and other reasons.

C. The certificate probe (charts/krateo-certificate-probe): sre-certificate-expires-soon (14 days), -expires-very-soon (3 days),
   -wrong-name-or-chain, -not-served (the last two runs of an address both failed) and -probe-not-running (the last run failed, or none in 13 hours,
   only where it has run in the last 6 days, or where defaultAlerts.certificateProbe.expected is true). The state is the latest line per address.
   Each has a case that fires, a case that does not, and the way back to OK (a newer good line).

B, sre-gateway-config-skipped, is in tests/gateway-config-alerts-docker.py.

Run: python3 tests/customer-order-alerts-docker.py [repo-root]       (needs Docker and Helm, like definition-alerts-docker.py)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

VOLUME = "sre-volume-attach-failure"
SOON, VERY_SOON, WRONG, NOT_SERVED, NOT_RUNNING = ("sre-certificate-expires-soon", "sre-certificate-expires-very-soon",
                                                   "sre-certificate-wrong-name-or-chain", "sre-certificate-not-served",
                                                   "sre-certificate-probe-not-running")
# the where of sre-volume-attach-failure until 0.1.116
OLD_VOLUME = ("ResourceAttributes['telemetry.source'] = 'k8s-events' AND JSONExtractString(Body, 'type') != 'DELETED' AND "
              "JSONExtractString(Body, 'object', 'reason') IN ('FailedMount', 'FailedAttachVolume') AND "
              "JSONExtractString(Body, 'object', 'involvedObject', 'namespace') != 'krateo-incident-checks'")
MIN = dt.timedelta(minutes=1)


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def ts_str(t):
    return t.strftime("%Y-%m-%d %H:%M:%S.%f")


def event(ts, first, last, reason="FailedMount", kind="MODIFIED", ns="customer-a", message=None, shape="core", series_last=None):
    """One row of the events collector: the watch event {type, object}. shape core = the legacy core/v1 event the kubelet writes
    (firstTimestamp, lastTimestamp, count, eventTime null); events = the events.k8s.io shape (firstTimestamp null, eventTime, series)."""
    obj = {"type": "Warning", "reason": reason, "message": message or 'MountVolume.SetUp failed for volume "cert" : secret "made-up" not found',
           "involvedObject": {"kind": "Pod", "namespace": ns, "name": "web-0", "uid": "11111111-2222-3333-4444-555555555555"},
           "source": {"component": "kubelet", "host": "node-1"}, "reportingComponent": "kubelet", "reportingInstance": "node-1"}
    if shape == "core":
        obj.update({"firstTimestamp": iso(first), "lastTimestamp": iso(last), "count": 5, "eventTime": None})
    else:
        obj.update({"firstTimestamp": None, "lastTimestamp": None, "eventTime": first.strftime("%Y-%m-%dT%H:%M:%S.000000Z")})
        if series_last is not None:
            obj["series"] = {"count": 3, "lastObservedTime": series_last.strftime("%Y-%m-%dT%H:%M:%S.000000Z")}
    return da.log_row(ts, {"type": kind, "object": obj}, "", "k8s-events")


def waiting(now, age_min, every_s=120, stop_min=None, **kw):
    """The rows of a pod that has waited age_min minutes: one update every every_s seconds from the first, until stop_min (default now)."""
    first = now - age_min * MIN
    end = now if stop_min is None else first + stop_min * MIN
    rows, t = [], first
    while t <= end:
        rows.append(event(t, first, t, **kw))
        t += dt.timedelta(seconds=every_s)
    return rows


def probe(ts, address="app.example.com:443", result="ok", days_left=40, name_match=True, chain_valid=True, reason=None, source=""):
    body = {"event": "krateo.certificate.probe", "address": address, "gateway": "krateo-system/edge", "result": result}
    if result == "ok":
        body.update({"days_left": days_left, "issuer": "CN=Made Up CA", "not_after": iso(ts + dt.timedelta(days=days_left))})
        if name_match is not None:
            body["name_match"] = name_match
        if chain_valid is not None:
            body["chain_valid"] = chain_valid
    else:
        body["reason"] = reason or "connect"
    return da.log_row(ts, body, "krateo-certificate-probe", source)


def run_line(ts, result="success", checked=3, failed=0, skipped=0, namespace=None):
    row = da.log_row(ts, {"event": "krateo.certificate.probe.run", "result": result, "checked": checked, "failed": failed, "skipped": skipped},
                      "krateo-certificate-probe", "")
    if namespace:
        row["ResourceAttributes"]["k8s.namespace.name"] = namespace
    return row


def filler(now):
    """Any ordinary log row of the last minutes: the gate alerts count the window's rows while their condition holds."""
    return da.log_row(now - MIN, {"msg": "ordinary line"}, "some-service", "")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = da.render(root)
    expected_on = da.render(root, "--set", "defaultAlerts.certificateProbe.expected=true")
    names = (VOLUME, SOON, VERY_SOON, WRONG, NOT_SERVED, NOT_RUNNING)
    for n in names:
        a = alerts.get(n)
        da.check(a is not None, f"{n} renders with the default values")
        if a is None:
            sys.exit(1)
        da.check(a["threshold"] == 1 and a["thresholdType"] == "above" and a["interval"] == "15m", f"{n}: threshold 1, above, 15m")
        rb = a.get("runbook", "")
        da.check(bool(rb) and "{{" not in rb and "@" not in rb and len(a["description"]) + 2 + len(rb) <= 4096, f"{n}: runbook is set and HyperDX-safe ({len(rb)} characters)")
        da.check(a.get("severity") in ("Medium", "High"), f"{n}: severity {a.get('severity')}")
    where = {n: alerts[n]["where"] for n in names}
    rb = alerts[WRONG]["runbook"]
    da.check(rb.startswith("1. FIRST") and 0 <= rb.find("trust.caConfigMap") < rb.find("name_match"),
             "the runbook of sre-certificate-wrong-name-or-chain names trust.caConfigMap before anything else")
    da.check("INTERVAL 13 HOUR" in where[SOON] and "%CERT_PROBE" not in where[SOON], "the default maxAgeHours is 13 and no token is left")
    da.check("%CERT_PROBE_EXPECTED%" not in where[NOT_RUNNING] and where[NOT_RUNNING] != expected_on[NOT_RUNNING]["where"],
             "defaultAlerts.certificateProbe.expected changes the where of the probe-not-running alert, and no token is left")

    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

        def fires(alert, rows, label, want, w=None):
            db.load(rows + [filler(now)])
            n = db.count(w or where[alert])
            da.check((n >= 1) == want, f"{alert}: {label}: {'fires' if n >= 1 else 'silent'}, want {'fires' if want else 'silent'}")

        def old_fires(rows, label, want):
            db.load(rows)
            n = db.count(OLD_VOLUME)
            da.check((n >= 4) == want, f"{VOLUME} until 0.1.116: {label}: {n} rows, {'fires' if n >= 4 else 'silent'}, want {'fires' if want else 'silent'}")

        # ---------------- A
        # a normal customer start: five retries within seconds, then it mounts
        normal = [event(now - dt.timedelta(seconds=40 - 2 * k), now - 40 * dt.timedelta(seconds=1), now - dt.timedelta(seconds=40 - 2 * k)) for k in range(5)]
        old_fires(normal, "a normal start (5 updates within seconds): the false alarm", True)
        fires(VOLUME, normal, "a normal start", False)
        heal60 = waiting(now, 4, every_s=10, stop_min=1)
        old_fires(heal60, "a pod that heals after 60 s (7 updates)", True)
        fires(VOLUME, heal60, "a pod that heals after 60 seconds", False)
        for age, want in ((5, False), (9, False), (11, True), (30, True), (60, True)):
            fires(VOLUME, waiting(now, age), f"a pod that waits for ever, {age} minutes in", want)
        fires(VOLUME, waiting(now, 11, reason="FailedAttachVolume", message="AttachVolume.Attach failed for volume made-up : rpc error"),
              "FailedAttachVolume, 11 minutes in", True)
        # the event expired after an hour and was created again: another object, the first timestamp kept (client-go events_cache.go)
        first = now - 80 * MIN
        again = [event(now - 3 * MIN + dt.timedelta(seconds=40 * k), first, now - 3 * MIN + dt.timedelta(seconds=40 * k), kind="ADDED") for k in range(2)]
        fires(VOLUME, again, "an event created again after it expired, with its first timestamp from 80 minutes ago", True)
        # a kubelet restart: the first timestamp starts again
        fires(VOLUME, [event(now - 2 * MIN, now - 2 * MIN, now - 2 * MIN)], "after a kubelet restart (a new event, 0 s old)", False)
        # healed after 12 minutes: the rows stop; the Alert stays on for the window, and returns to OK after it
        fires(VOLUME, waiting(now, 20, stop_min=12), "healed at 12 minutes, 8 minutes later (its last rows are inside the window)", True)
        fires(VOLUME, waiting(now, 30, stop_min=12), "healed at 12 minutes, 18 minutes later (no row is left in the window)", False)
        # the collector restarted: every existing event is sent again as ADDED, an old healed one with a long span
        fires(VOLUME, [event(now - dt.timedelta(seconds=20), now - 90 * MIN, now - 60 * MIN, kind="ADDED")],
              "a collector restart sends an event that healed an hour ago", False)
        # and one that is still failing
        fires(VOLUME, [event(now - dt.timedelta(seconds=20), now - 90 * MIN, now - 1 * MIN, kind="ADDED")], "a collector restart sends an event that is still failing", True)
        fires(VOLUME, [event(now - dt.timedelta(seconds=20), now - 30 * MIN, now - MIN, kind="DELETED")],
              "a DELETED event of a long wait", False)
        # events.k8s.io shape
        fires(VOLUME, [event(now - 30 * dt.timedelta(seconds=1), now - 12 * MIN, now, shape="events", series_last=now - MIN)],
              "an events.k8s.io event, eventTime 12 minutes ago, series.lastObservedTime a minute ago", True)
        fires(VOLUME, [event(now - 30 * dt.timedelta(seconds=1), now - 12 * MIN, now, shape="events")],
              "an events.k8s.io event with no series: no pair, nothing counted", False)
        fires(VOLUME, [event(now - 30 * dt.timedelta(seconds=1), now - 12 * MIN, now, shape="events", series_last=now - 11 * MIN)],
              "an events.k8s.io event whose series ended 11 minutes ago", False)
        # client-go's aggregator: more than 10 different messages in 10 minutes become ONE new event whose span starts at the combining
        comb = 'MountVolume.SetUp failed for volume "v" : (combined from similar events): secret "made-up" not found'
        fires(VOLUME, waiting(now, 3, message=comb), "a combined event, 3 minutes after the combining", False)
        fires(VOLUME, waiting(now, 11, message=comb), "a combined event, 11 minutes after the combining", True)
        fires(VOLUME, waiting(now, 30, ns="krateo-incident-checks"), "the incident-check namespace", False)
        fires(VOLUME, waiting(now, 30, reason="Pulled"), "another reason", False)
        other = json.loads(event(now, now - 30 * MIN, now - MIN)["Body"])
        fires(VOLUME, [da.log_row(now - dt.timedelta(seconds=20), other, "", "k8s-objects")], "the same row under another telemetry.source", False)
        # a Normal-type event of the same reason is not a thing the kubelet writes; the rule never read the type, and still does not

        # ---------------- C
        H = dt.timedelta(hours=1)
        # expires soon
        fires(SOON, [probe(now - 2 * H, days_left=10)], "10 days left", True)
        fires(VERY_SOON, [probe(now - 2 * H, days_left=10)], "10 days left", False)
        fires(SOON, [probe(now - 2 * H, days_left=14)], "exactly 14 days left", True)
        fires(SOON, [probe(now - 2 * H, days_left=15)], "15 days left", False)
        fires(VERY_SOON, [probe(now - 2 * H, days_left=3)], "exactly 3 days left", True)
        fires(VERY_SOON, [probe(now - 2 * H, days_left=4)], "4 days left", False)
        fires(SOON, [probe(now - 2 * H, days_left=2)], "2 days left", True)
        fires(VERY_SOON, [probe(now - 2 * H, days_left=-3)], "an expired certificate", True)
        fires(SOON, [probe(now - 20 * H, days_left=2)], "a line 20 hours old: the probe is not running, another alert's job", False)
        fires(SOON, [probe(now - 8 * H, days_left=2), probe(now - 2 * H, days_left=80)], "renewed: a newer line with 80 days (the way back to OK)", False)
        fires(VERY_SOON, [probe(now - 8 * H, days_left=2), probe(now - 2 * H, days_left=80)], "renewed: a newer line with 80 days (the way back to OK)", False)
        fires(SOON, [probe(now - 8 * H, days_left=80), probe(now - 2 * H, days_left=9)], "a newer line with 9 days", True)
        fires(SOON, [probe(now - 2 * H, "a.example.com:443", days_left=60), probe(now - 2 * H, "b.example.com:443", days_left=5)], "one address of two is low", True)
        fires(SOON, [probe(now - 2 * H, days_left=5, source="k8s-events")], "the same line under another telemetry.source", False)
        fires(SOON, [probe(now - 2 * H, "x.example.com:443", result="failed")], "a failed line has no days_left", False)
        # name or chain
        fires(WRONG, [probe(now - 2 * H, name_match=False)], "the name does not match", True)
        fires(WRONG, [probe(now - 2 * H, chain_valid=False)], "the chain is not valid", True)
        fires(WRONG, [probe(now - 2 * H)], "name and chain good", False)
        fires(WRONG, [probe(now - 2 * H, name_match=None, chain_valid=None)], "the fields are left out (never null)", False)
        fires(WRONG, [probe(now - 8 * H, name_match=False), probe(now - 2 * H)], "fixed: a newer good line (the way back to OK)", False)
        fires(WRONG, [probe(now - 8 * H), probe(now - 2 * H, chain_valid=False)], "a newer bad line", True)
        fires(WRONG, [probe(now - 2 * H, "a.example.com:443"), probe(now - 2 * H, "b.example.com:443", name_match=False)], "one address of two", True)
        fires(WRONG, [probe(now - 20 * H, name_match=False)], "a line 20 hours old", False)
        # not served: two runs in a row
        fires(NOT_SERVED, [probe(now - 8 * H, result="failed", reason="no_certificate"), probe(now - 2 * H, result="failed", reason="no_certificate")],
              "two failed runs in a row", True)
        fires(NOT_SERVED, [probe(now - 2 * H, result="failed", reason="dns")], "one failed run: a brand-new customer", False)
        fires(NOT_SERVED, [probe(now - 8 * H), probe(now - 2 * H, result="failed", reason="timeout")], "ok, then failed: one run", False)
        fires(NOT_SERVED, [probe(now - 14 * H), probe(now - 8 * H, result="failed"), probe(now - 2 * H, result="failed")], "ok, failed, failed", True)
        fires(NOT_SERVED, [probe(now - 14 * H, result="failed"), probe(now - 8 * H, result="failed"), probe(now - 2 * H)], "failed, failed, then ok (the way back to OK)", False)
        fires(NOT_SERVED, [probe(now - 8 * H, result="failed"), probe(now - 2 * H)], "failed, then ok", False)
        # the last two lines of an address count whatever their age (a daily schedule must work), within 6 days
        fires(NOT_SERVED, [probe(now - 50 * H, result="failed"), probe(now - 26 * H, result="failed")], "two failed runs a day apart, the last one 26 hours old (a daily schedule)", True)
        fires(NOT_SERVED, [probe(now - 200 * H, result="failed"), probe(now - 190 * H, result="failed")], "two failed runs older than 6 days", False)
        fires(NOT_SERVED, [probe(now - 8 * H, "a.example.com:443", result="failed"), probe(now - 2 * H, "a.example.com:443"),
                           probe(now - 8 * H, "b.example.com:443"), probe(now - 2 * H, "b.example.com:443", result="failed")],
              "one failure each on two addresses", False)
        fires(NOT_SERVED, [probe(now - 8 * H, "a.example.com:443", result="failed"), probe(now - 2 * H, "a.example.com:443", result="failed"),
                           probe(now - 2 * H, "b.example.com:443")], "one address of two", True)
        # maxAgeHours: a probe on a daily schedule, 30 hours
        slow = da.render(root, "--set", "defaultAlerts.certificateProbe.maxAgeHours=30")
        da.check("INTERVAL 30 HOUR" in slow[SOON]["where"] and "INTERVAL 13 HOUR" not in slow[SOON]["where"] and "%CERT_PROBE" not in slow[SOON]["where"],
                 "maxAgeHours replaces the 13 in the where of the expiry alert")
        fires(SOON, [probe(now - 20 * H, days_left=5)], "a 20 hour old line, maxAgeHours 30", True, w=slow[SOON]["where"])
        fires(SOON, [probe(now - 20 * H, days_left=5)], "a 20 hour old line, maxAgeHours 13", False)
        fires(NOT_RUNNING, [run_line(now - 20 * H)], "a run 20 hours ago, maxAgeHours 30", False, w=slow[NOT_RUNNING]["where"])
        fires(NOT_RUNNING, [run_line(now - 32 * H)], "a run 32 hours ago, maxAgeHours 30", True, w=slow[NOT_RUNNING]["where"])
        r = subprocess.run(["helm", "template", "x", str(root / da.CHART), "-n", da.NS, "--set", "defaultAlerts.certificateProbe.maxAgeHours=200"],
                           capture_output=True, text=True)
        da.check(r.returncode != 0 and "maxAgeHours" in r.stderr, "maxAgeHours above 144 is refused by the schema")
        # the probe itself
        fires(NOT_RUNNING, [run_line(now - 2 * H)], "a run 2 hours ago, success", False)
        fires(NOT_RUNNING, [run_line(now - 2 * H, result="failed")], "the last run failed", True)
        fires(NOT_RUNNING, [run_line(now - 8 * H, result="failed"), run_line(now - 2 * H)], "failed, then a good run (the way back to OK)", False)
        fires(NOT_RUNNING, [run_line(now - 14 * H)], "the last run was 14 hours ago", True)
        fires(NOT_RUNNING, [run_line(now - 3 * dt.timedelta(days=1))], "the last run was 3 days ago", True)
        fires(NOT_RUNNING, [run_line(now - 8 * dt.timedelta(days=1))], "the only run was 8 days ago: removed on purpose", False)
        fires(NOT_RUNNING, [], "the probe never ran, expected false", False)
        fires(NOT_RUNNING, [], "the probe never ran, expected true", True, w=expected_on[NOT_RUNNING]["where"])
        fires(NOT_RUNNING, [run_line(now - 2 * H)], "a run 2 hours ago, expected true", False, w=expected_on[NOT_RUNNING]["where"])
        fires(NOT_RUNNING, [probe(now - 2 * H)], "certificate lines but no run line, expected false", False)
        fires(NOT_RUNNING, [da.log_row(now - 2 * H, {"event": "krateo.certificate.probe.run", "result": "failed"}, "x", "k8s-events")],
              "a failed run line under another telemetry.source", False)
        # a fresh run line from another namespace (a customer's copy) must not keep the alert green
        fires(NOT_RUNNING, [run_line(now - 2 * H, namespace="customer-copy")], "a fresh run line only from another namespace, expected true", True, w=expected_on[NOT_RUNNING]["where"])
        fires(NOT_RUNNING, [run_line(now - 14 * H), run_line(now - 1 * H, namespace="customer-copy")], "own run 14 h ago, fresh one only from another namespace", True)
        ns_set = da.render(root, "--set", "defaultAlerts.certificateProbe.namespace=probe-ns")
        fires(NOT_RUNNING, [run_line(now - 2 * H, namespace="probe-ns")], "namespace value set, run line in it", False, w=ns_set[NOT_RUNNING]["where"])
        fires(NOT_RUNNING, [run_line(now - 14 * H, namespace="probe-ns"), run_line(now - 1 * H)], "namespace value set, fresh line only in the release namespace", True, w=ns_set[NOT_RUNNING]["where"])
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
