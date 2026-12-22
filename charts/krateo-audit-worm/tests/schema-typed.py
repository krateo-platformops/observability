#!/usr/bin/env python3
"""Every object in values.schema.json says what it may hold.

The installer turns the chart's schema into a CRD, and a CRD prunes unknown keys under an object that declares no properties:
an operator's values there would vanish without a word. So no object may be open: each has `properties`, or an
`additionalProperties` that is itself a typed schema (a map of strings, say). `global` is the exception (the composition controller
injects it). Three objects of the chart's first versions are still open (KNOWN_OPEN); nothing new may be added to that list.
Also: no `if`/`then`/`else` (a CRD rule on the sparse spec), no `default` in the export's part (defaults live in values.yaml), and no
`required` below the top level of the export (a nested required breaks a sparse custom resource).
Run: python3 tests/schema-typed.py
"""
import json
import pathlib
import sys

SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "values.schema.json"
KNOWN_OPEN = {"$.properties.resources", "$.properties.podSecurityContext", "$.properties.containerSecurityContext"}
bad = []


def walk(node, path, in_export):
    if isinstance(node, list):
        for i, v in enumerate(node):
            walk(v, f"{path}[{i}]", in_export)
        return
    if not isinstance(node, dict):
        return
    is_obj = node.get("type") == "object" or "properties" in node
    if is_obj and path != "$.properties.global" and path not in KNOWN_OPEN:
        ap = node.get("additionalProperties")
        typed_map = isinstance(ap, dict) and ("type" in ap or "$ref" in ap or "properties" in ap)
        if "properties" not in node and not typed_map:
            bad.append(f"{path}: an object with neither properties nor a typed additionalProperties")
        if ap is True:
            bad.append(f"{path}: additionalProperties is true")
    for banned in ("if", "then", "else"):
        if banned in node:
            bad.append(f"{path}: {banned}")
    if in_export and "default" in node:
        bad.append(f"{path}: default")
    if in_export and "required" in node:
        bad.append(f"{path}: required")
    for k, v in node.items():
        walk(v, f"{path}.{k}", in_export or path + "." + k == "$.properties.export")


# Control: the walker must flag an open object, an if and a default, or a clean result means nothing.
walk({"type": "object", "properties": {"a": {"type": "object"}, "b": {"type": "object", "additionalProperties": True}, "c": {"if": {}}}}, "$control", False)
if not (any(b.startswith("$control.properties.a:") for b in bad) and any(b.startswith("$control.properties.b:") for b in bad)
        and any(b.startswith("$control.properties.c: if") for b in bad)):
    print("FAIL the walker did not flag the open objects and the if of its control:", bad)
    sys.exit(2)
bad.clear()
walk({"properties": {"export": {"type": "object", "properties": {"x": {"type": "object", "properties": {"y": {"type": "string", "default": "z"}}, "required": ["y"]}}}}}, "$", False)
if not (any(b.endswith("default") for b in bad) and any(b.endswith("required") for b in bad)):
    print("FAIL the walker did not flag a default and a required under export:", bad)
    sys.exit(2)
bad.clear()

schema = json.loads(SCHEMA.read_text())
walk(schema, "$", False)
for b in bad:
    print("FAIL", b)
print(f"{'ALL PASSED' if not bad else str(len(bad)) + ' FAILED'}: values.schema.json ({SCHEMA})")
sys.exit(1 if bad else 0)
