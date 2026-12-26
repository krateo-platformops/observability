#!/usr/bin/env python3
"""Make a copy of the repo's values.yaml in which the span term of the where of sre-image-pull-failure is switched off (the where of before the span rule).
usage: mutate-nospan.py <repo-root>
The text to remove must occur exactly once in the alert's where, or this stops."""
import pathlib, sys
root = pathlib.Path(sys.argv[1])
p = root / "charts/krateo-observability/values.yaml"
t = p.read_text()
i = t.index("    - name: sre-image-pull-failure")
a = t.index(" AND ifNull(toInt64(", i)
b = t.index("\n", a)
assert t.count(" AND ifNull(toInt64(", i, b) == 1
p.write_text(t[:a] + t[b:])
print("mutated: no span term")
