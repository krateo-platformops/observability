#!/usr/bin/env python3
"""Every default alert is EITHER marked ok-means-recovered OR listed with a reason as not safe.

alert-provider's recoveredAfter closes an incident as recovered when its alert has been OK long enough and there is evidence that data
arrived. For an alert whose rows come once at the fault, or thin out while it stands, OK is not recovery, so only an alert that carries
metadataAnnotations observability.krateo.io/ok-means-recovered: "true" may be closed by the program. This check reads
charts/krateo-observability/values.yaml and hack/ok-means-recovered-not-safe.yaml and fails when
  - an alert is neither marked nor listed (a new alert must be decided, with a reason);
  - an alert is both;
  - a listed name is not a default alert, or its reason is empty;
  - the marker has any value other than "true".

Run: python3 hack/check-ok-means-recovered.py [repo-root]      python3 hack/check-ok-means-recovered.py --self-test
Exit 0 = every alert is decided.
"""
import pathlib
import sys

import yaml

KEY = "observability.krateo.io/ok-means-recovered"


def judge(alerts, listed):
    """alerts: the values.yaml list; listed: name -> reason. Returns the problems, one string each."""
    problems = []
    names = [a["name"] for a in alerts]
    for n in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"{n}: two default alerts carry this name")
    marked = set()
    for a in alerts:
        v = (a.get("metadataAnnotations") or {}).get(KEY)
        if v is None:
            continue
        if v != "true":
            problems.append(f"{a['name']}: {KEY} is {v!r}, the only value is \"true\" (leave the annotation out to say no)")
        else:
            marked.add(a["name"])
    for n in names:
        if n in marked and n in listed:
            problems.append(f"{n}: marked AND listed as not safe")
        if n not in marked and n not in listed:
            problems.append(f"{n}: neither marked {KEY} nor listed in hack/ok-means-recovered-not-safe.yaml with a reason")
    for n, why in listed.items():
        if n not in names:
            problems.append(f"{n}: listed as not safe but not a default alert (renamed or removed?)")
        if not isinstance(why, str) or len(why.strip()) < 10:
            problems.append(f"{n}: the reason is empty or too short")
    return problems


def self_test():
    a = [{"name": "x"}, {"name": "y", "metadataAnnotations": {KEY: "true"}}]
    bad = [
        (judge(a, {"x": "a one-off event row"}), []),
        (judge(a + [{"name": "z"}], {"x": "a one-off event row"}), ["z"]),
        (judge(a, {"x": "a one-off event row", "y": "also listed here"}), ["y: marked AND"]),
        (judge(a, {"x": "a one-off event row", "gone": "no longer an alert"}), ["gone"]),
        (judge(a, {"x": ""}), ["x: the reason"]),
        (judge([{"name": "x", "metadataAnnotations": {KEY: "false"}}, a[1]], {"x": "a one-off event row"}), ["only value"]),
        (judge(a + [{"name": "x"}], {"x": "a one-off event row"}), ["two default alerts"]),
    ]
    ok = True
    for got, want in bad:
        hit = all(any(w in g for g in got) for w in want) and (bool(got) == bool(want))
        ok &= hit
        if not hit:
            print("self-test FAIL:", got, "wanted", want)
    print("self-test", "ok" if ok else "FAILED")
    return 0 if ok else 1


def main():
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    alerts = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]["alerts"]
    listed = yaml.safe_load((root / "hack/ok-means-recovered-not-safe.yaml").read_text()) or {}
    problems = judge(alerts, listed)
    for p in problems:
        print("FAIL", p)
    marked = sum(1 for a in alerts if (a.get("metadataAnnotations") or {}).get(KEY) == "true")
    print(f"{len(alerts)} default alerts: {marked} marked, {len(listed)} listed as not safe, {len(problems)} problem(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
