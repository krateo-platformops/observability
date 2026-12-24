#!/usr/bin/env python3
"""Every object in values.schema.json says what it may hold.

The installer turns the chart's schema into a CRD, and a CRD prunes unknown keys under an object that declares no properties:
an operator's values there would vanish without a word. So no object may be open: each has `properties`, or an
`additionalProperties` that is itself a typed schema (a map of strings, say). `global` is the one exception (the composition
controller injects it; the root is closed and lists it). Run from the repository root: python3 <this file>.
"""
import json
import pathlib
import sys

SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "values.schema.json"
bad = []


def walk(node, path):
    if isinstance(node, list):
        for i, v in enumerate(node):
            walk(v, f"{path}[{i}]")
        return
    if not isinstance(node, dict):
        return
    is_obj = node.get("type") == "object" or "properties" in node
    if is_obj and path != "$.properties.global":
        ap = node.get("additionalProperties")
        typed_map = isinstance(ap, dict) and ("type" in ap or "$ref" in ap or "properties" in ap)
        if "properties" not in node and not typed_map:
            bad.append(f"{path}: an object with neither properties nor a typed additionalProperties")
        if ap is True:
            bad.append(f"{path}: additionalProperties is true")
    for k, v in node.items():
        walk(v, f"{path}.{k}")


# Control: the walker must flag an open object, or a clean result means nothing.
walk({"type": "object", "properties": {"a": {"type": "object"}, "b": {"type": "object", "additionalProperties": True}}}, "$control")
if not (any(b.startswith('$control.properties.a:') for b in bad) and any(b.startswith('$control.properties.b:') for b in bad)):
    print("FAIL the walker did not flag the two open objects of its control:", bad)
    sys.exit(2)
bad.clear()

schema = json.loads(SCHEMA.read_text())
walk(schema, "$")
for b in bad:
    print("FAIL", b)
print(f"{'ALL PASSED' if not bad else str(len(bad)) + ' FAILED'}: values.schema.json ({SCHEMA})")
sys.exit(1 if bad else 0)
