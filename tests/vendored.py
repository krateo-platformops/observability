"""The vendored Helm subcharts, as the suites use them. CI never downloads a subchart (hack/vendored-subcharts.json).

  require(chart_dir)           exit with a clear message unless charts/<name>-<version>.tgz is present for every
                               repository dependency of the chart. Replaces `helm dependency build`.
  seed_old(old_dir, new_dir)   for a chart extracted from an older commit, which has no charts/ directory: copy the
                               current chart's vendored archive in when the old Chart.yaml pins the same version of the
                               dependency, and exit with a clear message when it pins another one. Never fetches.

CLI: python3 tests/vendored.py require DIR | seed-old OLD_DIR NEW_DIR
"""
import pathlib
import shutil
import sys

import yaml


def deps(chart_dir):
    doc = yaml.safe_load((pathlib.Path(chart_dir) / "Chart.yaml").read_text()) or {}
    return [(str(d["name"]), str(d["version"])) for d in doc.get("dependencies") or []
            if not str(d.get("repository", "")).startswith("file://")]


def require(chart_dir):
    chart_dir = pathlib.Path(chart_dir)
    missing = [f"{n}-{v}.tgz" for n, v in deps(chart_dir) if not (chart_dir / "charts" / f"{n}-{v}.tgz").is_file()]
    if missing:
        raise SystemExit(f"{chart_dir}: the vendored subchart archive is missing from {chart_dir / 'charts'}: {', '.join(missing)}. "
                         "Nothing is downloaded: commit the archive (see docs/release.md, 'Bumping a subchart').")


def seed_old(old_dir, new_dir):
    old_dir, new_dir = pathlib.Path(old_dir), pathlib.Path(new_dir)
    have = dict(deps(new_dir))
    for name, version in deps(old_dir):
        if have.get(name) != version:
            raise SystemExit(f"{old_dir}: the old chart pins {name} {version}, the vendored archive is {name} {have.get(name)}. "
                             "The older commit has no archive and nothing is downloaded, so this comparison cannot run for it.")
        src = new_dir / "charts" / f"{name}-{version}.tgz"
        if not src.is_file():
            raise SystemExit(f"{src}: the vendored archive is missing; nothing is downloaded")
        (old_dir / "charts").mkdir(exist_ok=True)
        shutil.copy2(src, old_dir / "charts" / src.name)
        print(f"{old_dir}: {src.name} copied in from {new_dir} (same version pinned)")


if __name__ == "__main__":
    if sys.argv[1:2] == ["require"] and len(sys.argv) == 3:
        require(sys.argv[2])
    elif sys.argv[1:2] == ["seed-old"] and len(sys.argv) == 4:
        seed_old(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit(__doc__)
