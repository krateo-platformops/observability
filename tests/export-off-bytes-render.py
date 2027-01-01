#!/usr/bin/env python3
"""With the export off, the three charts that can send a copy to it render what they rendered before the copies were repeated.

Two checks, over every shape of hack/collector_shapes.py that belongs to these charts (the audit collector, its queue on disk, child mode, the tenant shipper):

  1. Always: nothing of the copy is in the text (no export exporter, no batch/export, no queueBytes), and exportCollector.queueBytes changes no byte while
     no endpoint is set. A control with an endpoint shows that the same search finds them.
  2. With --base: the text is, byte for byte, the text of the charts in that directory or git revision, except for the version in the chart's own
     helm.sh/chart label. The versions that are replaced are named in the output. A control holds that a changed value is seen.

Run: python3 tests/export-off-bytes-render.py [repo-root] [--base DIR|REVISION]
Needs helm, PyYAML, and git for a revision. Exit 0 = all passed.
"""
import argparse
import pathlib
import re
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import collector_shapes  # noqa: E402

CHARTS = ("otel-collector-daemonset", "otel-collector-deployment", "otel-collector-tailsampling")
COPY = re.compile(r"otlp(?:_grpc)?/export|batch/export|queueBytes|forward/export")
ENDPOINT = ["--set", "opentelemetry-collector.config.exportCollector.endpoint=krateo-otel-export.krateo-system.svc:4317"]
SIZE = ["--set", "opentelemetry-collector.config.exportCollector.queueBytes=6291456"]
FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        FAILS.append(msg)


def text(root, chart, args, more=()):
    """The raw output of helm template."""
    args = [str(root / a) if args[i - 1:i] == ["-f"] else a for i, a in enumerate(args)]
    r = subprocess.run(["helm", "template", "t", str(root / "charts" / chart), "-n", "krateo-system", *args, *more], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"helm template {chart} {args} failed: {r.stderr[-600:]}")
    return r.stdout


def version(root, chart):
    return str(yaml.safe_load((root / "charts" / chart / "Chart.yaml").read_text())["version"])


def masked(out, chart, ver):
    """The text without the chart's own version in helm.sh/chart, and how often it was there."""
    return re.subn(rf"(helm\.sh/chart: \"?{re.escape(chart)}-){re.escape(ver)}(?=[\"\s])", r"\1VERSION", out)


def first_difference(a, b):
    for i, (x, y) in enumerate(zip(a.splitlines(), b.splitlines())):
        if x != y:
            return f"line {i + 1}: {y.strip()[:120]!r} became {x.strip()[:120]!r}"
    return f"{len(b.splitlines())} lines became {len(a.splitlines())}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--base")
    o = ap.parse_args()
    root = pathlib.Path(o.root).resolve()
    shapes = [s for s in collector_shapes.SHAPES if s[0] in CHARTS]
    check({s[0] for s in shapes} == set(CHARTS) and len(shapes) >= 7, f"{len(shapes)} shapes of the three charts are compared")
    off = {}
    for chart, shape, args, _ in shapes:
        off[(chart, shape)] = out = text(root, chart, args)
        check(not COPY.search(out), f"{chart} [{shape}]: nothing of the copy is rendered")
        if chart != "otel-collector-deployment":
            check(text(root, chart, args, SIZE) == out, f"{chart} [{shape}]: queueBytes without an endpoint changes no byte")
    for chart in CHARTS:
        check(COPY.search(text(root, chart, [], ENDPOINT)), f"(control) {chart} with an endpoint: the search finds the copy")
    if not o.base:
        print("no --base given: the comparison with earlier charts was not run")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(o.base)
            if not (base / "charts").is_dir():
                base = pathlib.Path(tmp)
                tar = subprocess.run(["git", "-C", str(root), "archive", o.base, "charts", "tests/fixtures"], capture_output=True, check=True).stdout
                subprocess.run(["tar", "-x", "-C", tmp], input=tar, check=True)
            base = base.resolve()
            for chart, shape, args, _ in shapes:
                lacks = [a for i, a in enumerate(args) if args[i - 1:i] == ["-f"] and not (base / a).is_file()]
                if lacks:  # a shape that came later than the base has nothing to be compared with
                    print(f"not compared: {chart} [{shape}]: the base has no {', '.join(lacks)}")
                    continue
                now, was = version(root, chart), version(base, chart)
                a, n = masked(off[(chart, shape)], chart, now)
                b, m = masked(text(base, chart, args), chart, was)
                check(a == b and n == m, f"{chart} [{shape}]: the text is that of {was}, {now} replaced in {n} labels" + ("" if a == b else f" ({first_difference(a, b)})"))
            chart, shape, args, _ = shapes[0]
            a, _ = masked(text(root, chart, args, ["--set", "opentelemetry-collector.config.processors.batch.send_batch_size=9999"]), chart, version(root, chart))
            b, _ = masked(text(base, chart, args), chart, version(base, chart))
            check(a != b, f"(control) a changed number is seen ({first_difference(a, b)})")
    print(f"{len(FAILS)} failed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
