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
   (10) entries with the same name and exceptName share one term: the same rows count as with one term per entry; a namespace that is not listed
       fires, also one that only begins like a listed one (tenant-a, tenant-ab), in both directions

3. The length of a condition: HyperDX refuses more than 10,000 characters. With the list the chart renders up to 9,000 and refuses above, by the
   alert's name; without it, up to 10,000. (tests/ has no HyperDX; the limit was measured on 2.46.0.)

Run: python3 tests/foreign-workloads-docker.py [repo-root]       (needs Docker and Helm, like definition-alerts-docker.py)
Exit 0 = every expectation held, 1 = at least one did not.
"""
import datetime as dt
import hashlib
import re
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import line_source  # noqa: E402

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
VOLUME = "sre-volume-attach-failure"
OOM = "sre-pod-oomkilled"   # its where holds the clause twice: for the event, and for the container's metrics (tests/container-memory-limit-docker.py)
LINES = {"sre-krateo-composition-observe-failure", "sre-krateo-provider-connection-failure"}
# the kubelet's own wording (kubernetes v1.32.2: pkg/volume/util/operationexecutor generateVolumeMsg "%v for volume %q %v" with ": <err>"; pkg/kubelet/kubelet.go "Unable to attach or mount volumes: %v";
# volume_manager.go "unmounted volumes=%v, unattached volumes=%v, failed to process volumes=%v: %w"); the pull25 run reads the same rows from a real node
SECRET_MISSING = 'MountVolume.SetUp failed for volume "v" : secret "krateo-no-such-secret-25" not found'
CM_MISSING = 'MountVolume.SetUp failed for volume "v" : configmap "krateo-no-such-cm-25" not found'
GROUPED = 'Unable to attach or mount volumes: unmounted volumes=[v], unattached volumes=[v kube-api-access-x], failed to process volumes=[]: context deadline exceeded'
SYNCED = "web-app-5d8-x-default-x-a"
VC_NS = "vcluster-a"
ENTRY = {"namespace": "vcluster-.+", "name": ".+-x-.+-x-.+"}
# a host namespace of a customer: the customer's own workloads are left out, the programs we run INSIDE the customer's platform are not
EXC = {"namespace": "tenant-.+", "name": ".+-x-.+-x-.+", "exceptName": ".+-x-(krateo-system|kyverno|cert-manager)-x-.+"}
TN = "tenant-a"


def safe_concat(*parts):
    """vcluster v0.37.9 pkg/util/translate/translate.go SafeConcatName, written out: a join over 63 characters is cut to 52, then "-" and 10 hex digits
    of the SHA-256 of the whole; ".-" becomes "-"."""
    full = "-".join(parts)
    if len(full) > 63:
        digest = hashlib.sha256(full.encode()).hexdigest()
        return (full[0:52] + "-" + digest[0:10]).replace(".-", "-")
    return full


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
    base = {a["name"]: {**a, "where": line_source.fill(root, a.get("where", ""))} for a in values["alerts"]}

    # ---------------- 1. render
    marked = sorted(n for n, a in base.items() if a.get("skipsForeignWorkloads"))
    da.check(marked == sorted([*MARKED, VOLUME]), f"values.yaml: exactly the seven workload alerts and the volume alert carry skipsForeignWorkloads ({marked})")
    da.check(values["foreignWorkloads"] == [], "values.yaml: foreignWorkloads defaults to []")
    default = helm(root, {})
    written = {a["name"]: a.get("where", "") for a in values["alerts"]}

    def listed(n, entry):
        """The where of values.yaml with a list of this one entry (no exceptName), before the clause on the event is appended: a query on a container's metrics (sre-pod-oomkilled) holds the clause on its own names."""
        inner = f" AND NOT (namespace != '' AND name != '' AND ((match(namespace, '^(?:{entry['namespace']})$') AND match(name, '^(?:{entry['name']})$'))))"
        return line_source.fill(root, written[n].replace("%FOREIGN_LEFT_OUT%", inner))

    da.check([n for n in written if "%FOREIGN_LEFT_OUT%" in written[n]] == [OOM], f"values.yaml: only {OOM} also reads container metrics")
    explicit = helm(root, {"foreignWorkloads": []})
    da.check(default == explicit, "an explicit [] renders every Alert as the default does")
    for n in MARKED:
        a = default.get(n)
        da.check(a is not None and a["where"] == base[n]["where"] and a.get("description") == base[n].get("description"),
                 f"{n}: with no list, the where (its line tokens filled in) and the description are the bytes of values.yaml")
    with_list = helm(root, {"foreignWorkloads": [ENTRY]})
    lines = {n for n, a in base.items() if (a.get("fromContainerLogs") or {}).get("skipsForeignWorkloads")}   # they read the pod that wrote the line: tests/error-line-alerts-docker.py
    da.check(lines == LINES, f"values.yaml: exactly the two alerts on controllers' error lines carry the marker in their container-log form ({sorted(lines)})")
    da.check(all(with_list[n] == default[n] for n in default if n not in MARKED and n != VOLUME and n not in LINES), "every unmarked Alert renders the same with a list")
    for n in MARKED:
        w, d = with_list[n]["where"], with_list[n]["description"]
        da.check(w.startswith(listed(n, ENTRY) + " AND NOT ("), f"{n}: the clause is appended to the where, which is otherwise unchanged")
        da.check("defaultAlerts.foreignWorkloads" in d and ENTRY["namespace"] in d and ENTRY["name"] in d and d.startswith(base[n]["description"]),
                 f"{n}: the description names the entries and says rows are left out")
        da.check(len(d) + 2 + len(with_list[n].get("runbook", "")) <= 4096, f"{n}: description and runbook still fit HyperDX's 4096 characters")
    # the length of the list never stops the render: past 4096 characters (description, blank line, runbook) the description gives the number of entries; the where keeps them all
    def total(spec):
        return len(spec["description"]) + (2 + len(spec["runbook"]) if spec.get("runbook") else 0)

    def one(extra, n=OOM):
        """One entry whose name is `extra` characters long. A name that fills the text of another alert (some 3,700) is longer than the condition of sre-pod-oomkilled takes, which holds the list twice,
        so that alert is there only when it is the one looked at. How long a list may be is the part "the length of a condition" below."""
        return helm(root, {"foreignWorkloads": [{"namespace": "vcluster-.+", "name": "z" * extra}], "disabled": [] if n == OOM else [OOM]})

    probe = one(1)
    for n in [*MARKED, VOLUME]:
        if n == "sre-job-failed":   # its runbook grows with the list too: tests/job-failed-alert-docker.py
            continue
        room = 4096 - total(probe[n]) + 1
        under, over = one(room, n)[n], one(room + 1, n)[n]
        da.check(total(under) == 4096 and "z" * room in under["description"], f"{n}: a text of exactly 4096 characters names the entry")
        da.check(total(over) <= 4096 and "zzz" not in over["description"] and "one of the 1 entries of defaultAlerts.foreignWorkloads" in over["description"] and "left out" in over["description"],
                 f"{n}: one character more gives the number of entries ({total(over)} characters)")
        da.check("z" * (room + 1) in over["where"] and over.get("runbook") == under.get("runbook"), f"{n}: the where keeps the entry, the runbook does not change")
    many = [{"namespace": f"tenant-{i:03d}", "name": EXC["name"], "exceptName": EXC["exceptName"]} for i in range(200)]
    long_list = helm(root, {"foreignWorkloads": many})
    for n in [*MARKED, VOLUME]:
        s = long_list[n]
        da.check(total(s) <= 4096 and "one of the 200 entries" in s["description"] and "exceptName" in s["description"] and all(e["namespace"] in s["where"] for e in many) and len(s["where"]) <= 9000,
                 f"{n}: 200 entries render, the text fits ({total(s)}) and the where holds them all")
    da.check("the ones " + base[VOLUME]["skipsForeignWorkloadsNote"] in long_list[VOLUME]["description"], f"{VOLUME}: with 200 entries the description still says which rows are left out")
    with_exc = helm(root, {"foreignWorkloads": [EXC]})
    for n in MARKED:
        d = with_exc[n]["description"]
        da.check("except name" in d and EXC["exceptName"] in d and "exceptName" in d, f"{n}: with exceptName, the description names it")
        da.check("exceptName" not in with_list[n]["description"], f"{n}: without exceptName the description does not mention it")
        # an entry without exceptName renders the clause it rendered before the field existed (6a990cc); the run script also diffs a whole render against that commit
        ns_p, nm_p = ENTRY["namespace"], ENTRY["name"]
        old_clause = (f" AND NOT (JSONExtractString(Body, 'object', 'involvedObject', 'namespace') != '' AND JSONExtractString(Body, 'object', 'involvedObject', 'name') != '' AND "
                      f"((match(JSONExtractString(Body, 'object', 'involvedObject', 'namespace'), '^(?:{ns_p})$') AND match(JSONExtractString(Body, 'object', 'involvedObject', 'name'), '^(?:{nm_p})$'))))")
        da.check(with_list[n]["where"] == listed(n, ENTRY) + old_clause, f"{n}: an entry without exceptName renders exactly the 6a990cc clause")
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
        "empty exceptName": ([{"namespace": "a", "name": "b", "exceptName": ""}], "exceptName"),
        "blank exceptName": ([{"namespace": "a", "name": "b", "exceptName": " "}], "exceptName"),
        "exceptName not a string": ([{"namespace": "a", "name": "b", "exceptName": 5}], "exceptName"),
        "exceptName not a pattern": ([{"namespace": "a", "name": "b", "exceptName": "x("}], "x("),
        "exceptName without name": ([{"namespace": "a", "exceptName": "b"}], "name"),
        "exceptName twice": ([{"namespace": "a", "name": "b", "exceptName": "c"}, {"namespace": "a", "name": "b", "exceptName": "c"}], "twice"),
    }
    for label, (lst, word) in bad.items():
        p = helm(root, {"foreignWorkloads": lst}, fail=True)
        da.check(p.returncode != 0 and word in (p.stderr or ""), f"a bad entry fails the render: {label} (names {word!r})")
    # the length of a condition: the longest list that renders, and one entry more, per form of entry
    def longest(make):
        lo, hi = 1, 3000
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if helm(root, {"foreignWorkloads": [make(i) for i in range(mid)]}, fail=True).returncode == 0:
                lo = mid
            else:
                hi = mid
        return lo

    for form, make in (("namespaces of one group", lambda i: {**EXC, "namespace": f"tenant-{i:04d}"}), ("entries that share nothing", lambda i: {**EXC, "namespace": f"tenant-{i:04d}", "name": f"app-{i:04d}-.+"})):
        n = longest(make)
        fits = helm(root, {"foreignWorkloads": [make(i) for i in range(n)]})
        top = max(len(fits[a]["where"]) for a in [*MARKED, VOLUME, *LINES])
        p = helm(root, {"foreignWorkloads": [make(i) for i in range(n + 1)]}, fail=True)
        step = 24 if form.startswith("namespaces") else 480   # the longest condition is the one that holds the clause twice
        da.check(9000 - step <= top <= 9000 and p.returncode != 0 and "foreignWorkloads is too long" in p.stderr and OOM in p.stderr and str(n + 1) in p.stderr,
                 f"{form}: {n} entries render (the longest condition has {top} characters), {n + 1} are refused, with the alert's name")
    da.check(max(len(a.get("where", "")) for a in default.values()) <= 9000, "every default condition is far enough from the limit")
    plain = {"name": "x-long", "displayName": "x", "threshold": 1, "thresholdType": "above", "interval": "5m"}
    at = lambda k: helm(root, {"extraAlerts": [{**plain, "where": "Body = '" + "a" * (k - 9) + "'"}]}, fail=True)
    da.check(at(10000).returncode == 0, "a condition of 10,000 characters without the list renders")
    p = at(10001)
    da.check(p.returncode != 0 and "x-long" in p.stderr and "10001" in p.stderr, "one of 10,001 characters is refused, with the alert's name")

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


        # ---- the volume alert: a foreign pod that waits for a Secret or ConfigMap that does not exist is the customer's own fault; nothing else of a foreign pod, and nothing of ours, is left out
        vol_base = base[VOLUME]
        da.check(vol_base.get("skipsForeignWorkloadsWhere") and vol_base.get("skipsForeignWorkloadsNote"), f"{VOLUME}: carries the condition and its words")
        vdefault, vlist = default[VOLUME], with_list[VOLUME]
        da.check(vdefault["where"] == vol_base["where"] and vdefault.get("description") == vol_base.get("description"), f"{VOLUME}: with no list, the where (its line tokens filled in) and the description are the bytes of values.yaml")
        da.check(vlist["where"].startswith(vol_base["where"] + " AND NOT (") and vol_base["skipsForeignWorkloadsWhere"] in vlist["where"], f"{VOLUME}: the clause carries the condition inside the NOT")
        da.check(vlist["description"].startswith(vol_base["description"]) and "defaultAlerts.foreignWorkloads" in vlist["description"] and ENTRY["namespace"] in vlist["description"]
                 and "Secret or ConfigMap" in vlist["description"] and "a grouped row alone still count" in vlist["description"],
                 f"{VOLUME}: the description names the entries and what is left out")
        da.check(len(vlist["description"]) + 2 + len(vlist.get("runbook", "")) <= 4096, f"{VOLUME}: description and runbook still fit 4096 characters")

        def vevent(ts, ns, name, reason, message, uid="11111111-2222-3333-4444-555555555555"):
            inv = {"kind": "Pod", "uid": uid}
            if ns is not None:
                inv["namespace"] = ns
            if name is not None:
                inv["name"] = name
            f = (ts - dt.timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
            la = (ts - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            obj = {"type": "Warning", "reason": reason, "message": message, "count": 9, "firstTimestamp": f, "lastTimestamp": la, "involvedObject": inv,
                   "source": {"component": "kubelet", "host": "node-1"}}
            return da.log_row(ts, {"type": "MODIFIED", "object": obj}, "", "k8s-events")

        vw = vlist["where"]
        STORAGE = 'MountVolume.SetUp failed for volume "v" : mount failed: exit status 32'
        ATTACH = 'AttachVolume.Attach failed for volume "pvc-1" : rpc error: code = Internal desc = timeout'
        da.check(count(VOLUME, [vevent(now, "tenant-x", "plain-pod", "FailedMount", SECRET_MISSING)], vol_base["where"]) >= 1, f"{VOLUME}: control, the row counts with no list")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", SECRET_MISSING)], vol_base["where"]) >= 1, f"{VOLUME}: control, the foreign missing-Secret row counts with no list")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", SECRET_MISSING)], vw) == 0, f"{VOLUME} (a): foreign pod + missing Secret is left out")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", CM_MISSING)], vw) == 0, f"{VOLUME} (a): foreign pod + missing ConfigMap is left out")
        da.check(count(VOLUME, [vevent(now, "tenant-x", "plain-pod", "FailedMount", SECRET_MISSING)], vw) >= 1, f"{VOLUME} (b): an ordinary pod + missing Secret fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, "a-0", "FailedMount", SECRET_MISSING)], vw) >= 1, f"{VOLUME} (b): the control plane pod + missing Secret fires")
        da.check(count(VOLUME, [vevent(now, "tenant-other", SYNCED, "FailedMount", SECRET_MISSING)], vw) >= 1, f"{VOLUME} (b): the same name in another namespace fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedAttachVolume", ATTACH)], vw) >= 1, f"{VOLUME} (c): foreign pod + attach error fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedAttachVolume", SECRET_MISSING)], vw) >= 1, f"{VOLUME} (c): the reason must be FailedMount to be left out")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", STORAGE)], vw) >= 1, f"{VOLUME} (c): foreign pod + a storage mount error fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", 'MountVolume.SetUp failed for volume "v" : persistentvolumeclaim "c" not found')], vw) >= 1,
                 f"{VOLUME} (c): a missing claim is a storage problem and fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", 'MountVolume.SetUp failed for volume "v" : failed to fetch token: serviceaccounts "x" not found')], vw) >= 1,
                 f"{VOLUME} (c): another object kind 'not found' fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", 'note: MountVolume.SetUp failed for volume "v" : secret "x" not found')], vw) >= 1,
                 f"{VOLUME} (c): the wording must be the whole message")
        # (d) the kubelet groups the volumes of a pod into one row that names them and not the cause. It is left out for a foreign pod ONLY when the same pod also has a "not found" row
        # in the last 25 minutes; a volume that merely hangs gives that grouped row alone, and it counts.
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED)], vw) >= 1, f"{VOLUME} (d): a foreign pod with ONLY the grouped row fires (a hanging volume)")
        da.check(count(VOLUME, [vevent(now, "tenant-x", "plain-pod", "FailedMount", GROUPED)], vw) >= 1, f"{VOLUME} (d): the grouped row of an ordinary pod fires")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now, VC_NS, SYNCED, "FailedMount", SECRET_MISSING)], vw) == 0,
                 f"{VOLUME} (d): the grouped row of a foreign pod that also has a missing-Secret row is left out")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now, VC_NS, SYNCED, "FailedMount", CM_MISSING)], vw) == 0,
                 f"{VOLUME} (d): the same with a missing ConfigMap")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now, VC_NS, SYNCED + "2", "FailedMount", SECRET_MISSING)], vw) == 1,
                 f"{VOLUME} (d): a missing-Secret row of ANOTHER pod in the same namespace does not excuse the grouped row")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now - dt.timedelta(minutes=5), VC_NS, SYNCED, "FailedMount", SECRET_MISSING)], vw) == 0,
                 f"{VOLUME} (d): the pod's own missing-Secret row 5 minutes earlier still excuses the grouped row")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now - dt.timedelta(minutes=30), VC_NS, SYNCED, "FailedMount", SECRET_MISSING)], vw) >= 1,
                 f"{VOLUME} (d): a missing-Secret row 30 minutes old (past the 25-minute lookback) does not")
        da.check(count(VOLUME, [vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now, VC_NS, SYNCED, "FailedMount", SECRET_MISSING, uid="99999999-2222-3333-4444-555555555555")], vw) >= 1,
                 f"{VOLUME} (d): the same name with another uid (a recreated pod) does not excuse the grouped row")
        # (e) mixed: one foreign pod with a missing Secret AND a storage problem: the storage row keeps it on, the Secret row and the grouped row do not
        mixed = [vevent(now, VC_NS, SYNCED, "FailedMount", SECRET_MISSING), vevent(now, VC_NS, SYNCED, "FailedMount", GROUPED), vevent(now, VC_NS, SYNCED, "FailedMount", STORAGE)]
        da.check(count(VOLUME, mixed, vw) == 1, f"{VOLUME} (e): missing Secret + grouped row + storage error of one foreign pod count 1")
        da.check(count(VOLUME, mixed[:2], vw) == 0, f"{VOLUME} (e): missing Secret + grouped row alone count 0")
        # an exceptName keeps its own pods
        vexc = helm(root, {"foreignWorkloads": [EXC]})[VOLUME]["where"]
        da.check(count(VOLUME, [vevent(now, TN, "kc-x-krateo-system-x-a", "FailedMount", SECRET_MISSING)], vexc) >= 1, f"{VOLUME}: a krateo-system pod inside the customer's platform fires (exceptName)")
        da.check(count(VOLUME, [vevent(now, TN, SYNCED, "FailedMount", SECRET_MISSING)], vexc) == 0, f"{VOLUME}: the customer's own pod with exceptName set is left out")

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
        # (9) exceptName: the customer's own workloads are left out, our programs inside the customer's platform are not
        exc = wh([EXC])
        long_vc = "customer-platform-alpha-with-a-very-long-name-indeed"
        shown_both_ours = safe_concat("kc", "x", "krateo-system", "x", long_vc)
        shown_both_theirs = safe_concat("customer-app", "x", "default", "x", long_vc)
        hidden = safe_concat("inventory-service-backend-7d9f8c6b5-x7k2p", "x", "default", "x", "customer-platform-alpha")
        full_name = lambda pat, name: re.fullmatch(pat, name) is not None
        da.check(len(shown_both_ours) == 63 and len(shown_both_theirs) == 63 and len(hidden) == 63, "the cut names are 63 characters, computed as SafeConcatName does")
        da.check(full_name(EXC["name"], shown_both_ours) and full_name(EXC["name"], shown_both_theirs) and not full_name(EXC["name"], hidden),
                 "a cut name that still shows both -x- matches the entry; one that no longer shows them does not")
        da.check(full_name(EXC["exceptName"], shown_both_ours) and not full_name(EXC["exceptName"], shown_both_theirs),
                 "the inner namespace of a cut name that shows both -x- is still read (krateo-system yes, default no)")
        for n in MARKED:
            w = exc[n]["where"]
            da.check(count(n, [event(now, n, TN, "web-app-5d8-x-default-x-a")], w) == 0, f"{n} (9): the customer's pod in default is left out")
            for inner in ("krateo-system", "kyverno", "cert-manager"):
                da.check(count(n, [event(now, n, TN, f"kc-5d8-x-{inner}-x-a")], w) >= 1, f"{n} (9): the same kind of pod in {inner} inside the customer's platform fires")
            da.check(count(n, [event(now, n, TN, "krateo-system-x-default-x-a")], w) == 0, f"{n} (9): a pod named after it but in default is left out")
            for ours in ("a-0", "a-etcd-0", "a-etcd-snapshot-28912345-x7k2p", "a-edge-gateway-7d9f8c6b5-x7k2p"):
                da.check(count(n, [event(now, n, TN, ours)], w) >= 1, f"{n} (9): {ours} (control plane, etcd, snapshot or edge gateway) fires")
            da.check(count(n, [event(now, n, TN, shown_both_theirs)], w) == 0, f"{n} (9): a cut name that still shows both -x- and says default is left out")
            da.check(count(n, [event(now, n, TN, shown_both_ours)], w) >= 1, f"{n} (9): a cut name that still shows both -x- and says krateo-system fires")
            da.check(count(n, [event(now, n, TN, hidden)], w) >= 1, f"{n} (9): a cut name that no longer shows the inner namespace fires, on purpose")
            da.check(count(n, [event(now, n, "other", "kc-5d8-x-krateo-system-x-a")], w) >= 1, f"{n} (9): outside the tenant namespaces it fires anyway")
            da.check(count(n, [event(now, n, TN, None)], w) >= 1, f"{n} (9): no name fires")
            da.check(count(n, [event(now, n, TN, "web-app-5d8-x-default-x-a")], with_list[n]["where"]) >= 1, f"{n} (9): the first entry shape does not apply to tenant- namespaces")
        # an exception that belongs to its own entry only
        two_e = wh([{"namespace": "tenant-a", "name": ".+-x-.+-x-.+", "exceptName": ".+-x-kyverno-x-.+"}, {"namespace": "tenant-b", "name": ".+-x-.+-x-.+"}])
        for n in MARKED:
            da.check(count(n, [event(now, n, "tenant-b", "k-x-kyverno-x-b")], two_e[n]["where"]) == 0, f"{n} (9): an exception of entry 1 does not keep entry 2's pod")
            da.check(count(n, [event(now, n, "tenant-a", "k-x-kyverno-x-a")], two_e[n]["where"]) >= 1, f"{n} (9): entry 1's exception keeps its own pod")
        # (10) entries that share name and exceptName are one term. The same rows, one by one, against the condition written with one term per entry.
        def one_by_one(alert, lst):
            f = "JSONExtractString(Body, 'object', 'involvedObject', '%s')"
            q = lambda s: s.replace("\\", "\\\\").replace("'", "\\'")
            terms = [f"(match({f % 'namespace'}, '^(?:{q(e['namespace'])})$') AND match({f % 'name'}, '^(?:{q(e['name'])})$')"
                     + (f" AND NOT match({f % 'name'}, '^(?:{q(e['exceptName'])})$')" if e.get("exceptName") else "") + ")" for e in lst]
            return f"{base[alert]['where']} AND NOT ({f % 'namespace'} != '' AND {f % 'name'} != '' AND ({' OR '.join(terms)}))"

        X, K = ".+-x-.+-x-.+", ".+-x-kyverno-x-.+"
        lists = {
            "two namespaces, one group": ([{"namespace": "tenant-a", "name": X}, {"namespace": "tenant-b", "name": X}], 1),
            "a group, and an exceptName of its own": ([{"namespace": "tenant-a", "name": X}, {"namespace": "tenant-b", "name": X, "exceptName": K}, {"namespace": "tenant-c", "name": X}], 2),
            "the same exceptName, another name": ([{"namespace": "tenant-a", "name": X, "exceptName": K}, {"namespace": "tenant-b", "name": "web-.+", "exceptName": K}], 2),
            "an alternative inside a pattern": ([{"namespace": "tenant-a|tenant-c", "name": X}, {"namespace": "tenant-b", "name": X}], 1),
            "a flag stays with its own entry": ([{"namespace": "(?i)TENANT-A", "name": X}, {"namespace": "tenant-b", "name": X}], 2),
            "a flag behind a plain entry": ([{"namespace": "tenant-b", "name": X}, {"namespace": "(?i)TENANT-A", "name": X}, {"namespace": "TENANT-C", "name": X}], 2),
            "the same group name twice": ([{"namespace": "(?P<n>tenant-a)", "name": X}, {"namespace": "(?P<n>tenant-b)", "name": X}], 2),
            "a quoted part": ([{"namespace": "\\Qtenant-a\\E", "name": X}, {"namespace": "tenant-b", "name": X}], 2),
            "a backslash and a quote": ([{"namespace": "tenant\\-a", "name": "it's-x-a-x-b"}, {"namespace": "tenant-b", "name": "it's-x-a-x-b"}], 1),
        }
        spaces = ["tenant-a", "tenant-ab", "tenant-b", "tenant-c", "xtenant-a", "tenant-", "TENANT-B", "TENANT-C", "tenant-x", None]
        names = [SYNCED, "k-x-kyverno-x-a", "web-1", "a-0", "it's-x-a-x-b", None]
        for label, (lst, groups) in lists.items():
            r = wh(lst)
            for n in ("sre-pod-crashloop", "sre-job-failed"):
                w, o = r[n]["where"], one_by_one(n, lst)
                da.check(w.count("'involvedObject', 'namespace'), '^") - base[n]["where"].count("'involvedObject', 'namespace'), '^") == groups, f"{n} (10), {label}: {groups} term(s) for {len(lst)} entries")
                differ, left_out = [], 0
                for ns in spaces:
                    for nm in names:
                        a = count(n, [event(now, n, ns, nm)], w)
                        b = db.count(o)   # the same row
                        left_out += b == 0
                        if a != b:
                            differ.append((ns, nm, a, b))
                da.check(not differ and 0 < left_out < len(spaces) * len(names), f"{n} (10), {label}: {len(spaces) * len(names)} rows count as with one term per entry, {left_out} of them left out ({differ[:3]})")
        for listed, other in (("tenant-a", "tenant-ab"), ("tenant-ab", "tenant-a")):
            r = wh([{"namespace": listed, "name": X}, {"namespace": "tenant-z", "name": X}])
            for n in MARKED:
                w = r[n]["where"]
                da.check(count(n, [event(now, n, listed, SYNCED)], w) == 0 and count(n, [event(now, n, other, SYNCED)], w) >= 1 and count(n, [event(now, n, "tenant-x", SYNCED)], w) >= 1,
                         f"{n} (10): {listed} is left out, {other} and the unlisted tenant-x fire")

        # one alert's rows never reach another's where: a DELETED row stays out for the alert's own reason
        deleted = json.loads(event(now, "sre-pod-crashloop", "tenant-x", "p")["Body"])
        deleted["type"] = "DELETED"
        da.check(count("sre-pod-crashloop", [da.log_row(now, deleted, "", "k8s-events")], main_where["sre-pod-crashloop"]) == 0,
                 "a DELETED event still does not count")

    print(f"\n{da.FAILS} failure(s)")
    sys.exit(1 if da.FAILS else 0)


if __name__ == "__main__":
    main()
