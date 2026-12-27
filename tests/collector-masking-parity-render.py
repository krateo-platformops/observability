#!/usr/bin/env python3
"""The deployment collector masks credentials inside URLs with the node agent's statements (otel-collector-deployment 0.3.33).

Kubernetes events and objects quote URLs (a failed image pull, a webhook call, a git source), so the collector that reads them must mask what the
node agent masks. The statements are written in two values files because the charts are separate; this test is what keeps them one. On `helm template`
output (no cluster):
  1. the node agent's log `transform` processor holds the URL statements (the ones that write <REDACTED>): three on the body, five on every attribute value and two on url.query;
  2. the deployment collector's `transform` AND `transform/definitions` processors each hold exactly those ten, byte for byte, in that order, after the JWT
     statements;
  3. CONTROL: a copy of the deployment's statements with one character of a pattern changed is NOT equal, so a pass is not an empty comparison.
The image: the statements need the transform processor with replace_pattern, replace_all_patterns and IsMatch. The deployment chart already used the first two
for its JWT statements; tests/collector-login-docker.py prints the image's own `validate` of the whole config and the kind test starts the pod with them.
Run: python3 tests/collector-masking-parity-render.py [repo-root]    Needs helm and PyYAML.
"""
import pathlib
import subprocess
import sys

import yaml

DS, DEP = "charts/otel-collector-daemonset", "charts/otel-collector-deployment"
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def relay(root, chart, *args):
    r = subprocess.run(["helm", "template", "x", str(root / chart), "-n", "krateo-system", *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"helm template {chart}: {r.stderr[-400:]}")
    for d in yaml.safe_load_all(r.stdout):
        if d and d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
            return yaml.safe_load(d["data"]["relay"])
    raise SystemExit(f"{chart}: no relay ConfigMap")


def log_statements(cfg, processor):
    out = []
    for blk in (cfg["processors"][processor].get("log_statements") or []):
        if blk.get("context") == "log":
            out += blk["statements"]
    return out


GATEWAY_MARKS = ("instrumentation_scope.name", r"http\\.status=", r"http\\.response\\.status_code=", r"url\\.query=",
                 r"\\x22http\\.path\\x22", r"\\x22url\\.query\\x22", r"\\x22http\\.status\\x22",
                 r"source_xff")  # as written in the statements (two backslashes)


def is_gateway(stmt):
    """A statement for the agent gateway's own rows and console lines (the node agent only): they drop the whole query, they are not the URL list."""
    return any(m in stmt for m in GATEWAY_MARKS)


def url_statements(stmts):
    return [s for s in stmts if "<REDACTED>" in s and not is_gateway(s)]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    ds = url_statements(log_statements(relay(root, DS), "transform"))
    check(len(ds) == 10 and sum("replace_pattern(body.string" in s for s in ds) == 3 and sum("replace_all_patterns(attributes" in s for s in ds) == 5
          and sum('replace_pattern(attributes["url.query"]' in s for s in ds) == 2,
          f"the node agent's transform holds the ten URL statements: userinfo, query and `state` on the body, userinfo, query, `code` and two `state` sweeps on attribute values, `^code=` and `state` on url.query ({len(ds)})")
    gw = [x for x in log_statements(relay(root, DS), "transform") if "<REDACTED>" in x and is_gateway(x)]
    check(len(gw) == 17, f"the node agent's transform also holds the seventeen statements for the gateway's own rows and console lines, three of them the forwarded chain of 0.1.68 ({len(gw)})")
    dep = relay(root, DEP)
    check(not [x for x in log_statements(dep, "transform") + log_statements(dep, "transform/definitions") if is_gateway(x)],
          "the deployment collector holds none of them (it reads Kubernetes events and objects, not the gateway's access log)")
    for proc in ("transform", "transform/definitions"):
        st = log_statements(dep, proc)
        got = url_statements(st)
        check(got == ds, f"deployment {proc}: the ten URL statements are the node agent's, byte for byte, in order ({len(got)} found)")
        jwt = [i for i, s in enumerate(st) if "REDACTED-JWT" in s]
        urls = [i for i, s in enumerate(st) if "<REDACTED>" in s]
        check(bool(jwt) and bool(urls) and max(jwt) < min(urls), f"deployment {proc}: they come after the JWT statements")
    mutated = [ds[0].replace("://", ":/", 1)] + ds[1:]
    check(url_statements(log_statements(dep, "transform")) != mutated, "CONTROL: one changed character is a difference")
    print(f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
