#!/usr/bin/env python3
"""Every rendered default alert whose condition asks about other rows says so, and no other does.

Many conditions are a question: (SELECT count() ...) > 0. While the answer is yes, every log row of the interval matches, so the rows shown with the alert, and the workloads
they name, say nothing about the fault. Such an alert carries the annotation observability.krateo.io/records: context. An alert that picks its own rows must not carry it: with it,
two different faults would look like one. The chart is rendered with every alert switched on, and once more without container logs for the alerts that exist only there. It fails when
  - an alert looks back (its where has a subquery) and fires on a finding (thresholdType is not `below`), is not marked and not in OWN_ROWS;
  - an alert is marked and has no subquery, or is in OWN_ROWS, or the mark has another value than `context`;
  - a name in OWN_ROWS is not rendered;
  - the number of marked alerts is not MARKED: the check may not have seen every alert.

Run: python3 hack/check-alert-records-mark.py [repo-root]    (needs Helm)      python3 hack/check-alert-records-mark.py --self-test
Exit 0 = every alert is as described.
"""
import copy
import pathlib
import re
import subprocess
import sys

import yaml

KEY, VALUE = "observability.krateo.io/records", "context"
MARKED = 49
# these have a subquery and still pick their own rows: the subquery only leaves rows out or narrows them
OWN_ROWS = {"sre-krateo-composition-reconcile-error", "sre-krateo-composition-refused", "sre-krateo-composition-observe-failure", "sre-krateo-provider-connection-failure",
            "sre-krateo-definition-stuck-converging", "sre-krateo-definition-waiting-for-controller"}
CHART = "charts/krateo-observability"
ON = [x for g in ("postgresBackupCheck", "certificateAuthorities", "authnRunningLine", "authnCertificateTimeouts", "nightlyReview", "controlPlaneRollback", "usageNotWritten") for x in ("--set", f"defaultAlerts.gates.{g}=true")] + [
    "--set", "defaultAlerts.sessionRelay.enabled=true", "--set", "defaultAlerts.extended=true"]


def render(root, *args):
    """Every alert of the render, and those that render only where container logs are not collected."""
    return {**rendered(root, *args, "--set", "defaultAlerts.containerLogs=false"), **rendered(root, *args)}


def rendered(root, *args):
    out = subprocess.run(["helm", "template", "krateo-observability", str(root / CHART), "--namespace", "krateo-system", *args], check=True, capture_output=True, text=True).stdout
    return {d["metadata"]["name"]: d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Alert"}


def judge(alerts, marked=MARKED, own=OWN_ROWS):
    problems, count = [], 0
    for name, doc in sorted(alerts.items()):
        spec, mark = doc.get("spec") or {}, (doc["metadata"].get("annotations") or {}).get(KEY)
        asks = re.search(r"\(\s*SELECT\b", spec.get("where") or "", re.I) is not None
        if mark == VALUE:
            count += 1
            if not asks or name in own:
                problems.append(f"{name} picks its own rows: with the mark, two different faults would look like one")
        elif mark is not None:
            problems.append(f"{name}: the mark is {mark!r}, its only value is {VALUE!r}")
        elif asks and spec.get("thresholdType", "above") == "above" and name not in own:
            problems.append(f"{name} asks about other rows: add the annotation {KEY}: {VALUE}, or add it to OWN_ROWS with the reason")
    problems += [f"{name}: in OWN_ROWS but not rendered (renamed or removed?)" for name in sorted(own - set(alerts))]
    if count != marked:
        problems.append(f"{count} alerts are marked, want {marked}: a new one changes MARKED, fewer mean that this check does not see every alert")
    return problems


def controls(alerts, fewer):
    """The rendered alerts with one thing changed: each must be a finding."""
    first = next(n for n, d in sorted(alerts.items()) if (d["metadata"].get("annotations") or {}).get(KEY) == VALUE)
    own = sorted(OWN_ROWS)[0]

    def changed(name, value):
        out = copy.deepcopy(alerts)
        notes = out[name]["metadata"].setdefault("annotations", {})
        notes.pop(KEY, None)
        if value:
            notes[KEY] = value
        return out
    return {f"without the mark on {first}": (changed(first, None), f"{first} asks"), f"the mark `true` on {first}": (changed(first, "true"), f"{first}: the mark is"),
            f"the mark on {own}": (changed(own, VALUE), f"{own} picks"), "one group of alerts switched off": (fewer, "alerts are marked, want")}


def self_test():
    def alert(where, mark=None, kind="above"):
        return {"metadata": {"annotations": {KEY: mark} if mark else {}}, "spec": {"where": where, "thresholdType": kind}}
    asks, plain = "(SELECT count() FROM t) > 0", "Body = 'select'"
    good = {"a": alert(asks, VALUE), "b": alert(plain), "c": alert("x AND ( select 1) = 1"), "d": alert(asks, kind="below"), "e": {"metadata": {}, "spec": {}}}
    cases = [(good, None), ({**good, "a": alert(asks)}, "a asks"), ({**good, "a": alert(asks, "true")}, "the mark is 'true'"), ({**good, "b": alert(plain, VALUE)}, "b picks"),
             ({**good, "c": alert(asks, VALUE)}, "c picks"), ({k: v for k, v in good.items() if k != "c"}, "c: in OWN_ROWS"), ({k: v for k, v in good.items() if k != "a"}, "0 alerts are marked")]
    bad = 0
    for alerts, want in cases:
        got = judge(alerts, 1, {"c"})
        if (want is None) != (not got) or (want and not any(want in g for g in got)):
            bad += 1
            print(f"self-test FAIL: wanted {want}, got {got}")
    print(f"self-test: {len(cases)} cases, {bad} failure(s)")
    return bad


def main():
    if "--self-test" in sys.argv[1:]:
        return 1 if self_test() else 0
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts = render(root, *ON)
    problems = judge(alerts)
    for p in problems:
        print(f"FAIL {p}")
    for label, (changed, want) in controls(alerts, render(root, *ON, "--set", "defaultAlerts.gates.nightlyReview=false")).items():
        if not any(want in x for x in judge(changed)):
            problems.append(label)
            print(f"FAIL control: {label} is no finding")
    print(f"check-alert-records-mark: {len(alerts)} alerts, {MARKED} marks wanted, {len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
