#!/usr/bin/env python3
"""clickstack.hyperdx.config.EXTERNAL_API_RATE_LIMIT_MAX (0.1.136) reaches HyperDX whatever else is set: helm template of krateo-observability, no cluster.

HyperDX reads it from the ConfigMap clickstack-config. Helm replaces a list whole and merges a map, so the entry sits in the config map:
  1. default: "600", and the HyperDX container reads that ConfigMap and has no env entry of the same name;
  2. an own number arrives as digits, a large one too, and changes the pod template (HyperDX restarts by itself);
  3. an own env list, which replaces the chart's, leaves the number in place (control: the chart's other env entries are gone);
  4. an own entry in the config map leaves it in place;
  5. under 100, a number without quotes, a fraction, a word and an empty text are refused, and so is an entry of that name in the env list.

Run: python3 tests/hyperdx-api-requests-render.py <repo-root> <helm-binary>
"""
import json
import pathlib
import subprocess
import sys

import yaml

CHART, NAME = "charts/krateo-observability", "EXTERNAL_API_RATE_LIMIT_MAX"
VALUE = f"clickstack.hyperdx.config.{NAME}"
fails = 0


def check(ok, what):
    global fails
    fails += not ok
    print(("ok   " if ok else "FAIL ") + what, flush=True)


def helm(root, binary, *args):
    return subprocess.run([binary, "template", "obs", str(root / CHART), "--namespace", "krateo-system", *args], capture_output=True, text=True)


def facts(root, binary, *args):
    p = helm(root, binary, *args)
    if p.returncode:
        raise SystemExit(f"FAIL helm template {args}: {p.stderr[-600:]}")
    docs = [d for d in yaml.safe_load_all(p.stdout) if isinstance(d, dict)]
    cm = [d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "clickstack-config"]
    dep = [d for d in docs if d["kind"] == "Deployment" and any(c["name"] == "app" for c in d["spec"]["template"]["spec"]["containers"])]
    if len(cm) != 1 or len(dep) != 1:
        raise SystemExit(f"FAIL the render holds {len(cm)} clickstack-config and {len(dep)} HyperDX Deployments, want one each")
    pod = dep[0]["spec"]["template"]
    app = next(c for c in pod["spec"]["containers"] if c["name"] == "app")
    return cm[0]["data"], [e["name"] for e in app["env"]], {"configMapRef": {"name": "clickstack-config"}} in app["envFrom"], pod["metadata"]["annotations"].get("checksum/clickstack-config")


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    root, binary = pathlib.Path(sys.argv[1]).resolve(), sys.argv[2]
    # an own list: the entries the other guards ask for, without the chart's sampler
    chart_env = yaml.safe_load((root / CHART / "values.yaml").read_text())["clickstack"]["hyperdx"]["deployment"]["env"]
    own_env = [e for e in chart_env if not e["name"].startswith("OTEL_TRACES_SAMPLER")]
    data, env, reads, sum_ = facts(root, binary)
    check(data.get(NAME) == "600" and reads and NAME not in env, f"default: {data.get(NAME)!r} in the ConfigMap the container reads, and no env entry of that name")
    for n in ("100", "1000000"):
        got, _, _, other = facts(root, binary, "--set-string", f"{VALUE}={n}")
        check(got.get(NAME) == n and other and other != sum_, f"{n}: arrives as {got.get(NAME)!r}, and the pod template changes")
    got, own, _, _ = facts(root, binary, "--set-json", "clickstack.hyperdx.deployment.env=" + json.dumps(own_env))
    check(got.get(NAME) == "600", f"an own env list leaves the number in place ({got.get(NAME)!r})")
    check("OTEL_TRACES_SAMPLER" in env and "OTEL_TRACES_SAMPLER" not in own, "control: that list did replace the chart's")
    got, _, _, _ = facts(root, binary, "--set-string", "clickstack.hyperdx.config.HYPERDX_LOG_LEVEL=warn")
    check(got.get("HYPERDX_LOG_LEVEL") == "warn" and got.get(NAME) == "600", "an own entry in the config map leaves the number in place")
    for what, args, word in (('"99"', ("--set-string", f"{VALUE}=99"), NAME), ("a number without quotes", ("--set-json", f"{VALUE}=600"), NAME), ("a fraction", ("--set-string", f"{VALUE}=600.5"), NAME),
                             ("a word", ("--set-string", f"{VALUE}=many"), NAME), ("an empty text", ("--set-string", f"{VALUE}="), NAME),
                             ("the name in an own env list", ("--set-json", "clickstack.hyperdx.deployment.env=" + json.dumps(own_env + [{"name": NAME, "value": "600"}])), f"{NAME} instead")):
        p = helm(root, binary, *args)
        check(p.returncode != 0 and word in p.stderr, f"refused: {what}")
    print(f"{fails} failure(s)")
    sys.exit(1 if fails else 0)


main()
