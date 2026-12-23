#!/usr/bin/env python3
"""defaultAlerts.foreignWorkloads (0.1.118): objects of other platforms that run on this cluster are left out of seven alerts.

A customer's platform is a vcluster on ours; its pods are synced into one host namespace as <name>-x-<namespace>-x-<vcluster>. An entry is
{namespace, name}, each a full-match RE2 pattern, both required. An event is left out only when involvedObject.namespace AND involvedObject.name
match the SAME entry. The vcluster's control plane pod shares the host namespace, so the namespace alone would hide its crash loop.

1. Render (helm only).
   - the default list [] renders every where and description byte for byte as values.yaml writes them, and an explicit [] the same;
   - exactly seven alerts carry the marker; an alert without it is the same with a list;
   - a bad entry fails the render (missing name, missing namespace, empty, not a string, a pattern RE2 cannot parse, an unknown key, a
     duplicate, a '{{'), also when no alert would use it;
   - with a list, a marked alert's description names the entries and says rows are left out.

2. Run. A throwaway ClickHouse (tests/fixtures/otel_logs.sql), one planted event per case, for EACH of the seven alerts (its own reason and
   message): the rendered where counts the rows it keeps.
   (1) a synced pod, namespace and name match: left out
   (2) the control plane pod in the SAME namespace (name not in the form), crash loop etc.: STILL FIRES
   (3) the synced pod's name in ANOTHER namespace: fires
   (4) a name that matches the namespace pattern but only part of the name pattern (one -x-, or text after the last one): fires
   (5) a row with no namespace, or no name, or neither: fires (also under patterns that match everything)
   (6) an empty list: every row fires, and the where is the values.yaml text
   (7) a pattern that matches only partly: "vcluster" does not match "vcluster-a"; two entries do not mix their halves
   (8) a backslash and a quote in a pattern reach ClickHouse as the pattern wrote them

Run: python3 tests/foreign-workloads-docker.py [repo-root]       (needs Docker and Helm, like definition-alerts-docker.py)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("defalerts", HERE / "definition-alerts-docker.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)

# alert -> (reason, message, object kind, event type) of an event that makes it count
MARKED = {
    "sre-pod-crashloop": ("BackOff", "Back-off restarting failed container app in pod p", "Pod", "Warning"),
    "sre-pod-oomkilled": ("OOMKilling", "Memory cgroup out of memory: Killed process 1 (app)", "Pod", "Warning"),
    "sre-image-pull-failure": ("Failed", "Failed to pull image \"registry.example/app@sha256:0\": not found", "Pod", "Warning"),
    "sre-pod-evicted": ("Evicted", "The node was low on resource: memory.", "Pod", "Warning"),
    "sre-probe-failing": ("Unhealthy", "Liveness probe failed: connection refused", "Pod", "Warning"),
    "sre-job-failed": ("BackoffLimitExceeded", "Job has reached the specified backoff limit", "Job", "Warning"),
    "sre-kubernetes-warning-burst": ("FailedSomething", "Something warned", "Pod", "Warning"),
}
SYNCED = "web-app-5d8-x-default-x-a"
VC_NS = "vcluster-a"
ENTRY = {"namespace": "vcluster-.+", "name": ".+-x-.+-x-.+"}


def helm(root, values, *extra, fail=False):
    """Alert specs of the render, or (when fail) the stderr of a render that must be refused."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        # extended: sre-kubernetes-warning-burst is an extended-tier alert, and every render here ships it
        yaml.safe_dump({"defaultAlerts": {"extended": True, **values}}, f)
    chart = root / da.CHART
    p = subprocess.run(["helm", "template", "x", str(chart), "-n", da.NS, "-f", f.name, *extra], capture_output=True, text=True)
    pathlib.Path(f.name).unlink()
    if fail:
        return p
    p.check_returncode()
    docs = [d for d in yaml.safe_load_all(p.stdout) if d and d.get("kind") == "Alert"]
    return {d["metadata"]["name"]: d["spec"] for d in docs}


def event(ts, alert, ns, name, kind=None):
    reason, message, k, typ = MARKED[alert]
    inv = {"kind": kind or k, "uid": "11111111-2222-3333-4444-555555555555"}
    if ns is not None:
        inv["namespace"] = ns
    if name is not None:
        inv["name"] = name
    obj = {"type": typ, "reason": reason, "message": message, "count": 5, "involvedObject": inv,
           "source": {"component": "kubelet", "host": "node-1"}}
    return da.log_row(ts, {"type": "ADDED", "object": obj}, "", "k8s-events")


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    values = yaml.safe_load((root / da.CHART / "values.yaml").read_text())["defaultAlerts"]
    base = {a["name"]: a for a in values["alerts"]}

    # ---------------- 1. render
    marked = sorted(n for n, a in base.items() if a.get("skipsForeignWorkloads"))
    da.check(marked == sorted(MARKED), f"values.yaml: exactly the seven alerts carry skipsForeignWorkloads ({marked})")
    da.check(values["foreignWorkloads"] == [], "values.yaml: foreignWorkloads defaults to []")
    default = helm(root, {})
    explicit = helm(root, {"foreignWorkloads": []})
    da.check(default == explicit, "an explicit [] renders every Alert as the default does")
    for n in MARKED:
        a = default.get(n)
        da.check(a is not None and a["where"] == base[n]["where"] and a.get("description") == base[n].get("description"),
                 f"{n}: with no list, the where and the description are the bytes of values.yaml")
    with_list = helm(root, {"foreignWorkloads": [ENTRY]})
    da.check(all(with_list[n] == default[n] for n in default if n not in MARKED), "every unmarked Alert renders the same with a list")
    for n in MARKED:
        w, d = with_list[n]["where"], with_list[n]["description"]
        da.check(w.startswith(base[n]["where"] + " AND NOT ("), f"{n}: the clause is appended to the where, which is otherwise unchanged")
        da.check("defaultAlerts.foreignWorkloads" in d and ENTRY["namespace"] in d and ENTRY["name"] in d and d.startswith(base[n]["description"]),
                 f"{n}: the description names the entries and says rows are left out")
        da.check(len(d) + 2 + len(with_list[n].get("runbook", "")) <= 4096, f"{n}: description and runbook still fit HyperDX's 4096 characters")
    extra = {"name": "x-extra", "displayName": "x", "where": "ResourceAttributes['telemetry.source'] = 'k8s-events'", "threshold": 1,
             "thresholdType": "above", "interval": "5m", "skipsForeignWorkloads": True}
    ex = helm(root, {"foreignWorkloads": [ENTRY], "extraAlerts": [extra]})
    da.check("AND NOT (" in ex["x-extra"]["where"], "an extraAlerts entry may carry the marker")

    bad = {
        "missing name": ([{"namespace": "a"}], "name"),
        "missing namespace": ([{"name": "a"}], "namespace"),
        "empty name": ([{"namespace": "a", "name": ""}], "name"),
        "blank namespace": ([{"namespace": "  ", "name": "a"}], "namespace"),
        "not a string": ([{"namespace": "a", "name": 5}], "name"),
        "not a pattern": ([{"namespace": "a(", "name": "b"}], "a("),
        "unknown key": ([{"namespace": "a", "name": "b", "label": "c"}], "label"),
        "twice": ([{"namespace": "a", "name": "b"}, {"namespace": "a", "name": "b"}], "twice"),
        "handlebars": ([{"namespace": "a{{b", "name": "b"}], "{{"),
    }
    for label, (lst, word) in bad.items():
        p = helm(root, {"foreignWorkloads": lst}, fail=True)
        da.check(p.returncode != 0 and word in (p.stderr or ""), f"a bad entry fails the render: {label} (names {word!r})")
    # an entry that nothing uses is still checked
    p = helm(root, {"foreignWorkloads": [{"namespace": "a("}], "alerts": []}, fail=True)
    da.check(p.returncode != 0, "a bad entry fails even when no alert carries the marker")

    # ---------------- 2. run
    def wh(lst):
        return helm(root, {"foreignWorkloads": lst})

    with da.DB(root) as db:
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(minutes=1)

        def count(alert, rows, w):
            db.load(rows)
            return db.count(w)

        main_where = {n: with_list[n]["where"] for n in MARKED}
        for n in MARKED:
            w = main_where[n]
            # control: the same row counts when no entry applies
            da.check(count(n, [event(now, n, "tenant-x", "plain-pod")], w) >= 1, f"{n}: control, an ordinary pod's event counts")
            da.check(count(n, [event(now, n, VC_NS, SYNCED)], w) == 0, f"{n} (1): a synced pod's event is left out")
            da.check(count(n, [event(now, n, VC_NS, SYNCED)], base[n]["where"]) >= 1, f"{n} (6): the same event counts with no list")
            da.check(count(n, [event(now, n, VC_NS, "a-0")], w) >= 1, f"{n} (2): the control plane pod in the same namespace still fires")
            da.check(count(n, [event(now, n, VC_NS, "a-etcd-0")], w) >= 1, f"{n} (2): an etcd pod in the same namespace still fires")
            da.check(count(n, [event(now, n, "tenant-other", SYNCED)], w) >= 1, f"{n} (3): the same name in another namespace fires")
            da.check(count(n, [event(now, n, VC_NS, "web-app-x-default")], w) >= 1, f"{n} (4): one -x- only fires")
            da.check(count(n, [event(now, n, VC_NS, "a-x-b-x-c")], w) == 0, f"{n} (4): the shortest form that matches is left out")
            da.check(count(n, [event(now, n, None, SYNCED)], w) >= 1, f"{n} (5): no namespace fires")
            da.check(count(n, [event(now, n, "", SYNCED)], w) >= 1, f"{n} (5): an empty namespace fires")
            da.check(count(n, [event(now, n, VC_NS, None)], w) >= 1, f"{n} (5): no name fires")
            da.check(count(n, [event(now, n, VC_NS, "")], w) >= 1, f"{n} (5): an empty name fires")
            da.check(count(n, [event(now, n, None, None)], w) >= 1, f"{n} (5): neither fires")
            # a mix: left-out and kept rows together count only the kept
            mixed = [event(now, n, VC_NS, SYNCED), event(now, n, VC_NS, "a-0"), event(now, n, VC_NS, SYNCED + "2")]
            da.check(count(n, mixed, w) == 1, f"{n}: two synced events and one control plane event count 1")

        # (5) under patterns that match everything, a row without a namespace or a name is still never left out
        all_w = wh([{"namespace": ".*", "name": ".*"}])
        for n in MARKED:
            w = all_w[n]["where"]
            da.check(count(n, [event(now, n, None, SYNCED)], w) >= 1, f"{n} (5): '.*' and '.*', no namespace: fires")
            da.check(count(n, [event(now, n, VC_NS, None)], w) >= 1, f"{n} (5): '.*' and '.*', no name: fires")
            da.check(count(n, [event(now, n, "a", "b")], w) == 0, f"{n} (5): '.*' and '.*' leave out every object that has both")

        # (7) a pattern that matches only partly, and two entries that do not mix
        part = wh([{"namespace": "vcluster", "name": ".*"}])
        two = wh([{"namespace": "vcluster-a", "name": "pod-a"}, {"namespace": "vcluster-b", "name": "pod-b"}])
        for n in MARKED:
            da.check(count(n, [event(now, n, VC_NS, "p")], part[n]["where"]) >= 1, f"{n} (7): 'vcluster' does not match 'vcluster-a'")
            da.check(count(n, [event(now, n, "vcluster", "p")], part[n]["where"]) == 0, f"{n} (7): 'vcluster' matches 'vcluster'")
            da.check(count(n, [event(now, n, "xvcluster", "p")], part[n]["where"]) >= 1, f"{n} (7): 'vcluster' does not match 'xvcluster'")
            da.check(count(n, [event(now, n, "vcluster-a", "pod-a")], two[n]["where"]) == 0, f"{n} (7): the first entry leaves its own pair out")
            da.check(count(n, [event(now, n, "vcluster-a", "pod-b")], two[n]["where"]) >= 1, f"{n} (7): entry 1's namespace with entry 2's name fires")
            da.check(count(n, [event(now, n, "vcluster-b", "pod-a")], two[n]["where"]) >= 1, f"{n} (7): entry 2's namespace with entry 1's name fires")
            da.check(count(n, [event(now, n, "vcluster-b", "pod-b")], two[n]["where"]) == 0, f"{n} (7): the second entry leaves its own pair out")

        # (8) escapes: a backslash and a quote reach ClickHouse as written
        esc = wh([{"namespace": "ns", "name": "a\\.b"}, {"namespace": "ns", "name": "it's"}])
        for n in MARKED:
            w = esc[n]["where"]
            da.check(count(n, [event(now, n, "ns", "a.b")], w) == 0, f"{n} (8): 'a\\.b' leaves out 'a.b'")
            da.check(count(n, [event(now, n, "ns", "axb")], w) >= 1, f"{n} (8): 'a\\.b' keeps 'axb' (the backslash was not lost)")
            da.check(count(n, [event(now, n, "ns", "it's")], w) == 0, f"{n} (8): a quote in a pattern matches the quote")
        # one alert's rows never reach another's where: a DELETED row stays out for the alert's own reason
        deleted = json.loads(event(now, "sre-pod-crashloop", "tenant-x", "p")["Body"])
        deleted["type"] = "DELETED"
        da.check(count("sre-pod-crashloop", [da.log_row(now, deleted, "", "k8s-events")], main_where["sre-pod-crashloop"]) == 0,
                 "a DELETED event still does not count")

    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
