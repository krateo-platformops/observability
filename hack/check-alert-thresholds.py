#!/usr/bin/env python3
"""No Alert may have a threshold that makes it always red or never red.

HyperDX evaluates `above` as value >= threshold and `below` as value < threshold (doesExceedThreshold,
packages/api/src/tasks/checkAlerts/index.ts; docs/alerts.md). So:
  above with a threshold of 0 or less: always true (0 >= 0), red from the first evaluation on, with no data at all;
  below with a threshold of 0 or less: never true (a count is never below 0), an alert that cannot fire.

The scan reads every `threshold: <number>` of every chart's templates and values.yaml that sits next to a `thresholdType:` (within
three lines, either order) and refuses the two combinations. A threshold that is a template expression is not a number and is
listed, not judged. Known violations that other owners still have to fix are named in KNOWN with their count: a count that
GROWS fails, and a count that shrank also fails until KNOWN is lowered, so the list can only get shorter.

Run: python3 hack/check-alert-thresholds.py [repo-root]      python3 hack/check-alert-thresholds.py --self-test
Exit 0 = nothing new.
"""
import pathlib
import re
import sys

# file (relative to the repo root) -> number of existing violations. Do not add to this list: fix the alert (threshold 1 with `above`).
KNOWN = {
    "charts/krateo-audit-worm/templates/alerts-export.yaml": 4,
    "charts/krateo-observability/values.yaml": 1,
}

TH = re.compile(r"^\s*threshold:\s*(\S+)\s*(#.*)?$")
TT = re.compile(r"^\s*thresholdType:\s*(above|below)\b")


def scan_text(text):
    """Returns (violations as (line, type, threshold), templated thresholds as line numbers)."""
    lines = text.split("\n")
    bad, templated = [], []
    for i, ln in enumerate(lines):
        m = TH.match(ln)
        if not m:
            continue
        typ = None
        for j in range(max(0, i - 3), min(len(lines), i + 4)):
            t = TT.match(lines[j])
            if t:
                typ = t.group(1)
                break
        if typ is None:
            continue
        raw = m.group(1).strip("\"'")
        try:
            val = float(raw)
        except ValueError:
            templated.append(i + 1)
            continue
        if val <= 0:
            bad.append((i + 1, typ, raw))
    return bad, templated


def self_test():
    cases = [
        ("threshold: 0\nthresholdType: above\n", 1),
        ("thresholdType: above\n  threshold: 0\n", 1),
        ("threshold: 0\nthresholdType: below\n", 1),
        ("threshold: 1\nthresholdType: above\n", 0),
        ("threshold: 0.001\nthresholdType: above\n", 0),
        ("threshold: 1\nthresholdType: below\n", 0),
        ("threshold: {{ $x }}\nthresholdType: above\n", 0),
        ("threshold: 0\n", 0),
    ]
    fails = 0
    for text, want in cases:
        got = len(scan_text(text)[0])
        if got != want:
            print(f"self-test FAIL: {text!r} -> {got}, want {want}")
            fails += 1
    return fails


def main():
    if "--self-test" in sys.argv:
        f = self_test()
        print("self-test", "FAILED" if f else "ok")
        return 1 if f else 0
    root = pathlib.Path(next((a for a in sys.argv[1:] if not a.startswith("-")), ".")).resolve()
    fails = 0
    found = {}
    templated_total = 0
    for chart in sorted((root / "charts").iterdir()):
        files = sorted((chart / "templates").rglob("*")) if (chart / "templates").is_dir() else []
        files += [chart / "values.yaml"]
        for p in files:
            if not p.is_file() or p.suffix not in (".yaml", ".yml", ".tpl"):
                continue
            bad, templated = scan_text(p.read_text())
            templated_total += len(templated)
            rel = str(p.relative_to(root))
            if bad:
                found[rel] = bad
    for rel, bad in found.items():
        known = KNOWN.get(rel, 0)
        for line, typ, raw in bad:
            print(f"{'known' if known else 'FAIL '} {rel}:{line}: thresholdType {typ} with threshold {raw}"
                  + (" (always red: 0 >= 0)" if typ == "above" else " (can never fire)"))
        if len(bad) > known:
            fails += 1
        elif len(bad) < known:
            print(f"FAIL  {rel}: {len(bad)} violation(s), KNOWN says {known}: lower it")
            fails += 1
    for rel, known in KNOWN.items():
        if rel not in found:
            print(f"FAIL  {rel}: no violation left, remove it from KNOWN")
            fails += 1
    print(f"{templated_total} threshold(s) are template expressions and were not judged")
    print("FAILED" if fails else "ok")
    return 1 if fails else 0


sys.exit(main())
