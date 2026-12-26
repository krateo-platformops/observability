#!/usr/bin/env python3
"""The two core-provider files the definition alerts are held to: copies in this repository, and the pin that says which release they are from.

hack/core-provider-pin.yaml names the tag and three sha256. tests/fixtures/core-provider-<tag>/ holds
  cd-ready-reasons.json   the rows of docs/cd-ready-reasons.json, one per line, with the five fields a check reads (condition, status,
                          reason, verdict, clearance.kind); the file itself has the tag and the source's sha256 in it
  engine-log-lines.md     docs/internals/engine-log-lines.md, byte for byte

hack/check-cd-ready-reasons.py reads them through load(), so a pull request needs no network. load() ends red when the tag has no copies
(the pin moved without them), when a copy is not the one whose sha256 is pinned, and when the table names another tag than the pin.

To move the pin:      python3 hack/core_provider_pin.py --tag 2.13.165   (reads the release, writes the copies and the pin, removes the old copies)
Against the release:  python3 hack/core_provider_pin.py --check          (weekly in check-vendored-upstream.yaml; the only use of the network in CI)
"""
import argparse
import hashlib
import json
import pathlib
import re
import shutil
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tests"))
from fetch_url import fetch  # noqa: E402  (a few tries for a busy server, then red)

PIN = "hack/core-provider-pin.yaml"
URL = "https://raw.githubusercontent.com/krateo-platformops/core-provider/{tag}/{path}"
TABLE, CONTRACT = "cd-ready-reasons.json", "engine-log-lines.md"
SOURCES = {TABLE: "docs/cd-ready-reasons.json", CONTRACT: "docs/internals/engine-log-lines.md"}
# key in the pin -> what it is the sha256 of
KEYS = {"tableSourceSha256": "the table as released", "tableSha256": f"the copy {TABLE}", "contractSha256": f"{CONTRACT}, released and copied"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def folder(root, tag):
    return pathlib.Path(root) / "tests/fixtures" / f"core-provider-{tag}"


def read_pin(root):
    text = (pathlib.Path(root) / PIN).read_text()
    out = {}
    for key, form in [("tag", r"\d+\.\d+\.\d+")] + [(k, r"[0-9a-f]{64}") for k in KEYS]:
        found = re.findall(rf"^{key}:[ \t]*({form})[ \t]*$", text, re.M)
        if len(found) != 1:
            raise SystemExit(f"FAIL {PIN} has {len(found)} lines `{key}:` with a value of the right form, want 1")
        out[key] = found[0]
    return out


def extract(source, tag):
    """The copy of the table made from the released file. The same input gives the same bytes."""
    rows = []
    for r in json.loads(source)["reasons"]:
        rows.append({"condition": r["condition"], "status": r["status"], "reason": r["reason"], "verdict": r.get("verdict"),
                     "clearance": {"kind": (r.get("clearance") or {}).get("kind")}})
    head = {"tag": tag, "source": SOURCES[TABLE], "sourceSha256": sha(source), "note": "Written by hack/core_provider_pin.py, five fields of each row. Not edited by hand."}
    lines = ",\n".join("  " + json.dumps(r) for r in rows)
    return (json.dumps(head, indent=1)[:-2] + ',\n "reasons": [\n' + lines + "\n ]\n}\n").encode()


def load(root):
    """(tag, table text, contract text) from the copies, held to the pin. Never uses the network."""
    pin = read_pin(root)
    tag, d, got = pin["tag"], folder(root, pin["tag"]), {}
    for name, key in ((TABLE, "tableSha256"), (CONTRACT, "contractSha256")):
        p = d / name
        if not p.is_file():
            raise SystemExit(f"FAIL {PIN} names tag {tag}, and there is no copy {p.relative_to(root)}: run python3 hack/core_provider_pin.py --tag {tag}")
        got[name] = p.read_bytes()
        if sha(got[name]) != pin[key]:
            raise SystemExit(f"FAIL {p.relative_to(root)} has sha256 {sha(got[name])}, {PIN} pins {pin[key]} ({key})")
    head = json.loads(got[TABLE])
    if head.get("tag") != tag or head.get("sourceSha256") != pin["tableSourceSha256"]:
        raise SystemExit(f"FAIL the copy of the table is from tag {head.get('tag')} (source sha256 {head.get('sourceSha256')}), {PIN} names {tag} ({pin['tableSourceSha256']})")
    return tag, got[TABLE].decode(), got[CONTRACT].decode()


def released(tag, get):
    source, contract = (get(URL.format(tag=tag, path=SOURCES[n])) for n in (TABLE, CONTRACT))
    table = extract(source, tag)
    return {TABLE: table, CONTRACT: contract}, {"tableSourceSha256": sha(source), "tableSha256": sha(table), "contractSha256": sha(contract)}


def move(root, tag, get=fetch):
    """Copies and pin for `tag`. Everything is read before anything is written."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", tag):
        raise SystemExit(f"FAIL {tag!r} is not a release tag (1.2.3)")
    old = read_pin(root)["tag"]
    files, sums = released(tag, get)
    d = folder(root, tag)
    d.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (d / name).write_bytes(data)
    p = pathlib.Path(root) / PIN
    text = p.read_text()
    for key, value in {"tag": tag, **sums}.items():
        text = re.sub(rf"^{key}:.*$", f"{key}: {value}", text, flags=re.M)
    p.write_text(text)
    if old != tag and folder(root, old).is_dir():
        shutil.rmtree(folder(root, old))
    load(root)
    print(f"ok   {PIN} and {d.relative_to(root)} are core-provider {tag} (before: {old}). Now run hack/check-cd-ready-reasons.py: it says which reasons the alerts lack")


def check(root, get=fetch):
    """The copies are what the release holds."""
    tag, _, _ = load(root)
    pin = read_pin(root)
    _, sums = released(tag, get)
    bad = [f"{KEYS[k]}: the release gives {sums[k]}, pinned {pin[k]}" for k in KEYS if sums[k] != pin[k]]
    for b in bad:
        print(f"FAIL core-provider {tag}: {b}")
    if bad:
        raise SystemExit(1)
    print(f"ok   the copies are the files of core-provider {tag}: {len(KEYS)} sha256 equal")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(pathlib.Path(__file__).resolve().parent.parent))
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--tag")
    what.add_argument("--check", action="store_true")
    a = ap.parse_args()
    root = pathlib.Path(a.root).resolve()
    check(root) if a.check else move(root, a.tag)


if __name__ == "__main__":
    main()
