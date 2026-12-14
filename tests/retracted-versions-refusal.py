#!/usr/bin/env python3
"""Shows tests/retracted-versions.py REFUSING bad lists, and still passing the good ones.

A guard that has only been seen passing proves nothing. This runs the real check (--offline, so no
registry) against temp copies of the list:

  - an entry naming a chart this repo does not publish         -> must exit non-zero, naming the chart
  - an entry whose use equals its version                       -> must exit non-zero
  - an entry that is not semver                                 -> must exit non-zero
  - an empty `retracted: []`                                    -> must exit zero (nothing retracted is fine)
  - the repo's own list                                         -> must exit zero
  - published-charts.yaml with a chart missing                  -> must exit non-zero, naming the missing chart
  - published-charts.yaml with an extra chart                   -> must exit non-zero, naming the extra chart
  - published-charts.yaml out of order                          -> must exit non-zero
  - the repo's own published-charts.yaml                        -> must exit zero (the default run above)
  - a fixture chart with no org.opencontainers.image.source     -> must exit non-zero, naming the chart
  - a fixture chart with a different source value               -> must exit non-zero
  - a fixture chart with the exact annotation                   -> must exit zero

Run: python3 tests/retracted-versions-refusal.py
"""
import pathlib
import subprocess
import sys
import tempfile

import yaml

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
CHECK = HERE / "retracted-versions.py"
REASON = "A reason that is long enough to pass the length check, written for this fixture only."


def published():
    return sorted(yaml.safe_load(f.read_text())["name"] for f in ROOT.glob("charts/*/Chart.yaml"))


def entry(**kw):
    e = {"version": "0.1.1", "charts": [published()[0]], "use": "0.1.2", "reason": REASON}
    e.update(kw)
    return e


def fixture_chart(root, name, annotations):
    d = root / name
    d.mkdir(parents=True)
    meta = {"apiVersion": "v2", "name": name, "version": "0.0.1"}
    if annotations is not None:
        meta["annotations"] = annotations
    (d / "Chart.yaml").write_text(yaml.safe_dump(meta))


def run(doc, pub=None, charts=None):
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / "retracted-versions.yaml"
        f.write_text(yaml.safe_dump(doc))
        cmd = [sys.executable, str(CHECK), "--offline", "--file", str(f)]
        if pub is not None:
            p = pathlib.Path(d) / "published-charts.yaml"
            p.write_text(yaml.safe_dump({"charts": pub}, sort_keys=False))
            cmd += ["--published-file", str(p)]
        if charts is not None:
            cd = pathlib.Path(d) / "charts"
            for name, ann in charts.items():
                fixture_chart(cd, name, ann)
            cmd += ["--charts-dir", str(cd)]
            if pub is None:
                p = pathlib.Path(d) / "published-charts.yaml"
                p.write_text(yaml.safe_dump({"charts": sorted(charts)}, sort_keys=False))
                cmd += ["--published-file", str(p)]
        r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def main():
    assert published(), "this repo publishes no chart: the fixtures below would test nothing"
    cases = [
        ("unpublished chart", {"retracted": [entry(charts=["not-a-chart-we-publish"])]}, False, "chart not-a-chart-we-publish is published"),
        ("use == version", {"retracted": [entry(use="0.1.1")]}, False, "use differs from version"),
        ("version not semver", {"retracted": [entry(version="latest")]}, False, "version and use are semver"),
        ("empty list", {"retracted": []}, True, None),
        ("the repo's own list", yaml.safe_load((ROOT / "retracted-versions.yaml").read_text()), True, None),
    ]
    own = yaml.safe_load((ROOT / "retracted-versions.yaml").read_text())
    pub = published()
    cases += [
        ("published list, chart missing", own, False, f"no published chart is missing (missing: ['{pub[0]}'])", pub[1:]),
        ("published list, extra chart", own, False, "no chart is listed that this repo does not publish (extra: ['zzz-not-ours'])", pub + ["zzz-not-ours"]),
        ("published list, unsorted", own, False, "charts are sorted", list(reversed(pub))),
        ("published list, exact", own, True, None, pub),
    ]
    src = "org.opencontainers.image.source"
    good = "https://github.com/krateo-platformops/observability"
    cases += [
        ("fixture chart without the source annotation", {"retracted": []}, False, f"zz-no-annotation: annotations[{src}]", None, {"zz-no-annotation": None}),
        ("fixture chart with other annotations only", {"retracted": []}, False, f"zz-other: annotations[{src}]", None, {"zz-other": {"krateo.io/images": "x"}}),
        ("fixture chart with a different source", {"retracted": []}, False, f"zz-wrong: annotations[{src}]", None, {"zz-wrong": {src: "https://github.com/someone/else"}}),
        ("fixture chart with the exact source", {"retracted": []}, True, None, None, {"zz-ok": {src: good, "krateo.io/images": "x"}}),
    ]
    bad = 0
    for name, doc, want_pass, needle, *rest in cases:
        rc, out = run(doc, rest[0] if rest else None, rest[1] if len(rest) > 1 else None)
        ok = (rc == 0) == want_pass and (needle is None or any(needle in l and l.startswith("FAIL") for l in out.splitlines()))
        print(("ok   " if ok else "FAIL ") + f"{name}: exit {rc}, expected {'pass' if want_pass else 'refusal'}")
        if not ok:
            bad += 1
            print(out)
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
