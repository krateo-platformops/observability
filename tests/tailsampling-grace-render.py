#!/usr/bin/env python3
"""The tail sampler keeps serving after its address is off the Service's list. On `helm template` output (no cluster):
  1. the collector's container waits in preStop with the kubelet's own `sleep` action (the image has no shell and no sleep program, so never `exec`);
  2. the wait is longer than a sender may go on with an old address: a DNS answer cached for 30 s, and the senders' own look-up interval
     (loadbalancing's resolver in otel-collector-daemonset, 5 s unless the chart sets it) with 1 s for the answer;
  3. terminationGracePeriodSeconds leaves the collector at least 30 s (the Kubernetes default) after the wait, for its own end;
  4. the Service is headless and does not list pods that are not ready: a stopping pod must leave the list, else the wait has no use.
  5. the chart refuses to render a grace period under the wait plus 30 s, and names the value to change.
  CONTROLS: the same check is red without the wait, with a wait of 10 s, with the default grace period, and with a Service that lists every pod;
  the refusal does not hit a grace period of exactly the wait plus 30 s, nor a pod without a wait.
Run: python3 tests/tailsampling-grace-render.py [repo-root]    Needs helm and PyYAML."""
import copy
import pathlib
import re
import subprocess
import sys

import yaml

CACHE, ANSWER, OWN_END = 30, 1, 30
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def interval(root):
    """Seconds between two look-ups of a sender."""
    v = yaml.safe_load((root / "charts/otel-collector-daemonset/values.yaml").read_text())
    dns = v["opentelemetry-collector"]["config"]["exporters"]["loadbalancing"]["resolver"]["dns"]
    m = re.fullmatch(r"(\d+)s", str(dns.get("interval", "5s")))
    if not m:
        raise SystemExit(f"FAIL  the senders' look-up interval is not in whole seconds: {dns['interval']}")
    return int(m[1])


def template(root, *sets):
    args = ["helm", "template", "x", str(root / "charts/otel-collector-tailsampling"), "-n", "krateo-system"]
    for s in sets:
        args += ["--set", s]
    return subprocess.run(args, capture_output=True, text=True)


def render(root, *sets):
    r = template(root, *sets)
    if r.returncode:
        raise SystemExit(f"FAIL  the chart does not render {sets}: {r.stderr.strip()[-600:]}")
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def wrong(docs, every):
    """What is not as it must be; empty = fine."""
    pods = [d["spec"]["template"]["spec"] for d in docs if d["kind"] in ("Deployment", "StatefulSet")]
    services = [d["spec"] for d in docs if d["kind"] == "Service"]
    if len(pods) != 1 or len(pods[0]["containers"]) != 1 or not services:
        return [f"{len(pods)} workload(s) and {len(services)} Service(s) in the render"]
    out = []
    stop = ((pods[0]["containers"][0].get("lifecycle") or {}).get("preStop")) or {}
    wait = (stop.get("sleep") or {}).get("seconds") or 0
    if set(stop) != {"sleep"}:
        out.append(f"preStop is {stop or 'not there'}, not the sleep action")
    if wait < CACHE + every + ANSWER:
        out.append(f"the wait is {wait} s, a sender may use the old address for {CACHE + every + ANSWER} s")
    grace = pods[0].get("terminationGracePeriodSeconds", 30)
    if grace - wait < OWN_END:
        out.append(f"{grace} s in all leave the collector {grace - wait} s after the wait, want {OWN_END}")
    if not any(s.get("clusterIP") == "None" for s in services):
        out.append("no Service is headless")
    if any(s.get("publishNotReadyAddresses") for s in services):
        out.append("a Service lists pods that are not ready")
    return out


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    every = interval(root)
    docs = render(root)
    bad = wrong(docs, every)
    check(not bad, f"the pod keeps serving after it has left the address list {bad or ''}")
    both = wrong(render(root, "opentelemetry-collector.mode=statefulset"), every)
    check(not both, f"a StatefulSet gets the same pod settings (its replacement is not covered) {both or ''}")
    for name, sets in (("without the wait", "opentelemetry-collector.lifecycleHooks=null"), ("a wait of 10 s", "opentelemetry-collector.lifecycleHooks.preStop.sleep.seconds=10")):
        check(bool(wrong(render(root, sets), every)), f"control: {name} is found")
    short = copy.deepcopy(docs)
    for d in short:
        if d["kind"] == "Deployment":
            d["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] = 30
    check(bool(wrong(short, every)), "control: the default grace period is found")
    G = "opentelemetry-collector.terminationGracePeriodSeconds"
    W = "opentelemetry-collector.lifecycleHooks.preStop.sleep.seconds"
    for name, sets, need in (("a grace period of 30 s", [f"{G}=30"], 70), ("one second too few", [f"{G}=69"], 70),
                             ("no grace period set (Kubernetes: 30 s)", [f"{G}=null"], 70), ("a wait of 46 s in 75 s", [f"{W}=46"], 76)):
        r = template(root, *sets)
        said = "terminationGracePeriodSeconds" in r.stderr and f"to {need} or more" in r.stderr
        check(r.returncode != 0 and said, f"the chart refuses {name} {'' if said else r.stderr.strip()[-300:]}")
    for name, sets in (("exactly the wait plus 30 s", [f"{G}=70"]), ("30 s without a wait", [f"{G}=30", "opentelemetry-collector.lifecycleHooks=null"])):
        check(template(root, *sets).returncode == 0, f"control: the chart accepts {name}")
    r = template(root, "opentelemetry-collector.lifecycleHooks.preStop.exec.command={/x}")
    check(r.returncode != 0 and "oneOf" in r.stderr, "the chart refuses a second preStop action beside the wait, as the docs say")
    listed = copy.deepcopy(docs)
    for d in listed:
        if d["kind"] == "Service":
            d["spec"]["publishNotReadyAddresses"] = True
    check(bool(wrong(listed, every)), "control: a Service that lists every pod is found")
    print(f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
