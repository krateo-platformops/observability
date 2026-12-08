"""HyperDX's dashboard grid is 24 columns wide. grid_problems(tiles) names what is wrong with a tile list:
a tile outside the grid, a tile with no area, a tile too short to draw a chart, two tiles that overlap, or a
grid that does not reach the right edge. Used by slo-dashboard-grid.py (the template, no cluster),
slo-dashboard-sql-docker.py (the rendered dashboard) and slo-dashboard-kind.py (the dashboard as stored in HyperDX)."""
COLUMNS = 24
MIN_HEIGHT = 6  # at 3 the legend showed and the plot area was a few pixels


def is_text(t):
    """A text tile (displayType markdown as HyperDX stores it, or kind MARKDOWN in the chart's tile list) draws
    words, not a plot: it has no minimum height."""
    return t.get("kind") == "MARKDOWN" or t.get("config", {}).get("displayType") == "markdown"


def grid_problems(tiles):
    out = []
    for t in tiles:
        x, y, w, h = t["x"], t["y"], t["w"], t["h"]
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            out.append(f"{t['id']}: x/y negative or w/h not positive ({x},{y},{w},{h})")
        if x + w > COLUMNS:
            out.append(f"{t['id']}: x+w = {x + w} exceeds the {COLUMNS}-column grid")
        if h < MIN_HEIGHT and not is_text(t):
            out.append(f"{t['id']}: h = {h} is under {MIN_HEIGHT}, too short to draw a chart")
    if tiles and max(t["x"] + t["w"] for t in tiles) != COLUMNS:
        out.append(f"the widest row ends at {max(t['x'] + t['w'] for t in tiles)}, not {COLUMNS}")
    for i, a in enumerate(tiles):
        for b in tiles[i + 1:]:
            if a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"] and a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"]:
                out.append(f"{a['id']} and {b['id']} overlap")
    return out
