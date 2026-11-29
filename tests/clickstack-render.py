#!/usr/bin/env python3
"""Render checks for the clickstack subchart as krateo-observability wraps it (0.1.65: clickstack 3.8.0).

Run: python3 tests/clickstack-render.py [CHART_DIR] [--old OLD_CHART_DIR]
     CHART_DIR defaults to charts/krateo-observability. Needs helm and PyYAML, and the chart's
     dependency built (helm dependency build). Exit 0 = every check passed.

What it holds:
  1. The default render succeeds, so none of the 1.x keys clickstack 3.6.0 refuses is set
     (clickstack.otel, clickstack.clickhouse.persistence, clickstack.mongodb.persistence,
     global.storageClassName). Each one is then set on its own and the render must FAIL naming it:
     the deletion is what keeps the chart rendering, and a key put back is caught here.
  2. PromQL is off. The ClickHouseCluster spec has no Prometheus handler, no /prometheus/api/v1 rule,
     no allow_experimental_time_series_table, `app` has no CREATE TEMPORARY TABLE grant, and
     clickstack-config says ENABLE_PROMQL false. Control: with promql.enabled=true the same needles
     DO appear, so the check can see them.
  3. The dashboard provisioner is off and stays refused: by default there is no ServiceAccount, Role,
     RoleBinding, ClusterRole, ClusterRoleBinding or watcher sidecar, and turning it on fails the
     render through this chart's guard, by every route (the legacy `hyperdx` key, the dedicated-
     namespace form 3.8.0 makes possible, with hyperdx.enabled false). The renamed `clickstack` key
     alone cannot turn it on, because the legacy key (false in values.yaml) wins.
  4. The wait-for-mongodb-auth init container runs the app image (2.46.0, clickstack 3.8.0's
     appVersion): the chart's own template refuses a render where they differ.
  5. HyperDX's own telemetry (installer#406(c)): the app container's effective
     HDX_EXPORTER_ENABLED (a container env entry wins over the clickstack-config ConfigMap) is upstream's
     "false" (it serves the HyperDX API key to the browser and adds the Next.js server's own telemetry;
     the API and task processes' telemetry, which #406(c) is about, starts on HYPERDX_API_KEY), the endpoint is still http://$(HOST_IP):4318 with HOST_IP declared before it, the
     service name is krateo-observability, and the Secret carries HYPERDX_API_KEY, which starts the
     API's telemetry. Control: setting the key to "true" is seen as true.
  6. With --old: against the previous release's render, the ClickHouseCluster, KeeperCluster and
     MongoDBCommunity specs are IDENTICAL (so no ClickHouse, Keeper or MongoDB restart), and the only
     workload that changes is HyperDX's Deployment. Secrets are never printed; only their names.
     This is release 0.1.65's own claim: the step that runs it names the old commit.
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

    print("\n== 3. the dashboard provisioner stays off and refused")
    kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
    check(not [k for k in kinds if k[0] in ("ServiceAccount", "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")
               and "clickstack" in k[1] or "dashboard" in k[1]],
          "no ServiceAccount, Role, RoleBinding, ClusterRole or ClusterRoleBinding of the provisioner")
    containers = [c["name"] for c in src["spec"]["template"]["spec"]["containers"]]
    check(containers == ["app"], f"HyperDX's pod runs the app container only ({containers})")
    check(not [n for n in env if n.startswith("DASHBOARD_PROVISIONER")], "no DASHBOARD_PROVISIONER_* variable")
    sa = ["clickstack.hyperdx.serviceAccount.create=true"]  # without it upstream refuses first, and the guard is not reached
    for label, sets in (
            ("hyperdx.dashboards.enabled=true", sa + ["clickstack.hyperdx.dashboards.enabled=true"]),
            ("the dedicated-namespace form (includeReleaseNamespace false, namespaces [krateo-dashboards])",
             sa + ["clickstack.hyperdx.dashboards.enabled=true", "clickstack.hyperdx.dashboards.includeReleaseNamespace=false",
                   "clickstack.hyperdx.dashboards.namespaces={krateo-dashboards}"]),
            ("hyperdx.enabled=false with the provisioner on (upstream never reads hyperdx.enabled)",
             sa + ["clickstack.hyperdx.enabled=false", "clickstack.hyperdx.dashboards.enabled=true"]),
            ("the cluster-wide form (namespaces [ALL])",
             sa + ["clickstack.hyperdx.dashboards.enabled=true", "clickstack.hyperdx.dashboards.namespaces={ALL}"])):
        rc, _, err = helm_template(chart, *sets)
        check(rc != 0 and "must stay false in this release" in err, f"{label}: the guard refuses the render"
              + ("" if rc != 0 else " (it rendered)") + ("" if rc == 0 or "must stay false" in err else f" ({err[:200]})"))
    rc, rdocs, err = helm_template(chart, *sa, "clickstack.clickstack.dashboards.enabled=true")
    names = [c["name"] for d in rdocs if d["kind"] == "Deployment" and d["metadata"]["name"] == "krateo-clickstack"
             for c in d["spec"]["template"]["spec"]["containers"]]
    check(rc == 0 and names == ["app"],
          f"the renamed key alone does not turn it on: the legacy key (false) wins (rendered={rc == 0}, containers {names})")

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
        print(f"\n== 6. against the previous release ({a.old})")
        rc, old_docs, err = helm_template(pathlib.Path(a.old))
        if not check(rc == 0, "the previous release renders" + ("" if rc == 0 else f": {err[:300]}")):
            return 1
        for kind in ("ClickHouseCluster", "KeeperCluster", "MongoDBCommunity"):
            same = spec(old_docs, kind) == spec(docs, kind)
            check(same, f"the {kind} spec is identical to the previous release's")
            if not same:
                print("\n".join("     " + l for l in spec_diff(spec(old_docs, kind), spec(docs, kind))))
        o, n = by_key(old_docs), by_key(docs)
        changed = sorted(k for k in o if k in n and o[k] != n[k] and k[0] != "Secret")
        # The CRs also change by their chart/app labels only; their specs are held identical above.
        changed_cr = [k for k in changed if k[0] in ("ClickHouseCluster", "KeeperCluster", "MongoDBCommunity")]
        gone = sorted(k for k in o if k not in n and k[0] != "Secret")
        new = sorted(k for k in n if k not in o and k[0] != "Secret")
        print(f"     changed (Secrets not compared, they hold generated values): {[f'{k[0]}/{k[2]}' for k in changed]}")
        print(f"     removed: {[f'{k[0]}/{k[2]}' for k in gone]}  added: {[f'{k[0]}/{k[2]}' for k in new]}")
        check(not gone and not new, "no object removed or added")
        workloads = [k for k in changed if k[0] in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")]
        for k in changed_cr:
            check({kk: vv for kk, vv in o[k].items() if kk != "metadata"} == {kk: vv for kk, vv in n[k].items() if kk != "metadata"},
                  f"{k[0]}/{k[2]} differs from the previous release in its metadata (labels) only")
        check(workloads == [("Deployment", "", "krateo-clickstack")], f"the only workload that changes is HyperDX's Deployment ({workloads})")
        sec = sorted(k for k in o if k[0] == "Secret" and k in n and set(o[k].get("data", {}) | o[k].get("stringData", {}))
                     != set(n[k].get("data", {}) | n[k].get("stringData", {})))
        check(not sec, f"no Secret gains or loses a key ({[k[2] for k in sec]})")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
