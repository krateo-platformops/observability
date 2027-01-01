#!/usr/bin/env python3
"""Render-gate for krateo-sse-proxy's feature knobs.

The repo's canonical lint runs `helm template smoke <dir>` with DEFAULT values. That
proves the chart renders; it says nothing about a knob, because the OTel knobs here are
default-off, so their branches are unrendered in the only case lint exercises (scoping has been
default-on since 0.1.31, and case A pins that).
A gate that cannot see the field you changed is not a gate.

This renders the REAL chart under explicit value sets and asserts, per case, the WHOLE env
key set rather than only the key under test — a test that asserts "my new var is present"
passes just as happily when the four vars beside it have vanished.

Run: python3 hack/check-sse-proxy-render.py [repo-root]
Exit 0 = every case as specified, 1 = at least one case wrong.
"""

import json
import pathlib
import subprocess
import sys
import tempfile

CHART = "charts/krateo-sse-proxy"
NS = "krateo-system"

# The env vars the chart always sets. Every case below states its full expected
# key set, so a regression that DROPS one of these fails too.
BASE = {
    "CLICKHOUSE_URL",
    "CLICKHOUSE_USER",
    "CLICKHOUSE_PASSWORD",
    "LISTEN_ADDR",
    "URL_AUTHN",
    "TOKEN_AUDIENCE",
    "GOMEMLIMIT",  # 80% of resources.limits.memory (case N)
}
# The endpoint default is now the pod's OWN node via a projected HOST_IP, not the collector
# Service's DNS name. The Service is headless, so its name resolved to every collector pod and
# was never node-local despite the comment that claimed it was (measured on a production cluster: a pod
# resolved all four collector IPs). Case B therefore also asserts the HOST_IP env EXISTS and is
# projected from status.hostIP — without that, "$(HOST_IP)" is an unexpanded literal and the
# exporter would dial a hostname that does not resolve.
# Scoping is ON by default (0.1.31): RBAC_SCOPING_ENABLED, and /audit's own permission as three
# AUDIT_SCOPING_* vars. Every case that does not turn scoping off expects them on top of BASE.
SCOPING = {"RBAC_SCOPING_ENABLED", "AUDIT_SCOPING_VERB", "AUDIT_SCOPING_RESOURCE",
           "AUDIT_SCOPING_APIGROUP"}
AUDIT_DEFAULT = {"AUDIT_SCOPING_VERB": "list", "AUDIT_SCOPING_RESOURCE": "auditrecords",
                 "AUDIT_SCOPING_APIGROUP": "audit.krateo.io"}
NULL_AUDIT = {"verb": None, "resource": None, "apiGroup": None}
NODE_LOCAL_OTLP = "http://$(HOST_IP):4318"


def render(root: pathlib.Path, values: dict, namespace: str = NS, release: str = "sse") -> list[dict]:
    """helm template the chart with `values`, returning the rendered objects."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        json.dump(values, fh)  # JSON is valid YAML; helm reads it as values
        vf = fh.name
    out = subprocess.run(
        ["helm", "template", release, str(root / CHART), "-n", namespace, "-f", vf],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip())
    import yaml
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def env_of(objs: list[dict]) -> dict[str, object]:
    """The Deployment container's env, as name -> value (or the valueFrom dict)."""
    for o in objs:
        if o.get("kind") == "Deployment":
            env = o["spec"]["template"]["spec"]["containers"][0].get("env", [])
            return {e["name"]: e.get("value", e.get("valueFrom")) for e in env}
    raise AssertionError("no Deployment rendered")


def _raw_env(objs: list[dict]) -> list[dict]:
    """The Deployment container's env as the RAW list, so valueFrom survives.

    env_of() flattens to name -> value|valueFrom, which loses the structure needed to assert
    that HOST_IP is projected from status.hostIP rather than set to a literal.
    """
    for o in objs:
        if o.get("kind") == "Deployment":
            return o["spec"]["template"]["spec"]["containers"][0].get("env", [])
    raise AssertionError("no Deployment rendered")


def kinds(objs: list[dict]) -> list[str]:
    return sorted(f"{o['kind']}/{o['metadata']['name']}" for o in objs)


def diff(got: set, want: set) -> str:
    """Both directions. A one-sided report reads as 'nothing wrong' on a MISSING key."""
    missing, extra = sorted(want - got), sorted(got - want)
    if not missing and not extra:
        return "exactly as specified"
    return f"missing={missing or 'none'} unexpected={extra or 'none'}"


def main() -> int:
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    failures: list[str] = []

    def check(case: str, cond: bool, detail: str) -> None:
        print(f"  {'ok  ' if cond else 'FAIL'} {case}: {detail}")
        if not cond:
            failures.append(f"{case}: {detail}")

    # ---- A. defaults: scoping on, OTel off, nothing else rendered ----
    objs = render(root, {})
    env = env_of(objs)
    check("A defaults", set(env) == BASE | SCOPING,
          f"env keys == the base vars + scoping ({diff(set(env), BASE | SCOPING)})")
    check("A defaults", env.get("RBAC_SCOPING_ENABLED") == "true", "RBAC_SCOPING_ENABLED == 'true'")
    got_audit = {k: env.get(k) for k in AUDIT_DEFAULT}
    check("A defaults", got_audit == AUDIT_DEFAULT,
          f"/audit has its own permission: list / auditrecords / audit.krateo.io ({got_audit})")
    check("A defaults", not any(k.startswith("RBAC_SCOPING_") and k != "RBAC_SCOPING_ENABLED" for k in env),
          "no RBAC_SCOPING_VERB/RESOURCE/APIGROUP/CACHE_TTL (the binary's events defaults govern)")
    check("A defaults", kinds([o for o in objs if o["kind"] in ("ClusterRole", "ClusterRoleBinding")])
          == ["ClusterRole/sse-krateo-sse-proxy-event-scoping",
              "ClusterRoleBinding/sse-krateo-sse-proxy-event-scoping"],
          "exactly the -event-scoping ClusterRole and ClusterRoleBinding")

    # ---- B. master gate on ----
    # Keep the rendered objects, not just the flattened env: asserting HOST_IP is PROJECTED
    # (valueFrom.fieldRef) rather than set to a literal needs the raw structure, and reusing the
    # previous case's `objs` is how the first version of this check failed — it was reading case
    # A's defaults render, where otel is off and HOST_IP legitimately does not exist.
    objs = render(root, {"otel": {"enabled": True}})
    env = env_of(objs)
    check("B otel.enabled", set(env) == BASE | SCOPING | {"OTEL_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT", "HOST_IP"},
          f"adds exactly OTEL_ENABLED + endpoint ({diff(set(env), BASE | SCOPING | {'OTEL_ENABLED', 'OTEL_EXPORTER_OTLP_ENDPOINT', 'HOST_IP'})})")
    check("B otel.enabled", env.get("OTEL_ENABLED") == "true", "OTEL_ENABLED == 'true'")
    check("B otel.enabled", env.get("OTEL_EXPORTER_OTLP_ENDPOINT") == NODE_LOCAL_OTLP,
          f"endpoint defaults to the pod's OWN node ({env.get('OTEL_EXPORTER_OTLP_ENDPOINT')})")
    hostip = next((e for e in _raw_env(objs) if e["name"] == "HOST_IP"), None)
    check("B otel.enabled",
          bool(hostip) and (hostip.get("valueFrom", {}).get("fieldRef", {}).get("fieldPath")
                            == "status.hostIP"),
          f"HOST_IP is projected from status.hostIP, so $(HOST_IP) expands ({hostip})")

    # ---- C. THE BLACK-HOLE GUARD: a per-signal flag on while the master is off ----
    # telemetry.go turns tracing ON here (the per-signal flag overrides the master), so the
    # endpoint MUST still be emitted. If it is not, the exporter falls back to
    # localhost:4318 and every span is lost silently.
    env = env_of(render(root, {"otel": {"enabled": False, "tracing": True}}))
    check("C tracing-without-master",
          set(env) == BASE | SCOPING | {"OTEL_TRACING_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT", "HOST_IP"},
          f"adds exactly OTEL_TRACING_ENABLED + endpoint ({diff(set(env), BASE | SCOPING | {'OTEL_TRACING_ENABLED', 'OTEL_EXPORTER_OTLP_ENDPOINT', 'HOST_IP'})})")
    check("C tracing-without-master", env.get("OTEL_EXPORTER_OTLP_ENDPOINT") == NODE_LOCAL_OTLP,
          "endpoint IS emitted even though the master gate is false")
    check("C tracing-without-master", "OTEL_ENABLED" not in env,
          "OTEL_ENABLED is NOT emitted (the master stays off; the binary's default governs)")

    # ---- D. per-signal flag diverging downward from an on master ----
    env = env_of(render(root, {"otel": {"enabled": True, "metrics": False}}))
    check("D metrics-off", set(env) == BASE | SCOPING | {"OTEL_ENABLED", "OTEL_METRICS_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT", "HOST_IP"},
          f"adds OTEL_ENABLED + OTEL_METRICS_ENABLED + endpoint ({diff(set(env), BASE | SCOPING | {'OTEL_ENABLED', 'OTEL_METRICS_ENABLED', 'OTEL_EXPORTER_OTLP_ENDPOINT', 'HOST_IP'})})")
    check("D metrics-off", env.get("OTEL_METRICS_ENABLED") == "false",
          "OTEL_METRICS_ENABLED == 'false' (explicit, so it overrides the master in-binary)")

    # ---- E. an explicit endpoint wins over the derived default ----
    env = env_of(render(root, {"otel": {"enabled": True, "endpoint": "http://gw.obs.svc:4318"}}))
    check("E endpoint-override", env.get("OTEL_EXPORTER_OTLP_ENDPOINT") == "http://gw.obs.svc:4318",
          "explicit endpoint is used verbatim")

    # ---- F. scoping flag carries its own grants (explicit true == the default) ----
    objs = render(root, {"rbacScoping": {"enabled": True}})
    env = env_of(objs)
    check("F scoping", set(env) == BASE | SCOPING,
          f"explicit enabled=true renders the same as the default ({diff(set(env), BASE | SCOPING)})")
    cr = [o for o in objs if o["kind"] == "ClusterRole"]
    crb = [o for o in objs if o["kind"] == "ClusterRoleBinding"]
    check("F scoping", len(cr) == 1 and len(crb) == 1,
          f"exactly one ClusterRole and one ClusterRoleBinding (got {len(cr)}/{len(crb)})")
    if cr and crb:
        rules = {(tuple(r["apiGroups"]), tuple(r["resources"]), tuple(r["verbs"])) for r in cr[0]["rules"]}
        want = {
            (("authorization.k8s.io",), ("subjectaccessreviews",), ("create",)),
            (("",), ("namespaces",), ("list",)),
        }
        check("F scoping", rules == want,
              f"grants are exactly SAR/create + namespaces/list (got {sorted(rules)})")
        # The engine already owns a ClusterRole named exactly `krateo-sse-proxy`.
        check("F scoping", cr[0]["metadata"]["name"] == "sse-krateo-sse-proxy-event-scoping",
              f"ClusterRole name is suffixed, not the bare fullname ({cr[0]['metadata']['name']})")
        subj = crb[0]["subjects"]
        check("F scoping",
              len(subj) == 1 and subj[0]["kind"] == "ServiceAccount"
              and subj[0]["name"] == "sse-krateo-sse-proxy" and subj[0]["namespace"] == NS,
              f"binding subject is this chart's SA in the release namespace ({subj})")
        check("F scoping", crb[0]["roleRef"]["name"] == cr[0]["metadata"]["name"],
              "roleRef points at the ClusterRole this chart created")

    # ---- G. every scoping override reaches the pod ----
    env = env_of(render(root, {"rbacScoping": {
        "enabled": True, "verb": "watch", "resource": "pods",
        "apiGroup": "apps", "cacheTTL": "5m"}}))
    check("G scoping-overrides",
          set(env) == BASE | SCOPING | {"RBAC_SCOPING_VERB", "RBAC_SCOPING_RESOURCE",
                                        "RBAC_SCOPING_APIGROUP", "RBAC_SCOPING_CACHE_TTL"},
          "all five RBAC_SCOPING vars present, plus the audit defaults "
          f"({diff(set(env), BASE | SCOPING | {'RBAC_SCOPING_VERB', 'RBAC_SCOPING_RESOURCE', 'RBAC_SCOPING_APIGROUP', 'RBAC_SCOPING_CACHE_TTL'})})")
    check("G scoping-overrides",
          (env.get("RBAC_SCOPING_VERB"), env.get("RBAC_SCOPING_RESOURCE"),
           env.get("RBAC_SCOPING_APIGROUP"), env.get("RBAC_SCOPING_CACHE_TTL"))
          == ("watch", "pods", "apps", "5m"),
          "each override is passed through verbatim")

    # ---- H. a non-default namespace follows through ----
    objs = render(root, {"otel": {"enabled": True}, "rbacScoping": {"enabled": True}}, namespace="krateo")
    env = env_of(objs)
    check("H other-namespace",
          env.get("OTEL_EXPORTER_OTLP_ENDPOINT") == NODE_LOCAL_OTLP,
          "the derived endpoint is namespace-INDEPENDENT now: $(HOST_IP) is the pod's node, so "
          "the old 'needs an override in a non-default namespace' caveat is gone entirely")
    crb = [o for o in objs if o["kind"] == "ClusterRoleBinding"][0]
    check("H other-namespace", crb["subjects"][0]["namespace"] == "krateo",
          "the binding subject tracks .Release.Namespace")

    # ---- J. scoping off: no grants, no scoping env, no audit env ----
    objs = render(root, {"rbacScoping": {"enabled": False}})
    env = env_of(objs)
    check("J scoping-off", set(env) == BASE,
          f"env keys == the base vars: no RBAC_SCOPING_*, no AUDIT_SCOPING_* ({diff(set(env), BASE)})")
    check("J scoping-off", not [o for o in objs if o["kind"] in ("ClusterRole", "ClusterRoleBinding")],
          "no ClusterRole or ClusterRoleBinding rendered")

    # ---- K. auditScoping all null: /audit shares the events permission ----
    objs = render(root, {"auditScoping": NULL_AUDIT})
    env = env_of(objs)
    check("K audit-null", set(env) == BASE | {"RBAC_SCOPING_ENABLED"},
          f"RBAC_SCOPING_ENABLED only, no AUDIT_SCOPING_* ({diff(set(env), BASE | {'RBAC_SCOPING_ENABLED'})})")
    check("K audit-null", len([o for o in objs if o["kind"] == "ClusterRole"]) == 1,
          "the scoping ClusterRole is still rendered")
    # One key null, two set: only the set ones render (the binary inherits the nulled part from
    # rbacScoping). Pinned so the comment in values.yaml about partial nulls stays true.
    env = env_of(render(root, {"auditScoping": {"resource": None}}))
    check("K audit-partial", {k for k in env if k.startswith("AUDIT_SCOPING_")}
          == {"AUDIT_SCOPING_VERB", "AUDIT_SCOPING_APIGROUP"},
          "one null key drops only that AUDIT_SCOPING_* var")

    # ---- L. the audiences: the proxy's own name always, the configured ones after it ----
    def audiences(values, release="krateo-sse-proxy", **kw):
        """TOKEN_AUDIENCE, and the name the rendered Service gives: <Service>.<namespace>."""
        objs = render(root, values, release=release, **kw)
        svc = next(o for o in objs if o["kind"] == "Service")["metadata"]
        return env_of(objs).get("TOKEN_AUDIENCE"), f"{svc['name']}.{svc['namespace']}"
    # The installer pins the release name to the component's name (label krateo.io/release-name), so this is its render.
    check("L audiences", audiences({}) == ("krateo-sse-proxy.krateo-system",) * 2,
          "release krateo-sse-proxy in krateo-system, as the installer has it: exactly krateo-sse-proxy.krateo-system")
    for want, values, kw in [
        ("krateo-sse-proxy.other", {}, {"namespace": "other"}),
        ("sse-krateo-sse-proxy.krateo-system", {}, {"release": "sse"}),
        ("krateo-sse-proxy-1a2b3c.krateo-system", {}, {"release": "krateo-sse-proxy-1a2b3c"}),
        ("events.krateo-system", {"fullnameOverride": "events"}, {}),
    ]:
        check("L audiences", audiences(values, **kw) == (want, want), f"{values} {kw}: exactly the Service's name, {want}")
    got = audiences({"auth": {"tokenAudiences": ["snowplow.krateo-system", "krateo-sse-proxy.krateo-system"]}})[0]
    check("L audiences", got == "krateo-sse-proxy.krateo-system,snowplow.krateo-system",
          f"auth.tokenAudiences adds to the own name and never replaces it; a repeated name is written once ({got})")

    # ---- M. the sign-in check: off by default, only what is set reaches the pod ----
    url = "http://snowplow.krateo-system.svc:8081/refreshes"
    env = env_of(render(root, {"auth": {"sessionCheckUrl": url}}))
    check("M sign-in check", set(env) == BASE | SCOPING | {"SIGN_IN_CHECK_URL"} and env["SIGN_IN_CHECK_URL"] == url,
          f"an address alone adds exactly SIGN_IN_CHECK_URL ({diff(set(env), BASE | SCOPING | {'SIGN_IN_CHECK_URL'})})")
    env = env_of(render(root, {"auth": {"sessionCheckGiveUpAfter": "2m", "sessionCheckEndingCauses": "SessionEnded"}}))
    check("M sign-in check", set(env) == BASE | SCOPING, "without an address no other setting of the check is rendered")

    # ---- N. GOMEMLIMIT follows the memory limit ----
    for limits, want in [
        (None, "204MiB"),
        ({"memory": "512Mi"}, "409MiB"),
        ({"memory": "1Gi"}, "819MiB"),
        ({"memory": "500M"}, None),
        ({"memory": None}, None),
    ]:
        got = env_of(render(root, {"resources": {"limits": limits}} if limits else {})).get("GOMEMLIMIT")
        check("N memory", got == want, f"limits {limits or 'by default'}: GOMEMLIMIT {got} (80%, or none when the limit isn't a whole number of Mi or Gi)")

    # ---- I. the schema actually rejects what it should ----
    for bad, why in [
        ({"otel": {"protocol": "grpc"}}, "otel.protocol (removed: the binary ignores it)"),
        ({"rbacScoping": {"enabledd": True}}, "a typo'd key under rbacScoping"),
        ({"otel": {"enabled": "yes"}}, "a non-boolean otel.enabled"),
        ({"rbacScoping": {"enabled": "yes"}}, "a non-boolean rbacScoping.enabled"),
        ({"auditScoping": {"verbs": "get"}}, "a typo'd key under auditScoping"),
        ({"auth": {"tokenAudiences": "a.b"}}, "auth.tokenAudiences as a string"),
        ({"auth": {"tokenAudiences": [""]}}, "an empty name in auth.tokenAudiences"),
        ({"auth": {"tokenAudiences": ["a.b,c.d"]}}, "a comma inside a name of auth.tokenAudiences"),
        ({"auth": {"tokenAudiences": ["a b"]}}, "whitespace inside a name of auth.tokenAudiences"),
        ({"auth": {"tokenAudiences": [7]}}, "a number in auth.tokenAudiences"),
        ({"auth": {"sessionCheckUrl": url, "sessionCheckEndingCauses": "SessionEnded,SessionCredentialMissing"}}, "SessionCredentialMissing as an ending cause"),
        ({"auth": {"sessionCheckUrl": url, "sessionCheckEndingCauses": "TokenAudienceMismatch"}}, "TokenAudienceMismatch as an ending cause"),
    ]:
        try:
            render(root, bad)
            check("I schema", False, f"rejects {why}")
        except RuntimeError:
            check("I schema", True, f"rejects {why}")

    # K: nodePort is written only when service.type is NodePort (as authn and frontend do); with another type it is ignored, not refused
    def svc_port(values):
        svc = next(o for o in render(root, values) if o["kind"] == "Service")
        return svc["spec"]["type"], svc["spec"]["ports"][0].get("nodePort")
    check("K nodePort", svc_port({"service": {"type": "NodePort", "nodePort": 31003}}) == ("NodePort", 31003), "NodePort with a nodePort: written")
    check("K nodePort", svc_port({"service": {"type": "ClusterIP", "nodePort": 31003}}) == ("ClusterIP", None), "ClusterIP with a nodePort: not written")
    check("K nodePort", svc_port({"service": {"type": "LoadBalancer", "nodePort": 31003}}) == ("LoadBalancer", None), "LoadBalancer with a nodePort: not written")
    check("K nodePort", svc_port({"service": {"type": "NodePort"}}) == ("NodePort", None), "NodePort without a nodePort: none written (the cluster picks)")
    check("K nodePort", svc_port({}) == ("ClusterIP", None), "defaults: ClusterIP, none")

    print()
    if failures:
        print(f"FAILED: {len(failures)} assertion(s)")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("All cases as specified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
