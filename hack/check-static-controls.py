#!/usr/bin/env python3
"""The control of the static checks: break one thing per check and expect exactly that check red.

hack/run-static-checks.py is only worth its green if every entry of hack/static-checks.yaml can go red, and if a check that ran
nothing is not green. This script holds that, in four parts:

  1. THE MANIFEST. It is well formed (the runner's own validation); every `inputs` path and every script an entry runs exists; every
     script that the jobs it replaced ran (OLD_JOBS below, taken from the workflows of the change) is run by an entry whose `was` names
     that job; a script that ran with --self-test and without it needs both; no `helm unittest` floor is lower than the job's was.
     A check cannot go missing in the fold without this failing, and that is itself held: each entry is taken out in turn (on the
     list only) and the comparison must name it.
  2. THE RUNNER, on a small tree of its own: a check that fails is RED; one that prints nothing, or not its `expect`, or has no
     "Tests:" line, or fewer cases than its floor, is EMPTY; a missing script and a missing command are RED; a check that changes the
     tree is RED and the next one is judged on its own; two reds in one run are both shown; `only: pull_request` is skipped elsewhere.
  3. EVERY ENTRY, on a copy of the real tree (git worktree): (S) the script it runs is replaced by one that exits 3: exactly the entries
     that run that script are RED; (E) replaced by one that prints nothing and exits 0: exactly those are EMPTY; (I) the first of its
     `inputs` is replaced by garbage: that entry is RED. After each the copy is put back and must be clean.
  4. With --real-tree: the runner on the real tree first, every entry ok (what the workflow step does; the workflow runs it itself).

Run:  python3 hack/check-static-controls.py [--root DIR] [--real-tree]
Needs PyYAML and git. Exit 0 = every control held.
"""
import argparse
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("run_static_checks", HERE / "run-static-checks.py")
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)

# The scripts and helm unittest suites that each job replaced ran (read from the workflows before they were removed).
OLD_JOBS = {
    "check-chart-tags.yaml/chart-tags": [
        "tests/chart-tags.py",
        "hack/chart-tags.py",
    ],
    "check-clickhouse-image-pin.yaml/pin": [
        "tests/clickhouse-image-pin.py",
        "tests/chart-images.py",
    ],
    "check-clickstack-render.yaml/render": [
        "tests/clickstack-render.py",
        "tests/no-published-passwords.py",
    ],
    "check-container-logs-gate.yaml/gate": [
        "tests/container-logs-gate.py",
        "tests/default-alerts-customise.py",
        "tests/volume-alerts-render.py",
    ],
    "check-public-text.yaml/public-text": [
        "tests/public-text-check.py",
        "hack/public-text-check.py",
    ],
    "check-retracted-versions.yaml/retracted": [
        "tests/retracted-versions-refusal.py",
        "tests/retracted-versions.py",
    ],
    "check-slo-defaults.yaml/compare": [
        "tests/slo-defaults.py",
        "unittest:charts/krateo-observability",
        "unittest:charts/clickhouse-operator",
    ],
    "check-sse-proxy-render.yaml/render": [
        "hack/check-sse-proxy-render.py",
    ],
    "check-vendored-subcharts.yaml/vendored": [
        "hack/check-vendored-subcharts.py",
        "hack/check-vendored-subcharts.py --self-test",
        "sh:vendored-archives-tracked",
    ],
    "check-audit-verify.yaml/store-backup-unit": [
        "unittest:charts/krateo-store-backup",
        "charts/krateo-store-backup/tests/schema-typed.py",
        "charts/krateo-store-backup/tests/pathstyle-render.py",
    ],
    "check-browser-resource.yaml/page-monitor-render": [
        "hack/check-page-monitor-render.py",
    ],
    "check-certificate-expiry-alert.yaml/probe-unit": [
        "unittest:charts/krateo-certificate-probe",
        "charts/krateo-certificate-probe/tests/schema-typed.py",
    ],
    "check-certificate-expiry-alert.yaml/postgres-backup-check-unit": [
        "unittest:charts/krateo-postgres-backup-check",
        "charts/krateo-postgres-backup-check/tests/schema-typed.py",
    ],
    "check-definition-alerts.yaml/reasons": [
        "tests/check-cd-ready-reasons.py",
        "hack/check-cd-ready-reasons.py",
    ],
    "check-helm4-render.yaml/render": [
        "tests/helm4-render.py",
        "tests/reports-to-makers-render.py",
        "tests/collector-helm4-render.py",
        "tests/collector-clickhouse-tls-render.py",
        "tests/clickhouse-client-tls-render.py",
        "tests/hyperdx-tls-render.py",
        "tests/tenant-shipper-render.py",
    ],
    "check-llm-usage-writer.yaml/unittest": [
        "tests/llm-usage-writer-schema.py",
        "unittest:charts/krateo-llm-usage-writer",
    ],
    "check-portal-rollups.yaml/unittest": [
        "unittest:charts/krateo-portal-rollup",
    ],
    "check-slo-rollup.yaml/unittest": [
        "unittest:charts/krateo-slo-rollup",
    ],
    "check-tenant-shipper.yaml/render": [
        "tests/tenant-shipper-render.py",
    ],
    # Steps of a job that stays: these came out of it, the others are still there.
    "lint.yaml/lint": [
        "hack/check-test-ports.py",
        "hack/check-test-ports.py --self-test",
        "tests/free-ports-test.py",
        "hack/check-early-readers.py",
        "hack/check-early-readers.py --self-test",
        "hack/check-test-docker-limit.py",
        "hack/check-test-docker-limit.py --self-test",
        "tests/docker-guard-test.py",
        "tests/fetch-url-test.py",
        "hack/check-tests-run.py",
        "hack/check-tests-run.py --self-test",
        "hack/check-service-account-fields.py",
        "hack/check-service-account-fields.py --self-test",
        "hack/check-ottl-set.py",
    ],
    # Never a workflow step: entries from the start.
    "added with the image pull registry test": [
        "tests/image-pull-registry-kind-tools/judge-selftest.sh",
    ],
    "added with the own-text check of the alerts": [
        "hack/check-alert-own-text.py",
        "hack/check-alert-own-text.py --self-test",
    ],
    "added with clickstack.hyperdx.config.EXTERNAL_API_RATE_LIMIT_MAX": [
        "tests/hyperdx-api-requests-render.py",
    ],
    "added with the maintenance sync's own name": [
        "tests/maintenance-sync-render.py",
    ],
}

# The least number of cases that a replaced job accepted from `helm unittest`; an entry's min_cases may be higher, never lower.
OLD_FLOORS = {
    "charts/krateo-llm-usage-writer": 73,
    "charts/krateo-portal-rollup": 10,
    "charts/krateo-slo-rollup": 8,
}

FAILS = []


def say(ok, what, detail=""):
    print(("ok    " if ok else "FAIL  ") + what + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    if not ok:
        FAILS.append(what)


def keys_of(entry):
    """What an entry runs, in the words of OLD_JOBS."""
    if "unittest" in entry:
        return {"unittest:" + entry["unittest"]["chart"]}
    mode = " --self-test" if "--self-test" in (entry.get("cmd") or []) else ""
    return {f + mode for f in rs.scripts_of(entry)} or {"sh:" + entry["id"]}


def lost_checks(entries):
    """What the replaced jobs ran and no entry of the list runs under that job's name."""
    by_job = {}
    for e in entries:
        by_job.setdefault(e["was"], set()).update(keys_of(e))
    return [f"{job}: {k}" for job, keys in OLD_JOBS.items() for k in keys if k not in by_job.get(job, set())]


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)


# ---------------------------------------------------------------- 1. the manifest

def part_manifest(root, entries):
    problems = rs.validate(entries)
    say(not problems, "the manifest is well formed", "; ".join(problems[:5]))
    missing = []
    for e in entries:
        for f in rs.scripts_of(e) + list(e.get("inputs", [])):
            if not (root / f).is_file():
                missing.append(f"{e['id']}: {f}")
    say(not missing, "every script an entry runs and every input it names exists", "; ".join(missing[:5]))
    lost = lost_checks(entries)
    say(not lost, f"every script of the {len(OLD_JOBS)} old places is run by an entry that names the place", "; ".join(lost[:5]))
    if not lost:
        unseen = [e["id"] for e in entries if e["was"] in OLD_JOBS and not lost_checks([x for x in entries if x is not e])]
        say(not unseen, "an entry of an old place that is taken out is noticed, each one in turn", ", ".join(unseen))
    floors = {e["unittest"]["chart"]: e["unittest"]["min_cases"] for e in entries if "unittest" in e}
    low = [f"{c}: {floors.get(c, 0)} < {n}" for c, n in OLD_FLOORS.items() if floors.get(c, 0) < n]
    say(not low, "no floor of helm unittest is lower than the replaced job's", "; ".join(low))
    return not problems


# ---------------------------------------------------------------- 2. the runner on a small tree of its own

def synthetic(entries_list, event="push", only=None):
    """Run the runner's functions on a throwaway git tree; return {id: result}."""
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        for cmd in (["init", "-q"], ["config", "user.email", "c@example.invalid"], ["config", "user.name", "control"]):
            git(root, *cmd)
        (root / "keep.txt").write_text("x\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "c")
        out = type("Sink", (), {"write": lambda self, s: 0, "flush": lambda self: None})()
        results = rs.run_all(entries_list, root, event, only, tree_check=True, out=out)
        return {r["id"]: r for r in results}


def ent(i, **kw):
    e = {"id": i, "title": "t " + i, "was": "x.yaml/j"}
    e.update(kw)
    return e


def part_runner():
    res = synthetic([
        ent("fine", sh="echo hello"),
        ent("fails", sh="echo boom; exit 1"),
        ent("silent", sh="true"),
        ent("wrong-text", sh="echo hello", expect="goodbye"),
        ent("right-text", sh="echo hello", expect="hell"),
        ent("no-command", cmd=["no-such-command-xyz"]),
        ent("no-script", cmd=["python3", "tests/not-there.py"]),
        ent("dirty", sh="echo x > new.txt; echo done"),
        ent("after-dirty", sh="echo hello"),
        ent("late", sh="exec sleep 5", timeout=1),
        ent("pr-only", sh="echo hello", only="pull_request"),
        ent("fails-too", sh="exit 4"),
    ])
    want = {"fine": "ok", "fails": "RED", "silent": "EMPTY", "wrong-text": "EMPTY", "right-text": "ok", "no-command": "RED", "no-script": "RED",
            "dirty": "RED", "after-dirty": "ok", "late": "RED", "pr-only": "skipped", "fails-too": "RED"}
    for k, v in want.items():
        say(res.get(k, {}).get("status") == v, f"runner: {k} is {v}", str(res.get(k)))
    say("working tree" in res["dirty"]["reason"] and "new.txt" in res["dirty"]["reason"], "runner: the check that changed the tree is named with the file")
    say(res["fails"]["status"] == "RED" and res["fails-too"]["status"] == "RED", "runner: two reds in one run are both shown")
    res2 = synthetic([ent("pr-only", sh="echo hello", only="pull_request")], event="pull_request")
    say(res2["pr-only"]["status"] == "ok", "runner: a pull_request entry runs on a pull request")
    spec_ = {"chart": "charts/x", "min_cases": 5}
    cases = [
        ("", 0, "EMPTY", "no summary line"),
        ("Tests:       0 passed, 0 total\n", 0, "EMPTY", "no cases"),
        ("Tests:       3 passed, 3 total\n", 0, "RED", "fewer than the floor"),
        ("Tests:       4 passed, 6 total\n", 0, "RED", "some failed"),
        ("Tests:       6 passed, 6 total\n", 1, "RED", "exit code"),
        ("Tests:       6 passed, 6 total\n", 0, "ok", "enough cases"),
    ]
    for out_text, code, want_status, label in cases:
        got, _ = rs.judge_unittest(spec_, code, out_text)
        say(got == want_status, f"runner: helm unittest, {label}: {want_status}", got)
    bad = rs.validate([ent("a", sh="x"), ent("a", sh="x"), {"id": "B", "title": "t"}, ent("c", sh="x", cmd=["y"])])
    say(len(bad) >= 4, "runner: a manifest with a repeated id, a bad id, no `was`, two commands is refused", f"{len(bad)} problems")


# ---------------------------------------------------------------- 3. every entry, on a copy of the real tree

STUB_RED = {".py": "import sys\nsys.exit(3)\n", ".sh": "exit 3\n"}
STUB_QUIET = {".py": "pass\n", ".sh": ":\n"}


def run_runner(worktree, ids):
    out = pathlib.Path(tempfile.mkdtemp()) / "r.json"
    p = subprocess.run([sys.executable, str(HERE / "run-static-checks.py"), "--root", str(worktree), "--manifest", str(worktree / "hack/static-checks.yaml"),
                        "--only", ",".join(ids), "--json", str(out), "--event", "push"], capture_output=True, text=True)
    try:
        return {r["id"]: r for r in json.loads(out.read_text())}, p
    except (OSError, ValueError):
        return {}, p


def restore(worktree, path):
    git(worktree, "checkout", "--", path)
    dirty = git(worktree, "status", "--porcelain").stdout.strip()
    if dirty:
        say(False, "the copy is clean again", dirty[:200])
        raise SystemExit(1)


def part_entries(root, entries):
    with tempfile.TemporaryDirectory() as tmp:
        wt = pathlib.Path(tmp) / "tree"
        r = git(root, "worktree", "add", "--detach", "-q", str(wt), "HEAD")
        if r.returncode != 0:
            say(False, "a copy of the tree (git worktree) can be made", r.stderr.strip()[:200])
            return
        try:
            done = set()
            for e in entries:
                scripts = rs.scripts_of(e)
                if scripts and e.get("control_script") is not False:
                    f = scripts[0]
                    affected = sorted(x["id"] for x in entries if f in rs.scripts_of(x))
                    suffix = pathlib.Path(f).suffix
                    for label, stub, want in (("replaced by a script that fails", STUB_RED, "RED"),
                                              ("replaced by a script that prints nothing", STUB_QUIET, "EMPTY")):
                        if (f, want) in done:
                            continue
                        done.add((f, want))
                        (wt / f).write_text(stub[suffix])
                        got, p = run_runner(wt, affected)
                        bad = [i for i in affected if got.get(i, {}).get("status") != want]
                        say(not bad, f"{f} {label}: {', '.join(affected)} {want}", f"not {want}: {bad}; {p.stderr.strip()[:100]}")
                        restore(wt, f)
                if e.get("inputs"):
                    f = e["inputs"][0]
                    (wt / f).write_text("{{{ : ] garbage\n")
                    got, p = run_runner(wt, [e["id"]])
                    s = got.get(e["id"], {}).get("status")
                    say(s == "RED", f"{e['id']}: its input {f} corrupted is RED", f"{s}; {p.stderr.strip()[:100]}")
                    restore(wt, f)
                elif not rs.scripts_of(e):
                    say(e.get("control_script") is False, f"{e['id']}: runs no script of ours and says so (control_script: false)")
        finally:
            git(root, "worktree", "remove", "--force", str(wt))


def part_real(root, entries):
    p = subprocess.run([sys.executable, str(HERE / "run-static-checks.py"), "--root", str(root), "--event", "push"], capture_output=True, text=True)
    tail = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    say(p.returncode == 0, "the runner on the real tree: every entry ok", tail)
    print(p.stdout[-3000:])


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--real-tree", action="store_true")
    a = ap.parse_args(argv)
    root = pathlib.Path(a.root).resolve()
    entries = rs.load_manifest(root / "hack" / "static-checks.yaml")
    ok = part_manifest(root, entries)
    part_runner()
    if ok:
        if a.real_tree:
            part_real(root, entries)
        part_entries(root, entries)
    print(f"check-static-controls: {len(entries)} entries, {len(FAILS)} control(s) failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
