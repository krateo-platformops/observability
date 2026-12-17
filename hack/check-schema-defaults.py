#!/usr/bin/env python3
"""Fail if a `default` in a chart's values.schema.json differs from the same key's value in values.yaml.

core-provider turns a schema default into the CRD default, which is stored in a composition's spec, and
reports SchemaDefaultsMatchValues=False when the two disagree (defaultAlerts.alerts did, on a long list the
schema carried and values.yaml changed). values.yaml is the single source: a schema default is allowed
only while it equals the values.yaml value at the same path; one on a large list is better removed.

Checked for every charts/*/values.schema.json that has a values.yaml next to it. A default is mapped to
values.yaml through `properties` only; one under items, additionalProperties or patternProperties has no
single values.yaml path and is reported as unmapped (a failure: remove it or move it to values.yaml).
A default whose key is absent from values.yaml fails too.

It also fails when any charts/*/values.schema.json (not a vendored subchart's) holds a conditional keyword:
if, then, else, dependentRequired, dependentSchemas or dependencies. The platform turns a schema into a CRD and a
newer generator turns a conditional into a validation rule on the custom resource's spec; a custom resource is
SPARSE (it holds only what the operator set and relies on values.yaml for the rest), so a rule such as "enabled
true requires showback" refuses a valid resource at its next write. Say it in a render guard instead.
Names under properties, patternProperties, $defs and definitions are property names, not keywords.

Run:  python3 hack/check-schema-defaults.py [repo-root] [--self-test]
Exit 0 = clean. --self-test plants a differing default, a missing key, an unmapped default and a nested
mismatch, each of which must be reported, and an equal default, which must not be.
"""
import json
import pathlib
import sys

import yaml

MISSING = object()


def problems(schema, values, where):
    """List of messages for every default in `schema` that disagrees with `values`."""
    out = []

    def walk(node, path, val):
        if not isinstance(node, dict):
            return
        if "default" in node:
            name = ".".join(path) or "<root>"
            if val is MISSING:
                out.append(f"{where}: {name}: schema default, but no such key in values.yaml")
            elif node["default"] != val:
                out.append(f"{where}: {name}: schema default {json.dumps(node['default'])[:80]} != values.yaml {json.dumps(val)[:80]}")
        for k, child in node.get("properties", {}).items():
            sub = val.get(k, MISSING) if isinstance(val, dict) else MISSING
            walk(child, path + [k], sub)
        for key in ("items", "additionalProperties", "patternProperties", "allOf", "anyOf", "oneOf", "$defs", "definitions"):
            sub = node.get(key)
            kids = sub.values() if key in ("patternProperties", "$defs", "definitions") and isinstance(sub, dict) else (sub if isinstance(sub, list) else [sub])
            for child in kids:
                unmapped(child, path, key)

    def unmapped(node, path, via):
        if isinstance(node, dict):
            if "default" in node:
                out.append(f"{where}: {'.'.join(path) or '<root>'} ({via}): schema default with no single values.yaml path")
            for k, c in node.items():
                if isinstance(c, dict):
                    unmapped(c, path + [k] if k not in ("properties",) else path, via)

    walk(schema, [], values)
    return out


CONDITIONALS = ("if", "then", "else", "dependentRequired", "dependentSchemas", "dependencies")
NAME_MAPS = ("properties", "patternProperties", "$defs", "definitions")


def conditionals(node, where, path=""):
    """Messages for every conditional keyword in a schema; the keys of a name map are names, not keywords."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in CONDITIONALS:
                out.append(f"{where}: {path}/{k}: conditional keyword in a values schema (use a render guard)")
            if k in NAME_MAPS and isinstance(v, dict):
                for name, child in v.items():
                    out += conditionals(child, where, f"{path}/{k}/{name}")
            else:
                out += conditionals(v, where, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out += conditionals(v, where, f"{path}/{i}")
    return out


def check_conditionals(root):
    files, found = 0, []
    for sp in sorted(pathlib.Path(root).glob("charts/*/values.schema.json")):
        files += 1
        found += conditionals(json.loads(sp.read_text()), str(sp.parent))
    return files, found


def check_repo(root):
    found, files = [], 0
    for sp in sorted(pathlib.Path(root).glob("charts/*/values.schema.json")):
        vp = sp.with_name("values.yaml")
        if not vp.exists():
            continue
        files += 1
        found += problems(json.loads(sp.read_text()), yaml.safe_load(vp.read_text()) or {}, str(sp.parent))
    return files, found


def self_test():
    values = {"a": {"on": True, "list": [1, 2]}, "b": 3}
    cases = [
        ("equal default", {"properties": {"a": {"properties": {"on": {"default": True}}}}}, 0),
        ("differing default", {"properties": {"b": {"default": 4}}}, 1),
        ("nested list differs", {"properties": {"a": {"properties": {"list": {"default": [1]}}}}}, 1),
        ("key absent in values", {"properties": {"c": {"default": 1}}}, 1),
        ("default under items", {"properties": {"a": {"properties": {"list": {"items": {"default": 1}}}}}}, 1),
        ("no defaults", {"properties": {"b": {"type": "integer"}}}, 0),
    ]
    bad = 0
    for name, schema, want in cases:
        got = len(problems(schema, values, "t"))
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} self-test: {name}: {got} problem(s), want {want}")
    cond = [
        ("root if/then", {"allOf": [{"if": {}, "then": {}}]}, 2),
        ("else", {"properties": {"a": {"else": {}}}}, 1),
        ("dependentRequired", {"dependentRequired": {"a": ["b"]}}, 1),
        ("dependencies", {"dependencies": {"a": ["b"]}}, 1),
        ("a property NAMED if is not a keyword", {"properties": {"if": {"type": "string"}, "then": {}}}, 0),
        ("clean schema", {"properties": {"a": {"type": "string"}}, "allOf": [{"required": ["a"]}]}, 0),
    ]
    for name, schema, want in cond:
        got = len(conditionals(schema, "t"))
        ok = got == want
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} self-test: conditional: {name}: {got} found, want {want}")
    return bad


def main(argv):
    args = [a for a in argv if not a.startswith("--")]
    if "--self-test" in argv and self_test():
        return 1
    root = args[0] if args else "."
    files, found = check_repo(root)
    if files == 0:
        print("no chart with values.schema.json and values.yaml found")
        return 1
    cfiles, cfound = check_conditionals(root)
    for m in found + cfound:
        print("FAIL", m)
    print(f"checked {files} chart(s): {len(found)} schema default(s) disagree with values.yaml")
    print(f"checked {cfiles} schema(s): {len(cfound)} conditional keyword(s)")
    return 1 if found or cfound or cfiles == 0 else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
