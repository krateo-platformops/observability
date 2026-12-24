#!/usr/bin/env python3
"""Render checks for the clickstack subchart as krateo-observability wraps it (0.1.65: clickstack 3.8.0; 0.1.67: the dashboard provisioner, confined; 0.1.70: memory limits and one logger; 0.1.71: default Alert and Metric labels; 0.1.85: gateway-writer, sandbox-reader and GET /sandbox-verdict; 0.1.94: the schema names the keys clickstack 3.8.0 reads).

Run: python3 tests/clickstack-render.py [CHART_DIR] [--old OLD_CHART_DIR]
     CHART_DIR defaults to charts/krateo-observability. Needs helm and PyYAML, and the chart's
     the vendored subchart in charts/ (nothing is downloaded). Exit 0 = every check passed.

What it holds:
  1. The default render succeeds, so none of the 1.x keys clickstack 3.6.0 refuses is set
     (clickstack.otel, clickstack.clickhouse.persistence, clickstack.mongodb.persistence,
     global.storageClassName). Each one is then set on its own and the render must FAIL naming it:
     the deletion is what keeps the chart rendering, and a key put back is caught here.
  2. PromQL is off. The ClickHouseCluster spec has no Prometheus handler, no /prometheus/api/v1 rule,
     no allow_experimental_time_series_table, `app` has no CREATE TEMPORARY TABLE grant, and
     clickstack-config says ENABLE_PROMQL false. Control: with promql.enabled=true the same needles
     DO appear, so the check can see them.
  3. The dashboard provisioner runs in ONE form: scoped to the dedicated namespace krateo-dashboards,
     release namespace out, every team. Rendered: the Namespace (helm.sh/resource-policy: keep), one
     ConfigMap labelled hyperdx.io/dashboard=true in it, a ServiceAccount, and a Role and RoleBinding in
     krateo-dashboards only (get/list/watch on configmaps), nothing in krateo-system, no ClusterRole or
     ClusterRoleBinding; the app container has DASHBOARD_PROVISIONER_DIR and ALL_TEAMS, the sidecar
     watches krateo-dashboards only, on the label the ConfigMap carries. Every other form is refused by
     the guard with a message naming the value: includeReleaseNamespace true or missing, the release
     namespace in scope, [ALL], a second namespace, a namespace other than sloDashboard.namespace,
     rbac.create false, inline configMaps, DASHBOARD_PROVISIONER_* in deployment.env, no ServiceAccount, and
     the dashboard on with the provisioner off. The renamed `clickstack` key cannot widen the scope: the
     legacy key wins. With the provisioner and the dashboard both off, none of it renders.
  4. The wait-for-mongodb-auth init container runs the app image (2.46.0, clickstack 3.8.0's
     appVersion): the chart's own template refuses a render where they differ.
  5. HyperDX's own telemetry (installer#406(c)): the app container's effective
     HDX_EXPORTER_ENABLED (a container env entry wins over the clickstack-config ConfigMap) is upstream's
     "false" (it serves the HyperDX API key to the browser and adds the Next.js server's own telemetry;
     the API and task processes' telemetry, which #406(c) is about, starts on HYPERDX_API_KEY), the endpoint is still http://$(HOST_IP):4318 with HOST_IP declared before it, the
     service name is krateo-observability, and the Secret carries HYPERDX_API_KEY, which starts the
     API's telemetry. Control: setting the key to "true" is seen as true.
  6. With --old: against the previous release (0.1.97), release 0.1.98's claim: at the default and the extended values the render is the previous
     one's, every object identical (the ClickHouseCluster and the SLO dashboard ConfigMap included), and no Secret gains or loses a key (Secret
     values are generated per render). Controls: a user added, a grant changed, a replica change, a Deployment change, a planted object, a
     removed Alert, a Secret moved to another namespace, a changed dashboard tile. The step that runs it names the old commit.
  7. sandboxVerdict.endpointSecret.namespace (0.1.88): the default renders clickhouse-sandbox-endpoint in the release namespace; a set
     namespace renders exactly one copy there, with sandbox-reader's password from the same render, sandbox-reader and
     clickhouse-portal-endpoint unchanged, no Namespace created; an invalid namespace fails the schema.
  8. values.schema.json names the keys clickstack 3.8.0 reads (0.1.94). clickhouse.image, clickhouse.persistence and
     clickhouse.resources (which 3.8.0 refuses) are not declared; the keys it does read are
     (clickhouse.cluster.spec.dataVolumeClaimSpec.resources.requests.storage, containerTemplate.resources and
     containerTemplate.image.tag, clickstack.deployment.readinessProbe), with bounds that reject a bad value; the
     default values.yaml validates; a values file that sets clickhouse.persistence fails the render with 3.8.0's
     removed-key message. clickstack.hyperdx.deployment stays declared: 3.8.0 still reads that deprecated key.
  9. TLS between ClickHouse (and Keeper) and their clients, as an option. Off, nothing of it is rendered: no settings.tls in either custom
     resource and no Certificate, and the block absent, null or its parts null renders every object but the Secrets as the default does. On: ClickHouse
     only, Keeper only, `required` written as set and `required: false` written as false; the spec differs from the default in settings.tls alone. Refused,
     each beside its valid control: `required` without `enabled` (or with it false), `enabled` without a Secret name or with an empty one, a string where
     true or false belongs, an unknown key (skipVerify), a caBundle without its key; the certificate option without an issuer name, with nothing to issue,
     with an unknown issuer kind. The Certificate option: one per resource with TLS on, written to the Secret that resource names, the issuer, usages,
     ECDSA P-256 with rotationPolicy Always, the names (bare, short, wildcard for the pods, localhost, the extra ones, the cluster domain).
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys

import yaml

APP_TAG = "2.46.0"
OLD_V, NEW_V = "0.1.97", "0.1.98"
# 0.1.98 adds defaultAlerts.extraAlerts and defaultAlerts.disabled, both empty by default: the render at the default and extended values is the
# previous release's in every object.
DASH_CM = ("ConfigMap", "krateo-dashboards", "krateo-slo-dashboard")
DEF_ALERT = "sre-krateo-definition-not-ready"
CH_KEY = ("ClickHouseCluster", "", "krateo-clickstack-clickhouse")
failures = []


def check(ok, msg):
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    if not ok:
        failures.append(msg)
    return ok


def helm_template(chart, *sets, secrets_exist=True):
    """secrets_exist: helm template has no cluster to look the Secrets up in, so the render says so (clickhouseTls.serverSecretsExist); False leaves the lookup guard in force."""
    args = ["helm", "template", "obs", str(chart), "-n", "krateo-system"]
    for s in (*sets, *(["clickhouseTls.serverSecretsExist=true"] if secrets_exist else [])):
        args += ["--set", s]
    r = subprocess.run(args, capture_output=True, text=True)
    docs = [d for d in yaml.safe_load_all(r.stdout) if d] if r.returncode == 0 else []
    err = "\n".join(l for l in r.stderr.splitlines() if "coalesce.go" not in l)
    return r.returncode, docs, err


def by_key(docs):
    return {(d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"]): d for d in docs}


def spec(docs, kind):
    return next(d["spec"] for d in docs if d["kind"] == kind)


def spec_diff(old, new, path=""):
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for k in sorted(set(old) | set(new)):
            out += spec_diff(old.get(k), new.get(k), f"{path}.{k}")
        return out
    return [] if old == new else [f"{path}: {json.dumps(old)[:140]} -> {json.dumps(new)[:140]}"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("chart", nargs="?", default=str(pathlib.Path(__file__).resolve().parent.parent / "charts" / "krateo-observability"))
    ap.add_argument("--old")
    a = ap.parse_args()
    chart = pathlib.Path(a.chart)

    rc, docs, err = helm_template(chart)
    if not check(rc == 0, "the default render succeeds" + ("" if rc == 0 else f": {err[:400]}")):
        return 1
    ch = spec(docs, "ClickHouseCluster")

    print("\n== 1. the removed 1.x keys")
    for s, needle in (("clickstack.otel.enabled=true", "otel"),
                      ("clickstack.clickhouse.persistence.size=1Gi", "clickhouse.persistence"),
                      ("clickstack.mongodb.persistence.size=1Gi", "mongodb.persistence"),
                      ("global.storageClassName=standard", "global.storageClassName")):
        rc, _, err = helm_template(chart, s)
        check(rc != 0 and needle + ":" in err, f"--set {s}: the render fails naming {needle}"
              + ("" if rc != 0 else " (it rendered)"))

    print("\n== 2. PromQL is off")
    needles = ("prometheus_api_v1", "allow_experimental_time_series_table", "remote_write", "remote_read", "metrics_ts")
    flat = json.dumps(ch)
    for n in needles:
        check(n not in flat, f"the ClickHouseCluster spec holds no {n}")
    check("prometheus" not in (ch.get("settings", {}).get("extraConfig") or {}), "settings.extraConfig has no prometheus element")
    check("CREATE TEMPORARY TABLE" not in flat, "no CREATE TEMPORARY TABLE grant in the spec (3.7.0 adds it to `app` outside the PromQL switch; values.yaml pins the old grant)")
    cm = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "clickstack-config")["data"]
    check(cm.get("ENABLE_PROMQL") == "false" and cm.get("NEXT_PUBLIC_ENABLE_PROMQL") == "false",
          f"clickstack-config: ENABLE_PROMQL {cm.get('ENABLE_PROMQL')!r}, NEXT_PUBLIC_ENABLE_PROMQL {cm.get('NEXT_PUBLIC_ENABLE_PROMQL')!r}")
    src = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "krateo-clickstack")
    env = {e["name"]: e.get("value") for e in src["spec"]["template"]["spec"]["containers"][0].get("env", [])}
    # Upstream's default sources list a PromQL source whatever promql.enabled says. It only reaches
    # a NEW install (sources are created with the team; existing ones are never modified), and
    # tests/clickstack-upgrade-kind.py asserts none appears on an upgraded one.
    print("     note: DEFAULT_SOURCES " + ("lists" if "PromQL" in (env.get("DEFAULT_SOURCES") or "") else "does not list") + " a PromQL source (new installs only)")
    rc, on_docs, err = helm_template(chart, "clickstack.hyperdx.promql.enabled=true")
    if check(rc == 0, "control: promql.enabled=true renders" + ("" if rc == 0 else f": {err[:300]}")):
        on = json.dumps(spec(on_docs, "ClickHouseCluster"))
        check(all(n in on for n in ("allow_experimental_time_series_table", "remote_write", "remote_read", "metrics_ts")),
              "control: with PromQL on, the handlers and the profile setting ARE in the ClickHouseCluster spec")
        check("prometheus_api_v1" not in on,
              "control: with PromQL on, our own http_handlers still drop upstream's /prometheus/api/v1 rule (why it is not enabled half applied)")

    print("\n== 3. the dashboard provisioner: one form, refused in every other")
    ns = "krateo-dashboards"
    by = by_key(docs)
    check(("Namespace", "", ns) in by and by[("Namespace", "", ns)]["metadata"]["annotations"].get("helm.sh/resource-policy") == "keep",
          f"Namespace {ns} renders with helm.sh/resource-policy: keep")
    cm = by.get(("ConfigMap", ns, "krateo-slo-dashboard"))
    check(cm is not None and cm["metadata"]["labels"].get("hyperdx.io/dashboard") == "true"
          and list(cm["data"]) == ["cmp-performance-slos.json"], "one labelled dashboard ConfigMap in it, one .json key")
    rbac_kinds = ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "ServiceAccount")
    # The maintenance-window sync (0.1.109, tests/maintenance-sync-docker.py) has its own ServiceAccount, ClusterRole and ClusterRoleBinding; this
    # check is about the dashboard provisioner's confinement, so those three are named and left out of it.
    sync = "krateo-system-obs-maintenance-sync"
    rbac = sorted((d["kind"], d["metadata"].get("namespace", "")) for d in docs if d["kind"] in rbac_kinds and d["metadata"]["name"] != sync)
    check(rbac == [("Role", ns), ("RoleBinding", ns), ("ServiceAccount", "")] or
          rbac == [("Role", ns), ("RoleBinding", ns), ("ServiceAccount", "krateo-system")],
          f"RBAC objects: a Role and RoleBinding in {ns} only, one ServiceAccount, no ClusterRole(Binding), nothing in krateo-system ({rbac})")
    role = next(d for d in docs if d["kind"] == "Role")
    check(role["rules"] == [{"apiGroups": [""], "resources": ["configmaps"], "verbs": ["list", "get", "watch"]}],
          f"the Role grants list/get/watch on configmaps and nothing else ({role['rules']})")
    containers = {c["name"]: c for c in src["spec"]["template"]["spec"]["containers"]}
    check(list(containers) == ["app", "dashboard-watcher"], f"HyperDX's pod runs app and dashboard-watcher ({list(containers)})")
    check(src["spec"]["template"]["spec"].get("serviceAccountName") == "krateo-clickstack", "the pod runs as ServiceAccount krateo-clickstack")
    wenv = {e["name"]: e.get("value") for e in containers["dashboard-watcher"]["env"]}
    check(wenv.get("NAMESPACE") == ns and wenv.get("LABEL") == "hyperdx.io/dashboard" and wenv.get("LABEL_VALUE") == "true",
          f"the sidecar watches {ns} only, on the ConfigMap's label ({wenv.get('NAMESPACE')}, {wenv.get('LABEL')}={wenv.get('LABEL_VALUE')})")
    check(env.get("DASHBOARD_PROVISIONER_ALL_TEAMS") == "true" and env.get("DASHBOARD_PROVISIONER_DIR") == "/dashboards"
          and "DASHBOARD_PROVISIONER_TEAM_ID" not in env, "the app provisions every team from /dashboards")
    for label, sets, needles in (
            ("includeReleaseNamespace true", ["clickstack.hyperdx.dashboards.includeReleaseNamespace=true"],
             ["includeReleaseNamespace must be explicitly false"]),
            ("the release namespace in scope", ["clickstack.hyperdx.dashboards.namespaces={krateo-system}"],
             ["must not hold the release namespace", "must be sloDashboard.namespace"]),
            ("[ALL]", ["clickstack.hyperdx.dashboards.namespaces={ALL}"], ["must not be [ALL]"]),
            ("a second namespace", ["clickstack.hyperdx.dashboards.namespaces={krateo-dashboards,other}"], ["exactly one namespace"]),
            ("a namespace that is not sloDashboard.namespace", ["clickstack.hyperdx.dashboards.namespaces={other}"], ["must be sloDashboard.namespace"]),
            ("no namespace", ["clickstack.hyperdx.dashboards.namespaces={}"], ["exactly one namespace", "at least one entry", "non-empty namespace names"]),
            ("sloDashboard.namespace the release namespace", ["sloDashboard.namespace=krateo-system",
                                                              "clickstack.hyperdx.dashboards.namespaces={krateo-system}"],
             ["must not hold the release namespace", "must not be the release namespace"]),
            ("rbac.create false", ["clickstack.hyperdx.dashboards.rbac.create=false"], ["rbac.create must stay true"]),
            ("inline configMaps", ["clickstack.hyperdx.dashboards.configMaps.x\\.json={}"], ["configMaps must stay empty", "must be a JSON string", "inline dashboards are created"]),
            ("DASHBOARD_PROVISIONER_TEAM_ID in deployment.env", ["clickstack.hyperdx.deployment.env[0].name=DASHBOARD_PROVISIONER_TEAM_ID",
                                                                 "clickstack.hyperdx.deployment.env[0].value=abc"],
             ["must not set DASHBOARD_PROVISIONER_", "must contain MONGO_URI", "MONGO_URI from secretKeyRef"]),
            ("no ServiceAccount", ["clickstack.hyperdx.serviceAccount.create=false"], ["serviceAccount.create must be true", "needs a ServiceAccount"]),
            ("the dashboard on with the provisioner off", ["clickstack.hyperdx.dashboards.enabled=false"],
             ["sloDashboard.enabled needs clickstack.hyperdx.dashboards.enabled"]),
            ("hyperdx.enabled=false does not switch it off", ["clickstack.hyperdx.enabled=false",
                                                             "clickstack.hyperdx.dashboards.includeReleaseNamespace=true"],
             ["includeReleaseNamespace must be explicitly false"])):
        rc, _, err = helm_template(chart, *sets)
        check(rc != 0 and any(n in err for n in needles), f"{label}: the render is refused"
              + ("" if rc != 0 else " (it rendered)") + ("" if rc == 0 or any(n in err for n in needles) else f" (other error: {err[:240]})"))
    rc, rdocs, err = helm_template(chart, "clickstack.clickstack.dashboards.namespaces={ALL}")
    wn = [{e["name"]: e.get("value") for e in c["env"]}.get("NAMESPACE") for d in rdocs if d["kind"] == "Deployment"
          and d["metadata"]["name"] == "krateo-clickstack" for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == "dashboard-watcher"]
    check(rc == 0 and wn == [ns], f"the renamed key cannot widen the scope: the legacy key wins (rendered={rc == 0}, watcher NAMESPACE {wn})")
    rc, off_docs, err = helm_template(chart, "clickstack.hyperdx.dashboards.enabled=false", "sloDashboard.enabled=false")
    leftovers = sorted((d["kind"], d["metadata"]["name"]) for d in off_docs if (d["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "Namespace")
                                                                          and d["metadata"]["name"] != sync) or d["metadata"]["name"] == "krateo-slo-dashboard")
    off_pod = next(d for d in off_docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "krateo-clickstack")["spec"]["template"]["spec"]
    check(rc == 0 and not leftovers and [c["name"] for c in off_pod["containers"]] == ["app"],
          f"both off: no Namespace, ConfigMap, Role or RoleBinding, one container (the ServiceAccount stays: its own value) ({rc == 0}, {leftovers})")

    print("\n== 4. the app image")
    app = src["spec"]["template"]["spec"]["containers"][0]["image"]
    check(app.endswith(":" + APP_TAG), f"the app image is {app}")
    init = {c["name"]: c["image"] for c in src["spec"]["template"]["spec"].get("initContainers", [])}
    check(init.get("wait-for-mongodb-auth") == app, f"wait-for-mongodb-auth runs the app image ({init.get('wait-for-mongodb-auth')})")

    print("\n== 5. HyperDX's own telemetry")

    def effective(docs_, name):
        dep = next(d for d in docs_ if d["kind"] == "Deployment" and d["metadata"]["name"] == "krateo-clickstack")
        c = dep["spec"]["template"]["spec"]["containers"][0]
        for e in c.get("env", []):
            if e["name"] == name:
                return e.get("value")
        cmap = next(d for d in docs_ if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "clickstack-config")["data"]
        return cmap.get(name)

    # false on purpose: it serves the HyperDX API key to the browser (pages/api/config.ts:19) and adds the
    # Next.js server's own telemetry (krateo-observability-next). The telemetry installer#406(c) needs
    # comes from the API process, which starts on HYPERDX_API_KEY alone (api/src/telemetry.ts).
    check(effective(docs, "HDX_EXPORTER_ENABLED") == "false",
          f"the app container's effective HDX_EXPORTER_ENABLED is {effective(docs, 'HDX_EXPORTER_ENABLED')!r}, upstream's false")
    app_env = [e["name"] for e in src["spec"]["template"]["spec"]["containers"][0].get("env", [])]
    check(effective(docs, "OTEL_EXPORTER_OTLP_ENDPOINT") == "http://$(HOST_IP):4318"
          and "HOST_IP" in app_env and app_env.index("HOST_IP") < app_env.index("OTEL_EXPORTER_OTLP_ENDPOINT"),
          f"the endpoint is {effective(docs, 'OTEL_EXPORTER_OTLP_ENDPOINT')!r}, HOST_IP declared before it")
    check(effective(docs, "OTEL_SERVICE_NAME") == "krateo-observability", f"the service name is {effective(docs, 'OTEL_SERVICE_NAME')!r}")
    # 0.1.123: HyperDX may notify alert-provider inside the cluster: the one host alert-provider writes into its webhook (fixed Service name and namespace), nothing wider.
    check(effective(docs, "WEBHOOK_HOSTNAME_ALLOWLIST") == "krateo-alert-provider.krateo-system.svc",
          f"the notification allow-list is {effective(docs, 'WEBHOOK_HOSTNAME_ALLOWLIST')!r}")
    sec = next(d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "clickstack-secret")
    check(bool((sec.get("stringData") or {}).get("HYPERDX_API_KEY") or (sec.get("data") or {}).get("HYPERDX_API_KEY")),
          "clickstack-secret carries HYPERDX_API_KEY (the key that starts the API's telemetry; the value is not printed)")
    rc, on_docs, err = helm_template(chart, "clickstack.hyperdx.config.HDX_EXPORTER_ENABLED=true")
    check(rc == 0 and effective(on_docs, "HDX_EXPORTER_ENABLED") == "true",
          "control: setting the key to true is seen as true by this check")

    if a.old:
        print(f"\n== 6. against the previous release, {OLD_V} ({a.old})")
        old_chart = pathlib.Path(a.old)
        renders = {}
        for tier, sets in {"default": [], "extended": ["defaultAlerts.extended=true"]}.items():
            rc, o_docs, err = helm_template(old_chart, *sets)
            if not check(rc == 0, f"the previous release renders at the {tier} values" + ("" if rc == 0 else f": {err[:300]}")):
                return 1
            rc, n_docs, err = helm_template(chart, *sets)
            if not check(rc == 0, f"this release renders at the {tier} values" + ("" if rc == 0 else f": {err[:300]}")):
                return 1
            renders[tier] = (o_docs, n_docs)

        CH = ("ClickHouseCluster", "", "krateo-clickstack-clickhouse")

        def claim_problems(o_docs, n_docs):
            """Release NEW_V's whole claim, at the default and extended values: the render is the previous release's. No object added or removed, no object
            changed (the ClickHouseCluster spec and the SLO dashboard ConfigMap included), every Secret has the same
            keys and the same namespace (a Secret's values are generated at every render, so only keys and place are compared)."""
            out = []
            o, n = by_key(o_docs), by_key(n_docs)
            out += [f"object removed: {k[0]}/{k[2]}" for k in o if k not in n]
            out += [f"object added: {k[0]}/{k[2]}" for k in n if k not in o]
            keys = lambda d: sorted(set(d.get("data", {}) | d.get("stringData", {})))
            def same(k):
                return o[k] == n[k]
            out += [f"{k[0]}/{k[2]} changes (nothing may)" for k in o if k in n and k[0] != "Secret" and not same(k)]
            out += [f"Secret {k[2]} gained or lost a key" for k in o if k in n and k[0] == "Secret" and keys(o[k]) != keys(n[k])]
            return out

        o_chart = yaml.safe_load((old_chart / "Chart.yaml").read_text())
        n_chart = yaml.safe_load((chart / "Chart.yaml").read_text())
        check(o_chart["version"] == OLD_V and n_chart["version"] == NEW_V, f"the versions are {OLD_V} -> {NEW_V} ({o_chart['version']} -> {n_chart['version']})")
        IMG = "krateo.io/images"
        rest = lambda c: {k: (v if k != "annotations" else {a: b for a, b in v.items() if a != IMG}) for k, v in c.items() if k != "version"}
        check(rest(o_chart) == rest(n_chart), f"Chart.yaml differs only in `version` (annotations, dependencies, appVersion identical)")
        check(o_chart["annotations"].get(IMG) == n_chart["annotations"].get(IMG) and len(n_chart["annotations"][IMG].split()) == 2, f"both releases declare the same 2 images (HyperDX and the sidecar)")
        check(rest(o_chart) != {**rest(n_chart), "appVersion": "x"}, "control: this Chart.yaml comparison sees a changed field")
        for tier, (o_d, n_d) in renders.items():
            o, n = by_key(o_d), by_key(n_d)
            check(sorted(o) == sorted(n), f"{tier}: the same objects, none added or removed (the Secret keys include namespace)")
            check(by_key(o_d)[CH] == by_key(n_d)[CH], f"{tier}: the ClickHouseCluster is identical to {OLD_V}'s")
            check(claim_problems(o_d, n_d) == [], f"{tier}: the renders are the same by {NEW_V}'s claim ({claim_problems(o_d, n_d)})")
        o_ext, n_ext = renders["extended"]

        def mutate(fn):
            t = json.loads(json.dumps(n_ext))
            fn(by_key(t)[CH]["spec"])
            return t

        def one(label, docs_, needle):
            t = claim_problems(o_ext, docs_)
            check(len(t) >= 1 and any(needle in x for x in t), f"control: {label} is reported ({[p[:120] for p in t]})")

        one("a second added column in the otel_logs CREATE", mutate(lambda sp: sp["settings"]["extraConfig"]["startup_scripts"]["scripts"][1].update(query=sp["settings"]["extraConfig"]["startup_scripts"]["scripts"][1]["query"].replace("`TraceId`", "`Other` String,\n    `TraceId`", 1))), "changes (nothing may)")
        one("another startup script added", mutate(lambda sp: sp["settings"]["extraConfig"]["startup_scripts"]["scripts"].append({"query": "SELECT 1"})), "changes (nothing may)")
        one("a user added", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"].update({"evil": {}})), "changes (nothing may)")
        one("another user's grant changed", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["otel_writer"]["grants"][0].update(query="GRANT SELECT ON default.krateo_audit")), "changes (nothing may)")
        one("an extra change in the ClickHouseCluster (a replica count)", mutate(lambda sp: sp.update(replicas=sp.get("replicas", 1) + 1)), "changes (nothing may)")
        one("an extra change in a Deployment", [({**d, "spec": {**d["spec"], "replicas": 9}} if d["kind"] == "Deployment" else d) for d in n_ext], "changes (nothing may)")
        one("a planted object", json.loads(json.dumps(n_ext)) + [{"kind": "ConfigMap", "metadata": {"name": "planted", "namespace": "x"}}], "object added: ConfigMap/planted")
        one("another Alert's where changed", [({**d, "spec": {**d["spec"], "where": d["spec"]["where"] + " AND 1"}} if d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic" else d) for d in n_ext], "Alert/sre-app-panic changes")
        one("a definition alert's threshold changed", [({**d, "spec": {**d["spec"], "threshold": 9}} if d["kind"] == "Alert" and d["metadata"]["name"] == DEF_ALERT else d) for d in n_ext], f"Alert/{DEF_ALERT} changes")
        def with_dashboard(fn):
            t = json.loads(json.dumps(n_ext))
            cm = by_key(t)[DASH_CM]
            j = json.loads(cm["data"]["cmp-performance-slos.json"])
            fn(j)
            cm["data"]["cmp-performance-slos.json"] = json.dumps(j)
            return t

        one("an SLI tile's query changed", with_dashboard(lambda j: j["tiles"][1]["config"].update(sqlTemplate=j["tiles"][1]["config"]["sqlTemplate"] + " ")), "krateo-slo-dashboard changes")
        one("a tile added to the dashboard", with_dashboard(lambda j: j["tiles"].insert(0, {**j["tiles"][0], "id": "extra"})), "krateo-slo-dashboard changes")
        one("an SLI tile dropped", with_dashboard(lambda j: j["tiles"].pop(5)), "krateo-slo-dashboard changes")
        one("another ConfigMap changed", [({**d, "data": {"x": "1"}} if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "clickstack-config" else d) for d in n_ext], "ConfigMap/clickstack-config changes")
        one("a removed Alert", [d for d in n_ext if not (d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic")], "object removed: Alert/sre-app-panic")
        one("the sandbox endpoint Secret moved to another namespace", [({**d, "metadata": {**d["metadata"], "namespace": "elsewhere"}} if d["kind"] == "Secret" and d["metadata"]["name"] == "clickhouse-sandbox-endpoint" else d) for d in n_ext], "object added: Secret/clickhouse-sandbox-endpoint")

    # 7. sandboxVerdict.endpointSecret.namespace (0.1.88)
    print("\n== 7. the sandbox verdict endpoint Secret's namespace")
    EP, RD = "clickhouse-sandbox-endpoint", "sandbox-reader"
    NS = "krateo-sandbox-verdict"
    secrets = lambda docs_, name: [d for d in docs_ if d["kind"] == "Secret" and d["metadata"]["name"] == name]
    pw = lambda d: d["data"]["password"]
    rc, d_docs, err = helm_template(chart)
    check(rc == 0, "the default render succeeds" + ("" if rc == 0 else f": {err[:300]}"))
    ep, rd = secrets(d_docs, EP), secrets(d_docs, RD)
    check(len(ep) == 1 and ep[0]["metadata"].get("namespace", "krateo-system") == "krateo-system" and "namespace" not in ep[0]["metadata"],
          "default: one clickhouse-sandbox-endpoint, with no metadata.namespace (the release namespace, as before)")
    check(len(rd) == 1 and len(ep) == 1 and pw(ep[0]) == pw(rd[0]), "default: its password is sandbox-reader's in the same render")
    rc, s_docs, err = helm_template(chart, f"sandboxVerdict.endpointSecret.namespace={NS}")
    check(rc == 0, f"namespace={NS} renders" + ("" if rc == 0 else f": {err[:300]}"))
    ep, rd = secrets(s_docs, EP), secrets(s_docs, RD)
    check(len(ep) == 1 and ep[0]["metadata"].get("namespace") == NS, f"set: exactly one clickhouse-sandbox-endpoint, in {NS} ({[e['metadata'].get('namespace') for e in ep]})")
    check(len(rd) == 1 and "namespace" not in rd[0]["metadata"], "set: Secret sandbox-reader stays in the release namespace (no metadata.namespace)")
    check(len(ep) == 1 and len(rd) == 1 and pw(ep[0]) == pw(rd[0]), "set: the endpoint Secret's password is sandbox-reader's in the same render")
    check(len(ep) == 1 and sorted(ep[0]["data"]) == ["password", "server-url", "username"], "set: the endpoint Secret has server-url, username, password")
    check(len(rd) == 1 and sorted(rd[0]["data"]) == ["password", "password_sha256_hex", "username"], "set: sandbox-reader keeps username, password, password_sha256_hex")
    check(len(secrets(s_docs, "clickhouse-portal-endpoint")) == 1 and "namespace" not in secrets(s_docs, "clickhouse-portal-endpoint")[0]["metadata"],
          "set: clickhouse-portal-endpoint is unchanged (one copy, release namespace)")
    check(not [d for d in s_docs if d["kind"] == "Namespace" and d["metadata"]["name"] == NS], f"set: the chart does not create Namespace {NS}")
    check(by_key(d_docs)[CH_KEY]["spec"] == by_key(s_docs)[CH_KEY]["spec"], "set: the ClickHouseCluster spec is the same as at the default")
    for bad in ("Bad_NS", "UPPER", "-lead", "trail-", "has.dot", "a" * 64):
        rc, _, err = helm_template(chart, f"sandboxVerdict.endpointSecret.namespace={bad}")
        check(rc != 0 and "sandboxVerdict/endpointSecret/namespace" in err, f"namespace={bad[:20]!r} fails the schema")
    rc, _, err = helm_template(chart, "sandboxVerdict.endpointSecret.namespace=")
    check(rc == 0, "an empty namespace is valid")

    # 8. the schema and the keys clickstack 3.8.0 reads (0.1.94)
    print("\n== 8. values.schema.json and the keys clickstack 3.8.0 reads")
    schema = json.loads((chart / "values.schema.json").read_text())
    cs = schema["properties"]["clickstack"]["properties"]
    for stale in ("image", "persistence", "resources"):
        check(stale not in cs["clickhouse"]["properties"], f"clickstack.clickhouse.{stale} is not declared (3.8.0 refuses it)")
    check("deployment" in cs["hyperdx"]["properties"] and "deprecated" in cs["hyperdx"]["properties"]["deployment"].get("description", ""),
          "clickstack.hyperdx.deployment stays declared, described as the deprecated key 3.8.0 still reads")
    spec_ = cs["clickhouse"]["properties"]["cluster"]["properties"]["spec"]["properties"]
    check("storage" in spec_["dataVolumeClaimSpec"]["properties"]["resources"]["properties"]["requests"]["properties"], "declared: clickhouse.cluster.spec.dataVolumeClaimSpec.resources.requests.storage")
    check("resources" in spec_["containerTemplate"]["properties"], "declared: clickhouse.cluster.spec.containerTemplate.resources")
    check("tag" in spec_["containerTemplate"]["properties"]["image"]["properties"], "declared: clickhouse.cluster.spec.containerTemplate.image.tag")
    check("readinessProbe" in cs["clickstack"]["properties"]["deployment"]["properties"], "declared: clickstack.clickstack.deployment.readinessProbe")
    rc, _, err = helm_template(chart)
    check(rc == 0, "the default values.yaml validates against the schema" + ("" if rc == 0 else f": {err[:300]}"))
    rc, _, err = helm_template(chart, "clickstack.clickhouse.persistence.size=1Gi")
    check(rc != 0 and "no longer read" in err and "clickhouse.persistence" in err, "clickhouse.persistence set: the render fails with 3.8.0's removed-key message")
    for s, where in (("clickstack.clickhouse.cluster.spec.dataVolumeClaimSpec.resources.requests.storage=big", "storage"),
                     ("clickstack.clickhouse.cluster.spec.containerTemplate.image.tag=", "tag"),
                     ("clickstack.clickstack.deployment.readinessProbe.periodSeconds=0", "periodSeconds"),
                     ("clickstack.clickstack.deployment.readinessProbe.enabled=yes", "enabled")):
        rc, _, err = helm_template(chart, s)
        check(rc != 0 and where in err, f"--set {s}: the schema refuses it")
    rc, ok_docs, err = helm_template(chart, "clickstack.clickstack.deployment.readinessProbe.periodSeconds=55",
                                     "clickstack.clickhouse.cluster.spec.dataVolumeClaimSpec.resources.requests.storage=20Gi")
    check(rc == 0, "a valid readinessProbe period and storage size render" + ("" if rc == 0 else f": {err[:300]}"))
    if rc == 0:
        app = next(d for d in ok_docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "krateo-clickstack")
        check(app["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["periodSeconds"] == 55, "clickstack.clickstack.deployment.readinessProbe.periodSeconds reaches the HyperDX container")
        check(spec(ok_docs, "ClickHouseCluster")["dataVolumeClaimSpec"]["resources"]["requests"]["storage"] == "20Gi", "the storage size reaches the ClickHouseCluster")

    # 9. TLS between ClickHouse (and Keeper) and their clients, as an option
    print("\n== 9. TLS of ClickHouse and Keeper, off by default")
    CHT, KPT = "clickstack.clickhouse.cluster.spec.settings.tls", "clickstack.clickhouse.keeper.spec.settings.tls"
    KP_KEY = ("KeeperCluster", "", "krateo-clickstack-keeper")
    CAB = [f"{CHT}.caBundle.name=ch-server-tls", f"{CHT}.caBundle.key=ca.crt"]   # ClickHouse needs a caBundle once Keeper has TLS on (measured)
    rc, off_docs, err = helm_template(chart)
    check(rc == 0, "the default render succeeds" + ("" if rc == 0 else f": {err[:300]}"))
    check("tls" not in (spec(off_docs, "ClickHouseCluster").get("settings") or {}) and "tls" not in (spec(off_docs, "KeeperCluster").get("settings") or {}),
          "off: neither custom resource has a settings.tls (the operator's default, no TLS, applies)")
    check(not [d for d in off_docs if d["kind"] == "Certificate"], "off: no Certificate is rendered")
    # the block absent, null, or its parts null render the same objects as the default (Secrets hold generated passwords: left out)
    plain = lambda ds: {k: v for k, v in by_key(ds).items() if k[0] != "Secret"}
    for label, extra in (("clickhouseTls: null", ["clickhouseTls=null"]), ("clickhouseTls.certificate: null", ["clickhouseTls.certificate=null"]),
                         ("certificate.enabled: false", ["clickhouseTls.certificate.enabled=false"])):
        rc, d_docs, err = helm_template(chart, *extra, secrets_exist=False)  # nothing is switched on here, so no lookup is needed (and a null block cannot take a sub-key)
        check(rc == 0 and plain(d_docs) == plain(off_docs), f"{label}: every object but the Secrets is the default's" + ("" if rc == 0 else f" (render failed: {err[:200]})"))
    # ON: ClickHouse only
    rc, on_docs, err = helm_template(chart, f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name=ch-server-tls")
    check(rc == 0, "ClickHouse tls.enabled with a Secret renders" + ("" if rc == 0 else f": {err[:300]}"))
    if rc == 0:
        want = {"enabled": True, "serverCertSecret": {"name": "ch-server-tls"}}
        check(spec(on_docs, "ClickHouseCluster")["settings"].get("tls") == want, f"on: ClickHouseCluster settings.tls is {want} and nothing more (required is not written)")
        diff_ = spec_diff(by_key(off_docs)[CH_KEY]["spec"], by_key(on_docs)[CH_KEY]["spec"])
        check(len(diff_) == 1 and diff_[0].startswith(".settings.tls:"), f"on: the ClickHouseCluster spec differs from the default only in settings.tls ({[l[:60] for l in diff_]})")
        check(by_key(off_docs)[KP_KEY]["spec"] == by_key(on_docs)[KP_KEY]["spec"], "on (ClickHouse only): the KeeperCluster spec is the default's")
        check(plain({k: v for k, v in by_key(on_docs).items() if k != CH_KEY}.values()) == plain({k: v for k, v in by_key(off_docs).items() if k != CH_KEY}.values()),
              "on: no other object changes")
        check(not [d for d in on_docs if d["kind"] == "Certificate"], "on with an existing Secret: no Certificate (the Secret is yours)")
    # required is a value of its own
    rc, rq_docs, err = helm_template(chart, f"{CHT}.enabled=true", f"{CHT}.required=true", f"{CHT}.serverCertSecret.name=ch-server-tls",
                                     f"{CHT}.caBundle.name=ch-server-tls", f"{CHT}.caBundle.key=ca.crt")
    check(rc == 0 and spec(rq_docs, "ClickHouseCluster")["settings"]["tls"] == {"enabled": True, "required": True, "serverCertSecret": {"name": "ch-server-tls"},
          "caBundle": {"name": "ch-server-tls", "key": "ca.crt"}}, "required true with enabled, a Secret and a caBundle renders them all, as set")
    rc, nr_docs, err = helm_template(chart, f"{CHT}.enabled=true", f"{CHT}.required=false", f"{CHT}.serverCertSecret.name=ch-server-tls")
    check(rc == 0 and spec(nr_docs, "ClickHouseCluster")["settings"]["tls"].get("required") is False, "required false is written as false (the plain ports stay)")
    # Keeper
    rc, kp_docs, err = helm_template(chart, f"{KPT}.enabled=true", f"{KPT}.serverCertSecret.name=kp-tls", *CAB)
    check(rc == 0 and spec(kp_docs, "KeeperCluster")["settings"]["tls"] == {"enabled": True, "serverCertSecret": {"name": "kp-tls"}}, "Keeper: tls.enabled with a Secret renders in the KeeperCluster")
    if rc == 0:
        check((spec(kp_docs, "ClickHouseCluster").get("settings") or {}).get("tls") == {"caBundle": {"name": "ch-server-tls", "key": "ca.crt"}}, "Keeper only: the ClickHouseCluster carries only the caBundle it needs to trust Keeper (no enabled)")
        check(spec(kp_docs, "KeeperCluster")["containerTemplate"] == spec(off_docs, "KeeperCluster")["containerTemplate"], "Keeper: the image pin is untouched")
    # refusals, each with its positive control above or below
    for label, sets, needle in (
            ("required without enabled", [f"{CHT}.required=true", f"{CHT}.serverCertSecret.name=s"], f"{CHT}.required is true but"),
            ("required true, enabled false", [f"{CHT}.enabled=false", f"{CHT}.required=true", f"{CHT}.serverCertSecret.name=s"], f"{CHT}.required is true but"),
            ("enabled without a Secret", [f"{CHT}.enabled=true"], f"{CHT}.serverCertSecret.name is not set"),
            ("enabled with an empty Secret name", [f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name="], "serverCertSecret/name"),
            ("Keeper: required without enabled", [f"{KPT}.required=true", f"{KPT}.serverCertSecret.name=s"], f"{KPT}.required is true but"),
            ("Keeper: enabled without a Secret", [f"{KPT}.enabled=true"], f"{KPT}.serverCertSecret.name is not set")):
        rc, _, err = helm_template(chart, *sets)
        check(rc != 0 and needle in err, f"refused: {label}, naming {needle!r}" + ("" if rc != 0 else " (it rendered)"))
    # The Secret must exist before the switch: a render that cannot look it up refuses unless told, explicitly, that the Secrets are there.
    for label, key in (("ClickHouse", CHT), ("Keeper", KPT)):
        extra = [*CAB] if key == KPT else []
        rc, _, err = helm_template(chart, *extra, f"{key}.enabled=true", f"{key}.serverCertSecret.name=nothere", secrets_exist=False)
        check(rc != 0 and "does not exist in namespace" in err and "nothere" in err and "clickhouseTls.serverSecretsExist: true" in err,
              f"refused: {label} enabled with a Secret the render cannot find, and the message names the way out" + ("" if rc != 0 else " (it rendered)"))
        rc, _, err = helm_template(chart, *extra, f"{key}.enabled=true", f"{key}.serverCertSecret.name=nothere")
        check(rc == 0, f"{label}: enabled with a Secret named renders once clickhouseTls.serverSecretsExist says the Secret is there" + ("" if rc == 0 else f": {err[:200]}"))
        rc, _, err = helm_template(chart, *extra, f"{key}.serverCertSecret.name=nothere", secrets_exist=False)
        check(rc == 0, f"{label}: a Secret name with enabled unset renders without a lookup (a name alone restarts nothing)")
    rc, _, err = helm_template(chart, f"{KPT}.enabled=true", f"{KPT}.required=true", f"{KPT}.serverCertSecret.name=kp-tls")
    check(rc != 0 and "has no clickstack.clickhouse.cluster.spec.settings.tls.caBundle" in err, "refused: Keeper required (and enabled) without caBundle on ClickHouse, which leaves replicated writes failing with the pod Ready")
    r = subprocess.run(["helm", "template", "obs", str(chart), "-n", "krateo-system", "--set-string", f"{CHT}.enabled=true", "--set", f"{CHT}.serverCertSecret.name=s"],
                       capture_output=True, text=True)
    check(r.returncode != 0 and "want boolean" in r.stderr, "refused: enabled as the string \"true\" (strict true or false)")
    r = subprocess.run(["helm", "template", "obs", str(chart), "-n", "krateo-system", "--set", f"{CHT}.enabled=true", "--set-string", f"{CHT}.required=yes", "--set", f"{CHT}.serverCertSecret.name=s"],
                       capture_output=True, text=True)
    check(r.returncode != 0 and "want boolean" in r.stderr, "refused: required as the string yes")
    rc, _, err = helm_template(chart, f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name=s", f"{CHT}.skipVerify=true")
    check(rc != 0 and "skipVerify" in err, "refused: a key the schema does not know (skipVerify)")
    rc, _, err = helm_template(chart, f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name=s", f"{CHT}.caBundle.name=x")
    check(rc != 0 and "caBundle" in err, "refused: a caBundle without its key")
    # the Certificate option
    ISS = ["clickhouseTls.certificate.enabled=true", "clickhouseTls.certificate.issuerRef.name=krateo-private-ca"]
    both = [*CAB, f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name=ch-server-tls", f"{KPT}.enabled=true", f"{KPT}.serverCertSecret.name=kp-tls"]
    rc, c_docs, err = helm_template(chart, *ISS, *both, "clickhouseTls.certificate.duration=2160h", "clickhouseTls.certificate.renewBefore=720h",
                                    "clickhouseTls.certificate.clickhouse.extraDnsNames[0]=clickhouse.example.internal")
    check(rc == 0, "certificate.enabled with an issuer and both resources on renders" + ("" if rc == 0 else f": {err[:300]}"))
    if rc == 0:
        certs = {d["metadata"]["name"]: d for d in c_docs if d["kind"] == "Certificate"}
        check(sorted(certs) == ["krateo-clickstack-clickhouse-tls", "krateo-clickstack-keeper-tls"], f"two Certificates: {sorted(certs)}")
        ch_c = certs.get("krateo-clickstack-clickhouse-tls", {}).get("spec", {})
        kp_c = certs.get("krateo-clickstack-keeper-tls", {}).get("spec", {})
        check(ch_c.get("secretName") == "ch-server-tls" and kp_c.get("secretName") == "kp-tls", "each Certificate writes the Secret its resource names in serverCertSecret")
        check(ch_c.get("issuerRef") == {"name": "krateo-private-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"}, f"the issuer is the one named ({ch_c.get('issuerRef')})")
        check(ch_c.get("duration") == "2160h" and ch_c.get("renewBefore") == "720h", "duration and renewBefore are passed")
        check(ch_c.get("usages") == ["server auth", "digital signature"] and ch_c.get("privateKey") == {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Always"},
              "usages server auth and digital signature; ECDSA P-256 with the key renewed (rotationPolicy Always)")
        H = "krateo-clickstack-clickhouse-clickhouse-headless"
        want_names = [H, H + ".krateo-system", H + ".krateo-system.svc", H + ".krateo-system.svc.cluster.local",
                      "*." + H + ".krateo-system.svc", "*." + H + ".krateo-system.svc.cluster.local", "localhost", "clickhouse.example.internal"]
        check(ch_c.get("dnsNames") == want_names, f"ClickHouse names: the bare and short forms, the wildcard for the pods, localhost, the extra one ({len(ch_c.get('dnsNames') or [])} names)")
        K = "krateo-clickstack-keeper-keeper-headless"
        check(kp_c.get("dnsNames", [None])[0] == K and "*." + K + ".krateo-system.svc" in kp_c.get("dnsNames", []) and "clickhouse.example.internal" not in kp_c.get("dnsNames", []),
              "Keeper names: its own headless Service, bare and wildcard, without the ClickHouse extras")
        check(kp_c.get("duration") == "2160h" and kp_c.get("renewBefore") == "720h", "Keeper's Certificate takes the same duration and renewBefore")
    rc, d_docs, err = helm_template(chart, *ISS, *CAB, f"{KPT}.enabled=true", f"{KPT}.serverCertSecret.name=kp-tls", "clickhouseTls.certificate.clusterDomain=cluster.example")
    check(rc == 0 and [d["metadata"]["name"] for d in d_docs if d["kind"] == "Certificate"] == ["krateo-clickstack-keeper-tls"], "Keeper only: one Certificate")
    check(rc == 0 and any(n.endswith(".svc.cluster.example") for d in d_docs if d["kind"] == "Certificate" for n in d["spec"]["dnsNames"]), "clusterDomain is used in the names")
    rc, _, err = helm_template(chart, "clickhouseTls.certificate.enabled=true", *both)
    check(rc != 0 and "issuerRef.name" in err, "refused: certificate.enabled without an issuer name")
    rc, _, err = helm_template(chart, *ISS)
    check(rc != 0 and "nothing to issue" in err, "refused: certificate.enabled while no resource names a Secret")
    rc, _, err = helm_template(chart, "clickhouseTls.certificate.issuerRef.kind=Other")
    check(rc != 0 and "kind" in err, "refused: an issuer kind that is neither Issuer nor ClusterIssuer")
    rc, c_off, err = helm_template(chart, "clickhouseTls.certificate.issuerRef.name=krateo-private-ca")
    check(rc == 0 and not [d for d in c_off if d["kind"] == "Certificate"], "an issuer named but certificate.enabled false: no Certificate")
    # the certificate comes first: a Secret named, tls.enabled still false -> the Certificate renders and the resource is not switched on
    rc, f_docs, err = helm_template(chart, *ISS, f"{CHT}.serverCertSecret.name=ch-server-tls")
    check(rc == 0, "certificate.enabled with a Secret named and tls.enabled unset renders" + ("" if rc == 0 else f": {err[:300]}"))
    if rc == 0:
        f_certs = [d for d in f_docs if d["kind"] == "Certificate"]
        check([d["metadata"]["name"] for d in f_certs] == ["krateo-clickstack-clickhouse-tls"] and f_certs[0]["spec"]["secretName"] == "ch-server-tls",
              "certificate first: one Certificate, for the resource that names a Secret, writing that Secret")
        check(spec(f_docs, "ClickHouseCluster")["settings"]["tls"] == {"serverCertSecret": {"name": "ch-server-tls"}},
              "certificate first: the custom resource carries only the Secret name, no enabled (the operator's default: no TLS)")
    rc, f2_docs, err = helm_template(chart, *ISS, f"{CHT}.enabled=false", f"{CHT}.serverCertSecret.name=ch-server-tls")
    check(rc == 0 and [d["metadata"]["name"] for d in f2_docs if d["kind"] == "Certificate"] == ["krateo-clickstack-clickhouse-tls"], "certificate first, with enabled: false written out: the same Certificate")
    # one Secret named by both, with the certificate option: refused; two different names, or no certificate option: fine
    rc, _, err = helm_template(chart, *ISS, f"{CHT}.serverCertSecret.name=same", f"{KPT}.serverCertSecret.name=same")
    check(rc != 0 and "same Secret" in err, "refused: ClickHouse and Keeper name one Secret while certificate.enabled (two Certificates would write it)" + ("" if rc != 0 else " (it rendered)"))
    rc, s_docs, err = helm_template(chart, *CAB, f"{CHT}.enabled=true", f"{CHT}.serverCertSecret.name=same", f"{KPT}.enabled=true", f"{KPT}.serverCertSecret.name=same")
    check(rc == 0 and not [d for d in s_docs if d["kind"] == "Certificate"], "one Secret named by both without certificate.enabled (your own Secret with every name): renders, no Certificate")
    # old values with null at every level the option reads render as the default (they rendered before the option existed)
    for label, extra in (("keeper.spec.settings: null", ["clickstack.clickhouse.keeper.spec.settings=null"]),
                         ("cluster.spec.settings.tls: null", [f"{CHT}=null"]), ("keeper.spec.settings.tls: null", [f"{KPT}=null"])):
        rc, n_docs, err = helm_template(chart, *extra)
        if rc == 0:
            # the null the user wrote is passed to the custom resource as written (it was before the option existed); nothing else differs
            same = all(v == by_key(off_docs).get(k) for k, v in plain(n_docs).items() if k not in (CH_KEY, KP_KEY)) and len(plain(n_docs)) == len(plain(off_docs))
            dl = [l for k in (CH_KEY, KP_KEY) for l in spec_diff(by_key(off_docs)[k]["spec"], by_key(n_docs)[k]["spec"])]
            check(same and all(l.startswith(".settings") for l in dl), f"{label}: renders; every object but the Secrets is the default's, the two custom resources differ only in the null written ({[l[:50] for l in dl]})")
        else:
            check(False, f"{label}: renders (failed: {err[:200]})")
        rc, n2, err = helm_template(chart, *extra, *ISS)
        check(rc != 0 and "nothing to issue" in err, f"{label} with certificate.enabled: refused with 'nothing to issue', not a template error" + ("" if rc != 0 else " (it rendered)"))

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
