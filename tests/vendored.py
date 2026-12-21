"""The vendored Helm subcharts, as the suites use them. CI never downloads a subchart (hack/vendored-subcharts.json).

  require(chart_dir)           exit with a clear message unless charts/<name>-<version>.tgz is present for every
                               repository dependency of the chart. Replaces `helm dependency build`.
  seed_old(old_dir, new_dir)   for a chart extracted from an older commit, which has no charts/ directory: copy in the
                               archive its Chart.lock pins, from the current chart's charts/ when the version is the
                               same, else from tests/fixtures/old-subcharts/; exit with a clear message when neither
                               has it. Never fetches.

CLI: python3 tests/vendored.py require DIR | seed-old OLD_DIR NEW_DIR
"""
import pathlib
import shutil
import sys
import tarfile

import yaml

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "old-subcharts"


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


def default_values(chart_dir, name):
    """The default values.yaml of the vendored subchart `name`, read from its archive in chart_dir/charts (never from the network)."""
    archives = sorted((pathlib.Path(chart_dir) / "charts").glob(f"{name}-*.tgz"))
    if len(archives) != 1:
        raise SystemExit(f"{chart_dir}/charts has {len(archives)} archives for {name}, want exactly one")
    with tarfile.open(archives[0]) as t:
        return yaml.safe_load(t.extractfile(f"{name}/values.yaml").read()) or {}


def published_secrets(chart_dir):
    """What upstream clickstack publishes as its default clickstack.secrets (key -> value), taken from the vendored archive at call
    time. Nothing here is a literal of this repository: a new clickstack release is read as it comes."""
    s = ((default_values(chart_dir, "clickstack").get("clickstack") or {}).get("secrets")) or {}
    return {str(k): str(v) for k, v in s.items() if v not in (None, "")}


def pinned(chart_dir):
    """(name, version) the chart pins: its Chart.lock when it has one (what `dependency build` would fetch), else Chart.yaml."""
    lock = pathlib.Path(chart_dir) / "Chart.lock"
    if lock.is_file():
        doc = yaml.safe_load(lock.read_text()) or {}
        return [(str(d["name"]), str(d["version"])) for d in doc.get("dependencies") or []
                if not str(d.get("repository", "")).startswith("file://")]
    return deps(chart_dir)


def seed_old(old_dir, new_dir):
    old_dir, new_dir = pathlib.Path(old_dir), pathlib.Path(new_dir)
    for name, version in pinned(old_dir):
        fname = f"{name}-{version}.tgz"
        for where, src in (("the current chart's vendored archive", new_dir / "charts" / fname),
                           ("the old-release fixtures", FIXTURES / fname)):
            if src.is_file():
                (old_dir / "charts").mkdir(exist_ok=True)
                shutil.copy2(src, old_dir / "charts" / fname)
                print(f"{old_dir}: {fname} copied in from {where}")
                break
        else:
            raise SystemExit(f"{old_dir}: the old chart pins {name} {version}; neither {new_dir / 'charts'} nor {FIXTURES} has {fname}. "
                             "Nothing is downloaded: commit the archive as a fixture and list it in hack/vendored-subcharts.json.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["require"] and len(sys.argv) == 3:
        require(sys.argv[2])
    elif sys.argv[1:2] == ["seed-old"] and len(sys.argv) == 4:
        seed_old(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit(__doc__)
