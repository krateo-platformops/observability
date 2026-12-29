#!/usr/bin/env python3
"""sre-nightly-review-partial and sre-nightly-review-not-running: the last line of a nightly review, from the log file to the alert.

A review ends with one JSON line whose msg begins with "[run] Completed: " or "[run] PartiallyCompleted: " and ends with degraded=[...], the sources it had to do without.

1. Render. Both are off by default; the values (namespace, expectedMissing, maxAgeHours) reach the where; a value outside its limits is refused.
2. The collector. Lines a review really printed (LINES, unchanged) are put into container log files, read by the node collector with its RENDERED file receiver,
   `transform` processors and ClickHouse exporter, and stored in otel_logs. Left out: k8sattributes (it asks the Kubernetes API; it adds labels) and the memory limiter.
   The stored Body is the printed line, byte for byte, with the pod's namespace and container and no scope name, and both alerts judge these stored rows.
3. The rules, over made-up rows of the same shape: which sources raise the first alert with and without expectedMissing, the newest review decides, the age limit,
   a young store, other containers, namespaces and texts. Controls show that a rule without the condition would judge wrongly.

Run: python3 tests/nightly-review-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import copy
import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)
import line_source  # noqa: E402
from vendored import require as require_vendored  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)
check, NS = da.check, da.NS

PARTIAL, SILENT = "sre-nightly-review-partial", "sre-nightly-review-not-running"
GATE = ["--set", "defaultAlerts.gates.nightlyReview=true"]
DAEMONSET = "charts/otel-collector-daemonset"
DB_NAMES = ["kagent-sessions", "agent-analysis"]
ALL_SOURCES = ["clickhouse", "kagent-sessions", "kubernetes", "incidents", "compositions", "sync-health", "agent-analysis"]
# printed by a review on a test cluster, unchanged; the first line of each run is not its result
LINES = {
    "whole": ['{"time":"2026-12-27T07:01:25.76058572Z","level":"INFO","msg":"[run] empty but explained, not counted as degraded: [\'kubernetes\', \'incidents\', \'compositions\']"}',
              '{"time":"2026-12-27T07:01:25.814426646Z","level":"INFO","msg":"[run] Completed: 0 proposed, 1 deduped, 0 already decided, 0 superseded, 0 unresolved target(s), degraded=[]"}'],
    "partial": ['{"time":"2026-12-27T07:01:21.920323254Z","level":"INFO","msg":"[run] empty but explained, not counted as degraded: [\'kubernetes\', \'incidents\', \'compositions\']"}',
                '{"time":"2026-12-27T07:01:22.000615935Z","level":"INFO","msg":"[run] PartiallyCompleted: 0 proposed, 1 deduped, 0 already decided, 0 superseded, 0 unresolved target(s), '
                'degraded=[\'kagent-sessions\', \'agent-analysis\']"}'],
}


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def values(expected=None, **more):
    out = list(GATE)
    if expected is not None:
        out += ["--set-json", "defaultAlerts.nightlyReview.expectedMissing=" + json.dumps(expected)]
    for k, v in more.items():
        out += ["--set", f"defaultAlerts.nightlyReview.{k}={v}"]
    return out


def refused(root, *extra):
    return subprocess.run(["helm", "template", "x", str(root / da.CHART), "-n", NS, *extra], capture_output=True, text=True).returncode != 0


def listed(names):
    return "[" + ", ".join(f"'{n}'" for n in names) + "]"


def msg(state="Completed", sources="[]"):
    return f"[run] {state}: 0 proposed, 1 deduped, 0 already decided, 0 superseded, 0 unresolved target(s), degraded={sources if isinstance(sources, str) else listed(sources)}"


def row(minutes, body, container="review", ns=NS, **resource):
    """One line of a container's log file, `minutes` ago. No service name: the review's pod has none of its own."""
    r = da.log_row(utcnow() - dt.timedelta(minutes=minutes), {"time": "x", "level": "INFO", "msg": body} if isinstance(body, str) else body, "")
    r["ResourceAttributes"] = {"telemetry.source": "", "k8s.namespace.name": ns, "k8s.pod.name": "review-1", "k8s.container.name": container, **resource}
    r["LogAttributes"] = {"log.file.path": f"/var/log/pods/{ns}_review-1_11111111-2222-3333-4444-555555555555/{container}/0.log"}
    return r


def others(oldest_hours=60):
    """Container lines of other programs, one every 30 minutes."""
    return [row(m, "listening", container="web") for m in range(1, oldest_hours * 60, 30)]


def collector(root):
    """The node collector's configuration, cut down to the way of a container's line: file receiver, transform processors, ClickHouse exporter, all as rendered."""
    require_vendored(str(root / DAEMONSET))
    out = subprocess.run(["helm", "template", "ds", str(root / DAEMONSET), "-n", NS], check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    relay = yaml.safe_load(next(d["data"]["relay"] for d in docs if d["kind"] == "ConfigMap" and "relay" in d.get("data", {})))
    image = next(d for d in docs if d["kind"] == "DaemonSet")["spec"]["template"]["spec"]["containers"][0]["image"]
    pipe = relay["service"]["pipelines"]["logs"]
    left_out = [p for p in pipe["processors"] if p.startswith(("k8sattributes", "memory_limiter"))]
    procs = [p for p in pipe["processors"] if p not in left_out]
    check(pipe["receivers"] == ["filelog"] and pipe["exporters"] == ["clickhouse"] and any(p == "transform" for p in procs),
          f"the logs pipeline is filelog -> {pipe['processors']} -> clickhouse; left out here: {left_out}")
    files = copy.deepcopy(relay["receivers"]["filelog"])
    for k in ("exclude", "storage"):
        files.pop(k, None)
    files.update({"include": ["/var/log/pods/*/*/*.log"], "start_at": "beginning"})
    store = copy.deepcopy(relay["exporters"]["clickhouse"])
    store.update({"endpoint": "tcp://127.0.0.1:9000", "username": "default", "password": ""})
    return {"receivers": {"filelog": files}, "processors": {p: relay["processors"][p] for p in procs}, "exporters": {"clickhouse": store},
            "service": {"pipelines": {"logs": {"receivers": ["filelog"], "processors": procs, "exporters": ["clickhouse"]}}}}, image


def through_collector(db, cfg, image, pods):
    """pods: pod name -> printed lines. The lines are dated now by the container runtime, as on a node. Returns the stored rows."""
    da.ch(db.port, "TRUNCATE TABLE otel_logs")
    work = pathlib.Path(tempfile.mkdtemp(prefix="nightly-"))
    name = f"nightly-collector-{db.port}"
    want = 0
    try:
        for i, (pod, lines) in enumerate(pods.items()):
            f = work / "pods" / f"{NS}_{pod}_11111111-2222-3333-4444-00000000000{i}" / "review" / "0.log"
            f.parent.mkdir(parents=True)
            stamp = utcnow() - dt.timedelta(minutes=2 * (len(pods) - i))
            f.write_text("".join(f"{(stamp + dt.timedelta(milliseconds=50 * n)).isoformat(timespec='microseconds')}000Z stderr F {l}\n" for n, l in enumerate(lines)))
            want += len(lines)
        (work / "otel.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        for p in [work, *work.rglob("*")]:
            os.chmod(p, 0o755 if p.is_dir() else 0o644)
        subprocess.run(["docker", "run", "-d", "--name", name, "--network", f"container:{db.name}", "-e", "MY_POD_IP=127.0.0.1", "-e", "K8S_NODE_NAME=n",
                        "-v", f"{work}/otel.yaml:/cfg/otel.yaml:ro", "-v", f"{work}/pods:/var/log/pods:ro", image, "--config=/cfg/otel.yaml"], check=True, capture_output=True)
        rows = []
        for _ in range(60):
            time.sleep(1)
            out = da.ch(db.port, "SELECT Body, ScopeName, ServiceName, ResourceAttributes, LogAttributes, abs(dateDiff('second', Timestamp, now())) AS age FROM otel_logs ORDER BY Timestamp FORMAT JSONEachRow")
            rows = [json.loads(l) for l in out.splitlines() if l]
            if len(rows) >= want:
                break
        if len(rows) < want:
            print(subprocess.run(["docker", "logs", name], capture_output=True, text=True).stderr[-3000:])
        check(len(rows) == want, f"the collector stored {len(rows)} rows for {want} lines")
        return rows
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    tokens = line_source.tokens(root)

    print("== 1. render")
    off = da.render(root)
    check(PARTIAL not in off and SILENT not in off, "neither renders with the default values")
    on = da.render(root, *GATE)
    check(PARTIAL in on and SILENT in on, "both render with defaultAlerts.gates.nightlyReview")
    if PARTIAL not in on or SILENT not in on:
        sys.exit(1)
    for n in (PARTIAL, SILENT):
        s = on[n]
        check((s["severity"], s["threshold"], s["thresholdType"], s["interval"]) == ("Medium", 1, "above", "1h"), f"{n}: Medium, above 1, every hour")
        check(f"'{NS}'" in s["where"] and "INTERVAL 27 HOUR" in s["where"], f"{n}: the release's namespace and 27 hours by default")
        own = da.render(root, *values(namespace="team-r", maxAgeHours=50))[n]["where"]
        check("'team-r'" in own and f"'{NS}'" not in own and "INTERVAL 50 HOUR" in own and "INTERVAL 27 HOUR" not in own, f"{n}: another namespace and age reach the where")
    check("splitByChar(',', '')" in on[PARTIAL]["where"], f"{PARTIAL}: no source is expected to be missing by default")
    for label, extra in (("26 hours", values(maxAgeHours=26)), ("145 hours", values(maxAgeHours=145)), ("a name with a quote", values(["a'b"])), ("a name with a comma", values(["a,b"])),
                         ("an empty name", values([""])), ("a name twice", values(["clickhouse", "clickhouse"]))):
        check(refused(root, *extra), f"refused: {label}")
    allowed = da.render(root, *values(DB_NAMES))[PARTIAL]["where"]

    with da.DB(root) as db:
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        da.ch(db.port, re.sub(r"\nTTL [^\n]*", "", db.ddl))  # rows of any age stay

        def red(where):
            return int(da.ch(db.port, f"SELECT count() FROM otel_logs WHERE ({where}) AND Timestamp >= now() - INTERVAL 1 HOUR").strip()) >= 1

        def expect(label, where, want, rows=None):
            if rows is not None:
                db.load(others() + rows)
            got = red(where)
            check(got == want, f"{label}: {'red' if got else 'off'}, want {'red' if want else 'off'}")

        print("\n== 2. printed lines through the node collector")
        cfg, image = collector(root)
        for label, pods, partial, with_names in (("the whole review", {"r-1": LINES["whole"]}, False, False), ("the partial review", {"r-1": LINES["partial"]}, True, False),
                                                 ("partial, then whole", {"r-1": LINES["partial"], "r-2": LINES["whole"]}, False, False),
                                                 ("whole, then partial", {"r-1": LINES["whole"], "r-2": LINES["partial"]}, True, False)):
            rows = through_collector(db, cfg, image, pods)
            printed = sorted(l for lines in pods.values() for l in lines)
            check(sorted(r["Body"] for r in rows) == printed, f"{label}: every stored Body is the printed line, byte for byte")
            for r in rows if label == "the partial review" else []:
                print(f"    stored: {json.dumps(r, sort_keys=True)}")
            check(all(r["ScopeName"] == "" and r["ResourceAttributes"].get("k8s.namespace.name") == NS and r["ResourceAttributes"].get("k8s.container.name") == "review"
                      and r["ResourceAttributes"].get("telemetry.source", "") == "" and r["LogAttributes"].get("log.file.path", "").startswith(f"/var/log/pods/{NS}_r-") for r in rows),
                  f"{label}: no scope name, the pod's namespace, container and log file")
            check(all(int(r["age"]) < 900 for r in rows), f"{label}: dated by the container runtime, not by the field time in the line ({[r['age'] for r in rows]} s old)")
            expect(f"{label}, {PARTIAL}", on[PARTIAL]["where"], partial)
            expect(f"{label}, {PARTIAL}, both names expected", allowed, with_names)
            da.ch(db.port, "INSERT INTO otel_logs FORMAT JSONEachRow", "\n".join(json.dumps(r) for r in others()))
            expect(f"{label}, {SILENT}, beside older lines of other programs", on[SILENT]["where"], False)

        print("\n== 3. which missing sources raise the first alert")
        P = "PartiallyCompleted"
        where = on[PARTIAL]["where"]
        expect("degraded=[] of a whole review", where, False, [row(60, msg())])
        for s in ALL_SOURCES:
            expect(f"nothing expected, {s} missing", where, True, [row(60, msg(P, [s]))])
            expect(f"both names expected, {s} missing", allowed, s not in DB_NAMES, [row(60, msg(P, [s]))])
        # a ClickHouse login that is missing or refused costs the review two sources, an empty address only the first
        expect("nothing expected, clickhouse and compositions missing", where, True, [row(60, msg(P, ["clickhouse", "compositions"]))])
        no_address = da.render(root, *values(["clickhouse"]))[PARTIAL]["where"]
        expect("clickhouse expected, clickhouse missing", no_address, False, [row(60, msg(P, ["clickhouse"]))])
        expect("clickhouse expected, clickhouse and compositions missing", no_address, True, [row(60, msg(P, ["clickhouse", "compositions"]))])
        for label, sources, want in (("both missing", DB_NAMES, False), ("both missing, the other way round", DB_NAMES[::-1], False), ("both and clickhouse", ["clickhouse", *DB_NAMES], True),
                                     ("a name nobody knows", ["made-up"], True), ("both and a name nobody knows", [*DB_NAMES, "made-up"], True), ("part of an expected name", ["kagent"], True),
                                     ("a longer name", ["kagent-sessions-2"], True), ("another case", ["Kagent-Sessions"], True), ("an empty list", "[]", True), ("a list cut off", "['kagent-sessions', 'agent-", True),
                                     ("a list cut off after a name", "['kagent-sessions'", True), ("no brackets", "'kagent-sessions'", True), ("an empty name", "['']", True)):
            expect(f"both names expected: {label}", allowed, want, [row(60, msg(P, sources))])
        expect("both names expected: the line ends before the list", allowed, True, [row(60, "[run] PartiallyCompleted: 0 proposed")])
        expect("nothing expected: an empty name", where, True, [row(60, msg(P, "['']"))])
        expect("nothing expected: an empty list", where, True, [row(60, msg(P, "[]"))])
        one = da.render(root, *values(["kagent-sessions"]))[PARTIAL]["where"]
        expect("one name expected, both missing", one, True, [row(60, msg(P, DB_NAMES))])
        expect("one name expected, that one missing", one, False, [row(60, msg(P, ["kagent-sessions"]))])

        print("\n== 4. the newest review, its age, whose line")
        bad = [row(90, msg(P, ["kubernetes"]))]
        expect("other lines of the review after it", where, True, bad + [row(m, t) for m, t in ((80, "[run] mirrored 1 decision(s) onto status"), (1, "[run] still running, nothing to do"))])
        expect("a whole review after it", where, False, bad + [row(30, msg())])
        expect("a whole review before it", where, True, bad + [row(200, msg())])
        for hours, first, second in ((26 + 50 / 60, True, False), (27 + 10 / 60, False, True)):
            expect(f"the only review {hours:.1f} h ago, {PARTIAL}", where, first, [row(hours * 60, msg(P, ["kubernetes"]))])
            expect(f"the only review {hours:.1f} h ago, {SILENT}", on[SILENT]["where"], second)
        longer = da.render(root, *values(maxAgeHours=50))
        expect("a limit of 50 hours, a review 49 h ago", longer[SILENT]["where"], False, [row(49 * 60, msg())])
        expect("a limit of 50 hours, a review 51 h ago", longer[SILENT]["where"], True, [row(51 * 60, msg())])
        expect("no review at all, a store of 60 hours", on[SILENT]["where"], True, [])
        db.load(others(20))
        expect("no review at all, a store of 20 hours", on[SILENT]["where"], False)
        only = [row(60, "[run] still running, nothing to do"), row(59, "[run] empty but explained, not counted as degraded: ['kubernetes']")]
        expect("only other lines of the review", on[SILENT]["where"], True, only)
        expect("only other lines of the review", where, False, only)

        collected = " AND " + tokens["%COLLECTED_LINE%"]
        container = " AND " + tokens["%OWN_NIGHTLY_REVIEW%"]
        namespace = f" AND ResourceAttributes['k8s.namespace.name'] = '{NS}'"
        text = msg(P, ["kubernetes"])
        for label, foreign, condition in (("another container", lambda b: [row(60, b, container="web")], container), ("another namespace", lambda b: [row(60, b, ns="team-b")], namespace),
                                          ("a line sent over OTLP", lambda b: [{**row(60, b), "ScopeName": "example/library"}], collected)):
            for alert, body, right in ((PARTIAL, text, False), (SILENT, msg(), True)):
                w = on[alert]["where"]
                check(condition in w, f"{alert} holds the condition against {label}")
                expect(f"{alert}, {label}", w, right, foreign(body))
                expect(f"{alert}, control: {label}, without the condition", w.replace(condition, ""), not right)
        for label, body in (("quoted in another line", "seen: " + text), ("in another field", {"level": "INFO", "msg": "note", "last": text}), ("as plain text", None)):
            r = row(60, body or text)
            if body is None:
                r["Body"] = text
            expect(f"{PARTIAL}, the words {label}", where, False, [r])
            expect(f"{SILENT}, the words {label}", on[SILENT]["where"], True)
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
