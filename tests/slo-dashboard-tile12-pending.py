#!/usr/bin/env python3
"""Tile 12 of the dashboard "CMP performance SLOs" has no definition yet, and FAILS here until it has.

The tile is "Abandoned share per action, from SAMPLED traces (a sudden fall with steady traffic = the
flag broke)", on the TRACES source (otel_traces), a line chart. frontend has not given its definition
(what counts as abandoned, the action key, how sampling is accounted for). A guess would be a second
SLI-adjacent definition that can drift, so there is none: no statement in ops/slo-alert/sli-span-metrics.sql,
no tile in the dashboard (tests/slo-dashboard-sql-docker.py asserts both).

This test is red on purpose. It passes when the file carries a `-- === DIAGNOSTIC tile=abandoned-share ===`
statement (or a SERIES one, if frontend rules it an SLI) AND the chart lists the tile; do both in the same
change, and change tests/slo-dashboard-sql-docker.py, which holds the tile list, in it.

Run: python3 tests/slo-dashboard-tile12-pending.py [repo-root]
"""
import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
sql = (root / "ops/slo-alert/sli-span-metrics.sql").read_text()
tpl = (root / "charts/krateo-observability/templates/_slo-dashboard.tpl").read_text()
has_statement = re.search(r"(?m)^-- === (SERIES|DIAGNOSTIC) tile=abandoned-share ===$", sql) is not None
has_tile = "id: abandoned-share" in tpl
if has_statement and has_tile:
    print("ok   tile 12 (abandoned-share) has a statement and a tile")
    sys.exit(0)
print("FAIL tile 12 (abandoned-share) is not defined: "
      f"statement in the SQL file: {has_statement}, tile in the dashboard: {has_tile}.\n"
      "     PENDING frontend's definition (observability#243). Do not guess one: this stays red until it is given.")
sys.exit(1)
