#!/usr/bin/env python3
"""sre-image-pull-failure (0.1.120): the alert keeps counting for as long as the pod cannot pull its image.

The rows are REAL: the Kubernetes events of three pods on a real node over 25 minutes (tests/fixtures/image-pull-events-real-node.jsonl): a
wrong tag, a repository that does not exist, and a container that starts and crashes. Each row keeps the time since the first one (t), the
event type and the event object's own type, reason, message, count and involvedObject.

What the rows show: "Failed to pull image" (reasons Failed and ErrImagePull) comes five times in the first minutes and then never again; from
then on the kubelet writes only the back-off rows ("Back-off pulling image", reason BackOff, and "Error: ImagePullBackOff", reason Failed).

0.1.128: a row counts only once ITS EVENT has been failing for 180 seconds (Body.object lastTimestamp - firstTimestamp; the kubelet updates one event per
pod and message). One failed attempt writes all four back-off rows within a second, so a registry that answers 502 once looked like a wrong tag. The fixture
rows now keep the two timestamps (from the same real run). Added: a single failure, two failures and 20 pods with one failure each (rows taken from the real
ones: the first four failing rows of the wrong-tag pod, and the first twelve) do not count, the control (the where before 0.1.128) counts the single failure, and
the wrong tag and the missing repository have a row in every 5-minute window from minute 4 (windows 1 to 3 are empty by design). NOT made in kind: the
single-failure rows are the real first rows of a failing pod, not a registry that failed once.

1. Render: the where is the one values.yaml carries, High, above 1 over 5m, the core tier.
2. Run, in a throwaway ClickHouse over otel_logs (tests/fixtures/otel_logs.sql): at every minute 1..25 count the rows of the last 5 minutes.
   - the wrong tag and the missing repository: at least one row in EVERY window (the old where, kept in this file, is empty from minute 8:
     the control that shows the test can see the fault);
   - the crashing container: never a row ("Back-off restarting failed container" has the reason BackOff too);
   - planted rows: a normal "Pulling image" row (reason Pulling) is not counted; "Back-off pulling image" is; "Error: ImagePullBackOff" is; a
     BackOff row about something else is not; a row of type DELETED is not.

Run: python3 tests/image-pull-failure-docker.py [repo-root]       (needs Docker and Helm, like definition-alerts-docker.py)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

NAME = "sre-image-pull-failure"
FIXTURE = HERE / "fixtures" / "image-pull-events-real-node.jsonl"
# what the where was before 0.1.120
OLD_WHERE = ("ResourceAttributes['telemetry.source'] = 'k8s-events' AND JSONExtractString(Body, 'type') != 'DELETED' AND "
             "JSONExtractString(Body, 'object', 'reason') IN ('Failed', 'ErrImagePull', 'ImagePullBackOff') AND "
             "positionCaseInsensitive(JSONExtractString(Body, 'object', 'message'), 'pull image') > 0")
MINUTES = 25
RECORDED = dt.datetime(2026, 12, 23, 23, 38, 7)  # t = 0 of the fixture


def PRE_WHERE_OF(where):
    """The where before 0.1.128: this one without its last term."""
    i = where.rfind(" AND ifNull(toInt64(")
    return where[:i] if i >= 0 else where


def render(root):
    chart = root / da.CHART
    da.require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", da.NS], check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert" and d["metadata"]["name"] == NAME]
    da.check(len(docs) == 1, f"{NAME} renders once with the default values ({len(docs)})")
    return docs[0]["spec"] if docs else None


def event_rows(start):
    rows = []
    for line in FIXTURE.read_text().splitlines():
        r = json.loads(line)
        ts = start + dt.timedelta(seconds=r["t"])
        # the recorded node's times, moved to this run (0.1.139: a row counts only when its event was last seen shortly before)
        for k in ("firstTimestamp", "lastTimestamp"):
            if r["object"].get(k):
                r["object"][k] = (dt.datetime.strptime(r["object"][k], "%Y-%m-%dT%H:%M:%SZ") + (start - RECORDED)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows.append((r["object"]["involvedObject"]["name"], r["t"], da.log_row(ts, {"type": r["type"], "object": r["object"]}, "", "k8s-events")))
    return rows


def windows(db, rows, where, pod):
    """For each minute m of 1..25: how many of the pod's rows in the 5 minutes up to the first row + m minutes the where counts."""
    empty = []
    for m in range(1, MINUTES + 1):
        lo, hi = max(0, m * 60 - 300), m * 60
        mine = [r for n, t, r in rows if n.startswith(pod) and lo < t <= hi]
        db.load(mine)
        if db.count(where, windowed=False) == 0:
            empty.append(m)
    return empty


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    spec_ = render(root)
    if not spec_:
        print("\n1 failure(s)")
        sys.exit(1)
    want = {"threshold": 1, "thresholdType": "above", "interval": "5m", "severity": "High"}
    for k, v in want.items():
        da.check(spec_.get(k) == v, f"{NAME}: spec.{k} = {spec_.get(k)!r}, want {v!r}")
    where = spec_["where"]
    da.check(where != OLD_WHERE and "pulling image" in where.lower() and "ImagePullBackOff" in where, "the where carries the back-off wording")
    da.check(where.rstrip().endswith("NOT BETWEEN 0 AND 179, 1)") and "firstTimestamp" in where and "lastTimestamp" in where, "the where ends in the 180-second term on the event's own timestamps")

    start = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=MINUTES + 5)
    rows = event_rows(start)
    da.check(len(rows) > 100, f"the fixture holds the real rows ({len(rows)})")
    with da.DB(root) as db:
        for pod, label in (("wrong-tag", "a wrong tag"), ("no-repo", "a repository that does not exist")):
            old = windows(db, rows, OLD_WHERE, pod)
            new = windows(db, rows, where, pod)
            da.check(len(old) >= 10,
                     f"control, {label}: the old where has {len(old)} empty windows of {MINUTES}, from minute {old[:1]}")
            da.check(new == [1, 2, 3], f"{label}: the where counts something in every 5-minute window from minute 4 to {MINUTES} (empty windows: {new}; 1 to 3 are empty by design)")
        crash = [r for n, t, r in rows if n.startswith("crasher")]
        db.load(crash)
        da.check(len(crash) > 20, f"the crashing container's real rows are there ({len(crash)})")
        da.check(db.count(where, windowed=False) == 0, "the crashing container's back-off rows are not counted")

        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=1)

        # 10 minutes and a bit before the row: every readable last time below is then at most 900 seconds before it
        FIRST = (now - dt.timedelta(seconds=660)).replace(microsecond=0)
        at = lambda s: (FIRST + dt.timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")

        def planted(reason, message, typ="ADDED", span=300, fields=True, last=None):
            obj = {"type": "Warning", "reason": reason, "message": message, "count": 3,
                   "involvedObject": {"kind": "Pod", "namespace": "lab", "name": "p-1"}}
            if fields:
                first = FIRST
                obj["firstTimestamp"] = first.strftime("%Y-%m-%dT%H:%M:%SZ")
                obj["lastTimestamp"] = last if last is not None else (first + dt.timedelta(seconds=span)).strftime("%Y-%m-%dT%H:%M:%SZ")
            db.load([da.log_row(now, {"type": typ, "object": obj}, "", "k8s-events")])
            return db.count(where, windowed=False)

        da.check(planted("Pulling", 'Pulling image "registry.example/app:1"') == 0, "a normal Pulling row is not counted")
        da.check(planted("Pulled", 'Successfully pulled image "registry.example/app:1" in 2s') == 0, "a Pulled row is not counted")
        da.check(planted("BackOff", 'Back-off pulling image "registry.example/app:1"') == 1, "Back-off pulling image counts")
        da.check(planted("Failed", "Error: ImagePullBackOff") == 1, "Error: ImagePullBackOff counts")
        da.check(planted("Failed", 'Failed to pull image "registry.example/app:1": not found') == 1, "Failed to pull image still counts")
        da.check(planted("BackOff", "Back-off restarting failed container app in pod p-1_lab(uid)") == 0, "a crash's back-off row is not counted")
        da.check(planted("BackOff", 'Back-off pulling image "registry.example/app:1"', typ="DELETED") == 0, "a DELETED event is not counted")
        # 0.1.128: the 180 seconds
        bo = 'Back-off pulling image "registry.example/app:1"'
        da.check(planted("BackOff", bo, span=0) == 0, "a back-off row of an event that has failed for 0 seconds is not counted")
        da.check(planted("BackOff", bo, span=179) == 0, "179 seconds is not counted")
        da.check(planted("BackOff", bo, span=180) == 1, "180 seconds is counted")
        da.check(planted("Failed", "Error: ImagePullBackOff", span=179) == 0 and planted("Failed", "Error: ImagePullBackOff", span=180) == 1, "Error: ImagePullBackOff: 179 not, 180 counted")
        da.check(planted("BackOff", bo, fields=False) == 1, "a row without firstTimestamp is counted as before")
        da.check(planted("BackOff", bo, last="not a time") == 1, "a row whose lastTimestamp does not parse is counted as before")
        da.check(planted("BackOff", bo, last="") == 1, "a row with an empty lastTimestamp is counted")
        da.check(planted("BackOff", bo, last=at(-60)) == 1, "a row whose lastTimestamp is BEFORE the firstTimestamp is counted")
        da.check(planted("BackOff", bo, last=at(0)) == 0, "a row whose last and first times are equal is not counted")

        def planted_first(first):
            obj = {"type": "Warning", "reason": "BackOff", "message": bo, "count": 3, "firstTimestamp": first, "lastTimestamp": at(600),
                   "involvedObject": {"kind": "Pod", "namespace": "lab", "name": "p-1"}}
            db.load([da.log_row(now, {"type": "ADDED", "object": obj}, "", "k8s-events")])
            return db.count(where, windowed=False)

        da.check(planted_first("") == 1 and planted_first("garbage") == 1, "an empty or unreadable firstTimestamp is counted")
        da.check(planted_first(at(0)) == 1, "control: a readable firstTimestamp 10 minutes before the last is counted")
        # one failure, two failures, 20 pods with one failure each: the first rows of a real failing pod
        failing = [(n, t, r) for n, t, r in rows if n.startswith("wrong-tag") and json.loads(r["Body"])["object"]["reason"] in ("Pulling", "Failed", "BackOff")]
        one = [r for n, t, r in failing if t <= 2.0]
        two = [r for n, t, r in failing if t <= 17.0]
        da.check(len(one) == 5 and len(two) > len(one), f"the first failing rows are there: {len(one)} within 2 s (pulling, 2 failed, back-off, ImagePullBackOff), {len(two)} within 17 s")
        db.load(one)
        da.check(db.count(where, windowed=False) == 0, "a single failed attempt (a registry that fails once) is not counted")
        da.check(db.count(PRE_WHERE_OF(where), windowed=False) >= 3, "CONTROL: the where before 0.1.128 counts that single failure (its three rows: Failed to pull image, Back-off pulling image, Error: ImagePullBackOff)")
        db.load(two)
        da.check(db.count(where, windowed=False) == 0, "two failed attempts (15 seconds) are not counted")
        many = []
        for k in range(20):
            for r in one:
                r2 = dict(r)
                b = json.loads(r2["Body"])
                b["object"] = dict(b["object"], involvedObject={"kind": "Pod", "namespace": "lab", "name": f"pod-{k}"})
                r2["Body"] = json.dumps(b)
                many.append(r2)
        db.load(many)
        da.check(db.count(where, windowed=False) == 0 and db.count(PRE_WHERE_OF(where), windowed=False) >= 60, "20 pods with one failure each: none counted (the where before 0.1.128 counts 60 rows)")
        # the runbook's first query runs and names the pods, without the message text
        db.load([r for r in many])
        m = re.search(r"(SELECT JSONExtractString\(Body, 'object', 'involvedObject', 'namespace'\) AS namespace.*? GROUP BY namespace, pod)\.", spec_.get("runbook", ""))
        da.check(m is not None, "the runbook carries a ready-to-paste query")
        if m:
            qout = da.ch(db.port, m.group(1).replace("Timestamp > now() - INTERVAL 30 MINUTE", "1 = 1") + " FORMAT TSV").strip().split("\n")
            da.check(len(qout) == 20 and qout[0].split("\t")[0] == "lab" and "message" not in m.group(1).lower().replace("'message'", ""), f"the runbook query names the 20 pods ({len(qout)} lines) and selects no message text")
        da.check("three minutes" in spec_.get("description", "") and "does not report" in spec_.get("description", "") and len(spec_.get("description", "")) + 2 + len(spec_.get("runbook", "")) <= 4096,
                 "the description says three minutes and that a short fault does not report; the text is HyperDX-safe")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
