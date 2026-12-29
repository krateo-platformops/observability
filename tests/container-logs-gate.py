#!/usr/bin/env python3
"""defaultAlerts.containerLogs (0.1.69): the default rules whose signal is container stdout/stderr, and the one gate.

A child cluster's collector runs in deployment mode with presets.logsCollection: false, so container
lines are never collected. A default rule that reads them then false-fires (`below`) or is blind (`above`).
Each such rule declares `signal: containerLogs` in values.yaml; templates/default-alerts.yaml does not render
it when defaultAlerts.containerLogs is false. This holds:

  1. Guard. Every alert whose where reads ResourceAttributes['telemetry.source'] = '' (the filelog source)
     carries signal: containerLogs, so a new rule cannot skip the gate by forgetting the marker. Negative
     control: the same check on a synthetic rule without it FAILS.
  2. The set. The rules with the marker are EXACTLY CONTAINER_LOG below (named, with the reason in the PR and
     docs/alerts.md); a marker added or removed on purpose is a change to this list.
  3. Render. Default (true): every core rule renders, and with extended every rule (nothing dropped: the set
     is today's). false: exactly the CONTAINER_LOG rules that the tier would have rendered are gone and no
     other Alert; sre-alert-provider-stalled is among them; the Metrics are unchanged (none is read only by
     these rules). The flag off with defaultAlerts.enabled=false renders none.
  4. Generality. A rule added through a values override with the marker is dropped with the flag false and
     one without it is not: the gate reads the marker, not a list of names.

Run: python3 tests/container-logs-gate.py [repo-root]     Needs helm (the subchart is vendored) and PyYAML.
"""
import json
import pathlib
import subprocess
import sys

import yaml
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # the tests folder is not on the path under `python3 -I`
import line_source  # noqa: E402

CHART = "charts/krateo-observability"
CONTAINER_LOG = {
    "sre-alert-provider-stalled", "sre-krateo-composition-reconcile-error", "sre-krateo-composition-refused", "sre-rest-controller-vendor-5xx",
    "sre-rest-controller-vendor-5xx-persistent", "sre-app-panic", "sre-app-out-of-memory", "sre-assistant-crashed",
    "sre-certificate-expiry-warning", "sre-incident-checks-unknown", "sre-check-scripts-namespace-differs", "sre-rbac-denied-burst", "sre-upstream-timeouts",
    "sre-snowplow-credential-refused", "sre-gateway-config-rejected", "sre-gateway-config-skipped", "sre-alert-refused",
    "sre-audit-export-failing", "sre-audit-queue-not-sent", "sre-collector-audit-records-lost", "sre-collector-losing-data",
    "sre-certificate-expires-soon", "sre-certificate-expires-very-soon", "sre-certificate-wrong-name-or-chain",
    "sre-certificate-not-served", "sre-certificate-probe-not-running", "sre-collector-export-copies-dropped",
    "sre-postgres-backup-bad", "sre-postgres-backup-check-silent", "sre-session-relay-permissions-unhealthy",
    "sre-maintenance-window-open-too-long", "sre-collector-queue-filling",
    "sre-collector-audit-queue-copy-gone",
    "sre-collector-requests-refused",
    "sre-snowplow-register-filling", "sre-snowplow-register-full",
    "sre-snowplow-object-not-refreshed", "sre-snowplow-api-server-unreachable",
    "sre-llm-usage-not-accepted", "sre-llm-usage-record-refused",
    "sre-certificate-authority-expires-soon", "sre-certificate-authority-expires-very-soon", "sre-certificate-authority-not-readable",
    "sre-authn-not-running", "sre-authn-signing-key-changed",
    "sre-authn-certificates-not-issued", "sre-authn-certificates-delayed", "sre-authn-sign-in-errors",
    "sre-nightly-review-partial", "sre-nightly-review-not-running",
    "sre-audit-page-table-behind", "sre-audit-page-table-doubled", "sre-audit-page-check-stopped",
}
# Rules with two sources: container logs where they are collected (fromContainerLogs), events where they are not. They render in both cases.
TWO_SOURCES = {"sre-krateo-composition-observe-failure", "sre-krateo-provider-connection-failure"}
FILELOG = "ResourceAttributes['telemetry.source'] = ''"
failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what)
    if not ok:
        failures.append(what)


def unmarked_filelog(alerts):
    return sorted(a["name"] for a in alerts if FILELOG in (a.get("where") or "") and a.get("signal") != "containerLogs")


def render(root, *args):
    out = subprocess.run(["helm", "template", "obs", str(root / CHART), "-n", "krateo-system", *args],
                         check=True, capture_output=True, text=True).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    return ({d["metadata"]["name"] for d in docs if d["kind"] == "Alert"},
            {d["metadata"]["name"] for d in docs if d["kind"] == "Metric"})


def render_specs(root, *args):
    out = subprocess.run(["helm", "template", "obs", str(root / CHART), "-n", "krateo-system", *args],
                         check=True, capture_output=True, text=True).stdout
    return {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(out) if d and d["kind"] == "Alert"}


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    values = yaml.safe_load((root / CHART / "values.yaml").read_text())
    da = values["defaultAlerts"]
    alerts = da["alerts"]

    print("== 1. guard")
    check(da["containerLogs"] is True, "defaultAlerts.containerLogs defaults to true")
    bad = unmarked_filelog(alerts)
    check(not bad, f"every rule reading telemetry.source = '' carries signal: containerLogs ({bad})")
    control = unmarked_filelog([{"name": "new-rule", "where": f"{FILELOG} AND Body LIKE '%x%'"}])
    check(control == ["new-rule"], "control: a new rule reading telemetry.source = '' with no marker is flagged")
    check(unmarked_filelog([{"name": "ok", "where": FILELOG, "signal": "containerLogs"}]) == [], "control: the same rule with the marker passes")

    print("\n== 2. the set")
    marked = {a["name"] for a in alerts if a.get("signal") == "containerLogs"}
    check(marked == CONTAINER_LOG, f"the marked rules are the {len(CONTAINER_LOG)} named (extra {sorted(marked - CONTAINER_LOG)}, missing {sorted(CONTAINER_LOG - marked)})")

    two = {a["name"]: a for a in alerts if a.get("fromContainerLogs")}
    check(set(two) == TWO_SOURCES and not TWO_SOURCES & marked, f"the rules with a container-log form are the {len(TWO_SOURCES)} named, without the marker ({sorted(two)})")
    check(all(FILELOG in a["fromContainerLogs"]["where"] and "'k8s-events'" in a["where"] and FILELOG not in a["where"] for a in two.values()),
          "their own where reads events, the other form container logs")

    print("\n== 3. render")
    # an entry with `gate` waits for a values switch: all are off by default (sre-session-relay-silent),
    # except maintenanceSync and auditPage, which are on
    on_by_default = {g for g in ("maintenanceSync", "auditPage") if values[g]["enabled"]}
    waiting = {a["name"] for a in alerts if a.get("gate") and a["gate"] not in on_by_default}
    alerts = [a for a in alerts if a["name"] not in waiting]
    # the form an entry has where the maintenance-window sync runs (fromMaintenanceSync) is the one that renders by default, with its tier
    core = {a["name"] for a in alerts if ((a.get("fromMaintenanceSync") or {}).get("tier") or a.get("tier", "core")) != "extended"}
    every = {a["name"] for a in alerts}
    for label, extra, universe in (("core", [], core), ("extended", ["--set", "defaultAlerts.extended=true"], every)):
        on, m_on = render(root, *extra)
        check(on == universe, f"{label}, containerLogs true (default): all {len(universe)} rules render ({sorted(on ^ universe)})")
        off, m_off = render(root, *extra, "--set", "defaultAlerts.containerLogs=false")
        dropped = on - off
        check(dropped == universe & CONTAINER_LOG and off == universe - CONTAINER_LOG,
              f"{label}, containerLogs false: exactly the container-log rules are dropped, nothing else ({sorted(dropped)}; unexpected {sorted(off - on)})")
        check("sre-alert-provider-stalled" in on and "sre-alert-provider-stalled" not in off, f"{label}: sre-alert-provider-stalled is dropped when false")
        check(m_on == m_off and m_on, f"{label}: the Metrics are unchanged ({len(m_on)})")
    lines, events = render_specs(root), render_specs(root, "--set", "defaultAlerts.containerLogs=false")
    for n, a in sorted(two.items()):
        form = a["fromContainerLogs"]
        check(lines[n]["where"].startswith(form["where"].split("%")[0]) and lines[n]["threshold"] == form["threshold"] and lines[n]["description"].startswith(form["description"])
              and lines[n]["runbook"] == form["runbook"] and lines[n].get("evidenceWhere") == FILELOG, f"{n}: containerLogs true renders the container-log form, with its evidenceWhere")
        check(events[n]["where"] == line_source.fill(root, a["where"].replace("%REFUSED_COMPOSITIONS_APART%", "")) and events[n]["threshold"] == a["threshold"] and events[n]["description"] == a["description"]
              and events[n]["runbook"] == a["runbook"] and "evidenceWhere" not in events[n], f"{n}: containerLogs false renders the entry's own fields")
        check(all(lines[n][k] == events[n][k] for k in ("displayName", "severity", "interval", "thresholdType")), f"{n}: name, severity and interval are the same in both")
        check("fromContainerLogs" not in lines[n] and "fromContainerLogs" not in events[n], f"{n}: the field itself is not rendered")
    off, m_off = render(root, "--set", "defaultAlerts.enabled=false", "--set", "defaultAlerts.containerLogs=false")
    check(not off and not m_off, "defaultAlerts.enabled=false still renders none")

    print("\n== 4. the gate reads the marker")
    new = [{"name": "x-marked", "signal": "containerLogs", "where": "1", "threshold": 1, "thresholdType": "above", "interval": "15m"},
           {"name": "x-plain", "where": "1", "threshold": 1, "thresholdType": "above", "interval": "15m"}]
    args = ["--set-json", "defaultAlerts.alerts=" + json.dumps(new)]
    on, _ = render(root, *args)
    off, _ = render(root, *args, "--set", "defaultAlerts.containerLogs=false")
    check(on == {"x-marked", "x-plain"} and off == {"x-plain"}, f"a new marked rule is dropped with the flag false, an unmarked one is not ({sorted(on)} -> {sorted(off)})")

    print("\n== 5. evidenceWhere: the rows that prove collection of the alert's own stream")
    # alert-provider closes an incident of a recovered alert only with rows that match this in every piece of
    # the recovery time: container logs arrive through the node collectors, events through another collector,
    # so "any row" would let events vouch for container logs. From `signal`; never from the alert's own where.
    specs = render_specs(root, "--set", "defaultAlerts.extended=true")
    marked_specs = {n: sp for n, sp in specs.items() if n in CONTAINER_LOG - waiting}
    check(marked_specs and all(sp.get("evidenceWhere") == FILELOG for sp in marked_specs.values()),
          f"every container-log rule renders evidenceWhere = {FILELOG!r} ({sorted(n for n, sp in marked_specs.items() if sp.get('evidenceWhere') != FILELOG)})")
    others = sorted(n for n, sp in specs.items() if n not in CONTAINER_LOG | TWO_SOURCES and "evidenceWhere" in sp)
    check(not others, f"no other rule renders it ({others})")
    check(all("evidenceWhere" not in sp for sp in specs.values() if sp.get("metricRef")), "a metric alert never renders it (alert-provider refuses it there)")
    mine = {"name": "x-own", "signal": "containerLogs", "where": "1", "evidenceWhere": "ServiceName = 'x'", "threshold": 1, "thresholdType": "above", "interval": "15m"}
    metric = {"name": "x-metric", "signal": "containerLogs", "metricRef": "volume-used-percent", "aggregation": "max", "threshold": 1, "thresholdType": "above", "interval": "15m"}
    got = render_specs(root, "--set-json", "defaultAlerts.alerts=" + json.dumps([mine]))
    check(got.get("x-own", {}).get("evidenceWhere") == "ServiceName = 'x'", "an entry's own evidenceWhere is kept")
    got = render_specs(root, "--set-json", "defaultAlerts.alerts=" + json.dumps([metric]))
    check("evidenceWhere" not in got.get("x-metric", {"evidenceWhere": 1}), "a metric entry marked containerLogs gets none")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
