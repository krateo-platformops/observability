#!/usr/bin/env python3
"""The ClickHouse server and Keeper images must be pinned by an EXACT version tag.

operator v0.0.7 (ClickHouse/clickhouse-operator api/v1alpha1/defaults.go) defaults an empty
`containerTemplate.image.tag` to `latest`, and ContainerImage.String() then prefers the tag over
`hash`. So a hash-only pin silently becomes `latest`: krateo-observability 0.1.43/0.1.44 did exactly
that, and the 2026-11-11 roll on a production cluster ran clickhouse-server:latest (26.10.3.7) instead of the
intended 26.8.36.3. This renders the chart, applies the operator's rule to both CRs, and fails unless
each resolves to `<repository>:<exact version>`. It also checks the ClickHouse client image of
krateo-audit-worm's Jobs, a plain image whose floating tag pulled each new build.

Run: python3 tests/clickhouse-image-pin.py [repo-root]    Exit 0 = both pinned.
"""
import pathlib
import re
import subprocess
import sys

import yaml
from vendored import require as require_vendored

EXACT = re.compile(r"^\d+\.\d+\.\d+(\.\d+)?(-alpine)?$")


def operator_image(img, default_repo):
    """api/v1alpha1: defaulting (tag "" -> "latest"), then ContainerImage.String()."""
    repo = img.get("repository") or default_repo
    tag = img.get("tag") or "latest"
    return f"{repo}:{tag}", tag


def pod_images(doc):
    """Every container image of a workload or CronJob."""
    spec = doc.get("spec") or {}
    if doc.get("kind") == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    pod = (spec.get("template") or {}).get("spec") or {}
    return [c["image"] for k in ("initContainers", "containers") for c in pod.get(k) or []]


def check_audit_worm(root):
    """krateo-audit-worm runs clickhouse-client from the server image in its Jobs: an exact tag, not
    a floating `24.8-alpine` that pulls each new build on the next pod."""
    chart = root / "charts" / "krateo-audit-worm"
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", "krateo-system"],
                         check=True, capture_output=True, text=True).stdout
    imgs = sorted({i for d in yaml.safe_load_all(out) if d for i in pod_images(d) if "clickhouse" in i})
    if not imgs:
        print("FAIL krateo-audit-worm: no ClickHouse image rendered, so nothing was checked")
        return 1
    fails = 0
    for i in imgs:
        tag = i.rsplit(":", 1)[1] if ":" in i.rsplit("/", 1)[-1] else ""
        ok = bool(EXACT.match(tag))
        print(f"{'ok  ' if ok else 'FAIL'} krateo-audit-worm: {i}" + ("" if ok else " (needs an exact version tag)"))
        fails += not ok
    return fails


def check_store_backup(root, server_tag):
    """krateo-store-backup runs BACKUP and clickhouse-client from the server image: an exact tag, the same one krateo-observability
    pins for the server (BACKUP's syntax and system.backups move between versions), and the AWS CLI image an exact tag too."""
    chart = root / "charts" / "krateo-store-backup"
    cmd = ["helm", "template", "x", str(chart), "-n", "krateo-system"]
    for f in sorted(chart.glob("ci/*-values.yaml")):
        cmd += ["-f", str(f)]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    imgs = sorted({i for d in yaml.safe_load_all(out) if d for i in pod_images(d)})
    ch = [i for i in imgs if "clickhouse" in i]
    if not ch or len(imgs) < 2:
        print("FAIL krateo-store-backup: its images were not rendered, so nothing was checked")
        return 1
    fails = 0
    for i in imgs:
        tag = i.rsplit(":", 1)[1] if ":" in i.rsplit("/", 1)[-1] else ""
        good = bool(EXACT.match(tag)) and (tag == server_tag or "clickhouse" not in i)
        print(f"{'ok  ' if good else 'FAIL'} krateo-store-backup: {i}" + ("" if good else f" (needs an exact version tag; the ClickHouse one the server's, {server_tag})"))
        fails += not good
    # The CI fallback for a registry limit compares the mirror's digest with a recorded one: the chart's tag must be in that table.
    lab_src = (chart / "tests" / "lab.py").read_text()
    for i in imgs:
        if "aws-cli" in i:
            tag = i.rsplit(":", 1)[1]
            good = f'"{tag}": "sha256:' in lab_src
            print(f"{'ok  ' if good else 'FAIL'} krateo-store-backup: the digest of {i} is in tests/lab.py S3CLI_DIGESTS" + ("" if good else " (add the tag and its digest)"))
            fails += not good
    return fails


def check_tls_docker_test(root, server_tag):
    """tests/collector-clickhouse-tls-docker.py runs the server the chart ships: it reads the image from the chart's values and holds no version of its own."""
    f = root / "tests" / "collector-clickhouse-tls-docker.py"
    text = f.read_text()
    literal = re.findall(r"clickhouse-server:\d[\w.\-]*", text)
    reads = "clickstack" in text and "containerTemplate" in text
    ok = reads and not literal
    print(f"{'ok  ' if ok else 'FAIL'} tests/collector-clickhouse-tls-docker.py reads the chart's server image" + ("" if ok else f" (found a version of its own: {literal})"))
    v = yaml.safe_load((root / "charts/krateo-observability/values.yaml").read_text())
    tag = v["clickstack"]["clickhouse"]["cluster"]["spec"]["containerTemplate"]["image"].get("tag")
    same = tag == server_tag
    print(f"{'ok  ' if same else 'FAIL'} the values path that test reads holds the tag the chart renders ({tag} / {server_tag})")
    return (not ok) + (not same)


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    chart = root / "charts" / "krateo-observability"
    require_vendored(str(chart))
    out = subprocess.run(["helm", "template", "x", str(chart), "-n", "krateo-system"],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    fails = 0
    for kind, default_repo in (("ClickHouseCluster", "docker.io/clickhouse/clickhouse-server"),
                               ("KeeperCluster", "docker.io/clickhouse/clickhouse-keeper")):
        crs = [d for d in docs if d.get("kind") == kind]
        if len(crs) != 1:
            print(f"FAIL {kind}: {len(crs)} rendered, expected 1"); fails += 1; continue
        img = ((crs[0]["spec"].get("containerTemplate") or {}).get("image") or {})
        ref, tag = operator_image(img, default_repo)
        ok = bool(EXACT.match(tag)) and "hash" not in img
        print(f"{'ok  ' if ok else 'FAIL'} {kind}: the operator runs {ref}"
              + ("" if ok else " (needs an exact version tag, and no hash, which the operator ignores)"))
        fails += not ok
    s = [d for d in docs if d.get("kind") == "ClickHouseCluster"][0]["spec"]["containerTemplate"]["image"].get("tag")
    k = [d for d in docs if d.get("kind") == "KeeperCluster"][0]["spec"].get("containerTemplate", {}).get("image", {}).get("tag")
    same = bool(s) and s == k
    print(f"{'ok  ' if same else 'FAIL'} server and Keeper on the same version ({s} / {k})"); fails += not same
    fails += check_audit_worm(root)
    fails += check_store_backup(root, s)
    fails += check_tls_docker_test(root, s)
    print(f"\n{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
