#!/usr/bin/env python3
"""Every chart declares the container images it runs, in the Chart.yaml annotation `krateo.io/images`.

The release's chart-images check (krateo-platformops/.github 3.9.0) finds images with one grep for
`image: <ref>`, so an image written any other way (a split repository/tag in a custom resource, an
environment variable of an operator) is never verified. A chart may NAME its images instead, one full ref
per line, and the check then probes each in the registry and requires it to occur literally in the render.
It cannot tell that the annotation is MISSING an image, and it does not read the values. This test is
that half: it renders every chart as the check does (default values plus ci/*-values.yaml, Kubernetes
1.34, policy/v1), collects what the render runs, and fails when

  * a run image is neither declared nor listed in KNOWN_UNDECLARED (with the reason it cannot be);
  * the annotation lists an image the render does not run, or one the check's own rules refuse (a ref that
    does not match its pattern, or does not occur literally in the render);
  * KNOWN_UNDECLARED lists an image the render no longer runs, or one that has become declarable.

A run image is the string value of every `image` key of every object but a CustomResourceDefinition (Pod
templates, CronJobs, initContainers, custom resources), an `image` map with `repository` and `tag` (joined
as repository:tag), and the operator image variables of OPERATOR_ENV. A tag followed by a digest is
compared by its tag, because the annotation pattern accepts a tag or a digest, not both.

Run: python3 tests/chart-images.py [repo-root]     Needs helm and PyYAML; the vendored subcharts are in charts/.
Exit 0 = every chart's annotation matches its render.
"""
import pathlib
import re
import subprocess
import sys

import yaml
from vendored import require as require_vendored

# The check's pattern for a declared ref (chart-images.yaml, `decl_ref_re`).
REF = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+"
                 r"(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|@sha256:[a-f0-9]{64})$")
TAGCHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")

# Environment variables of an operator Deployment whose value is a complete image the operator starts.
OPERATOR_ENV = {
    "mongodb-operator": {"MDB_COMMUNITY_AGENT_IMAGE", "VERSION_UPGRADE_HOOK_IMAGE", "READINESS_PROBE_IMAGE"},
}

# Images a render runs that the annotation cannot carry, with the reason. Each is checked to still be run.
KNOWN_UNDECLARED = {
    "krateo-observability": {
        "clickhouse/clickhouse-server:26.10.3.7":
            "ClickHouseCluster spec, split repository and tag: the joined ref is not in the render",
        "docker.io/clickhouse/clickhouse-keeper:26.10.3.7":
            "KeeperCluster spec, split repository and tag: the joined ref is not in the render",
        "busybox@sha256:1fcf5df59121b92d61e066df1788e8df0cc35623f5d62d9679a41e163b6a0cdb":
            "wait-for-mongodb init container of the vendored clickstack: a ref with no registry path is not "
            "a well-formed declaration",
    },
}


def normalize(ref):
    """repo:tag@sha256:... -> repo:tag; a digest-only ref stays."""
    m = re.match(r"^(.*:[^/@:]+)@sha256:[a-f0-9]{64}$", ref)
    return m.group(1) if m else ref


def run_images(docs, chart):
    found = set()

    def walk(o):
        if isinstance(o, dict):
            img = o.get("image")
            if isinstance(img, str):
                found.add(normalize(img))
            elif isinstance(img, dict) and isinstance(img.get("repository"), str) and img.get("tag"):
                found.add(f"{img['repository']}:{img['tag']}")
            if o.get("name") in OPERATOR_ENV.get(chart, ()) and isinstance(o.get("value"), str):
                found.add(normalize(o["value"]))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    for d in docs:
        if d and d.get("kind") != "CustomResourceDefinition":
            walk(d)
    return found


def literal_in(ref, text):
    """The check's rule: the ref occurs, not preceded by a ref character and not followed by a tag character."""
    start = 0
    while (i := text.find(ref, start)) >= 0:
        after = text[i + len(ref):i + len(ref) + 1]
        before = text[i - 1] if i else ""
        if (not after or after not in TAGCHARS) and (not before or before not in TAGCHARS and before != "/"):
            return True
        start = i + 1
    return False


def compare(chart, declared_raw, rendered, known):
    """Return the failure messages for one chart. declared_raw is the annotation text or None."""
    out = []
    docs = list(yaml.safe_load_all(rendered))
    run = run_images(docs, chart)
    declared = [l.strip() for l in (declared_raw or "").splitlines() if l.strip()]
    for ref in declared:
        if not REF.match(ref):
            out.append(f"declared {ref}: not a well-formed ref (the check refuses it)")
        elif not literal_in(ref, rendered):
            out.append(f"declared {ref}: does not occur literally in the render (the check refuses it)")
        if ref not in run:
            out.append(f"declared {ref}: the render does not run it")
    for ref in sorted(run - set(declared) - set(known)):
        out.append(f"run image {ref} is not declared in krateo.io/images (declare it, or list it in KNOWN_UNDECLARED with the reason)")
    for ref in sorted(known):
        if ref not in run:
            out.append(f"KNOWN_UNDECLARED lists {ref}, which the render no longer runs")
        elif REF.match(ref) and literal_in(ref, rendered):
            out.append(f"KNOWN_UNDECLARED lists {ref}, which is now declarable: declare it")
        if ref in declared:
            out.append(f"{ref} is both declared and in KNOWN_UNDECLARED")
    return out


def render(chart_dir):
    require_vendored(str(chart_dir))
    cmd = ["helm", "template", "verify", str(chart_dir), "--kube-version", "1.34.0", "--api-versions", "policy/v1"]
    for f in sorted(chart_dir.glob("ci/*-values.yaml")):
        cmd += ["-f", str(f)]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def controls():
    """The comparison must see each failure it claims to."""
    fails = 0
    base = "kind: Pod\nspec:\n  containers:\n    - name: a\n      image: reg.example/team/app:1.2.3\n"
    cases = [
        ("clean", "reg.example/team/app:1.2.3\n", base, {}, False),
        ("undeclared run image", "", base, {}, True),
        ("declared but not run", "reg.example/team/app:1.2.3\nreg.example/team/other:9.9.9\n", base, {}, True),
        ("tag prefix is not a match", "reg.example/team/app:1.2\n", base, {}, True),
        ("tag then digest is compared by its tag", "reg.example/team/app:1.2.3\n",
         base.replace("1.2.3", "1.2.3@sha256:" + "a" * 64), {}, False),
        ("split image is run and not declarable", "reg.example/team/app:1.2.3\n",
         base + "---\nkind: X\nspec:\n  image:\n    repository: reg.example/team/db\n    tag: '7'\n",
         {"reg.example/team/db:7": "split"}, False),
        ("known entry no longer run", "reg.example/team/app:1.2.3\n", base, {"reg.example/team/gone:1": "x"}, True),
        ("a CRD's image schema is not an image", "reg.example/team/app:1.2.3\n",
         base + "---\nkind: CustomResourceDefinition\nspec:\n  image:\n    repository: {type: string}\n", {}, False),
    ]
    for name, decl, rendered, known, want_fail in cases:
        got = bool(compare("c", decl, rendered, known))
        ok = got == want_fail
        print(f"{'ok  ' if ok else 'FAIL'} control: {name}", flush=True)
        fails += not ok
    return fails


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    fails = controls()
    charts = sorted(p.parent for p in (root / "charts").glob("*/Chart.yaml"))
    for chart_dir in charts:
        name = chart_dir.name
        meta = yaml.safe_load((chart_dir / "Chart.yaml").read_text())
        declared = (meta.get("annotations") or {}).get("krateo.io/images")
        problems = compare(name, declared, render(chart_dir), KNOWN_UNDECLARED.get(name, {}))
        if problems:
            fails += len(problems)
            for p in problems:
                print(f"FAIL {name}: {p}")
        else:
            print(f"ok   {name}: {len((declared or '').split())} declared, "
                  f"{len(KNOWN_UNDECLARED.get(name, {}))} known undeclared, the render runs exactly those")
    for u in sorted(set(KNOWN_UNDECLARED) - {c.name for c in charts}):
        print(f"FAIL KNOWN_UNDECLARED names a chart that does not exist: {u}")
        fails += 1
    print(f"\n{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
