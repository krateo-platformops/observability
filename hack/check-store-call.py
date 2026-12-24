#!/usr/bin/env python3
"""The store-call function (store_retriable and store_call) is the same text in krateo-audit-worm (files/export-ship.sh) and krateo-store-backup
(templates/configmap-scripts.yaml, lib.sh, indented by four spaces inside the ConfigMap). The two charts must retry a refused request the same way; this
fails when the two copies differ. Pure text, no docker. Exit 0 = same."""
import pathlib
import re
import sys

root = pathlib.Path(__file__).resolve().parent.parent
B, E = "# --- store_call begin", "# --- store_call end ---"


def block(text, indent):
    a = text.index(B)
    b = text.index(E, a) + len(E)
    lines = text[a:b].splitlines()
    out = [lines[0]]  # the begin line starts after the indent (the search found the marker, not the line)
    for l in lines[1:]:
        if indent and l.strip():
            assert l.startswith(" " * indent), f"line not indented by {indent}: {l[:60]}"
            l = l[indent:]
        out.append(l)
    # the begin line names the files; compare from the line after it
    return "\n".join(out[1:])


a = block((root / "charts/krateo-audit-worm/files/export-ship.sh").read_text(), 0)
b = block((root / "charts/krateo-store-backup/templates/configmap-scripts.yaml").read_text(), 4)
if a != b:
    import difflib
    sys.stdout.writelines(difflib.unified_diff(a.splitlines(True), b.splitlines(True), "audit-worm", "store-backup"))
    print("FAIL  the store-call function differs between the two charts")
    sys.exit(1)
if "store_retriable" not in a or "store_call()" not in a:
    print("FAIL  the block does not hold the functions")
    sys.exit(1)
print("ok: the store-call function is the same in both charts")
