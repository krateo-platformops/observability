#!/usr/bin/env python3
"""The name of the maintenance-window sync's CronJob, and the alert that waits for the event of its Job (no docker, no cluster).

1. Kubernetes takes at most 52 characters for the name of a CronJob. The name is <release>-maintenance-sync: the length of the namespace does not matter, a release name
   of 35 characters renders uncut, one of 36 is refused at render, by a sentence with the name, its length, what fits and the way out; with maintenanceSync.enabled=false
   nothing is refused. The ClusterRole and its binding carry the namespace, so two releases in one cluster do not share them.
2. sre-kubernetes-events-missing has two forms (docs/alerts.md): where the sync starts a Job at least every 10 minutes it is in the core tier and counts the event of that Job;
   otherwise it counts any event and is in the extended tier. The name in the alert is the name of the CronJob that renders beside it.
3. No token is left in a rendered text, and the lengths stay inside what the Alert CRD (runbook 3072) and HyperDX (both texts 4096) take, at the longest name too.

Run: python3 tests/maintenance-sync-render.py [repo-root]     Needs helm, PyYAML. Exit 0 = passed.
"""
import pathlib
import re
import subprocess
import sys

import yaml

CHART, NS, REL, ALERT = "charts/krateo-observability", "krateo-system", "krateo-observability", "sre-kubernetes-events-missing"
FAILS = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg, flush=True)
    if not ok:
        FAILS.append(msg)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()

    def helm(rel=REL, ns=NS, *extra):
        return subprocess.run(["helm", "template", rel, str(root / CHART), "-n", ns, *extra], capture_output=True, text=True)

    def docs(*extra, rel=REL, ns=NS):
        r = helm(rel, ns, *extra)
        if r.returncode:
            raise SystemExit(f"FAIL helm template {rel} {extra}: {r.stderr[-400:]}")
        return [d for d in yaml.safe_load_all(r.stdout) if d]

    def cron(ds):
        return [d["metadata"]["name"] for d in ds if d["kind"] == "CronJob" and d["metadata"]["name"].endswith("-maintenance-sync")]

    def alert(ds):
        return next((d["spec"] for d in ds if d["kind"] == "Alert" and d["metadata"]["name"] == ALERT), None)

    print("== 1. the name")
    name = f"{REL}-maintenance-sync"
    check(cron(docs()) == [name] and len(name) == 37, f"{REL} in {NS}: {name}, {len(name)} characters")
    for n in (30, 60):
        check(cron(docs(ns="n" * n)) == [name], f"a namespace of {n} characters: it renders, under the same name")
    fits, over = "r" * 35, "r" * 36
    long = f"{fits}-maintenance-sync"
    at52 = docs(rel=fits)
    check(len(long) == 52 and cron(at52) == [long], "52 characters: it renders, uncut")
    r = helm(over)
    said = [f'"{over}-maintenance-sync"', "(53 characters)", "at most 52 for a CronJob", "at most 35 characters", "maintenanceSync.enabled=false"]
    check(r.returncode != 0 and all(s in r.stderr for s in said), f"53 characters: refused, with the name, its length, what fits and the way out (missing: {[s for s in said if s not in r.stderr]})")
    r = helm(over, NS, "--set", "maintenanceSync.enabled=false")
    check(r.returncode == 0, "53 characters with maintenanceSync.enabled=false: it renders, there is no CronJob to name")
    roles = [{(d["kind"], d["metadata"]["name"]) for d in docs(ns=n) if d["kind"] in ("ClusterRole", "ClusterRoleBinding") and d["metadata"]["name"].endswith("-maintenance-sync")} for n in (NS, "another")]
    check(roles[0] == {(k, f"{NS}-{REL}-maintenance-sync") for k in ("ClusterRole", "ClusterRoleBinding")} and len(roles[1]) == 2 and not roles[0] & roles[1],
          f"the ClusterRole and its binding carry the namespace: the same release name in another namespace has its own ({sorted(roles[1])})")

    print("\n== 2. the two forms of the alert")
    ext = ["--set", "defaultAlerts.extended=true"]
    jobs = "'SuccessfulCreate'"

    def on(schedule):
        return docs("--set-string", f"maintenanceSync.schedule={schedule}")
    for s in ("*/5 * * * *", "* * * * *", "*/1 * * * *", "*/10 * * * *"):
        a = alert(on(s))
        check(a is not None and jobs in a["where"] and f"'{name}-'" in a["where"] and f"= '{NS}'" in a["where"], f"schedule {s!r}: core, and it counts the event of {name}'s Jobs")
    for s in ("*/11 * * * *", "*/15 * * * *", "0 * * * *", "*/5 8-18 * * *", "*/0 * * * *"):
        a = alert(docs("--set-string", f"maintenanceSync.schedule={s}", *ext))
        check(alert(on(s)) is None and a is not None and jobs not in a["where"], f"schedule {s!r}: extended only, and it counts any event")
    for label, args in (("maintenanceSync.enabled=false", ["--set", "maintenanceSync.enabled=false"]), ("schemaApplier.enabled=false", ["--set", "schemaApplier.enabled=false"]),
                        ("clickstack.clickhouse.enabled=false", ["--set", "clickstack.clickhouse.enabled=false"])):
        ds = docs(*args, *ext)
        check(alert(docs(*args)) is None and jobs not in alert(ds)["where"] and not cron(ds), f"{label}: no sync, so extended only, and it counts any event")
    check(name + "-" in f"{NS}-{REL}-maintenance-sync-29700000" and f"'{name}-') > 0" in alert(docs())["where"] and "startsWith" not in alert(docs())["where"],
          "the name may stand anywhere in the Job's name, so the Jobs of the earlier name <namespace>-<release>-maintenance-sync count too")
    check(alert(docs("--set", f"defaultAlerts.disabled={{{ALERT}}}")) is None, "it can be disabled by name")
    check(alert(docs(*ext))["where"] == alert(docs())["where"], "the extended set renders the same alert, once")

    print("\n== 3. the texts")
    for label, ds, n in (("37 characters", docs(), name), ("52 characters", at52, long)):
        a = alert(ds)
        texts = {k: a.get(k) or "" for k in ("where", "description", "runbook")}
        left = {k: re.findall(r"%[A-Z_]+%", v) for k, v in texts.items() if re.search(r"%[A-Z_]+%", v)}
        check(not left and all(n in v for v in texts.values()), f"{label}: the CronJob's name is in the where, the description and the runbook, and no token is left ({left})")
        d, b = len(texts["description"]), len(texts["runbook"])
        check(b <= 3072 and d + 2 + b <= 4096, f"{label}: runbook {b} characters of 3072, both texts {d + 2 + b} of 4096")
    print(f"\n{len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
