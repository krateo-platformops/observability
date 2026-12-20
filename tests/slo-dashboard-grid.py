#!/usr/bin/env python3
"""The tile geometry of the dashboard "CMP performance SLOs" is laid out for HyperDX's 24-column grid.
Reads the tile list in templates/_slo-dashboard.tpl (no helm, no cluster): max(x+w) == 24, no tile past it,
no overlap, every tile tall enough to draw. Then a negative control: the 12-column layout the chart used to
ship (w 8/4/6, h 3) must be refused, as must an overlap and a tile past the edge.
Run: python3 tests/slo-dashboard-grid.py [repo-root]"""
import pathlib
import re
import sys

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from slo_grid import grid_problems  # noqa: E402

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent)
fails = 0


def check(ok, msg):
    global fails
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    fails += not ok


text = (root / "charts/krateo-observability/templates/_slo-dashboard.tpl").read_text()
body = re.search(r'define "krateo-observability.sloTileList" -}}\n(.*?)\n\{\{- end -\}\}', text, re.S).group(1)
tiles = yaml.safe_load(body)
check(len(tiles) == 19 and sum(t["kind"] != "MARKDOWN" for t in tiles) == 18,
      f"19 tiles in the template: the text tile, the 12 SLI tiles and the 6 maintenance-aware ones ({len(tiles)})")
check(tiles[0]["kind"] == "MARKDOWN" and (tiles[0]["x"], tiles[0]["y"], tiles[0]["w"]) == (0, 0, 24)
      and all(t["y"] >= tiles[0]["y"] + tiles[0]["h"] for t in tiles[1:]),
      "the text tile is first, full width, and every other tile sits below it")
check(grid_problems(tiles) == [], f"the template's grid is 24 columns, in bounds, no overlap, tall enough: {grid_problems(tiles)}")

old = [dict(t) for t in tiles[1:]]
for t, (x, y, w, h) in zip(old[:12], [(0, 0, 8, 3), (8, 0, 4, 3), (0, 3, 4, 3), (4, 3, 4, 3), (8, 3, 4, 3), (0, 6, 4, 3),
                                 (4, 6, 4, 3), (8, 6, 4, 3), (0, 9, 6, 3), (6, 9, 6, 3), (0, 12, 6, 3), (6, 12, 6, 3)]):
    t.update(x=x, y=y, w=w, h=h)
old = old[:12]
check(any("ends at 12" in p for p in grid_problems(old)) and any("too short" in p for p in grid_problems(old)),
      "control: the old 12-column, h 3 layout is refused")
over = [dict(t) for t in tiles]
over[2]["x"] -= 2
check(any("overlap" in p for p in grid_problems(over)), "control: a tile moved onto its neighbour is an overlap")
wide = [dict(t) for t in tiles]
wide[2]["w"] += 1
check(any("exceeds" in p for p in grid_problems(wide)), "control: a tile past column 24 is refused")
sys.exit(1 if fails else 0)
