#!/usr/bin/env python3
"""transform/definitions of otel-collector-deployment keeps status.scaleToZero.waitingSince and nothing else under scaleToZero.

An alert that reads that key from the row is silent when a trim drops it. This is the quick check of the rendered collector config:
  - the statement keeping status's keys names scaleToZero, and it comes before the one that narrows it;
  - the narrowing statement keeps only waitingSince and is guarded by `!= nil` (a definition without the block passes unchanged);
  - the statements that trim metadata and status are still there; the config renders in the pipeline logs/definitions.
Run: python3 tests/definition-row-trim-render.py [repo-root]
"""
import pathlib
import subprocess
import sys

import yaml
from vendored import require as require_vendored

FAILS = 0


def check(ok, msg):
    global FAILS
    print(("ok   " if ok else "FAIL ") + msg)
    FAILS += not ok


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    chart = root / "charts/otel-collector-deployment"
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", "krateo-system"], check=True, capture_output=True, text=True).stdout
    relay = None
    for d in yaml.safe_load_all(out):
        if d and d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            relay = yaml.safe_load(d["data"]["relay"])
    check(relay is not None, "the collector's ConfigMap has a relay config")
    st = [s for blk in relay["processors"]["transform/definitions"]["log_statements"] for s in blk["statements"]]
    keep = [i for i, s in enumerate(st) if s.startswith('keep_keys(body["status"], [')]
    narrow = [i for i, s in enumerate(st) if s.startswith('keep_keys(body["status"]["scaleToZero"]')]
    check(len(keep) == 1 and '"scaleToZero"' in st[keep[0]] and '"observedGeneration"' in st[keep[0]] and '"conditions"' in st[keep[0]],
          "the statement that keeps status's keys names observedGeneration, conditions and scaleToZero")
    check(len(narrow) == 1 and st[narrow[0]] == 'keep_keys(body["status"]["scaleToZero"], ["waitingSince"]) where body["status"]["scaleToZero"] != nil',
          "one statement narrows scaleToZero to waitingSince, guarded by != nil")
    check(keep and narrow and keep[0] < narrow[0], "the narrowing statement comes after the one that keeps the block")
    check(any(s.startswith('keep_keys(body["metadata"]') and '"generation"' in s for s in st), "the metadata is still trimmed to name, namespace and generation")
    check("transform/definitions" in relay["service"]["pipelines"]["logs/definitions"]["processors"], "transform/definitions is in the pipeline logs/definitions")
    print(f"\n{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)


main()
