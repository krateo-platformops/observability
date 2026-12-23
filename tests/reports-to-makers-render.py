#!/usr/bin/env python3
"""krateo-observability sends nothing to its makers unless asked (0.1.116): HyperDX's usage figures, ClickHouse's and Keeper's crash reports.

Renders the chart with helm template and checks, in the default render:
  1. clickstack-config holds USAGE_STATS_ENABLED "false" (upstream renders "true"; the same key also keeps HyperDX from loading a third-party script in the browser);
  2. the ClickHouseCluster's spec.settings.extraConfig has send_crash_reports.enabled and send_crash_reports.send_logical_errors "false";
  3. the KeeperCluster's spec.settings.extraConfig has the same two;
and in a render that sets each back (--set-string), that the value follows: a setting that cannot be switched on again would be a trap.
Controls: the helm binary's own render must hold the clickstack-config ConfigMap and both CRs at all (a render that found none fails, never passes).

Run: python3 tests/reports-to-makers-render.py <repo-root> <helm-binary>
"""
import pathlib
import subprocess
import sys

import yaml

CHART = "charts/krateo-observability"
fails = 0


def check(ok, what, detail=""):
    global fails
    fails += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {what}{'' if ok else '  ' + str(detail)[:300]}", flush=True)


def render(root, helm, *sets):
    cmd = [helm, "template", "obs", str(root / CHART), "--namespace", "krateo-system"]
    for s in sets:
        cmd += ["--set-string", s]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit(f"helm template failed: {p.stderr[-600:]}")
    docs = [d for d in yaml.safe_load_all(p.stdout) if isinstance(d, dict)]
    return docs


def find(docs, kind, name=None):
    return [d for d in docs if d.get("kind") == kind and (name is None or d["metadata"]["name"] == name)]


def facts(docs):
    cm = find(docs, "ConfigMap", "clickstack-config")
    ch = find(docs, "ClickHouseCluster")
    kp = find(docs, "KeeperCluster")
    check(len(cm) == 1 and len(ch) == 1 and len(kp) == 1, "the render holds clickstack-config, one ClickHouseCluster and one KeeperCluster", (len(cm), len(ch), len(kp)))
    if not (cm and ch and kp):
        raise SystemExit(1)
    usage = (cm[0].get("data") or {}).get("USAGE_STATS_ENABLED")
    crash = lambda d: ((((d.get("spec") or {}).get("settings") or {}).get("extraConfig") or {}).get("send_crash_reports") or {})
    return usage, crash(ch[0]), crash(kp[0])


def main():
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    root, helm = pathlib.Path(sys.argv[1]).resolve(), sys.argv[2]
    usage, ch, kp = facts(render(root, helm))
    check(usage == "false", "default: clickstack-config USAGE_STATS_ENABLED is \"false\"", usage)
    for who, c in (("ClickHouseCluster", ch), ("KeeperCluster", kp)):
        check(c.get("enabled") == "false", f"default: {who} send_crash_reports.enabled is \"false\"", c)
        check(c.get("send_logical_errors") == "false", f"default: {who} send_crash_reports.send_logical_errors is \"false\"", c)
    usage, ch, kp = facts(render(root, helm, "clickstack.hyperdx.config.USAGE_STATS_ENABLED=true",
                                 "clickstack.clickhouse.cluster.spec.settings.extraConfig.send_crash_reports.enabled=true",
                                 "clickstack.clickhouse.cluster.spec.settings.extraConfig.send_crash_reports.send_logical_errors=true",
                                 "clickstack.clickhouse.keeper.spec.settings.extraConfig.send_crash_reports.enabled=true"))
    check(usage == "true", "set: USAGE_STATS_ENABLED \"true\" renders as \"true\"", usage)
    check(ch.get("enabled") == "true" and ch.get("send_logical_errors") == "true", "set: ClickHouse crash reports and logical errors can be switched on again", ch)
    check(kp.get("enabled") == "true" and kp.get("send_logical_errors") == "false", "set: Keeper's crash reports can be switched on without touching its other key", kp)
    print(f"{fails} failure(s)")
    sys.exit(1 if fails else 0)


main()
