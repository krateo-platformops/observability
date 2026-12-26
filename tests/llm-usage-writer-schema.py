#!/usr/bin/env python3
"""krateo-llm-usage-writer: the schema on SPARSE input, and the render guard.

A custom resource holds only what the operator set; `helm template` and `helm lint` validate MERGED values, so
they never see that case. This validates the sparse documents directly against values.schema.json:
  {enabled: true}                              valid   (the chart's defaults are valid)
  {enabled: true, showback: {url: ""}}          valid   (the render guard refuses it, below)
  ftp:// url, trailing-slash url                invalid (controls: the url pattern still bites)
and renders: enabled with no showback block uses the default url/org/audience; enabled with an empty url, org
or audience fails naming the key; disabled with an empty url renders nothing and does not fail. Last, the
repository's conditional-keyword check must catch the schema this chart had before 0.3.2.

Run: python3 tests/llm-usage-writer-schema.py [repo-root]
"""
import importlib.util
import json
import pathlib
import subprocess
import sys

import jsonschema
import yaml

root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
chart = root / "charts/krateo-llm-usage-writer"
schema = json.loads((chart / "values.schema.json").read_text())
fails = 0


def check(ok, msg):
    global fails
    fails += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {msg}")


def valid(doc):
    return not list(jsonschema.Draft202012Validator(schema).iter_errors(doc))


check(valid({"enabled": True}), "sparse {enabled: true} is valid")
check(valid({}), "control: {} is valid")
check(valid({"enabled": True, "showback": {"url": ""}}), "an explicit empty url is schema-valid (the guard refuses it at render)")
check(valid({"enabled": True, "showback": {"url": "https://s.example.org:9443/base"}}), "control: an https url with a path is valid")
check(not valid({"enabled": True, "showback": {"url": "ftp://x"}}), "must-reject: ftp url")
check(not valid({"enabled": True, "showback": {"url": "http://showback.krateo-system.svc:8080/"}}), "must-reject: trailing slash")
check(valid({"enabled": True, "catchUp": {"enabled": False}, "batch": {"maxRecords": 100}}), "a sparse batch and catchUp are valid")
check(not valid({"catchUp": {"blockHours": 0}}) and not valid({"catchUp": {"maxSumCalls": 0}}) and valid({"catchUp": {"blockHours": 1}}), "must-reject: a block of 0 hours, 0 sums per pass")
check(not valid({"batch": {"maxBytes": 33554432}}), "must-reject: a request size above 16 MiB")
check(not valid({"concurrencyPolicy": "Allow"}) and valid({"concurrencyPolicy": "Forbid"}), "must-reject: a concurrencyPolicy other than Forbid")
check(not valid({"enabled": True, "bogus": 1}), "control: the closed root still rejects an unknown key")


def helm(*sets):
    cmd = ["helm", "template", "w", str(chart), "-n", "krateo-system"]
    for s in sets:
        cmd += ["--set", s]
    return subprocess.run(cmd, capture_output=True, text=True)


p = helm("enabled=true")
envs = {e["name"]: e.get("value") for d in yaml.safe_load_all(p.stdout) if d and d["kind"] == "CronJob"
        for c in d["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"] for e in c.get("env", [])}
check(p.returncode == 0 and envs.get("SHOWBACK_URL") == "http://showback.krateo-system.svc:8080",
      f"enabled with no showback block renders with the default url: {envs.get('SHOWBACK_URL')}")
check(p.returncode == 0 and 'audience: "showback"' in p.stdout and envs.get("SHOWBACK_ORG") == "default", "... and the default audience and org")
for key in ("url", "org", "audience"):
    p = helm("enabled=true", f"showback.{key}=")
    check(p.returncode != 0 and f"showback.{key} is required when enabled is true" in p.stderr, f"enabled with showback.{key}=\"\" fails naming the key")
p = helm("enabled=false", "showback.url=")
check(p.returncode == 0 and "kind: CronJob" not in p.stdout, "enabled false with an empty url renders no CronJob and does not fail")

spec = importlib.util.spec_from_file_location("sd", root / "hack/check-schema-defaults.py")
sd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sd)
old = subprocess.run(["git", "-C", str(root), "show", "dde2f51:charts/krateo-llm-usage-writer/values.schema.json"], capture_output=True, text=True)
if old.returncode == 0:
    check(len(sd.conditionals(json.loads(old.stdout), "old")) >= 2, "control: the conditional check catches this chart's pre-0.3.2 schema")
check(not sd.conditionals(schema, "new"), "the chart's schema holds no conditional keyword")
sys.exit(1 if fails else 0)
