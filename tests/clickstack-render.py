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
  6. With --old: against the previous release's render (0.1.76), release 0.1.77's full claim. Chart.yaml differs only in
     `version`. The ONLY rendered object that differs, at the default values and with the extended tier, is the ConfigMap
     krateo-slo-dashboard, and in it only the sqlTemplate of seven tiles (the five p95 latency tiles and the two failure
     shares): each is now `SELECT <its columns> FROM (<its old statement with the new columns added>) ORDER BY ts`, so the
     tile still selects exactly ts + p95_ms or ts + failure_share (HyperDX draws every numeric column of a SQL line tile as
     a series). Take the wrapper and the added columns away and the old query is left, character for character. Every
     other tile, title, position and filter, every other object, every workload, Secret (by key set) and database spec is
     identical; the Alert counts are 36 and 43 as before.
     Controls: an extra change in a workload and in MongoDB (both tiers), a wrapped tile left unwrapped, a wrapper that
     selects an extra column, a changed statement inside a wrapper, a changed query in a tile outside the seven, a changed
     title, a moved tile, a removed tile, a changed display type, two identical renders (tiles "not wrapped"), a changed
     Alert (two), a removed Alert, a planted object, and a changed default Alert next to the dashboard change.
     This is release 0.1.77's own claim: the step that runs it names the old commit.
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
        print(f"\n== 6. against the previous release, 0.1.76 ({a.old})")
        old_chart = pathlib.Path(a.old)
        rc, old_docs, err = helm_template(old_chart)
        if not check(rc == 0, "the previous release renders" + ("" if rc == 0 else f": {err[:300]}")):
            return 1
        rc, old_ext, err = helm_template(old_chart, "defaultAlerts.extended=true")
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

        # 0.1.77's full claim. The SLO statements gain columns (p95_lower_ms and samples on the five latency series,
        # failed and total on the two failure shares) for the portal, and the dashboard tiles of those seven series are
        # wrapped so they select only the columns they had: HyperDX draws every numeric column of a SQL line tile as a
        # series. So the ONLY rendered object that differs is the dashboard ConfigMap, and in it only the sqlTemplate of
        # those seven tiles, each now `SELECT <its columns> FROM (<its old statement + the new columns>) ORDER BY ts`.
        # Everything else (every other object, tile, title, position, filter) is identical.
        DASH = ("ConfigMap", "krateo-dashboards", "krateo-slo-dashboard")
        WRAPPED = {"page-load-p95": "ts, p95_ms", "composition-open-p95": "ts, p95_ms", "form-submit-p95": "ts, p95_ms",
                   "page-publish-p95": "ts, p95_ms", "api-p95": "ts, p95_ms",
                   "api-failure-share": "ts, failure_share", "widget-fetch-failure-share": "ts, failure_share"}
        ADDED = (",\n           if(i95 <= 1, 0, b[i95 - 1]) AS p95_lower_ms,\n           n AS samples",
                 ",\n       sumIf(Value, Attributes['krateo.sli.error'] = 'true') AS failed,\n       sum(Value) AS total")
        LATENCY_HEAD = ("SELECT ts, p95_ms, p95_lower_ms, samples\n", "SELECT ts, p95_ms\n")

        def dashboard(docs_):
            cm = by_key(docs_)[DASH]
            (v,) = cm["data"].values()
            return json.loads(v)

        def unwrap(sql, cols):
            """The statement a wrapped tile holds, with the added columns taken out again; None if it is not wrapped."""
            head, tail = f"SELECT {cols}\nFROM (\n", "\n)\nORDER BY ts"
            if not (sql.startswith(head) and sql.endswith(tail)):
                return None
            inner = sql[len(head):-len(tail)]
            for frag in ADDED:
                inner = inner.replace(frag, "")
            return inner.replace(*LATENCY_HEAD) if "p95_ms" in cols else inner

        def tile_problems(o_dash, n_dash):
            out = []
            strip = lambda d: {**d, "tiles": [{**t, "config": {k: v for k, v in t["config"].items() if k != "sqlTemplate"}} for t in d["tiles"]]}
            if strip(o_dash) != strip(n_dash):
                out.append("the dashboard differs in something other than a tile's sqlTemplate")
            o_t, n_t = {t["id"]: t for t in o_dash["tiles"]}, {t["id"]: t for t in n_dash["tiles"]}
            for tid in sorted(set(o_t) & set(n_t)):
                o_sql, n_sql = o_t[tid]["config"]["sqlTemplate"], n_t[tid]["config"]["sqlTemplate"]
                if tid in WRAPPED:
                    if unwrap(n_sql, WRAPPED[tid]) is None:
                        out.append(f"tile {tid} is not wrapped to select only {WRAPPED[tid]}")
                    elif unwrap(n_sql, WRAPPED[tid]) != o_sql:
                        out.append(f"tile {tid} differs from the old one by more than the wrapper and the added columns")
                elif o_sql != n_sql:
                    out.append(f"tile {tid} (not one of the seven) changes its sqlTemplate")
            return out

        def unexpected(o_docs, n_docs):
            """Every difference other than the dashboard ConfigMap's seven wrapped tiles. [] when the two renders differ by
            exactly that. Secrets only by their key set."""
            ch, gone, new, sec = compare(o_docs, n_docs)
            problems = [f"object removed: {k[0]}/{k[2]}" for k in gone]
            problems += [f"object added: {k[0]}/{k[2]}" for k in new]
            problems += [f"Secret {k[2]} gained or lost a key (or is new or gone)" for k in sec]
            problems += [f"{k[0]}/{k[2]} changes (nothing may change)" for k in ch if k != DASH]
            if DASH not in ch:
                problems.append("the dashboard ConfigMap does not change (the seven tiles are not wrapped)")
            else:
                problems += tile_problems(dashboard(o_docs), dashboard(n_docs))
            return problems

        names = lambda ks: [f"{k[0]}/{k[2]}" for k in ks]
        key_of = lambda d: (d["kind"], d["metadata"].get("namespace", ""), d["metadata"]["name"])
        # Chart.yaml: only `version` differs in what helm reads (annotations included), and no template reads it.
        o_chart = yaml.safe_load((old_chart / "Chart.yaml").read_text())
        n_chart = yaml.safe_load((chart / "Chart.yaml").read_text())
        check(o_chart["version"] == "0.1.76" and n_chart["version"] == "0.1.77", f"the versions are 0.1.76 -> 0.1.77 ({o_chart['version']} -> {n_chart['version']})")
        rest = lambda c: {k: v for k, v in c.items() if k != "version"}
        check(rest(o_chart) == rest(n_chart), "Chart.yaml differs only in `version` (annotations, dependencies, appVersion identical)")
        check(rest(o_chart) != {**rest(n_chart), "appVersion": "x"}, "control: this Chart.yaml comparison sees a changed field")
        # What the claim names, in the two renders.
        o_dash, n_dash = dashboard(old_docs), dashboard(docs)
        changed_ids = sorted(t["id"] for t, u in zip(n_dash["tiles"], o_dash["tiles"]) if t["config"]["sqlTemplate"] != u["config"]["sqlTemplate"])
        check(changed_ids == sorted(WRAPPED), f"exactly the seven tiles change their sqlTemplate ({changed_ids})")
        check(all(unwrap(t["config"]["sqlTemplate"], WRAPPED[t["id"]]) == u["config"]["sqlTemplate"]
                  for t, u in zip(n_dash["tiles"], o_dash["tiles"]) if t["id"] in WRAPPED),
              "each of the seven is the wrapper around its old statement plus the added columns: take the wrapper and the added columns away and the old query is left, character for character")
        check(all(t["config"]["sqlTemplate"].startswith(f"SELECT {WRAPPED[t['id']]}\nFROM (\n") for t in n_dash["tiles"] if t["id"] in WRAPPED),
              "each of the seven tiles selects only its pre-change columns (ts, p95_ms | ts, failure_share)")
        check(tile_problems(o_dash, n_dash) == [], f"no tile, title, position, filter or other field of the dashboard differs ({tile_problems(o_dash, n_dash)})")
        for tier, o_d, n_d in (("default", old_docs, docs), ("extended", old_ext, ext_docs)):
            changed, gone, new, sec = compare(o_d, n_d)
            print(f"     {tier} values, changed (Secrets compared by key only): {names(changed)}  added: {names(new)}  removed: {names(gone)}")
            check(changed == [DASH] and not gone and not new and not sec,
                  f"{tier}: the only object that differs is the dashboard ConfigMap; none added or removed, no Secret key change "
                  f"(changed {names(changed)}, removed {names(gone)}, added {names(new)}, Secrets {[k[2] for k in sec]})")
            check([d for d in o_d if d["kind"] != "Secret" and key_of(d) != DASH] == [d for d in n_d if d["kind"] != "Secret" and key_of(d) != DASH],
                  f"{tier}: every other document is identical, document for document")
            check(unexpected(o_d, n_d) == [], f"{tier}: the renders differ by the dashboard's seven wrapped tiles and nothing else")
            for kind in ("KeeperCluster", "ClickHouseCluster", "MongoDBCommunity"):
                check(spec(o_d, kind) == spec(n_d, kind), f"{tier}: the {kind} spec is identical to the previous release's")
        o_n, n_n = (len([d for d in x if d["kind"] == "Alert"]) for x in (old_ext, ext_docs))
        check(o_n == n_n == 43 and len([d for d in docs if d["kind"] == "Alert"]) == len([d for d in old_docs if d["kind"] == "Alert"]) == 36,
              f"the Alert counts are unchanged (extended {o_n} -> {n_n} = 43, default 36)")
        for kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Secret"):
            o = sorted((d["metadata"]["name"], json.dumps(d.get("spec"), sort_keys=True)) for d in old_ext if d["kind"] == kind)
            n = sorted((d["metadata"]["name"], json.dumps(d.get("spec"), sort_keys=True)) for d in ext_docs if d["kind"] == kind)
            check(o == n, f"extended: every {kind} spec is identical to the previous release's ({len(n)} objects)")

        # Negative controls: a change the claim does not name is reported, alone.
        for label, sets, want in (
                ("an extra change in the Deployment (the watcher's memory request)",
                 ["clickstack.hyperdx.dashboards.resources.requests.memory=80Mi"], "Deployment/krateo-clickstack changes"),
                ("an extra change in MongoDB (members 3)", ["clickstack.mongodb.spec.members=3"], "MongoDBCommunity/krateo-clickstack-mongodb changes")):
            for tier, o_d, tier_set in (("extended", old_ext, ["defaultAlerts.extended=true"]), ("default", old_docs, [])):
                rc, c_docs, err = helm_template(chart, *tier_set, *sets)
                if check(rc == 0, f"control: {label} renders at the {tier} values" + ("" if rc == 0 else f": {err[:300]}")):
                    c_probs = unexpected(o_d, c_docs)
                    check(len(c_probs) == 1 and want in c_probs[0], f"control: {label} is reported at the {tier} values, and it alone ({[p[:110] for p in c_probs]})")

        def tamper(fn):
            t = json.loads(json.dumps(ext_docs))
            cm = by_key(t)[DASH]
            for k, v in cm["data"].items():
                d = json.loads(v)
                fn(d)
                cm["data"][k] = json.dumps(d)
            return t

        def tile(d, tid):
            return next(x for x in d["tiles"] if x["id"] == tid)

        def edit_sql(tid, fn):
            def go(d):
                c = tile(d, tid)["config"]
                c["sqlTemplate"] = fn(c["sqlTemplate"])
            return tamper(go)

        def one(label, docs_, needle):
            t = unexpected(old_ext, docs_)
            check(len(t) == 1 and needle in t[0], f"control: {label} is reported, and it alone ({[p[:110] for p in t]})")

        one("a wrapped tile left unwrapped (api-p95 reads every column again)",
            edit_sql("api-p95", lambda s: s.split("\n", 2)[2].rsplit("\n)\nORDER BY ts", 1)[0]), "tile api-p95 is not wrapped")
        one("a wrapper that selects an extra column (ts, p95_ms, samples)",
            edit_sql("page-load-p95", lambda s: s.replace("SELECT ts, p95_ms\n", "SELECT ts, p95_ms, samples\n", 1)), "tile page-load-p95 is not wrapped")
        one("a changed statement inside a wrapper", edit_sql("form-submit-p95", lambda s: s.replace("0.95", "0.99")),
            "tile form-submit-p95 differs from the old one by more than")
        one("a changed query in a tile that is not one of the seven (sli-spans-by-name)",
            edit_sql("sli-spans-by-name", lambda s: s + " "), "tile sli-spans-by-name (not one of the seven)")
        one("a changed tile title", tamper(lambda d: tile(d, "api-p95")["config"].update(name="renamed")), "something other than a tile's sqlTemplate")
        one("a moved tile", tamper(lambda d: tile(d, "api-p95").update(x=1)), "something other than a tile's sqlTemplate")
        one("a removed tile", tamper(lambda d: d["tiles"].pop()), "something other than a tile's sqlTemplate")
        one("a changed display type", tamper(lambda d: tile(d, "api-p95")["config"].update(displayType="stacked_bar")), "something other than a tile's sqlTemplate")
        # An unchanged dashboard (the previous release's twice) is reported: the claim that the seven are wrapped can fail.
        t = unexpected(old_ext, old_ext)
        check(t == ["the dashboard ConfigMap does not change (the seven tiles are not wrapped)"], f"control: two identical renders are reported as the tiles not wrapped ({[p[:110] for p in t]})")
        # Any other object changed, planted or removed is reported, alone.
        for third_name in ("sre-rbac-denied-burst", "sre-app-panic"):
            tampered = json.loads(json.dumps(ext_docs))
            third = next(k for k in by_key(tampered) if k[0] == "Alert" and k[2] == third_name)
            by_key(tampered)[third]["spec"]["where"] += " AND 1 = 1"
            one(f"a where change in an existing Alert ({third_name})", tampered, f"Alert/{third_name} changes")
        one("a removed Alert", [d for d in ext_docs if not (d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic")], "object removed: Alert/sre-app-panic")
        one("a planted object", json.loads(json.dumps(ext_docs)) + [{"kind": "ConfigMap", "metadata": {"name": "planted", "namespace": "x"}}], "object added: ConfigMap/planted")
        # The default render compared with itself differs nowhere, and with a changed Alert it does: "only the dashboard" can fail.
        d_changed, d_gone, d_new, d_sec = compare(old_docs, old_docs)
        check(not d_changed and not d_gone and not d_new and not d_sec, "control: two identical default renders show no difference at all")
        leaked = [json.loads(json.dumps(d)) for d in docs]
        lk = next(d for d in leaked if d["kind"] == "Alert" and d["metadata"]["name"] == "sre-app-panic")
        lk["spec"]["where"] += " AND 1 = 1"
        d_changed, d_gone, d_new, d_sec = compare(old_docs, leaked)
        check(sorted(names(d_changed)) == sorted(names([DASH]) + ["Alert/sre-app-panic"]) and not d_new and not d_gone,
              f"control: a changed default Alert is seen next to the dashboard change, so 'only the dashboard' can fail ({names(d_changed)})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
