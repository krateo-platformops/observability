#!/usr/bin/env python3
"""Render checks for the clickstack subchart as krateo-observability wraps it (0.1.65: clickstack 3.8.0; 0.1.67: the dashboard provisioner, confined; 0.1.70: memory limits and one logger; 0.1.71: default Alert and Metric labels).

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
  6. With --old: against the previous release's render (0.1.77), release 0.1.78's full claim. Chart.yaml differs only in
     `version`. At the default values and with the extended tier, the ONLY object that differs is the ClickHouseCluster, and
     the only object added is the Secret clickhouse-portal-rollup-credentials (username, password, password_sha256_hex). In
     the ClickHouseCluster spec exactly three things are new: the container env variable CLICKHOUSE_USER_PORTAL_ROLLUP_SHA256
     (that Secret's password_sha256_hex; a new variable changes the pod template, so ClickHouse rolls once), the user
     portal_rollup (profile default, hash from that variable, ONE grants statement naming exactly its per-table privileges
     and no database-wide grant, no DROP or TRUNCATE), and five SELECT grants for snowplow_reader on the five rollup tables
     (never on the state table). The collectors' writer gains nothing. Every other document, the KeeperCluster, the
     MongoDBCommunity spec and every workload spec are identical; the Alert counts are 36 and 43 as before.
     Controls: an extra grant for snowplow_reader or portal_rollup, a database-wide grant, a second grants item, a grant the
     collectors' writer gains, an inline hash, the env variable on another user's Secret, an extra ClickHouseCluster change,
     an extra Deployment change, a planted object, a removed Alert, a missing Secret, and two identical renders.
     This is release 0.1.78's own claim: the step that runs it names the old commit.
"""
import argparse
import json
import pathlib
import re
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
        print(f"\n== 6. against the previous release, 0.1.77 ({a.old})")
        old_chart = pathlib.Path(a.old)
        sets_by_tier = {"default": [], "extended": ["defaultAlerts.extended=true"]}
        renders = {}
        for tier, sets in sets_by_tier.items():
            rc, o_docs, err = helm_template(old_chart, *sets)
            if not check(rc == 0, f"the previous release renders at the {tier} values" + ("" if rc == 0 else f": {err[:300]}")):
                return 1
            rc, n_docs, err = helm_template(chart, *sets)
            if not check(rc == 0, f"this release renders at the {tier} values" + ("" if rc == 0 else f": {err[:300]}")):
                return 1
            renders[tier] = (o_docs, n_docs)

        CH = ("ClickHouseCluster", "", "krateo-clickstack-clickhouse")
        SECRET = ("Secret", "", "clickhouse-portal-rollup-credentials")
        ENV = "CLICKHOUSE_USER_PORTAL_ROLLUP_SHA256"
        ROLLUPS = ["krateo_portal_error_1m", "krateo_portal_usage_1m", "krateo_portal_hist_1m", "krateo_portal_log_stream", "krateo_portal_log_services"]
        # portal_rollup's statement, object by object (privileges as written), and the five grants snowplow_reader gains.
        PORTAL_ROLLUP = {
            **{f"default.{t}": "ALTER DELETE, ALTER MODIFY TTL, CREATE TABLE, INSERT, SELECT" for t in ROLLUPS},
            "default.otel_logs": "SELECT", "default.otel_metrics_gauge": "SELECT", "default.otel_metrics_histogram": "SELECT",
            "default.krateo_portal_rollup_state": "CREATE TABLE, INSERT, SELECT",
            **{f"default.{t}_mv": "CREATE VIEW" for t in ROLLUPS},
        }
        READER_GAINS = {f"default.{t}": "SELECT" for t in ROLLUPS}

        def grants(statement):
            """'GRANT a, b ON x, c ON y' -> {object: sorted privileges}; the objects are never ON *.* or a database."""
            out = {}
            for privs, obj in re.findall(r"([A-Z][A-Z ]*(?:, [A-Z][A-Z ]*)*) ON ([\w.*]+)", " ".join(statement.split()).removeprefix("GRANT ")):
                out[obj] = ", ".join(sorted(x.strip() for x in privs.split(",")))
            return out

        def ch_spec(docs_):
            return by_key(docs_)[CH]["spec"]

        def users(docs_):
            return ch_spec(docs_)["settings"]["extraUsersConfig"]["users"]

        def one_statement(user_cfg):
            g = user_cfg["grants"]
            return g[0]["query"] if len(g) == 1 else None

        def normalised(docs_):
            """The new ClickHouseCluster spec with this release's three additions taken out again."""
            sp = json.loads(json.dumps(ch_spec(docs_)))
            sp["containerTemplate"]["env"] = [e for e in sp["containerTemplate"]["env"] if e["name"] != ENV]
            sp["settings"]["extraUsersConfig"]["users"].pop("portal_rollup", None)
            sr = sp["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0]
            g = grants(sr["query"])
            for obj in READER_GAINS:
                g.pop(obj, None)
            sr["query"] = g  # compared as a dict, below, against the old statement parsed the same way
            return sp

        def old_normalised(docs_):
            sp = json.loads(json.dumps(ch_spec(docs_)))
            sr = sp["settings"]["extraUsersConfig"]["users"]["snowplow_reader"]["grants"][0]
            sr["query"] = grants(sr["query"])
            return sp

        def claim_problems(o_docs, n_docs):
            """Everything this release may change, and nothing else. [] when the two renders differ by exactly that."""
            out = []
            o, n = by_key(o_docs), by_key(n_docs)
            keys = lambda d: sorted(set(d.get("data", {}) | d.get("stringData", {})))
            out += [f"object removed: {k[0]}/{k[2]}" for k in o if k not in n]
            out += [f"object added: {k[0]}/{k[2]}" for k in n if k not in o and k != SECRET]
            if SECRET not in n:
                out.append("the Secret clickhouse-portal-rollup-credentials is not rendered")
            elif keys(n[SECRET]) != ["password", "password_sha256_hex", "username"]:
                out.append(f"Secret clickhouse-portal-rollup-credentials has keys {keys(n[SECRET])}")
            for k in o:
                if k in n and k[0] == "Secret" and keys(o[k]) != keys(n[k]):
                    out.append(f"Secret {k[2]} gained or lost a key")
                if k in n and k[0] != "Secret" and k != CH and o[k] != n[k]:
                    out.append(f"{k[0]}/{k[2]} changes (nothing but the ClickHouseCluster may)")
            if CH in o and CH in n:
                if normalised(n_docs) != old_normalised(o_docs):
                    out.append("the ClickHouseCluster differs in something other than the env variable, the portal_rollup user and snowplow_reader's five grants: "
                               + "; ".join(spec_diff(old_normalised(o_docs), normalised(n_docs))[:3]))
                envs = [e for e in ch_spec(n_docs)["containerTemplate"]["env"] if e["name"] == ENV]
                if envs != [{"name": ENV, "valueFrom": {"secretKeyRef": {"name": "clickhouse-portal-rollup-credentials", "key": "password_sha256_hex"}}}]:
                    out.append(f"the env variable {ENV} is not the Secret's password_sha256_hex ({envs})")
                us = users(n_docs)
                pr = us.get("portal_rollup")
                if pr is None:
                    out.append("the user portal_rollup is missing")
                else:
                    if pr.get("password_sha256_hex") != {"@from_env": ENV} or pr.get("profile") != "default":
                        out.append(f"portal_rollup: password or profile is not the chart's ({pr.get('profile')})")
                    st = one_statement(pr)
                    if st is None:
                        out.append("portal_rollup has more than one grants item (users.d reads only the first)")
                    elif grants(st) != PORTAL_ROLLUP or not st.lstrip().startswith("GRANT ") or "GRANT OPTION" in st:
                        out.append(f"portal_rollup's grants are not exactly the named ones: {sorted(set(grants(st).items()) ^ set(PORTAL_ROLLUP.items()))[:4]}")
                    if any(obj.endswith(".*") or obj in ("*", "default", "system") for obj in grants(st or "")):
                        out.append("portal_rollup has a database-wide or *.* grant")
                sr = us["snowplow_reader"]
                st = one_statement(sr)
                if st is None:
                    out.append("snowplow_reader has more than one grants item")
                else:
                    gained = {k: v for k, v in grants(st).items() if k not in grants(one_statement(users(o_docs)["snowplow_reader"]))}
                    if gained != READER_GAINS:
                        out.append(f"snowplow_reader gains {gained}, not exactly the five rollup tables with SELECT")
                    if "krateo_portal_rollup_state" in st:
                        out.append("snowplow_reader can read krateo_portal_rollup_state")
                if us["otel_writer"] != users(o_docs)["otel_writer"]:
                    out.append("otel_writer changes (the collectors' writer gains nothing)")
            return out

        names = lambda ks: [f"{k[0]}/{k[2]}" for k in ks]

        def compare(o_docs, n_docs):
            o, n = by_key(o_docs), by_key(n_docs)
            changed = sorted(k for k in o if k in n and o[k] != n[k] and k[0] != "Secret")
            return changed, sorted(k for k in o if k not in n), sorted(k for k in n if k not in o)

        # Chart.yaml: only `version` differs in what helm reads (annotations included), and no template reads it.
        o_chart = yaml.safe_load((old_chart / "Chart.yaml").read_text())
        n_chart = yaml.safe_load((chart / "Chart.yaml").read_text())
        check(o_chart["version"] == "0.1.77" and n_chart["version"] == "0.1.78", f"the versions are 0.1.77 -> 0.1.78 ({o_chart['version']} -> {n_chart['version']})")
        rest = lambda c: {k: v for k, v in c.items() if k != "version"}
        check(rest(o_chart) == rest(n_chart), "Chart.yaml differs only in `version` (annotations, dependencies, appVersion identical)")
        check(rest(o_chart) != {**rest(n_chart), "appVersion": "x"}, "control: this Chart.yaml comparison sees a changed field")

        for tier, (o_d, n_d) in renders.items():
            changed, gone, new = compare(o_d, n_d)
            print(f"     {tier} values, changed (Secrets compared by key only): {names(changed)}  added: {names(new)}  removed: {names(gone)}")
            check(changed == [CH] and new == [SECRET] and not gone,
                  f"{tier}: the only object that differs is the ClickHouseCluster, and the only one added is Secret clickhouse-portal-rollup-credentials "
                  f"(changed {names(changed)}, added {names(new)}, removed {names(gone)})")
            check(claim_problems(o_d, n_d) == [], f"{tier}: the renders differ by 0.1.78's claim and nothing else ({claim_problems(o_d, n_d)})")
            for kind in ("KeeperCluster", "MongoDBCommunity"):
                check(spec(o_d, kind) == spec(n_d, kind), f"{tier}: the {kind} spec is identical to the previous release's")
            for kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"):
                o = sorted((d["metadata"]["name"], json.dumps(d.get("spec"), sort_keys=True)) for d in o_d if d["kind"] == kind)
                n = sorted((d["metadata"]["name"], json.dumps(d.get("spec"), sort_keys=True)) for d in n_d if d["kind"] == kind)
                check(o == n, f"{tier}: every {kind} spec is identical to the previous release's ({len(n)} objects)")
        o_ext, n_ext = renders["extended"]
        o_def, n_def = renders["default"]
        check(len([d for d in n_ext if d["kind"] == "Alert"]) == len([d for d in o_ext if d["kind"] == "Alert"]) == 43
              and len([d for d in n_def if d["kind"] == "Alert"]) == len([d for d in o_def if d["kind"] == "Alert"]) == 36,
              "the Alert counts are unchanged (extended 43, default 36)")
        # The Secret holds a generated password; only its key set is compared, and it is a Secret the user's env variable names.
        check(by_key(n_def)[SECRET]["metadata"]["namespace"] == by_key(n_def)[("Secret", "krateo-system", "clickhouse-slo-rollup-credentials")]["metadata"]["namespace"] if ("Secret", "krateo-system", "clickhouse-slo-rollup-credentials") in by_key(n_def) else True,
              "the new Secret is in the release namespace, like the other users'")

        # Negative controls: a change the claim does not name is reported, alone, and every part of the claim can fail.
        def mutate(fn):
            t = json.loads(json.dumps(n_ext))
            fn(by_key(t)[CH]["spec"])
            return t

        def one(label, docs_, needle):
            t = claim_problems(o_ext, docs_)
            check(len(t) >= 1 and any(needle in x for x in t), f"control: {label} is reported ({[p[:120] for p in t]})")

        def add_to(user, extra):
            def go(sp):
                u = sp["settings"]["extraUsersConfig"]["users"][user]
                u["grants"][0]["query"] = u["grants"][0]["query"].rstrip() + extra
            return go

        one("an extra grant for snowplow_reader on the state table", mutate(add_to("snowplow_reader", ", SELECT ON default.krateo_portal_rollup_state")), "snowplow_reader")
        one("an extra grant for portal_rollup (DROP on a rollup table)", mutate(add_to("portal_rollup", ", DROP ON default.krateo_portal_error_1m")), "portal_rollup's grants")
        one("a database-wide grant for portal_rollup", mutate(add_to("portal_rollup", ", SELECT ON default.*")), "portal_rollup")
        one("a second grants item on portal_rollup", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["portal_rollup"]["grants"].append({"query": "GRANT SELECT ON default.krateo_audit"})), "more than one grants item")
        one("a grant the collectors' writer gains", mutate(add_to("otel_writer", ", SELECT ON default.krateo_portal_error_1m")), "otel_writer")
        one("an inline password hash on portal_rollup", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["portal_rollup"].update(password_sha256_hex="00" * 32)), "password or profile")
        one("the env variable pointing at another user's Secret", mutate(lambda sp: [e["valueFrom"]["secretKeyRef"].update(name="clickhouse-slo-rollup-credentials") for e in sp["containerTemplate"]["env"] if e["name"] == ENV]), "is not the Secret's")
        one("an extra change in the ClickHouseCluster (a replica count)", mutate(lambda sp: sp.update(replicas=sp.get("replicas", 1) + 1)), "something other than")
        one("an extra change in a Deployment", [({**d, "spec": {**d["spec"], "replicas": 9}} if d["kind"] == "Deployment" else d) for d in n_ext], "changes (nothing but the ClickHouseCluster may)")
        one("a planted object", json.loads(json.dumps(n_ext)) + [{"kind": "ConfigMap", "metadata": {"name": "planted", "namespace": "x"}}], "object added: ConfigMap/planted")
        one("a removed Alert", [d for d in n_ext if not (d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic")], "object removed: Alert/sre-app-panic")
        one("the Secret missing", [d for d in n_ext if not (d["kind"] == "Secret" and d["metadata"]["name"] == "clickhouse-portal-rollup-credentials")], "is not rendered")
        t = claim_problems(o_ext, o_ext)
        check(t != [] and any("portal_rollup" in x for x in t), f"control: two identical renders are reported (the claim can fail) ({[p[:100] for p in t]})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
