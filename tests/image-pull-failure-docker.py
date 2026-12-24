#!/usr/bin/env python3
"""sre-image-pull-failure (0.1.120): the alert keeps counting for as long as the pod cannot pull its image.

The rows are REAL: the Kubernetes events of three pods on a real node over 25 minutes (tests/fixtures/image-pull-events-real-node.jsonl): a
wrong tag, a repository that does not exist, and a container that starts and crashes. Each row keeps the time since the first one (t), the
event type and the event object's own type, reason, message, count and involvedObject.

What the rows show: "Failed to pull image" (reasons Failed and ErrImagePull) comes five times in the first minutes and then never again; from
then on the kubelet writes only the back-off rows ("Back-off pulling image", reason BackOff, and "Error: ImagePullBackOff", reason Failed).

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

    start = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=MINUTES + 5)
    rows = event_rows(start)
    da.check(len(rows) > 100, f"the fixture holds the real rows ({len(rows)})")
    with da.DB(root) as db:
        for pod, label in (("wrong-tag", "a wrong tag"), ("no-repo", "a repository that does not exist")):
            old = windows(db, rows, OLD_WHERE, pod)
            new = windows(db, rows, where, pod)
            da.check(len(old) >= 10,
                     f"control, {label}: the old where has {len(old)} empty windows of {MINUTES}, from minute {old[:1]}")
            da.check(new == [], f"{label}: the where counts something in every 5-minute window of {MINUTES} minutes (empty windows: {new})")
        crash = [r for n, t, r in rows if n.startswith("crasher")]
        db.load(crash)
        da.check(len(crash) > 20, f"the crashing container's real rows are there ({len(crash)})")
        da.check(db.count(where, windowed=False) == 0, "the crashing container's back-off rows are not counted")

        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=1)

        def planted(reason, message, typ="ADDED"):
            obj = {"type": "Warning", "reason": reason, "message": message, "count": 3,
                   "involvedObject": {"kind": "Pod", "namespace": "lab", "name": "p-1"}}
            db.load([da.log_row(now, {"type": typ, "object": obj}, "", "k8s-events")])
            return db.count(where, windowed=False)

        da.check(planted("Pulling", 'Pulling image "registry.example/app:1"') == 0, "a normal Pulling row is not counted")
        da.check(planted("Pulled", 'Successfully pulled image "registry.example/app:1" in 2s') == 0, "a Pulled row is not counted")
        da.check(planted("BackOff", 'Back-off pulling image "registry.example/app:1"') == 1, "Back-off pulling image counts")
        da.check(planted("Failed", "Error: ImagePullBackOff") == 1, "Error: ImagePullBackOff counts")
        da.check(planted("Failed", 'Failed to pull image "registry.example/app:1": not found') == 1, "Failed to pull image still counts")
        da.check(planted("BackOff", "Back-off restarting failed container app in pod p-1_lab(uid)") == 0, "a crash's back-off row is not counted")
        da.check(planted("BackOff", 'Back-off pulling image "registry.example/app:1"', typ="DELETED") == 0, "a DELETED event is not counted")
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
