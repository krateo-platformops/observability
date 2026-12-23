#!/usr/bin/env python3
"""The session relay's permission alerts (krateo-observability 0.1.119).

Source of the log lines: agentgateway-policies, branch feat/external-permission at commit 6cecf1449b5dd9bf2f312ddfd8936ec1d87a4d58 (planned as 0.8.34), file
realtime-relay-hop/internal/permissions/watcher.go (event names at lines 41-42, the lines at 198-211) and watcher_test.go (the sequence of lines and levels at
394-396). The relay logs JSON to stderr (main.go:39, slog JSON handler), so the line is the Body of a container log row. Compare the names again when 0.8.34 is
tagged: this test pins them.

1. sre-session-relay-permissions-unhealthy (log alert, 15m): reads the LAST line of each relay pod in the last 15 minutes. It fires on an ERROR line with
   reason too_old or never_read whose streak (the first such line after the last healthy line) is more than 2 minutes old; it is silent on list_failed (WARN),
   on a healthy line, on a streak younger than 2 minutes (a rollout's never_read), and when the last line is older than the window. The relay repeats the ERROR
   line every 5 minutes (up to about 5.5), so every 15 minute window holds a line while the problem lasts: the test walks the evaluation time over a long
   problem and prints the real times.
2. sre-session-relay-permissions-corrupt (metric alert): same shape as sre-session-relay-creditstate-corrupt; renders only with defaultAlerts.sessionRelay.enabled.

Run: python3 tests/relay-permission-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

UNHEALTHY = "sre-session-relay-permissions-unhealthy"
CORRUPT = "sre-session-relay-permissions-corrupt"
TRIAL = "sre-session-relay-permission-writers-trial"
HOUR = dt.timedelta(hours=1)
SEC = dt.timedelta(seconds=1)
MIN = dt.timedelta(minutes=1)
MSG_BAD = "the permission entries are not known; no session with a provider outside the cluster is permitted"
MSG_WARN = "the permission entries cannot be listed; the last view stands for now"
MSG_OK = "the permission entries can be read again"


def line(ts, kind, reason=None, repeated=False, pod="relay-0", source=""):
    """One relay log line as a container log row. kind: bad (ERROR), warn (WARN list_failed), ok (INFO healthy), other."""
    if kind == "bad":
        body = {"level": "ERROR", "msg": MSG_BAD, "event": "relay.permissions.unhealthy", "reason": reason or "too_old", "repeated": repeated}
    elif kind == "warn":
        body = {"level": "WARN", "msg": MSG_WARN, "event": "relay.permissions.unhealthy", "reason": "list_failed"}
    elif kind == "ok":
        body = {"level": "INFO", "msg": MSG_OK, "event": "relay.permissions.healthy", "previous": reason or "too_old"}
    else:
        body = {"level": "WARN", "msg": "permission entries without a tenant uid changed", "corrupt_entries": 1, "previous": 0}
    body = {"time": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), **body}
    row = da.log_row(ts, body, "krateo-llm-relay", source)
    row["ResourceAttributes"]["k8s.pod.name"] = pod
    return row


def filler(now):
    return da.log_row(now - MIN, {"msg": "ordinary line"}, "some-service", "")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    default = da.render(root)
    on = da.render(root, "--set", "defaultAlerts.sessionRelay.enabled=true")
    da.check(UNHEALTHY not in default and CORRUPT not in default, "both alerts are off by default (defaultAlerts.sessionRelay.enabled false)")
    da.check(UNHEALTHY in on and CORRUPT in on, "both render with defaultAlerts.sessionRelay.enabled")
    if UNHEALTHY not in on or CORRUPT not in on:
        print(f"\n{da.FAILS} failure(s)")
        sys.exit(1)
    a, c = on[UNHEALTHY], on[CORRUPT]
    da.check(a["threshold"] == 1 and a["thresholdType"] == "above" and a["interval"] == "15m", f"{UNHEALTHY}: threshold 1, above, 15m")
    da.check(not any(k in a for k in ("groupBy", "metricRef", "aggregation", "source")), f"{UNHEALTHY}: a log count")
    rb = a.get("runbook", "")
    da.check(bool(rb) and "{{" not in rb and "@" not in rb and len(a["description"]) + 2 + len(rb) <= 4096, f"{UNHEALTHY}: runbook is set and HyperDX-safe ({len(rb)} characters)")
    ref = on["sre-session-relay-creditstate-corrupt"]
    for k in ("aggregation", "threshold", "thresholdType", "interval", "labels"):
        da.check(c.get(k) == ref.get(k), f"{CORRUPT}: {k} equals the credit-state corrupt alert's ({c.get(k)!r})")
    da.check((c.get("metricRef") or {}).get("name") == "relay-permissions-corrupt-entries", f"{CORRUPT}: metricRef is relay-permissions-corrupt-entries")
    rendered_metrics = {}
    import subprocess, yaml
    out = subprocess.run(["helm", "template", "x", str(root / da.CHART), "-n", da.NS], check=True, capture_output=True, text=True).stdout
    for d in yaml.safe_load_all(out):
        if d and d.get("kind") == "Metric":
            rendered_metrics[d["metadata"]["name"]] = d["spec"]
    m = rendered_metrics.get("relay-permissions-corrupt-entries")
    da.check(m is not None and m.get("metricName") == "relay.permissions.corrupt_entries" and m.get("type") == "gauge",
             "the Metric relay-permissions-corrupt-entries (relay.permissions.corrupt_entries, gauge) is rendered")
    where = a["where"]
    t = on.get(TRIAL)
    da.check(t is not None and TRIAL not in default, f"{TRIAL} renders only with defaultAlerts.sessionRelay.enabled")
    if t is None:
        print(f"\n{da.FAILS} failure(s)")
        sys.exit(1)
    da.check(t["severity"] == "Medium" and t["threshold"] == 1 and t["thresholdType"] == "above" and t["interval"] == "1h", f"{TRIAL}: Medium, 1, above, 1h")
    da.check(not any(k in t for k in ("groupBy", "metricRef", "aggregation", "source")), f"{TRIAL}: a log count")
    trb = t.get("runbook", "")
    da.check(bool(trb) and "{{" not in trb and "@" not in trb and len(t["description"]) + 2 + len(trb) <= 4096 and "writers.enforce" in trb and "does not read the rule" in trb,
             f"{TRIAL}: runbook is set, HyperDX-safe, says enforce and names the limit ({len(trb)} characters)")
    da.check("90 to 150 minutes" in t["description"], f"{TRIAL}: the description says how long it takes to end")
    twhere = t["where"]
    da.check("%" not in twhere and "hasAllTokens" in twhere, f"{TRIAL}: no token left, and the text index is used")
    da.check("%" not in where, "no template token is left in the where")

    with da.DB(root) as db:
        class Clock:
            """The database's now() moves on while the test runs, so every row set is dated from the moment it is built."""
            def __sub__(self, other):
                return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - other

        now = Clock()

        def fires(rows, label, want):
            db.load(rows + [filler(now)])
            n = db.count(where)
            da.check((n >= 1) == want, f"{UNHEALTHY}: {label}: {'fires' if n >= 1 else 'silent'}, want {'fires' if want else 'silent'}")

        fires([], "no relay line at all", False)
        fires([line(now - 90 * SEC, "bad", "never_read")], "never_read 90 s ago (a rollout's first read still running)", False)
        fires([line(now - 90 * SEC, "bad", "never_read"), line(now - 30 * SEC, "ok", "never_read")], "never_read, healthy 30 s later", False)
        fires([line(now - 3 * MIN, "bad", "never_read")], "never_read for 3 minutes", True)
        fires([line(now - 3 * MIN, "bad", "too_old")], "too_old for 3 minutes", True)
        fires([line(now - 100 * SEC, "bad", "too_old")], "too_old for 100 s", False)
        fires([line(now - 140 * SEC, "bad", "too_old")], "too_old for 140 s", True)
        fires([line(now - 8 * MIN, "warn")], "list_failed (WARN) alone, 8 minutes ago", False)
        fires([line(now - 12 * MIN, "warn"), line(now - 3 * MIN, "bad", "too_old")], "list_failed, then too_old 3 minutes ago", True)
        fires([line(now - 12 * MIN, "bad", "too_old"), line(now - 7 * MIN, "bad", "too_old", True), line(now - 90 * SEC, "bad", "too_old", True)],
              "too_old for 12 minutes, the last repeat 90 s ago (the streak counts, not the last line)", True)
        fires([line(now - 12 * MIN, "bad", "too_old"), line(now - 7 * MIN, "bad", "too_old", True), line(now - 1 * MIN, "ok", "too_old")],
              "too_old for 11 minutes, healthy 1 minute ago: the way back to OK", False)
        fires([line(now - 14 * MIN, "ok", "never_read"), line(now - 4 * MIN, "bad", "too_old")], "healthy, then too_old 4 minutes ago", True)
        fires([line(now - 14 * MIN, "ok", "never_read"), line(now - 1 * MIN, "bad", "too_old")], "healthy, then too_old 1 minute ago", False)
        fires([line(now - 14 * MIN, "bad", "too_old"), line(now - 9 * MIN, "ok", "too_old"), line(now - 1 * MIN, "bad", "too_old")],
              "a streak that ended and a new one 1 minute ago (the old streak does not count)", False)
        fires([line(now - 10 * MIN, "ok"), line(now - 4 * MIN, "bad", "too_old", pod="relay-1")], "pod relay-0 healthy, pod relay-1 too_old 4 minutes", True)
        fires([line(now - 6 * MIN, "bad", "too_old", pod="relay-0"), line(now - 1 * MIN, "ok", pod="relay-1")],
              "pod relay-0 too_old, pod relay-1 healthy LATER: one healthy pod does not hide the bad one", True)
        fires([line(now - 14 * MIN, "bad", "too_old"), line(now - 9 * MIN, "bad", "too_old", True), line(now - 4 * MIN, "bad", "too_old", True)],
              "three lines, the last one 4 minutes ago", True)
        fires([line(now - 16 * MIN, "bad", "too_old")], "the only line is older than the 15 minute window (the pod is gone)", False)
        fires([line(now - 3 * MIN, "other")], "the corrupt-entries line only", False)
        fires([line(now - 3 * MIN, "bad", "too_old", source="k8s-events")], "the same line under another telemetry.source", False)

        # ---- the trial alert: the WARN line event relay.permissions.writers_trial at the pod's start and then every hour (watcher.go:195-197 at 80ac01c)
        def trial(ts, pod="relay-0"):
            body = {"time": ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "level": "WARN", "msg": "the rule about who may write permission entries only warns: anybody who may write "
                    "ConfigMaps there can give a permission", "event": "relay.permissions.writers_trial"}
            row = da.log_row(ts, body, "krateo-llm-relay", "")
            row["ResourceAttributes"]["k8s.pod.name"] = pod
            return row

        def hourly(start_h, end_h, pod="relay-0"):
            """Lines every hour (60 min + 20 s of heartbeat jitter) from start_h to end_h hours ago, newest last."""
            out, h = [], float(start_h)
            while h >= end_h:
                out.append(trial(now - dt.timedelta(hours=h), pod))
                h -= 1 + 20 / 3600
            return out

        def tfires(rows, label, want):
            db.load(rows + [filler(now)])
            n = db.count(twhere, windowed=False)
            da.check((n >= 1) == want, f"{TRIAL}: {label}: {'fires' if n >= 1 else 'silent'}, want {'fires' if want else 'silent'}")

        tfires([], "no trial line", False)
        tfires(hourly(2, 0.1), "the trial has been on for 2 hours", False)
        tfires(hourly(23.5, 0.1), "on for 23.5 hours", False)
        tfires(hourly(25, 0.1), "on for 25 hours", True)
        tfires(hourly(25, 0.1, "relay-0") + hourly(10, 0.1, "relay-1"), "on for 25 hours across two pods", True)
        tfires(hourly(25, 12) + hourly(11.9, 0.1, "relay-1"), "on for 25 hours, the pod restarted (the new pod has its own lines)", True)
        tfires(hourly(30, 2), "on for 28 hours, off for the last 2 hours (the relay's last line is 2 h old)", False)
        # hourly() steps 60 min 20 s, so it ends at an arbitrary age; the last line is placed by hand here
        tfires(hourly(30, 2.5) + [trial(now - 84 * MIN)], "the last line 84 minutes ago, inside the 90 minutes", True)
        tfires(hourly(30, 2.5) + [trial(now - 61 * MIN)], "the last line 61 minutes ago (one report is missing)", True)
        tfires(hourly(30, 2.5) + [trial(now - 95 * MIN)], "the last line 95 minutes ago, outside the 90 minutes", False)
        tfires(hourly(30, 8), "off for 8 hours after 22 hours", False)
        tfires(hourly(60, 40) + hourly(2, 0.1), "on again after a long break (old lines are 40 h and more away)", False)
        # a limit, written down as accepted: the old lines are inside the 26 hour look-back
        tfires(hourly(32, 12) + hourly(1.5, 0.1), "on again after an 11 hour break (the old run ran from 32 to 12 hours ago; accepted limit)", True)
        tfires(hourly(26, 14) + hourly(2, 0.1), "on again after a 12 hour break (the old run ran from 26 to 14 hours ago; accepted limit)", True)
        tfires(hourly(30, 20) + hourly(2, 0.1), "on again after a 18 hour break, the old run lasted only 10 hours and ended 20 hours ago (accepted limit: its lines 24 to 26 hours old still count)", True)
        tfires(hourly(45, 30) + hourly(2, 0.1), "on again after a 28 hour break (the old run's last line is 30 hours old)", False)

        # The window always holds a line while the problem lasts: a too_old line at the start, the relay repeats every 5 min 30 s (its upper bound), looked at every
        # 30 seconds from 2 minutes to 60 minutes after the start. "now" of the database is fixed, so the evaluation time moves by shifting the rows.
        t0 = 0
        repeat = 330
        times = list(range(t0, 3600 + 1, repeat))
        first_fire = None
        wrong = []
        windows_without_line = 0
        for e in range(0, 3601, 30):
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            rows = [line(now - (e - t) * SEC, "bad", "too_old", repeated=(t != 0)) for t in times if t <= e]
            n_in_window = sum(1 for t in times if t <= e and e - t <= 15 * 60)
            if e >= 120 and n_in_window == 0:
                windows_without_line += 1
            db.load(rows + [filler(now)])
            fired = db.count(where) >= 1
            if fired and first_fire is None:
                first_fire = e
            if e <= 90 and fired:
                wrong.append((e, "fired too early"))
            if e >= 150 and not fired:
                wrong.append((e, "silent while the problem lasts"))
        print(f"  walk: too_old line at 0 s, repeats at {times[1]} s, {times[2]} s, {times[3]} s ... every {repeat} s; first evaluation that fires: {first_fire} s; "
              f"evaluations from 2 minutes on without a line in the 15 minute window: {windows_without_line}")
        da.check(first_fire is not None and 120 <= first_fire <= 150, f"the walk: first fires at {first_fire} s (just after 2 minutes)")
        da.check(not wrong and windows_without_line == 0, f"the walk: fires at every evaluation from 150 s to 60 minutes, no window without a line ({wrong[:3]})")
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        # A pod that is deleted while unhealthy writes no healthy line. Its last ERROR line stays in the 15 minute window, so the alert stays on until
        # that line is 15 minutes old, then goes quiet by itself (a new pod, if the cause is still there, writes its own never_read line and the
        # alert comes back after 2 minutes). Looked at every minute from the last line.
        quiet_at = None
        for age in range(0, 20):
            n0 = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            db.load([line(n0 - (age * 60 + 330) * SEC, "bad", "too_old"), line(n0 - age * 60 * SEC, "bad", "too_old", True), filler(n0)])
            if db.count(where) == 0 and quiet_at is None:
                quiet_at = age
        print(f"  deleted pod: its last ERROR line is {quiet_at} minute(s) old when the alert is silent (the window is 15 minutes)")
        da.check(quiet_at is not None and 15 <= quiet_at <= 16, f"a pod deleted while unhealthy: silent once its last line is {quiet_at} minutes old (15)")
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        rows = [line(now - (3700 - t) * SEC, "bad", "too_old", repeated=(t != 0)) for t in times] + [line(now - 20 * SEC, "ok", "too_old")]
        db.load(rows + [filler(now)])
        da.check(db.count(where) == 0, "the walk: 20 s after a healthy line it is silent again")

    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
