#!/usr/bin/env python3
"""The volume alerts (krateo-observability 0.1.115): what the default install renders for a claim that fills up.

Needs helm (the subchart is vendored) and PyYAML. No docker. The collector side (the percent itself) is
tests/volume-used-percent-docker.py.

  1. The Metric volume-used-percent names k8s.volume.used_percent, a gauge, and the Alerts refer to it.
  2. sre-volume-filling: High, above 80, 15m, aggregation min, consecutive windows 2, grouped by namespace and claim.
  3. sre-volume-almost-full: Critical, above 90, 15m, aggregation min, one window, grouped the same way.
  4. The group keys are exactly the two resource attributes the collector leaves on the point.
  5. Both texts name no more than the namespace and the claim (no pod, node or host), and the runbooks say how to grow
     a claim, name the three operators, and say what to do when the storage class refuses an expansion.
  6. sre-clickhouse-disk-headroom is still there and unchanged in kind (it reads ClickHouse's own free bytes).
  8. (0.1.142) The 90 percent alert opens an incident per claim, the 80 percent one none; no text names an operator or an object kind this platform does not have, and
     the disk alert's runbook selects ClickHouse by the label its operator sets.
  7. The thresholds can be changed the documented way: disabled plus extraAlerts, no template edit.

Run: python3 tests/volume-alerts-render.py [repo-root]
"""
import pathlib
import re
import subprocess
import sys

import yaml

CHART = "charts/krateo-observability"
failed = False


def check(ok, what):
    global failed
    failed |= not ok
    print(("ok    " if ok else "FAIL  ") + what)


def render(root, *args):
    r = subprocess.run(["helm", "template", "obs", str(root / CHART), "-n", "krateo-system", *args],
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"helm template failed: {r.stderr}")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    return ({d["metadata"]["name"]: d for d in docs if d["kind"] == "Alert"},
            {d["metadata"]["name"]: d for d in docs if d["kind"] == "Metric"})


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    alerts, metrics = render(root)
    m = metrics.get("volume-used-percent")
    check(m is not None and m["spec"].get("metricName") == "k8s.volume.used_percent" and m["spec"].get("type") == "gauge",
          "the Metric volume-used-percent is a gauge named k8s.volume.used_percent")
    groups = ["k8s.namespace.name", "k8s.persistentvolumeclaim.name"]
    for name, sev, thr, cw in (("sre-volume-filling", "High", 80, 2), ("sre-volume-almost-full", "Critical", 90, None)):
        a = alerts.get(name)
        check(a is not None, f"{name} renders in the default install")
        if a is None:
            continue
        s = a["spec"]
        check(s.get("severity") == sev and s.get("threshold") == thr and s.get("thresholdType") == "above" and s.get("interval") == "15m",
              f"{name}: {sev}, above {thr}, 15m")
        check(s.get("metricRef", {}).get("name") == "volume-used-percent" and s.get("aggregation") == "min",
              f"{name}: reads volume-used-percent with aggregation min (read as the last reading of each window)")
        check(s.get("groupBy") == groups, f"{name}: grouped by namespace and claim, {s.get('groupBy')}")
        check(s.get("consecutiveWindows") == cw, f"{name}: consecutiveWindows {s.get('consecutiveWindows')!r}, want {cw!r}")
        text = s.get("description", "") + " " + s.get("runbook", "")
        check("last reading" in s.get("description", "") and not re.search(r"\b(lowest|highest|whole window)\b", text),
              f"{name}: the text says the last reading of a window, never the lowest or highest")
        check(not re.search(r"\bpod name|\bnode name|k8s\.pod|k8s\.node|hostname", text), f"{name}: the text names no pod or node")
        rb = s.get("runbook", "")
        for needle in ("CloudNativePG", "ClickHouse", "MongoDB", "allowVolumeExpansion"):
            check(needle in rb, f"{name}: the runbook names {needle}")
        check("{{" not in rb and not re.search(r"(^|\s)@[A-Za-z]", rb) and len(s.get("description", "")) + 2 + len(rb) <= 4096,
              f"{name}: the runbook is HyperDX-safe ({len(rb)} characters)")
    disk = alerts.get("sre-clickhouse-disk-headroom")
    check(disk is not None and disk["spec"].get("metricRef", {}).get("name") == "clickhouse-disk-available",
          "sre-clickhouse-disk-headroom stays, on ClickHouse's own free bytes")
    check(alerts["sre-volume-almost-full"]["spec"].get("opensIncident") is True and "opensIncident" not in alerts["sre-volume-filling"]["spec"] and disk["spec"].get("opensIncident") is True,
          "sre-volume-almost-full and sre-clickhouse-disk-headroom open an incident, sre-volume-filling none")
    old = sorted(n for n, a in alerts.items() if re.search(r"altinity|ClickHouseInstallation", str(a["spec"]), re.I))
    check(not old, f"no alert names Altinity or a ClickHouseInstallation ({old})")
    check("-l clickhouse.com/role=clickhouse-server" in disk["spec"]["runbook"], "the disk alert's runbook selects the pods by clickhouse.com/role=clickhouse-server")
    for name in ("sre-volume-filling", "sre-volume-almost-full", "sre-clickhouse-disk-headroom"):
        rb = alerts[name]["spec"]["runbook"]
        check(re.search(r"\bask (its|the) owner\b", rb, re.I) is not None and not re.search(r"clears when the pod restarts|only when the pod restarts", rb), f"{name}: the runbook asks the owner first and invites no restart")
    # changing a threshold the documented way
    custom = ("sre-volume-filling-70", "A volume is 70 percent full")
    vals = root / "tests" / ".volume-alerts-values.tmp.yaml"
    vals.write_text(yaml.safe_dump({"defaultAlerts": {"disabled": ["sre-volume-filling"], "extraAlerts": [{
        "name": custom[0], "displayName": custom[1], "severity": "High", "metricRef": "volume-used-percent", "aggregation": "min",
        "groupBy": groups, "consecutiveWindows": 2, "threshold": 70, "thresholdType": "above", "interval": "15m"}]}}))
    try:
        alerts2, _ = render(root, "-f", str(vals))
    finally:
        vals.unlink()
    check("sre-volume-filling" not in alerts2 and alerts2.get(custom[0], {}).get("spec", {}).get("threshold") == 70,
          "a threshold changes by disabling the default and adding an extra, with no template edit")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
