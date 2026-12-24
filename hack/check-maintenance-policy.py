#!/usr/bin/env python3
"""Every default alert has a decided maintenance policy, and values.yaml says what the table says.

A declared MaintenanceWindow holds back the incidents of an alert unless the alert sets spec.maintenancePolicy: Ignore. Which alerts must be
heard through a window (tampering, refused access, rights, secrets, cost, certificates, a refused Alert, a full volume) is decided per alert
in hack/maintenance-policy.yaml, with one short reason each. This check reads that table and charts/krateo-observability/values.yaml and fails when
  - a default alert has no line in the table (a new alert must be decided, with a reason);
  - a table line names no default alert, or its policy is not Ignore, Suppress or decide, or its reason is empty;
  - the table says Ignore and the alert does not set maintenancePolicy: Ignore, or the table says Suppress or decide and the alert sets Ignore;
  - an alert sets a maintenancePolicy that is not Suppress or Ignore.
It prints how many alerts wait for a decision ("decide"): they set nothing, which is what Suppress is, until someone decides.

Run: python3 hack/check-maintenance-policy.py [repo-root]      python3 hack/check-maintenance-policy.py --self-test
Exit 0 = every alert is decided and agrees with its line.
"""
import pathlib
import sys

import yaml

POLICIES = ("Ignore", "Suppress", "decide")


def judge(alerts, table):
    """alerts: the values.yaml list; table: name -> {policy, why}. Returns the problems, one string each."""
    problems = []
    names = [a["name"] for a in alerts]
    for a in alerts:
        n, own = a["name"], a.get("maintenancePolicy")
        if own is not None and own not in ("Suppress", "Ignore"):
            problems.append(f"{n}: maintenancePolicy is {own!r}, the values are Suppress and Ignore")
        row = table.get(n)
        if row is None:
            problems.append(f"{n}: no line in hack/maintenance-policy.yaml (decide Ignore, Suppress or decide, with a reason)")
            continue
        want = row.get("policy")
        if want not in POLICIES:
            problems.append(f"{n}: the policy in the table is {want!r}, the values are {', '.join(POLICIES)}")
        elif want == "Ignore" and own != "Ignore":
            problems.append(f"{n}: the table says Ignore but the alert does not set maintenancePolicy: Ignore")
        elif want != "Ignore" and own == "Ignore":
            problems.append(f"{n}: the alert sets maintenancePolicy: Ignore but the table says {want}")
        why = row.get("why")
        if not isinstance(why, str) or len(why.strip()) < 10:
            problems.append(f"{n}: the reason is empty or too short")
    for n in table:
        if n not in names:
            problems.append(f"{n}: in the table but not a default alert (renamed or removed?)")
    return problems


def self_test():
    a = [{"name": "x"}, {"name": "y", "maintenancePolicy": "Ignore"}]
    ok = {"x": {"policy": "Suppress", "why": "a restart is the cause"}, "y": {"policy": "Ignore", "why": "tampering is not downtime"}}
    bad = [
        (judge(a, ok), []),
        (judge(a + [{"name": "z"}], ok), ["z: no line"]),
        (judge(a, {**ok, "gone": ok["x"]}), ["gone: in the table"]),
        (judge(a, {**ok, "y": {"policy": "Suppress", "why": "a restart is the cause"}}), ["y: the alert sets"]),
        (judge(a, {**ok, "x": {"policy": "Ignore", "why": "tampering is not downtime"}}), ["x: the table says Ignore"]),
        (judge(a, {**ok, "x": {"policy": "maybe", "why": "a restart is the cause"}}), ["x: the policy in the table"]),
        (judge(a, {**ok, "x": {"policy": "decide", "why": ""}}), ["x: the reason"]),
        (judge([{"name": "x", "maintenancePolicy": "Never"}, a[1]], ok), ["x: maintenancePolicy is"]),
        (judge(a, {**ok, "x": {"policy": "decide", "why": "to be decided by the owner"}}), []),
    ]
    failures = 0
    for got, want in bad:
        if len(got) != len(want) or any(w not in g for g, w in zip(got, want)):
            failures += 1
            print(f"self-test FAIL: wanted {want}, got {got}")
    print(f"self-test: {len(bad)} cases, {failures} failure(s)")
    return failures


def main():
    if "--self-test" in sys.argv:
        return 1 if self_test() else 0
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    root = pathlib.Path(args[0] if args else ".")
    alerts = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]["alerts"]
    table = yaml.safe_load((root / "hack/maintenance-policy.yaml").read_text()) or {}
    problems = judge(alerts, table)
    kinds = [r.get("policy") for r in table.values() if isinstance(r, dict)]
    print(f"{len(alerts)} default alerts: {kinds.count('Ignore')} Ignore, {kinds.count('Suppress')} Suppress, "
          f"{kinds.count('decide')} waiting for a decision, {len(problems)} problem(s)")
    for p in problems:
        print("  " + p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
