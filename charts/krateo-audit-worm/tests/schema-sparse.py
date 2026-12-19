#!/usr/bin/env python3
"""krateo-audit-worm: the schema on SPARSE documents.

The platform validates a custom resource that holds only what the operator set; `helm template` and `helm lint` validate MERGED values and
never see that case. A `required` list on a key the chart defaults makes every sparse document that sets a sibling refuse. This validates
sparse documents directly against values.schema.json:
  {}                                                       valid   (every default is in values.yaml)
  only the key service address                             valid
  only one pinned public key                               valid
  only the head path, only a verify role                   valid
  an unknown key, at the root and in every checkpoint object   invalid (every object stays closed)
  a pinned key with no pem, a bad key id, a bad address    invalid (controls: the list item and the patterns still bite)
and no `required` is left on an object the chart defaults, which is what fails the first three.

Run: python3 charts/krateo-audit-worm/tests/schema-sparse.py [chart-dir]     Needs jsonschema. Exit 0 = all passed.
"""
import json
import pathlib
import sys

import jsonschema

chart = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).resolve().parent.parent).resolve()
schema = json.loads((chart / "values.schema.json").read_text())
fails = 0


def check(ok, msg):
    global fails
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {msg}")


def valid(doc):
    return not list(jsonschema.Draft202012Validator(schema).iter_errors(doc))


PEM = "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----\n"
check(valid({}), "an empty document is valid")
check(valid({"checkpoint": {"signer": {"transit": {"address": "https://key-service.example:8200"}}}}), "only the key service address is valid")
check(valid({"checkpoint": {"publicKeys": [{"keyId": "audit-checkpoint.v1", "pem": PEM}]}}), "only one pinned public key is valid")
check(valid({"checkpoint": {"publicKeys": [{"keyId": "audit-checkpoint.v1", "pem": PEM, "validUntil": "2027-01-01T00:00:00Z"}]}}), "a pinned public key with validUntil is valid")
check(valid({"checkpoint": {"signer": {"transit": {"head": {"path": "audit-worm/prod"}}}}}), "only the signed head's path is valid")
check(valid({"checkpoint": {"signer": {"transit": {"auth": {"verifyRole": "audit-verify"}}}}}), "only a verify role is valid")
check(valid({"checkpoint": {"enabled": False}}), "only enabled=false is valid")
check(valid({"images": {"keyService": {"tag": "2.7.4"}}}), "only an image tag is valid")
check(valid({"workVolume": {"sizeLimit": "128Mi"}, "status": {"labels": {"database": "audit"}}}), "only the work volume or a label is valid")

check(not valid({"bogus": 1}), "control: an unknown key at the root is refused")
for path in (["checkpoint"], ["checkpoint", "signer"], ["checkpoint", "signer", "transit"], ["checkpoint", "signer", "transit", "auth"],
             ["checkpoint", "signer", "transit", "tls"], ["checkpoint", "signer", "transit", "head"], ["images"], ["images", "keyService"], ["workVolume"],
             ["status"], ["status", "labels"]):
    doc = cur = {}
    for k in path:
        cur[k] = {}
        cur = cur[k]
    cur["bogus"] = 1
    check(not valid(doc), f"control: an unknown key under {'.'.join(path)} is refused")
check(not valid({"checkpoint": {"publicKeys": [{"keyId": "audit-checkpoint.v1"}]}}), "control: a pinned key with no pem is refused")
check(not valid({"checkpoint": {"publicKeys": [{"pem": PEM}]}}), "control: a pinned key with no key id is refused")
check(not valid({"checkpoint": {"publicKeys": [{"keyId": "../x.v1", "pem": PEM}]}}), "control: a key id with a path in it is refused")
check(not valid({"checkpoint": {"signer": {"transit": {"address": "ftp://x"}}}}), "control: an address that is not http(s) is refused")
check(not valid({"checkpoint": {"signer": {"transit": {"keyName": "Bad Name"}}}}), "control: a key name outside the pattern is refused")


def required_on_defaulted(node, path=""):
    out = []
    if isinstance(node, dict):
        if node.get("type") == "object" and "required" in node and path.split("/")[:3][-1:] and path.startswith(("/properties/images", "/properties/workVolume", "/properties/checkpoint", "/properties/status")):
            out.append(path)
        for k, v in node.items():
            if k != "items":
                out += required_on_defaulted(v, f"{path}/{k}")
    return out


bad = required_on_defaulted(schema)
check(not bad, f"no `required` on an object the chart defaults ({bad or 'none'})")
print(f"{fails} failed")
sys.exit(1 if fails else 0)
