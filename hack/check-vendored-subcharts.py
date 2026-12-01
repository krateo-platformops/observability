#!/usr/bin/env python3
"""Check that the Helm subcharts vendored under charts/*/charts/ are exactly the ones the charts declare.

CI never downloads a subchart: every job reads the archive committed next to the chart that depends on it.
That is only safe while three things stay true, and this check holds all of them without any network:

  1. Every non-local dependency in a Chart.yaml (name, version) has its archive at charts/<chart>/charts/
     <name>-<version>.tgz, listed in hack/vendored-subcharts.json, and the file's sha256 is the manifest's.
  2. Nothing is vendored that nothing depends on: no archive on disk without a manifest entry, no manifest
     entry without a file, no entry without a Chart.yaml dependency, and no archive whose own Chart.yaml
     names a different chart or version than its filename.
  3. Chart.lock lists the same (name, version, repository) as Chart.yaml, and the manifest names the same
     repository, so the weekly provenance job (check-vendored-upstream.yaml) pulls what the chart asks for.

The manifest's "fixtures" are archives of older releases kept for tests only (tests/vendored.py seed-old); each is
checked by sha256 and by what it holds, and an unlisted file in the fixtures directory fails.

Run:  python3 hack/check-vendored-subcharts.py [repo-root] [--self-test]
Needs PyYAML. Exit 0 = every check passed. --self-test plants a tampered byte, a missing file, an extra file,
a version mismatch, a lock disagreement, a stale entry and a tampered, missing or unlisted fixture in a temporary copy; each must be reported.
"""
import hashlib
import json
import pathlib
import shutil
import sys
import tarfile
import tempfile

import yaml

MANIFEST = "hack/vendored-subcharts.json"
FIXTURES = "tests/fixtures/old-subcharts"  # test-only archives of older releases, not chart dependencies


def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def remote_deps(chart_yaml):
    """[(name, version, repository)] of the dependencies a Chart.yaml takes from a repository (not file://)."""
    doc = yaml.safe_load(chart_yaml.read_text()) or {}
    out = []
    for d in doc.get("dependencies") or []:
        repo = str(d.get("repository", ""))
        if repo.startswith("file://") or not repo:
            continue
        out.append((str(d["name"]), str(d["version"]), repo))
    return out


def lock_deps(lock):
    doc = yaml.safe_load(lock.read_text()) or {}
    return sorted((str(d["name"]), str(d["version"]), str(d.get("repository", ""))) for d in doc.get("dependencies") or [])


def archive_identity(tgz):
    """(name, version) from the Chart.yaml inside the archive, or None when it is not a readable chart."""
    try:
        with tarfile.open(tgz) as t:
            for m in t.getmembers():
                parts = m.name.split("/")
                if len(parts) == 2 and parts[1] == "Chart.yaml":
                    doc = yaml.safe_load(t.extractfile(m).read())
                    return str(doc["name"]), str(doc["version"])
    except (tarfile.TarError, OSError, KeyError, TypeError):
        return None
    return None


def check(root):
    """Every problem found, as strings; [] means the vendored subcharts are exactly what the charts declare."""
    root = pathlib.Path(root)
    problems = []
    mpath = root / MANIFEST
    if not mpath.is_file():
        return [f"{MANIFEST} is missing"]
    doc = json.loads(mpath.read_text())
    entries = doc["subcharts"]
    for e in doc.get("fixtures", []):
        p = e["path"]
        f = root / p
        if not p.startswith(FIXTURES + "/"):
            problems.append(f"{p}: a fixture must live under {FIXTURES}/")
        elif not f.is_file():
            problems.append(f"{p}: fixture archive is missing")
        elif sha256(f) != e["sha256"]:
            problems.append(f"{p}: fixture sha256 {sha256(f)} differs from the manifest's {e['sha256']}")
        elif archive_identity(f) != (e["name"], e["version"]) or p != f"{FIXTURES}/{e['name']}-{e['version']}.tgz":
            problems.append(f"{p}: fixture does not hold {e['name']} {e['version']} under its own name")
    listed = {e["path"] for e in doc.get("fixtures", [])}
    for f in sorted((root / FIXTURES).glob("*")):
        if f.relative_to(root).as_posix() not in listed:
            problems.append(f"{f.relative_to(root).as_posix()}: fixture file with no manifest entry")
    by_path = {}
    for e in entries:
        if e["path"] in by_path:
            problems.append(f"{MANIFEST}: {e['path']} is listed twice")
        by_path[e["path"]] = e

    wanted = {}  # path -> (chart, name, version, repo)
    for cy in sorted(root.glob("charts/*/Chart.yaml")):
        chart = cy.parent.name
        deps = remote_deps(cy)
        lock = cy.parent / "Chart.lock"
        if deps:
            if not lock.is_file():
                problems.append(f"charts/{chart}: has dependencies but no Chart.lock")
            elif lock_deps(lock) != sorted(deps):
                problems.append(f"charts/{chart}: Chart.lock {lock_deps(lock)} disagrees with Chart.yaml {sorted(deps)}")
        elif lock.is_file() and lock_deps(lock):
            problems.append(f"charts/{chart}: Chart.lock lists dependencies Chart.yaml does not declare")
        for name, version, repo in deps:
            wanted[f"charts/{chart}/charts/{name}-{version}.tgz"] = (chart, name, version, repo)

    for path, (chart, name, version, repo) in sorted(wanted.items()):
        e = by_path.get(path)
        if e is None:
            problems.append(f"{path}: Chart.yaml of {chart} depends on {name} {version} but {MANIFEST} has no entry for it")
            continue
        if (e["chart"], e["name"], e["version"], e["repository"]) != (f"charts/{chart}", name, version, repo):
            problems.append(f"{path}: manifest entry {e['chart']}/{e['name']} {e['version']} {e['repository']} "
                            f"differs from Chart.yaml's {name} {version} {repo}")
        f = root / path
        if not f.is_file():
            problems.append(f"{path}: vendored archive is missing")
        elif sha256(f) != e["sha256"]:
            problems.append(f"{path}: sha256 {sha256(f)} differs from the manifest's {e['sha256']}")
        elif archive_identity(f) != (name, version):
            problems.append(f"{path}: the archive's own Chart.yaml says {archive_identity(f)}, expected {(name, version)}")
    for path in sorted(by_path):
        if path not in wanted:
            problems.append(f"{path}: listed in {MANIFEST} but no Chart.yaml dependency asks for it")
    for f in sorted(root.glob("charts/*/charts/*")):
        rel = f.relative_to(root).as_posix()
        if rel not in wanted:
            problems.append(f"{rel}: vendored file that no Chart.yaml dependency asks for")
    return problems


# --- self-test ------------------------------------------------------------------------------------

def copy_tree(root, dest):
    """The files check() reads, copied: Chart.yaml, Chart.lock, charts/*, the manifest."""
    for f in list(root.glob("charts/*/Chart.yaml")) + list(root.glob("charts/*/Chart.lock")) + list(root.glob("charts/*/charts/*")):
        t = dest / f.relative_to(root)
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, t)
    for f in (root / FIXTURES).glob("*"):
        t = dest / f.relative_to(root)
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, t)
    (dest / "hack").mkdir(exist_ok=True)
    shutil.copy2(root / MANIFEST, dest / MANIFEST)


def self_test(root):
    root = pathlib.Path(root)
    failures = []

    def expect(label, mutate, needle):
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            copy_tree(root, t)
            mutate(t)
            found = check(t)
            ok = any(needle in p for p in found)
            print(f"{'ok  ' if ok else 'FAIL'}  {label}: {len(found)} problem(s)" + ("" if ok else f" (wanted one containing {needle!r}: {found})"))
            if not ok:
                failures.append(label)

    first = sorted(root.glob("charts/*/charts/*.tgz"))[0].relative_to(root)

    def tamper(t):
        b = bytearray((t / first).read_bytes())
        b[len(b) // 2] ^= 0xFF
        (t / first).write_bytes(bytes(b))

    def extra(t):
        (t / first.parent / "stray-1.0.0.tgz").write_bytes(b"x")

    def version(t):
        cy = t / first.parent.parent / "Chart.yaml"
        text = cy.read_text()
        name = first.name.rsplit("-", 1)[0]
        v = first.name[len(name) + 1:-4]
        assert f"version: {v}" in text or f'version: "{v}"' in text
        cy.write_text(text.replace(f'version: "{v}"', 'version: "9.9.9"').replace(f"version: {v}", "version: 9.9.9", 1))

    def lock(t):
        lk = t / first.parent.parent / "Chart.lock"
        lk.write_text(lk.read_text().replace("repository: ", "repository: https://example.invalid/", 1))

    def stale(t):
        m = json.loads((t / MANIFEST).read_text())
        m["subcharts"].append({**m["subcharts"][0], "path": "charts/x/charts/gone-1.0.0.tgz"})
        (t / MANIFEST).write_text(json.dumps(m))

    with tempfile.TemporaryDirectory() as tmp:
        t = pathlib.Path(tmp)
        copy_tree(root, t)
        clean = check(t)
        print(f"{'ok  ' if not clean else 'FAIL'}  positive control: an untouched copy has no problem {clean or ''}")
        if clean:
            failures.append("positive control")
    def tamper_fixture(t):
        p = sorted((t / FIXTURES).glob("*.tgz"))[0]
        b = bytearray(p.read_bytes())
        b[len(b) // 2] ^= 0xFF
        p.write_bytes(bytes(b))

    expect("a tampered fixture", tamper_fixture, "fixture sha256")
    expect("a missing fixture", lambda t: sorted((t / FIXTURES).glob("*.tgz"))[0].unlink(), "fixture archive is missing")
    expect("an unlisted fixture", lambda t: (t / FIXTURES / "stray-1.0.0.tgz").write_bytes(b"x"), "fixture file with no manifest entry")
    expect("a tampered byte", tamper, "differs from the manifest")
    expect("a missing file", lambda t: (t / first).unlink(), "vendored archive is missing")
    expect("an extra file", extra, "vendored file that no Chart.yaml dependency")
    expect("a version mismatch", version, "has no entry for it")
    expect("Chart.lock disagreeing with Chart.yaml", lock, "disagrees with Chart.yaml")
    expect("a manifest entry nothing depends on", stale, "listed in")
    print("self-test:", "FAILED " + ", ".join(failures) if failures else "all controls behaved")
    return 1 if failures else 0


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root = pathlib.Path(args[0] if args else ".").resolve()
    if "--self-test" in sys.argv:
        return self_test(root)
    problems = check(root)
    for p in problems:
        print("FAIL  " + p)
    if problems:
        return 1
    n = len(list(root.glob("charts/*/charts/*.tgz")))
    print(f"ok  {n} vendored subchart archive(s) match the manifest, Chart.yaml and Chart.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main())
