#!/usr/bin/env python3
"""The deployment collector masks credentials inside URLs with the node agent's statements (otel-collector-deployment 0.3.33).

Kubernetes events and objects quote URLs (a failed image pull, a webhook call, a git source), so the collector that reads them must mask what the
node agent masks. The statements are written in two values files because the charts are separate; this test is what keeps them one. On `helm template`
output (no cluster):
  1. the node agent's log `transform` processor holds the URL statements (the ones that write <REDACTED>): three on the body, five on every attribute value and two on url.query;
  2. the deployment collector's `transform` AND `transform/definitions` processors each hold exactly those ten, byte for byte, in that order, after the JWT
     statements;
  Statements for the agent gateway's own rows are set aside: by the row they name, or because their block applies to the proxy's container and nothing else. A block
  with any other condition, or none, counts as the URL list;
  3. CONTROL: a copy of the deployment's statements with one character of a pattern changed is NOT equal, so a pass is not an empty comparison; a further
     statement in a block with no condition, or with another container's, is counted.
The image: the statements need the transform processor with replace_pattern, replace_all_patterns and IsMatch. The deployment chart already used the first two
for its JWT statements; tests/collector-login-docker.py prints the image's own `validate` of the whole config and the kind test starts the pod with them.
Run: python3 tests/collector-masking-parity-render.py [repo-root]    Needs helm and PyYAML.
"""
import pathlib
import subprocess
import sys

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "hack"))
import ottl_text  # noqa: E402  (a statement is looked for in its short form and run in its long one)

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
            return ottl_text.load(d["data"]["relay"])
    raise SystemExit(f"{chart}: no relay ConfigMap")


def log_statements(cfg, processor):
    """-> [(statement, the conditions of its block)]"""
    return [(s, blk.get("conditions") or []) for blk in (cfg["processors"][processor].get("log_statements") or []) if blk.get("context") == "log" for s in blk["statements"]]


GATEWAY_MARKS = ("instrumentation_scope.name", r"http\\.status=", r"http\\.response\\.status_code=", r"url\\.query=",
                 r"\\x22http\\.path\\x22", r"\\x22url\\.query\\x22", r"\\x22http\\.status\\x22",
                 r"source_xff")  # as written in the statements (two backslashes)


PROXY_ONLY = ['resource.attributes["k8s.container.name"] == "agentgateway"']


def is_gateway(entry):
    """A statement for the agent gateway's own rows and console lines (the node agent only): they drop the whole query, they are not the URL list."""
    stmt, conditions = entry
    return conditions == PROXY_ONLY or any(m in stmt for m in GATEWAY_MARKS)


def url_statements(stmts):
    return [e[0] for e in stmts if "<REDACTED>" in e[0] and not is_gateway(e)]


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    ds = url_statements(log_statements(relay(root, DS), "transform"))
    check(len(ds) == 10 and sum("replace_pattern(body.string" in s for s in ds) == 3 and sum("replace_all_patterns(attributes" in s for s in ds) == 5
          and sum('replace_pattern(attributes["url.query"]' in s for s in ds) == 2,
          f"the node agent's transform holds the ten URL statements: userinfo, query and `state` on the body, userinfo, query, `code` and two `state` sweeps on attribute values, `^code=` and `state` on url.query ({len(ds)})")
    gw = [x for x in log_statements(relay(root, DS), "transform") if "<REDACTED>" in x[0] and is_gateway(x)]
    own = [x for x in gw if x[1] == PROXY_ONLY and not any(m in x[0] for m in GATEWAY_MARKS)]
    check(len(gw) == 23 and len(own) == 6, "the node agent's transform also holds the twenty-three statements for the gateway's own rows and console lines, three of them the forwarded "
          f"chain of 0.1.68 and six for every line of the proxy's container (0.1.72) ({len(gw)}, {len(own)})")
    dep = relay(root, DEP)
    check(not [x for x in log_statements(dep, "transform") + log_statements(dep, "transform/definitions") if is_gateway(x)],
          "the deployment collector holds none of them (it reads Kubernetes events and objects, not the gateway's access log)")
    for proc in ("transform", "transform/definitions"):
        st = log_statements(dep, proc)
        got = url_statements(st)
        check(got == ds, f"deployment {proc}: the ten URL statements are the node agent's, byte for byte, in order ({len(got)} found)")
        jwt = [i for i, (s, _) in enumerate(st) if "REDACTED-JWT" in s]
        urls = [i for i, (s, _) in enumerate(st) if "<REDACTED>" in s]
        check(bool(jwt) and bool(urls) and max(jwt) < min(urls), f"deployment {proc}: they come after the JWT statements")
    mutated = [ds[0].replace("://", ":/", 1)] + ds[1:]
    check(url_statements(log_statements(dep, "transform")) != mutated, "CONTROL: one changed character is a difference")
    for conditions in ([], ['resource.attributes["k8s.container.name"] == "another"'], PROXY_ONLY + ["true"]):
        check(url_statements([(ds[0], conditions)]) == [ds[0]], f"CONTROL: a further URL statement in a block with the conditions {conditions} is counted")
    # The whole comparison on a copy with one more URL statement in the general block of ONE collector: it must see it, on either side.
    extra = 'replace_pattern(body.string, "(made_up=)[^&]+", "$$1<REDACTED>")'

    def one_more(entries):
        at = next(i for i, e in enumerate(entries) if e[0] == ds[0])  # beside the first URL statement, so in the same block, with that block's conditions
        return entries[:at + 1] + [(extra, entries[at][1])] + entries[at + 1:]
    node, other = log_statements(relay(root, DS), "transform"), log_statements(dep, "transform")
    check(url_statements(node) == url_statements(other), "the two lists are equal before the control changes one of them")
    check(url_statements(one_more(node)) != url_statements(other), "CONTROL: one more URL statement in the general block of the node agent only is a difference")
    check(url_statements(node) != url_statements(one_more(other)), "CONTROL: one more URL statement in the general block of the deployment collector only is a difference")
    print(f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
