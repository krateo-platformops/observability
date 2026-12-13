#!/usr/bin/env python3
"""The dashboard provisioner on kind: the chart installed fresh, HyperDX's own provisioner running, and
what it does with the dashboard the chart ships (observability#243).

It installs the clickhouse and mongodb operators and this checkout's krateo-observability chart (as the
platform does), registers HyperDX's first admin and team (POST /api/register/password, as
alert-provider's bootstrap does), and checks:

  1. UPSERT. Within the provisioner's minute tick the dashboard "CMP performance SLOs" is in HyperDX's
     MongoDB, provisioned: true, with the 13 tiles of the chart (a markdown tile first, then 12 raw
     SQL tiles (configType sql) on the connection variable `$conn`), the CONNECTION filter and its saved value naming the connection
     "Local ClickHouse" (by name, no id), tags slo and cmp. It is written once (the log says "Created
     provisioned dashboard" once, not on later ticks) and two ticks later it is still one dashboard
     with the same tiles.
  2. A DECOY IS NOT READABLE. ConfigMaps labelled hyperdx.io/dashboard=true, each holding a valid
     dashboard, in krateo-system and in a third namespace: neither is copied to /dashboards by the
     watcher, neither dashboard is provisioned, and `kubectl auth can-i` says HyperDX's ServiceAccount
     cannot list or watch configmaps there (nor get secrets anywhere), while it can in krateo-dashboards.
  3. INVALID JSON IS REPORTED. The provisioner skips an invalid dashboard file with a warn log and no
     error, so nothing else would show it. A ConfigMap in krateo-dashboards with a dashboard that
     breaks the schema (a tile with no config) must produce "Skipping invalid dashboard file" naming
     that file, and no dashboard; and the log must NOT name the chart's own file. So a broken chart
     dashboard fails this test, and the grep is shown to see a bad file when there is one.
  4. COEXISTENCE. A dashboard of the same name made through the API (as the one on a production cluster was) is not
     touched: the list shows two "CMP performance SLOs", one provisioned, and the log says the
     provisioned copy will coexist. This is the state to verify in before deleting the API-made one.

Run: python3 tests/slo-dashboard-kind.py [--keep]
It creates kind cluster slo-dashboard and deletes it at the end (--keep keeps it). Exit 0 = every check
passed.
"""
import argparse
import importlib.util
import json
import pathlib
import secrets
import sys
import tempfile
import time
from vendored import require as require_vendored
from slo_grid import COLUMNS, grid_problems

TESTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
spec = importlib.util.spec_from_file_location("up", TESTS / "clickstack-upgrade-kind.py")
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)

CLUSTER = "slo-dashboard"
DASH = "krateo-dashboards"
DECOY_NS = "decoy-dashboards"
check, step = up.check, up.step


def dashboard_file(name, **extra):
    return json.dumps({"name": name, "tiles": [], "tags": ["decoy"], **extra})


def labelled_configmap(name, namespace, key, body):
    return json.dumps({"apiVersion": "v1", "kind": "ConfigMap",
                       "metadata": {"name": name, "namespace": namespace, "labels": {"hyperdx.io/dashboard": "true"}},
                       "data": {key: body}})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    root = TESTS.parent
    chart = root / "charts" / "krateo-observability"
    tmp = pathlib.Path(tempfile.mkdtemp())
    kubeconfig = tmp / "kubeconfig"

    step("kind cluster, operators, the chart")
    up.run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", str(kubeconfig), "--wait", "180s")
    kube = up.Kube(kubeconfig)
    hx = None
    try:
        kube.k("create", "namespace", up.NS)
        for op in ("clickhouse-operator", "mongodb-operator"):
            require_vendored(str(root / "charts" / op))
            kube.helm("upgrade", "--install", op, str(root / "charts" / op), "-n", up.NS, "--wait", "--timeout", "10m")
        require_vendored(str(chart))
        kube.helm("upgrade", "--install", up.REL, str(chart), "-n", up.NS, "--set", "defaultAlerts.enabled=false",
                  "--timeout", "15m")
        up.wait_stack(kube)
        pods = up.wait("one HyperDX pod", lambda: (lambda p: p if len(p) == 1 else None)(up.hyperdx_pod(kube)), timeout=300)
        name = pods[0]["metadata"]["name"]
        pod = up.wait("HyperDX Ready", lambda: up.pod_ready(kube, name), timeout=600)
        check([c["name"] for c in pod["spec"]["containers"]] == ["app", "dashboard-watcher"], "HyperDX runs the app and the dashboard-watcher")
        check(all(c["ready"] for c in pod["status"]["containerStatuses"]), "every container is Ready")

        step("register the first admin and team")
        email, password = "e2e-admin@example.com", "Aa1!" + secrets.token_urlsafe(18)
        hx = up.HyperDX(kube, email, password)
        up.wait("HyperDX answers /api/installation", lambda: up.req(hx.app.port, "GET", "/api/installation")[0] == 200, timeout=300)
        st, ok = hx.register_or_login(register=True)
        check(ok, f"registered (HTTP {st})")

        def dashboards():
            st_, body, _ = hx.session("/api/dashboards")
            return body if st_ == 200 and isinstance(body, list) else []

        def slo():
            return [d for d in dashboards() if d.get("name") == "CMP performance SLOs"]

        step("1. upsert")
        got = up.wait("the provisioner to write CMP performance SLOs", slo, timeout=240, every=10)
        d = got[0]
        check(len(got) == 1 and d.get("provisioned") is True, f"one dashboard, provisioned: true ({len(got)})")
        tiles = d["tiles"]
        text, sli = tiles[0], tiles[1:]
        check(text["id"] == "slo-portal-pointer" and text["config"].get("displayType") == "markdown"
              and "Krateo portal" in text["config"].get("markdown", "") and (text["x"], text["y"], text["w"]) == (0, 0, COLUMNS),
              f"the first tile is a full-width markdown tile pointing at the portal ({text['id']}, {text['config'].get('displayType')})")
        check(len(tiles) == 13 and len(sli) == 12
              and all(t["config"].get("configType") == "sql" and t["config"].get("connection") == "$conn" for t in sli),
              f"then 12 tiles, all raw SQL on $conn ({len(sli)} of {len(tiles)})")
        stored = {t["id"]: (t["x"], t["y"], t["w"], t["h"]) for t in tiles}
        check(grid_problems(tiles) == [] and max(t["x"] + t["w"] for t in tiles) == COLUMNS,
              f"as stored in HyperDX the tiles fill the {COLUMNS}-column grid, in bounds, no overlap ({grid_problems(tiles)})")
        check(stored["page-load-p95"] == (0, 3, 16, 8) and stored["rum-attributes-dropped"] == (16, 3, 8, 8)
              and stored["abandoned-share"] == (12, 35, 12, 6),
              f"stored geometry is the chart's (page-load-p95 {stored['page-load-p95']}, abandoned-share {stored['abandoned-share']})")
        check([f["type"] for f in d.get("filters", [])] == ["CONNECTION"] and d["filters"][0].get("variableName") == "conn",
              "the CONNECTION filter conn")
        check(d.get("savedFilterValues") == [{"type": "variable", "name": "conn", "values": ["Local ClickHouse"]}],
              f"its saved value names the connection, no id ({d.get('savedFilterValues')})")
        check(sorted(d.get("tags", [])) == ["cmp", "slo"], f"tags slo, cmp: the portal's SLOs tab links to the dashboard by tag, <observabilityConsoleUrl>/dashboards/list?tag=slo,cmp ({d.get('tags')})")
        first_ids = [t["id"] for t in tiles]
        time.sleep(135)  # two more minute ticks
        again = slo()
        log = kube.kn("logs", name, "-c", "app").stdout
        check(len(again) == 1 and again[0]["id"] == d["id"] and [t["id"] for t in again[0]["tiles"]] == first_ids,
              "two ticks later: still one dashboard, same id, same tiles")
        created = [l for l in log.splitlines() if "Created provisioned dashboard" in l and "CMP performance SLOs" in l]
        check(len(created) == 1, f"'Created provisioned dashboard' is logged once, not on later ticks ({len(created)})")

        step("2. a decoy is not readable")
        kube.k("create", "namespace", DECOY_NS)
        kube.k("apply", "-f", "-", input_=labelled_configmap("decoy-a", up.NS, "decoy-a.json", dashboard_file("decoy-in-krateo-system")))
        kube.k("apply", "-f", "-", input_=labelled_configmap("decoy-b", DECOY_NS, "decoy-b.json", dashboard_file("decoy-in-other-namespace")))
        kube.k("apply", "-f", "-", input_=labelled_configmap("decoy-c", DASH, "decoy-c.json", dashboard_file("real-in-krateo-dashboards")))
        up.wait("the watcher to copy the ConfigMap in krateo-dashboards",
                lambda: "real-in-krateo-dashboards" in [x.get("name") for x in dashboards()], timeout=240, every=10)
        time.sleep(65)  # one more tick: a decoy that was going to be read would be by now
        names = [x.get("name") for x in dashboards()]
        check("real-in-krateo-dashboards" in names, "control: a labelled ConfigMap in krateo-dashboards IS provisioned")
        check("decoy-in-krateo-system" not in names and "decoy-in-other-namespace" not in names,
              f"labelled ConfigMaps in krateo-system and in another namespace are NOT provisioned ({names})")
        files = kube.kn("exec", name, "-c", "dashboard-watcher", "--", "ls", "/dashboards").stdout
        check("decoy-a" not in files and "decoy-b" not in files and "decoy-c" in files and "krateo-slo-dashboard" in files,
              f"the watcher's /dashboards holds the namespace's files only ({files.split()})")
        can = up.can_i(kube, up.SA)
        check(can["list configmaps -n krateo-system"] == "no" and can["watch configmaps -n krateo-system"] == "no"
              and can["list configmaps -n default"] == "no" and can["get secrets -n krateo-system"] == "no",
              f"kubectl auth can-i: the ServiceAccount cannot list or watch configmaps in krateo-system or default, nor get secrets ({can})")
        check(kube.k("auth", "can-i", "--as", f"system:serviceaccount:{up.NS}:{up.SA}", "list", "configmaps", "-n", DECOY_NS,
                     check_=False).stdout.strip() == "no", f"and cannot list configmaps in {DECOY_NS}")
        check(kube.k("auth", "can-i", "--as", f"system:serviceaccount:{up.NS}:{up.SA}", "list", "configmaps", "-A",
                     check_=False).stdout.strip() == "no", "and cannot list configmaps cluster-wide")
        check(can["list configmaps -n krateo-dashboards"] == "yes" and can["watch configmaps -n krateo-dashboards"] == "yes",
              "while it can in krateo-dashboards")

        step("3. invalid JSON is reported")
        bad = json.dumps({"name": "invalid-tile", "tiles": [{"id": "t", "x": 0, "y": 0, "w": 6, "h": 4}], "tags": []})
        kube.k("apply", "-f", "-", input_=labelled_configmap("bad-dashboard", DASH, "bad.json", bad))
        up.wait("the provisioner to log the invalid file",
                lambda: "Skipping invalid dashboard file" in kube.kn("logs", name, "-c", "app").stdout, timeout=240, every=10)
        log = kube.kn("logs", name, "-c", "app").stdout
        skipped = [l for l in log.splitlines() if "Skipping invalid dashboard file" in l]
        check(any("bad" in l for l in skipped), f"the log names the invalid file ({len(skipped)} warn lines)")
        check(not [l for l in skipped if "cmp-performance-slos" in l or "krateo-slo-dashboard" in l],
              "and does NOT name the chart's own dashboard file")
        check("invalid-tile" not in [x.get("name") for x in dashboards()], "the invalid dashboard was not written")
        check(len(slo()) == 1, "the chart's dashboard is still there, once")

        step("4. an API-made dashboard of the same name coexists")
        st, me, _ = hx.session("/api/me")
        key = (me or {}).get("accessKey", "")
        st, srcs = hx.v2("GET", "/sources", key=key)
        logs_src = next(s for s in srcs if s.get("kind") == "log")
        st, made = hx.v2("POST", "/dashboards", {"name": "CMP performance SLOs", "tags": ["api-made"],
                                                 "tiles": [up.tile("api-made", logs_src["id"], "ServiceName = 'x'")]}, key=key)
        check(st == 200 and made.get("id"), f"POST /api/v2/dashboards with the same name (HTTP {st})")
        time.sleep(135)
        both = slo()
        check(len(both) == 2 and sorted(bool(x.get("provisioned")) for x in both) == [False, True],
              f"two dashboards named CMP performance SLOs, one provisioned ({[(x['id'][:8], x.get('provisioned')) for x in both]})")
        mine = next((x for x in both if x["id"] == made.get("id")), None)
        check(mine is not None and [t["id"] for t in mine["tiles"]] == [made["tiles"][0]["id"]],
              "the API-made one is untouched: same id, same tile")
        log = kube.kn("logs", name, "-c", "app").stdout
        check("provisioned copy will coexist" in log, "the provisioner logged that the provisioned copy will coexist")
    finally:
        if hx:
            hx.close()
        if not a.keep:
            up.run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(kubeconfig), check_=False)
        else:
            print(f"kept: kind cluster {CLUSTER}, kubeconfig {kubeconfig}")
    print(f"\n{len(up.failures)} failure(s)")
    return 1 if up.failures else 0


if __name__ == "__main__":
    sys.exit(main())
