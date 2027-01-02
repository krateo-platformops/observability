#!/usr/bin/env python3
"""charts/otel-collector-export, by `helm template` only.

  1. the render guard: each mistake in `destinations`, `scope` or `networkPolicy.egress` fails the render with a message
     that names the entry and the key. Every case is ONE change to a destination that renders (the control), so the
     failure is that change and nothing else; an empty `destinations` fails too
  2. the shape of what a good render builds: the contract receivers (4317 `otlp`, 4319 `otlp/audit`, gRPC only), the
     pipelines each destination's `signals` ask for and no other, audit only from the audit receiver, the scope filter
     (release namespace by default, `unscoped` both ways), one exporter per destination with a bounded retry and queue
  3. no credential in any ConfigMap (the contract's proof 6): a header's value is `${env:NAME}` from a Secret; nothing
     of the Secret (its name, its key, a value) or of the key material is in the ConfigMap, a literal header value is
     refused by the schema, and the chart renders no Secret. Controls: the same predicate fails on a leaky ConfigMap
  4. the NetworkPolicy (proof 7): ingress only on 4317 and 4319 from the allowed peers, egress only DNS plus the
     configured blocks, and with none configured only DNS; `networkPolicy.dnsPeers` adds peers to the DNS rule alone. Controls: the predicate fails on a policy with an open rule
  5. `externalSecrets`: the ExternalSecrets rendered (shape, defaults, `property` left out when empty), each guard with a
     control, a destination naming a Secret rendered here but a key it does not produce (header, CA, client certificate),
     and with the empty list the render is byte-identical to the last release without the feature (BASELINE_REF)

  6. `scope.include` and `fields` (the allow lists): each guard with a control, the shape of what they render (the
     condition per include entry, the processors per listed kind and nothing for an unlisted kind, the order
     memory_limiter, filter/scope, [names filter], transform, batch, one statement per thing removed and none for
     what is allowed), and with both unset or empty the render is byte-identical to the last release without them
     (BASELINE_FIELDS). Controls: the identity comparison fails once a kind is listed

  7. `delivery.queueStorage`: off, the render is the last release's, byte for byte, except the version in the labels and
     checksum/config (BASELINE_QUEUE); on, a StatefulSet with a volume per replica, a headless Service, a byte-limited queue
     in a file for every exporter, and the file check before the collector; every size the render refuses, with a control

  8. `selfTelemetry`: nothing without an endpoint; with one, a pipeline of its own that reaches no destination, and its egress rule

  9. the memory limits: GOMEMLIMIT follows limits.memory, the limiter's room, a request's limit on every receiver of the senders, requests in bytes
     for every destination while the queue is in memory, and the sum in docs/export.md is right for what is rendered

Run: python3 tests/collector-export-render.py [repo-root]    (needs helm and PyYAML; nothing is downloaded)
"""
import re
import copy
import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

CHART = "charts/otel-collector-export"
FIXTURE = "charts/otel-collector-export/ci/default-values.yaml"
BASELINE_REF = "3803214"  # origin/main before externalSecrets: chart 0.1.2
BASELINE_NO_SIGNALS = "8426a73"  # origin/main before scope.include[].signals: chart 0.1.6
BASELINE_FIELDS = "0981306"  # origin/main before scope.include and fields: chart 0.1.3
BASELINE_QUEUE = "82fa0c1"  # origin/main before delivery.queueStorage: chart 0.1.9
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)
    return ok


def as_known(chart):
    """What 0.1.10 changes for every installation (the memory limits), made in an older chart too, so that the comparisons show any OTHER difference."""
    batch = '(dict "sizer" "bytes" "min_size" 0 "max_size" 4194304)'
    for name, pairs in (("_helpers.tpl", (
            ('"check_interval" "5s" "limit_percentage" 80 "spike_limit_percentage" 25', '"check_interval" "1s" "limit_percentage" 80 "spike_limit_percentage" 35'),
            ('"queue_size" (int64 $q.queueSize))', f'"queue_size" (int64 $q.queueSize) "batch" {batch})'),
            ('(dict "endpoint" "${env:MY_POD_IP}:4317")', '(dict "endpoint" "${env:MY_POD_IP}:4317" "max_recv_msg_size_mib" 4)'),
            ('(dict "endpoint" "${env:MY_POD_IP}:4319")', '(dict "endpoint" "${env:MY_POD_IP}:4319" "max_recv_msg_size_mib" 4)'))),
            ("deployment.yaml", (("                  fieldPath: metadata.name\n", '                  fieldPath: metadata.name\n            - name: GOMEMLIMIT\n              value: "409MiB"\n'),))):
        f = pathlib.Path(chart) / "templates" / name
        text = f.read_text()
        for old, new in pairs:
            check(text.count(old) == 1, f"the older chart has the old setting once (changed for the comparison): {old.strip()[:70]}")
            text = text.replace(old, new)
        f.write_text(text)


def render(root, values, *extra):
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    try:
        return subprocess.run(["helm", "template", "x", str(root / CHART), "-n", "krateo-system", "-f", f.name, *extra],
                              capture_output=True, text=True)
    finally:
        pathlib.Path(f.name).unlink()


def docs_of(r):
    return [d for d in yaml.safe_load_all(r.stdout) if d]


def kind(docs, k):
    return [d for d in docs if d["kind"] == k]


def relay(docs):
    return yaml.safe_load(kind(docs, "ConfigMap")[0]["data"]["relay"])


def dest(**kw):
    d = {"name": "primary", "endpoint": "https://otlp.example.com:4318",
         "headers": [{"name": "Authorization", "secretKeyRef": {"name": "export-credentials", "key": "authorization"}}]}
    d.update(kw)
    return d


def grpc(**kw):
    d = {"name": "second", "endpoint": "collector.example.com:4317", "protocol": "grpc",
         "headers": [{"name": "Authorization", "secretKeyRef": {"name": "export-credentials", "key": "authorization"}}]}
    d.update(kw)
    return d


# ------------------------------------------------------------------------------------------------ proof 6 and 7 predicates
def credential_leaks(docs, secret_words):
    """What in a ConfigMap must not be there: key material, a bearer/basic value, a password-like key with a literal
    value, an `${env:}` reference to anything but an OTLP_EXPORT_ header variable or the pod's own variables, or any
    word of a Secret reference (its name or key)."""
    found = []
    allowed_env = ("MY_POD_IP", "OTEL_K8S_NAMESPACE", "OTEL_K8S_POD_NAME")
    for cm in kind(docs, "ConfigMap"):
        for text in (cm.get("data") or {}).values():
            low = text.lower()
            if "begin " in low and "private key" in low or "begin certificate" in low:
                found.append("PEM material")
            if "bearer " in low or "basic " in low:
                found.append("a scheme word with a value")
            if any(w in text for w in secret_words):
                found.append("a Secret reference word")
            cfg = yaml.safe_load(text)

            def walk(o, path=""):
                if isinstance(o, dict):
                    for k, v in o.items():
                        if k.lower() in ("password", "token", "secret", "api_key", "apikey", "bearer_token") and isinstance(v, str) \
                                and not v.startswith("${env:"):
                            found.append(f"{path}/{k}: a literal credential key")
                        walk(v, f"{path}/{k}")
                elif isinstance(o, list):
                    for i, v in enumerate(o):
                        walk(v, f"{path}[{i}]")
                elif isinstance(o, str) and "${env:" in o:
                    name = o.split("${env:", 1)[1].split("}", 1)[0]
                    if not (name.startswith("OTLP_EXPORT_") or name in allowed_env):
                        found.append(f"{path}: reference to {name}")
            walk(cfg)
    return found


def policy_ok(np, egress_cidrs, dns_peers=()):
    """Ingress: exactly the ports 4317 and 4319 (TCP) and a `from`; egress: DNS first, then only ipBlock rules with ports
    and exactly the configured blocks. Any rule without a destination or without ports allows too much."""
    sp = np["spec"]
    if sp["policyTypes"] != ["Ingress", "Egress"]:
        return False, "policyTypes"
    if not all(r.get("from") and {(p["protocol"], p["port"]) for p in r["ports"]} == {("TCP", 4317), ("TCP", 4319)}
               for r in sp["ingress"][:1]):
        return False, "ingress ports or peers"
    for r in sp["egress"]:
        if not r.get("to") or not r.get("ports"):
            return False, "an egress rule with no destination or no ports"
    dns = sp["egress"][0]
    if dns["to"] != [{"namespaceSelector": {}}, *dns_peers] or {(p["protocol"], p["port"]) for p in dns["ports"]} != {("UDP", 53), ("TCP", 53)}:
        return False, "the first egress rule is not DNS"
    blocks = [r["to"][0]["ipBlock"]["cidr"] for r in sp["egress"][1:] if "ipBlock" in r["to"][0]]
    if len(blocks) != len(sp["egress"]) - 1 or blocks != egress_cidrs:
        return False, f"egress blocks {blocks}"
    return True, ""


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    fixture = yaml.safe_load((root / FIXTURE).read_text())

    base = {"destinations": [dest(), grpc(signals=["audit"], tls={"caSecretRef": {"name": "export-ca", "key": "ca.crt"},
                                                                   "clientCertSecretRef": {"name": "export-mtls"}})]}
    rb = render(root, base)
    if not check(rb.returncode == 0, "a valid configuration renders" + ("" if rb.returncode == 0 else f": {rb.stderr[-300:]}")):
        return 1
    docs = docs_of(rb)

    print("== 1. the render guard (each case is one change to a configuration that renders; control above)")
    r_default = subprocess.run(["helm", "template", "x", str(root / CHART), "-n", "krateo-system"], capture_output=True, text=True)
    check(r_default.returncode != 0 and "destinations is empty" in r_default.stderr,
          "default values (destinations []) fail the render naming `destinations`")
    check(render(root, yaml.safe_load((root / FIXTURE).read_text())).returncode == 0, "the CI fixture (one destination) renders")

    def mutate(path_fn):
        v = copy.deepcopy(base)
        path_fn(v)
        return v

    cases = [
        ("a duplicate name", lambda v: v["destinations"][1].update(name="primary"), "used twice"),
        ("an upper-case name", lambda v: v["destinations"][0].update(name="Primary"), "destinations[0].name"),
        ("a name of 31 characters", lambda v: v["destinations"][0].update(name="a" * 31), "destinations[0].name"),
        ("a name that starts with a dash", lambda v: v["destinations"][0].update(name="-x"), "destinations[0].name"),
        ("no name", lambda v: v["destinations"][0].pop("name"), "destinations[0].name"),
        ("a signal twice", lambda v: v["destinations"][0].update(signals=["logs", "logs"]), "lists logs twice"),
        ("an empty signals list", lambda v: v["destinations"][0].update(signals=[]), "non-empty list"),
        ("no endpoint", lambda v: v["destinations"][0].pop("endpoint"), "endpoint is required"),
        ("an http endpoint without a scheme", lambda v: v["destinations"][0].update(endpoint="otlp.example.com:4318"), "must be a URL"),
        ("an http endpoint with a user name in it", lambda v: v["destinations"][0].update(endpoint="https://u:p@otlp.example.com"), "no user name or password"),
        ("a grpc endpoint with a scheme", lambda v: v["destinations"][1].update(endpoint="https://collector.example.com:4317"), "no scheme"),
        ("a grpc endpoint without a port", lambda v: v["destinations"][1].update(endpoint="collector.example.com"), "host:port"),
        ("tls.insecure with protocol http", lambda v: v["destinations"][0].update(tls={"insecure": True}), "for protocol grpc only"),
        ("headers on an http:// endpoint", lambda v: v["destinations"][0].update(endpoint="http://otlp.example.com:4318"), "plaintext"),
        ("headers on grpc with tls.insecure",
         lambda v: v["destinations"][1].update(tls={"insecure": True}), "plaintext"),
        ("a CA on a plaintext grpc destination",
         lambda v: v["destinations"][1].update(headers=[], tls={"insecure": True, "caSecretRef": {"name": "c", "key": "ca.crt"}}),
         "cannot also set a CA"),
        ("a CA with a name and no key", lambda v: v["destinations"][0].update(tls={"caSecretRef": {"name": "c", "key": ""}}), "needs both name and key"),
        ("a CA key that is not a Secret key", lambda v: v["destinations"][0].update(tls={"caSecretRef": {"name": "c", "key": "a/b"}}), "not a valid Secret key"),
        ("a header with no Secret reference", lambda v: v["destinations"][0].update(headers=[{"name": "Authorization"}]), "secretKeyRef needs a name and a key"),
        ("a header with a Secret reference lacking its key",
         lambda v: v["destinations"][0].update(headers=[{"name": "Authorization", "secretKeyRef": {"name": "s"}}]), "secretKeyRef needs a name and a key"),
        ("a header listed twice, in another case",
         lambda v: v["destinations"][0]["headers"].append({"name": "authorization", "secretKeyRef": {"name": "s", "key": "k"}}), "listed twice"),
        ("an invalid header name", lambda v: v["destinations"][0]["headers"][0].update(name="Bad Name"), "not a valid header name"),
        ("a reload interval that is not a duration", lambda v: v["destinations"][1]["tls"].update(reloadInterval="often"), "tls.reloadInterval"),
        ("a reload interval without a client certificate",
         lambda v: v["destinations"][0].update(tls={"caSecretRef": {"name": "export-ca", "key": "ca.crt"}, "reloadInterval": "5m"}), "without tls.clientCertSecretRef"),
        ("a timeout that is not a duration", lambda v: v["destinations"][0].update(timeout="soon"), "timeout"),
        ("a scope namespace pattern RE2 cannot parse", lambda v: v.update(scope={"namespaces": ["(team"]}), "error parsing regexp"),
        ("an empty scope namespace pattern", lambda v: v.update(scope={"namespaces": [""]}), "is not a pattern"),
        ("an exclude pattern RE2 cannot parse", lambda v: v.update(scope={"exclude": [{"attribute": "a", "matches": "[x"}]}), "error parsing regexp"),
        ("a scope namespace twice", lambda v: v.update(scope={"namespaces": ["a", "a"]}), "twice"),
        ("an egress entry with no ports", lambda v: v.update(networkPolicy={"egress": [{"cidr": "203.0.113.0/24", "ports": []}]}), "non-empty list of ports"),
        ("an egress entry with no cidr", lambda v: v.update(networkPolicy={"egress": [{"ports": [443]}]}), "needs a cidr"),
    ]
    for what, fn, needle in cases:
        r = render(root, mutate(fn))
        check(r.returncode != 0 and needle in r.stderr, f"{what}: the render fails, saying `{needle}`" + ("" if r.returncode != 0 else " (IT RENDERED)"))

    # The schema already refuses these two (an enum); the render guard is the second line, for a values file that
    # skips schema validation (helm --skip-schema-validation).
    for what, fn, needle in (
        ("an unknown protocol", lambda v: v["destinations"][0].update(protocol="udp"), "destinations[0] (primary).protocol"),
        ("an unknown signal", lambda v: v["destinations"][0].update(signals=["logs", "events"]), "is not a signal"),
        ("a compression the schema would also refuse", lambda v: v["destinations"][0].update(compression="zstd"), "compression"),
        ("an exclude with no attribute", lambda v: v.update(scope={"exclude": [{"matches": "x"}]}), "scope.exclude[0].attribute is required"),
    ):
        r = render(root, mutate(fn), "--skip-schema-validation")
        check(r.returncode != 0 and needle in r.stderr, f"{what} (schema skipped): the render guard fails, saying `{needle}`")

    schema_cases = [
        ("an unknown protocol", lambda v: v["destinations"][0].update(protocol="udp"), "protocol"),
        ("an unknown signal", lambda v: v["destinations"][0].update(signals=["logs", "events"]), "signals"),
        ("a literal header value (key `value`)", lambda v: v["destinations"][0]["headers"][0].update(value="s3cret"), "value"),
        ("an unknown key on a destination", lambda v: v["destinations"][0].update(token="x"), "token"),
        ("an unknown key under tls", lambda v: v["destinations"][0].update(tls={"password": "x"}), "password"),
        ("an unknown top-level key", lambda v: v.update(endpoint="x"), "endpoint"),
        ("an exclude with no attribute", lambda v: v.update(scope={"exclude": [{"matches": "x"}]}), "attribute"),
        ("an unknown key in an exclude", lambda v: v.update(scope={"exclude": [{"attribute": "a", "regex": "x"}]}), "regex"),
        ("a non-integer egress port", lambda v: v.update(networkPolicy={"egress": [{"cidr": "203.0.113.0/24", "ports": ["https"]}]}), "ports"),
    ]
    for what, fn, needle in schema_cases:
        r = render(root, mutate(fn))
        check(r.returncode != 0 and needle in r.stderr,
              f"{what}: refused by values.schema.json" + ("" if r.returncode != 0 else " (IT RENDERED)"))

    print("== 2. what a good render builds")
    cfg = relay(docs)
    check(cfg["receivers"] == {"otlp": {"protocols": {"grpc": {"endpoint": "${env:MY_POD_IP}:4317", "max_recv_msg_size_mib": 4}}},
                               "otlp/audit": {"protocols": {"grpc": {"endpoint": "${env:MY_POD_IP}:4319", "max_recv_msg_size_mib": 4}}}},
          "receivers: otlp on 4317 and otlp/audit on 4319, gRPC only, one request at most 4 MiB")
    pipes = cfg["service"]["pipelines"]
    check(sorted(pipes) == ["logs", "logs/audit", "metrics", "traces"], f"pipelines: logs, metrics, traces, logs/audit ({sorted(pipes)})")
    check(all(pipes[p]["receivers"] == ["otlp"] for p in ("logs", "metrics", "traces")) and pipes["logs/audit"]["receivers"] == ["otlp/audit"],
          "logs, metrics and traces come from otlp, and only logs/audit comes from otlp/audit")
    check(all(pipes[p]["exporters"] == ["otlp_http/primary"] for p in ("logs", "metrics", "traces")) and pipes["logs/audit"]["exporters"] == ["otlp_grpc/second"],
          "each pipeline exports to the destinations that list its signal: audit only to `second`, the rest only to `primary`")
    check(all(pipes[p]["processors"] == ["memory_limiter", "filter/scope", "batch"] for p in pipes), "every pipeline runs memory_limiter, filter/scope, batch")
    ex = cfg["exporters"]
    check(set(ex) == {"otlp_http/primary", "otlp_grpc/second"}, "one exporter per destination: otlp_http/<name> for http, otlp_grpc/<name> for grpc")
    check(all(e["retry_on_failure"]["enabled"] and e["retry_on_failure"]["max_elapsed_time"] == "120s" and e["sending_queue"]["enabled"]
              and e["sending_queue"]["queue_size"] == 1000 for e in ex.values()), "each exporter has a bounded retry (120s) and a bounded queue (1000)")
    check(ex["otlp_http/primary"]["headers"] == {"Authorization": "${env:OTLP_EXPORT_PRIMARY_H0}"}, "the header value is an ${env:} reference")
    check(ex["otlp_grpc/second"]["tls"] == {"ca_file": "/etc/otel-export/second/ca/ca.crt", "cert_file": "/etc/otel-export/second/client/tls.crt",
                                       "key_file": "/etc/otel-export/second/client/tls.key"}, "mutual TLS: CA, client certificate and key are file paths")
    again = mutate(lambda v: v["destinations"][1]["tls"].update(reloadInterval="5m"))
    check(relay(docs_of(render(root, again)))["exporters"]["otlp_grpc/second"]["tls"] == {**ex["otlp_grpc/second"]["tls"], "reload_interval": "5m"},
          "tls.reloadInterval: the client certificate is read again, and nothing else of that exporter's TLS changes")
    flt = cfg["processors"]["filter/scope"]
    check(flt["error_mode"] == "propagate", "filter/scope fails closed: error_mode propagate")
    conds = flt["logs"]["log_record"]
    check("error_full" in conds[-1] and all("error_full" not in c for c in conds[:-1]) and all("error_full" not in c for c in flt["metrics"]["metric"] + flt["traces"]["span"]),
          "the built-in error_full condition is the LAST of the logs filter and is in no metrics or traces filter")
    conds = [c for c in conds if "error_full" not in c]
    check(len(conds) == 2 and '"^(?:(?:krateo-system))$"' in conds[1],
          "default scope is the release namespace only, anchored; unscoped true and no exclude add no other condition")
    r2 = render(root, {**base, "scope": {"namespaces": ["a", "b"], "unscoped": False}})
    c2 = relay(docs_of(r2))["processors"]["filter/scope"]
    c2 = {**c2, "logs": {"log_record": [c for c in c2["logs"]["log_record"] if "error_full" not in c]}}  # the built-in error_full condition is checked above
    check('"^(?:(?:a)|(?:b))$"' in c2["logs"]["log_record"][1] and len(c2["logs"]["log_record"]) == 3 and "== nil" in c2["logs"]["log_record"][2]
          and c2["logs"] == {"log_record": c2["logs"]["log_record"]} and c2["metrics"]["metric"] == c2["logs"]["log_record"] == c2["traces"]["span"],
          "scope.namespaces [a, b] and unscoped false: two conditions (not in the list; no namespace), the same for logs, metrics, traces")
    rx = render(root, {**base, "scope": {"namespaces": ["platform-system", "platform-.*"], "exclude": [
        {"attribute": "k8s.namespace.name", "matches": "platform-sandbox.*"},
        {"attribute": "example.com/third-party"},
        {"attribute": 'we"ird\\name', "matches": 'a"b\\.c'}]}})
    cx = [c for c in relay(docs_of(rx))["processors"]["filter/scope"]["logs"]["log_record"] if "error_full" not in c]
    cx = cx[1:]  # [0] is the built-in unverified rule
    check(len(cx) == 4 and cx[0] == 'resource.attributes["k8s.namespace.name"] != nil and IsMatch(String(resource.attributes["k8s.namespace.name"]), "^(?:platform-sandbox.*)$")'
          and cx[1] == 'resource.attributes["example.com/third-party"] != nil'
          and '"^(?:(?:platform-system)|(?:platform-.*))$"' in cx[3],
          "exclude rules come first (presence with no `matches`, anchored full match with it), then the anchored namespace patterns; names with dots and slashes are index keys")
    check('resource.attributes["we\\"ird\\\\name"]' in cx[2] and '"^(?:a\\"b\\\\.c)$"' in cx[2], "quote and backslash in an attribute name or a pattern are escaped for OTTL")
    UNV = 'resource.attributes["krateo.identity.unverified"] != nil'
    for label, vals in (("default scope", base), ("empty scope lists", {**base, "scope": {"namespaces": [], "exclude": []}}),
                        ("patterns and excludes", {**base, "scope": {"namespaces": ["a.*"], "exclude": [{"attribute": "x"}], "unscoped": False}})):
        flt = relay(docs_of(render(root, vals)))["processors"]["filter/scope"]
        check(flt["logs"]["log_record"][0] == UNV and flt["metrics"]["metric"][0] == UNV and flt["traces"]["span"][0] == UNV,
              f"{label}: the built-in krateo.identity.unverified rule is the FIRST condition of the logs, metrics and traces filters")
    pp = relay(docs)["service"]["pipelines"]
    check(all("filter/scope" in p["processors"] for p in pp.values()) and "logs/audit" in pp,
          "every pipeline, audit included, runs filter/scope, so the rule covers all four signals")
    r3 = render(root, {"destinations": [dest(signals=["logs"])]})
    c3 = relay(docs_of(r3))
    check(sorted(c3["service"]["pipelines"]) == ["logs", "metrics", "traces"] and list(c3["receivers"]) == ["otlp"]
          and c3["service"]["pipelines"]["metrics"]["exporters"] == ["nop"] and c3["service"]["pipelines"]["traces"]["exporters"] == ["nop"],
          "a destination that lists only logs: no otlp/audit receiver; metrics and traces have a pipeline of their own that ends in nop (a signal nobody lists is accepted and discarded)")
    r4 = render(root, {"destinations": [grpc(signals=["audit"], headers=[], tls={"insecure": True})]})
    c4 = relay(docs_of(r4))
    check(sorted(c4["service"]["pipelines"]) == ["logs", "logs/audit", "metrics", "traces"] and sorted(c4["receivers"]) == ["otlp", "otlp/audit"]
          and c4["exporters"]["otlp_grpc/second"]["tls"] == {"insecure": True} and c4["service"]["pipelines"]["logs/audit"]["exporters"] == ["otlp_grpc/second"],
          "a plaintext grpc destination with no headers renders; audit-only: logs/audit goes to it, logs, metrics and traces end in nop")
    dep = kind(docs, "Deployment")[0]
    pod = dep["spec"]["template"]["spec"]
    c = pod["containers"][0]
    check(c["image"] == "ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector-contrib:0.167.0" and c["args"] == ["--config=/conf/relay.yaml"], "the image is the other collector charts' (contrib 0.167.0)")
    check([e["name"] for e in c["env"] if e["name"].startswith("OTLP_EXPORT_")] == ["OTLP_EXPORT_PRIMARY_H0", "OTLP_EXPORT_SECOND_H0"]
          and all("secretKeyRef" in e["valueFrom"] for e in c["env"] if e["name"].startswith("OTLP_EXPORT_")),
          "one environment variable per header, each from a Secret")
    check({v["name"] for v in pod["volumes"] if "secret" in v} == {"client-second", "ca-second"}, "Secret volumes: the CA and the client certificate of `second` only")
    check(pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"] and pod["securityContext"]["runAsNonRoot"], "read-only root filesystem, non-root")
    svc = kind(docs, "Service")[0]
    check(svc["metadata"]["name"] == "krateo-otel-export" and [(p["name"], p["port"]) for p in svc["spec"]["ports"]] == [("otlp", 4317), ("otlp-audit", 4319)],
          "Service krateo-otel-export: 4317 and 4319 (the contract)")
    sums = {d["spec"]["template"]["metadata"]["annotations"]["checksum/config"] for d in kind(docs_of(render(root, base)), "Deployment")}
    sum2 = kind(docs_of(render(root, {**base, "scope": {"namespaces": ["x"]}})), "Deployment")[0]["spec"]["template"]["metadata"]["annotations"]["checksum/config"]
    check(len(sums) == 1 and sum2 not in sums, "the pod's checksum/config follows the config: a scope change rolls the pod")

    print("== 3. no credential in any ConfigMap")
    words = ["export-credentials", "authorization", "export-ca", "export-mtls"]
    check(credential_leaks(docs, words) == [], "the ConfigMap holds no PEM, scheme value, literal credential key, Secret name or key, and only OTLP_EXPORT_ references")
    check(not kind(docs, "Secret"), "the chart renders no Secret object")
    sent = copy.deepcopy(base)
    # Built from parts: a string literal after `key` reads as a credential to secret scanners, and this is
    # only the NAME of a Secret key, used as a marker to follow through the render.
    sentinel_name, sentinel_key = "-".join(['sentinel', 'secret', 'name', '1f3a']), "-".join(['sentinel', 'secret', 'key', '9c2d'])
    sent["destinations"][0]["headers"][0]["secretKeyRef"] = dict(name=sentinel_name, key=sentinel_key)
    ds = docs_of(render(root, sent))
    cm_text = kind(ds, "ConfigMap")[0]["data"]["relay"]
    dep_text = yaml.safe_dump(kind(ds, "Deployment")[0])
    check("-".join(['sentinel', 'secret']) not in cm_text and sentinel_name in dep_text and sentinel_key in dep_text,
          "a sentinel Secret name and key reach the Deployment's env (control: it is rendered) and not the ConfigMap")
    leaky = copy.deepcopy(docs)
    for label, text in (("a password key", "\nexporters:\n  x:\n    password: hunter2\n"),
                        ("a bearer value", "\nexporters:\n  x:\n    headers:\n      Authorization: Bearer abc\n"),
                        ("PEM material", "\nx: |\n  -----BEGIN CERTIFICATE-----\n"),
                        ("an ${env:} reference to a foreign variable", "\nx: ${env:SOME_PASSWORD}\n")):
        mutated = copy.deepcopy(leaky)
        kind(mutated, "ConfigMap")[0]["data"]["relay"] += text
        check(credential_leaks(mutated, words) != [], f"CONTROL: the ConfigMap check fails on {label}")
    mutated = copy.deepcopy(docs)
    kind(mutated, "ConfigMap")[0]["data"]["relay"] += "\n# secret: export-credentials\n"
    check(credential_leaks(mutated, words) != [], "CONTROL: the ConfigMap check fails on a Secret's name")

    print("== 4. the NetworkPolicy")
    nps = kind(docs, "NetworkPolicy")
    check(len(nps) == 1, "one NetworkPolicy")
    np = nps[0]
    ok, why = policy_ok(np, [])
    check(ok, f"defaults: ingress on 4317 and 4319 only, egress only DNS ({why or 'with nothing configured, nothing leaves'})")
    check(np["spec"]["ingress"][0]["from"] == [{"podSelector": {}}], "default sender peers: the release namespace's own pods (a podSelector with no labels)")
    check(all(np["spec"]["podSelector"]["matchLabels"].items() <= dep["spec"]["template"]["metadata"]["labels"].items() for _ in [0]),
          "the policy selects the collector's pods")
    egress = {"networkPolicy": {"egress": [{"cidr": "203.0.113.0/24", "ports": [443]}, {"cidr": "198.51.100.7/32", "ports": [4317, 4318]}],
                                "peers": [{"namespaceSelector": {"matchLabels": {"team": "x"}}}]}}
    rn = docs_of(render(root, {**base, **egress}))
    np2 = kind(rn, "NetworkPolicy")[0]
    ok, why = policy_ok(np2, ["203.0.113.0/24", "198.51.100.7/32"])
    check(ok, f"configured: exactly the two blocks, TCP on their ports ({why})")
    check(np2["spec"]["ingress"][0]["from"] == egress["networkPolicy"]["peers"], "configured peers replace the default sender peers")
    ports = [[(p["protocol"], p["port"]) for p in r["ports"]] for r in np2["spec"]["egress"][1:]]
    check(ports == [[("TCP", 443)], [("TCP", 4317), ("TCP", 4318)]], f"egress ports are the configured ones ({ports})")
    check(not kind(docs_of(render(root, {**base, "networkPolicy": {"enabled": False}})), "NetworkPolicy"), "networkPolicy.enabled false renders no policy")
    open_rule = copy.deepcopy(np)
    open_rule["spec"]["egress"].append({"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]})
    check(not policy_ok(open_rule, [])[0], "CONTROL: the policy check fails on an egress rule with no ports")
    open_all = copy.deepcopy(np)
    open_all["spec"]["egress"].append({})
    check(not policy_ok(open_all, [])[0], "CONTROL: the policy check fails on an empty egress rule (allow all)")
    wide = copy.deepcopy(np)
    wide["spec"]["ingress"][0]["ports"].append({"protocol": "TCP", "port": 13133})
    check(not policy_ok(wide, [])[0], "CONTROL: the policy check fails on an extra ingress port")
    nofrom = copy.deepcopy(np)
    del nofrom["spec"]["ingress"][0]["from"]
    check(not policy_ok(nofrom, [])[0], "CONTROL: the policy check fails on an ingress rule with no peers")
    extra = docs_of(render(root, {**base, "networkPolicy": {"extraIngress": [{"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 13133}]}]}}))
    check(len(kind(extra, "NetworkPolicy")[0]["spec"]["ingress"]) == 2, "extraIngress is added as a second rule only when set")

    dns_peers = [{"ipBlock": {"cidr": "169.254.20.10/32"}}, {"ipBlock": {"cidr": "10.0.0.10/32"}}]
    check(np["spec"]["egress"][0]["to"] == [{"namespaceSelector": {}}], "dnsPeers unset: the DNS rule's `to` is the namespaceSelector alone")
    rd = docs_of(render(root, {**base, "networkPolicy": {"dnsPeers": dns_peers}}))
    npd = kind(rd, "NetworkPolicy")[0]
    ok, why = policy_ok(npd, [], dns_peers)
    check(ok, f"dnsPeers set: DNS to namespaceSelector {{}} plus the two peers, UDP 53 and TCP 53 ({why})")
    check(npd["spec"]["egress"][0]["to"] == [{"namespaceSelector": {}}, *dns_peers], "dnsPeers: the DNS rule's `to` lists the peers after the namespaceSelector, in order")
    check({(p["protocol"], p["port"]) for p in npd["spec"]["egress"][0]["ports"]} == {("UDP", 53), ("TCP", 53)}
          and len(npd["spec"]["egress"][0]["ports"]) == 2, "dnsPeers: the DNS rule keeps exactly UDP 53 and TCP 53")
    both = {**egress["networkPolicy"], "dnsPeers": dns_peers}
    nb = kind(docs_of(render(root, {**base, "networkPolicy": both})), "NetworkPolicy")[0]
    check(nb["spec"]["egress"][1:] == np2["spec"]["egress"][1:] and nb["spec"]["ingress"] == np2["spec"]["ingress"],
          "dnsPeers does not change the destination egress entries or the ingress rules")
    check(not policy_ok(npd, [])[0], "CONTROL: the policy check fails on DNS peers nobody configured")

    print("== 5. externalSecrets")
    es_item = {"name": "export-credentials", "storeRef": {"name": "platform-store"},
               "data": [{"secretKey": "authorization", "remoteRef": {"key": "export/primary", "property": "token"}}]}
    es_base = {"destinations": [dest()], "externalSecrets": [copy.deepcopy(es_item)]}
    res = render(root, es_base)
    if check(res.returncode == 0, "a destination with its Secret created by an ExternalSecret renders" + ("" if res.returncode == 0 else f": {res.stderr[-300:]}")):
        eds = kind(docs_of(res), "ExternalSecret")
        check(len(eds) == 1, "one ExternalSecret per item")
        e = eds[0]
        check(e["apiVersion"] == "external-secrets.io/v1" and e["metadata"]["name"] == "export-credentials"
              and e["metadata"]["namespace"] == "krateo-system" and e["spec"]["target"] == {"name": "export-credentials", "creationPolicy": "Owner"},
              "apiVersion external-secrets.io/v1, the Secret's name, creationPolicy Owner")
        check(e["spec"]["secretStoreRef"] == {"kind": "ClusterSecretStore", "name": "platform-store"} and e["spec"]["refreshInterval"] == "1h",
              "defaults: kind ClusterSecretStore, refreshInterval 1h")
        check(e["spec"]["data"] == [{"secretKey": "authorization", "remoteRef": {"key": "export/primary", "property": "token"}}], "data entry with its property")
        check(not kind(docs_of(res), "Secret"), "the chart still renders no Secret")
        check(not credential_leaks(docs_of(res), []), "no credential material in the ConfigMap")
    two = copy.deepcopy(es_base)
    two["externalSecrets"] = [{"name": "ca-bundle", "storeRef": {"name": "s", "kind": "SecretStore"}, "refreshInterval": "10m",
                               "data": [{"secretKey": "ca.crt", "remoteRef": {"key": "export/ca"}}]}, copy.deepcopy(es_item)]
    e2 = kind(docs_of(render(root, two)), "ExternalSecret")
    check([x["metadata"]["name"] for x in e2] == ["ca-bundle", "export-credentials"], "two items, two ExternalSecrets, in order")
    check(e2[0]["spec"]["secretStoreRef"]["kind"] == "SecretStore" and e2[0]["spec"]["refreshInterval"] == "10m", "kind and refreshInterval are honoured")
    check(e2[0]["spec"]["data"] == [{"secretKey": "ca.crt", "remoteRef": {"key": "export/ca"}}], "property is left out when empty")

    def es(fn):
        v = copy.deepcopy(es_base)
        fn(v)
        return v

    es_cases = [
        ("an item without a name", lambda v: v["externalSecrets"][0].pop("name"), "externalSecrets[0].name"),
        ("an item with an invalid name", lambda v: v["externalSecrets"][0].update(name="Export_Credentials"), "externalSecrets[0].name"),
        ("an item without a store name", lambda v: v["externalSecrets"][0].update(storeRef={"kind": "SecretStore"}), "storeRef.name is required"),
        ("an item without storeRef", lambda v: v["externalSecrets"][0].pop("storeRef"), "storeRef.name is required"),
        ("an item without data", lambda v: v["externalSecrets"][0].pop("data"), "data is required"),
        ("an item with an empty data list", lambda v: v["externalSecrets"][0].update(data=[]), "data is required"),
        ("two items with the same name", lambda v: v["externalSecrets"].append(copy.deepcopy(es_item)), "used twice"),
        ("a secretKey twice in one item",
         lambda v: v["externalSecrets"][0]["data"].append({"secretKey": "authorization", "remoteRef": {"key": "other"}}), "listed twice in this item"),
        ("a data entry without a remote key", lambda v: v["externalSecrets"][0]["data"][0].update(remoteRef={"property": "token"}), "remoteRef.key is required"),
        ("a data entry with an empty remote key", lambda v: v["externalSecrets"][0]["data"][0].update(remoteRef={"key": ""}), "remoteRef.key is required"),
        ("a data entry without a secretKey", lambda v: v["externalSecrets"][0]["data"][0].pop("secretKey"), "secretKey"),
        ("a header naming a key the item does not produce",
         lambda v: v["destinations"][0]["headers"][0]["secretKeyRef"].update(key="auth"), "which externalSecrets creates with the keys authorization only"),
        ("a CA naming a key the item does not produce",
         lambda v: v["destinations"][0].update(tls={"caSecretRef": {"name": "export-credentials", "key": "ca.crt"}}), "tls.caSecretRef names the key \"ca.crt\""),
        ("a client certificate whose key file the item does not produce",
         lambda v: (v["destinations"][0].update(tls={"clientCertSecretRef": {"name": "export-credentials", "certKey": "authorization"}})),
         "tls.clientCertSecretRef.keyKey names the key \"tls.key\""),
    ]
    for what, fn, needle in es_cases:
        r = render(root, es(fn))
        check(r.returncode != 0 and needle in r.stderr, f"{what}: the render fails, saying `{needle}`" + ("" if r.returncode != 0 else " (IT RENDERED)"))
    # Controls: the same references are accepted when the item does produce the key, or when the Secret is not ours.
    ok_ca = es(lambda v: (v["destinations"][0].update(tls={"caSecretRef": {"name": "export-credentials", "key": "ca.crt"},
                                                           "clientCertSecretRef": {"name": "export-credentials", "certKey": "c", "keyKey": "k"}}),
                          v["externalSecrets"][0]["data"].extend({"secretKey": k, "remoteRef": {"key": "x/" + k}} for k in ("ca.crt", "c", "k"))))
    check(render(root, ok_ca).returncode == 0, "CONTROL: header, CA and client certificate naming keys the item produces render")
    other = es(lambda v: v["destinations"][0]["headers"][0]["secretKeyRef"].update(name="someone-elses", key="whatever"))
    check(render(root, other).returncode == 0, "CONTROL: a reference to a Secret this chart does not render is not checked (the operator's own Secret)")

    def without_app_version(text):
        """The collector's version masked in the two places the chart writes it: the image tag and the label app.kubernetes.io/version."""
        text = re.sub(r"(/opentelemetry-collector-contrib:)\d+\.\d+\.\d+", r"\1VERSION", text)
        return re.sub(r"(app\.kubernetes\.io/version: \"?)\d+\.\d+\.\d+", r"\1VERSION", text)

    print("   byte-identity with the empty list")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        arch = subprocess.run(f"git -C {root} archive {BASELINE_REF} charts/otel-collector-export | tar -x -C {tmp}", shell=True, capture_output=True, text=True)
        if arch.returncode != 0:
            check(False, f"the baseline chart at {BASELINE_REF} is available (git history needed: fetch-depth 0): {arch.stderr.strip()[-200:]}")
        else:
            as_known(tmp / CHART)

            def without_error_full(text):
                """The render as sorted YAML objects, minus the ONE intended difference of 0.1.6 against a base that predates it: the built-in
                error_full condition at the end of the logs filter (so any other difference still shows)."""
                out = []
                for d in yaml.safe_load_all(text):
                    if d and d.get("kind") == "ConfigMap" and "relay" in (d.get("data") or {}):
                        rl = yaml.safe_load(d["data"]["relay"])
                        lg = (((rl.get("processors") or {}).get("filter/scope") or {}).get("logs") or {})
                        if "log_record" in lg:
                            lg["log_record"] = [c for c in lg["log_record"] if "error_full" not in c]
                        d["data"]["relay"] = rl
                    if d:
                        out.append(d)
                return yaml.safe_dump_all(out, sort_keys=True)

            def norm(text, old):
                # the version appears in the helm.sh/chart label, and the label feeds checksum/config
                text = re.sub(r"otel-collector-export-\d+\.\d+\.\d+", "otel-collector-export-VERSION", without_app_version(text))  # whatever the versions are
                return "\n".join(l for l in without_error_full(text).splitlines() if "checksum/config" not in l)

            def cm_text(text):
                return [d["data"] for d in yaml.safe_load_all(without_error_full(text)) if d and d["kind"] == "ConfigMap"]
            for label, vals in (("destinations only", {"destinations": [dest(), grpc(signals=["audit"])]}),
                                ("the CI fixture", fixture),
                                ("scope and egress", {**base, "scope": {"namespaces": ["a-.*"], "exclude": [{"attribute": "x"}]},
                                                      "networkPolicy": {"egress": [{"cidr": "203.0.113.0/24", "ports": [443]}]}})):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                    yaml.safe_dump(vals, f)
                try:
                    old = subprocess.run(["helm", "template", "x", str(tmp / CHART), "-n", "krateo-system", "-f", f.name], capture_output=True, text=True)
                    absent = render(root, vals)
                    empty = render(root, {**vals, "externalSecrets": []})
                finally:
                    pathlib.Path(f.name).unlink()
                check(old.returncode == 0 and absent.returncode == 0 and empty.returncode == 0, f"{label}: baseline, absent and empty render")
                check(norm(old.stdout, "0.1.2") == norm(absent.stdout, "0.1.6") == norm(empty.stdout, "0.1.6") and old.stdout.count("\n---") == empty.stdout.count("\n---"),
                      f"{label}: with externalSecrets absent or [] the render equals 0.1.2 except the version in the labels and checksum/config")
                check(cm_text(old.stdout) == cm_text(empty.stdout), f"{label}: the ConfigMap is identical")
                check(not kind(docs_of(empty), "ExternalSecret"), f"{label}: no ExternalSecret rendered")
            ctl = subprocess.run(["helm", "template", "x", str(tmp / CHART), "-n", "krateo-system", "-f", str(root / FIXTURE)], capture_output=True, text=True)
            withes = render(root, {**fixture, "externalSecrets": [es_item]})
            check(norm(ctl.stdout, "0.1.2") != norm(withes.stdout, "0.1.5"), "CONTROL: the identity comparison fails once an item is set")

    print("== 6. scope.include and fields")
    sig = {"destinations": [dest(signals=["logs", "metrics", "traces", "audit"])]}

    def v6(**kw):
        return {**sig, **kw}
    ok6 = v6(scope={"include": [{"attribute": "team", "matches": "a.*"}, {"attribute": "needed"}]},
             fields={"logs": {"resourceAttributes": ["k8s.namespace.name"], "attributes": ["event.name"]},
                     "metrics": {"names": ["krateo\\..*", "up"], "attributes": ["status"]},
                     "traces": {"attributes": ["http.method"], "events": True, "links": True},
                     "audit": {"body": True}})
    r6 = render(root, ok6)
    check(r6.returncode == 0, "CONTROL: include and the four kinds render" + ("" if r6.returncode == 0 else f": {r6.stderr[-300:]}"))
    bad6 = [
        # the schema closes the objects and types the keys; the render checks what the schema cannot (below)
        ("fields: an unknown kind", v6(fields={"nope": {}}), "additional properties 'nope' not allowed"),
        ("fields: a kind no destination lists", {"destinations": [dest(signals=["logs"])], "fields": {"traces": {"events": True}}}, "no destination lists the signal traces"),
        ("fields: an unknown key of a kind", v6(fields={"logs": {"events": True}}), "additional properties 'events' not allowed"),
        ("fields: a list that is not a list", v6(fields={"logs": {"attributes": "x"}}), "want array"),
        ("fields: an empty name in a list", v6(fields={"logs": {"attributes": [""]}}), "not a non-empty string"),
        ("fields: a name twice", v6(fields={"traces": {"resourceAttributes": ["a", "a"]}}), "lists \"a\" twice"),
        ("fields: a flag that is not a bool", v6(fields={"logs": {"body": "yes please"}}), "want boolean"),
        ("fields: metrics without names", v6(fields={"metrics": {"attributes": ["a"]}}), "fields.metrics.names is required"),
        ("fields: a metric name pattern RE2 cannot parse", v6(fields={"metrics": {"names": ["("]}}), "error parsing regexp"),
        ("include: an entry without attribute", v6(scope={"include": [{"matches": "x"}]}), None),
        ("include: a pattern RE2 cannot parse", v6(scope={"include": [{"attribute": "a", "matches": "("}]}), "error parsing regexp"),
        ("include: an empty pattern", v6(scope={"include": [{"attribute": "a", "matches": ""}]}), "must be a non-empty full-match RE2 pattern"),
        ("include: signals with an unknown kind", v6(scope={"include": [{"attribute": "a", "signals": ["audit"]}]}), None),
        ("include: signals empty", v6(scope={"include": [{"attribute": "a", "signals": []}]}), "non-empty list"),
        ("include: signals not a list", v6(scope={"include": [{"attribute": "a", "signals": "metrics"}]}), None),
        ("include: a kind listed twice", v6(scope={"include": [{"attribute": "a", "signals": ["logs", "logs"]}]}), "twice"),
    ]
    for what, vals, needle in bad6:
        r = render(root, vals)
        check(r.returncode != 0 and (needle is None or needle in r.stderr), f"{what}: the render fails" + (f", saying `{needle}`" if needle else "") + ("" if r.returncode != 0 else " (IT RENDERED)"))
    check(render(root, v6(scope={"include": [{"attribute": "a"}]}, fields={"logs": {}})).returncode == 0,
          "CONTROL: an include entry with no pattern, and a listed kind with nothing allowed, render")

    check(render(root, v6(scope={"include": [{"attribute": "a", "signals": ["metrics"]}, {"attribute": "b", "signals": ["logs", "traces"]}]})).returncode == 0,
          "CONTROL: include entries with signals render")
    rs6 = render(root, v6(scope={"include": [{"attribute": "a", "matches": "m", "signals": ["metrics"]}, {"attribute": "b"}]}))
    cs = relay(docs_of(rs6))["processors"]["filter/scope"]
    logs_c = [c for c in cs["logs"]["log_record"] if "error_full" not in c]   # logs also carry the built-in condition, once and last
    check(len(cs["logs"]["log_record"]) == len(logs_c) + 1 and "error_full" in cs["logs"]["log_record"][-1]
          and len(cs["metrics"]["metric"]) == len(logs_c) + 1 == len(cs["traces"]["span"]) + 1
          and cs["metrics"]["metric"][-2].startswith('resource.attributes["a"] == nil') and logs_c[-1] == 'resource.attributes["b"] == nil',
          "include: an entry with signals: [metrics] is a condition of the metrics section only, an entry without signals is in all three")
    cfg = relay(docs_of(r6))
    procs, pipes = cfg["processors"], cfg["service"]["pipelines"]
    conds = [c for c in procs["filter/scope"]["logs"]["log_record"] if "error_full" not in c]  # the built-in error_full condition is the last one, checked above
    check(conds[-2:] == ['resource.attributes["team"] == nil or not IsMatch(String(resource.attributes["team"]), "^(?:a.*)$")',
                         'resource.attributes["needed"] == nil'],
          "include: one drop condition per entry, last, a missing attribute drops, no pattern = presence")
    check(conds[0] == 'resource.attributes["krateo.identity.unverified"] != nil', "include: the unverified-sender rule is still first")
    check(procs["filter/scope"]["logs"]["log_record"][:-1] == conds and procs["filter/scope"]["logs"]["log_record"][-1:] != conds[-1:] and list(procs["filter/scope"]["logs"]) == ["log_record"] and procs["filter/scope"]["metrics"]["metric"] == conds == procs["filter/scope"]["traces"]["span"],
          "include: the same conditions on logs, metrics and traces")
    for pl, kindname in (("logs", "logs"), ("logs/audit", "audit")):
        check(pipes[pl]["processors"] == ["memory_limiter", "filter/scope", f"transform/fields-{kindname}", "batch"], f"{pl}: scope first, then the fields, then batch")
    check(pipes["metrics"]["processors"] == ["memory_limiter", "filter/scope", "filter/names-metrics", "filter/fields-exemplars", "transform/fields-metrics", "batch"],
          "metrics: scope, the name allow list, the exemplar filter, the fields, then batch")
    check(pipes["traces"]["processors"] == ["memory_limiter", "filter/scope", "transform/fields-traces", "batch"],
          "traces with links: true: scope, the fields, then batch (no link filter)")
    check(procs["filter/names-metrics"]["metrics"]["metric"] == ['not IsMatch(metric.name, "^(?:(?:krateo\\\\..*)|(?:up))$")'], "metrics: a metric leaves only if its name fully matches a listed pattern")

    def stmts(name, key):
        return {g["context"]: g["statements"] for g in procs[name][key]}
    lg = stmts("transform/fields-logs", "log_statements")
    check(lg["resource"] == ['keep_keys(resource.attributes, ["k8s.namespace.name"])'] and lg["log"][0] == 'keep_keys(log.attributes, ["event.name"])',
          "logs: only the listed resource attributes and attributes are kept")
    check('set(log.body, "")' in lg["log"] and 'set(log.severity_text, "")' in lg["log"] and 'set(log.event_name, "")' in lg["log"], "logs: body, severity text and event name are removed unless allowed")
    check(set(lg["scope"]) == {'delete_matching_keys(scope.attributes, ".*")', 'set(scope.name, "")', 'set(scope.version, "")'}, "logs: scope attributes, name and version are removed unless allowed")
    au = stmts("transform/fields-audit", "log_statements")
    check('set(log.body, "")' not in au["log"] and au["resource"] == ['delete_matching_keys(resource.attributes, ".*")'], "audit: body: true keeps the text; no resource attribute listed removes them all")
    tr = stmts("transform/fields-traces", "trace_statements")
    check(tr["span"] == ['keep_keys(span.attributes, ["http.method"])', 'set(span.name, "")', 'set(span.status.message, "")', 'set(span.trace_state, "")'],
          "traces: name, status message and trace state go; links: true and events: true add no statement to the span")
    check(tr["spanevent"] == ['keep_keys(spanevent.attributes, ["http.method"])'], "traces: an allowed event keeps only the listed attributes")
    nolinks = relay(docs_of(render(root, v6(fields={"traces": {"attributes": ["a"]}}))))
    check(nolinks["service"]["pipelines"]["traces"]["processors"] == ["memory_limiter", "filter/scope", "filter/fields-links", "transform/fields-traces", "batch"]
          and nolinks["processors"]["filter/fields-links"]["traces"]["span"] == ["Len(span.links) > 0"],
          "traces: with links not allowed a span that carries links does not leave (a processor cannot remove a link)")
    nt = {g["context"]: g["statements"] for g in nolinks["processors"]["transform/fields-traces"]["trace_statements"]}
    check(nt["spanevent"] == ['delete_matching_keys(spanevent.attributes, ".*")', 'set(spanevent.name, "")'],
          "traces: with events not allowed an event is emptied (name and attributes), not deleted: a processor cannot delete one")
    mt = stmts("transform/fields-metrics", "metric_statements")
    check(mt["metric"][:2] == ['set(metric.description, "")', 'set(metric.unit, "")'] and mt["datapoint"] == ['keep_keys(datapoint.attributes, ["status"])'],
          "metrics: description and unit removed; only the listed data point attributes kept")
    check(procs["filter/fields-exemplars"]["metrics"]["datapoint"] == ["metric.type != METRIC_DATA_TYPE_SUMMARY and Len(datapoint.exemplars) > 0"],
          "metrics: a data point that carries an exemplar does not leave unless exemplars: true (a processor cannot remove an exemplar)")
    allow = v6(fields={"traces": {"spanName": True, "statusMessage": True, "metadata": True, "links": True, "events": True, "scope": True},
                       "metrics": {"names": ["a"], "metadata": True, "exemplars": True}, "logs": {"body": True, "metadata": True, "scope": True}})
    pa = relay(docs_of(render(root, allow)))["processors"]
    ts = {g["context"]: g["statements"] for g in pa["transform/fields-traces"]["trace_statements"]}
    check(ts["span"] == ['delete_matching_keys(span.attributes, ".*")'] and ts["scope"] == ['delete_matching_keys(scope.attributes, ".*")']
          and "filter/fields-links" not in pa and "filter/fields-exemplars" not in pa,
          "every flag true leaves only the removal of attributes; scope attributes are always removed; no link or exemplar filter")
    check(not any(g["context"] == "metric" for g in pa["transform/fields-metrics"]["metric_statements"]) and
          {g["context"]: g["statements"] for g in pa["transform/fields-logs"]["log_statements"]}["log"] == ['delete_matching_keys(log.attributes, ".*")'],
          "metrics and logs: metadata/body/scope true remove nothing of those")
    only = relay(docs_of(render(root, v6(fields={"logs": {"body": True}}))))
    check([k for k in only["processors"] if k.startswith(("transform/", "filter/names"))] == ["transform/fields-logs"]
          and only["service"]["pipelines"]["traces"]["processors"] == ["memory_limiter", "filter/scope", "batch"]
          and only["service"]["pipelines"]["metrics"]["processors"] == ["memory_limiter", "filter/scope", "batch"],
          "a kind that is not listed has no processor and keeps its chain")
    q = relay(docs_of(render(root, v6(fields={"logs": {"attributes": ['a"b\\c']}}))))["processors"]["transform/fields-logs"]["log_statements"][2]["statements"][0]
    check(q == 'keep_keys(log.attributes, ["a\\"b\\\\c"])', "a quote and a backslash in an attribute name are escaped in the statement")

    print("   byte-identity with the keys unset")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        arch = subprocess.run(f"git -C {root} archive {BASELINE_FIELDS} charts/otel-collector-export | tar -x -C {tmp}", shell=True, capture_output=True, text=True)
        if arch.returncode != 0:
            check(False, f"the baseline chart at {BASELINE_FIELDS} is available (git history needed: fetch-depth 0): {arch.stderr.strip()[-200:]}")
        else:
            as_known(tmp / CHART)

            def norm6(text, old):
                text = re.sub(r"otel-collector-export-\d+\.\d+\.\d+", "otel-collector-export-VERSION", without_app_version(text))
                return "\n".join(l for l in without_error_full(text).splitlines() if "checksum/config" not in l)
            for label, vals in (("destinations only", {"destinations": [dest(), grpc(signals=["audit"])]}), ("the CI fixture", fixture),
                                ("scope and egress", {**base, "scope": {"namespaces": ["a-.*"], "exclude": [{"attribute": "x"}], "unscoped": False},
                                                      "networkPolicy": {"egress": [{"cidr": "203.0.113.0/24", "ports": [443]}]}})):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                    yaml.safe_dump(vals, f)
                try:
                    old = subprocess.run(["helm", "template", "x", str(tmp / CHART), "-n", "krateo-system", "-f", f.name], capture_output=True, text=True)
                    absent = render(root, vals)
                    empty = render(root, {**vals, "fields": {}, "scope": {**vals.get("scope", {}), "include": []}})
                finally:
                    pathlib.Path(f.name).unlink()
                check(old.returncode == 0 and absent.returncode == 0 and empty.returncode == 0, f"{label}: baseline, absent and empty render")
                check(norm6(old.stdout, "0.1.3") == norm6(absent.stdout, "0.1.5") == norm6(empty.stdout, "0.1.5"),
                      f"{label}: with fields and scope.include absent or empty the render equals 0.1.3 except the version in the labels and checksum/config")
            ctl = subprocess.run(["helm", "template", "x", str(tmp / CHART), "-n", "krateo-system", "-f", str(root / FIXTURE)], capture_output=True, text=True)
            lst = render(root, {**fixture, "fields": {"logs": {"body": True}}})
            check(norm6(ctl.stdout, "0.1.3") != norm6(lst.stdout, "0.1.5"), "CONTROL: the identity comparison fails once a kind is listed")

    print("== 6b. an older chart REFUSES scope.include[].signals (it must not ignore it and export more than intended)")
    with tempfile.TemporaryDirectory() as tmp6b:
        arch = subprocess.run(f"git -C {root} archive {BASELINE_NO_SIGNALS} charts/otel-collector-export | tar -x -C {tmp6b}", shell=True, capture_output=True, text=True)
        if arch.returncode != 0:
            check(False, f"the chart at {BASELINE_NO_SIGNALS} is available (git history needed: fetch-depth 0): {arch.stderr.strip()[-200:]}")
        else:
            vals6b = {"destinations": [dest()], "scope": {"include": [{"attribute": "service.name", "matches": "a", "signals": ["metrics"]}]}}
            ctl6b = {"destinations": [dest()], "scope": {"include": [{"attribute": "service.name", "matches": "a"}]}}
            outs = []
            for v in (ctl6b, vals6b):
                with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
                    yaml.safe_dump(v, f)
                outs.append(subprocess.run(["helm", "template", "x", str(pathlib.Path(tmp6b) / CHART), "-n", "krateo-system", "-f", f.name], capture_output=True, text=True))
            check(outs[0].returncode == 0, f"CONTROL: the chart at {BASELINE_NO_SIGNALS} renders scope.include without signals")
            check(outs[1].returncode != 0 and "signals" in outs[1].stderr and "not allowed" in outs[1].stderr,
                  f"the chart at {BASELINE_NO_SIGNALS} refuses scope.include[].signals with the schema's own message" + ("" if outs[1].returncode != 0 else " (IT RENDERED)"))

    print("== 7. separateUnverifiedFilter")
    off7 = relay(docs_of(render(root, {"destinations": [dest(signals=["logs", "metrics", "traces", "audit"])]})))
    check("filter/unverified" not in off7["processors"] and all("filter/unverified" not in p["processors"] for p in off7["service"]["pipelines"].values()),
          "separateUnverifiedFilter off (default): no filter/unverified processor, in no pipeline")
    on7r = render(root, {"destinations": [dest(signals=["logs", "metrics", "traces", "audit"])], "separateUnverifiedFilter": True})
    check(on7r.returncode == 0, "CONTROL: separateUnverifiedFilter true renders" + ("" if on7r.returncode == 0 else f": {on7r.stderr[-300:]}"))
    on7 = relay(docs_of(on7r))
    UNV7 = 'resource.attributes["krateo.identity.unverified"] != nil'
    fu = on7["processors"]["filter/unverified"]
    check(fu["logs"]["log_record"] == [UNV7] and fu["metrics"]["metric"] == [UNV7] and fu["traces"]["span"] == [UNV7],
          "filter/unverified holds exactly the marker rule, for logs, metrics and traces")
    check(all(p["processors"][:2] == ["memory_limiter", "filter/unverified"] and p["processors"][2] == "filter/scope" for p in on7["service"]["pipelines"].values())
          and len(on7["service"]["pipelines"]) == 4, "every pipeline, audit included, runs memory_limiter, filter/unverified, filter/scope in that order")
    check(on7["processors"]["filter/scope"]["logs"]["log_record"][0] == UNV7, "the rule stays first inside filter/scope too (nothing is weakened)")
    on7f = relay(docs_of(render(root, {"destinations": [dest(signals=["logs", "metrics", "traces", "audit"])], "separateUnverifiedFilter": True,
                                        "fields": {"logs": {"body": True}}})))
    check(on7f["service"]["pipelines"]["logs"]["processors"] == ["memory_limiter", "filter/unverified", "filter/scope", "transform/fields-logs", "batch"],
          "with a field list the order is marker count, scope, fields, batch")
    check(render(root, {"destinations": [dest()], "separateUnverifiedFilter": "yes"}).returncode != 0, "separateUnverifiedFilter must be a boolean (the schema refuses a string)")

    print("== 8. a signal no destination lists is accepted and discarded: a pipeline of its own that ends in nop")
    for unlisted in ("logs", "metrics", "traces"):
        listed8 = [x for x in ("logs", "metrics", "traces") if x != unlisted]
        r8 = render(root, {"destinations": [dest(signals=listed8)], "separateUnverifiedFilter": True,
                           "scope": {"include": [{"attribute": "service.name", "matches": "a"}]}, "fields": {listed8[0]: {"resourceAttributes": ["service.name"], **({"names": ["k8s\\.pod\\..*"]} if listed8[0] == "metrics" else {})}}})
        check(r8.returncode == 0, f"CONTROL: a destination that lists {listed8} (not {unlisted}) renders, with a filter, an include and a field list" + ("" if r8.returncode == 0 else f": {r8.stderr[-300:]}"))
        c8 = relay(docs_of(r8))
        pp8 = c8["service"]["pipelines"]
        dest_ex = {k for k in c8["exporters"] if k != "nop"}
        check(pp8[unlisted]["exporters"] == ["nop"] and pp8[unlisted]["receivers"] == ["otlp"],
              f"{unlisted} (unlisted): receiver otlp, exporter nop only")
        check(not (set(pp8[unlisted]["exporters"]) & dest_ex), f"{unlisted} (unlisted): no pipeline of it holds a destination's exporter")
        check(pp8[unlisted]["processors"] == ["memory_limiter"], f"{unlisted} (unlisted): no filter or transform, so it hangs on no pattern (processors {pp8[unlisted]['processors']})")
        check(all(pp8[x]["exporters"] == [i for i in c8["exporters"] if i != "nop"] and "nop" not in pp8[x]["exporters"] for x in listed8),
              f"the listed signals {listed8} keep their destination exporter and have no nop")
        check(all(not (set(p["exporters"]) & dest_ex) for n, p in pp8.items() if "nop" in p["exporters"]), "no pipeline that ends in nop also holds a destination exporter (for any signal)")
    all3 = relay(docs_of(render(root, {"destinations": [dest(signals=["logs", "metrics", "traces"])]})))
    check("nop" not in all3["exporters"] and all("nop" not in p["exporters"] for p in all3["service"]["pipelines"].values()),
          "all three signals listed: no nop exporter, in no pipeline (the render is what it was)")
    two = relay(docs_of(render(root, {"destinations": [dest(name="a", signals=["logs"]), dest(name="b", signals=["metrics", "traces"])]})))
    check(all("nop" not in p["exporters"] for p in two["service"]["pipelines"].values()), "two destinations that together list all three: no nop")

    print("== 7. delivery.queueStorage")
    queue_on = {"delivery": {"queueStorage": {"enabled": True}}}
    with tempfile.TemporaryDirectory() as tmp7:
        arch = subprocess.run(f"git -C {root} archive {BASELINE_QUEUE} charts/otel-collector-export | tar -x -C {tmp7}", shell=True, capture_output=True, text=True)
        check(arch.returncode == 0, f"the chart at {BASELINE_QUEUE} is available (git history needed: fetch-depth 0)" + arch.stderr.strip()[-200:])
        as_known(pathlib.Path(tmp7) / CHART)

        def plain(text):
            text = re.sub(r"helm\.sh/chart: otel-collector-export-\d+\.\d+\.\d+", "helm.sh/chart: VERSION", text)
            return re.sub(r"checksum/config: \"[0-9a-f]{64}\"", "checksum/config: SUM", text)
        for label, vals in (("destinations only", {"destinations": [dest(), grpc(signals=["audit"])]}), ("the CI fixture", fixture),
                            ("three replicas, scope, fields", {**fixture, "replicaCount": 3, "scope": {"namespaces": ["a-.*"]}, "fields": {"logs": {"body": True}}})):
            old = render(pathlib.Path(tmp7), vals)
            new = render(root, vals)
            check(old.returncode == 0 and new.returncode == 0, f"{label}: the baseline and this chart render")
            check(plain(old.stdout) == plain(new.stdout), f"{label}: with the option off the render is byte-identical except the version, checksum/config and the memory limiter's interval")
        check(relay(docs_of(render(root, fixture)))["processors"]["memory_limiter"] == {"check_interval": "1s", "limit_percentage": 80, "spike_limit_percentage": 35},
              "the memory limiter looks every second")
        check(plain(render(pathlib.Path(tmp7), fixture).stdout) != plain(render(root, {**fixture, **queue_on}).stdout), "CONTROL: the comparison fails with the option on")

    r7 = render(root, {**fixture, "replicaCount": 2, **queue_on})
    check(r7.returncode == 0, "the option renders with two replicas" + ("" if r7.returncode == 0 else f": {r7.stderr[-300:]}"))
    docs7 = docs_of(r7)
    check(len(kind(docs7, "StatefulSet")) == 1 and not kind(docs7, "Deployment"), "a StatefulSet, and no Deployment")
    ss = kind(docs7, "StatefulSet")[0]["spec"]
    pod7 = ss["template"]["spec"]
    check(ss["replicas"] == 2 and ss["volumeClaimTemplates"][0]["metadata"]["name"] == "queue"
          and ss["volumeClaimTemplates"][0]["spec"] == {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "4Gi"}}},
          "one volume per replica, 4Gi, of the cluster's default class")
    head = [s for s in kind(docs7, "Service") if s["metadata"]["name"] == ss["serviceName"]]
    check(len(head) == 1 and head[0]["spec"]["clusterIP"] == "None" and len(kind(docs7, "Service")) == 2, "its headless Service is rendered beside the senders' one")
    check(pod7["securityContext"]["fsGroupChangePolicy"] == "OnRootMismatch" and pod7["securityContext"]["fsGroup"] == 10001, "fsGroup 10001, set on the volume once")
    init7, main7 = pod7["initContainers"][0], pod7["containers"][0]
    check(init7["securityContext"] == main7["securityContext"] and main7["securityContext"]["readOnlyRootFilesystem"] is True, "the file check runs as restricted as the collector")
    check(all({"name": "queue", "mountPath": "/var/lib/otelcol"} in c["volumeMounts"] for c in (init7, main7)), "both mount the volume")
    cm7 = kind(docs7, "ConfigMap")[0]["data"]
    check(init7["command"][-2:] == ["/var/lib/otelcol/queue", str(6 * 67108864)], "it waits while less than queueBytes for each of the 6 queue files is free on the volume")
    check(cm7["queue-file-check.py"].strip() == (root / CHART / "files/queue-file-check.py").read_text().strip(), "the script in the ConfigMap is the chart's file")
    rl7 = relay(docs7)
    fs7 = rl7["extensions"]["file_storage"]
    q7 = [e["sending_queue"] for n, e in rl7["exporters"].items() if n != "nop"]
    check(len(q7) == 2 and all(q["storage"] == "file_storage" and q["sizer"] == "bytes" and q["queue_size"] == 67108864 and q["block_on_overflow"] is False for q in q7),
          "every exporter's queue is in a file, limited in bytes, and drops instead of blocking")
    check(rl7["service"]["extensions"] == ["health_check", "file_storage"] and fs7["max_size"] == 3 * 67108864 and fs7["recreate"] is True and fs7["fsync"] is True
          and fs7["compaction"]["rebound_needed_threshold_mib"] * 1048576 < fs7["max_size"], "the storage extension runs; a file may grow to three times its queue")
    check(all(p["processors"][0] == "memory_limiter" and "filter/scope" in p["processors"] for p in rl7["service"]["pipelines"].values() if p["exporters"] != ["nop"]),
          "every pipeline filters before its exporters, so before the queue")
    own = render(root, {**fixture, "delivery": {"queueStorage": {"enabled": True, "storageClassName": "fast", "fsync": False}}})
    check(kind(docs_of(own), "StatefulSet")[0]["spec"]["volumeClaimTemplates"][0]["spec"]["storageClassName"] == "fast"
          and relay(docs_of(own))["extensions"]["file_storage"]["fsync"] is False, "storageClassName and fsync are taken over")

    # the fixture has 6 queue files (2 destinations x 3 kinds; audit shares the logs' file): 6 x 9 x queueBytes
    def sized(size, qb):
        return render(root, {**fixture, "delivery": {"queueStorage": {"enabled": True, "size": size, "queueBytes": qb}}})
    for label, size, qb, want in (("a volume one Mi too small", "431Mi", 8388608, "is too small: 6 queue files"), ("a queue below 4 MiB", "4Gi", 1048576, "at least 4194304"),
                                  ("a size without a unit", "4000000000", 8388608, "whole number of Mi, Gi or Ti"), ("a fraction", "1.5Gi", 8388608, "whole number of Mi, Gi or Ti"),
                                  ("a decimal unit", "4G", 8388608, "whole number of Mi, Gi or Ti")):
        b7 = sized(size, qb)
        check(b7.returncode != 0 and want in b7.stderr, f"refused: {label}" + ("" if want in b7.stderr else f" (got: {b7.stderr[-200:]})"))
    for size, qb in (("432Mi", 8388608), ("4Gi", 4194304)):
        c7 = sized(size, qb)
        check(c7.returncode == 0, f"CONTROL: {size} with queueBytes {qb} renders" + ("" if c7.returncode == 0 else f": {c7.stderr[-200:]}"))

    print("== 8. selfTelemetry")
    st8 = {"selfTelemetry": {"endpoint": "node-local.krateo-system.svc:4317"}}
    none8 = render(root, {**fixture, "selfTelemetry": {"enabled": False, **st8["selfTelemetry"]}})
    check(none8.returncode == 0 and none8.stdout == render(root, fixture).stdout, "no endpoint, or enabled false: nothing is rendered for it")
    r8 = render(root, {**fixture, **st8})
    check(r8.returncode == 0, "an endpoint renders" + ("" if r8.returncode == 0 else f": {r8.stderr[-300:]}"))
    docs8 = docs_of(r8)
    rl8 = relay(docs8)
    dest8 = {n for n in rl8["exporters"] if n not in ("nop", "otlp_grpc/own.telemetry")}
    own8 = rl8["service"]["pipelines"]["metrics/self"]
    check(own8 == {"receivers": ["otlp/self"], "processors": ["filter/self", "transform/self", "batch/self"], "exporters": ["otlp_grpc/own.telemetry"]},
          "the counters have a pipeline of their own, to the named collector and to no destination")
    check(dest8 and all("otlp_grpc/own.telemetry" not in p["exporters"] and "otlp/self" not in p["receivers"] for n, p in rl8["service"]["pipelines"].items() if n != "metrics/self"),
          "no other pipeline reads or sends them")
    check(rl8["receivers"]["otlp/self"]["protocols"] == {"grpc": {"endpoint": "127.0.0.1:4327"}}, "their receiver listens on the loopback only")
    check(any("krateo_export_records_lost" in c for c in rl8["processors"]["filter/scope"]["metrics"]["metric"]), "a copy of them that comes back does not leave")
    check(rl8["processors"]["transform/self"]["metric_statements"][0]["statements"][-1] == 'keep_keys(attributes, ["reason", "signal", "exporter", "receiver", "transport", "error.type", "error.permanent"])',
          "only named labels are kept: the collector's own server.address, server.port and url.path are not")
    tm8 = rl8["service"]["telemetry"]["metrics"]
    check('attributes["error.type"] == "Shutdown"' in rl8["processors"]["filter/self"]["metrics"]["datapoint"] and tm8["level"] == "detailed",
          "a send that the collector's own stop interrupts is left out, and the level is the one that sets error.type")
    check(len(tm8["views"]) == 9 and all(v["stream"] == {"aggregation": {"drop": {}}} for v in tm8["views"]) and not any("send_failed" in str(v) for v in tm8["views"]),
          "the views drop what the normal level does not have, and none touches the counters of failed sends")
    check(set(relay(docs_of(render(root, fixture)))["service"]["telemetry"]["metrics"]) == {"readers"}, "without selfTelemetry no level and no views are set")
    disk8 = relay(docs_of(render(root, {**fixture, **st8, **queue_on})))
    check("storage" not in disk8["exporters"]["otlp_grpc/own.telemetry"]["sending_queue"], "queue on disk: the counters' own queue is not on the disk")
    egress8 = kind(docs8, "NetworkPolicy")[0]["spec"]["egress"][-1]
    check(egress8 == {"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "opentelemetry-collector"}}}], "ports": [{"protocol": "TCP", "port": 4317}]},
          "the NetworkPolicy lets them out to the node collector's pods, on that port")
    peers8 = [{"namespaceSelector": {}, "podSelector": {"matchLabels": {"a": "b"}}}]
    own_peers = render(root, {**fixture, "selfTelemetry": {**st8["selfTelemetry"], "peers": peers8}})
    check(kind(docs_of(own_peers), "NetworkPolicy")[0]["spec"]["egress"][-1]["to"] == peers8, "selfTelemetry.peers replaces them")
    for bad8 in ("http://node-local:4317", "node-local"):
        b8 = render(root, {**fixture, "selfTelemetry": {"endpoint": bad8}})
        check(b8.returncode != 0 and "must be host:port" in b8.stderr, f"refused: the endpoint {bad8}")

    print("== 9. the memory limits")

    def gomem(values):
        c9 = (kind(docs_of(render(root, values)), "Deployment") + kind(docs_of(render(root, values)), "StatefulSet"))[0]["spec"]["template"]["spec"]["containers"][0]
        return [e["value"] for e in c9["env"] if e["name"] == "GOMEMLIMIT"]
    for limits, want in ((None, ["409MiB"]), ({"memory": "1Gi"}, ["819MiB"]), ({"memory": "1536Mi"}, ["1228MiB"]), ({"memory": "1G"}, []), ({"memory": None}, [])):
        got9 = gomem({**fixture, **({"resources": {"limits": limits}} if limits else {})})
        check(got9 == want, f"GOMEMLIMIT with limits {limits or 'by default'}: {got9}")
    check(gomem({**fixture, **queue_on}) == ["409MiB"], "GOMEMLIMIT is set with the queue on disk too")
    mem9 = relay(docs_of(render(root, {**fixture, **st8})))
    mib = 1048576
    rx9 = {n: r["protocols"]["grpc"].get("max_recv_msg_size_mib") for n, r in mem9["receivers"].items() if n != "otlp/self"}
    check(rx9 == {"otlp": 4, "otlp/audit": 4}, f"one incoming request may have 4 MiB, on both ports ({rx9})")
    out9 = {n: e["sending_queue"] for n, e in mem9["exporters"].items() if n not in ("nop", "otlp_grpc/own.telemetry")}
    check(len(out9) == 2 and all(q["batch"] == {"sizer": "bytes", "min_size": 0, "max_size": 4 * mib} for q in out9.values()), "every destination gets requests of at most 4 MiB, and nothing waits for more")
    check(all(q["batch"]["max_size"] >= max(rx9.values()) * mib for q in out9.values()), "a record that can come in fits into a request that goes out")
    check(all("batch" not in e["sending_queue"] for e in disk8["exporters"].values() if "sending_queue" in e), "with the queue on disk the exporters' queues are as they were")
    lim9 = mem9["processors"]["memory_limiter"]
    soft9 = 512 * (lim9["limit_percentage"] - lim9["spike_limit_percentage"]) // 100
    copies9 = 3 * max(q["num_consumers"] for q in out9.values()) * 2 * 4
    data9 = soft9 + 9 + copies9 + 10 * 2 * 4
    check((soft9, copies9, data9) == (230, 96, 415) and data9 + 40 < 512, f"calculated for 512Mi and one destination: {soft9} + 9 + {copies9} + 80 = {data9} MiB of data, with the process itself {data9 + 40}")
    page9 = (root / "docs/export.md").read_text()
    check(all(f"| {w} |" in page9 for w in (soft9, copies9, f"**{data9}**", f"**{data9 + 40}**")), "docs/export.md has these numbers")

    print(f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
