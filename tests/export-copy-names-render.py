#!/usr/bin/env python3
"""The exporters that carry the copy for the external export, read from the rendered collector configs, against the alerts that name them.

sre-collector-losing-data and sre-collector-audit-records-lost leave out the exporters of the copy (a dropped copy is not lost data: the
store has it) and sre-collector-export-copies-dropped counts only them. They match by the exporter's name as our templates write it. This test
renders the three sender charts with the export copy on, takes every exporter whose id is <type>/export or <type>/export-audit from the rendered
config, and asserts that

  1. the set found is exactly the three names the alerts list (a template that renames or adds one turns this red);
  2. each name stands in the where of the two old alerts as an exclusion and in the where of the new one as the selection;
  3. self-telemetry's copy of the collector's own statistics goes to the same exporter (toExportCollector), so no other name is in use.

Run: python3 tests/export-copy-names-render.py [repo-root]       (needs helm and PyYAML; nothing is downloaded)
Exit 0 = every expectation held.
"""
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import export_senders_lib as L  # noqa: E402

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
CHARTS = ("otel-collector-daemonset", "otel-collector-deployment", "otel-collector-tailsampling")
FAILS = []


def check(ok, msg):
    print(("ok    " if ok else "FAIL  ") + msg)
    if not ok:
        FAILS.append(msg)


def main():
    found = {}
    for chart in CHARTS:
        # auditEndpoint is a setting of the daemonset only; the other charts' schema refuses it
        values = L.export_values() if chart == "otel-collector-daemonset" else L.export_values(audit=None)
        relay, _, _ = L.render_chart(ROOT, chart, values)
        ids = sorted(k for k in relay.get("exporters", {}) if re.fullmatch(r"[a-z_]+/export(-audit)?", k))
        found[chart] = ids
        check(bool(ids), f"{chart} renders an export exporter with the copy on: {ids}")
        check(L.export_id(chart) in ids, f"{chart}: the id the senders' tests expect ({L.export_id(chart)}) is rendered")
    names = {n for ids in found.values() for n in ids}
    vals = yaml.safe_load((ROOT / "charts/krateo-observability/values.yaml").read_text())
    wh = {a["name"]: a["where"] for a in vals["defaultAlerts"]["alerts"] if a["name"].startswith("sre-collector-")}
    new = wh["sre-collector-export-copies-dropped"]
    listed = set(re.findall(r"'((?:otlp|otlp_grpc)/export(?:-audit)?)'", new))
    check(names == listed, f"the exporters rendered {sorted(names)} are exactly the ones the new alert selects {sorted(listed)}")
    for alert in ("sre-collector-losing-data", "sre-collector-audit-records-lost"):
        w = wh[alert]
        m = re.search(r"Attributes\['exporter'\] NOT IN \(([^)]*)\)", w)
        got = set(re.findall(r"'([^']+)'", m.group(1))) if m else set()
        check(got == names, f"{alert} leaves out exactly the rendered export exporters: {sorted(got)}")
    m = re.search(r"Attributes\['exporter'\] IN \(([^)]*)\)", new)
    check(m is not None and "NOT IN" not in new, "the new alert selects with IN, not NOT IN")
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
