#!/usr/bin/env python3
"""The SLO defaults (0.1.52): the chart's cmp-slo-* Alerts and slo-span-* Metrics equal the CMP SLO generator's.

The five SLO objects were proven on a production cluster on 2026-11-10, applied there from the CMP team's SLO
generator. From 0.1.52 the chart ships them, under the same names so the live CRs (and the HyperDX
alerts alert-provider keeps their ids for) are adopted, not recreated. This test keeps the two sources
from drifting apart:

1. Fixture. tests/fixtures/slo-objects-render.yaml is the generator's output at the commit its header
   names. Every object in it must render from the chart with the same kind, apiVersion, name and
   namespace, and a spec EQUAL to the fixture's: same keys, same values, same JSON types (500 an
   integer, 0.001 a number, "true" a string). Nothing in the chart's render may carry one of those
   names without being in the fixture.
2. Metadata. Each of the five carries exactly the chart's standard labels
   (app.kubernetes.io/managed-by: Helm, app.kubernetes.io/part-of: krateo-observability,
   krateo.io/defaults-set: krateo-observability) and nothing else, and, on an Alert, only the about-composition annotation (Helm adds its own
   ownership metadata when it applies them).
3. References. Every rendered metric Alert names a rendered Metric (alert-provider refuses one whose
   Metric is missing).
4. Counts and gates. Default render: 73 Alerts (the core tier) and 13 Metrics; with defaultAlerts.extended,
   80 Alerts; with defaultAlerts.gates.certificateAuthorities, 3 more of each (76 and 83); with defaultAlerts.gates.authnRunningLine or with defaultAlerts.gates.authnCertificateTimeouts, 2 more (75); with defaultAlerts.enabled=false, none of either.
5. Threshold. The `threshold` of every rendered Alert is a YAML number, and only the ratio alert's is a
   fraction.

Run: python3 tests/slo-defaults.py [repo-root]
Exit 0 = every expectation held, 1 = at least one did not.
"""
import pathlib
import subprocess
import sys

import yaml

CHART = "charts/krateo-observability"
FIXTURE = "tests/fixtures/slo-objects-render.yaml"
NAMESPACE = "krateo-system"
RELEASE = "krateo-observability"
STANDARD_LABELS = {
    "app.kubernetes.io/managed-by": "Helm",  # .Release.Service; `helm template` and `helm install` both say Helm
    "app.kubernetes.io/part-of": "krateo-observability",
    "krateo.io/defaults-set": "krateo-observability",
}
COUNTS = {  # (Alerts, Metrics)
    "default": (73, 13),
    "extended": (80, 13),
    "authorities": (76, 13),  # the default render with defaultAlerts.gates.certificateAuthorities: the three CA alerts
    "extended+authorities": (83, 13),
    "authn": (75, 13),  # with defaultAlerts.gates.authnRunningLine: the two authn alerts
    "authn certificates": (75, 13),  # with defaultAlerts.gates.authnCertificateTimeouts: the two about certificates
    "disabled": (0, 0),
}

failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def render(root, *args):
    out = subprocess.run(
        ["helm", "template", RELEASE, str(root / CHART), "--namespace", NAMESPACE, *args],
        check=True, capture_output=True, text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d and d.get("kind") in ("Alert", "Metric")]


def typed(v):
    """A value with its JSON type spelled out, so 500 != 500.0 and 1 != True."""
    if isinstance(v, dict):
        return {k: typed(x) for k, x in v.items()}
    if isinstance(v, list):
        return [typed(x) for x in v]
    return (type(v).__name__, v)


def diff(a, b, path=""):
    out = []
    for k in sorted(set(a) | set(b)):
        p = f"{path}.{k}" if path else k
        if k not in a:
            out.append(f"{p}: only in the chart ({b[k]!r})")
        elif k not in b:
            out.append(f"{p}: missing from the chart (fixture {a[k]!r})")
        elif isinstance(a[k], dict) and isinstance(b[k], dict):
            out += diff(a[k], b[k], p)
        elif typed(a[k]) != typed(b[k]):
            out.append(f"{p}: fixture {a[k]!r} ({type(a[k]).__name__}), chart {b[k]!r} ({type(b[k]).__name__})")
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    fixture = [d for d in yaml.safe_load_all((root / FIXTURE).read_text()) if d]
    check(len(fixture) == 5, f"fixture holds 5 objects ({len(fixture)})")

    docs = render(root)
    by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    names = {d["metadata"]["name"] for d in fixture}

    # 1 + 2: each fixture object, rendered identically, with the chart's own labels.
    for want in fixture:
        key = (want["kind"], want["metadata"]["name"])
        got = by_key.get(key)
        check(got is not None, f"{key[0]} {key[1]} renders")
        if got is None:
            continue
        check(got["apiVersion"] == want["apiVersion"], f"{key[1]}: apiVersion {got['apiVersion']}")
        check(got["metadata"]["namespace"] == want["metadata"]["namespace"] == NAMESPACE,
              f"{key[1]}: namespace {got['metadata']['namespace']}")
        # severity is the chart's own addition to an Alert (the generator's fixture predates it): it must be a
        # valid level, and the rest of the spec still equals the fixture's. A Metric has none.
        if key[0] == "Alert":
            check(got["spec"].get("severity") in ("Critical", "High", "Medium", "Low"), f"{key[1]}: severity {got['spec'].get('severity')!r} is a valid level")
        d = diff(want["spec"], {k: v for k, v in got["spec"].items() if k != "severity"})
        check(not d, f"{key[1]}: spec equals the generator's" + ("" if not d else ": " + "; ".join(d)))
        check(got["metadata"].get("labels") == STANDARD_LABELS,
              f"{key[1]}: labels are exactly the chart's standard three ({got['metadata'].get('labels')})")
        # an Alert carries exactly the chart's about-composition annotation (0.1.119); a Metric none
        want_ann = {"observability.krateo.io/about-composition": "false"} if key[0] == "Alert" else None
        check((got["metadata"].get("annotations") or None) == want_ann, f"{key[1]}: annotations are {want_ann} in the render")

    stray = sorted(n for (k, n) in by_key if (n.startswith("cmp-slo-") or n.startswith("slo-span-")) and n not in names)
    check(not stray, f"no cmp-slo-*/slo-span-* object outside the fixture ({stray})")

    # 3: every metric Alert's Metric is rendered.
    metrics = {n for (k, n) in by_key if k == "Metric"}
    for (k, n), d in sorted(by_key.items()):
        ref = (d["spec"].get("metricRef") or {}).get("name") if k == "Alert" else None
        if ref:
            check(ref in metrics, f"{n}: its Metric {ref} renders")

    # Every default Alert and Metric, the extended tier included: managed-by is the release service, and the
    # defaults-set label is there to select them. No object carries the old value.
    for label, args in (("default", ()), ("extended", ("--set", "defaultAlerts.extended=true"))):
        for d in docs if label == "default" else render(root, *args):
            lab = d["metadata"].get("labels") or {}
            n = f"{label} {d['kind']} {d['metadata']['name']}"
            check(lab.get("app.kubernetes.io/managed-by") == "Helm", f"{n}: managed-by is Helm ({lab.get('app.kubernetes.io/managed-by')!r})")
            check(lab.get("krateo.io/defaults-set") == "krateo-observability", f"{n}: carries krateo.io/defaults-set")

    # 5: thresholds are numbers; only the ratio alert's is a fraction.
    for (k, n), d in sorted(by_key.items()):
        if k != "Alert":
            continue
        t = d["spec"]["threshold"]
        check(isinstance(t, (int, float)) and not isinstance(t, bool), f"{n}: threshold {t!r} is a number")
        if isinstance(t, float):
            check(n == "cmp-slo-api-error-ratio", f"{n}: the only fractional threshold is the ratio alert's ({t!r})")

    # 4: counts per gate.
    for label, args in (("default", ()), ("extended", ("--set", "defaultAlerts.extended=true")),
                        ("authorities", ("--set", "defaultAlerts.gates.certificateAuthorities=true")),
                        ("extended+authorities", ("--set", "defaultAlerts.extended=true", "--set", "defaultAlerts.gates.certificateAuthorities=true")),
                        ("authn", ("--set", "defaultAlerts.gates.authnRunningLine=true")),
                        ("authn certificates", ("--set", "defaultAlerts.gates.authnCertificateTimeouts=true")),
                        ("disabled", ("--set", "defaultAlerts.enabled=false"))):
        rendered = docs if label == "default" else render(root, *args)
        alerts = sum(1 for d in rendered if d["kind"] == "Alert")
        mets = sum(1 for d in rendered if d["kind"] == "Metric")
        check((alerts, mets) == COUNTS[label], f"{label}: {alerts} Alerts, {mets} Metrics (want {COUNTS[label]})")

    print()
    if failures:
        print(f"{len(failures)} expectation(s) failed")
        return 1
    print("every expectation held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
