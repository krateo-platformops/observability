#!/usr/bin/env python3
"""The published-artifact mode of tests/tenant-shipper-kind.py tests the NEWEST published otel-collector-daemonset.

SHIPPER_VERSION in the kind test pins the artifact the published mode installs. A pin left behind makes the
next dispatch or scheduled run install an old chart whose values schema refuses what the test now passes
(0.1.42 refuses tenantShipper.name), and that failed only after the merge. This check fails in the pull
request instead: the pin must equal the newest `otel-collector-daemonset-<version>` tag (release-oci
publishes a chart at its tag), and must not be ahead of the checkout's own chart version.

A pull request that bumps the chart does not move the newest tag until the tag is cut, so the pin stays
until the release that tags it; the tag then makes this check fail on the next run until the pin follows.
A version listed for otel-collector-daemonset in retracted-versions.yaml is never the newest: the pin must be the newest
published version that is not retracted, and a pin on a retracted version is refused. Negative controls run the same comparison on synthetic input.

Run: python3 tests/tenant-shipper-pin.py [repo-root]   (needs the repository's tags: fetch-tags / fetch-depth 0)"""
import pathlib
import re
import subprocess
import sys

import yaml

PREFIX = "otel-collector-daemonset-"
fails = 0


def check(ok, msg):
    global fails
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    fails += not ok


def key(v):
    return tuple(int(x) for x in v.split("."))


def retracted_versions(doc):
    """Versions listed for otel-collector-daemonset, read as tests/retracted-versions.py reads the file."""
    return {str(e["version"]) for e in doc.get("retracted") or [] if "otel-collector-daemonset" in (e.get("charts") or [])}


def problems(pin, tags, chart_version, retracted=frozenset()):
    published = sorted((t[len(PREFIX):] for t in tags if re.fullmatch(re.escape(PREFIX) + r"\d+\.\d+\.\d+", t)), key=key)
    versions = [v for v in published if v not in retracted]
    out = []
    if pin in retracted:
        out.append(f"SHIPPER_VERSION {pin} is retracted in retracted-versions.yaml; the newest published version that is not retracted is {versions[-1] if versions else None}")
    if not versions:
        return ["no otel-collector-daemonset-<version> tag: the checkout has no tags, or the tag name changed"]
    elif pin != versions[-1]:
        out.append(f"SHIPPER_VERSION is {pin} but the newest published otel-collector-daemonset is {versions[-1]}")
    if key(pin) > key(chart_version):
        out.append(f"SHIPPER_VERSION {pin} is ahead of the checkout's chart {chart_version}")
    return out


root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent)
pin = re.search(r'^SHIPPER_VERSION, [A-Z_, ]+ = "(\d+\.\d+\.\d+)"', (root / "tests/tenant-shipper-kind.py").read_text(), re.M).group(1)
chart = yaml.safe_load((root / "charts/otel-collector-daemonset/Chart.yaml").read_text())["version"]
retracted = retracted_versions(yaml.safe_load((root / "retracted-versions.yaml").read_text()))
tags = subprocess.run(["git", "-C", str(root), "tag", "-l", PREFIX + "*"], capture_output=True, text=True, check=True).stdout.split()
p = problems(pin, tags, chart, retracted)
check(not p, f"pin {pin}: newest non-retracted tag {max((t[len(PREFIX):] for t in tags if t[len(PREFIX):] not in retracted), key=key, default=None)}, retracted {sorted(retracted)}, chart {chart} ({p})")

# controls
t = [PREFIX + v for v in ("0.1.9", "0.1.10", "0.1.42", "0.1.43")]
check(problems("0.1.43", t, "0.1.43") == [], "control: pin == newest tag (numeric order: 0.1.43 beats 0.1.9) is accepted")
check(any("newest published" in x for x in problems("0.1.42", t, "0.1.43")), "control: a pin two releases behind is refused")
check(problems("0.1.43", t, "0.1.44") == [], "control: a chart bumped but not yet tagged keeps the pin")
check(any("ahead" in x for x in problems("0.1.44", t + [PREFIX + "0.1.44"], "0.1.43")), "control: a pin ahead of the chart is refused")
check(bool(problems("0.1.43", [], "0.1.43")), "control: no tags at all is refused, not passed")
r = {"0.1.43"}
check(problems("0.1.42", t, "0.1.43", {"0.1.41"}) != [] and problems("0.1.43", t, "0.1.43", {"0.1.41"}) == [], "control: a retraction below the newest leaves the newest as the requirement")
check(any("retracted" in x for x in problems("0.1.43", t, "0.1.43", r)), "control: a pin on a retracted version is refused, naming the retraction")
check(problems("0.1.42", t, "0.1.43", r) == [], "control: when the newest is retracted, the newest non-retracted (0.1.42) is the pin")
check(any("newest published" in x for x in problems("0.1.43", t, "0.1.43", {"0.1.43"})) or any("retracted" in x for x in problems("0.1.43", t, "0.1.43", {"0.1.43"})), "control: when the newest is retracted, the newest itself is not accepted")
check(retracted_versions({"retracted": [{"version": "0.1.2", "charts": ["other"]}, {"version": "0.1.3", "charts": ["otel-collector-daemonset"]}]}) == {"0.1.3"}, "control: only entries naming otel-collector-daemonset count")
sys.exit(1 if fails else 0)
