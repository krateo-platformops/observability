#!/usr/bin/env python3
"""sre-krateo-provider-connection-failure and sre-krateo-composition-observe-failure over controllers' error lines, and what goes with them.

The lines and events are real: tests/fixtures/controller-error-lines.jsonl holds, for four objects that stayed broken for an hour (two compositions, a CompositionDefinition,
a Repo whose Secret is missing), the body of the line, the path of its log file and the second of each line and each event row. Every case moves them so that the fault
began a given time ago. Every condition runs in a throwaway ClickHouse whose otel_logs is made by the chart's own CREATE statement. An alert FIRES when its where counts at least its threshold.

1. The rule, per object: the newest line at most 15 minutes old, another one 5 to 15 minutes before it, the lines of the 15 minutes before the newest in at least 3 different minutes.
     fires    each of the four objects from minute 6 to the end of the hour, and until 14 minutes after its last line; a controller that tries five times and then waits 3, 5 or 7 minutes
     silent   up to minute 4; from 16 minutes after the last line; one short fault with its quick retries; two of them 6 minutes apart; two objects that share a name; a wait of 16 minutes;
              the text in another field or in a line that is not JSON, or under another telemetry.source; an object whose lines are only conflicts or canceled requests
2. Customers' controllers on this cluster (defaultAlerts.foreignWorkloads): the lines of a listed pod do not count, by the path of the log file; everything else does.
3. One fault, one alert: the second line of a failed connection is left out of sre-krateo-composition-reconcile-error, only while the connection alert reads the first line, only for the same pod,
   and nothing else of that pod: an error about another object at the same time still counts.
4. defaultAlerts.containerLogs false: the same alerts read the events.
5. sre-pod-oomkilled counts the kubelet's SystemOOM event.
6. The runbooks' queries name the objects. 7. Counter-tests: with one term changed the same rows give the other answer.

Run: python3 tests/error-line-alerts-docker.py [repo-root]       (needs Docker and Helm)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import copy
import datetime as dt
import importlib.util
import json
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # the tests folder is not on the path under `python3 -I`
import chart_schema  # noqa: E402

spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

CONNECT, OBSERVE, RECONCILE, OOM = "sre-krateo-provider-connection-failure", "sre-krateo-composition-observe-failure", "sre-krateo-composition-reconcile-error", "sre-pod-oomkilled"
FIXTURE = HERE / "fixtures" / "controller-error-lines.jsonl"
REAL = {o["object"]: o for o in map(json.loads, FIXTURE.read_text().splitlines()) if "object" in o}
ALERT = {"ev-connect": CONNECT, "ev-observe": OBSERVE, "ev-create": OBSERVE, "ev-definition": OBSERVE}
HOUR = 3600
# a customer's pod on this cluster, as a virtual cluster names it, and the entry that lists such pods
FOREIGN = "/var/log/pods/tenant-a_git-provider-7d9-x-krateo-system-x-a_11111111-2222-3333-4444-555555555555/git-provider/0.log"
CONTROL_PLANE = "/var/log/pods/tenant-a_a-0_11111111-2222-3333-4444-555555555555/syncer/0.log"
ENTRY = {"namespace": "tenant-.+", "name": ".+-x-.+-x-.+"}
# errors that are ordinary and go away with the next try, in the forms that sre-krateo-composition-reconcile-error leaves out too
ORDINARY = {
    "conflict": 'Operation cannot be fulfilled on widgets.example.invalid "made-up-name": the object has been modified; please apply your changes to the latest version and try again',
    "conflict, short": "update widgets made-up-ns/made-up-name failed: 409 Conflict, widgets",
    "conflict, about a Secret": 'update of Secret "made-up-ns/made-up-name" was refused: Conflict (409); details withheld, the object is a Secret',
    "conflict, about a Secret, no reason": 'update of Secret "made-up-ns/made-up-name" was refused (409); details withheld, the object is a Secret',
    "canceled": 'Get "https://made-up-host/api": context canceled',
    "canceled, short": "get widgets made-up-ns/made-up-name failed: canceled",
}


def stamp(seconds_ago):
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=seconds_ago)


def line(seconds_ago, body, path, service="svc", source=""):
    r = da.log_row(stamp(seconds_ago), body, service, source)
    r["LogAttributes"] = {"log.file.path": path} if path else {}
    return r


def real(name, age, end=HOUR, path=None, second=False, body=None):
    """The lines of one real object whose fault began `age` seconds ago and ended `end` seconds after its start."""
    o = REAL[name]
    return [line(age - t, body or (o["second_line"] if second else o["line"]), o["path"] if path is None else path, o["service"]) for t in o["at"] if t <= min(age, end)]


def real_events(name, age):
    o = REAL[name]
    out = []
    for t in o["event"]["at"]:
        if t <= min(age, HOUR):
            out.append(event(age - t, o["event"]["reason"], o["event"]["kind"], name, "evtest"))
    return out


def event(seconds_ago, reason, kind, name, namespace=None, message="x"):
    obj = {"kind": kind, "name": name, **({"namespace": namespace} if namespace else {})}
    r = da.log_row(stamp(seconds_ago), {"type": "ADDED", "object": {"reason": reason, "type": "Warning", "message": message, "involvedObject": obj}}, "", "k8s-events")
    r["ResourceAttributes"] = {"telemetry.source": "k8s-events"}
    return r


def node_event(seconds_ago, reason, message, node="ev-control-plane"):
    """An event about a node with every field the kubelet's events carry: taken from the event "Starting" of a kind node's
    kubelet, in the form of the core/v1 API that the collector watches. Reason, message and times are the test's own."""
    at = stamp(seconds_ago).strftime("%Y-%m-%dT%H:%M:%SZ")
    obj = {"apiVersion": "v1", "kind": "Event", "count": 1, "firstTimestamp": at, "lastTimestamp": at, "eventTime": None, "involvedObject": {"apiVersion": "v1", "kind": "Node", "name": node},
           "metadata": {"name": f"{node}.18f4f96bf9c27d5a", "namespace": "default", "creationTimestamp": at, "resourceVersion": "232", "uid": "5f20fa03-c172-4f6c-a509-7ae2b745d2a5"},
           "reason": reason, "message": message, "reportingComponent": "kubelet", "reportingInstance": node, "source": {"component": "kubelet", "host": node}, "type": "Warning"}
    r = da.log_row(stamp(seconds_ago), {"type": "ADDED", "object": obj}, "", "k8s-events")
    r["ResourceAttributes"] = {"telemetry.source": "k8s-events"}
    return r


def named(base, name=None, namespace=None, kind=None):
    """The real line of a composition or a Repo, about another object."""
    b = copy.deepcopy(REAL[base]["line"])
    if "request" in b:
        b["request"] = {"Namespace": namespace or b["request"]["Namespace"], "Name": name or b["request"]["Name"]}
        b["controller"] = kind or b["controller"]
    else:
        b.update(name=name or b["name"], namespace=namespace or b["namespace"], kind=kind or b["kind"])
    return b


def named_second(name, namespace):
    """The real second line of the Repo, about another object."""
    b = copy.deepcopy(REAL["ev-connect"]["second_line"])
    for k, v in list(b.items()):
        if isinstance(v, dict) and "name" in v:
            b[k] = {**v, "name": name, "namespace": namespace}
    b.update(name=name, namespace=namespace)
    return b


def rhythm(base, age, pause, tries=5, end=None):
    """Five tries within ten seconds, then a wait of `pause` minutes, again and again: a fault that began `age` seconds ago."""
    o, out, start = REAL[base], [], 0
    while start <= (age if end is None else min(age, end)):
        out += [line(age - start - 2 * k, o["line"], o["path"], o["service"]) for k in range(tries) if start + 2 * k <= age]
        start += pause * 60
    return out


def at_once(base, seconds_ago, n=3, body=None, path=None):
    """n lines at one instant, so they never lie in two different minutes."""
    o, t = REAL[base], stamp(seconds_ago)
    out = [line(0, body or o["line"], path or o["path"], o["service"]) for _ in range(n)]
    for r in out:
        r["Timestamp"] = t.strftime("%Y-%m-%d %H:%M:%S.%f")
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    values = {a["name"]: a for a in yaml.safe_load((root / da.CHART / "values.yaml").read_text())["defaultAlerts"]["alerts"]}
    alerts = da.render(root)
    no_logs = da.render(root, "--set", "defaultAlerts.containerLogs=false")
    for n in (CONNECT, OBSERVE):
        for label, a in (("lines", alerts[n]), ("events", no_logs[n])):
            text = a["description"] + "\n\n" + a["runbook"]
            da.check(len(a["runbook"]) <= 3072 and len(text) <= 4096 and "{{" not in text and not re.search(r"(^|\s)@[A-Za-z]", text), f"{n} ({label}): HyperDX takes the texts ({len(a['runbook'])}, {len(text)})")
            da.check("OK is not proof that it is repaired" in a["description"] and "%" not in a["where"], f"{n} ({label}): the description says that OK is not proof, and no token is left")
        da.check(alerts[n]["threshold"] == 1 and alerts[n]["interval"] == "15m" and "about every 7 minutes" in alerts[n]["description"], f"{n}: one row is enough, and the description names the slowest rhythm")
        da.check("can go back to OK while the fault lasts" in no_logs[n]["description"], f"{n} (events): the description says that OK can come while the fault lasts")
    da.check(set(REAL) == set(ALERT) and all(o["at"][-1] > HOUR for o in REAL.values()), f"the stored rows cover the hour for the four objects ({ {n: len(o['at']) for n, o in REAL.items()} })")

    with da.DB(root) as db:
        step = next(v for k, v in chart_schema.collector_schema(root).items() if k.endswith("table-otel_logs.sql"))
        da.ch(db.port, "DROP TABLE otel_logs SYNC")
        # without its TTL, and without its deduplication window: the same rows are loaded again and must be stored again
        da.ch(db.port, re.sub(r"\n\s*TTL [^\n]*|, non_replicated_deduplication_window = [0-9]+", "", step).rstrip().rstrip(";"))
        da.check("idx_lower_body" in da.ch(db.port, "SHOW CREATE TABLE otel_logs"), "otel_logs is made by the chart's own statement (with its text index)")

        def load(rows):
            """A silence must not come from rows that were not stored."""
            db.load(rows)
            stored = int(da.ch(db.port, "SELECT count() FROM otel_logs"))
            if stored != len(rows):
                raise SystemExit(f"FAIL {len(rows)} rows were sent and {stored} are stored")

        def on(rows, name, where=None, limit=None, specs=alerts):
            load(rows)
            return db.count(where or specs[name]["where"]) >= (limit or specs[name]["threshold"])

        def fires(label, rows, name, want, **kw):
            got = on(rows, name, **kw)
            da.check(got == want, f"{label}: {name} {'fires' if got else 'is silent'}, want {'fires' if want else 'silent'} ({len(rows)} rows)")

        print("== 1. the rule")
        for obj, name in ALERT.items():
            for minute, want in ((1, False), (4, False), (6, True), (9, True), (16, True), (31, True), (46, True), (59, True)):
                fires(f"{obj}, minute {minute} of its fault", real(obj, minute * 60), name, want)
            for after, want in ((5, True), (14, True), (16, False), (25, False)):
                last = max(t for t in REAL[obj]["at"] if t <= 1800)
                fires(f"{obj}, broken for 30 minutes, {after} minutes after its last line", real(obj, last + after * 60, end=1800), name, want)
        other = OBSERVE
        fires("the lines of the connection alert do not open the other one", real("ev-connect", 1800), other, False)
        fires("nor the other way round", real("ev-observe", 1800), CONNECT, False)
        for base, name in (("ev-connect", CONNECT), ("ev-observe", OBSERVE)):
            for age in (0.6, 5.5, 10, 14):
                fires(f"{base}: one fault of 5 seconds, {age} minutes ago", real(base, age * 60, end=5), name, False)
            fires(f"{base}: two short faults 6 minutes apart", at_once(base, 420) + at_once(base, 60), name, False)
            for pause, ages in ((3, (7.5, 20, 40)), (5, (11, 24, 44)), (7, (15, 30, 41))):
                for age in ages:
                    fires(f"{base}: five tries, then a wait of {pause} minutes, minute {age}", rhythm(base, age * 60, pause), name, True)
            for age in (17, 33, 40, 50):
                fires(f"{base}: a wait of 16 minutes, minute {age}", rhythm(base, age * 60, 16, tries=1), name, False)
            shared = at_once(base, 500, 1) + at_once(base, 200, 1)
            for what, kw in (("two namespaces", {"namespace": "team-b"}), ("two names", {"name": "another"}), ("two kinds", {"kind": "another"})):
                fires(f"{base}: {what}, each with too few lines", shared + at_once(base, 60, 1, body=named(base, **kw)) + at_once(base, 350, 1, body=named(base, **kw)), name, False)
            fires(f"{base}: the same number of lines of one object", shared + at_once(base, 60, 1) + at_once(base, 350, 1), name, True)
            b = REAL[base]["line"]
            fires(f"{base}: the text in another field", real(base, 900, body={**b, "msg": "seen", "err": b["msg"]}), name, False)
            fires(f"{base}: a longer message", real(base, 900, body={**b, "msg": b["msg"] + " again"}), name, False)
            fires(f"{base}: a line that is not JSON", real(base, 900, body=f"ERROR {b['msg']} name=x"), name, False)
            moved = real(base, 900)
            for r in moved:
                r["ResourceAttributes"]["telemetry.source"] = "k8s-events"
            fires(f"{base}: under another telemetry.source", moved, name, False)

        for base, name in (("ev-connect", CONNECT), ("ev-observe", OBSERVE)):
            b = {k: v for k, v in REAL[base]["line"].items() if k not in ("err", "error")}

            def rare(text, key="err", ago=(660, 360, 60)):
                """One line at a time, minutes apart: what an object with a rare error looks like."""
                return [r for s in ago for r in at_once(base, s, 1, body={**b, key: text})]

            for what, text in ORDINARY.items():
                for key in ("err", "error"):
                    fires(f"{base}: three lines in 11 minutes, {what} (`{key}`)", rare(text, key), name, False)
                fires(f"{base}: every line for 20 minutes, {what}", real(base, 1200, body={**b, "err": text}), name, False)
            fires(f"{base}: three lines in 11 minutes, another error", rare("the answer could not be read"), name, True)
            fires(f"{base}: a deadline that passed is not a canceled request", rare("context deadline exceeded"), name, True)
            fires(f"{base}: conflicts beside a real fault", real(base, 1200) + rare(ORDINARY["conflict"]), name, True)
            fires(f"{base}: two real errors, conflicts do not fill up to three", rare("the answer could not be read", ago=(660, 60)) + rare(ORDINARY["conflict"], ago=(360, 240)), name, False)

        print("== 2. customers' controllers")
        listed = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps([ENTRY]))
        excepted = da.render(root, "--set-json", "defaultAlerts.foreignWorkloads=" + json.dumps([{**ENTRY, "exceptName": ".+-x-krateo-system-x-.+"}]))
        for base, name in (("ev-connect", CONNECT), ("ev-observe", OBSERVE)):
            d = listed[name]["description"]
            da.check("Lines of a pod whose namespace and name both match" in d and ENTRY["name"] in d and "Events about" not in d, f"{name}: the description says whose lines are left out")
            fires(f"{base}: a listed customer's pod", real(base, 1200, path=FOREIGN), name, False, specs=listed)
            fires(f"{base}: the same rows without the list", real(base, 1200, path=FOREIGN), name, True)
            fires(f"{base}: the control plane pod in the same namespace", real(base, 1200, path=CONTROL_PLANE), name, True, specs=listed)
            fires(f"{base}: our own pod", real(base, 1200), name, True, specs=listed)
            fires(f"{base}: a row without a path", real(base, 1200, path=""), name, True, specs=listed)
            fires(f"{base}: a pod kept by exceptName", real(base, 1200, path=FOREIGN), name, True, specs=excepted)
            fires(f"{base}: one line of ours about an object of the same name as the customer's", real(base, 1200, path=FOREIGN) + at_once(base, 60, 1), name, False, specs=listed)

        print("== 3. one fault, one alert")
        both = real("ev-connect", 1200) + real("ev-connect", 1200, second=True)
        fires("the two lines of a provider that cannot connect", both, CONNECT, True)
        fires("the two lines of a provider that cannot connect", both, RECONCILE, False)
        fires("only the second line: another operator with the same words", real("ev-connect", 1200, second=True), RECONCILE, True)
        fires("the second line of another pod", real("ev-connect", 1200) + real("ev-connect", 1200, second=True, path=CONTROL_PLANE), RECONCILE, True)
        second = REAL["ev-connect"]["second_line"]
        fires("another error of the same pod", real("ev-connect", 1200) + real("ev-connect", 1200, body={**second, "err": "observe failed: x"}), RECONCILE, True)
        other_object = [r for s in (660, 460, 260, 60) for r in at_once("ev-connect", s, 1, body={**named_second(name="another", namespace="team-b"), "err": "observe failed: x"})]
        fires("an error about another object, same pod, same time: it alone counts", both + other_object, RECONCILE, True)
        counted = db.count(alerts[RECONCILE]["where"])
        da.check(counted == len(other_object), f"of {len(both)} lines about the connection and {len(other_object)} about the other object, {counted} count")
        fires("the words later in the error", real("ev-connect", 1200) + real("ev-connect", 1200, body={**second, "err": "observe failed: connect failed: x"}), RECONCILE, True)
        own = {k: v for k, v in values[CONNECT].items() if k != "fromContainerLogs"}
        for label, args, renders in (("the connection alert disabled", ("--set-json", f'defaultAlerts.disabled=["{CONNECT}"]'), False),
                                     ("an own list whose connection alert reads events", ("--set-json", "defaultAlerts.alerts=" + json.dumps([own, values[RECONCILE]])), True)):
            x = da.render(root, *args)
            da.check((CONNECT in x) == renders and "%" not in x[RECONCILE]["where"], f"{label}: renders as meant")
            fires(f"{label}: the second line counts", both, RECONCILE, True, specs=x)

        print("== 4. events, where container logs are not collected")
        da.check(RECONCILE not in no_logs and all("evidenceWhere" not in no_logs[n] and "'k8s-events'" in no_logs[n]["where"] for n in (CONNECT, OBSERVE)), "both render, on events")
        fires("ev-connect, minute 10", real_events("ev-connect", 600), CONNECT, True, specs=no_logs)
        fires("ev-connect, minute 28: OK while the fault lasts, as the description says", real_events("ev-connect", 1680), CONNECT, False, specs=no_logs)
        fires("ev-observe, minute 28", real_events("ev-observe", 1680), OBSERVE, True, specs=no_logs)
        fires("the error lines do not count there", real("ev-connect", 1200), CONNECT, False, specs=no_logs)
        fires("the events do not count where lines are read", real_events("ev-observe", 1680), OBSERVE, False)

        print("== 5. a node that runs out of memory")
        kubelet = event(60, "SystemOOM", "Node", "node-1", message="System OOM encountered, victim process: java, pid: 4242")
        fires("the kubelet's event", [kubelet], OOM, True)
        whole = node_event(60, "SystemOOM", "System OOM encountered, victim process: java, pid: 4242")
        fires("the kubelet's event with every field it carries", [whole], OOM, True)
        fires("another event of the kubelet about its node", [node_event(60, "NodeHasSufficientMemory", "Node ev-control-plane status is now: NodeHasSufficientMemory")], OOM, False)
        fires("node-problem-detector's event", [event(60, "OOMKilling", "Node", "node-1", message="Memory cgroup out of memory: Killed process 1 (app)")], OOM, True)
        fires("a container that restarts", [event(60, "BackOff", "Pod", "p", "team-a", "Back-off restarting failed container app in pod p")], OOM, False)
        fires("counter-test: with OOMKilling alone the kubelet's event is not seen", [kubelet], OOM, False, where=alerts[OOM]["where"].replace("'OOMKilling', 'SystemOOM'", "'OOMKilling'"))
        foreign_oom = da.render(root, "--set-json", 'defaultAlerts.foreignWorkloads=[{"namespace": ".*", "name": ".*"}]')
        fires("a node has no namespace, so no list leaves its event out", [kubelet], OOM, True, specs=foreign_oom)

        print("== 6. the runbooks' queries")
        for name, rows, want in ((CONNECT, both, {("repo.git.krateo.io", "evtest", "ev-connect")}),
                                 (OBSERVE, real("ev-observe", 1200) + real("ev-create", 1200) + real("ev-definition", 1200),
                                  {("Evprobe", "evtest", "ev-observe"), ("Evprobe", "evtest", "ev-create"), ("compositiondefinition.core.krateo.io", "evtest", "ev-definition")})):
            q = re.search(r"(SELECT .*? LIMIT 100)\. ", alerts[name]["runbook"])
            da.check(q is not None, f"{name}: the runbook carries a ready-to-paste query")
            if q:
                load(rows)
                out = [json.loads(x) for x in da.ch(db.port, q.group(1) + " FORMAT JSONEachRow").splitlines()]
                da.check({(r["kind"], r["namespace"], r["name"]) for r in out} == want and all(r["pod"].startswith("krateo-system_") and r["pod"].count("_") == 2 for r in out), f"{name}: the query names {out}")
        q = re.search(r"(SELECT .*? LIMIT 100)\. ", alerts[OOM]["runbook"])
        load([whole])
        out = [json.loads(x) for x in da.ch(db.port, q.group(1) + " FORMAT JSONEachRow").splitlines()] if q else []
        da.check([(r["node"], r["reason"]) for r in out] == [("ev-control-plane", "SystemOOM")], f"{OOM}: the query names the node: {out}")
        q = re.search(r"(SELECT .*? LIMIT 100)\. ", no_logs[CONNECT]["runbook"])
        load(real_events("ev-connect", 600))
        out = da.ch(db.port, q.group(1) + " FORMAT TSV").split("\t") if q else []
        da.check(out[:3] == ["Repo", "evtest", "ev-connect"], f"{CONNECT} (events): the query names {out}")

        print("== 7. counter-tests")

        def changed(name, *pairs):
            w = alerts[name]["where"]
            for a, b in pairs:
                da.check(a in w, f"{name}: the where holds {a!r}")
                w = w.replace(a, b)
            return w

        for base, name in (("ev-connect", CONNECT), ("ev-observe", OBSERVE)):
            short, two = real(base, 120, end=5), at_once(base, 420) + at_once(base, 60)
            fires("counter-test: without the 5 minutes and the 3 minutes a short fault fires", short, name, True, where=changed(name, ("INTERVAL 300 SECOND", "INTERVAL 0 SECOND"), (">= 3)", ">= 1)")))
            fires("counter-test: without the 3 different minutes two short faults fire", two, name, True, where=changed(name, (">= 3)", ">= 1)")))
            # at most 6 groups of tries in 15 minutes, and a group can lie in two minutes: 12 at the most, whatever the second of the minute
            fires("counter-test: with 13 different minutes the rhythm of 3 minutes is never seen", rhythm(base, 2400, 3), name, False, where=changed(name, (">= 3)", ">= 13)")))
            fires("counter-test: with another message the fault is not seen", real(base, 1200), name, False, where=changed(name, ("= 'Cannot ", "= 'Could not ")))
            term = re.search(r" AND NOT match\(concat\(.*?'\(\?i\).*?'\)", alerts[name]["where"])
            da.check(term is not None, f"{name}: the where holds the term on conflicts")
            if term:
                rare = [r for s in (660, 360, 60) for r in at_once(base, s, 1, body={**REAL[base]["line"], "err": ORDINARY["conflict"]})]
                fires("counter-test: without its term three conflicts fire", rare, name, True, where=alerts[name]["where"].replace(term.group(0), ""))
            ns = "JSONExtractRaw(Body, 'request')" if base == "ev-connect" else "JSONExtractString(Body, 'namespace')"
            rows = at_once(base, 500, 1) + at_once(base, 200, 1) + at_once(base, 60, 1, body=named(base, namespace="team-b")) + at_once(base, 350, 1, body=named(base, namespace="team-b"))
            fires("counter-test: without the namespace in the key two objects are one", rows, name, True, where=changed(name, (ns, "''")))
        fires("counter-test: 11 events in 15 minutes, on the same fault", real_events("ev-connect", 600), CONNECT, False, where=no_logs[CONNECT]["where"], limit=11)
        fires("counter-test: 3 events in 15 minutes, on the first 5 seconds", [r for r in real_events("ev-observe", 5)], OBSERVE, True, where=no_logs[OBSERVE]["where"], limit=3)
        cut = re.sub(r" AND NOT \(startsWith\(.*$", "", alerts[RECONCILE]["where"])
        da.check(cut != alerts[RECONCILE]["where"], f"{RECONCILE}: the where ends with the term on failed connections")
        fires("counter-test: without its term the fault opens two alerts", both, RECONCILE, True, where=cut)
        fires("counter-test: with all lines of the pod left out the other object's error is not seen", both + other_object, RECONCILE, False,
              where=changed(RECONCILE, ("startsWith(concat(JSONExtractString(Body, 'err'), JSONExtractString(Body, 'error')), 'connect failed:') AND ", "")))
    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
