#!/usr/bin/env python3
"""Render checks for the clickstack subchart as krateo-observability wraps it (0.1.65: clickstack 3.8.0; 0.1.67: the dashboard provisioner, confined; 0.1.70: memory limits and one logger; 0.1.71: default Alert and Metric labels; 0.1.74: the certificate-expiry Alert's where).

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
  6. With --old: against the previous release's render (0.1.72), release 0.1.73's claim as this change
     makes it. At the default values 0.1.73 changes one object and nothing else: the Alert
     sre-certificate-expiry-warning, one leaf, its where (it gains the exclusion of cert-manager's
     dynamic_source.go "Certificate needs renewal" line and is otherwise the old where). The snowplow `err`
     arms of sre-rbac-denied-burst and sre-upstream-timeouts are extended tier, so with
     defaultAlerts.extended=true on both sides those two Alerts change too, each in .spec.where only (it gains
     the err arm and keeps the old text arms). No object added or removed, no Secret gains or loses a key
     (Secrets are never printed; only their names), the KeeperCluster, MongoDBCommunity and ClickHouseCluster
     specs identical, no workload, Metric, dashboard or other Alert change. Controls: an extra change in a
     workload (the watcher's memory request) and in MongoDB (members 3) are each reported, alone; a changed
     tile query is reported; another leaf of the Alert is reported; a where that differs from the old one by
     more than the exclusion is reported; another leaf of an arm Alert and a where without the err arm are
     reported; with defaultAlerts.containerLogs=false the comparison also reports the 8 core container-log
     Alerts removed.
     NOTE: this is this change's own claim against 0.1.72. The MongoDB cacheSizeGB removal (a separate
     change in the same release) also alters the MongoDBCommunity spec against 0.1.72: whichever of the two
     merges second folds the other's expectation into this step (the removed key, and the MongoDBCommunity
     spec no longer being identical).
"""
import argparse
import json
import pathlib
import subprocess
import sys

import yaml

APP_TAG = "2.46.0"
failures = []


def check(ok, msg):
    print(f"{'ok  ' if ok else 'FAIL'} {msg}", flush=True)
    if not ok:
        failures.append(msg)
    return ok


def helm_template(chart, *sets):
    args = ["helm", "template", "obs", str(chart), "-n", "krateo-system"]
    for s in sets:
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
    rbac = sorted((d["kind"], d["metadata"].get("namespace", "")) for d in docs if d["kind"] in rbac_kinds)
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
    leftovers = sorted((d["kind"], d["metadata"]["name"]) for d in off_docs if d["kind"] in ("Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding", "Namespace")
                       or d["metadata"]["name"] == "krateo-slo-dashboard")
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
    sec = next(d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "clickstack-secret")
    check(bool((sec.get("stringData") or {}).get("HYPERDX_API_KEY") or (sec.get("data") or {}).get("HYPERDX_API_KEY")),
          "clickstack-secret carries HYPERDX_API_KEY (the key that starts the API's telemetry; the value is not printed)")
    rc, on_docs, err = helm_template(chart, "clickstack.hyperdx.config.HDX_EXPORTER_ENABLED=true")
    check(rc == 0 and effective(on_docs, "HDX_EXPORTER_ENABLED") == "true",
          "control: setting the key to true is seen as true by this check")

    if a.old:
        print(f"\n== 6. against the previous release, 0.1.72 ({a.old})")
        rc, old_docs, err = helm_template(pathlib.Path(a.old))
        if not check(rc == 0, "the previous release renders" + ("" if rc == 0 else f": {err[:300]}")):
            return 1
        rc, old_ext, err = helm_template(pathlib.Path(a.old), "defaultAlerts.extended=true")
        if not check(rc == 0, "the previous release renders with the extended tier" + ("" if rc == 0 else f": {err[:300]}")):
            return 1
        rc, ext_docs, err = helm_template(chart, "defaultAlerts.extended=true")
        if not check(rc == 0, "this release renders with the extended tier" + ("" if rc == 0 else f": {err[:300]}")):
            return 1

        def compare(o_docs, n_docs):
            """What differs between two renders: (changed, removed, added, secret key changes). Secrets are
            compared by key set only (they hold generated values) and are never printed."""
            o, n = by_key(o_docs), by_key(n_docs)
            keys = lambda d: set(d.get("data", {}) | d.get("stringData", {}))
            changed = sorted(k for k in o if k in n and o[k] != n[k] and k[0] != "Secret")
            gone = sorted(k for k in o if k not in n and k[0] != "Secret")
            new = sorted(k for k in n if k not in o and k[0] != "Secret")
            sec = sorted(k for k in o if k[0] == "Secret" and (k not in n or keys(o[k]) != keys(n[k]))) \
                + sorted(k for k in n if k[0] == "Secret" and k not in o)
            return changed, gone, new, sec

        def named(node):
            """A list of objects that all carry a `name` becomes a dict by name, so a leaf's path does not depend
            on the order of containers or env entries."""
            if isinstance(node, dict):
                return {k: named(v) for k, v in node.items()}
            if isinstance(node, list) and node and all(isinstance(x, dict) and "name" in x for x in node):
                return {x["name"]: named(x) for x in node}
            if isinstance(node, list):
                return [named(x) for x in node]
            return node

        def leaves(old_node, new_node, path=""):
            """{path: (old, new)} for every point where the two differ; an object present on one side only is ONE
            entry (its whole value)."""
            if isinstance(old_node, dict) and isinstance(new_node, dict):
                out = {}
                for k in sorted(set(old_node) | set(new_node)):
                    out.update(leaves(old_node.get(k), new_node.get(k), f"{path}.{k}"))
                return out
            return {} if old_node == new_node else {path: (old_node, new_node)}

        def changes(o_docs, n_docs, key):
            """The leaf changes of one object (a Deployment by its pod spec, the CRs by their spec)."""
            o, n = by_key(o_docs)[key], by_key(n_docs)[key]
            return leaves(named(o), named(n))

        # 0.1.73's claim: the certificate-expiry Alert's where gains one exclusion (default values), and with the extended
        # tier the two snowplow-arm Alerts' where gains the err arm. Nothing else.
        ARM_ALERTS = {"sre-rbac-denied-burst": "JSONExtractInt(Body, 'err', 'status') = 403",
                      "sre-upstream-timeouts": "JSONExtractInt(Body, 'err', 'status') IN (504, 429)"}
        CHANGED_ALERT = "sre-certificate-expiry-warning"
        CHANGED_LEAF = ".spec.where"
        EXCLUSION = ("NOT (positionCaseInsensitive(Body, 'dynamic_source.go') > 0 "
                     "AND positionCaseInsensitive(Body, '\"Certificate needs renewal\"') > 0) AND ")
        AFTER = "'repo-mcp-server') AND "

        def is_alert(k):
            return k[0] == "Alert" and k[2] == CHANGED_ALERT

        def unexpected(o_docs, n_docs, extended=False):
            """Every difference other than the certificate-expiry Alert's where, which must change and must be the
            old where plus the exclusion, inserted after the ServiceName list, and, when `extended`, the where of the
            two arm Alerts, which must change by gaining the err arm after the old arms. [] when the two renders
            differ by exactly that. Secrets only by their key set, never printed."""
            ch, gone, new, sec = compare(o_docs, n_docs)
            problems = [f"object removed: {k[0]}/{k[2]}" for k in gone] + [f"object added: {k[0]}/{k[2]}" for k in new]
            problems += [f"Secret {k[2]} gained or lost a key (or is new or gone)" for k in sec]
            allowed = lambda k: is_alert(k) or (extended and k[0] == "Alert" and k[2] in ARM_ALERTS)  # noqa: E731
            problems += [f"{k[0]}/{k[2]} changes (only the {CHANGED_ALERT} Alert's where may"
                         + (f", and the where of {' and '.join(ARM_ALERTS)}" if extended else "") + ")"
                         for k in ch if not allowed(k)]
            if extended:
                for name, arm in ARM_ALERTS.items():
                    ak2 = next((k for k in ch if k[0] == "Alert" and k[2] == name), None)
                    if ak2 is None:
                        problems.append(f"Alert/{name} does not change")
                        continue
                    got2 = changes(o_docs, n_docs, ak2)
                    for path in sorted(got2):
                        if path != CHANGED_LEAF:
                            problems.append(f"Alert/{name} {path}: got {json.dumps(got2.get(path))[:200]}, want no change")
                    if CHANGED_LEAF in got2:
                        ow, nw = got2[CHANGED_LEAF]
                        if arm not in str(nw) or arm in str(ow) or not str(nw).startswith(str(ow).rstrip(")")):
                            problems.append(f"Alert/{name} where does not gain the err arm {arm} after the old arms")
            alerts = [k for k in ch if is_alert(k)]
            if not alerts:
                problems.append(f"Alert/{CHANGED_ALERT} does not change")
            for k in alerts:
                got = changes(o_docs, n_docs, k)
                for path in sorted(got):
                    if path != CHANGED_LEAF:
                        problems.append(f"Alert/{CHANGED_ALERT} {path}: got {json.dumps(got.get(path))[:200]}, want no change")
                if CHANGED_LEAF in got:
                    old_w, new_w = got[CHANGED_LEAF]
                    if old_w is None or new_w is None or AFTER not in old_w or old_w.replace(AFTER, AFTER + EXCLUSION, 1) != new_w:
                        problems.append(f"Alert/{CHANGED_ALERT} {CHANGED_LEAF} is not the old where plus the exclusion: {json.dumps(new_w)[:200]}")
            return problems

        changed, gone, new, sec = compare(old_docs, docs)
        names = lambda ks: [f"{k[0]}/{k[2]}" for k in ks]
        print(f"     changed (Secrets compared by key only): {len(changed)} objects  removed: {names(gone)}  added: {names(new)}")
        check(not gone and not new, f"no object removed, none added ({names(gone + new)})")
        check([k[2] for k in changed] == [CHANGED_ALERT] and is_alert(changed[0]),
              f"only the Alert {CHANGED_ALERT} changed ({names(changed)})")
        check(not sec, f"no Secret gains or loses a key ({[k[2] for k in sec]})")
        probs = unexpected(old_docs, docs)
        check(not probs, f"the Alert {CHANGED_ALERT} changes in its where, by the exclusion; nothing else")
        for line in probs[:10]:
            print(f"       {line}")
        for kind in ("KeeperCluster", "MongoDBCommunity", "ClickHouseCluster"):
            check(spec(old_docs, kind) == spec(docs, kind), f"the {kind} spec is identical to the previous release's")
        # With the extended tier on both sides: the certificate Alert and the two arm Alerts, nothing else.
        e_changed, e_gone, e_new, e_sec = compare(old_ext, ext_docs)
        print(f"     extended tier on, changed: {names(e_changed)}  removed: {names(e_gone)}  added: {names(e_new)}")
        check(sorted(k[2] for k in e_changed) == sorted([CHANGED_ALERT, *ARM_ALERTS]) and all(k[0] == "Alert" for k in e_changed)
              and not e_gone and not e_new and not e_sec,
              f"extended: only the Alerts {CHANGED_ALERT}, {' and '.join(ARM_ALERTS)} changed, no object added or removed, no Secret key moved ({names(e_changed)})")
        e_probs = unexpected(old_ext, ext_docs, extended=True)
        check(not e_probs, "extended: the certificate Alert changes by the exclusion and each arm Alert by the err arm in .spec.where only; nothing else")
        for line in e_probs[:10]:
            print(f"       {line}")
        for kind in ("KeeperCluster", "MongoDBCommunity", "ClickHouseCluster"):
            check(spec(old_ext, kind) == spec(ext_docs, kind), f"extended: the {kind} spec is identical to the previous release's")
        tampered = json.loads(json.dumps(ext_docs))
        arm_key = next(k for k in by_key(tampered) if k[0] == "Alert" and k[2] in ARM_ALERTS)
        by_key(tampered)[arm_key]["spec"]["threshold"] = 1
        t2 = unexpected(old_ext, tampered, extended=True)
        check(len(t2) == 1 and f"Alert/{arm_key[2]} .spec.threshold" in t2[0] and "want no change" in t2[0],
              f"control: another change in {arm_key[2]} is reported, and it alone ({[p[:110] for p in t2]})")
        tampered = json.loads(json.dumps(ext_docs))
        by_key(tampered)[arm_key]["spec"]["where"] = by_key(old_ext)[arm_key]["spec"]["where"] + " "
        t3 = unexpected(old_ext, tampered, extended=True)
        check(any("does not gain the err arm" in p for p in t3), f"control: a where without the err arm is reported ({[p[:110] for p in t3]})")
        check(len(unexpected(old_ext, old_ext, extended=True)) == 3 and sorted(unexpected(old_ext, old_ext, extended=True)) == sorted(
                  [f"Alert/{CHANGED_ALERT} does not change", *[f"Alert/{n} does not change" for n in ARM_ALERTS]]),
              "control: two identical extended renders are reported as no Alert changing")
        # Negative controls: a change the expectation does not name is reported, alone.
        for label, sets, want in (
                ("an extra change in the Deployment (the watcher's memory request)",
                 ["clickstack.hyperdx.dashboards.resources.requests.memory=80Mi"], "Deployment/krateo-clickstack changes"),
                ("an extra change in MongoDB (members 3)", ["clickstack.mongodb.spec.members=3"], "MongoDBCommunity/krateo-clickstack-mongodb changes")):
            rc, c_docs, err = helm_template(chart, *sets)
            if check(rc == 0, f"control: {label} renders" + ("" if rc == 0 else f": {err[:300]}")):
                c_probs = unexpected(old_docs, c_docs)
                check(len(c_probs) == 1 and want in c_probs[0], f"control: {label} is reported, and it alone ({[p[:110] for p in c_probs]})")
        # Negative control: a changed tile query in the SLO dashboard is reported, alone.
        tampered = json.loads(json.dumps(docs))
        cm = by_key(tampered)[("ConfigMap", "krateo-dashboards", "krateo-slo-dashboard")]
        for k, v in cm["data"].items():
            dash = json.loads(v)
            dash["tiles"][0]["config"]["sqlTemplate"] += " "
            cm["data"][k] = json.dumps(dash)
        t_probs = unexpected(old_docs, tampered)
        check(len(t_probs) == 1 and "ConfigMap/krateo-slo-dashboard changes" in t_probs[0], f"control: a changed tile query is reported, and it alone ({t_probs})")
        # Negative control: another leaf of the Alert (its threshold) is reported, alone.
        tampered = json.loads(json.dumps(docs))
        ak = [k for k in by_key(tampered) if is_alert(k)][0]
        by_key(tampered)[ak]["spec"]["threshold"] = 7
        a_probs = unexpected(old_docs, tampered)
        check(len(a_probs) == 1 and f"Alert/{CHANGED_ALERT} .spec.threshold" in a_probs[0] and "want no change" in a_probs[0],
              f"control: another change in the Alert is reported, and it alone ({[p[:110] for p in a_probs]})")
        # Negative control: a where that is the old one plus the exclusion AND something more is reported, alone.
        tampered = json.loads(json.dumps(docs))
        by_key(tampered)[ak]["spec"]["where"] += " AND 1 = 1"
        w_probs = unexpected(old_docs, tampered)
        check(len(w_probs) == 1 and "is not the old where plus the exclusion" in w_probs[0],
              f"control: a where with more than the exclusion is reported, and it alone ({[p[:110] for p in w_probs]})")
        check(unexpected(old_docs, old_docs) == [f"Alert/{CHANGED_ALERT} does not change"],
              "control: two identical renders are reported as the Alert not changing")
        # Negative control for the comparator: with the flag false the new render drops Alerts, which must show as removed.
        rc, off_docs, err = helm_template(chart, "defaultAlerts.containerLogs=false")
        if check(rc == 0, "control: containerLogs=false renders" + ("" if rc == 0 else f": {err[:300]}")):
            c_changed, c_gone, c_new, c_sec = compare(old_docs, off_docs)
            check(sorted(k[2] for k in c_gone) == sorted([
                "sre-alert-provider-stalled", "sre-app-out-of-memory", "sre-app-panic", "sre-certificate-expiry-warning",
                "sre-incident-checks-unknown", "sre-krateo-composition-reconcile-error", "sre-rest-controller-vendor-5xx",
                "sre-rest-controller-vendor-5xx-persistent"]) and all(k[0] == "Alert" for k in c_gone) and not c_new,
                f"control: with containerLogs=false the comparison reports exactly the 8 core container-log Alerts removed ({names(c_gone)})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
