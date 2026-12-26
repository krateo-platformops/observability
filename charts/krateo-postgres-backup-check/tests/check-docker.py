#!/usr/bin/env python3
"""Runs files/check.sh and files/evaluate.jq in the chart's own image against hand-written Clusters and ObjectStores served by a
fake kubectl, asserts every line, then runs the same cases against MUTANTS of the two files: each mutant must make the cases FAIL,
so every case is shown to see what it claims to. A mutant whose text is not in the file exactly once is VOID and fails the run.
Two of the mutants are the ones that matter most: a check that treats `unknown` as ok, and one that reads the Cluster's own
(deprecated, never set for plugins) backup field for a plugin database.

Needs docker and network access to pull the image. Usage: python3 check-docker.py
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import sys as _sys, pathlib as _pathlib  # noqa: E401,E402
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parents[3] / "tests"))  # noqa: E402
import docker_guard  # noqa: E402,F401  (every docker call has a time limit and says where it stopped)

HERE = os.path.dirname(os.path.abspath(__file__))
CHART = os.path.dirname(HERE)
FILES = os.path.join(CHART, "files")
NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
PLUGIN = "barman-cloud.cloudnative-pg.io"


def image():
    m = re.search(r"repository:\s*(\S+)\s*\n\s*tag:\s*\"([^\"]*@sha256:[0-9a-f]{64})\"", open(os.path.join(CHART, "values.yaml")).read())
    if not m:
        sys.exit("FAIL: no digest-pinned image in values.yaml")
    return "%s:%s" % (m.group(1), m.group(2))


def ago(hours):
    return (NOW - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def cluster(ns, name, created=500, plugin=None, server=None, intree=None, status=None, enabled=None, noarch=False):
    spec = {}
    if plugin is not None:
        p = {"name": PLUGIN, "isWALArchiver": True, "parameters": {"barmanObjectName": plugin}}
        if server:
            p["parameters"]["serverName"] = server
        if enabled is False:
            p["enabled"] = False
        spec["plugins"] = [p]
    if intree is not None:
        spec["backup"] = {"barmanObjectStore": {"destinationPath": "s3://example"}}
    st = dict(status or {})
    if not noarch:
        st.setdefault("conditions", archiving(True)["conditions"])   # a healthy Cluster reports the condition
    return {"metadata": {"namespace": ns, "name": name, "creationTimestamp": ago(created)}, "spec": spec, "status": st}


def store(ns, name, windows=None):
    o = {"metadata": {"namespace": ns, "name": name}}
    if windows is not None:
        o["status"] = {"serverRecoveryWindow": windows}
    return o


def win(success=None, failed=None, raw=None):
    w = {}
    if success is not None:
        w["lastSuccessfulBackupTime"] = ago(success)
    if failed is not None:
        w["lastFailedBackupTime"] = ago(failed)
    if raw:
        w.update(raw)
    return w


def archiving(ok, since_minutes=None, raw_time=None):
    """The ContinuousArchiving condition; since_minutes = how long ago it changed, raw_time = a lastTransitionTime written as it is (to test an unreadable one)."""
    c = {"type": "ContinuousArchiving", "status": "True" if ok else "False"}
    if since_minutes is not None:
        c["lastTransitionTime"] = (NOW - datetime.timedelta(minutes=since_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if raw_time is not None:
        c["lastTransitionTime"] = raw_time
    return {"conditions": [c]}


CONFIG = {"maxAgeHours": 26, "graceHours": None,
          "exclude": [{"namespace": "a", "cluster": "excluded", "reason": "a throwaway database"}],
          "overrides": [{"namespace": "a", "cluster": "weekly", "maxAgeHours": 192, "reason": "weekly base backup plus a day"}]}

MAIN_CLUSTERS = [
    cluster("a", "ok", plugin="st-ok"),
    cluster("a", "stale", plugin="st-stale"),
    cluster("a", "never-empty", plugin="st-empty"),
    cluster("a", "never-noentry", plugin="st-noentry"),
    cluster("a", "young", created=2, plugin="st-young"),
    cluster("a", "failed", plugin="st-failed"),
    cluster("a", "recovered", plugin="st-recovered"),
    cluster("a", "archiving", plugin="st-arch", status=archiving(False)),
    cluster("a", "archiving-ok", plugin="st-arch-ok", status=archiving(True)),
    cluster("a", "nostore", plugin="st-missing"),
    cluster("a", "garbage", plugin="st-garbage"),
    cluster("a", "named", plugin="st-named", server="legacy"),
    # the Cluster's own field says "1 hour ago" (it is set for in-tree backups); the plugin's ObjectStore says there is none
    cluster("a", "deprecated", plugin="st-dep", status={"lastSuccessfulBackup": ago(1), "firstRecoverabilityPoint": ago(300)}),
    cluster("a", "weekly", plugin="st-weekly"),
    cluster("a", "daily", plugin="st-daily"),
    cluster("a", "excluded", plugin="st-ok"),
    cluster("a", "noarch", plugin="st-noarch", noarch=True),
    cluster("a", "noarch-young", created=0.5, plugin="st-noarch-young", noarch=True),
    # archiving_grace (60 minutes): a NEW database whose archiving failed from the start (storage login too narrow): the first base backup never finishes
    cluster("a", "newfail-late", created=3, plugin="st-newfail", status=archiving(False, since_minutes=170)),          # failing 170 min: archiving_failed, not young
    cluster("a", "newfail-early", created=0.4, plugin="st-newfail-early", status=archiving(False, since_minutes=24)),   # failing 24 min: still young
    cluster("a", "newfail-created", created=3, plugin="st-newfail-created", status=archiving(False, since_minutes=2000)),  # transition older than the Cluster: counted from creation (180 min)
    cluster("a", "newfail-recreated", created=0.5, plugin="st-newfail-recreated", status=archiving(False, since_minutes=2000)),  # created 30 min ago: from creation = 30 min: young
    cluster("a", "newfail-notime", created=3, plugin="st-newfail-notime", status=archiving(False)),                   # no lastTransitionTime: from creation (180 min): archiving_failed
    cluster("a", "newfail-notime-early", created=0.4, plugin="st-newfail-notime-early", status=archiving(False)),      # no time, created 24 min ago: young
    cluster("a", "newfail-badtime", created=3, plugin="st-newfail-badtime", status=archiving(False, raw_time="soon-ish")),  # unreadable time on a young database: unknown, never young
    cluster("a", "oldnever-failing", created=500, plugin="st-oldnever", status=archiving(False, since_minutes=300)),   # old, no backup, archiving failing long: archiving_failed, not never
    cluster("a", "oldnever-failing-short", created=500, plugin="st-oldnever-short", status=archiving(False, since_minutes=10)),  # failing 10 min only: never (a symptom, as before)
    cluster("a", "newok-young", created=3, plugin="st-newok", status=archiving(True, since_minutes=170)),               # archiving fine, no backup yet: young
    cluster("a", "noarch-backup-late", created=2, plugin="st-noarch-backup-late", noarch=True),                          # has a backup, silent 120 min (inside graceHours 26): unknown
    cluster("a", "noarch-young-late", created=2, plugin="st-noarch-young-late", noarch=True),                          # no condition for 120 min, no backup: unknown
    cluster("a", "noarch-young-early", created=0.4, plugin="st-noarch-young-early", noarch=True),                       # no condition for 24 min, no backup: young
    cluster("a", "failed-with-backup", created=500, plugin="st-fwb", status=archiving(False, since_minutes=5)),         # has a backup, failing 5 min: archiving_failed at once (unchanged)
    cluster("a", "future", plugin="st-future"),
    cluster("a", "ahead", plugin="st-ahead"),
    cluster("a", "disabled", plugin="st-ok", enabled=False),
    cluster("b", "intree-ok", intree=True, status={"lastSuccessfulBackup": ago(2)}),
    cluster("b", "intree-stale", intree=True, status={"lastSuccessfulBackup": ago(40)}),
    cluster("b", "intree-never", intree=True),
    cluster("b", "nobackup"),
    cluster("b", "nobackup-young", created=3),
    # no parameters at all: the plugin is on a Cluster but names no ObjectStore
    {"metadata": {"namespace": "b", "name": "noname", "creationTimestamp": ago(500)}, "spec": {"plugins": [{"name": PLUGIN, "parameters": {}}]}, "status": {}},
]
MAIN_STORES = [
    store("a", "st-ok", {"ok": win(3)}),
    store("a", "st-stale", {"stale": win(30)}),
    store("a", "st-empty", {"never-empty": {}}),
    store("a", "st-noentry"),
    store("a", "st-young", {}),
    store("a", "st-failed", {"failed": win(3, 1)}),
    store("a", "st-recovered", {"recovered": win(0.5, 1)}),
    store("a", "st-arch", {"archiving": win(3)}),
    store("a", "st-arch-ok", {"archiving-ok": win(3)}),
    store("a", "st-garbage", {"garbage": win(raw={"lastSuccessfulBackupTime": "yesterday-ish"})}),
    store("a", "st-named", {"named": win(900), "legacy": win(4)}),   # the entry under the server name counts, the one under the cluster name does not
    store("a", "st-dep", {"deprecated": {}}),
    store("a", "st-weekly", {"weekly": win(100)}),
    store("a", "st-daily", {"daily": win(100)}),
    store("a", "st-noarch", {"noarch": win(3)}),
    store("a", "st-noarch-young", {"noarch-young": win(1)}),
    store("a", "st-newfail", {}), store("a", "st-newfail-early", {}), store("a", "st-newfail-created", {}), store("a", "st-newfail-recreated", {}),
    store("a", "st-newfail-notime", {}), store("a", "st-newfail-notime-early", {}), store("a", "st-newfail-badtime", {}),
    store("a", "st-oldnever", {"oldnever-failing": {}}), store("a", "st-oldnever-short", {"oldnever-failing-short": {}}),
    store("a", "st-noarch-backup-late", {"noarch-backup-late": win(1)}),
    store("a", "st-newok", {}), store("a", "st-noarch-young-late", {}), store("a", "st-noarch-young-early", {}),
    store("a", "st-fwb", {"failed-with-backup": win(3)}),
    store("a", "st-future", {"future": win(-2)}),
    store("a", "st-ahead", {"ahead": win(-0.5)}),
]

# <scenario>: (clusters, stores, env, config, expectations)
SCEN = {}


def scenario(name, clusters, stores, env=None, config=None, evaluate=None):
    SCEN[name] = dict(clusters=clusters, stores=stores, env=env or {}, config=config or CONFIG, evaluate=evaluate)


scenario("main", MAIN_CLUSTERS, MAIN_STORES)
scenario("empty", [], [])
scenario("no-cnpg", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_NO_CNPG": "1"})
scenario("no-stores-kind", [cluster("a", "ok", plugin="st-ok"), cluster("b", "intree-ok", intree=True, status={"lastSuccessfulBackup": ago(2)})], [],
         env={"FAKE_NO_STORES_KIND": "1"})
scenario("discovery-fails", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_FAIL_DISCOVERY": "1"})
scenario("group-doc-fails", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_FAIL_GROUP_DOC": "1"})
scenario("stores-doc-fails", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_FAIL_STORES_DOC": "1"})
scenario("list-clusters-fails", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_LIST_CLUSTERS_FAILS": "1"})
scenario("list-stores-fails", MAIN_CLUSTERS, MAIN_STORES, env={"FAKE_LIST_STORES_FAILS": "1"})
scenario("paged", MAIN_CLUSTERS, MAIN_STORES)          # clusters.json gets a continue token below
scenario("garbage-list", MAIN_CLUSTERS, MAIN_STORES)   # clusters.json is not JSON below
scenario("bad-config", MAIN_CLUSTERS, MAIN_STORES)     # CONFIG_JSON is not JSON below
scenario("short-evaluator", MAIN_CLUSTERS, MAIN_STORES)  # an evaluator that drops a Cluster: the count must not pass
scenario("arch-grace-zero", [cluster("a", "early", created=0.4, plugin="st-newfail-early", status=archiving(False, since_minutes=24)),
                           cluster("a", "noarch", created=0.01, plugin="st-n", noarch=True)], [store("a", "st-newfail-early", {}), store("a", "st-n", {})],
         config=dict(CONFIG, archivingGraceMinutes=0))
scenario("arch-grace-long", [cluster("a", "late", created=3, plugin="st-newfail", status=archiving(False, since_minutes=170)),
                           cluster("a", "noarch", created=3, plugin="st-n", noarch=True)], [store("a", "st-newfail", {}), store("a", "st-n", {})],
         config=dict(CONFIG, archivingGraceMinutes=240))
scenario("no-grace", [cluster("a", "young", created=2, plugin="st-young")], [store("a", "st-young", {})], config=dict(CONFIG, graceHours=1))


def write_scenarios(root):
    for name, s in SCEN.items():
        d = os.path.join(root, name)
        os.makedirs(d)
        items = s["clusters"]
        doc = {"apiVersion": "v1", "kind": "List", "items": items, "metadata": {}}
        text = json.dumps(doc)
        if name == "paged":
            text = json.dumps({"items": items, "metadata": {"continue": "token"}})
        if name == "garbage-list":
            text = "not json {"
        open(os.path.join(d, "clusters.json"), "w").write(text)
        open(os.path.join(d, "stores.json"), "w").write(json.dumps({"apiVersion": "v1", "kind": "List", "items": s["stores"], "metadata": {}}))
        cfg = json.dumps(s["config"])
        if name == "bad-config":
            cfg = "{"
        open(os.path.join(d, "config.json"), "w").write(cfg)
        env = "".join("export %s=%s\n" % (k, v) for k, v in s["env"].items())
        if name == "short-evaluator":
            # the real program, then dropping the last line: fewer lines than Clusters served
            env += "export EVALUATE_JQ_OVERRIDE=/files/short.jq\n"
        open(os.path.join(d, "env"), "w").write(env)


def run_cases(img, files_dir):
    root = tempfile.mkdtemp(prefix="pbc-")
    try:
        os.chmod(root, 0o777)
        scen = os.path.join(root, "scen")
        os.makedirs(scen)
        write_scenarios(scen)
        for dp, dns, fns in os.walk(root):
            os.chmod(dp, 0o777)
            for f in fns:
                os.chmod(os.path.join(dp, f), 0o666)
        # the short evaluator lives beside the files so the container sees it at /files/short.jq
        fdir = os.path.join(root, "files")
        shutil.copytree(files_dir, fdir)
        src = open(os.path.join(files_dir, "evaluate.jq")).read()
        open(os.path.join(fdir, "short.jq"), "w").write(src.replace("| $items[]\n", "| $items[:-1][]\n"))
        cmd = ["docker", "run", "--rm", "-v", "%s:/scen" % scen, "-v", "%s:/files:ro" % fdir, "-v", "%s:/cases:ro" % HERE,
               "--entrypoint", "sh", img, "/cases/check-run.sh"]
        p = subprocess.run(cmd, capture_output=True, text=True)
        out = p.stdout + p.stderr
        res = {}
        for name in SCEN:
            d = os.path.join(scen, name, "out")
            try:
                res[name] = dict(rc=int(open(os.path.join(d, "rc")).read().strip()), stdout=open(os.path.join(d, "stdout")).read(),
                                 stderr=open(os.path.join(d, "stderr")).read())
            except OSError:
                res[name] = dict(rc=None, stdout="", stderr="no output: " + out[-400:])
        return res
    finally:
        shutil.rmtree(root, ignore_errors=True)


def lines_of(r):
    out = []
    for ln in r["stdout"].splitlines():
        try:
            out.append(json.loads(ln))
        except ValueError:
            out.append({"event": "NOT JSON: " + ln[:80]})
    return out


def assert_cases(res):
    fails = []

    def bad(msg):
        fails.append(msg)

    def run_of(name):
        runs = [x for x in lines_of(res[name]) if x.get("event") == "krateo.postgres.backup.run"]
        if len(runs) != 1:
            bad("%s: %d run lines, want exactly 1" % (name, len(runs)))
            return {}
        return runs[0]

    def checks_of(name):
        return {(x["namespace"], x["cluster"]): x for x in lines_of(res[name]) if x.get("event") == "krateo.postgres.backup.check"}

    # every line of every scenario is JSON, from a known event
    for name in SCEN:
        for x in lines_of(res[name]):
            if x.get("event") not in ("krateo.postgres.backup.check", "krateo.postgres.backup.run"):
                bad("%s: stdout holds something else than the two event lines: %s" % (name, x.get("event")))
        run_of(name)

    m = checks_of("main")
    run = run_of("main")
    if res["main"]["rc"] != 0:
        bad("main: exit %s, want 0 (bad databases do not fail the run)" % res["main"]["rc"])
    want = {
        ("a", "ok"): "ok", ("a", "stale"): "stale", ("a", "never-empty"): "never", ("a", "never-noentry"): "never", ("a", "young"): "young",
        ("a", "failed"): "last_failed", ("a", "recovered"): "ok", ("a", "archiving"): "archiving_failed", ("a", "archiving-ok"): "ok",
        ("a", "nostore"): "unknown", ("a", "garbage"): "unknown", ("a", "named"): "ok", ("a", "deprecated"): "never", ("a", "weekly"): "ok",
        ("a", "daily"): "stale", ("a", "excluded"): "excluded", ("a", "disabled"): "not_configured", ("b", "intree-ok"): "ok",
        ("b", "intree-stale"): "stale", ("b", "intree-never"): "never", ("b", "nobackup"): "not_configured", ("b", "nobackup-young"): "young",
        ("b", "noname"): "unknown", ("a", "noarch"): "unknown", ("a", "noarch-young"): "ok",
        ("a", "newfail-late"): "archiving_failed", ("a", "newfail-early"): "young", ("a", "newfail-created"): "archiving_failed", ("a", "newfail-recreated"): "young",
        ("a", "newfail-notime"): "archiving_failed", ("a", "newfail-notime-early"): "young", ("a", "newfail-badtime"): "unknown",
        ("a", "oldnever-failing"): "archiving_failed", ("a", "oldnever-failing-short"): "never", ("a", "newok-young"): "young",
        ("a", "noarch-young-late"): "unknown", ("a", "noarch-backup-late"): "unknown", ("a", "noarch-young-early"): "young", ("a", "failed-with-backup"): "archiving_failed", ("a", "future"): "unknown", ("a", "ahead"): "ok",
    }
    for k, v in want.items():
        got = m.get(k, {}).get("result")
        if got != v:
            bad("main %s/%s: result %s, want %s" % (k[0], k[1], got, v))
    if len(m) != len(MAIN_CLUSTERS):
        bad("main: %d check lines for %d Clusters" % (len(m), len(MAIN_CLUSTERS)))
    nbad = sum(1 for v in want.values() if v not in ("ok", "young", "excluded"))
    if run.get("checked") != len(MAIN_CLUSTERS) or run.get("bad") != nbad or run.get("result") != "success" or run.get("excluded") != 1 or run.get("young") != 7:
        bad("main: run line %s, want checked %d bad %d excluded 1 young 7 success" % (run, len(MAIN_CLUSTERS), nbad))
    # fields
    def f(k, key):
        return m.get(k, {}).get(key)
    if f(("a", "ok"), "source") != "plugin" or f(("a", "ok"), "limit_hours") != 26 or f(("a", "ok"), "age_hours") != 3.0:
        bad("main a/ok: source/limit/age wrong: %s" % m.get(("a", "ok")))
    if f(("b", "intree-ok"), "source") != "in_tree" or f(("b", "nobackup"), "source") != "none":
        bad("main: source of the in-tree and the unconfigured database")
    if f(("a", "weekly"), "limit_hours") != 192 or f(("a", "weekly"), "override_reason") != "weekly base backup plus a day" or f(("a", "daily"), "limit_hours") != 26:
        bad("main: the override must show in the line of its own database only")
    if f(("a", "excluded"), "reason") != "a throwaway database":
        bad("main: an excluded line carries its reason")
    if f(("a", "failed"), "last_failed") is None or f(("a", "failed"), "last_success") is None:
        bad("main a/failed: both times go into the line")
    gu = f(("a", "young"), "grace_until")
    if not gu or gu != (NOW - datetime.timedelta(hours=2) + datetime.timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ"):
        bad("main a/young: grace_until %s" % gu)
    if m.get(("a", "newfail-badtime"), {}).get("detail") != "archiving_time_unreadable" or m.get(("a", "noarch-young-late"), {}).get("detail") != "archiving_not_reported":
        bad("main: the detail of the two new unknown results in a young database")
    if f(("a", "newfail-late"), "archiving_since") != (NOW - datetime.timedelta(minutes=170)).strftime("%Y-%m-%dT%H:%M:%SZ"):
        bad("main a/newfail-late: archiving_since is the condition's time, got %s" % f(("a", "newfail-late"), "archiving_since"))
    if f(("a", "newfail-created"), "archiving_since") != (NOW - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"):
        bad("main a/newfail-created: a transition older than the Cluster counts from the Cluster's creation, got %s" % f(("a", "newfail-created"), "archiving_since"))
    if f(("a", "newfail-late"), "result") == "young" or f(("a", "newfail-late"), "grace_until") is not None:
        bad("main a/newfail-late: failing archiving must not read young")
    if f(("a", "recovered"), "last_failed") is None:
        bad("main a/recovered: an old failure stays in the line")
    if f(("a", "archiving"), "archiving") != "failed" or f(("a", "ok"), "archiving") != "ok" or f(("a", "noarch"), "archiving") != "not_reported" \
            or f(("a", "noarch-young"), "archiving") != "not_reported":
        bad("main: every line says what the archiving condition said (ok | failed | not_reported)")
    if m.get(("a", "noarch"), {}).get("detail") != "archiving_not_reported" or m.get(("a", "future"), {}).get("detail") != "time_in_future":
        bad("main: the detail of the two new unknown results")
    if f(("a", "ahead"), "age_hours") != 0.0:
        bad("main a/ahead: a success a little ahead of the clock is age 0, got %s" % f(("a", "ahead"), "age_hours"))
    if f(("a", "stale"), "age_hours") != 30.0:
        bad("main a/stale: age_hours %s" % f(("a", "stale"), "age_hours"))
    if m.get(("a", "nostore"), {}).get("detail") != "object_store_not_found" or m.get(("b", "noname"), {}).get("detail") != "no_object_store_name" \
            or m.get(("a", "garbage"), {}).get("detail") != "time_unreadable":
        bad("main: the reason of an unknown result is in the line")
    # a line that cannot say null
    if any(v is None for x in m.values() for v in x.values()):
        bad("main: a null value in a line (unknown fields must be left out)")

    r = run_of("empty")
    if res["empty"]["rc"] != 0 or r.get("result") != "success" or r.get("checked") != 0 or checks_of("empty"):
        bad("empty: %s rc %s" % (r, res["empty"]["rc"]))
    r = run_of("no-cnpg")
    if res["no-cnpg"]["rc"] != 0 or r.get("result") != "kinds_not_served" or checks_of("no-cnpg"):
        bad("no-cnpg: a cluster without databases is an answer, not an error: %s rc %s" % (r, res["no-cnpg"]["rc"]))
    r = run_of("no-stores-kind")
    c = checks_of("no-stores-kind")
    if res["no-stores-kind"]["rc"] != 0 or r.get("result") != "success" or c.get(("a", "ok"), {}).get("result") != "unknown" \
            or c.get(("b", "intree-ok"), {}).get("result") != "ok":
        bad("no-stores-kind: plugin database unknown (its ObjectStore cannot be there), in-tree one still judged: %s" % c)
    for name, detail in (("discovery-fails", "api_discovery"), ("group-doc-fails", "api_discovery"), ("stores-doc-fails", "api_discovery"), ("list-clusters-fails", "list_clusters"), ("list-stores-fails", "list_objectstores"),
                         ("paged", "list_paged"), ("garbage-list", "list_unreadable"), ("bad-config", "evaluate"), ("short-evaluator", "line_count")):
        r = run_of(name)
        if res[name]["rc"] != 1 or r.get("result") != "unknown" or r.get("detail") != detail or r.get("checked") != 0:
            bad("%s: want run unknown/%s, exit 1, checked 0; got %s rc %s" % (name, detail, r, res[name]["rc"]))
        if checks_of(name):
            bad("%s: check lines were written for a run that could not read everything" % name)
    c = checks_of("arch-grace-zero")
    if c.get(("a", "early"), {}).get("result") != "archiving_failed" or c.get(("a", "noarch"), {}).get("result") != "unknown":
        bad("arch-grace-zero: archivingGraceMinutes 0 judges failing and missing archiving at once: %s" % c)
    c = checks_of("arch-grace-long")
    if c.get(("a", "late"), {}).get("result") != "young" or c.get(("a", "noarch"), {}).get("result") != "young":
        bad("arch-grace-long: archivingGraceMinutes 240 keeps a 170 minute failure and a 180 minute silence young: %s" % c)
    r = run_of("no-grace")
    c = checks_of("no-grace")
    if c.get(("a", "young"), {}).get("result") != "never":
        bad("no-grace: graceHours 1 and a Cluster 2 hours old with no backup is never, got %s" % c)
    return fails


def replace_once(text, old, new):
    return text.replace(old, new, 1) if text.count(old) == 1 else None


MUTANTS = [
    ("evaluate.jq", "an unreadable object store is ok", '{result: "unknown", detail: $t.err}', '{result: "ok", detail: $t.err}'),
    ("evaluate.jq", "an unreadable time is ok", '{result: "unknown", detail: "time_unreadable"}', '{result: "ok", detail: "time_unreadable"}'),
    ("evaluate.jq", "a plugin database reads the Cluster's deprecated field",
     "{succ: ($w.lastSuccessfulBackupTime | ts), fail: ($w.lastFailedBackupTime | ts)}", "{succ: ($cl.status.lastSuccessfulBackup | ts), fail: ($w.lastFailedBackupTime | ts)}"),
    ("evaluate.jq", "no backup at all is ok", 'else {result: "never"} end)', 'else {result: "ok"} end)'),
    ("evaluate.jq", "a missing archiving condition counts as archiving", 'if $arch == null then "not_reported"', 'if $arch == null then "ok"'),
    ("evaluate.jq", "a success in the future is fine", "$succ > ($now + 3600)", "false"),
    ("evaluate.jq", "an old backup is never stale", "($now - $succ) > ($limit * 3600)", "false"),
    ("evaluate.jq", "a failure after the last success is ignored", "($fail != null and $fail > $succ)", "false"),
    ("evaluate.jq", "a stopped WAL archive is ignored", 'elif $archiving == "failed" then {result: "archiving_failed"}', 'elif false then {result: "archiving_failed"}'),
    ("evaluate.jq", "failing archiving never beats young or never", 'if $archiving == "failed" and $archLong then {result: "archiving_failed"}', 'if false then {result: "archiving_failed"}'),
    ("evaluate.jq", "failing archiving counts from the condition only, never from the Cluster's creation", "(if ($created | known) and $created > $lt then $created else $lt end)", "$lt"),
    ("evaluate.jq", "a missing transition time counts from the creation as never", "elif ($created | known) then $created\n   else null end) as $since", "else null end) as $since"),
    ("evaluate.jq", "failing archiving beats young at once (no grace minutes)", "(($now - $since) > ($archGrace * 60))", "true"),
    ("evaluate.jq", "an unreadable archiving time is read as long failing", 'elif $lt == "bad" then "bad"', 'elif $lt == "bad" then $created'),
    ("evaluate.jq", "an unreadable archiving time on a young database stays young", 'elif $young and $archiving == "failed" and (($since | known) | not) then {result: "unknown", detail: "archiving_time_unreadable"}', 'elif false then {result: "unknown", detail: "archiving_time_unreadable"}'),
    ("evaluate.jq", "a silent young Cluster stays young for ever", 'elif $young and $notReportedLong then {result: "unknown", detail: "archiving_not_reported"}', 'elif false then {result: "unknown", detail: "archiving_not_reported"}'),
    ("evaluate.jq", "a missing condition is judged only after graceHours", "elif $notReportedLong then", 'elif ($archiving == "not_reported" and ($young | not)) then'),
    ("evaluate.jq", "the archiving grace minutes are ignored", "else $cfg.archivingGraceMinutes end) as $archGrace", "else 60 end) as $archGrace"),
    ("evaluate.jq", "the archiving time is not in the line", "archiving_since: (if ($since | known) then ($since | todate) else null end),", ""),
    ("evaluate.jq", "no grace period", "(($graceEnd != null) and ($now < $graceEnd))", "false"),
    ("evaluate.jq", "the override is ignored", "(if $override then $override.maxAgeHours else $default end)", "$default"),
    ("evaluate.jq", "the exclusion is ignored", '(if $excluded != null then {result: "excluded"}', '(if false then {result: "excluded"}'),
    ("evaluate.jq", "the server name is ignored", '| if . == "" then $name else . end', '| $name'),
    ("evaluate.jq", "an unconfigured database is ok", '(if $young then {result: "young"} else {result: "not_configured"} end)', '{result: "ok"}'),
    # The two discovery guards back each other up (an unreadable /apis gives an empty document, which the second guard also reports as unknown),
    # so removing one alone changes nothing a user can see. Each mutant therefore turns a failed read into an ANSWER, which is the fault that matters.
    ("check.sh", "a failed discovery reads as no groups", 'groups_json="$("${KUBECTL}" get --raw /apis)" || unknown "api_discovery"', 'groups_json="$("${KUBECTL}" get --raw /apis)" || groups_json=\'{"groups":[]}\''),
    ("check.sh", "an unreadable discovery document reads as a kind that is not served", 'served postgresql.cnpg.io clusters; rc=$?\n[ "${rc}" -eq 2 ] && unknown "api_discovery"\n', 'served postgresql.cnpg.io clusters; rc=$?\n[ "${rc}" -eq 2 ] && rc=1\n'),
    ("check.sh", "an unreadable ObjectStore group document reads as a kind that is not served", 'served barmancloud.cnpg.io objectstores; rc=$?\n[ "${rc}" -eq 2 ] && unknown "api_discovery"\n', 'served barmancloud.cnpg.io objectstores; rc=$?\n[ "${rc}" -eq 2 ] && rc=1\n'),
    ("check.sh", "a failed Cluster list is ignored", '|| unknown "list_clusters"', "|| :"),
    ("check.sh", "a failed ObjectStore list is ignored", '|| unknown "list_objectstores"', "|| :"),
    ("check.sh", "a paged list is accepted", '[ -z "$(jq -r \'.metadata.continue // ""\' "${WORK_DIR}/clusters.json")" ] || unknown "list_paged"', ":"),
    ("check.sh", "an unreadable list is accepted", 'jq -e \'(.items | type) == "array"\' "${WORK_DIR}/${f}.json" >/dev/null 2>&1 || unknown "list_unreadable"', ":"),
    ("check.sh", "fewer lines than Clusters are accepted", '[ "${lines}" = "${served_count}" ] || unknown "line_count"', ":"),
    ("check.sh", "a cluster without the kind is an error", 'run_line kinds_not_served 0 0 0 0 ""; exit 0', 'unknown "no_kind"'),
    ("check.sh", "a failed evaluation is ignored", '>"${WORK_DIR}/lines.json" || unknown "evaluate"', '>"${WORK_DIR}/lines.json" || :'),
    ("check.sh", "unknown exits 0", 'unknown() { run_line unknown 0 0 0 0 "$1"; exit 1; }', 'unknown() { run_line unknown 0 0 0 0 "$1"; exit 0; }'),
]


def main():
    img = image()
    print("image:", img)
    subprocess.run(["docker", "pull", "-q", img], check=True, capture_output=True)
    res = run_cases(img, FILES)
    fails = assert_cases(res)
    for x in fails:
        print("FAIL:", x)
    print("the cases against the chart's own files:", "ALL PASSED" if not fails else "%d FAILED" % len(fails))
    if fails:
        for name in SCEN:
            if res[name]["rc"] is None or "no output" in res[name]["stderr"]:
                print("--- %s: %s" % (name, res[name]["stderr"][:400]))
        sys.exit(1)
    void = survived = 0
    for fname, label, old, new in MUTANTS:
        d = tempfile.mkdtemp(prefix="pbm-")
        try:
            for fn in os.listdir(FILES):
                shutil.copy(os.path.join(FILES, fn), d)
            text = open(os.path.join(d, fname)).read()
            mutated = replace_once(text, old, new)
            if mutated is None:
                print("VOID mutant (its text is not in %s exactly once): %s" % (fname, label))
                void += 1
                continue
            open(os.path.join(d, fname), "w").write(mutated)
            r = run_cases(img, d)
            mf = assert_cases(r)
            if mf:
                print("caught: %-62s (%d case(s) failed)" % (label, len(mf)))
            else:
                print("SURVIVED: %s" % label)
                survived += 1
        finally:
            shutil.rmtree(d, ignore_errors=True)
    if void or survived:
        print("%d void, %d survived" % (void, survived))
        sys.exit(1)
    print("ALL MUTANTS CAUGHT (%d)" % len(MUTANTS))


if __name__ == "__main__":
    main()
