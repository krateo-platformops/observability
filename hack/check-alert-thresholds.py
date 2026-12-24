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

A second rule, on intervals: HyperDX looks at an alert ONCE per full interval, aligned to the clock (shouldSkipAlertCheck), so an
alert with an interval above 1h (6h, 12h, 1d) sees a change up to that long late (a 1d alert is looked at once, at midnight UTC) and
holds a stale state in between. No alert may have one unless its file is in LONG_INTERVAL with a count and a reason; the scan reads
every `interval: <value>` that sits next to a `thresholdType:` (within four lines, either order) and refuses 6h, 12h and 1d. A
templated interval is not judged.

A fourth rule, on what a gauge alert says it reads (0.1.122): HyperDX reads a gauge as each series' LAST reading in an interval (measured on
2.46.0, 24 December: last_value(Value) per series and interval), so `min`/`max` combine series and never look at the readings inside
a window. A default Alert on a metric (metricRef) with aggregation min, max or avg may not say in its description or runbook that it
reads "the lowest/highest reading" (also value, sample, count, figure), and may not claim "the whole window" (or "a whole N-minute
window", "the whole last N minutes") unless it has consecutiveWindows >= 2, where the claim is about intervals in a row.
0.1.121 and before said both, and two guards (a restart's zero on the disk alert, a startup 1 on the relay alert) did not do what the text said.

Run: python3 hack/check-alert-thresholds.py [repo-root]      python3 hack/check-alert-thresholds.py --self-test
Exit 0 = nothing new.
"""
import pathlib
import re
import sys

# file (relative to the repo root) -> number of existing violations. Do not add to this list: fix the alert (threshold 1 with `above`).
KNOWN = {
}

# file -> (number of alerts with an interval above 1h, why). Empty: none is meant to be that slow. A reason is a sentence
# that says why the alert can wait that long for HyperDX to look at it, and what it costs.
LONG_INTERVAL = {}
LONG = ("6h", "12h", "1d")

# A third rule, on cost: an alert whose `where` reads a day of otel_logs (INTERVAL 86400 SECOND, 1 DAY, 24 HOUR) is evaluated every
# 15 minutes and JSON-parses the Body of the whole day unless a cheap condition in front uses the table's text index
# (idx_lower_body, lower(Body) TYPE text): hasAllTokens(lower(Body), [...]) or hasToken. tests/log-lookback-cost-docker.py measures it.
# file -> number of alerts without one. Empty. (krateo-store-backup's stale alert has the same shape: 0.1.5.)
DAY_SCAN = {}
DAY = re.compile(r"INTERVAL\s+(86400\s+SECOND|1\s+DAY|24\s+HOUR)", re.I)
WHERE = re.compile(r"^\s*where:")


def scan_day(text):
    """Returns the line numbers of a `where:` that reads a day of otel_logs without hasAllTokens or hasToken."""
    out = []
    for i, ln in enumerate(text.split("\n")):
        if WHERE.match(ln) and "otel_logs" in ln and DAY.search(ln) and "hasAllTokens(" not in ln and "hasToken(" not in ln:
            out.append(i + 1)
    return out


IV = re.compile(r"^\s*interval:\s*[\"']?([0-9]+[mhd])[\"']?\s*(#.*)?$")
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


def scan_intervals(text):
    """Returns the line numbers of an `interval:` above 1h that sits next to a `thresholdType:`."""
    lines = text.split("\n")
    out = []
    for i, ln in enumerate(lines):
        m = IV.match(ln)
        if not m or m.group(1) not in LONG:
            continue
        if any(TT.match(lines[j]) for j in range(max(0, i - 4), min(len(lines), i + 5))):
            out.append(i + 1)
    return out


CLAIM_EXTREME = re.compile(r"\b(lowest|highest|minimum|maximum)\s+(reading|value|sample|count|figure)s?\b", re.I)
CLAIM_WHOLE = re.compile(r"\bwhole\s+(last\s+)?(\d+-minute\s+)?(window|\d+\s+minutes)\b", re.I)


def scan_gauge_text(alerts):
    """alerts: the defaultAlerts list. Returns (name, why) for each Alert on a metric whose text claims what a gauge alert cannot read."""
    out = []
    for a in alerts:
        if not a.get("metricRef") or a.get("aggregation") not in ("min", "max", "avg"):
            continue
        text = str(a.get("description", "")) + " " + str(a.get("runbook", ""))
        if CLAIM_EXTREME.search(text):
            out.append((a["name"], "says it reads the lowest/highest reading: a gauge alert reads each series' last reading in an interval"))
        if CLAIM_WHOLE.search(text) and int(a.get("consecutiveWindows") or 1) < 2:
            out.append((a["name"], "says the whole window without consecutiveWindows >= 2: it reads the last reading of one interval"))
    return out


def self_test():
    gcases = [
        ({"name": "x", "metricRef": "m", "aggregation": "max", "description": "the highest reading in the window is 1"}, 1),
        ({"name": "x", "metricRef": "m", "aggregation": "min", "description": "its lowest reading in the window is 1"}, 1),
        ({"name": "x", "metricRef": "m", "aggregation": "max", "runbook": "the alert clears when the whole window is back to 0"}, 1),
        ({"name": "x", "metricRef": "m", "aggregation": "min", "description": "below for the whole last 15 minutes"}, 1),
        ({"name": "x", "metricRef": "m", "aggregation": "max", "consecutiveWindows": 2, "description": "held for the whole last 10 minutes"}, 0),
        ({"name": "x", "metricRef": "m", "aggregation": "max", "consecutiveWindows": 2, "description": "the highest count is 1"}, 1),
        ({"name": "x", "metricRef": "m", "aggregation": "max", "description": "the last reading of each window is 1"}, 0),
        ({"name": "x", "metricRef": "m", "aggregation": "increase", "description": "the highest reading in the whole window"}, 0),
        ({"name": "x", "aggregation": "max", "description": "the highest reading"}, 0),
    ]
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
    icases = [
        ("thresholdType: above\n      interval: 1d\n", 1),
        ("interval: 6h\nthreshold: 1\nthresholdType: above\n", 1),
        ("interval: \"12h\"\nthresholdType: below\n", 1),
        ("interval: 1h\nthresholdType: above\n", 0),
        ("interval: 15m\nthresholdType: above\n", 0),
        ("interval: {{ $i }}\nthresholdType: above\n", 0),
        ("interval: 1d\n", 0),
        ("# interval: 1d\nthresholdType: above\n", 0),
        ("interval: 1d\n\n\n\n\n\n\nthresholdType: above\n", 0),
    ]
    dcases = [
        ("      where: '(SELECT count() FROM otel_logs WHERE x AND Timestamp >= now() - INTERVAL 86400 SECOND) > 0'\n", 1),
        ("      where: '(SELECT count() FROM otel_logs WHERE hasAllTokens(lower(Body), [\\'a\\']) AND INTERVAL 86400 SECOND) > 0'\n", 0),
        ("      where: '(SELECT count() FROM otel_logs WHERE hasToken(lower(Body), \\'a\\') AND INTERVAL 1 DAY) > 0'\n", 0),
        ("      where: '(SELECT count() FROM otel_logs WHERE x AND Timestamp >= now() - INTERVAL 7200 SECOND) > 0'\n", 0),
        ("      where: '(SELECT count() FROM otel_metrics_sum WHERE x AND INTERVAL 86400 SECOND) > 0'\n", 0),
        ("      runbook: \"SELECT count() FROM otel_logs WHERE x AND INTERVAL 1 DAY\"\n", 0),
    ]
    for a, want in gcases:
        got = len(scan_gauge_text([a]))
        if got != want:
            print(f"self-test FAIL (gauge text): {a!r} -> {got}, want {want}")
            fails += 1
    for text, want in dcases:
        got = len(scan_day(text))
        if got != want:
            print(f"self-test FAIL (day scan): {text!r} -> {got}, want {want}")
            fails += 1
    for text, want in icases:
        got = len(scan_intervals(text))
        if got != want:
            print(f"self-test FAIL (interval): {text!r} -> {got}, want {want}")
            fails += 1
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
    slow = {}
    day = {}
    templated_total = 0
    for chart in sorted((root / "charts").iterdir()):
        files = sorted((chart / "templates").rglob("*")) if (chart / "templates").is_dir() else []
        files += [chart / "values.yaml"]
        for p in files:
            if not p.is_file() or p.suffix not in (".yaml", ".yml", ".tpl"):
                continue
            text = p.read_text()
            bad, templated = scan_text(text)
            templated_total += len(templated)
            rel = str(p.relative_to(root))
            if scan_day(text):
                day[rel] = scan_day(text)
            if scan_intervals(text):
                slow[rel] = scan_intervals(text)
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
    for rel, lines in day.items():
        allowed = DAY_SCAN.get(rel, 0)
        for line in lines:
            print(f"{'known' if allowed else 'FAIL '} {rel}:{line}: reads a day of otel_logs without hasAllTokens or hasToken (the text index idx_lower_body)")
        if len(lines) > allowed:
            fails += 1
    for rel, lines in slow.items():
        allowed = LONG_INTERVAL.get(rel, (0, ""))[0]
        for line in lines:
            print(f"{'known' if allowed else 'FAIL '} {rel}:{line}: an interval above 1h (HyperDX looks once per full interval: a change is seen up to that late)")
        if len(lines) > allowed:
            fails += 1
        elif len(lines) < allowed:
            print(f"FAIL  {rel}: {len(lines)} slow alert(s), LONG_INTERVAL says {allowed}: lower it")
            fails += 1
    for rel in LONG_INTERVAL:
        if rel not in slow:
            print(f"FAIL  {rel}: no slow alert left, remove it from LONG_INTERVAL")
            fails += 1
    import yaml
    alerts = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())["defaultAlerts"]["alerts"]
    for name, why in scan_gauge_text(alerts):
        print(f"FAIL  {name}: {why}")
        fails += 1
    print(f"{templated_total} threshold(s) are template expressions and were not judged")
    print("FAILED" if fails else "ok")
    return 1 if fails else 0


sys.exit(main())
