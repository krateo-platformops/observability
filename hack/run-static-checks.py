#!/usr/bin/env python3
"""Run every static check listed in hack/static-checks.yaml, all of them, and show every red one.

The checks here need no docker and no kind cluster: they read the repository and render charts with helm. They used to be
about forty steps in nineteen jobs of their own, each on a runner of its own. One job runs them one after the other.

What it promises:
  - Every check runs, whatever the one before it did. The end of the output has one line per check
    (ok, RED, EMPTY or skipped, with the seconds) and one summary line; the exit code is 1 when any check is RED or EMPTY.
  - A check that ran nothing is not green. EMPTY means: exit 0 with no output, or output that does not match the entry's
    `expect` regex, or a `helm unittest` without its "Tests:" line or with fewer cases than the entry's floor.
    A script that is missing or a command that is not found is RED.
  - A check leaves the working tree as it found it (git status before and after, byte caches left out). One that does not is RED,
    named, so it cannot break the input of the next one.
  - `only: pull_request` entries are `skipped` on any other event. Skipped is counted in the last line, never silently dropped.

Manifest entry (hack/static-checks.yaml, key `checks`, a list):
  id        short unique name (lower case, digits, dashes)
  title     what it guards, one line
  was       the old workflow and job this step came from (history; the control keeps it honest)
  cmd       argv list           } exactly one of these three
  sh        a bash script       }
  unittest  {chart: charts/x, min_cases: N}   (runs `helm unittest <chart>` and reads its "Tests:" line)
  env       extra environment (optional)
  only      pull_request (optional)
  expect    regex the output must contain (optional; without it the output must not be empty)
  timeout   seconds (optional, default 900)
  inputs    files the check reads: the control corrupts the first one and expects this check red (optional)
  control_script  false for an entry that runs no script of ours (optional)
Variables ${NAME} and $NAME in cmd and env values are filled from the environment. The runner sets RUNNER_TEMP (when unset), HELM3 and HELM4
(the helm binaries the workflow downloads to $RUNNER_TEMP/helm3 and helm4).

Run:  python3 hack/run-static-checks.py [--root DIR] [--manifest FILE] [--only id,id] [--event NAME] [--json FILE] [--list]
Needs PyYAML.
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

import yaml

DEFAULT_TIMEOUT = 900
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
KEYS = {"id", "title", "was", "cmd", "sh", "unittest", "env", "only", "expect", "timeout", "inputs", "control_script"}
SCRIPT_RE = re.compile(r"(?:charts/[\w.-]+/)?(?:tests|hack)/[\w./-]+\.(?:py|sh)")
VAR_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")


def expand(text, env):
    """Fill ${NAME} and $NAME from env; a name that is not set stays as written."""
    return VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), text)


def load_manifest(path):
    doc = yaml.safe_load(pathlib.Path(path).read_text())
    if not isinstance(doc, dict) or not isinstance(doc.get("checks"), list):
        raise ValueError(f"{path}: a mapping with a `checks` list is wanted")
    return doc["checks"]


def validate(entries):
    """The problems of a manifest; empty means well formed."""
    out, seen = [], set()
    for n, e in enumerate(entries, 1):
        if not isinstance(e, dict):
            out.append(f"entry {n}: not a mapping")
            continue
        name = e.get("id", f"#{n}")
        for k in e:
            if k not in KEYS:
                out.append(f"{name}: unknown key {k!r}")
        if not isinstance(e.get("id"), str) or not ID_RE.match(e["id"]):
            out.append(f"{name}: id must be lower case letters, digits and dashes")
        elif e["id"] in seen:
            out.append(f"{name}: id is used twice")
        seen.add(e.get("id"))
        for k in ("title", "was"):
            if not isinstance(e.get(k), str) or not e[k].strip():
                out.append(f"{name}: {k} is missing")
        kinds = [k for k in ("cmd", "sh", "unittest") if k in e]
        if len(kinds) != 1:
            out.append(f"{name}: exactly one of cmd, sh, unittest is wanted (got {kinds})")
        elif kinds[0] == "cmd" and not (isinstance(e["cmd"], list) and e["cmd"] and all(isinstance(x, str) for x in e["cmd"])):
            out.append(f"{name}: cmd must be a list of strings")
        elif kinds[0] == "sh" and not (isinstance(e["sh"], str) and e["sh"].strip()):
            out.append(f"{name}: sh must be a script")
        elif kinds[0] == "unittest":
            u = e["unittest"]
            if not (isinstance(u, dict) and isinstance(u.get("chart"), str) and isinstance(u.get("min_cases"), int) and u["min_cases"] >= 1):
                out.append(f"{name}: unittest wants chart and min_cases (a whole number, at least 1)")
        if e.get("only") not in (None, "pull_request"):
            out.append(f"{name}: only may be pull_request")
        if "expect" in e:
            try:
                re.compile(e["expect"])
            except (re.error, TypeError):
                out.append(f"{name}: expect is not a regular expression")
        if "timeout" in e and not (isinstance(e["timeout"], int) and e["timeout"] > 0):
            out.append(f"{name}: timeout must be a whole number of seconds")
        if "inputs" in e and not (isinstance(e["inputs"], list) and all(isinstance(x, str) for x in e["inputs"])):
            out.append(f"{name}: inputs must be a list of paths")
    return out


def scripts_of(entry):
    """The files of the repository an entry runs (found by their place: tests/, hack/, charts/*/tests/)."""
    text = json.dumps([entry.get("cmd"), entry.get("sh")])
    return sorted(set(SCRIPT_RE.findall(text)))


def tree_state(root):
    """git status of the tree without byte caches, or None where there is no git repository."""
    r = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return sorted(line for line in r.stdout.splitlines() if "__pycache__" not in line and not line.endswith(".pyc"))


def run_command(argv, root, env, timeout, shell_script=None):
    """(exit code, output, reason when it did not finish)."""
    try:
        if shell_script is not None:
            argv = ["bash", "-e", "-c", shell_script]
        p = subprocess.run(argv, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           errors="replace", timeout=timeout)
        return p.returncode, p.stdout, None
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out, f"stopped after {timeout} s"
    except FileNotFoundError as e:
        return 127, "", f"command not found: {e.filename}"


def judge_unittest(spec, code, out):
    """Status and reason of a `helm unittest` run: its summary line must be there, all passed, and not fewer than the floor."""
    if code != 0:
        return "RED", f"helm unittest exited {code}"
    line = next((ln for ln in out.splitlines() if ln.startswith("Tests:")), "")
    if not line:
        return "EMPTY", "no 'Tests:' summary line in helm unittest's output"
    p = re.match(r"Tests:\s+(\d+) passed", line)
    t = re.search(r"(\d+) total", line)
    if not (p and t):
        return "RED", f"could not parse: {line}"
    passed, total = int(p.group(1)), int(t.group(1))
    if passed != total:
        return "RED", f"{passed} of {total} cases passed"
    if total < spec["min_cases"]:
        return ("EMPTY" if total == 0 else "RED"), f"only {total} cases ran, expected at least {spec['min_cases']}"
    return "ok", f"{passed} cases (floor {spec['min_cases']})"


def run_one(entry, root, base_env, event, tree_check=True):
    """Run one entry; returns a dict with id, status (ok, RED, EMPTY, skipped), seconds, reason, output."""
    res = {"id": entry["id"], "status": "ok", "seconds": 0.0, "reason": "", "output": ""}
    if entry.get("only") == "pull_request" and event != "pull_request":
        res.update(status="skipped", reason=f"only on pull_request (event is {event or 'none'})")
        return res
    env = dict(base_env)
    for k, v in (entry.get("env") or {}).items():
        env[k] = expand(str(v), env)
    timeout = entry.get("timeout", DEFAULT_TIMEOUT)
    before = tree_state(root) if tree_check else None
    started = time.time()
    if "unittest" in entry:
        spec = entry["unittest"]
        code, out, why = run_command(["helm", "unittest", spec["chart"]], root, env, timeout)
        status, reason = judge_unittest(spec, code, out)
        if code == 127:
            status, reason = "RED", why
    else:
        if "sh" in entry:
            code, out, why = run_command(None, root, env, timeout, shell_script=entry["sh"])
        else:
            code, out, why = run_command([expand(x, env) for x in entry["cmd"]], root, env, timeout)
        if why:
            status, reason = "RED", why
        elif code == 127:
            status, reason = "RED", "command not found (exit 127)"
        elif code != 0:
            status, reason = "RED", f"exit {code}"
        elif not out.strip():
            status, reason = "EMPTY", "exit 0 with no output: it may have run nothing"
        elif "expect" in entry and not re.search(entry["expect"], out):
            status, reason = "EMPTY", f"output does not contain the expected text /{entry['expect']}/"
        else:
            status, reason = "ok", ""
    res.update(status=status, reason=reason, output=out, seconds=round(time.time() - started, 1))
    if tree_check and before is not None:
        after = tree_state(root)
        if after is not None and after != before:
            changed = sorted(set(after) ^ set(before))[:5]
            res.update(status="RED", reason="the check changed the working tree: " + "; ".join(x.strip() for x in changed))
    return res


def esc(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(entry, res, out=sys.stdout):
    tail = "\n".join(res["output"].rstrip().splitlines()[-15:])
    msg = f"{res['status']}: {res['reason']}\n{tail}".strip()
    print(f"::error title=static check {entry['id']}::{esc(entry['title'] + ' - ' + msg[:1500])}", file=out, flush=True)


def run_all(entries, root, event, only=None, tree_check=True, out=sys.stdout):
    base = dict(os.environ)
    base.setdefault("RUNNER_TEMP", tempfile.gettempdir())
    base["PYTHONDONTWRITEBYTECODE"] = "1"
    base.setdefault("HELM3", base["RUNNER_TEMP"] + "/helm3/linux-amd64/helm")
    base.setdefault("HELM4", base["RUNNER_TEMP"] + "/helm4/linux-amd64/helm")
    results = []
    for e in entries:
        if only is not None and e["id"] not in only:
            continue
        print(f"::group::{e['id']}: {e['title']}", file=out, flush=True)
        r = run_one(e, root, base, event, tree_check)
        sys.stdout.write(r["output"]) if out is sys.stdout else out.write(r["output"])
        print("::endgroup::", file=out, flush=True)
        print(f"{r['status']:7} {e['id']} ({r['seconds']} s){': ' + r['reason'] if r['reason'] else ''}", file=out, flush=True)
        if r["status"] in ("RED", "EMPTY"):
            annotate(e, r, out)
        results.append(r)
    return results


def summary(results, out=sys.stdout):
    count = {k: sum(1 for r in results if r["status"] == k) for k in ("ok", "RED", "EMPTY", "skipped")}
    print("", file=out)
    print("static checks:", file=out)
    for r in results:
        print(f"  {r['status']:7} {r['id']:44} {r['seconds']:7.1f} s  {r['reason']}", file=out)
    line = (f"static: {len(results)} checks, {count['ok']} ok, {count['RED']} red, {count['EMPTY']} empty, {count['skipped']} skipped, "
            f"{sum(r['seconds'] for r in results):.0f} s")
    print(line, file=out)
    return count, line


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=".")
    ap.add_argument("--manifest", default=None)
    ap.add_argument("--only", default=None, help="comma-separated ids")
    ap.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    ap.add_argument("--json", default=None, help="write the results here")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--no-tree-check", action="store_true")
    a = ap.parse_args(argv)
    root = pathlib.Path(a.root).resolve()
    manifest = a.manifest or str(root / "hack" / "static-checks.yaml")
    entries = load_manifest(manifest)
    bad = validate(entries)
    if bad:
        for b in bad:
            print("manifest:", b, file=sys.stderr)
        return 2
    if a.list:
        for e in entries:
            print(e["id"], "|", e["was"], "|", e["title"])
        return 0
    only = None
    if a.only:
        only = set(x for x in a.only.split(",") if x)
        unknown = sorted(only - {e["id"] for e in entries})
        if unknown:
            print("unknown ids:", ", ".join(unknown), file=sys.stderr)
            return 2
    results = run_all(entries, root, a.event, only, tree_check=not a.no_tree_check)
    count, line = summary(results)
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps([{k: r[k] for k in ("id", "status", "seconds", "reason")} for r in results], indent=1))
    step = os.environ.get("GITHUB_STEP_SUMMARY")
    if step:
        with open(step, "a") as f:
            f.write("### Static checks\n\n| check | result | seconds | reason |\n|---|---|---|---|\n")
            for r in results:
                f.write(f"| {r['id']} | {r['status']} | {r['seconds']} | {r['reason']} |\n")
            f.write(f"\n{line}\n")
    return 1 if count["RED"] or count["EMPTY"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
