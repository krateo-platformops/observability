#!/usr/bin/env python3
"""Render checks for the clickstack subchart as krateo-observability wraps it (0.1.65: clickstack 3.8.0; 0.1.67: the dashboard provisioner, confined; 0.1.70: memory limits and one logger; 0.1.71: default Alert and Metric labels; 0.1.85: gateway-writer, sandbox-reader and GET /sandbox-verdict).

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
  6. With --old: against the previous release's render (0.1.84), release 0.1.85's full claim. Chart.yaml differs only in
     `version`. At the default values and with the extended tier, the ONLY object that differs is the ClickHouseCluster, and
     the only objects added are the Secrets gateway-writer, sandbox-reader and billing-mv-definer (username, password,
     password_sha256_hex) and clickhouse-sandbox-endpoint (server-url, username, password). In the ClickHouseCluster spec exactly these are new: the
     container env variables CLICKHOUSE_USER_GATEWAY_WRITER_SHA256 and CLICKHOUSE_USER_SANDBOX_READER_SHA256 (each the
     Secret's password_sha256_hex; new variables change the pod template, so ClickHouse rolls once); the user gateway-writer
     (profile ingest, hash from its variable, ONE grants statement: INSERT on otel_metrics_gauge, otel_metrics_sum and
     otel_metrics_histogram and nothing else); the user sandbox-reader (profile sandbox_reader, ONE grants statement: SELECT on
     the same three tables, and the row filter on the histogram table that shows it only krateo.usage.* rows); the profile
     sandbox_reader, written out in full; the billing views (docs/billing-views.md): the env variable
     CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256, the user billing-mv-definer (profile default, networks ::1 and 127.0.0.1 as
     two ip items, ONE grants statement: SELECT on the two source metric tables, INSERT on showback.usage_records and
     cmp.health_records), the profile ingest (`default` plus materialized_views_ignore_errors = 1, which only gateway-writer
     runs under; otel_writer stays on default) and exactly six startup scripts after the existing one (the showback
     database, the two target tables, the three views, each CREATE ... IF NOT EXISTS); and ONE http_handlers rule, GET /sandbox-verdict, right after /events, whose query is
     files/sandbox-verdict.sql byte for byte. No other user changes. Every other document, the KeeperCluster, the
     MongoDBCommunity spec and every workload spec are identical; the Alert counts are 36 and 43 as before.
     Controls: an extra grant for either user, a database-wide grant, a second grants item, a grant the collectors' writer
     gains, an inline hash, another profile, a looser profile limit, another row filter, the env variable on another user's
     Secret, the rule in the wrong place, a changed handler query, the rule gone, a second new rule, an extra
     ClickHouseCluster change, an extra Deployment change, a planted object, a removed Alert, each Secret missing, and two
     identical renders.
     This is release 0.1.85's own claim: the step that runs it names the old commit.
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
        print(f"\n== 6. against the previous release, 0.1.84 ({a.old})")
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
        SECRET = ("Secret", "", "gateway-writer")
        # Every Secret this release adds, by name, and the keys each must carry (never their values).
        NEW_SECRETS = {"gateway-writer": ["password", "password_sha256_hex", "username"],
                       "sandbox-reader": ["password", "password_sha256_hex", "username"],
                       "clickhouse-sandbox-endpoint": ["password", "server-url", "username"],
                       "billing-mv-definer": ["password", "password_sha256_hex", "username"]}
        NEW_KEYS = {("Secret", "", n) for n in NEW_SECRETS}
        ENV = "CLICKHOUSE_USER_GATEWAY_WRITER_SHA256"
        SB_ENV = "CLICKHOUSE_USER_SANDBOX_READER_SHA256"
        BM_ENV = "CLICKHOUSE_USER_BILLING_MV_DEFINER_SHA256"
        BM_GRANT = {"default.otel_metrics_gauge": "SELECT", "default.otel_metrics_sum": "SELECT",
                    "showback.usage_records": "INSERT", "cmp.health_records": "INSERT"}
        INGEST = {"profile": "default", "materialized_views_ignore_errors": 1}
        # The startup scripts: the old list, then exactly these six CREATE ... IF NOT EXISTS, in this order (their text is
        # held by tests/billing-views-docker.py).
        LLM_SCRIPT = {"query": "CREATE DATABASE IF NOT EXISTS llm_usage ENGINE = Atomic"}
        WANT_OBJS = ["DATABASE showback", "TABLE showback.usage_records", "TABLE cmp.health_records",
                     "MATERIALIZED VIEW showback.mv_otel_usage_gauge", "MATERIALIZED VIEW showback.mv_otel_usage_sum",
                     "MATERIALIZED VIEW cmp.mv_otel_health"]
        SB_GRANT = {f"default.otel_metrics_{t}": "SELECT" for t in ("gauge", "sum", "histogram")}
        SB_FILTER = {"default": {"otel_metrics_histogram": {"filter": "startsWith(MetricName, 'krateo.usage.')"}}}
        GiB = 1024 ** 3
        SB_PROFILE = {"readonly": 2, "cancel_http_readonly_queries_on_client_close": 1, "max_execution_time": 10, "max_threads": 2,
                      "max_rows_to_read": 20000000, "max_bytes_to_read": 2 * GiB, "max_memory_usage": GiB // 2,
                      "max_concurrent_queries_for_user": 8,
                      "constraints": {"max_execution_time": {"max": 10}, "max_threads": {"max": 2},
                                      "max_rows_to_read": {"max": 20000000}, "max_bytes_to_read": {"max": 2 * GiB},
                                      "max_memory_usage": {"max": GiB // 2}, "max_concurrent_queries_for_user": {"const": True}}}
        SQL = (chart / "files" / "sandbox-verdict.sql").read_text()
        SB_RULE = {"url": "/sandbox-verdict", "methods": "GET",
                   "handler": {"type": "predefined_query_handler", "query": SQL,
                               "http_response_headers": {"Content-Type": "application/json; charset=UTF-8"}}}
        # gateway-writer's one statement, object by object (privileges as written).
        GATEWAY_WRITER = {f"default.{t}": "INSERT" for t in ("otel_metrics_gauge", "otel_metrics_sum", "otel_metrics_histogram")}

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
            """The new ClickHouseCluster spec with this release's two additions taken out again."""
            sp = json.loads(json.dumps(ch_spec(docs_)))
            sp["containerTemplate"]["env"] = [e for e in sp["containerTemplate"]["env"] if e["name"] not in (ENV, SB_ENV, BM_ENV)]
            sp["settings"]["extraUsersConfig"]["users"].pop("gateway-writer", None)
            sp["settings"]["extraUsersConfig"]["users"].pop("sandbox-reader", None)
            sp["settings"]["extraUsersConfig"]["users"].pop("billing-mv-definer", None)
            sp["settings"]["extraUsersConfig"]["profiles"].pop("ingest", None)
            scr = sp["settings"]["extraConfig"]["startup_scripts"]["scripts"]
            tail = scr[-1:] if scr and scr[-1] == LLM_SCRIPT else []  # the llm_usage database (0.1.83) stays LAST, after the billing scripts
            body = scr[:len(scr) - len(tail)]
            sp["settings"]["extraConfig"]["startup_scripts"]["scripts"] = body[:len(body) - len(WANT_OBJS)] + tail
            sp["settings"]["extraUsersConfig"]["profiles"].pop("sandbox_reader", None)
            rules = sp["settings"]["extraConfig"]["http_handlers"]["rule"]
            sp["settings"]["extraConfig"]["http_handlers"]["rule"] = [r_ for r_ in rules if r_.get("url") != "/sandbox-verdict"]
            return sp

        def claim_problems(o_docs, n_docs):
            """Everything this release may change, and nothing else. [] when the two renders differ by exactly that."""
            out = []
            o, n = by_key(o_docs), by_key(n_docs)
            keys = lambda d: sorted(set(d.get("data", {}) | d.get("stringData", {})))
            out += [f"object removed: {k[0]}/{k[2]}" for k in o if k not in n]
            out += [f"object added: {k[0]}/{k[2]}" for k in n if k not in o and k not in NEW_KEYS]
            for sk, want_keys in zip(sorted(NEW_KEYS), [NEW_SECRETS[k_[2]] for k_ in sorted(NEW_KEYS)]):
                if sk not in n:
                    out.append(f"the Secret {sk[2]} is not rendered")
                elif keys(n[sk]) != want_keys:
                    out.append(f"Secret {sk[2]} has keys {keys(n[sk])}")
            for k in o:
                if k in n and k[0] == "Secret" and keys(o[k]) != keys(n[k]):
                    out.append(f"Secret {k[2]} gained or lost a key")
                if k in n and k[0] != "Secret" and k != CH and o[k] != n[k]:
                    out.append(f"{k[0]}/{k[2]} changes (nothing but the ClickHouseCluster may)")
            if CH in o and CH in n:
                if normalised(n_docs) != json.loads(json.dumps(ch_spec(o_docs))):
                    out.append("the ClickHouseCluster differs in something other than the env variable and the gateway-writer user: "
                               + "; ".join(spec_diff(ch_spec(o_docs), normalised(n_docs))[:3]))
                envs = [e for e in ch_spec(n_docs)["containerTemplate"]["env"] if e["name"] == ENV]
                if envs != [{"name": ENV, "valueFrom": {"secretKeyRef": {"name": "gateway-writer", "key": "password_sha256_hex"}}}]:
                    out.append(f"the env variable {ENV} is not the Secret's password_sha256_hex ({envs})")
                us = users(n_docs)
                gw = us.get("gateway-writer")
                if gw is None:
                    out.append("the user gateway-writer is missing")
                else:
                    if gw.get("password_sha256_hex") != {"@from_env": ENV} or gw.get("profile") != "ingest":
                        out.append(f"gateway-writer: password or profile is not the chart's ({gw.get('profile')})")
                    if set(gw) - {"password_sha256_hex", "profile", "grants"}:
                        out.append(f"gateway-writer has other keys: {sorted(set(gw) - {'password_sha256_hex', 'profile', 'grants'})}")
                    st = one_statement(gw)
                    if st is None:
                        out.append("gateway-writer has more than one grants item (users.d reads only the first)")
                    elif grants(st) != GATEWAY_WRITER or not st.lstrip().startswith("GRANT ") or "GRANT OPTION" in st:
                        out.append(f"gateway-writer's grants are not exactly the named ones: {sorted(set(grants(st).items()) ^ set(GATEWAY_WRITER.items()))[:4]}")
                    if any(obj.endswith(".*") or obj in ("*", "default", "system") for obj in grants(st or "")):
                        out.append("gateway-writer has a database-wide or *.* grant")
                for u in us:
                    if u not in ("gateway-writer", "sandbox-reader", "billing-mv-definer") and us[u] != users(o_docs).get(u):
                        out.append(f"user {u} changes (nothing but gateway-writer, sandbox-reader and billing-mv-definer may)")
                # The sandbox verdict: the env variable, the user, the profile and ONE rule right after /events.
                sb_envs = [e for e in ch_spec(n_docs)["containerTemplate"]["env"] if e["name"] == SB_ENV]
                if sb_envs != [{"name": SB_ENV, "valueFrom": {"secretKeyRef": {"name": "sandbox-reader", "key": "password_sha256_hex"}}}]:
                    out.append(f"the env variable {SB_ENV} is not the Secret sandbox-reader's password_sha256_hex ({sb_envs})")
                sb = us.get("sandbox-reader")
                if sb is None:
                    out.append("the user sandbox-reader is missing")
                else:
                    if sb.get("password_sha256_hex") != {"@from_env": SB_ENV} or sb.get("profile") != "sandbox_reader":
                        out.append(f"sandbox-reader: password or profile is not the chart's ({sb.get('profile')})")
                    st = one_statement(sb)
                    if st is None:
                        out.append("sandbox-reader has more than one grants item (users.d reads only the first)")
                    elif grants(st) != SB_GRANT or not st.lstrip().startswith("GRANT ") or "GRANT OPTION" in st:
                        out.append(f"sandbox-reader's grants are not exactly the three metric tables with SELECT: {sorted(set(grants(st).items()) ^ set(SB_GRANT.items()))[:4]}")
                    if sb.get("databases") != SB_FILTER:
                        out.append("sandbox-reader's row filter is not the krateo.usage. filter on the histogram table")
                    if set(sb) - {"password_sha256_hex", "profile", "grants", "databases"}:
                        out.append(f"sandbox-reader has other keys: {sorted(set(sb) - {'password_sha256_hex', 'profile', 'grants', 'databases'})}")
                # The billing views: the definer's env variable, user and grants, the ingest profile, six startup scripts.
                bm_envs = [e for e in ch_spec(n_docs)["containerTemplate"]["env"] if e["name"] == BM_ENV]
                if bm_envs != [{"name": BM_ENV, "valueFrom": {"secretKeyRef": {"name": "billing-mv-definer", "key": "password_sha256_hex"}}}]:
                    out.append(f"the env variable {BM_ENV} is not the Secret billing-mv-definer's password_sha256_hex ({bm_envs})")
                bm = us.get("billing-mv-definer")
                if bm is None:
                    out.append("the user billing-mv-definer is missing")
                else:
                    if bm.get("password_sha256_hex") != {"@from_env": BM_ENV} or bm.get("profile") != "default":
                        out.append(f"billing-mv-definer: password or profile is not the chart's ({bm.get('profile')})")
                    if bm.get("networks") != {"ip": ["::1", "127.0.0.1"]}:
                        out.append("billing-mv-definer's networks are not ::1 and 127.0.0.1 as two ip items")
                    st = one_statement(bm)
                    if st is None:
                        out.append("billing-mv-definer has more than one grants item (users.d reads only the first)")
                    elif grants(st) != BM_GRANT or not st.lstrip().startswith("GRANT ") or "GRANT OPTION" in st:
                        out.append(f"billing-mv-definer's grants are not exactly the named ones: {sorted(set(grants(st).items()) ^ set(BM_GRANT.items()))[:4]}")
                    if set(bm) - {"password_sha256_hex", "profile", "grants", "networks"}:
                        out.append(f"billing-mv-definer has other keys: {sorted(set(bm) - {'password_sha256_hex', 'profile', 'grants', 'networks'})}")
                if ch_spec(n_docs)["settings"]["extraUsersConfig"]["profiles"].get("ingest") != INGEST:
                    out.append("profiles.ingest is not `default` plus materialized_views_ignore_errors = 1")
                if us.get("otel_writer", {}).get("profile") == "ingest":
                    out.append("otel_writer runs under the ingest profile (its audit and trace views must fail its inserts)")
                o_scr = ch_spec(o_docs)["settings"]["extraConfig"]["startup_scripts"]["scripts"]
                n_scr = ch_spec(n_docs)["settings"]["extraConfig"]["startup_scripts"]["scripts"]
                # The previous release ends with the llm_usage database script (0.1.83); the billing scripts go in before it.
                o_tail = o_scr[-1:] if o_scr and o_scr[-1] == LLM_SCRIPT else []
                o_core = o_scr[:len(o_scr) - len(o_tail)]
                n_core = n_scr[:len(n_scr) - len(o_tail)]
                got_objs = [re.match(r"CREATE (.+?) IF NOT EXISTS (\S+)", x["query"]) for x in n_core[len(o_core):]]
                got_objs = [f"{m_.group(1)} {m_.group(2)}" if m_ else "?" for m_ in got_objs]
                if n_core[:len(o_core)] != o_core or n_scr[len(n_core):] != o_tail or got_objs != WANT_OBJS:
                    out.append(f"startup_scripts are not the old list plus exactly {WANT_OBJS} ({got_objs})")
                if users(n_docs) and ch_spec(n_docs)["settings"]["extraUsersConfig"]["profiles"].get("sandbox_reader") != SB_PROFILE:
                    out.append("profiles.sandbox_reader is not the profile with its limits and constraints")
                o_rules = ch_spec(o_docs)["settings"]["extraConfig"]["http_handlers"]["rule"]
                n_rules = ch_spec(n_docs)["settings"]["extraConfig"]["http_handlers"]["rule"]
                if n_rules != o_rules[:1] + [SB_RULE] + o_rules[1:]:
                    out.append(f"http_handlers.rule is {[r_.get('url') for r_ in n_rules]}: not the old rules plus exactly GET /sandbox-verdict right after /events, with the query of files/sandbox-verdict.sql")
            return out

        names = lambda ks: [f"{k[0]}/{k[2]}" for k in ks]

        def compare(o_docs, n_docs):
            o, n = by_key(o_docs), by_key(n_docs)
            changed = sorted(k for k in o if k in n and o[k] != n[k] and k[0] != "Secret")
            return changed, sorted(k for k in o if k not in n), sorted(k for k in n if k not in o)

        # Chart.yaml: only `version` differs in what helm reads (annotations included), and no template reads it.
        o_chart = yaml.safe_load((old_chart / "Chart.yaml").read_text())
        n_chart = yaml.safe_load((chart / "Chart.yaml").read_text())
        check(o_chart["version"] == "0.1.84" and n_chart["version"] == "0.1.85", f"the versions are 0.1.84 -> 0.1.85 ({o_chart['version']} -> {n_chart['version']})")
        rest = lambda c: {k: v for k, v in c.items() if k != "version"}
        check(rest(o_chart) == rest(n_chart), "Chart.yaml differs only in `version` (annotations, dependencies, appVersion identical)")
        check(rest(o_chart) != {**rest(n_chart), "appVersion": "x"}, "control: this Chart.yaml comparison sees a changed field")

        for tier, (o_d, n_d) in renders.items():
            changed, gone, new = compare(o_d, n_d)
            print(f"     {tier} values, changed (Secrets compared by key only): {names(changed)}  added: {names(new)}  removed: {names(gone)}")
            check(changed == [CH] and new == sorted(NEW_KEYS) and not gone,
                  f"{tier}: the only object that differs is the ClickHouseCluster, and the only ones added are the Secrets {sorted(NEW_SECRETS)} "
                  f"(changed {names(changed)}, added {names(new)}, removed {names(gone)})")
            check(claim_problems(o_d, n_d) == [], f"{tier}: the renders differ by 0.1.85's claim and nothing else ({claim_problems(o_d, n_d)})")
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

        one("an extra grant for gateway-writer (SELECT on a metric table)", mutate(add_to("gateway-writer", ", SELECT ON default.otel_metrics_gauge")), "gateway-writer's grants")
        one("an extra grant for gateway-writer (CREATE TABLE on the database)", mutate(add_to("gateway-writer", ", CREATE TABLE ON default.*")), "gateway-writer")
        one("a second grants item on gateway-writer", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["gateway-writer"]["grants"].append({"query": "GRANT SELECT ON default.krateo_audit"})), "more than one grants item")
        one("a grant the collectors' writer gains", mutate(add_to("otel_writer", ", SELECT ON default.krateo_audit")), "otel_writer")
        one("an inline password hash on gateway-writer", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["gateway-writer"].update(password_sha256_hex="00" * 32)), "password or profile")
        one("another profile on gateway-writer", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["gateway-writer"].update(profile="analyst")), "password or profile")
        one("the env variable pointing at another user's Secret", mutate(lambda sp: [e["valueFrom"]["secretKeyRef"].update(name="clickhouse-slo-rollup-credentials") for e in sp["containerTemplate"]["env"] if e["name"] == ENV]), "is not the Secret's")
        one("an extra change in the ClickHouseCluster (a replica count)", mutate(lambda sp: sp.update(replicas=sp.get("replicas", 1) + 1)), "something other than")
        one("an extra change in a Deployment", [({**d, "spec": {**d["spec"], "replicas": 9}} if d["kind"] == "Deployment" else d) for d in n_ext], "changes (nothing but the ClickHouseCluster may)")
        one("a planted object", json.loads(json.dumps(n_ext)) + [{"kind": "ConfigMap", "metadata": {"name": "planted", "namespace": "x"}}], "object added: ConfigMap/planted")
        one("a removed Alert", [d for d in n_ext if not (d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic")], "object removed: Alert/sre-app-panic")
        one("the Secret gateway-writer missing", [d for d in n_ext if not (d["kind"] == "Secret" and d["metadata"]["name"] == "gateway-writer")], "is not rendered")
        one("the Secret sandbox-reader missing", [d for d in n_ext if not (d["kind"] == "Secret" and d["metadata"]["name"] == "sandbox-reader")], "is not rendered")
        one("the Secret clickhouse-sandbox-endpoint missing", [d for d in n_ext if not (d["kind"] == "Secret" and d["metadata"]["name"] == "clickhouse-sandbox-endpoint")], "is not rendered")
        one("another profile on sandbox-reader", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["sandbox-reader"].update(profile="analyst")), "sandbox-reader: password or profile")
        one("an extra grant for sandbox-reader (otel_logs)", mutate(add_to("sandbox-reader", ", SELECT ON default.otel_logs")), "sandbox-reader's grants")
        one("a second grants item on sandbox-reader", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["sandbox-reader"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), "more than one grants item")
        one("another row filter on sandbox-reader", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["sandbox-reader"]["databases"]["default"]["otel_metrics_histogram"].update(filter="1")), "row filter")
        one("a looser limit in the sandbox_reader profile", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["profiles"]["sandbox_reader"].update(max_execution_time=60)), "profiles.sandbox_reader")
        one("the env variable of sandbox-reader on another Secret", mutate(lambda sp: [e["valueFrom"]["secretKeyRef"].update(name="gateway-writer") for e in sp["containerTemplate"]["env"] if e["name"] == SB_ENV]), "sandbox-reader's password_sha256_hex")
        one("the handler rule after /ping instead of next to /events", mutate(lambda sp: sp["settings"]["extraConfig"]["http_handlers"]["rule"].insert(2, sp["settings"]["extraConfig"]["http_handlers"]["rule"].pop(1))), "http_handlers.rule")
        one("the handler query one character different", mutate(lambda sp: sp["settings"]["extraConfig"]["http_handlers"]["rule"][1]["handler"].update(query=SQL + " ")), "http_handlers.rule")
        one("the handler rule gone", mutate(lambda sp: sp["settings"]["extraConfig"]["http_handlers"]["rule"].pop(1)), "http_handlers.rule")
        one("a second new rule", mutate(lambda sp: sp["settings"]["extraConfig"]["http_handlers"]["rule"].insert(2, {"url": "/x", "handler": {"type": "static"}})), "http_handlers.rule")
        one("the Secret billing-mv-definer missing", [d for d in n_ext if not (d["kind"] == "Secret" and d["metadata"]["name"] == "billing-mv-definer")], "is not rendered")
        one("another profile on billing-mv-definer", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["billing-mv-definer"].update(profile="analyst")), "billing-mv-definer: password or profile")
        one("an extra grant for billing-mv-definer", mutate(add_to("billing-mv-definer", ", SELECT ON default.otel_logs")), "billing-mv-definer's grants")
        one("a second grants item on billing-mv-definer", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["billing-mv-definer"]["grants"].append({"query": "GRANT SELECT ON default.otel_logs"})), "more than one grants item")
        one("billing-mv-definer open to every address", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["billing-mv-definer"].pop("networks")), "networks")
        one("the ingest profile with another setting", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["profiles"]["ingest"].update(max_threads=1)), "profiles.ingest")
        one("the ingest profile without the setting that matters", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["profiles"]["ingest"].update(materialized_views_ignore_errors=0)), "profiles.ingest")
        one("otel_writer moved onto the ingest profile", mutate(lambda sp: sp["settings"]["extraUsersConfig"]["users"]["otel_writer"].update(profile="ingest")), "otel_writer")
        one("a billing view script gone", mutate(lambda sp: sp["settings"]["extraConfig"]["startup_scripts"]["scripts"].pop(-2)), "startup_scripts")
        one("the first startup script changed", mutate(lambda sp: sp["settings"]["extraConfig"]["startup_scripts"]["scripts"][0].update(query="SELECT 1")), "startup_scripts")
        t = claim_problems(o_ext, o_ext)
        check(t != [] and any("gateway-writer" in x for x in t), f"control: two identical renders are reported (the claim can fail) ({[p[:100] for p in t]})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
